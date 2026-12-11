-- Receiving remark windows for SQLite 3.29 JSON1 and SQLite 3.45+.
--
-- Table contract:
--   receiving_original(
--     station_no INTEGER,
--     work_order_no TEXT,
--     original_receipt_no INTEGER,  -- 原入仓号/原行号
--     arrival_time INTEGER,         -- 报到时刻；相同值属于同一时间组
--     signature_state INTEGER,      -- 1=已签, 0=未签, NULL=签章未知
--     remark TEXT
--   )
--
-- signature_state = 1 is the only state that enters a remark window.  A signed
-- NULL remark is retained as JSON null; unsigned and unknown rows are excluded
-- before JSON aggregation.  The statement has no FILTER clause and therefore
-- runs unchanged on SQLite 3.29 with JSON1 enabled and on SQLite 3.45+.

-- Query 1: every original row as an anchor.
-- Positional parameter: window_group_size
--   = number of distinct arrival-time groups including the current group.
--   Use 2 for "this row/group and the immediately preceding row/group".
-- Example binding for the first fixture: (2,)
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

-- Query 2: one named original row with the main window and optional review.
-- Positional parameters, in order:
--   station_no, work_order_no, anchor_original_receipt_no, window_group_size
-- Example binding for the grouped sample, naming original receipt 3:
--   (2, 'GROUPED_WORK_ORDER', 3, 2)
-- Expected main window_remarks:
--   ["B", null, "B", "B", "A", null]
-- Expected window_original_count: 7
-- Expected review_remarks: [null, "B", "A"]
-- Expected review_original_receipt_nos: [2, 3, 5]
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
