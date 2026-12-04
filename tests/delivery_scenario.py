# encoding: utf-8
"""
Canonical two-reel scripted delivery for the offline cleaning-chain regression.

Reel 甲 (channel ``A``, MySQL dialect):

* the outer delimiter really switches from ``;`` to ``$$`` on line 1;
* its first confirmed SELECT has double quotes that are a **real MySQL string
  literal**; the same block carries a cross-line ``/* ... */`` comment whose
  middle line is a whole-line fake ``DELIMITER ;`` switch that must NOT take
  effect;
* its second statement's real ``$$`` terminator is only half received -- the
  first ``$`` -- and the reel pauses there with the unfinished prefix held.

Reel 乙 (channel ``B``, SQL Server dialect):

* double quotes name a **field** (identifier) under SQL Server rules;
* the outer delimiter stays ``;``;
* while 甲 is paused, 乙 delivers ``SELECT "$$" AS money FROM ledgers;`` where
  ``$$`` is the content of a double-quoted identifier.  It must be booked
  normally by 乙's own dialect/delimiter.

After the pause 甲 resumes: the missing terminator byte completes the second
statement, then a syntactically broken piece is framed and located, then 甲
really switches back to the default ``;`` and its third query is delivered.
The first confirmed 甲 query is also re-sent as the same block and must not be
delivered twice.

Run the audit:  ``.venv/bin/python tests/delivery_scenario.py``
"""

from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mo_sql_parsing.delivery import (  # noqa: E402
    DeliveryRecord,
    Pos,
    RestartableDriver,
    ScriptEvent,
)

A_DIALECT = "mysql"
B_DIALECT = "sqlserver"

# ---------------------------------------------------------------------------
# The two reels as ordered byte/string chunks.  Chunk boundaries are chosen at
# delivery beats; the exhaustive every-byte-boundary equivalence checks live in
# tests/test_delivery_regression.py.
# ---------------------------------------------------------------------------

A_CHUNKS: list[tuple[str, str]] = [
    (
        "A0",
        "DELIMITER $$\n"
        "/* 甲卷跨行注释开始\n"
        "DELIMITER ;\n"
        "假切换行：注释内不得生效\n"
        "*/\n"
        'SELECT "甲卷第一条：双引号里是真文字" AS a_note\n'
        "$$\n",
    ),
    # A2 body plus the FIRST $ of the line-9 "$$" terminator; no newline yet.
    ("A1", "SELECT '甲卷第二条-半结束符验证' AS a_two\n$"),
    # Resumes with the SECOND $ (completing "$$"), the bad piece and its $$.
    ("A2", "$\nSELECT BROKEN , , FROM t_bad\n$$\n"),
    # Real switch back to the default delimiter, then the third query.
    ("A3", "DELIMITER ;\nSELECT 3 AS a_third FROM z\n;\n"),
]

B_CHUNKS: list[tuple[str, str]] = [
    # The opening double quote is its own chunk: B's lexer must carry the
    # quoted-identifier state across the boundary.
    ("B0", 'SELECT "'),
    ("B1", "$$"),
    ('B2', '" AS money FROM ledgers;\n'),
]

CHUNKS: dict[str, str] = dict(A_CHUNKS + B_CHUNKS)

# Interleaved delivery schedule.  Event e1 re-sends the exact A0 block after A1
# (the first confirmed query) has been acknowledged.  Events e3..e5 happen in
# the A2 half-terminator pause window.
CANONICAL_EVENTS: list[ScriptEvent] = [
    ScriptEvent("e0-A0", "A", "A0", "real DELIMITER $$ switch + A1 with fake-switch comment"),
    ScriptEvent("e1-A0-resend", "A", "A0", "same A0 block redelivered after A1 confirmed"),
    ScriptEvent("e2-B0", "B", "B0", "B opens double-quoted identifier"),
    ScriptEvent("e3-A1-half", "A", "A1", "A2 body + first $ of $$; pause"),
    ScriptEvent("e4-B1", "B", "B1", "B identifier bytes containing $$ during A pause"),
    ScriptEvent("e5-B2", "B", "B2", "B closes identifier and terminates with ;"),
    ScriptEvent("e6-A2-resume", "A", "A2", "A resumes: completes $$, delivers bad piece"),
    ScriptEvent("e7-A3-switchback", "A", "A3", "A really switches back to ; and delivers A3"),
]

# Run events [0, CRASH_INDEX) before the simulated restart/recovery.
CRASH_INDEX = 6

