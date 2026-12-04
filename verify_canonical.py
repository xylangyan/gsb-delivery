#!/usr/bin/env python3
"""End-to-end verification for the GSB1109-PERSONAL-60023 canonical package.

Runs the real ``fixwidth.parse_lines`` path (the workspace pyfixwidth install)
for:

* the XH + two-spaces vs XH + two-letters contrast (native ``None`` for both,
  only the original blank passes the sign);
* every selected layout in the recovered minimum plan (raw bytes + field
  classifications + true vacuum);
* the minimum common-switch plan and the all-minimum-plan cell certification;
* the unsatisfiable H deadlock report;
* the 4-line block repeated 1,000,000 times (symbolic count + lazy receipt
  segment) with a small-N brute-force cross-check.

Writes ``out/recovery_result.json`` and ``out/verification.txt`` and exits
non-zero if any asserted conclusion fails.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from fixwidth import parse_lines  # noqa: E402
from rollrecover.core import classify_slice, evaluate_sign, parse_cell  # noqa: E402
from rollrecover.model import load_package  # noqa: E402
from rollrecover.solver import solve_package  # noqa: E402
from rollrecover.compressed import analyze_block, brute_force_expanded_count  # noqa: E402
from rollrecover.solver import Checker  # noqa: E402

logging.getLogger("fixwidth").setLevel(logging.ERROR)

FIXTURES = ROOT / "fixtures" / "canonical"
OUT = ROOT / "out"

XH_SIGN_SLOT_SPEC = [(2, "str", "mark"), (2, "int", "value")]


def xh_contrast() -> dict:
    cases = []
    for name, raw in (
        ("XH followed by two spaces", b"XH  "),
        ("XH followed by two letters (ZZ)", b"XHZZ"),
    ):
        native = dict(next(parse_lines([raw], XH_SIGN_SLOT_SPEC, type_errors="ignore")))
        tail_class, tail_value, tail_error = classify_slice(raw[2:4], "int")
        verdict = evaluate_sign(
            raw,
            {"marker": "XH", "slot_span": [2, 4], "slot_type": "int", "expect_empty": True},
        )
        cases.append(
            {
                "case": name,
                "raw_hex": raw.hex(),
                "raw_ascii": raw.decode("ascii"),
                "native_parse_lines_type_errors_ignore": native,
                "tail_2bytes_hex": raw[2:4].hex(),
                "tail_classification": tail_class,
                "tail_converted_value": tail_value,
                "tail_error": tail_error,
                "sign_verdict": verdict.to_dict(),
            }
        )
    return {
        "layout": "sign-slot check spec [(2,str,mark),(2,int,value)] via real parse_lines",
        "cases": cases,
        "conclusion": (
            "Both native rows show value=None under type_errors='ignore'. The spaces case is a "
            "true original blank (all 0x20) and passes the signed-empty rule; the letter case is "
            "a bad int field whose ignore-suppressed None is still a bad field and fails the sign."
        ),
    }


def layout_evidence(pkg, result_dict) -> list[dict]:
    """Re-parse every line under plan 0's selected version with real parse_lines."""
    plan0 = result_dict["plans"][0]
    version_by_roll = {r["roll_id"]: r["versions"] for r in plan0["rolls"]}
    rows = []
    for roll in pkg.rolls:
        if roll.is_block:
            continue
        versions = version_by_roll[roll.id]
        for line, version in zip(roll.lines, versions):
            native, reports = parse_cell(line.raw, version)
            rows.append(
                {
                    "roll_id": roll.id,
                    "machine": roll.machine,
                    "line": line.index,
                    "role": line.role,
                    "selected_layout": version,
                    "raw_hex": line.raw.hex(),
                    "raw_ascii": line.raw.decode("ascii", errors="replace"),
                    "native_parse_lines_ignore": native,
                    "fields": [r.to_dict() for r in reports],
                }
            )
    return rows


