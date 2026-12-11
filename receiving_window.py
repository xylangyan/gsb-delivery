"""Receiving remark windows for SQLite 3.29 JSON1 and newer SQLite.

The SQL in this module uses only CTEs, window functions and JSON1 functions
available in SQLite 3.29.  It deliberately avoids aggregate ``FILTER`` so the
same statement and positional parameters run on both reader versions.
"""

import json
import sqlite3
import sys
from typing import Any, Sequence

SCHEMA_SQL = """
CREATE TABLE receiving_original (
    station_no INTEGER NOT NULL,
    work_order_no TEXT NOT NULL,
    original_receipt_no INTEGER NOT NULL,
    arrival_time INTEGER NOT NULL,
    signature_state INTEGER,
    remark TEXT,
    PRIMARY KEY (station_no, work_order_no, original_receipt_no)
);
"""

# Parameters, in textual order:
# station_no, work_order_no, anchor_original_receipt_no, window_group_size.
# window_group_size is the number of distinct arrival-time groups in the
# window, including the anchor's current group.  A value of 2 means the
# current group and the immediately preceding group.
NAMED_REVIEW_WINDOW_SQL = """
WITH distinct_arrival AS (
    SELECT DISTINCT
        station_no,
        work_order_no,
        arrival_time
    FROM receiving_original
),
time_group AS (
    SELECT
        station_no,
        work_order_no,
        arrival_time,
        DENSE_RANK() OVER (
            PARTITION BY station_no, work_order_no
            ORDER BY arrival_time
        ) AS group_rank
    FROM distinct_arrival
),
anchor AS (
    SELECT
        r.station_no,
        r.work_order_no,
        r.original_receipt_no AS anchor_receipt_no,
        g.group_rank AS anchor_group_rank
    FROM receiving_original AS r
    JOIN time_group AS g
        ON g.station_no = r.station_no
       AND g.work_order_no = r.work_order_no
       AND g.arrival_time = r.arrival_time
    WHERE r.station_no = ?
      AND r.work_order_no = ?
      AND r.original_receipt_no = ?
),
window_member AS (
    SELECT
        a.station_no,
        a.work_order_no,
        a.anchor_receipt_no,
        m.original_receipt_no AS member_receipt_no,
        m.arrival_time,
        m.signature_state,
        m.remark,
        mg.group_rank AS member_group_rank,
        ROW_NUMBER() OVER (
            PARTITION BY a.station_no, a.work_order_no, a.anchor_receipt_no
            ORDER BY m.original_receipt_no
        ) AS remark_order
    FROM anchor AS a
    JOIN time_group AS mg
        ON mg.station_no = a.station_no
       AND mg.work_order_no = a.work_order_no
       AND mg.group_rank BETWEEN a.anchor_group_rank - ? + 1
                             AND a.anchor_group_rank
    JOIN receiving_original AS m
        ON m.station_no = mg.station_no
       AND m.work_order_no = mg.work_order_no
       AND m.arrival_time = mg.arrival_time
),
window_stats AS (
    SELECT
        station_no,
        work_order_no,
        anchor_receipt_no,
        COUNT(*) AS window_original_count
    FROM window_member
    GROUP BY station_no, work_order_no, anchor_receipt_no
),
qualified_window AS (
    SELECT
        station_no,
        work_order_no,
        anchor_receipt_no,
        remark_order,
        json_group_array(remark) OVER (
            PARTITION BY station_no, work_order_no, anchor_receipt_no
            ORDER BY remark_order
            ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
        ) AS window_remarks_running,
        ROW_NUMBER() OVER (
            PARTITION BY station_no, work_order_no, anchor_receipt_no
            ORDER BY remark_order DESC
        ) AS window_final_order
    FROM window_member
    WHERE signature_state = 1
),
window_json AS (
    SELECT
        station_no,
        work_order_no,
        anchor_receipt_no,
        window_remarks_running AS window_remarks
    FROM qualified_window
    WHERE window_final_order = 1
),
review_candidate AS (
    SELECT
        wm.station_no,
        wm.work_order_no,
        wm.anchor_receipt_no,
        wm.member_receipt_no AS original_receipt_no,
        wm.remark
    FROM window_member AS wm
    WHERE wm.signature_state = 1
      AND (
            wm.member_receipt_no = wm.anchor_receipt_no
            OR wm.member_group_rank < (
                SELECT anchor_group_rank FROM anchor
            )
      )
),
review_dedup AS (
    SELECT
        station_no,
        work_order_no,
        anchor_receipt_no,
        original_receipt_no,
        remark,
        ROW_NUMBER() OVER (
            PARTITION BY station_no, work_order_no, anchor_receipt_no, remark
            ORDER BY original_receipt_no
        ) AS remark_rank
    FROM review_candidate
),
review_selected AS (
    SELECT
        station_no,
        work_order_no,
        anchor_receipt_no,
        original_receipt_no,
        remark,
        ROW_NUMBER() OVER (
            PARTITION BY station_no, work_order_no, anchor_receipt_no
            ORDER BY original_receipt_no
        ) AS review_order
    FROM review_dedup
    WHERE remark_rank = 1
),
review_json AS (
    SELECT
        station_no,
        work_order_no,
        anchor_receipt_no,
        json_group_array(remark) OVER (
            PARTITION BY station_no, work_order_no, anchor_receipt_no
            ORDER BY review_order
            ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
        ) AS review_remarks_running,
        json_group_array(original_receipt_no) OVER (
            PARTITION BY station_no, work_order_no, anchor_receipt_no
            ORDER BY review_order
            ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
        ) AS review_receipt_nos_running,
        json_group_array(json_object(
            'remark', remark,
            'original_receipt_no', original_receipt_no
        )) OVER (
            PARTITION BY station_no, work_order_no, anchor_receipt_no
            ORDER BY review_order
            ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
        ) AS review_items_running,
        ROW_NUMBER() OVER (
            PARTITION BY station_no, work_order_no, anchor_receipt_no
            ORDER BY review_order DESC
        ) AS review_final_order
    FROM review_selected
)
SELECT
    s.station_no,
    s.work_order_no,
    s.anchor_receipt_no AS original_receipt_no,
    COALESCE(wj.window_remarks, '[]') AS window_remarks,
    s.window_original_count,
    COALESCE(rj.review_remarks_running, '[]') AS review_remarks,
    COALESCE(rj.review_receipt_nos_running, '[]')
        AS review_original_receipt_nos,
    COALESCE(rj.review_items_running, '[]') AS review_items
FROM window_stats AS s
LEFT JOIN window_json AS wj
    ON wj.station_no = s.station_no
   AND wj.work_order_no = s.work_order_no
   AND wj.anchor_receipt_no = s.anchor_receipt_no
LEFT JOIN review_json AS rj
    ON rj.station_no = s.station_no
   AND rj.work_order_no = s.work_order_no
   AND rj.anchor_receipt_no = s.anchor_receipt_no
   AND rj.review_final_order = 1
ORDER BY s.station_no, s.work_order_no, s.anchor_receipt_no;
"""

