#!/usr/bin/env python3
"""Independent acceptance check for the merged-anchor handover reader.

Two modes:

* Synthetic (default): builds the canonical old/new workbooks (including a
  200000 x 100 merged region with a hidden anchor and the split/overlap/lost
  cases) and runs every acceptance clause end to end.  This is the reproducible
  evidence script for GSB1109-PERSONAL-62307.

* Real workbooks: pass ``--old`` and ``--new`` (the two actual handover
  workbooks).  The script then cross-checks small windows against an
  independent openpyxl + raw-XML readback, probes the 48 MiB window peak in a
  fresh interpreter, checks adjacent-window determinism and source integrity,
  and prints the old/new reconciliation with pending-review items.

Exit code 0 means every enforced clause passed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
TESTS = REPO / "tests"
for path in (str(SRC), str(TESTS)):
    if path not in sys.path:
        sys.path.insert(0, path)

import openpyxl  # noqa: E402

from excelplumber.errors import CorruptFileError, PendingReviewError, SourceError  # noqa: E402
from excelplumber.window import WindowReader, query_window  # noqa: E402
from excelplumber.reconcile import reconcile_workbooks, resolve_correction  # noqa: E402
from excelplumber.corrections import apply_mapped_correction  # noqa: E402
from native_oracle import assert_window_matches_oracle, merge_rects  # noqa: E402

LIMIT_48_MIB = 48 * 1024 * 1024
results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, evidence: str = "") -> bool:
    results.append((name, bool(ok), evidence))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {evidence}" if evidence else ""))
    return bool(ok)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def signature(query) -> tuple:
    return tuple(
        (c.address, c.value, c.anchor_address, c.status, c.pending_review, c.merge_ref)
        for c in query.cells
    )


def memory_probe(path: Path, sheet: str, ref: str, repeat: int = 12) -> dict:
    proc = subprocess.run(
        [sys.executable, str(REPO / "scripts" / "memory_probe.py"),
         str(path), sheet, ref, str(repeat)],
        capture_output=True, text=True, cwd=str(REPO),
    )
    if proc.returncode != 0:
        raise RuntimeError(f"memory probe failed: {proc.stderr[-800:]}")
    return json.loads(proc.stdout.strip().splitlines()[-1])


def check_source_integrity(paths: list[Path]) -> None:
    for path in paths:
        before = sha256(path)
        with WindowReader(path) as reader:
            _ = reader.sheet_names
        wb = openpyxl.load_workbook(path, read_only=True)
        try:
            _ = wb.sheetnames
        finally:
            wb.close()
        after = sha256(path)
        check(f"source intact and native-reopenable: {path.name}", before == after)


# ---------------------------------------------------------------------------
# Synthetic full scenario
# ---------------------------------------------------------------------------

def run_synthetic(workdir: Path) -> int:
    from handover_fixtures import build_pair, CORRECTION_NEW_TEXT

    pair = build_pair(workdir)
    c = pair.constants
    print(f"built pair in {workdir}")
    print(f"  old={pair.old_path}")
    print(f"  new={pair.new_path}")
    print(f"  stress={pair.stress_path}")

    # 1. Deep windows resolve the hidden far-away anchor with display values.
    with WindowReader(pair.old_path) as r:
        q_old = r.window(c["giant_sheet"], c["old_deep_window"])
        a_old = r.cell(c["giant_sheet"], c["old_giant_anchor"])
    check(
        "old deep window shows hidden anchor value",
        all(x.value == c["header_text"] and x.anchor_address == c["old_deep_anchor"]
            for x in q_old.cells) and a_old.hidden_row and a_old.is_anchor,
        f"{len(q_old.cells)} cells at {c['old_deep_window']} -> {c['old_deep_anchor']}",
    )

    with WindowReader(pair.new_path) as r:
        q_new = r.window(c["giant_sheet"], c["new_deep_window"])
        a_new = r.cell(c["giant_sheet"], c["new_giant_anchor"])
    check(
        "new deep window follows inserted-row shifted anchor",
        all(x.value == c["header_text"] and x.anchor_address == c["new_deep_anchor"]
            for x in q_new.cells) and a_new.anchor_address == c["new_giant_anchor"],
        f"{c['new_deep_window']} -> {c['new_deep_anchor']}",
    )

    # 2. Independent native readback comparison on a sweep.
    sweep = [
        (pair.old_path, c["giant_sheet"], c["old_deep_window"]),
        (pair.new_path, c["giant_sheet"], c["new_deep_window"]),
        (pair.old_path, c["mapping_sheet"], "B2:D2"),
        (pair.new_path, c["mapping_sheet"], "H5:K8"),
        (pair.new_path, c["mapping_sheet"], "B8:F8"),
    ]
    oracle_ok = True
    detail = []
    for path, sheet, ref in sweep:
        with WindowReader(path) as r:
            q = r.window(sheet, ref)
        try:
            assert_window_matches_oracle(q, path, sheet)
            detail.append(f"{path.name}!{ref}=ok")
        except AssertionError as exc:
            oracle_ok = False
            detail.append(f"{path.name}!{ref}=MISMATCH {exc}")
    check("windows match independent native complete readback", oracle_ok, "; ".join(detail))

    # 3. Memory cap in a fresh interpreter.
    probe = memory_probe(pair.stress_path, c["giant_sheet"], c["old_deep_window"], repeat=12)
    peak = probe["tracemalloc_peak_mib"] * 1024 * 1024
    check(
        "small-window extra peak <= 48 MiB on 200k x 100 merge",
        peak <= LIMIT_48_MIB,
        f"tracemalloc peak={probe['tracemalloc_peak_mib']} MiB, "
        f"rss_hwm={probe['rss_high_water_mib']} MiB, first={probe['first_address']} "
        f"anchor={probe['first_anchor']}",
    )

    # 4. Adjacent switching cold/warm determinism and stable errors.
    refs = [f"K{100000 + i}:K{100001 + i}" for i in range(20)]
    cold = {ref: signature(query_window(pair.old_path, c["giant_sheet"], ref)) for ref in refs}
    with WindowReader(pair.old_path) as r:
        warm_fwd = {ref: signature(r.window(c["giant_sheet"], ref)) for ref in refs}
        warm_back = {ref: signature(r.window(c["giant_sheet"], ref)) for ref in reversed(refs)}
    check("adjacent windows cold==warm forward/reverse",
          all(warm_fwd[k] == cold[k] and warm_back[k] == cold[k] for k in refs))

    err_msgs: set[str] = set()
    with WindowReader(pair.old_path) as r:
        for _ in range(5):
            try:
                r.window(c["giant_sheet"], "A1:B")
            except CorruptFileError as exc:
                err_msgs.add(str(exc))
        for _ in range(5):
            try:
                r.window("不存在的表", "A1")
            except SourceError as exc:
                err_msgs.add(str(exc).split(";")[0])
    check("repeated bad queries raise identical errors", len(err_msgs) == 2,
          f"{len(err_msgs)} distinct stable messages")

    # 5. Reconciliation old<->new classification.
    report = reconcile_workbooks(pair.old_path, pair.new_path)
    summary = report.to_dict()["summary"]
    expected_relations = {
        "shifted": 3, "same": 3, "split": 1, "overlap": 1,
        "unmapped": 1, "new_only": 1,
    }
    check("reconcile classifies shift/split/overlap/lost/new-only",
          summary["by_relation"] == expected_relations and summary["pending_review"] == 3,
          json.dumps(summary, ensure_ascii=False))
    plan = resolve_correction(pair.old_path, pair.new_path, c["giant_sheet"], "K100000")
    check("deep correction routes old A1 -> new A6 verified",
          plan.actionable and plan.target.anchor_address == c["new_giant_anchor"],
          f"{plan.relation}/{plan.review} target={plan.target.anchor_address if plan.target else None}")
    split_plan = resolve_correction(pair.old_path, pair.new_path, c["mapping_sheet"], "B5")
    check("split correction stays pending with both new positions",
          (not split_plan.actionable)
          and [p.anchor_address for p in split_plan.candidates] == ["B8", "D8"])

    # 6. Correction write-back lands on the verified new anchor and propagates.
    corrected = workdir / "corrected_new.xlsx"
    result = apply_mapped_correction(
        pair.old_path, pair.new_path, c["giant_sheet"], "K100000",
        CORRECTION_NEW_TEXT, corrected,
    )
    with WindowReader(corrected) as r:
        fixed_q = r.window(c["giant_sheet"], c["new_deep_window"])
        fixed_a = r.cell(c["giant_sheet"], c["new_giant_anchor"])
    check("mapped correction lands on A6 and displays through deep window",
          result.target_address == "A6" and fixed_a.value == CORRECTION_NEW_TEXT
          and all(x.value == CORRECTION_NEW_TEXT for x in fixed_q.cells),
          f"wrote {corrected.name} target={result.target_address}")
    wb = openpyxl.load_workbook(corrected, read_only=True, data_only=True)
    try:
        native_a6 = wb[c["giant_sheet"]]["A6"].value
    finally:
        wb.close()
    check("corrected copy reopens natively with new anchor value",
          native_a6 == CORRECTION_NEW_TEXT, f"openpyxl A6={native_a6!r}")

    # 7. Sources remain byte-identical and openable.
    check_source_integrity([pair.old_path, pair.new_path, pair.stress_path])
    return 0 if all(ok for _, ok, _ in results) else 1


# ---------------------------------------------------------------------------
# Real workbook mode
# ---------------------------------------------------------------------------

def largest_merge_sheet(path: Path) -> tuple[str, tuple[int, int, int, int]] | None:
    with WindowReader(path) as r:
        best = None
        for meta in r.sheets():
            info = r.sheet_info(meta.name)  # triggers the lazy XML structure scan
            for rect in info.merges:
                area = (rect[2] - rect[0] + 1) * (rect[3] - rect[1] + 1)
                if best is None or area > best[0]:
                    best = (area, info.name, rect)
        if best is None:
            return None
        return best[1], best[2]


def run_real(old: Path, new: Path | None, workdir: Path, report_out: Path | None) -> int:
    for path in [old] + ([new] if new else []):
        info = largest_merge_sheet(path)
        print(f"{path.name}: largest merge {info}")
        if info is None:
            check(f"{path.name} has merged regions", False, "no mergeCell declarations")
            continue
        sheet, (r1, c1, r2, c2) = info
        # A tiny 2x2 window near the depth midpoint of the largest merge.
        mr = r1 + max(1, (r2 - r1) // 2)
        mc = min(c1 + max(0, (c2 - c1) // 2), c2 - 1)
        ref = f"{_col(mc)}{mr + 1}:{_col(mc + 1)}{mr + 2}"
        with WindowReader(path) as r:
            q = r.window(sheet, ref)
        try:
            assert_window_matches_oracle(q, path, sheet)
            oracle_ok = True
        except AssertionError as exc:
            oracle_ok = False
            print("  oracle mismatch:", exc)
        check(f"{path.name} deep window matches native readback", oracle_ok, f"{sheet}!{ref}")

        probe = memory_probe(path, sheet, ref, repeat=6)
        peak = probe["tracemalloc_peak_mib"] * 1024 * 1024
        check(f"{path.name} window peak <= 48 MiB", peak <= LIMIT_48_MIB,
              f"peak={probe['tracemalloc_peak_mib']} MiB rss={probe['rss_high_water_mib']}")

        refs = [f"{_col(mc)}{mr + i}:{_col(mc + 1)}{mr + 1 + i}" for i in range(8)]
        cold = {x: signature(query_window(path, sheet, x)) for x in refs}
        with WindowReader(path) as r:
            warm = {x: signature(r.window(sheet, x)) for x in refs}
        check(f"{path.name} adjacent switches deterministic", cold == warm)
        check_source_integrity([path])

    if new is not None:
        try:
            report = reconcile_workbooks(old, new)
        except SourceError as exc:
            print(f"reconcile skipped: {exc}")
            print("Hint: pass sheet pairing via reconcile_workbooks(old, new, "
                  "sheets={'old_sheet': 'new_sheet'}) or the Python API.")
            check("reconciliation report produced", False, str(exc))
            return 0 if all(ok for _, ok, _ in results) else 1
        payload = report.to_dict()
        if report_out:
            report_out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print("reconciliation summary:", json.dumps(payload["summary"], ensure_ascii=False))
        for m in report.pending:
            print(f"  PENDING {m.relation}: old={[p.anchor_address for p in m.old]} "
                  f"new={[p.anchor_address for p in m.new]} reasons={m.reasons}")
        check("reconciliation report produced", isinstance(payload["mappings"], list),
              f"{len(payload['mappings'])} mappings, {len(report.pending)} pending")
    return 0 if all(ok for _, ok, _ in results) else 1


def _col(index0: int) -> str:
    letters = ""
    n = index0 + 1
    while n:
        n, rem = divmod(n - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--old", type=Path, default=None, help="old actual handover workbook")
    ap.add_argument("--new", type=Path, default=None, help="new actual handover workbook")
    ap.add_argument("--workdir", type=Path, default=None, help="directory for synthetic fixtures/outputs")
    ap.add_argument("--report-out", type=Path, default=None, help="write reconcile JSON report here")
    args = ap.parse_args(argv)

    if args.old is None:
        workdir = args.workdir or Path(tempfile.mkdtemp(prefix="ep-acceptance-"))
        workdir.mkdir(parents=True, exist_ok=True)
        return run_synthetic(workdir)
    if not args.old.is_file():
        print(f"old workbook not found: {args.old}", file=sys.stderr)
        return 2
    workdir = args.workdir or Path(tempfile.mkdtemp(prefix="ep-acceptance-real-"))
    workdir.mkdir(parents=True, exist_ok=True)
    return run_real(args.old, args.new, workdir, args.report_out)


if __name__ == "__main__":
    raise SystemExit(main())