def run() -> int:
    OUT.mkdir(exist_ok=True)
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), detail))
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail else ""))

    canonical_pkg = load_package(FIXTURES / "package.json")
    canonical = solve_package(canonical_pkg)
    cd = canonical.to_dict()

    conflict_pkg = load_package(FIXTURES / "conflict_package.json")
    conflict = solve_package(conflict_pkg)
    kd = conflict.to_dict()

    big = canonical_pkg.roll_by_id("R_BIG")
    block = analyze_block(big, checker=Checker(), receipt_range=(3_999_997, 4_000_000))
    bd = block.to_dict()
    brute2 = brute_force_expanded_count(big, 2, Checker())
    brute3 = brute_force_expanded_count(big, 3, Checker())

    xh = xh_contrast()
    evidence = layout_evidence(canonical_pkg, cd)

    # ---- assertions over the recovered conclusions ----
    check("canonical package feasible", canonical.feasible)
    check(
        "minimum objective common=1 independent=1",
        cd["objective"]["common_switch_count"] == 1
        and cd["objective"]["independent_switch_count"] == 1,
        json.dumps(cd["objective"]),
    )
    check("exactly two minimum plans (R_AMB initial layout ambiguity)", cd["objective"]["minimum_plan_count"] == 2)

    plan_rolls = {r["roll_id"]: r for r in cd["plans"][0]["rolls"]}
    check("R12A stays layout A", plan_rolls["R12A"]["versions"] == ["A"] * 6)
    check("R12B stays layout A", plan_rolls["R12B"]["versions"] == ["A"] * 6)
    check("RXG stays layout B (XG34 only B)", plan_rolls["RXG"]["versions"] == ["B"] * 5)
    check(
        "RS1 switches A->B at H line 3 under cohort H-SW",
        plan_rolls["RS1"]["versions"] == ["A", "A", "B", "B", "B", "B", "B", "B"]
        and any(t["pos"] == 3 and t["to"] == "B" and t["kind"] == "h" for t in plan_rolls["RS1"]["transitions"]),
    )
    check(
        "RS2 defers at H and uses its independent sign at line 8",
        plan_rolls["RS2"]["versions"] == ["A"] * 7 + ["B", "B", "B"]
        and any(t["pos"] == 8 and t["kind"] == "independent" for t in plan_rolls["RS2"]["transitions"]),
    )

    amb = next(c for c in cd["certified_cells"] if c["roll_id"] == "R_AMB" and c["line"] == 1)
    check(
        "R_AMB neutral cell ambiguous across the two minimum plans",
        amb["layouts_selected_in_minimum_plans"] == ["A", "B"] and amb["layout_certified"] is False,
        json.dumps([(f["layout"], f["field"], f["values_across_minimum_plans"]) for f in amb["fields"]], ensure_ascii=False),
    )

    xh_space = xh["cases"][0]
    xh_letters = xh["cases"][1]
    check(
        "XH+spaces native None but raw blank passes sign",
        xh_space["native_parse_lines_type_errors_ignore"]["value"] is None
        and xh_space["tail_classification"] == "blank"
        and xh_space["sign_verdict"]["valid"] is True,
    )
    check(
        "XH+letters native None but bad number fails sign",
        xh_letters["native_parse_lines_type_errors_ignore"]["value"] is None
        and xh_letters["tail_classification"] == "bad"
        and xh_letters["sign_verdict"]["valid"] is False,
    )

    check("conflict package unsatisfiable", conflict.feasible is False)
    codes = [c["code"] for c in kd["conflicts"]]
    check("conflict report contains H_PROCEDURE_DEADLOCK", "H_PROCEDURE_DEADLOCK" in codes, str(codes))
    deadlock = next(c for c in kd["conflicts"] if c["code"] == "H_PROCEDURE_DEADLOCK")
    check(
        "deadlock names associated rolls RS1/RS2 and original field 30394232",
        set(deadlock["rolls"]) == {"RS1", "RS2"}
        and any(f.get("raw_hex") == "30394232" for f in deadlock["fields"] if "raw_hex" in f),
    )

    check(
        "block symbolic minimum is 2N-1 = 1999999 for N=1e6",
        bd["minimum_total_switches"] == 1_999_999,
        str(bd["switch_formula"].get("evaluated_minimum_total")),
    )
    check(
        "block handled without expansion (4 accesses, 4 template lines vs 4e6 logical)",
        bd["lazy_guard"]["receipt_line_accesses"] == 4
        and bd["lazy_guard"]["expanded"] is False
        and bd["logical_length"] == 4_000_000,
    )
    receipt_globals = [p["global_index"] for p in bd["receipt_example"]["parsed"]]
    check(
        "deep receipt segment maps to last copy offsets 0..3",
        receipt_globals == [3_999_997, 3_999_998, 3_999_999, 4_000_000]
        and [p["copy"] for p in bd["receipt_example"]["parsed"]] == [999_999] * 4,
    )
    check(
        "symbolic formula matches brute-force expansion for N=2,3",
        brute2 == 3 and brute3 == 5,
        f"brute N2={brute2} N3={brute3}; DP values 3/5",
    )

    artifact = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "tool": "rollrecover (workspace pyfixwidth parse_lines)",
        "xh_contrast": xh,
        "canonical": cd,
        "canonical_block_R_BIG": bd,
        "conflict": kd,
        "layout_verification_plan0": evidence,
        "checks": [{"name": n, "passed": ok, "detail": d} for n, ok, d in checks],
    }
    (OUT / "recovery_result.json").write_text(
        json.dumps(artifact, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    (OUT / "verification.txt").write_text(render_text(artifact), encoding="utf-8")

    write_cell_csv(cd, bd)

    failed = [n for n, ok, _ in checks if not ok]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} checks passed")
    print(f"wrote {OUT / 'recovery_result.json'}")
    print(f"wrote {OUT / 'verification.txt'}")
    return 1 if failed else 0


def write_cell_csv(canonical_dict: dict, block_dict: dict) -> None:
    import csv

    with (OUT / "cell_certification.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            [
                "roll_id", "machine", "shift", "line", "role", "line_raw_hex",
                "layouts_selected_in_minimum_plans", "layout_certified",
                "layout", "field", "dtype", "byte_start", "byte_end",
                "field_raw_hex", "classifications", "values_across_minimum_plans",
                "provable", "provable_value",
            ]
        )
        for cell in canonical_dict["certified_cells"]:
            for f in cell["fields"]:
                writer.writerow(
                    [
                        cell["roll_id"], cell["machine"], cell["shift"] or "", cell["line"],
                        cell["role"], cell["raw_hex"],
                        "|".join(cell["layouts_selected_in_minimum_plans"]),
                        cell["layout_certified"], f["layout"], f["field"], f["dtype"],
                        f["byte_range"][0], f["byte_range"][1], f["raw_hex"],
                        "|".join(f["classifications"]),
                        json.dumps(f["values_across_minimum_plans"], ensure_ascii=False, default=str),
                        f["provable"],
                        json.dumps(f["provable_value"], ensure_ascii=False, default=str)
                        if f["provable_value"] is not None else "",
                    ]
                )

    with (OUT / "block_receipt.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            ["global_index", "copy", "offset_in_block", "raw_hex", "selected_layout",
             "alignment", "native_value", "field_evidence"]
        )
        for p in block_dict.get("receipt_example", {}).get("parsed", []):
            writer.writerow(
                [
                    p["global_index"], p["copy"], p["offset_in_block_1based"], p["raw_hex"],
                    p["selected_layout"], p.get("alignment", ""),
                    json.dumps(p["native_parse_lines_ignore"], ensure_ascii=False, default=str),
                    json.dumps(p["field_evidence"], ensure_ascii=False, default=str),
                ]
            )


