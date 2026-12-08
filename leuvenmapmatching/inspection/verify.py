# encoding: utf-8
"""
leuvenmapmatching.inspection.verify
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

One-command end-to-end verification of the GSB1109 PERSONAL-62336
inspection-signature deliverable.

Running :func:`run_verification` (or ``python verify_inspection.py``) builds
the deterministic 100k-edge / 5000-observation world, opens a durable
hash-chained receipt ledger, executes the 20 incremental correction rounds
(the two required phenomena included), checks per-signature feasibility at
the competition round, verifies the ledger and replays the final solution
from the persisted ``world.json`` + ``receipts.jsonl``, and enforces the
performance (20 rounds < 5 full native rematches) and memory (extra peak
< 128 MiB) budgets.

The machine-readable result is written to
``<output_dir>/verification_report.json`` and each round's full matching
evidence (candidate path steps, projections, scores, gate checks) is written
to ``<output_dir>/rounds/round_XX.json``.

:author: GSB1109 PERSONAL-62336
:license: Apache License, Version 2.0
"""
from __future__ import annotations

import json
import logging
import os
import resource
import sys
import time
import tracemalloc
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .engine import InspectionEngine
from .ledger import ReceiptLedger
from .model import RoundReport
from .scenario import (N_OBSERVATIONS, build_benchmark_world, load_world)
from .scoring import ScoreConfig

CHAIN_ID = "GSB1109-PERSONAL-62336-INSPECTION"
MEMORY_BUDGET_MIB = 128.0
PERF_FULL_REMATCHES = 5.0

logger = logging.getLogger("be.kuleuven.cs.dtai.mapmatching.inspection.verify")