# ---------------------------------------------------------------------------
# Hand-written expectations (manual expected trees -- the grammar oracle is the
# bypass single-statement entry, cross-checked in the unittest module).
# ---------------------------------------------------------------------------

A1_SQL = (
    "/* 甲卷跨行注释开始\n"
    "DELIMITER ;\n"
    "假切换行：注释内不得生效\n"
    "*/\n"
    'SELECT "甲卷第一条：双引号里是真文字" AS a_note'
)
A1_TREE = {"select": {"name": "a_note", "value": {"literal": "甲卷第一条：双引号里是真文字"}}}

A2_SQL = "SELECT '甲卷第二条-半结束符验证' AS a_two"
A2_TREE = {"select": {"name": "a_two", "value": {"literal": "甲卷第二条-半结束符验证"}}}

BAD_SQL = "SELECT BROKEN , , FROM t_bad"
BAD_ERROR_LINE = 10
BAD_ERROR_COL = 17  # second comma; ParseException loc=16 inside the frame

A3_SQL = "SELECT 3 AS a_third FROM z"
A3_TREE = {"select": {"name": "a_third", "value": 3}, "from": "z"}

B_SQL = 'SELECT "$$" AS money FROM ledgers'
B_TREE = {"select": {"name": "money", "value": "$$"}, "from": "ledgers"}
B_TERMINATOR_COL = 34  # the ';' of line 1

A_FULL = "".join(text for _, text in A_CHUNKS)
B_FULL = "".join(text for _, text in B_CHUNKS)


def compute_chunk_origins() -> dict[str, Pos]:
    """Original-reel (line, col, byte) anchor of every chunk's first byte."""
    origins: dict[str, Pos] = {}
    for chunks in (A_CHUNKS, B_CHUNKS):
        line = col = 1
        byte = 0
        for chunk_id, text in chunks:
            origins[chunk_id] = Pos(line, col, byte)
            for char in text:
                if char == "\n":
                    line += 1
                    col = 1
                else:
                    col += 1
            byte += len(text.encode("utf-8"))
    return origins


CHUNK_ORIGINS = compute_chunk_origins()


def build_driver(hub_factory=None) -> RestartableDriver:
    kwargs = {} if hub_factory is None else {"hub_factory": hub_factory}
    return RestartableDriver(
        CANONICAL_EVENTS,
        CHUNKS,
        {"A": A_DIALECT, "B": B_DIALECT},
        chunk_origins=CHUNK_ORIGINS,
        **kwargs,
    )


def run_canonical(hub_factory=None) -> RestartableDriver:
    driver = build_driver(hub_factory)
    driver.run()
    driver.flush()
    return driver


def run_to_pause(hub_factory=None) -> RestartableDriver:
    """Deliver only events [0, CRASH_INDEX): A1 confirmed, A2 held on the
    first ``$`` of its ``$$`` terminator, B's $$-identifier query delivered."""
    driver = build_driver(hub_factory)
    driver.run(until_index=CRASH_INDEX)
    return driver


def verify_pause_checkpoint(driver: RestartableDriver) -> None:
    """Mid-script invariant at the A half-terminator pause.

    This is the checkpoint that a cross-reel shared-delimiter implementation
    cannot pass: at this point A's effective delimiter is ``$$`` (switched for
    A only) while B must already have booked its ``;``-terminated query with
    the ``$$`` inside its double-quoted identifier untouched.
    """
    session_a = driver.hub.channels["A"]
    session_b = driver.hub.channels["B"]

    a_queries = _kind_records(session_a.records, "query")
    assert [record.key for record in a_queries] == [A1_SQL], [
        record.key for record in a_queries
    ]
    assert session_a.delimiter == "$$", session_a.delimiter
    assert "AS a_two" in session_a.pending, repr(session_a.pending)
    assert session_a.pending.endswith("$"), repr(session_a.pending[-20:])
    assert session_a.frame_count >= 2  # A1 framed; A2 body scanned into pending

    b_queries = _kind_records(session_b.records, "query")
    assert len(b_queries) == 1, [(r.kind, r.text) for r in session_b.records]
    bq = b_queries[0]
    assert bq.key == B_SQL
    assert bq.delimiter == ";"
    assert bq.tree == B_TREE
    assert bq.start == pos_at_line_col(B_FULL, 1, 1)
    assert (bq.end.line, bq.end.col) == (1, B_TERMINATOR_COL)
    assert session_b.delimiter == ";"
    assert _kind_records(session_b.records, "bad") == []