# Every original row is an anchor.  The only positional parameter is
# window_group_size.  Partitioning keeps stations and work orders separate.
ALL_ROWS_WINDOW_SQL = """
WITH distinct_arrival AS (
    SELECT DISTINCT
        station_no,
        work_order_no,
        arrival_time
    FROM receiving_original
),
time_group AS (
    SELECT
        station_no,
        work_order_no,
        arrival_time,
        DENSE_RANK() OVER (
            PARTITION BY station_no, work_order_no
            ORDER BY arrival_time
        ) AS group_rank
    FROM distinct_arrival
),
anchor AS (
    SELECT
        r.station_no,
        r.work_order_no,
        r.original_receipt_no AS anchor_receipt_no,
        g.group_rank AS anchor_group_rank
    FROM receiving_original AS r
    JOIN time_group AS g
        ON g.station_no = r.station_no
       AND g.work_order_no = r.work_order_no
       AND g.arrival_time = r.arrival_time
),
window_member AS (
    SELECT
        a.station_no,
        a.work_order_no,
        a.anchor_receipt_no,
        m.original_receipt_no AS member_receipt_no,
        m.signature_state,
        m.remark,
        ROW_NUMBER() OVER (
            PARTITION BY a.station_no, a.work_order_no, a.anchor_receipt_no
            ORDER BY m.original_receipt_no
        ) AS remark_order
    FROM anchor AS a
    JOIN time_group AS mg
        ON mg.station_no = a.station_no
       AND mg.work_order_no = a.work_order_no
       AND mg.group_rank BETWEEN a.anchor_group_rank - ? + 1
                             AND a.anchor_group_rank
    JOIN receiving_original AS m
        ON m.station_no = mg.station_no
       AND m.work_order_no = mg.work_order_no
       AND m.arrival_time = mg.arrival_time
),
window_stats AS (
    SELECT
        station_no,
        work_order_no,
        anchor_receipt_no,
        COUNT(*) AS window_original_count
    FROM window_member
    GROUP BY station_no, work_order_no, anchor_receipt_no
),
qualified_window AS (
    SELECT
        station_no,
        work_order_no,
        anchor_receipt_no,
        json_group_array(remark) OVER (
            PARTITION BY station_no, work_order_no, anchor_receipt_no
            ORDER BY remark_order
            ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
        ) AS window_remarks_running,
        ROW_NUMBER() OVER (
            PARTITION BY station_no, work_order_no, anchor_receipt_no
            ORDER BY remark_order DESC
        ) AS window_final_order
    FROM window_member
    WHERE signature_state = 1
),
window_json AS (
    SELECT
        station_no,
        work_order_no,
        anchor_receipt_no,
        window_remarks_running AS window_remarks
    FROM qualified_window
    WHERE window_final_order = 1
)
SELECT
    s.station_no,
    s.work_order_no,
    s.anchor_receipt_no AS original_receipt_no,
    COALESCE(wj.window_remarks, '[]') AS window_remarks,
    s.window_original_count
FROM window_stats AS s
LEFT JOIN window_json AS wj
    ON wj.station_no = s.station_no
   AND wj.work_order_no = s.work_order_no
   AND wj.anchor_receipt_no = s.anchor_receipt_no
ORDER BY s.station_no, s.work_order_no, s.anchor_receipt_no;
"""