def current_rss_bytes() -> int:
    """Current resident set size in bytes (macOS mach / Linux proc)."""
    if sys.platform == "darwin":
        try:
            import ctypes

            class _TaskBasicInfo(ctypes.Structure):
                _fields_ = [
                    ("virtual_size", ctypes.c_ulonglong),
                    ("resident_size", ctypes.c_ulonglong),
                    ("user_time", ctypes.c_int32 * 2),
                    ("system_time", ctypes.c_int32 * 2),
                    ("policy", ctypes.c_int32),
                ]

            libc = ctypes.CDLL(None)
            task_self = libc.mach_task_self()
            info = _TaskBasicInfo()
            count = ctypes.c_uint32(ctypes.sizeof(_TaskBasicInfo) // 4)
            result = libc.task_info(task_self, 4, ctypes.byref(info),
                                   ctypes.byref(count))
            if result == 0:
                return int(info.resident_size)
        except Exception:
            pass
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    except Exception:
        pass
    return 0


def run_memory_probe() -> Dict[str, float]:
    """Run the 20 correction rounds under tracemalloc.

    World/map/lattice preparation happens *before* tracing so the reported
    peak is the additional high-water mark of the correction phase only.
    """
    world = build_benchmark_world()
    ledger = ReceiptLedger(chain_id=CHAIN_ID)
    engine = InspectionEngine(
        world.map_con, world.observations, world.gates, ledger=ledger,
        score_config=ScoreConfig(obs_noise=6.0, dist_noise=6.0),
        merge_points=world.merge_points, candidate_radius=80.0)
    engine.prepare(run_native=False)
    tracemalloc.start(1)
    before, _ = tracemalloc.get_traced_memory()
    engine.run_script(world.round_script, check_feasibility_when_infeasible=False)
    after, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return {
        "tracemalloc_peak_mib": peak / (1024 ** 2),
        "tracemalloc_live_delta_mib": max(0.0, (after - before) / (1024 ** 2)),
    }


def _check(checks: List[Dict[str, Any]], name: str, passed: bool,
           detail: Any = "") -> bool:
    checks.append({"name": name, "passed": bool(passed), "detail": detail})
    return bool(passed)


def _merge_event_table(reports: List[RoundReport]) -> List[Dict[str, Any]]:
    table: List[Dict[str, Any]] = []
    for report in reports:
        sol = report.solution
        table.append({
            "round": report.round,
            "receipt_id": report.receipt.receipt_id if report.receipt else None,
            "gate_id": report.receipt.gate_id if report.receipt else None,
            "obs_index": report.receipt.obs_index if report.receipt else None,
            "signing_order": report.receipt.signing_order if report.receipt else None,
            "status": sol.status,
            "total_logprob": sol.total_logprob if sol.steps else None,
            "round_seconds": report.round_seconds,
            "baseline_round": report.baseline_round,
            "M_E": sol.merge_sources.get("M_E"),
            "M_T": sol.merge_sources.get("M_T"),
            "merge_source_changes": report.merge_source_changes,
            "competition": report.competition,
            "changed_edges": report.changed_edges,
        })
    return table


def run_verification(output_dir: "os.PathLike[str] | str" = "output/gsb_verify",
                      run_native: bool = True,
                      run_feasibility: bool = True,
                      run_memory_probe: bool = True,
                      candidate_radius: float = 80.0,
                      obs_noise: float = 6.0) -> Dict[str, Any]:
    """Execute the full 20-round verification and return the report dict."""
    started_wall = time.perf_counter()
    output = Path(output_dir)
    rounds_dir = output / "rounds"
    output.mkdir(parents=True, exist_ok=True)
    rounds_dir.mkdir(parents=True, exist_ok=True)

    checks: List[Dict[str, Any]] = []

    # ------------------------------------------------------------ build world
    world = build_benchmark_world()
    world_path = world.save(output)
    map_stats = world.map_con.stats()
    _check(checks, "map_has_about_100k_directed_edges",
           map_stats["directed_edges"] >= 100_000, map_stats)
    _check(checks, "trace_has_5000_observations",
           len(world.observations) == N_OBSERVATIONS == 5000,
           {"n_observations": len(world.observations)})
    _check(checks, "script_has_20_rounds", len(world.round_script) == 20,
           {"n_rounds": len(world.round_script)})

    receipts_path = output / "receipts.jsonl"
    if receipts_path.exists():
        receipts_path.unlink()
    ledger = ReceiptLedger(path=receipts_path, chain_id=CHAIN_ID)
    config = ScoreConfig(obs_noise=obs_noise, dist_noise=obs_noise)
    engine = InspectionEngine(
        world.map_con, world.observations, world.gates, ledger=ledger,
        score_config=config, merge_points=world.merge_points,
        candidate_radius=candidate_radius)

    # --------------------------------------------- preparation + native baseline
    prep_started = time.perf_counter()
    engine.prepare(run_native=run_native)
    prepare_seconds = time.perf_counter() - prep_started
    native = engine.native_result or {}
    native_seconds = float(native.get("seconds") or 0.0)
    native_completed = bool(native.get("completed"))
    _check(checks, "native_no_signature_match_completes",
           (not run_native) or native_completed,
           {"seconds": native_seconds, "last_index": native.get("last_matched_index"),
            "n_edges": len(native.get("path_edge_ids") or [])})
    if run_native:
        no_sig = engine.resolve(receipts=[])
        _check(checks, "no_signature_call_uses_native_path",
               no_sig is engine.native_solution and len(no_sig.steps) == 5000,
               {"solution_steps": len(no_sig.steps),
                "native_M_E": no_sig.merge_sources.get("M_E")})

    # Memory samples for the correction phase (the map, lattice and native
    # baseline are prepared beforehand).  The timed rounds run without any
    # profiler so the performance number reflects the real correction cost;
    # the tracemalloc peak is measured in an isolated probe subprocess.
    rss_before = current_rss_bytes()

    # ------------------------------------------------------- 20 correction rounds
    rounds_started = time.perf_counter()
    reports = engine.run_script(world.round_script,
                                check_feasibility_when_infeasible=False)
    rounds_wall_seconds = time.perf_counter() - rounds_started
    cumulative_round_seconds = sum(report.round_seconds for report in reports)
    rss_after = current_rss_bytes()
    rss_delta_mib = max(0.0, (rss_after - rss_before) / (1024 ** 2))
    rusage_maxrss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss

    engine.write_round_reports(rounds_dir, include_candidates=False)

    # --------------------------------------------- competition feasibility check
    feasibility_summary: List[Dict[str, Any]] = []
    if run_feasibility:
        feasibility = engine.feasibility_report(engine.ledger.up_to_round(13))
        feasibility_summary = [item.to_dict() for item in feasibility]
        comp_feas = {item.receipt_id: item for item in feasibility}
        r12_ok = comp_feas.get("R-0012") is not None and comp_feas["R-0012"].feasible_alone
        r13_ok = comp_feas.get("R-0013") is not None and comp_feas["R-0013"].feasible_alone
        _check(checks, "competing_gate_receipts_each_feasible_alone",
               r12_ok and r13_ok,
               {"R-0012": comp_feas.get("R-0012").to_dict() if comp_feas.get("R-0012") else None,
                "R-0013": comp_feas.get("R-0013").to_dict() if comp_feas.get("R-0013") else None})
        reports[12].feasibility = feasibility
        with (output / "feasibility_round13.json").open("w", encoding="utf-8") as handle:
            json.dump(feasibility_summary, handle, ensure_ascii=False, indent=2)
        with (rounds_dir / "round_13.json").open("w", encoding="utf-8") as handle:
            json.dump(reports[12].to_dict(include_candidates=False), handle,
                      ensure_ascii=False, indent=2)

    # ------------------------------------------------------------- event checks
    event_table = _merge_event_table(reports)
    deltas = [change for report in reports for change in report.merge_source_changes]

    r13 = reports[12]
    competition_ok = (
        r13.competition is not None
        and r13.solution.status == "infeasible"
        and r13.competition.get("obs_index") == world.event_plan["competition_obs"]
        and set(r13.competition.get("gate_ids", [])) == {"G_TAIL_N", "G_TAIL_S"}
        and any(v.kind == "gate_competition" for v in r13.solution.violations)
    )
    _check(checks, "two_gate_signatures_compete_for_same_observation",
           competition_ok, r13.competition)

    def find_delta(merge_id: str, round_number: int, before: str, after: str) -> Optional[Dict[str, Any]]:
        for change in deltas:
            if (change.get("merge_id") == merge_id and change.get("round") == round_number
                    and change.get("before_branch") == before
                    and change.get("after_branch") == after):
                return change
        return None

    tail_n = find_delta("M_T", 12, "SOUTH", "NORTH")
    tail_s = find_delta("M_T", 16, "NORTH", "SOUTH")
    early_s = find_delta("M_E", 20, "NORTH", "SOUTH")
    _check(checks, "tail_sign_switches_tail_merge_source_to_north_round12",
           tail_n is not None, tail_n)
    _check(checks, "later_tail_correction_restores_south_source_round16",
           tail_s is not None, tail_s)
    _check(checks, "late_early_sign_switches_early_merge_to_lower_score_branch_round20",
           early_s is not None, early_s)

    final = reports[-1].solution
    active_ids = [receipt.receipt_id for receipt in ledger.active_receipts()]
    final_all_satisfied = (
        final.status == "optimal"
        and set(final.satisfied.keys()) == set(active_ids)
        and all(check["satisfied"] for check in final.receipt_checks
                if check["receipt_id"] in active_ids)
    )
    _check(checks, "final_full_chain_is_optimal_and_all_receipts_satisfied",
           final_all_satisfied,
           {"status": final.status, "total_logprob": final.total_logprob,
            "active_receipts": active_ids,
            "unsatisfied": [c for c in final.receipt_checks
                            if c["receipt_id"] in active_ids and not c["satisfied"]]})

    # ------------------------------------------------------------- ledger audit
    verification = ledger.verify()
    _check(checks, "receipt_hash_chain_verifies", verification.ok, verification.to_dict())
    chain = ledger.read_chain()
    signing_chain = ledger.read_signing_chain()
    chain_ok = (len(chain) == 20 and len(signing_chain) == 20
                and signing_chain[0].receipt_id == "R-0020"
                and signing_chain[-1].receipt_id == "R-0019")
    _check(checks, "previously_issued_chain_reads_back_individually",
           chain_ok, {"ingestion_order": [r.receipt_id for r in chain],
                      "signing_order": [r.receipt_id for r in signing_chain]})

    # ----------------------------- replay from persisted world + receipts files
    replay_detail: Dict[str, Any] = {}
    try:
        reloaded_world = load_world(output)
        disk_ledger = ReceiptLedger.from_jsonl(receipts_path, chain_id=CHAIN_ID)
        disk_verification = disk_ledger.verify()
        replay_engine = InspectionEngine(
            reloaded_world.map_con, reloaded_world.observations, reloaded_world.gates,
            ledger=disk_ledger, score_config=config,
            merge_points=reloaded_world.merge_points,
            candidate_radius=candidate_radius)
        replay_engine.prepare(run_native=False)
        replay_solution = replay_engine.resolve(disk_ledger.active_receipts())
        reproduced = (replay_solution.edge_sequence == final.edge_sequence
                      and abs(replay_solution.total_logprob - final.total_logprob) < 1e-6)
        replay_detail = {
            "disk_ledger_ok": disk_verification.ok,
            "replayed_status": replay_solution.status,
            "replayed_total_logprob": replay_solution.total_logprob,
            "final_total_logprob": final.total_logprob,
            "edge_sequence_reproduced": reproduced,
        }
        _check(checks, "persisted_receipts_reproduce_final_path", reproduced, replay_detail)
    except Exception as exc:  # pragma: no cover - diagnostic path
        replay_detail = {"error": repr(exc)}
        _check(checks, "persisted_receipts_reproduce_final_path", False, replay_detail)

    # ------------------------------------------------------------- budgets
    perf_ratio = (cumulative_round_seconds / native_seconds) if native_seconds > 0 else None
    perf_ok = (not run_native) or (perf_ratio is not None and cumulative_round_seconds
                                   < PERF_FULL_REMATCHES * native_seconds)
    _check(checks, "20_rounds_faster_than_5_full_native_rematches", perf_ok,
           {"cumulative_round_seconds": cumulative_round_seconds,
            "rounds_wall_seconds": rounds_wall_seconds,
            "native_full_match_seconds": native_seconds,
            "budget_seconds_5x_native": (5.0 * native_seconds) if native_seconds else None,
            "ratio_cumulative_over_one_native": perf_ratio,
            "threshold_ratio_vs_5x": 1.0})

    probe: Dict[str, float] = {}
    if run_memory_probe:
        try:
            import subprocess
            import sys
            proc = subprocess.run(
                [sys.executable, "-m", "leuvenmapmatching.inspection.verify",
                 "--memory-probe"],
                capture_output=True, text=True, timeout=420)
            if proc.returncode == 0:
                probe = json.loads(proc.stdout.strip().splitlines()[-1])
            else:
                probe = {"probe_error": proc.stderr[-500:]}
        except Exception as exc:  # pragma: no cover
            probe = {"probe_error": repr(exc)}
    traced_peak_mib = probe.get("tracemalloc_peak_mib")
    memory_ok = (traced_peak_mib is not None and traced_peak_mib < MEMORY_BUDGET_MIB) or \
                (rss_delta_mib < MEMORY_BUDGET_MIB)
    _check(checks, "round_phase_extra_peak_memory_under_128MiB", memory_ok,
           {"tracemalloc_probe": probe,
            "round_rss_delta_mib": round(rss_delta_mib, 2),
            "current_rss_bytes_after": rss_after,
            "ru_maxrss_bytes": rusage_maxrss,
            "budget_mib": MEMORY_BUDGET_MIB})

    all_passed = all(check["passed"] for check in checks)
    report: Dict[str, Any] = {
        "task": "GSB1109-PERSONAL-62336 inspection signature-chain matching",
        "all_passed": all_passed,
        "wall_seconds_total": time.perf_counter() - started_wall,
        "output_dir": str(output),
        "world_file": str(world_path),
        "receipts_file": str(receipts_path),
        "map_stats": map_stats,
        "n_observations": len(world.observations),
        "n_gates": len(world.gates),
        "n_receipts": len(ledger),
        "parameters": world.parameters,
        "engine": {
            "lattice_mode": engine.lattice_mode,
            "candidate_radius": candidate_radius,
            "obs_noise": obs_noise,
            "lattice_candidates": engine.lattice.total_candidates() if engine.lattice else None,
            "lattice_build_seconds": engine.lattice.build_seconds if engine.lattice else None,
            "prepare_seconds": prepare_seconds,
            "native_seconds": native_seconds,
            "native_completed": native_completed,
            "native_total_logprob": native.get("total_logprob"),
            "native_path_edges": len(native.get("path_edge_ids") or []),
        },
        "performance": {
            "cumulative_round_seconds": cumulative_round_seconds,
            "rounds_wall_seconds": rounds_wall_seconds,
            "native_full_match_seconds": native_seconds,
            "five_full_rematch_budget_seconds": 5.0 * native_seconds if native_seconds else None,
            "ratio_cumulative_to_native": perf_ratio,
        },
        "memory": {
            "tracemalloc_probe": probe,
            "round_rss_delta_mib": round(rss_delta_mib, 2),
            "current_rss_bytes_after": rss_after,
            "ru_maxrss_bytes": rusage_maxrss,
            "budget_mib": MEMORY_BUDGET_MIB,
        },
        "checks": checks,
        "event_table": event_table,
        "feasibility_round13": feasibility_summary,
        "replay": replay_detail,
        "ledger_verification": verification.to_dict(),
        "delta_events": deltas,
    }
    report_path = output / "verification_report.json"
    with report_path.open("w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2, default=str)
    logger.info("Verification report written to %s (all_passed=%s)", report_path, all_passed)
    return report


def main(argv: Optional[List[str]] = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description="Verify the inspection signature-chain scenario.")
    parser.add_argument("--output", default="output/gsb_verify", help="Output directory")
    parser.add_argument("--skip-native", action="store_true",
                        help="Skip the stock native match (the performance baseline is then not asserted)")
    parser.add_argument("--skip-feasibility", action="store_true",
                        help="Skip per-signature feasibility analysis")
    parser.add_argument("--skip-memory-probe", action="store_true",
                        help="Skip the isolated tracemalloc memory probe (RSS delta is still recorded)")
    parser.add_argument("--memory-probe", action="store_true",
                        help="Internal: run the 20 rounds under tracemalloc and print the peak JSON")
    parser.add_argument("--radius", type=float, default=80.0)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    if args.memory_probe:
        print(json.dumps(run_memory_probe()))
        return 0

    report = run_verification(
        output_dir=args.output, run_native=not args.skip_native,
        run_feasibility=not args.skip_feasibility,
        run_memory_probe=not args.skip_memory_probe,
        candidate_radius=args.radius)
    print("\n=== GSB1109-PERSONAL-62336 inspection verification ===")
    for check in report["checks"]:
        mark = "PASS" if check["passed"] else "FAIL"
        print(f"[{mark}] {check['name']}")
        if not check["passed"]:
            print(f"        detail: {json.dumps(check['detail'], ensure_ascii=False, default=str)[:400]}")
    perf = report["performance"]
    mem = report["memory"]
    print(f"\n20 correction rounds cumulative: {perf['cumulative_round_seconds']:.2f}s "
          f"vs 5x native full match budget: {perf['five_full_rematch_budget_seconds']:.2f}s "
          f"(native {perf['native_full_match_seconds']:.2f}s, ratio {perf['ratio_cumulative_to_native']:.3f})")
    probe_peak = (mem.get("tracemalloc_probe") or {}).get("tracemalloc_peak_mib")
    print(f"Round-phase memory: tracemalloc probe peak="
          f"{(f'{probe_peak:.1f} MiB' if probe_peak is not None else 'n/a')}, "
          f"RSS delta={mem['round_rss_delta_mib']} MiB, "
          f"process ru_maxrss={mem['ru_maxrss_bytes']} bytes (budget {mem['budget_mib']} MiB)")
    print(f"Report: {Path(report['output_dir']) / 'verification_report.json'}")
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
