#!/usr/bin/env python3
"""Independent acceptance checks for the GSB1109-PERSONAL-63326 deliverables."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORKSPACE = HERE.parent
sys.path.insert(0, str(WORKSPACE))

from batch_reconcile import ReconciliationStore  # noqa: E402

OUT = HERE / "out"
DB = OUT / "reconcile.sqlite"
checks: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    checks.append((name, bool(ok), detail if not ok else ""))


def main() -> int:
    demo = OUT / "summary.json"
    if not demo.exists():
        import demo as demo_module

        demo_module.main([])
    summary = json.loads(demo.read_text(encoding="utf-8"))
    with ReconciliationStore(DB) as store:
        sample1 = store.get_receipt("SAMPLE-1")
        check(
            "sample-1 details 4+6 and control 10",
            sample1 is not None
            and sample1.detail_total == 10
            and sample1.control_total == 10
            and [r.amount for r in store.query_final("SAMPLE-1")] == [4, 6],
            str(sample1),
        )
        sample2 = store.get_receipt("SAMPLE-2")
        check(
            "sample-2 independently confirmed",
            sample2 is not None and sample2.receipt_no != sample1.receipt_no,
            str(sample2),
        )
        check(
            "same display number, distinct batch keys",
            summary["sample_1"]["display_batch_no"]
            == summary["sample_2"]["display_batch_no"]
            and summary["sample_1"]["batch_key"] != summary["sample_2"]["batch_key"],
        )
        sample3 = summary["sample_3"]
        check(
            "foreign control never confirms third batch",
            sample3["status"] != "confirmed"
            and store.get_receipt("SAMPLE-3") is None
            and [r.amount for r in store.query_staging("SAMPLE-3")] == [1, 2],
            json.dumps(sample3, ensure_ascii=False),
        )
        sample4 = summary["sample_4"]
        check(
            "control 9 reports delta -1 and stays open",
            sample4["status"] == "discrepancy"
            and sample4["delta"] == -1
            and sample4["receipt_no"] is None
            and "not passed" in sample4["message"],
            json.dumps(sample4, ensure_ascii=False),
        )
        check(
            "details remain queryable after discrepancy",
            [r.amount for r in store.query_staging("SAMPLE-4")] == [4, 6],
        )
        resumed = summary["sample_5_resumed"]
        replay = summary["sample_5_replay"]
        receipts = store._conn.execute(
            "SELECT COUNT(*) FROM receipts WHERE batch_key='SAMPLE-5'"
        ).fetchone()[0]
        check(
            "interrupted batch resumes and does not reissue receipt",
            resumed["status"] == "confirmed"
            and replay["status"] == "duplicate_skipped"
            and receipts == 1
            and replay["receipt_no"] == resumed["receipt_no"],
            f"resumed={resumed['status']} replay={replay['status']} receipts={receipts}",
        )
        many = summary["sample_6_many"]
        check(
            "large detail streamed without full in-memory buffering",
            many["status"] == "confirmed"
            and summary["sample_6_first_rows"] == [[1, 1], [2, 2], [3, 3]]
            and summary["sample_6_peak_observed"] == [2000, 2000],
            json.dumps(summary["sample_6_peak_observed"]),
        )
        for batch in ("SAMPLE-1", "SAMPLE-2", "SAMPLE-4", "SAMPLE-5", "SAMPLE-6"):
            verification = store.verify(batch)
            check(
                f"{batch} final ledger matches completed result set",
                verification.ok,
                json.dumps(verification.as_dict(), ensure_ascii=False),
            )
        verification3 = store.verify("SAMPLE-3")
        check(
            "unconfirmed batch has no final records",
            verification3.ok and verification3.final.row_count == 0,
            json.dumps(verification3.as_dict(), ensure_ascii=False),
        )

    with sqlite3.connect(DB) as raw:
        control_mismatch = raw.execute(
            "SELECT COUNT(*) FROM control_observations "
            "WHERE accepted=1 AND expected_batch_key != received_batch_key"
        ).fetchone()[0]
        check("no control accepted across batch keys", control_mismatch == 0)

    report = {
        "ok": all(ok for _, ok, _ in checks),
        "passed": sum(1 for _, ok, _ in checks if ok),
        "total": len(checks),
        "checks": [
            {"name": name, "ok": ok, "detail": detail} for name, ok, detail in checks
        ],
    }
    (OUT / "verification.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    for name, ok, detail in checks:
        print(
            f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else "")
        )
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