def run_restart_scenario(driver_cls=RestartableDriver) -> RestartableDriver:
    """Deliver up to the pause/crash point, restart from receipts + journal,
    then deliver the remaining resume events."""
    driver = driver_cls(
        CANONICAL_EVENTS,
        CHUNKS,
        {"A": A_DIALECT, "B": B_DIALECT},
        chunk_origins=CHUNK_ORIGINS,
    )
    driver.run(until_index=CRASH_INDEX)
    driver.restart()
    driver.run()
    driver.flush()
    return driver


def pos_at_line_col(full_text: str, line: int, col: int) -> Pos:
    lines = full_text.split("\n")
    prefix = "\n".join(lines[: line - 1])
    if line > 1:
        prefix += "\n"
    prefix += lines[line - 1][: col - 1]
    return Pos(line, col, len(prefix.encode("utf-8")))


def _kind_records(records: list[DeliveryRecord], kind: str) -> list[DeliveryRecord]:
    return [record for record in records if record.kind == kind]


def verify_canonical(driver: RestartableDriver) -> None:
    """Strict manifest verification of the two-reel script.  Raises
    AssertionError on any mismatch; used by the unittest and by the mutation
    controls that prove the regression has teeth."""
    hub = driver.hub
    session_a = hub.channels["A"]
    session_b = hub.channels["B"]

    assert session_a.dialect == A_DIALECT, session_a.dialect
    assert session_b.dialect == B_DIALECT, session_b.dialect
    assert session_a.delimiter == ";", f"A final delimiter {session_a.delimiter!r}"
    assert session_b.delimiter == ";", f"B delimiter {session_b.delimiter!r}"

    a_switches = _kind_records(session_a.records, "switch")
    # The resend of A0 replays its real switch line at the same original
    # coordinate; the in-comment fake switch never produces a record.
    assert [(r.text, r.start.line, r.start.col, r.delimiter) for r in a_switches] == [
        ("DELIMITER $$", 1, 1, "$$"),
        ("DELIMITER $$", 1, 1, "$$"),
        ("DELIMITER ;", 12, 1, ";"),
    ], [(r.text, r.start) for r in a_switches]
    assert all(r.start.byte == 0 or r.start.line >= 1 for r in a_switches)

    b_switches = _kind_records(session_b.records, "switch")
    assert b_switches == [], f"B must never switch delimiter: {b_switches}"

    a_queries = _kind_records(session_a.records, "query")
    assert len(a_queries) == 3, [(r.receipt_id, r.text) for r in a_queries]
    expected_a = [
        (A1_SQL, 2, 1, 7, 1, "$$", A1_TREE, "A-Q01", pos_at_line_col(A_FULL, 2, 1)),
        (A2_SQL, 8, 1, 9, 1, "$$", A2_TREE, "A-Q02", pos_at_line_col(A_FULL, 8, 1)),
        (A3_SQL, 13, 1, 14, 1, ";", A3_TREE, "A-Q03", pos_at_line_col(A_FULL, 13, 1)),
    ]
    for record, (sql, sl, sc, el, ec, delim, tree, receipt, start_pos) in zip(a_queries, expected_a):
        assert record.text.strip() == sql, (record.text, sql)
        assert record.start == start_pos, (record.start, start_pos)
        assert (record.end.line, record.end.col) == (el, ec), (record.end, (el, ec))
        assert record.delimiter == delim, (record.delimiter, delim)
        assert record.tree == tree, (record.tree, tree)
        assert record.receipt_id == receipt, (record.receipt_id, receipt)
        assert record.dialect == A_DIALECT

    a_bad = _kind_records(session_a.records, "bad")
    assert len(a_bad) == 1, [(r.text, r.error) for r in a_bad]
    bad = a_bad[0]
    assert bad.text.strip() == BAD_SQL
    assert bad.start == pos_at_line_col(A_FULL, BAD_ERROR_LINE, 1)
    assert bad.delimiter == "$$"
    assert bad.error_pos == pos_at_line_col(A_FULL, BAD_ERROR_LINE, BAD_ERROR_COL), bad.error_pos
    assert "Expecting" in (bad.error or ""), bad.error

    a_dups = _kind_records(session_a.records, "duplicate")
    assert len(a_dups) == 1, [(r.text[:40], r.key) for r in a_dups]
    assert a_dups[0].key == A1_SQL
    assert a_dups[0].start == pos_at_line_col(A_FULL, 2, 1)

    b_queries = _kind_records(session_b.records, "query")
    assert len(b_queries) == 1, [(r.receipt_id, r.text) for r in b_queries]
    bq = b_queries[0]
    assert bq.text.strip() == B_SQL, bq.text
    assert bq.start == pos_at_line_col(B_FULL, 1, 1)
    assert (bq.end.line, bq.end.col) == (1, B_TERMINATOR_COL), bq.end
    assert bq.delimiter == ";"
    assert bq.tree == B_TREE, bq.tree
    assert bq.receipt_id == "B-Q01"
    assert session_b.last_confirmed is bq

    assert _kind_records(session_b.records, "bad") == []
    assert _kind_records(session_b.records, "duplicate") == []

    assert len(driver.receipts) == 4, [r.receipt_id for r in driver.receipts]
    assert len(driver.failures) == 1
    assert len(driver.duplicates) == 1
    assert session_a.last_confirmed.receipt_id == "A-Q03"


