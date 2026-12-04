#!/usr/bin/env python3
"""End-to-end verification for the optional PysonDB query index.

Runs every scenario described in the task brief and writes a small JSON
report that compares the indexed answer against the original plain
``getByQuery`` answer in both value content and occurrence order, together
with versioning, ticket, shift/delete and interrupted-update recovery checks.

Usage:
    .venv/bin/python scripts/query_index_check.py [--out query_index_check.json]
                                                  [--workdir DIR]

The script exits non-zero if any comparison fails.  It only uses the public
``pysondb`` API.
"""

import argparse
import copy
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parent.parent
if str(WORKSPACE) not in sys.path:
    sys.path.insert(0, str(WORKSPACE))

from pysondb import JsonDatabase, QueryIndex, read_ticket  # noqa: E402
from pysondb.query_index import canonical_key  # noqa: E402


FIVE_LEDGERS = [
    {"id": 1, "x": True},
    {"id": 2, "x": 1},
    {"id": 3, "x": 1.0},
    {"id": 4, "x": None},
    {"id": 5},
]

DEEP_DOCS = [
    {"id": 101, "kind": "deep",
     "top": {"b": 2, "a": {"items": [1, 3], "q": "z"}}},
    {"id": 102, "kind": "deep",
     "top": {"a": {"q": "z", "items": [True, 3.0]}, "b": 2}},
    {"id": 103, "kind": "deep",
     "top": {"a": {"items": [3, 1], "q": "z"}, "b": 2}},
]


def write_ledger(path, rows):
    Path(path).write_text(
        json.dumps({"data": rows}, ensure_ascii=False), encoding="utf-8"
    )


def ids(records):
    return [record["id"] for record in records]


def slim(records, fields=None):
    if fields is None:
        return copy.deepcopy(records)
    return [{key: record.get(key, "<absent>") for key in fields} for record in records]


class Report:
    def __init__(self):
        self.checks = []
        self.events = []

    def add_check(self, check_id, description, query, reference, indexed,
                  value_fields=None):
        ref_ids = ids(reference)
        idx_ids = ids(indexed)
        order_match = ref_ids == idx_ids
        values_match = reference == indexed
        entry = {
            "id": check_id,
            "description": description,
            "query": query,
            "reference": {
                "ids": ref_ids,
                "values": slim(reference, value_fields) if value_fields else slim(reference),
            },
            "indexed": {
                "ids": idx_ids,
                "values": slim(indexed, value_fields) if value_fields else slim(indexed),
            },
            "order_match": order_match,
            "values_match": values_match,
            "match": order_match and values_match,
        }
        self.checks.append(entry)
        return entry["match"]

    def event(self, name, **payload):
        self.events.append({"event": name, **payload})


