# encoding: utf-8
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at https://www.mozilla.org/en-US/MPL/2.0/.
#
"""Worked cross-warehouse closing case, checked against one central SQLite run."""
import sqlite3
from unittest import TestCase

from mo_sql_parsing import format as format_sql
from mo_sql_parsing.federation import Federation, Warehouse, plan_report


REPORT_SQL = """
SELECT c.region AS region,
       COUNT(*) AS n_rows,
       COUNT(o.order_no) AS n_orders,
       COUNT(o.amount) AS n_amounts,
       SUM(o.amount) AS total_amount,
       COUNT(DISTINCT CASE WHEN o.order_no IS NULL THEN NULL ELSE c.customer_id END) AS n_customers
FROM customers c
LEFT JOIN orders o
  ON c.customer_id = o.customer_id AND o.status = 'valid'
WHERE c.region IN ('east', 'west')
GROUP BY c.region
HAVING COUNT(o.order_no) = 0 OR COUNT(o.order_no) >= 2
ORDER BY c.region
"""

CUSTOMERS = [
    {"customer_id": "jia", "region": "east"},
    {"customer_id": "yi", "region": "east"},
    {"customer_id": "bing", "region": "west"},
]

# (order_no, customer_id, amount, status, revision, deleted)
REVISIONS = [
    # version 10
    ("a", "jia", 40, "valid", 10, 0),
    ("x", "jia", 120, "valid", 10, 0),
    ("b", "yi", None, "valid", 10, 0),
    # version 11: warehouse B, order x, cancellation
    ("x", "jia", 120, "valid", 11, 1),
    # version 12: warehouse B receives live revisions of a and x, both to bing
    ("a", "bing", 40, "valid", 12, 0),
    ("x", "bing", 120, "valid", 12, 0),
]

WAREHOUSE_ROWS = {
    # warehouse A is jia's home; it still holds the old a and x revisions
    "A": [
        ("a", "jia", 40, "valid", 10, 0),
        ("x", "jia", 120, "valid", 10, 0),
        ("b", "yi", None, "valid", 10, 0),
    ],
    # warehouse B is yi's home; jia's x cancellation and the v12 revisions land here
    "B": [
        ("b", "yi", None, "valid", 10, 0),
        ("x", "jia", 120, "valid", 11, 1),
        ("a", "bing", 40, "valid", 12, 0),
        ("x", "bing", 120, "valid", 12, 0),
    ],
}

HOME = {"jia": "A", "yi": "B", "bing": "B"}
SHARED = {"a", "x"}


def _create(conn, rows):
    conn.executescript(
        """
        CREATE TABLE customers (customer_id TEXT PRIMARY KEY, region TEXT);
        CREATE TABLE orders (
            order_no TEXT, customer_id TEXT, amount INTEGER,
            status TEXT, revision INTEGER, deleted INTEGER,
            PRIMARY KEY (order_no, customer_id, revision)
        );
        """
    )
    conn.execute("CREATE TEMP TABLE __fed_home (customer_id TEXT PRIMARY KEY)")
    conn.executemany(
        "INSERT INTO __fed_home VALUES (?)", [(cid,) for cid, w in HOME.items()]
    )


def _order_row(order_no, customer_id, amount, status, revision, deleted):
    return (order_no, customer_id, amount, status, revision, deleted)


class TestWorkedClosing(TestCase):
    def setUp(self):
        self.plan = plan_report(REPORT_SQL)
        self.warehouses = {}
        for name, rows in WAREHOUSE_ROWS.items():
            conn = sqlite3.connect(":memory:")
            _create(conn, rows)
            conn.executemany(
                "INSERT INTO customers VALUES (?, ?)",
                [(c["customer_id"], c["region"]) for c in CUSTOMERS
                 if HOME[c["customer_id"]] == name],
            )
            conn.executemany(
                "INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?)", rows
            )
            self.warehouses[name] = conn

        self.centre = Federation(
            self.plan, CUSTOMERS, ["customer_id", "region"]
        )
        for name, conn in self.warehouses.items():
            self.centre.add_warehouse(
                Warehouse(
                    name,
                    conn,
                    home=[cid for cid, w in HOME.items() if w == name],
                    shared=SHARED,
                )
            )

    def tearDown(self):
        for conn in self.warehouses.values():
            conn.close()

    # ------------------------------------------------------------- expected SQL

    def _central(self, version):
        conn = sqlite3.connect(":memory:")
        conn.executescript(
            """
            CREATE TABLE customers (customer_id TEXT PRIMARY KEY, region TEXT);
            CREATE TABLE orders (
                order_no TEXT, customer_id TEXT, amount INTEGER,
                status TEXT, revision INTEGER, deleted INTEGER
            );
            """
        )
        conn.executemany(
            "INSERT INTO customers VALUES (?, ?)",
            [(c["customer_id"], c["region"]) for c in CUSTOMERS],
        )
        # one central copy per order key: the newest revision <= version
        newest = {}
        for row in REVISIONS:
            if row[4] <= version:
                key = row[0]
                if key not in newest or row[4] > newest[key][4]:
                    newest[key] = row
        conn.executemany(
            "INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?)",
            [r for r in newest.values() if not r[5]],
        )
        sql = REPORT_SQL
        names = [d[0] for d in conn.execute(sql).description]
        return [dict(zip(names, r)) for r in conn.execute(sql).fetchall()]

    def _close(self, version, **kwargs):
        return [dict(r) for r in self.centre.close(version, **kwargs).rows]

    # ------------------------------------------------------------------ cases

    def test_version_10(self):
        rows = self._close(10, shared_keys=SHARED)
        self.assertEqual(
            [(r["region"], r["n_rows"], r["n_orders"], r["n_amounts"],
              r["total_amount"], r["n_customers"]) for r in rows],
            [("east", 3, 3, 2, 160, 2), ("west", 1, 0, 0, None, 0)],
        )
        self.assertEqual(rows, self._central(10))

    def test_version_11(self):
        rows = self._close(11, shared_keys=SHARED, dirty_keys={"x"},
                           dirty_customers={"jia", "bing"})
        self.assertEqual(
            [(r["region"], r["n_rows"], r["n_orders"], r["n_amounts"],
              r["total_amount"], r["n_customers"]) for r in rows],
            [("east", 2, 2, 1, 40, 2), ("west", 1, 0, 0, None, 0)],
        )
        self.assertEqual(rows, self._central(11))

    def test_version_12(self):
        rows = self._close(12, shared_keys=SHARED, dirty_keys={"a", "x"},
                           dirty_customers={"jia", "bing"})
        self.assertEqual(
            [(r["region"], r["n_rows"], r["n_orders"], r["n_amounts"],
              r["total_amount"], r["n_customers"]) for r in rows],
            [("west", 2, 2, 2, 160, 1)],
        )
        self.assertEqual(rows, self._central(12))

    def test_replay_version_11_after_12(self):
        self._close(10, shared_keys=SHARED)
        expected = self._close(11, shared_keys=SHARED)
        self._close(12, shared_keys=SHARED)
        again = self._close(11, shared_keys=SHARED)
        self.assertEqual(again, expected)
        self.assertEqual(again, self._central(11))

    def test_metrics_visible(self):
        self._close(10, shared_keys=SHARED)
        metrics = self.centre.metrics_for(10)
        self.assertEqual(metrics["shared_order_keys"], 2)
        self.assertGreaterEqual(metrics["center_records"], 0)
        self.assertIn("A", metrics["reread"])