FIRST_FIXTURE: list[tuple[Any, ...]] = [
    (1, "FIRST_STATION", original_no, original_no, signature, remark)
    for original_no, (signature, remark) in enumerate([
        (None, "x"),
        (True, "A"),
        (False, "x"),
        (True, None),
        (True, "B"),
        (False, "x"),
        (False, "x"),
    ])
]

GROUPED_FIXTURE: list[tuple[Any, ...]] = [
    (2, "GROUPED_WORK_ORDER", original_no, arrival_time, signature, remark)
    for original_no, (arrival_time, signature, remark) in enumerate([
        (10, False, "A"),
        (20, True, "B"),
        (10, True, None),
        (20, True, "B"),
        (10, True, "B"),
        (10, True, "A"),
        (30, True, "C"),
        (10, True, None),
    ])
]

EXPECTED_FIRST_REMARKS = [
    [],
    ["A"],
    ["A"],
    [None],
    [None, "B"],
    ["B"],
    [],
]
EXPECTED_FIRST_COUNTS = [1, 2, 2, 2, 2, 2, 2]

EXPECTED_GROUPED_MAIN = ["B", None, "B", "B", "A", None]
EXPECTED_GROUPED_REVIEW = [None, "B", "A"]
EXPECTED_GROUPED_REVIEW_IDS = [2, 3, 5]