def run(workdir: Path) -> dict:
    report = Report()
    workdir.mkdir(parents=True, exist_ok=True)

    # --- Scenario 1: five ledgers ----------------------------------------
    five_path = workdir / "five.json"
    write_ledger(five_path, FIVE_LEDGERS)
    plain_five = JsonDatabase(str(five_path))
    five_db = JsonDatabase(str(five_path), query_index=True)

    q_one = {"x": 1}
    ref_one = plain_five.getByQuery(q_one)
    idx_one = five_db.getByQuery(q_one)
    ok1 = report.add_check(
        "five_ledgers_x_eq_1",
        "x values true/1/1.0/null/missing; query x=1 keeps first three in order",
        q_one, ref_one, idx_one, value_fields=["id", "x"],
    )

    q_null = {"x": None}
    ref_null = plain_five.getByQuery(q_null)
    idx_null = five_db.getByQuery(q_null)
    ok2 = report.add_check(
        "five_ledgers_x_is_null",
        "query x=null matches only the explicit null row, not the missing field",
        q_null, ref_null, idx_null, value_fields=["id", "x"],
    )

    state = five_db.query_index.ensure_fresh()
    report.event(
        "five_ledger_index_keys",
        numeric_bucket=state["fields"]["x"][canonical_key(1)],
        null_bucket=state["fields"]["x"][canonical_key(None)],
        missing_x=state["missing"]["x"],
    )

    # --- Scenario 2: deep dicts ------------------------------------------
    deep_path = workdir / "deep.json"
    write_ledger(deep_path, DEEP_DOCS)
    plain_deep = JsonDatabase(str(deep_path))
    deep_db = JsonDatabase(str(deep_path), query_index=True)

    deep_query = {"top": {"a": {"q": "z", "items": [True, 3.0]}, "b": 2}}
    ref_deep = plain_deep.getByQuery(deep_query)
    idx_deep = deep_db.getByQuery(deep_query)
    ok3 = report.add_check(
        "deep_dicts_key_order_and_1_vs_true",
        "different dict key order and [1,3] vs [True,3.0] still compare equal",
        deep_query, ref_deep, idx_deep,
    )

    reversed_query = {"top": {"b": 2, "a": {"items": [3, 1], "q": "z"}}}
    ref_rev = plain_deep.getByQuery(reversed_query)
    idx_rev = deep_db.getByQuery(reversed_query)
    ok4 = report.add_check(
        "reversed_array_order_does_not_match",
        "truly reversed array element order must not hit the equal pair",
        reversed_query, ref_rev, idx_rev,
    )

    # --- Scenario 3: correction + old ticket vs current query ------------
    ticket_db_path = workdir / "ticket.json"
    write_ledger(ticket_db_path, FIVE_LEDGERS)
    old_version_copy = workdir / "ticket_v1_snapshot.json"
    shutil.copy(ticket_db_path, old_version_copy)

    ticket_db = JsonDatabase(str(ticket_db_path), query_index=True)
    before = ticket_db.getByQuery({"x": 1})
    ticket_path = workdir / "old_result_ticket.json"
    ticket = ticket_db.issue_query_ticket({"x": 1}, str(ticket_path))

    ticket_db.updateById(3, {"x": 2})
    current_one = ticket_db.getByQuery({"x": 1})
    plain_current = JsonDatabase(str(ticket_db_path)).getByQuery({"x": 1})
    ok5 = report.add_check(
        "after_correction_current_query",
        "third x corrected 1.0 -> 2; current x=1 returns first two rows",
        {"x": 1}, plain_current, current_one, value_fields=["id", "x"],
    )

    old_ticket = read_ticket(str(ticket_path))
    old_snapshot_rows = old_ticket["records"]
    ok6 = report.add_check(
        "old_result_ticket_reads_old_version",
        "the saved ticket still returns the old three rows with old x values",
        {"x": 1}, before, old_snapshot_rows, value_fields=["id", "x"],
    )
    old_plain = JsonDatabase(str(old_version_copy)).getByQuery({"x": 1})
    ok7 = ids(old_plain) == old_ticket["ids"] == [1, 2, 3]
    report.event(
        "ticket_versioning",
        ticket_ids=ticket["ids"],
        ticket_revision=ticket["revision"],
        old_db_snapshot_ids=ids(old_plain),
        incremental_rebuilds=ticket_db.query_index.rebuild_count,
        incremental_updates=ticket_db.query_index.incremental_count,
        correction_used_incremental=ticket_db.query_index.rebuild_count == 1
        and ticket_db.query_index.incremental_count == 1,
    )

    # --- Scenario 4: delete first, row shift, duplicate values -----------
    dup_path = workdir / "dup.json"
    write_ledger(
        dup_path,
        [{"id": i, "x": 1, "name": "row-{0}".format(i)} for i in range(1, 5)],
    )
    dup_plain = JsonDatabase(str(dup_path))
    dup_db = JsonDatabase(str(dup_path), query_index=True)
    dup_db.deleteById(1)
    dup_indexed = dup_db.getByQuery({"x": 1})
    dup_reference = dup_plain.getByQuery({"x": 1})
    ok8 = report.add_check(
        "delete_first_shifts_order_duplicates_survive",
        "after deleting row 1 the three real duplicate-x rows survive in shift order",
        {"x": 1}, dup_reference, dup_indexed, value_fields=["id", "name", "x"],
    )

    # Same shift via a legacy writer while the index is alive but unaware.
    shift_path = workdir / "shift.json"
    write_ledger(shift_path, [{"id": i, "x": 1} for i in range(1, 5)])
    shift_db = JsonDatabase(str(shift_path), query_index=True)
    shift_db.getByQuery({"x": 1})
    rebuilds_before = shift_db.query_index.rebuild_count
    JsonDatabase(str(shift_path)).deleteById(1)
    shift_indexed = shift_db.getByQuery({"x": 1})
    shift_reference = JsonDatabase(str(shift_path)).getByQuery({"x": 1})
    ok9 = report.add_check(
        "unobserved_delete_index_version_rebuild",
        "index that did not run the delete detects the version and rebuilds",
        {"x": 1}, shift_reference, shift_indexed, value_fields=["id", "x"],
    )
    report.event(
        "stale_index_rebuild",
        rebuilds_before=rebuilds_before,
        rebuilds_after=shift_db.query_index.rebuild_count,
    )

    # --- Scenario 5: foreign / wrong-version index ------------------------
    foreign_a = workdir / "foreign_a.json"
    foreign_b = workdir / "foreign_b.json"
    write_ledger(foreign_a, [{"id": 1, "x": "alpha"}, {"id": 2, "x": 1}])
    write_ledger(foreign_b, [{"id": 10, "x": "beta"}, {"id": 11, "x": 42}])
    index_a = QueryIndex(JsonDatabase(str(foreign_a)))
    index_a.query({"x": 1})
    index_b = QueryIndex(JsonDatabase(str(foreign_b)))
    index_b.query({"x": 42})
    shutil.copy(index_b.index_path, index_a.index_path)
    fresh_a = QueryIndex(JsonDatabase(str(foreign_a)))
    foreign_result = fresh_a.query({"x": 1})
    ok10 = ids(foreign_result) == [2] and fresh_a.rebuild_count == 1
    report.event(
        "foreign_index_rejected",
        returned_ids=ids(foreign_result),
        rebuild_count=fresh_a.rebuild_count,
        foreign_b_ids_never_used=[10, 11],
    )

    # --- Scenario 6: interrupted update recovery -------------------------
    recover_path = workdir / "recover.json"
    write_ledger(recover_path, FIVE_LEDGERS)
    recover_db = JsonDatabase(str(recover_path), query_index=True)
    recover_db.getByQuery({"x": 1})
    index_file = Path(str(recover_path) + ".query-index.json")
    torn = index_file.read_text(encoding="utf-8")
    index_file.write_text(torn[: len(torn) // 3], encoding="utf-8")
    recovering = QueryIndex(JsonDatabase(str(recover_path)))
    recovery_status = recovering.recover()
    after_recovery = recovering.query({"x": None})
    temp_path = Path(str(index_file) + ".tmp")
    temp_path.write_text("{\"partial\": ", encoding="utf-8")
    second_recovery = recovering.recover()
    ok11 = (
        recovery_status["recovered"] is True
        and ids(after_recovery) == [4]
        and not temp_path.exists()
        and second_recovery["recovered"] is False
        and ids(recovering.query({"x": 1})) == [1, 2, 3]
    )
    report.event("interrupted_update_recovery", **recovery_status)
    report.event("leftover_temp_cleanup", **second_recovery)

    # --- Timing evidence (informational) ---------------------------------
    timing_path = workdir / "timing.json"
    big_rows = [
        {"id": i, "sku": "SKU-{0:05d}".format(i % 500),
         "stock": i % 7, "hot": i % 37}
        for i in range(3000)
    ]
    write_ledger(timing_path, big_rows)
    timing_plain = JsonDatabase(str(timing_path))
    timing_indexed = JsonDatabase(str(timing_path), query_index=True)
    hot_query = {"hot": 13}
    expected_hot = timing_plain.getByQuery(hot_query)
    assert timing_indexed.getByQuery(hot_query) == expected_hot

    iterations = 200
    start = time.perf_counter()
    for _ in range(iterations):
        timing_plain.getByQuery(hot_query)
    plain_seconds = time.perf_counter() - start

    for _ in range(5):
        timing_indexed.getByQuery(hot_query)
    start = time.perf_counter()
    for _ in range(iterations):
        timing_indexed.getByQuery(hot_query)
    indexed_seconds = time.perf_counter() - start

    report.event(
        "timing_warm_repeated_queries",
        records=len(big_rows),
        iterations=iterations,
        plain_scan_seconds=round(plain_seconds, 4),
        indexed_seconds=round(indexed_seconds, 4),
        speedup=round(plain_seconds / indexed_seconds, 2) if indexed_seconds else None,
        matched_rows=len(expected_hot),
    )

    checks_passed = sum(1 for check in report.checks if check["match"])
    result = {
        "artifact": "pysondb-query-index-comparison",
        "description": "Indexed getByQuery vs original plain getByQuery: values and order.",
        "python": sys.version.split()[0],
        "checks_total": len(report.checks),
        "checks_passed": checks_passed,
        "all_match": checks_passed == len(report.checks) and ok10 and ok11,
        "checks": report.checks,
        "events": report.events,
    }
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="query_index_check.json",
                        help="report JSON path (default: query_index_check.json)")
    parser.add_argument("--workdir", default=None,
                        help="scratch directory (default: a fresh temp dir)")
    args = parser.parse_args(argv)

    if args.workdir:
        workdir = Path(args.workdir).resolve()
        cleanup = False
    else:
        workdir = Path(tempfile.mkdtemp(prefix="pysondb_index_check_"))
        cleanup = True

    try:
        result = run(workdir)
        out_path = Path(args.out).resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(result, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    finally:
        if cleanup:
            shutil.rmtree(workdir, ignore_errors=True)

    print("Wrote comparison report: {0}".format(args.out))
    for check in result["checks"]:
        flag = "PASS" if check["match"] else "FAIL"
        print("  [{0}] {1} (ref ids={2}, idx ids={3})".format(
            flag, check["id"], check["reference"]["ids"], check["indexed"]["ids"]))
    for event in result["events"]:
        if event["event"] == "timing_warm_repeated_queries":
            print("  timing: plain={0}s indexed={1}s speedup={2}x".format(
                event["plain_scan_seconds"], event["indexed_seconds"], event["speedup"]))
        if event["event"] == "interrupted_update_recovery":
            print("  recovery: recovered={0} reason={1}".format(
                event["recovered"], event["reason"]))
    print("ALL MATCH: {0} ({1}/{2} checks)".format(
        result["all_match"], result["checks_passed"], result["checks_total"]))
    return 0 if result["all_match"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