def verify_restart_recovery(driver: RestartableDriver) -> None:
    """Strict checks for receipt-driven restart recovery."""
    assert driver.restart_count == 1
    assert len(driver.journal) == len(CANONICAL_EVENTS)

    a_receipts = [r for r in driver.receipts if r.channel == "A"]
    b_receipts = [r for r in driver.receipts if r.channel == "B"]
    assert [r.key for r in a_receipts] == [A1_SQL, A2_SQL, A3_SQL], [r.key for r in a_receipts]
    assert [r.key for r in b_receipts] == [B_SQL], [r.key for r in b_receipts]
    assert [r.key for r in driver.failures] == [BAD_SQL]

    session_a = driver.hub.channels["A"]
    a_queries = _kind_records(session_a.records, "query")
    assert [r.key for r in a_queries] == [A2_SQL, A3_SQL]
    a2 = a_queries[0]
    # The recovered A2 frame carries the full pre-crash prefix (its body and
    # the first $ were journaled before the restart and replayed).
    assert a2.text.strip() == A2_SQL
    assert a2.start == pos_at_line_col(A_FULL, 8, 1)
    assert a2.delimiter == "$$"
    assert a2.tree == A2_TREE

    replayed_duplicate_keys = {r.key for r in driver.duplicates}
    assert A1_SQL in replayed_duplicate_keys
    assert B_SQL in replayed_duplicate_keys

    session_b = driver.hub.channels["B"]
    assert _kind_records(session_b.records, "query") == []
    assert session_b.delimiter == ";"


def audit_report(driver: RestartableDriver) -> str:
    lines: list[str] = []
    for channel in ("A", "B"):
        session = driver.hub.channels[channel]
        lines.append(
            f"== Reel {channel} dialect={session.dialect} "
            f"current_delimiter={session.delimiter!r} =="
        )
        for record in session.records:
            start = f"{record.start.line}:{record.start.col} (byte {record.start.byte})" if record.start else "-"
            end = f"{record.end.line}:{record.end.col}" if record.end else "-"
            if record.kind == "switch":
                lines.append(
                    f"  SWITCH  {record.text!r} @ {start} -> delimiter {record.delimiter!r}"
                )
            elif record.kind == "query":
                tree = json.dumps(record.tree, ensure_ascii=False, sort_keys=True)
                lines.append(
                    f"  QUERY   {record.receipt_id} delimiter={record.delimiter!r} "
                    f"start={start} terminator@{end}"
                )
                lines.append(f"          sql={record.text.strip()!r}")
                lines.append(f"          tree={tree}")
            elif record.kind == "bad":
                error_pos = (
                    f"{record.error_pos.line}:{record.error_pos.col}" if record.error_pos else "?"
                )
                lines.append(
                    f"  BAD     {record.receipt_id} delimiter={record.delimiter!r} "
                    f"start={start} error@{error_pos}"
                )
                lines.append(f"          sql={record.text.strip()!r}")
                lines.append(f"          {record.error}")
            elif record.kind == "duplicate":
                lines.append(f"  DUP     suppressed confirmed query key={record.key!r} @ {start}")
    return "\n".join(lines)


def main() -> int:
    driver = run_canonical()
    print(audit_report(driver))
    try:
        verify_canonical(driver)
    except AssertionError as exc:  # pragma: no cover - manual run failure path
        print(f"\nCANONICAL REGRESSION MISMATCH: {exc}", file=sys.stderr)
        return 1
    print("\ncanonical two-reel delivery: OK")

    restarted = run_restart_scenario()
    try:
        verify_restart_recovery(restarted)
    except AssertionError as exc:  # pragma: no cover
        print(f"\nRESTART RECOVERY MISMATCH: {exc}", file=sys.stderr)
        return 1
    print("receipt-driven restart recovery: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
