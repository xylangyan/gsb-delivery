#!/usr/bin/env python3
"""End-to-end demonstration for GSB1109-PERSONAL-63326.

Runs the reconciliation package against either a real MySQL server (when
``--dsn`` is supplied) or the same store-facing logic with scripted result
sets, and writes machine-readable receipts to ``out/``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WORKSPACE))

from batch_reconcile import ReconciliationEngine, ReconciliationStore  # noqa: E402
from batch_reconcile.procedure import call_reconcile  # noqa: E402

OUT = Path(__file__).resolve().parent / "out"


def scenario(store, *, batch_key, display, rows, control, label):
    engine = ReconciliationEngine(store)
    result = engine.reconcile(batch_key, display, rows, [control])
    payload = result.as_dict()
    payload["scenario"] = label
    payload["staging_rows"] = [row.__dict__ for row in store.query_staging(batch_key)]
    payload["verification"] = store.verify(batch_key).as_dict()
    (OUT / f"{label}.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return payload


def run_scripted(store):
    results = {}
    results["sample_1"] = scenario(
        store,
        batch_key="SAMPLE-1",
        display="PO-SHARED",
        rows=[(1, "s1-r1", 4), (2, "s1-r2", 6)],
        control=("SAMPLE-1", "PO-SHARED", 10, 2, True),
        label="sample-1-confirmed",
    )
    results["sample_2"] = scenario(
        store,
        batch_key="SAMPLE-2",
        display="PO-SHARED",
        rows=[(1, "s2-r1", 5), (2, "s2-r2", 5)],
        control=("SAMPLE-2", "PO-SHARED", 10, 2, True),
        label="sample-2-confirmed",
    )
    # A third batch with different contents but the same displayed number.
    # Its control names SAMPLE-2, so it must never confirm SAMPLE-3.
    foreign = ReconciliationEngine(store).reconcile(
        "SAMPLE-3",
        "PO-SHARED",
        [(1, "s3-r1", 1), (2, "s3-r2", 2)],
        [("SAMPLE-2", "PO-SHARED", 10, 2, True)],
    )
    payload = foreign.as_dict()
    payload["scenario"] = "foreign-control-rejected"
    payload["staging_rows"] = [row.__dict__ for row in store.query_staging("SAMPLE-3")]
    (OUT / "sample-3-foreign-control.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    results["sample_3"] = payload

    delta = scenario(
        store,
        batch_key="SAMPLE-4",
        display="PO-SHARED",
        rows=[(1, "s4-r1", 4), (2, "s4-r2", 6)],
        control=("SAMPLE-4", "PO-SHARED", 9, 2, True),
        label="sample-4-total-9",
    )
    results["sample_4"] = delta

    interrupted_engine = ReconciliationEngine(store)
    interrupted_engine.start_batch(
        "SAMPLE-5", "PO-SHARED", [(1, "s5-r1", 4), (2, "s5-r2", 6)]
    )
    interrupted = store.mark_control_interrupted("SAMPLE-5", "control connection lost")
    results["sample_5_interrupted"] = interrupted.as_dict()
    results["sample_5_staging"] = [
        row.__dict__ for row in store.query_staging("SAMPLE-5")
    ]
    resumed = interrupted_engine.resume(
        "SAMPLE-5",
        "PO-SHARED",
        details=[(1, "s5-r1", 4), (2, "s5-r2", 6)],
        controls=[("SAMPLE-5", "PO-SHARED", 10, 2, True)],
    )
    results["sample_5_resumed"] = resumed.as_dict()
    replay = interrupted_engine.resume(
        "SAMPLE-5",
        "PO-SHARED",
        details=[(1, "s5-r1", 4), (2, "s5-r2", 6)],
        controls=[("SAMPLE-5", "PO-SHARED", 10, 2, True)],
    )
    results["sample_5_replay"] = replay.as_dict()

    # A long batch: stage first rows, read them while production continues.
    observed = []

    def many_rows():
        for line in range(1, 2001):
            yield (line, f"m{line}", 1)

    many = ReconciliationEngine(store).reconcile(
        "SAMPLE-6",
        "PO-SHARED",
        many_rows(),
        [("SAMPLE-6", "PO-SHARED", 2000, 2000, True)],
        on_row=lambda row, summary: observed.append((row.line_no, summary.row_count)),
    )
    results["sample_6_many"] = many.as_dict()
    results["sample_6_first_rows"] = observed[:3]
    results["sample_6_peak_observed"] = observed[-1]
    (OUT / "summary.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return results


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=str(OUT / "reconcile.sqlite"))
    parser.add_argument("--dsn", help="host=...;user=...;password=...;database=...")
    args = parser.parse_args(argv)
    OUT.mkdir(parents=True, exist_ok=True)
    db_path = Path(args.db)
    if not args.dsn and db_path.exists():
        db_path.unlink()
    with ReconciliationStore(args.db) as store:
        if args.dsn:
            import pymysql

            params = dict(part.split("=", 1) for part in args.dsn.split(";") if part)
            connection = pymysql.connect(**params)
            try:
                result = call_reconcile(
                    connection,
                    "reconcile_demo",
                    ("SAMPLE-1", 10),
                    batch_key="SAMPLE-1",
                    display_batch_no="PO-SHARED",
                    store=store,
                )
                print(json.dumps(result.as_dict(), ensure_ascii=False, indent=2))
            finally:
                connection.close()
        else:
            results = run_scripted(store)
            print(
                json.dumps(
                    {
                        name: value.get("status")
                        for name, value in results.items()
                        if isinstance(value, dict) and "status" in value
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