def make_connection(rows: Sequence[tuple[Any, ...]]) -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.executescript(SCHEMA_SQL)
    connection.executemany(
        """
        INSERT INTO receiving_original (
            station_no, work_order_no, original_receipt_no,
            arrival_time, signature_state, remark
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    return connection


def load_json(value: str) -> Any:
    return json.loads(value)


def check_first_sample() -> None:
    connection = make_connection(FIRST_FIXTURE)
    rows = connection.execute(
        ALL_ROWS_WINDOW_SQL,
        (2,),
    ).fetchall()
    actual = [
        (load_json(row[3]), row[4])
        for row in rows
        if row[0] == 1 and row[1] == "FIRST_STATION"
    ]
    assert [remarks for remarks, _ in actual] == EXPECTED_FIRST_REMARKS, actual
    assert [count for _, count in actual] == EXPECTED_FIRST_COUNTS, actual

    for original_no, expected in enumerate(EXPECTED_FIRST_REMARKS):
        row = connection.execute(
            NAMED_REVIEW_WINDOW_SQL,
            (1, "FIRST_STATION", original_no, 2),
        ).fetchone()
        assert row is not None
        assert load_json(row[3]) == expected, (original_no, row)
        assert row[4] == EXPECTED_FIRST_COUNTS[original_no], (original_no, row)


def check_grouped_sample() -> None:
    connection = make_connection(GROUPED_FIXTURE)
    row = connection.execute(
        NAMED_REVIEW_WINDOW_SQL,
        (2, "GROUPED_WORK_ORDER", 3, 2),
    ).fetchone()
    assert row is not None
    assert row[2] == 3
    assert load_json(row[3]) == EXPECTED_GROUPED_MAIN, row
    assert row[4] == 7, row
    assert load_json(row[5]) == EXPECTED_GROUPED_REVIEW, row
    assert load_json(row[6]) == EXPECTED_GROUPED_REVIEW_IDS, row
    assert load_json(row[7]) == [
        {"remark": None, "original_receipt_no": 2},
        {"remark": "B", "original_receipt_no": 3},
        {"remark": "A", "original_receipt_no": 5},
    ], row

    one_group = connection.execute(
        NAMED_REVIEW_WINDOW_SQL,
        (2, "GROUPED_WORK_ORDER", 3, 1),
    ).fetchone()
    assert load_json(one_group[3]) == ["B", "B"], one_group
    assert one_group[4] == 2, one_group
    assert load_json(one_group[5]) == ["B"], one_group
    assert load_json(one_group[6]) == [3], one_group

    three_groups = connection.execute(
        NAMED_REVIEW_WINDOW_SQL,
        (2, "GROUPED_WORK_ORDER", 6, 3),
    ).fetchone()
    assert load_json(three_groups[3]) == [
        "B", None, "B", "B", "A", "C", None
    ], three_groups
    assert three_groups[4] == 8, three_groups
    assert load_json(three_groups[5]) == ["B", None, "A", "C"], three_groups
    assert load_json(three_groups[6]) == [1, 2, 5, 6], three_groups


def check_station_boundary() -> None:
    boundary_rows = []
    for station_no in (11, 12):
        for original_no, signature, remark in [
            (0, True, "S"),
            (1, False, "X"),
        ]:
            boundary_rows.append(
                (station_no, "BOUNDARY", original_no, original_no,
                 signature, remark)
            )
    connection = make_connection(boundary_rows)
    row = connection.execute(
        NAMED_REVIEW_WINDOW_SQL,
        (11, "BOUNDARY", 1, 2),
    ).fetchone()
    assert load_json(row[3]) == ["S"], row
    assert row[4] == 2, row

    rows = connection.execute(ALL_ROWS_WINDOW_SQL, (2,)).fetchall()
    by_station = {row[0]: row for row in rows if row[2] == 1}
    assert load_json(by_station[11][3]) == ["S"]
    assert load_json(by_station[12][3]) == ["S"]


def sample_endpoint_payloads() -> dict[str, dict[str, dict[str, Any]]]:
    grouped_sample = {
        "sql": NAMED_REVIEW_WINDOW_SQL,
        "params": [2, "GROUPED_WORK_ORDER", 3, 2],
    }
    first_station = {
        "sql": ALL_ROWS_WINDOW_SQL,
        "params": [2],
    }
    payload = {
        "grouped_named_review": grouped_sample,
        "first_station_all_rows": first_station,
    }
    return {
        "legacy_sqlite_3_29_json1": payload,
        "modern_sqlite_3_45_plus": payload,
    }


def main() -> None:
    assert "FILTER" not in NAMED_REVIEW_WINDOW_SQL.upper()
    assert "FILTER" not in ALL_ROWS_WINDOW_SQL.upper()
    if "--print-payload" in sys.argv:
        payload = sample_endpoint_payloads()
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    check_first_sample()
    check_grouped_sample()
    check_station_boundary()
    sqlite_version = sqlite3.sqlite_version
    print(f"SQLite {sqlite_version}: all receiving-window checks passed")


if __name__ == "__main__":
    main()