def render_text(artifact: dict) -> str:
    lines: list[str] = []
    lines.append("GSB1109-PERSONAL-60023 roll layout recovery — verification evidence")
    lines.append("=" * 72)
    lines.append("")
    lines.append("XH contrast (real parse_lines, type_errors='ignore')")
    lines.append("-" * 72)
    for c in artifact["xh_contrast"]["cases"]:
        lines.append(
            f"  {c['case']}: raw={c['raw_hex']} ({c['raw_ascii']!r}) "
            f"native={c['native_parse_lines_type_errors_ignore']} "
            f"tail={c['tail_2bytes_hex']} class={c['tail_classification']} "
            f"sign_valid={c['sign_verdict']['valid']}"
        )
        lines.append(f"    verdict: {c['sign_verdict']['reason']}")
    lines.append("")
    canon = artifact["canonical"]
    obj = canon["objective"]
    lines.append("Canonical minimum plan")
    lines.append("-" * 72)
    lines.append(
        f"  feasible={canon['feasible']} common_switches={obj['common_switch_count']} "
        f"independent_switches={obj['independent_switch_count']} minimum_plans={obj['minimum_plan_count']}"
    )
    for plan in canon["plans"]:
        lines.append(f"  plan #{plan['plan_index']}:")
        for r in plan["rolls"]:
            tr = ", ".join(f"L{t['pos']}:{t['from']}->{t['to']}({t['kind']})" for t in r["transitions"]) or "no switches"
            lines.append(f"    {r['roll_id']:6s} {''.join(r['versions'])}  {tr}")
    lines.append("")
    lines.append("Per-cell certification across all minimum plans")
    lines.append("-" * 72)
    for cell in canon["certified_cells"]:
        if cell["role"] != "parcel" and cell["layout_certified"]:
            continue
        tag = "CERTIFIED" if cell["layout_certified"] and all(f["provable"] for f in cell["fields"]) else "AMBIGUOUS"
        lines.append(
            f"  [{tag}] {cell['roll_id']} L{cell['line']} raw={cell['raw_hex']} "
            f"layouts={cell['layouts_selected_in_minimum_plans']}"
        )
        for f in cell["fields"]:
            vals = f["values_across_minimum_plans"]
            lines.append(
                f"      {f['layout']}.{f['field']} span={f['byte_range']} raw={f['raw_hex']} "
                f"class={f['classifications']} values={vals} provable={f['provable']}"
            )
    lines.append("")
    blk = artifact["canonical_block_R_BIG"]
    lines.append("Compressed block R_BIG (4-line block x 1,000,000)")
    lines.append("-" * 72)
    lines.append(f"  {blk['switch_formula']}")
    lines.append(f"  minimum_total_switches={blk['minimum_total_switches']} lazy={blk['lazy_guard']}")
    if blk.get("receipt_example"):
        lines.append("  receipt segment " + str(blk["receipt_example"]["requested_range_1based"]))
        for p in blk["receipt_example"]["parsed"]:
            lines.append(
                f"    g={p['global_index']} copy={p['copy']} off={p['offset_in_block_1based']} "
                f"raw={p['raw_hex']} layout={p['selected_layout']} native={p['native_parse_lines_ignore']}"
            )
    lines.append("")
    conf = artifact["conflict"]
    lines.append("Unsatisfiable package report")
    lines.append("-" * 72)
    lines.append(f"  feasible={conf['feasible']}")
    for c in conf["conflicts"]:
        lines.append(f"  [{c['code']}] rolls={c['rolls']}")
        lines.append(f"    restriction: {c['restriction']}")
        lines.append(f"    detail: {c['detail']}")
        for f in c["fields"]:
            if "a_field" in f:
                lines.append(
                    f"    field L{f['line']} raw={f['raw_hex']}: "
                    f"A {f['a_field']['name']}={f['a_field']['converted_value']} ({f['a_field']['classification']}) | "
                    f"B {f['b_field']['name']} class={f['b_field']['classification']} ({f['b_field']['error']})"
                )
            else:
                lines.append(f"    meta: {f}")
    lines.append("")
    lines.append("Checks")
    lines.append("-" * 72)
    for c in artifact["checks"]:
        lines.append(f"  [{'PASS' if c['passed'] else 'FAIL'}] {c['name']}")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    raise SystemExit(run())
