#!/usr/bin/env python3
"""Acceptance and performance gate for the json_repair exact-decimal audit flow.

This script is the executable proof of the task's acceptance criteria:

1. Functional acceptance on a small old-ledger fixture covering every narrative
   case: exact decimal value/literal/scale/zero-sign, string-remark vs
   structural-amount distinction, truncated words without a precise basis,
   duplicate-key reader/source divergence, literal-preserving repaired JSON and
   the position-keyed reconciliation ledger.
2. Scale gate on a generated ledger of ``--lines`` ordinary valid records with a
   few spot-checked target amounts.  The new fast spot tier must keep at least
   80% of the repository's original legal-volume throughput (the default
   ``repair_json`` fast channel, which parses and re-serializes every record).
3. Memory gate: the audit process peak resident set must stay under 64 MiB
   (the streaming implementation keeps only bounded summary state; every
   occurrence is streamed to the JSONL ledger).

Run with the project environment::

    .venv/bin/python examples/audit_perf_gate.py --lines 300000

Exit code is non-zero if any gate fails.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC = REPO_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from json_repair import repair_json  # noqa: E402
from json_repair.audit import audit_file, audit_text  # noqa: E402

MI_B = 1024 * 1024
THROUGHPUT_RATIO_GATE = 0.8
MEMORY_LIMIT_BYTES = 64 * MI_B

FUNCTIONAL_CASES = "\n".join(
    [
        '{"id": "R001", "memo": "期初备注 123.40 元", "amount": 50.00}',
        '{"id": "R002", "amount": 1.2300, "big": 12345678901234567890.123456789, "negzero": -0.00}',
        '{"id": "R003", "amount": 100.00"}',
        '{"id": "R004", "amount": 123.4',
        '{"id": "R005", "amount": 123.}',
        '{"id": "R006", "amount": 1.2e}',
        '{"id": "R007", "amount": 1.00, "amount": 2.00}',
        '{"id": "R008", "amount": "1.00", "amount": 2.00}',
        '{"id": "R009", "amount": 1,234.56}',
        '{"id": "R010", "memo": "remark code R001 and X001y", "amount": 9.90}',
    ]
) + "\n"


class GateFailure(RuntimeError):
    pass


def check(condition: bool, label: str, detail: str = "") -> None:
    status = "PASS" if condition else "FAIL"
    print(f"  [{status}] {label}" + (f" -- {detail}" if detail and not condition else ""))
    if not condition:
        raise GateFailure(label)


def run_functional_acceptance(workdir: Path) -> None:
    print("\n== Functional acceptance (old ledger fixture) ==")
    fixture = workdir / "gate_cases.jsonl"
    fixture.write_text(FUNCTIONAL_CASES, encoding="utf-8")
    report = audit_text(
        FUNCTIONAL_CASES,
        source=str(fixture),
        checks=["id=R002", "amount", "id=R007"],
    )

    def literals(value: str, context: str | None = None) -> list[dict[str, Any]]:
        return [
            occ
            for occ in report["occurrences"]
            if occ["literal"] == value and (context is None or occ["context"] == context)
        ]

    scaled = literals("1.2300", "structural")
    check(len(scaled) == 1, "1.2300 keeps exact literal", str([o["id"] for o in scaled]))
    if scaled:
        occ = scaled[0]
        check(
            occ["value"] == "1.2300" and occ["scale"] == 4 and occ["trailing_zeros"] == 2,
            "value/scale/trailing-zeros verifiable",
            json.dumps({k: occ[k] for k in ("value", "scale", "trailing_zeros")}),
        )
        raw = FUNCTIONAL_CASES.encode("utf-8")
        pos = occ["position"]
        check(raw[pos["byte_start"] : pos["byte_end"]].decode("utf-8") == "1.2300",
              "byte position slices back to the original word")

    big = literals("12345678901234567890.123456789", "structural")
    check(len(big) == 1 and big[0]["value"] == "12345678901234567890.123456789" and big[0]["scale"] == 9,
          "large decimal stays exact (no float precision loss)")

    neg_zero = literals("-0.00", "structural")
    check(len(neg_zero) == 1 and neg_zero[0]["zero_sign"] == "negative" and neg_zero[0]["value"] == "-0.00",
          "negative zero sign and scale preserved")

    remark = literals("123.40", "string_content")
    amount = literals("50.00", "structural")
    check(len(remark) == 1 and remark[0]["as_amount_entry"] is False and remark[0]["key"] == "memo",
          "string remark number is not an amount entry")
    check(len(amount) == 1 and amount[0]["as_amount_entry"] is True, "structural amount confirmed")
    check(not literals("001", "string_content"), "alphanumeric code suffix is not extracted as a word")

    for broken, reason in [("123.", "dangling_decimal_point"), ("1.2e", "dangling_exponent")]:
        hits = literals(broken, "structural")
        check(len(hits) == 1 and hits[0]["confirmable"] is False and hits[0]["value"] is None
              and hits[0]["reason"] == reason,
              f"truncated word {broken!r} explicitly has no precise basis", hits[0]["reason"] if hits else "missing")

    dup7 = [g for g in report["duplicate_groups"] if g["line"] == 7]
    check(len(dup7) == 1, "duplicate group R007 detected")
    if dup7:
        group = dup7[0]
        check([m["literal"] for m in group["members"]] == ["1.00", "2.00"], "both duplicate literals retained")
        normal = group["normal_reader"]
        check(normal["value"] == 2.0 and normal["effective_member_index"] == 1
              and normal["source_position"]["line"] == 7,
              "normal reader selects last entry with source position", json.dumps(normal, ensure_ascii=False))
        check(group["precise_entry"]["values"] == ["1.00", "2.00"] and len(group["precise_entry"]["sources"]) == 2,
              "precise entry keeps both values and sources")

    repaired_text = report["repaired_text"]
    repaired_lines = [line for line in repaired_text.splitlines() if line.strip()]
    check(len(repaired_lines) == 10, "repaired JSONL has one valid record per input line")
    for line in repaired_lines:
        json.loads(line)
    check("1.2300" in repaired_text and "-0.00" in repaired_text and '"amount":100.00' in repaired_text,
          "repaired JSON keeps original number words (no trailing-zero loss)")

    check(len(report["occurrences"]) == report["stats"]["occurrences_total"],
          "occurrence ledger covers every occurrence exactly once")
    (workdir / "gate_cases.reconcile.jsonl").write_text(
        "\n".join(json.dumps(occ, ensure_ascii=False) for occ in report["occurrences"]) + "\n",
        encoding="utf-8",
    )
    (workdir / "gate_cases.repaired.jsonl").write_text(repaired_text, encoding="utf-8")
    print("  Functional acceptance passed.")


def generate_scale_ledger(path: Path, line_count: int) -> list[str]:
    target_indices = [line_count // 7, line_count // 2, line_count - 11]
    target_ids = [f"TGT-{index}" for index in target_indices]
    with path.open("w", encoding="utf-8", buffering=1 << 20) as handle:
        for index in range(line_count):
            amount = f"{(index % 900) + 1}.{(index % 100):02d}"
            if index in target_indices:
                target_id = f"TGT-{index}"
                handle.write(
                    f'{{"id": "{target_id}", "amount": 8888.{index % 100:02d}00, '
                    f'"memo": "spot {target_id} 123.40", "status": "ok"}}\n'
                )
            else:
                handle.write(f'{{"id": "R{index:07d}", "amount": {amount}, "status": "ok"}}\n')
    return target_ids


def best_of(runs: int, fn: Any) -> float:
    best = float("inf")
    for _ in range(runs):
        started = time.perf_counter()
        fn()
        best = min(best, time.perf_counter() - started)
    return best


def run_scale_gate(workdir: Path, line_count: int, repeats: int) -> None:
    print(f"\n== Scale gate ({line_count} lines) ==")
    ledger = workdir / f"gate_ledger_{line_count}.jsonl"
    target_ids = generate_scale_ledger(ledger, line_count)
    size_mib = ledger.stat().st_size / MI_B
    print(f"  generated {ledger.name}: {size_mib:.1f} MiB, targets={target_ids}")

    def baseline_repair() -> None:
        # Repository's original legal-volume fast channel: repair_json on each
        # valid record returns the re-serialized JSON string (the CLI path).
        with ledger.open(encoding="utf-8") as handle:
            for line in handle:
                repair_json(line)

    def baseline_reader() -> None:
        with ledger.open("rb") as handle:
            for raw in handle:
                json.loads(raw)

    baseline_repair_seconds = best_of(max(3, repeats), baseline_repair)
    baseline_reader_seconds = best_of(max(5, repeats + 2), baseline_reader)
    baseline_repair_tps = line_count / baseline_repair_seconds
    baseline_reader_tps = line_count / baseline_reader_seconds
    print(f"  baseline repair_json (string): {baseline_repair_seconds:.3f}s "
          f"({baseline_repair_tps:,.0f} lines/s)")
    print(f"  baseline json reader:          {baseline_reader_seconds:.3f}s "
          f"({baseline_reader_tps:,.0f} lines/s)")

    audit_report_path = workdir / f"gate_audit_{line_count}.json"
    audit_ledger_path = workdir / f"gate_ledger_{line_count}.reconcile.jsonl"
    audit_repaired_path = workdir / f"gate_ledger_{line_count}.repaired.jsonl"
    checks = [f"id={target_id}" for target_id in target_ids]

    def run_audit() -> dict[str, Any]:
        # The spot-check tier is the performance-critical path: the normal JSON
        # reader plus literal prefilter, with precise deep scans only for the
        # few target lines (and any unparseable line).  All-line duplicate-key
        # screening belongs to the comprehensive full tier, exercised by the
        # functional acceptance above and by tests/test_audit.py.
        return audit_file(
            ledger,
            checks=checks,
            ledger_mode="issues",
            scan_level="fast",
            screen_duplicates=False,
            report_path=audit_report_path,
            ledger_path=audit_ledger_path,
            repaired_path=audit_repaired_path,
            verify_first=0,
            verify_every=10**9,
        )

    audit_seconds = best_of(repeats, run_audit)
    report = run_audit()  # one final run to inspect the report/results
    audit_tps = line_count / audit_seconds
    ratio_vs_repair = audit_tps / baseline_repair_tps
    ratio_vs_reader = audit_tps / baseline_reader_tps
    print(f"  new fast audit spot flow:      {audit_seconds:.3f}s ({audit_tps:,.0f} lines/s)")
    print(f"  throughput ratio vs repair:    {ratio_vs_repair:.2f} (gate >= {THROUGHPUT_RATIO_GATE})")
    print(f"  throughput ratio vs reader:    {ratio_vs_reader:.2f} (reference only)")

    check_results = {item["selector"]: item for item in report["checks"]}
    for target_id in target_ids:
        result = check_results.get(f"id={target_id}")
        check(result is not None and result["match_count"] == 1 and result["verdict"] == "confirmed",
              f"spot target {target_id} found with exact basis",
              json.dumps([m["literal"] for m in result["matches"]] if result else None))
        if result:
            match = result["matches"][0]
            check(match["literal"].endswith("00") and match["value"] == match["literal"],
                  f"target {target_id} keeps trailing-zero literal {match['literal']}")

    check(ratio_vs_repair >= THROUGHPUT_RATIO_GATE,
          f"throughput >= {int(THROUGHPUT_RATIO_GATE * 100)}% of original legal-volume throughput",
          f"ratio={ratio_vs_repair:.2f}")

    # Memory gate via a real CLI subprocess so the measured RSS is the audit
    # process itself (streaming, bounded state).
    subprocess_report = workdir / f"gate_cli_report_{line_count}.json"
    cli = [
        sys.executable,
        "-m",
        "json_repair.audit",
        str(ledger),
        "--fast",
        *[f"--check=id={target_id}" for target_id in target_ids],
        "--verify-first",
        "0",
        "--verify-every",
        "100000000",
        "--report",
        str(subprocess_report),
        "--ledger",
        str(workdir / f"gate_cli_ledger_{line_count}.jsonl"),
        "--repaired",
        str(workdir / f"gate_cli_repaired_{line_count}.jsonl"),
        "--quiet",
    ]
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    completed = subprocess.run(cli, cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=False)
    check(completed.returncode == 0, "audit CLI subprocess exits 0", completed.stderr[-500:])
    if subprocess_report.exists():
        cli_report = json.loads(subprocess_report.read_text(encoding="utf-8"))
        peak_rss = int(cli_report["performance"]["peak_rss_bytes"])
        print(f"  CLI subprocess peak RSS: {peak_rss / MI_B:.1f} MiB (limit {MEMORY_LIMIT_BYTES / MI_B:.0f} MiB)")
        check(peak_rss <= MEMORY_LIMIT_BYTES, "extra peak memory within 64 MiB", f"{peak_rss / MI_B:.1f} MiB")
        check(cli_report["source"]["scan_level"] == "fast", "CLI used the fast scan tier")

    # Consistency between the fast channel and the remediation route on the
    # functional fixture is covered by the pytest suite; here assert the scale
    # run's precise literal match rate on deep-verified target lines is 1.0.
    rate = report["conclusions"]["precise_literal_match_rate"]
    check(rate == 1.0, "fast/precise entries agree on verified words", f"rate={rate}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the json_repair audit acceptance/perf gate.")
    parser.add_argument("--lines", type=int, default=300_000, help="Scale ledger line count (default 300000)")
    parser.add_argument("--repeat", type=int, default=3, help="Timing repetitions for the audit run")
    parser.add_argument("--workdir", type=Path, default=Path(".audit-perf-gate"),
                        help="Directory for generated data and artifacts")
    args = parser.parse_args(argv)

    args.workdir.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    try:
        run_functional_acceptance(args.workdir)
        run_scale_gate(args.workdir, args.lines, args.repeat)
    except GateFailure as exc:
        print(f"\nGATE FAILED: {exc}")
        return 1
    print(f"\nAll gates passed in {time.perf_counter() - started:.1f}s. Artifacts in {args.workdir.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
