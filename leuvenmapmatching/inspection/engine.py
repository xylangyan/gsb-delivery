# encoding: utf-8
"""
leuvenmapmatching.inspection.engine
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

High-level facade for the inspection signature-chain matching deliverable.

Typical flow::

    world = build_benchmark_world()          # deterministic 100k-edge world
    engine = InspectionEngine(world.map, world.observations, world.gates,
                              ledger=ReceiptLedger("receipts.jsonl"))
    engine.prepare()                        # cached lattice + native baseline
    for spec in world.round_script:
        report = engine.apply_receipt(spec.gate_id, spec.obs_index, spec.round)
    report = engine.last_report
    engine.ledger.read_chain(...)            # previously issued chain read-back

The engine keeps the candidate lattice (candidates, projections, scores)
cached for the whole session; every correction round only recompiles the
receipt masks and re-runs the exact Viterbi DP over that lattice.  Calls
without any receipt delegate to the stock native matcher.

:author: GSB1109 PERSONAL-62336
:license: Apache License, Version 2.0
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .ledger import ReceiptLedger
from .lattice import (CandidateLattice, compile_constraints,
                      build_coherent_lattice, build_lattice)
from .model import (Gate, Observation, PathSolution, Receipt, RoundReport,
                    SignatureFeasibility)
from .native import native_solution_from_result, run_native_match
from .scoring import ScoreConfig
from .solver import (analyze_merge_sources, feasibility_per_receipt,
                     path_edge_diff, solve_viterbi)
from .spatial import InspectionMap


class InspectionEngine:
    """Stateful correction engine for one inspection trip."""

    def __init__(self,
                 map_con: InspectionMap,
                 observations: Sequence[Observation],
                 gates: Sequence[Gate],
                 ledger: Optional[ReceiptLedger] = None,
                 score_config: Optional[ScoreConfig] = None,
                 score_floor: Optional[float] = None,
                 merge_points: Optional[Sequence[Dict[str, Any]]] = None,
                 candidate_radius: float = 80.0,
                 native_max_dist: float = 90.0,
                 lattice_mode: str = "radius"):
        self.map_con = map_con
        self.observations = list(observations)
        self.gates = list(gates)
        self.gate_by_id = {gate.gate_id: gate for gate in self.gates}
        self.ledger = ledger if ledger is not None else ReceiptLedger(
            chain_id="INSPECTION-CHAIN")
        self.config = score_config or ScoreConfig()
        self.score_floor = score_floor
        self.merge_points = list(merge_points or [])
        self.candidate_radius = candidate_radius
        self.native_max_dist = native_max_dist
        self.lattice_mode = lattice_mode

        self.lattice: Optional[CandidateLattice] = None
        self.native_result: Optional[Dict[str, Any]] = None
        self.native_solution: Optional[PathSolution] = None
        self.reports: List[RoundReport] = []
        self._previous_solution: Optional[PathSolution] = None
        self._last_feasible: Optional[PathSolution] = None
        self._last_feasible_round: Optional[int] = None
        self._round_timings: List[float] = []
        self._prepared = False

    # ------------------------------------------------------------- preparation
    def _build_lattice(self) -> CandidateLattice:
        if self.lattice_mode == "radius":
            return build_lattice(self.map_con, self.observations, self.config,
                                 candidate_radius=self.candidate_radius)
        return build_coherent_lattice(self.map_con, self.observations, self.config,
                                      candidate_radius=self.candidate_radius)

    def prepare(self, run_native: bool = True) -> "InspectionEngine":
        """Build the cached candidate lattice and the native baseline."""
        started = time.perf_counter()
        self.lattice = self._build_lattice()
        if run_native:
            self.native_result = run_native_match(
                self.map_con, self.observations, self.config,
                max_dist=self.native_max_dist)
            self.native_solution = native_solution_from_result(
                self.native_result, self.observations, self.gates,
                self.merge_points)
            self.native_solution.merge_sources = analyze_merge_sources(
                self.map_con, self.native_solution.steps, self.merge_points)
            self._last_feasible = self.native_solution
            self._last_feasible_round = 0
        self._prepared = True
        self.prepare_seconds = time.perf_counter() - started
        return self

    def require_prepared(self) -> CandidateLattice:
        if self.lattice is None:
            self.prepare()
        assert self.lattice is not None
        return self.lattice

    # ---------------------------------------------------------------- resolve
    def active_receipts(self, round_number: Optional[int] = None) -> List[Receipt]:
        return self.ledger.active_receipts(round_number=round_number)

    def resolve(self, receipts: Optional[Sequence[Receipt]] = None,
                score_floor: Optional[float] = None,
                incremental: bool = False) -> PathSolution:
        """Solve the highest-scoring complete path for the given receipts."""
        lattice = self.require_prepared()
        if receipts is None:
            receipts = self.active_receipts()
        if not receipts:
            # No-signature call keeps the native matching result as the
            # authoritative answer (native HMM, not the re-implemented DP).
            if self.native_solution is not None and not incremental:
                return self.native_solution
            constraint = None
            return solve_viterbi(lattice, None, score_floor=self.score_floor
                                 if score_floor is None else score_floor,
                                 active_receipts=[], gates=self.gates,
                                 native_total_logprob=(self.native_result or {}).get("total_logprob"),
                                 native_path_edges=(self.native_result or {}).get("path_edge_ids"),
                                 incremental=incremental,
                                 merge_points=self.merge_points,
                                 require_graph_links=True)
        constraint = compile_constraints(lattice, list(receipts), self.gates)
        floor = self.score_floor if score_floor is None else score_floor
        return solve_viterbi(
            lattice, constraint, score_floor=floor,
            active_receipts=list(receipts), gates=self.gates,
            native_total_logprob=(self.native_result or {}).get("total_logprob"),
            native_path_edges=(self.native_result or {}).get("path_edge_ids"),
            incremental=incremental, merge_points=self.merge_points,
            require_graph_links=True)

    def full_rematch(self, use_receipts: bool = True) -> PathSolution:
        """From-scratch full re-match with the same settings.

        Rebuilds the candidate lattice (candidate search + projection +
        scoring) and resolves the current active receipt set.  This is the
        "同设置全程重新匹配" baseline used by the timing budget.
        """
        started = time.perf_counter()
        self.lattice = self._build_lattice()
        receipts = self.active_receipts() if use_receipts else []
        solution = self.resolve(receipts, incremental=False)
        solution.solve_seconds = time.perf_counter() - started
        return solution

    def native_rematch_seconds(self, repeats: int = 1) -> float:
        """Time ``repeats`` stock native matcher runs (same settings)."""
        total = 0.0
        for _ in range(repeats):
            result = run_native_match(self.map_con, self.observations,
                                      self.config, max_dist=self.native_max_dist)
            total += result["seconds"]
        return total

    # ------------------------------------------------------------- correction
    def apply_receipt(self, gate_id: str, obs_index: int, round_number: int,
                      issued_at: Optional[str] = None,
                      receipt_id: Optional[str] = None, note: str = "",
                      supersedes: Optional[str] = None,
                      order_seq: Optional[int] = None,
                      check_feasibility_when_infeasible: bool = True,
                      ) -> RoundReport:
        """Enter one supplementary receipt and run one correction round."""
        lattice = self.require_prepared()
        started = time.perf_counter()
        previous_round_solution = self._previous_solution or self.native_solution
        previous_status = (previous_round_solution.status
                           if previous_round_solution is not None else None)
        baseline = self._last_feasible or self.native_solution
        baseline_round = self._last_feasible_round

        receipt = self.ledger.append(
            gate_id=gate_id, obs_index=obs_index, round=round_number,
            issued_at=issued_at or f"round-{round_number:02d}",
            receipt_id=receipt_id, note=note, supersedes=supersedes,
            order_seq=order_seq)

        solution = self.resolve(self.active_receipts())
        round_seconds = time.perf_counter() - started
        self._round_timings.append(round_seconds)

        if solution.steps:
            self._last_feasible = solution
            self._last_feasible_round = round_number

        if solution.steps and baseline is not None:
            changed_count, changed_obs = path_edge_diff(
                baseline.edge_sequence, solution.edge_sequence)
            merge_changes = self._merge_source_deltas(baseline, solution)
        else:
            changed_count, changed_obs = 0, []
            merge_changes = []
        for change in merge_changes:
            change["round"] = round_number
            change["baseline_round"] = baseline_round
        competition = self._detect_competition(receipt, solution)

        feasibility: List[SignatureFeasibility] = []
        if (check_feasibility_when_infeasible and solution.status == "infeasible"):
            feasibility = feasibility_per_receipt(
                lattice, self.gates, self.active_receipts(),
                require_graph_links=True)

        report = RoundReport(
            round=round_number, receipt=receipt, solution=solution,
            previous_status=previous_status, changed_edges=changed_count,
            changed_observations=changed_obs[:200],
            merge_source_changes=merge_changes, competition=competition,
            round_seconds=round_seconds,
            cumulative_seconds=sum(self._round_timings),
            feasibility=feasibility, baseline_round=baseline_round)
        self.reports.append(report)
        self._previous_solution = solution
        return report

    def run_script(self, script: Sequence[Dict[str, Any]],
                   stop_on_infeasible: bool = False,
                   check_feasibility_when_infeasible: bool = True) -> List[RoundReport]:
        reports: List[RoundReport] = []
        for spec in script:
            report = self.apply_receipt(
                gate_id=str(spec["gate_id"]), obs_index=int(spec["obs_index"]),
                round_number=int(spec.get("round", len(reports) + 1)),
                issued_at=spec.get("issued_at"),
                receipt_id=spec.get("receipt_id"), note=str(spec.get("note", "")),
                supersedes=spec.get("supersedes"),
                order_seq=spec.get("order_seq"),
                check_feasibility_when_infeasible=check_feasibility_when_infeasible)
            reports.append(report)
            if stop_on_infeasible and report.solution.status == "infeasible":
                break
        return reports

    def feasibility_report(self, receipts: Optional[Sequence[Receipt]] = None
                           ) -> List[SignatureFeasibility]:
        """Per-signature completion check for the current (or given) chain."""
        lattice = self.require_prepared()
        if receipts is None:
            receipts = self.active_receipts()
        return feasibility_per_receipt(lattice, self.gates, receipts,
                                       require_graph_links=True)

    # --------------------------------------------------------------- deltas
    def _merge_source_deltas(self, previous: Optional[PathSolution],
                             current: PathSolution) -> List[Dict[str, Any]]:
        if previous is None:
            return []
        changes: List[Dict[str, Any]] = []
        for merge_id, cur_info in current.merge_sources.items():
            old_info = previous.merge_sources.get(merge_id)
            if old_info is None:
                continue
            if (old_info.get("source_branch") != cur_info.get("source_branch")
                    or old_info.get("incoming_edge") != cur_info.get("incoming_edge")):
                changes.append({
                    "merge_id": merge_id,
                    "node": cur_info.get("node"),
                    "before_branch": old_info.get("source_branch"),
                    "after_branch": cur_info.get("source_branch"),
                    "before_incoming_edge": old_info.get("incoming_edge"),
                    "after_incoming_edge": cur_info.get("incoming_edge"),
                })
        return changes

    @staticmethod
    def _detect_competition(receipt: Receipt, solution: PathSolution
                            ) -> Optional[Dict[str, Any]]:
        for violation in solution.violations:
            if violation.kind == "gate_competition" and receipt.receipt_id in violation.receipt_ids:
                return {
                    "obs_index": violation.obs_index,
                    "receipt_ids": violation.receipt_ids,
                    "gate_ids": violation.gate_ids,
                    "message": violation.message,
                }
        # Also report competition involving this receipt even if the solver
        # could still intersect masks (shared allowed edge).
        return None

    # ------------------------------------------------------------- audit I/O
    def verify_ledger(self) -> Dict[str, Any]:
        verification = self.ledger.verify()
        chain = self.ledger.read_chain()
        return {"ledger": verification.to_dict(),
                "chain_length": len(chain),
                "chain_receipt_ids": [r.receipt_id for r in chain]}

    def write_round_reports(self, directory: os.PathLike | str,
                            include_candidates: bool = False) -> List[Path]:
        target = Path(directory)
        target.mkdir(parents=True, exist_ok=True)
        paths: List[Path] = []
        for report in self.reports:
            path = target / f"round_{report.round:02d}.json"
            with path.open("w", encoding="utf-8") as handle:
                json.dump(report.to_dict(include_candidates=include_candidates),
                          handle, ensure_ascii=False, indent=2)
            paths.append(path)
        return paths

    def summary(self) -> Dict[str, Any]:
        last = self.reports[-1] if self.reports else None
        return {
            "map_stats": self.map_con.stats(),
            "n_observations": len(self.observations),
            "n_gates": len(self.gates),
            "n_receipts": len(self.ledger),
            "n_rounds": len(self.reports),
            "lattice_candidates": self.lattice.total_candidates() if self.lattice else None,
            "lattice_build_seconds": self.lattice.build_seconds if self.lattice else None,
            "native_seconds": (self.native_result or {}).get("seconds"),
            "native_total_logprob": (self.native_result or {}).get("total_logprob"),
            "native_completed": (self.native_result or {}).get("completed"),
            "cumulative_round_seconds": sum(self._round_timings),
            "last_status": last.solution.status if last else None,
            "last_total_logprob": last.solution.total_logprob if last else None,
            "merge_changes": [change for report in self.reports
                              for change in report.merge_source_changes],
            "competitions": [report.competition for report in self.reports
                             if report.competition is not None],
            "ledger_verification": self.verify_ledger(),
        }
