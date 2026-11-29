# encoding: utf-8
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at https://www.mozilla.org/en-US/MPL/2.0/.
#
"""Federation properties: reuse, replay, spellings, and transfer accounting."""
import sqlite3
from unittest import TestCase

from mo_sql_parsing import format as format_sql
from mo_sql_parsing.federation import Federation, Warehouse, plan_report
from mo_sql_parsing.federation.plan import UnsupportedReport


CUSTOMERS = [
    {"customer_id": "jia", "region": "east", "tier": "gold"},
    {"customer_id": "yi", "region": "east", "tier": "silver"},
    {"customer_id": "bing", "region": "west", "tier": "gold"},
    {"customer_id": "ding", "region": "west", "tier": "silver"},
]
HOME = {"jia": "A", "yi": "B", "bing": "B", "ding": "A"}
SHARED = {"a", "x"}

BASE_REVISIONS = [
    ("a", "jia", 40, "valid", 10, 0),
    ("x", "jia", 120, "valid", 10, 0),
    ("b", "yi", None, "valid", 10, 0),
    ("c", "bing", 0, "valid", 10, 0),
    ("d", "ding", 30, "void", 10, 0),
]
EXTRA = [
    ("x", "jia", 120, "valid", 11, 1),
    ("a", "bing", 40, "valid", 12, 0),
    ("x", "bing", 120, "valid", 12, 0),
    ("d", "ding", 30, "valid", 13, 0),
]


def all_rows():
    return BASE_REVISIONS + EXTRA


class Store:
    """A pair of warehouses plus the shared catalogue."""

    def __init__(self, rows=None):
        self.rows = list(all_rows() if rows is None else rows)
        self.conns = {}
        for name in ("A", "B"):
            conn = sqlite3.connect(":memory:")
            conn.executescript(
                """
                CREATE TABLE customers (customer_id TEXT PRIMARY KEY, region TEXT, tier TEXT);
                CREATE TABLE orders (
                    order_no TEXT, customer_id TEXT, amount INTEGER,
                    status TEXT, revision INTEGER, deleted INTEGER,
                    PRIMARY KEY (order_no, customer_id, revision)
                );
                CREATE TEMP TABLE __fed_home (customer_id TEXT PRIMARY KEY);
                """
            )
            conn.executemany(
                "INSERT INTO __fed_home VALUES (?)",
                [(cid,) for cid, w in HOME.items() if w == name],
            )
            conn.executemany(
                "INSERT INTO customers VALUES (?, ?, ?)",
                [(c["customer_id"], c["region"], c["tier"])
                 for c in CUSTOMERS if HOME[c["customer_id"]] == name],
            )
            self.conns[name] = conn

        for row in self.rows:
            oid, cid = row[0], row[1]
            # non-shared rows live at the customer's home; shared rows are
            # copied to both warehouses
            target = HOME[cid]
            self._insert(target, row)
            if oid in SHARED and target == "A":
                self._insert("B", row)
            elif oid in SHARED and target == "B":
                self._insert("A", row)

    def _insert(self, name, row):
        try:
            self.conns[name].execute(
                "INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?)", row
            )
        except sqlite3.IntegrityError:
            pass

    def federation(self, plan):
        centre = Federation(plan, CUSTOMERS, ["customer_id", "region", "tier"])
        for name, conn in self.conns.items():
            centre.add_warehouse(
                Warehouse(
                    name,
                    conn,
                    home=[cid for cid, w in HOME.items() if w == name],
                    shared=SHARED,
                )
            )
        return centre

    def central(self, sql, version=None):
        """Run *sql* over one SQLite file holding the newest revision <= version."""
        if version is None:
            version = max(r[4] for r in self.rows)
        newest = {}
        for row in self.rows:
            oid = row[0]
            if row[4] <= version and (
                oid not in newest or row[4] > newest[oid][4]
            ):
                newest[oid] = row

        conn = sqlite3.connect(":memory:")
        conn.executescript(
            """
            CREATE TABLE customers (customer_id TEXT PRIMARY KEY, region TEXT, tier TEXT);
            CREATE TABLE orders (
                order_no TEXT, customer_id TEXT, amount INTEGER,
                status TEXT, revision INTEGER, deleted INTEGER
            );
            """
        )
        conn.executemany(
            "INSERT INTO customers VALUES (?, ?, ?)",
            [(c["customer_id"], c["region"], c["tier"]) for c in CUSTOMERS],
        )
        conn.executemany(
            "INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?)", list(newest.values())
        )
        names = [d[0] for d in conn.execute(sql).description]
        return [dict(zip(names, r)) for r in conn.execute(sql).fetchall()]

    def close(self):
        for conn in self.conns.values():
            conn.close()


REPORT = """
SELECT c.region AS region, COUNT(*) AS n_rows, COUNT(o.order_no) AS n_orders,
       COUNT(o.amount) AS n_amounts, SUM(o.amount) AS total,
       COUNT(DISTINCT CASE WHEN o.order_no IS NULL THEN NULL ELSE c.customer_id END) AS n_cust
FROM customers c LEFT JOIN orders o
  ON c.customer_id = o.customer_id AND o.status = 'valid'
WHERE c.region IN ('east', 'west')
GROUP BY c.region
HAVING COUNT(o.order_no) = 0 OR COUNT(o.order_no) >= 2
ORDER BY c.region
"""


class TestFederationProperties(TestCase):
    def setUp(self):
        self.store = Store()
        self.plan = plan_report(REPORT)

    def tearDown(self):
        self.store.close()

    def test_incremental_close_reuses_untouched_customers(self):
        centre = self.store.federation(self.plan)
        centre.close(10, shared_keys=SHARED, dirty_keys=set(), dirty_customers=set())
        first = centre.metrics_for(10)["reread"]["A"]["customers"]
        self.assertEqual(set(first), {"jia", "ding"})

        # Version 11 only touches jia's x cancellation.
        centre.close(11, shared_keys=SHARED, dirty_keys={"x"},
                     dirty_customers={"jia"})
        second = centre.metrics_for(11)["reread"]["A"]["customers"]
        self.assertEqual(set(second), {"jia"})

    def test_clean_close_does_not_reread_ledgers(self):
        centre = self.store.federation(self.plan)
        centre.close(10, shared_keys=SHARED)
        centre.close(10, shared_keys=SHARED)
        self.assertTrue(centre.close(10, shared_keys=SHARED).cached)

    def test_alternate_spelling_of_the_same_report(self):
        compact = """
        SELECT c.region, COUNT(1), COUNT(o.order_no), COUNT(o.amount),
               SUM(o.amount), COUNT(DISTINCT c.customer_id)
        FROM customers c LEFT JOIN orders o
          ON c.customer_id = o.customer_id AND o.status = 'valid'
        WHERE c.region IN ('east', 'west')
        GROUP BY c.region
        HAVING COUNT(o.order_no) = 0 OR COUNT(o.order_no) >= 2
        ORDER BY c.region
        """
        # COUNT(1) and bare COUNT(DISTINCT customer) are the spellings the
        # plan accepts only when they are unambiguous; exercise the first.
        plan = plan_report(compact.replace(
            "COUNT(DISTINCT c.customer_id)",
            "COUNT(DISTINCT CASE WHEN o.order_no IS NULL THEN NULL ELSE c.customer_id END)",
        ))
        centre = self.store.federation(plan)
        rows = [dict(r) for r in centre.close(12, shared_keys=SHARED).rows]
        expected = self.store.central(compact.replace(
            "COUNT(DISTINCT c.customer_id)",
            "COUNT(DISTINCT CASE WHEN o.order_no IS NULL THEN NULL ELSE c.customer_id END)",
        ), version=12)
        self.assertEqual(rows, expected)

    def test_multi_column_grouping(self):
        sql = """
        SELECT c.region, c.tier, COUNT(*), COUNT(o.order_no), COUNT(o.amount),
               SUM(o.amount),
               COUNT(DISTINCT CASE WHEN o.order_no IS NULL THEN NULL ELSE c.customer_id END)
        FROM customers c LEFT JOIN orders o
          ON c.customer_id = o.customer_id AND o.status = 'valid'
        GROUP BY c.region, c.tier
        HAVING COUNT(o.order_no) = 0 OR COUNT(o.order_no) >= 2
        ORDER BY c.region, c.tier
        """
        plan = plan_report(sql)
        centre = self.store.federation(plan)
        rows = [dict(r) for r in centre.close(13, shared_keys=SHARED).rows]
        self.assertEqual(rows, self.store.central(sql))

    def test_metrics_report_center_and_reread_counts(self):
        centre = self.store.federation(self.plan)
        centre.close(12, shared_keys=SHARED, dirty_keys={"a", "x"},
                     dirty_customers={"jia", "bing"})
        metrics = centre.metrics_for(12)
        self.assertEqual(metrics["shared_order_keys"], 2)
        self.assertGreater(metrics["shared_candidates_sent"], 0)
        self.assertGreater(metrics["group_rows_sent"], 0)
        self.assertGreater(metrics["center_records"], 0)
        self.assertIn("A", metrics["reread"])
        self.assertIn("B", metrics["reread"])

    def test_transfer_grows_with_shared_keys_not_ledger_size(self):
        small = self.store.federation(self.plan)
        small.close(10, shared_keys=SHARED)
        small_metrics = small.metrics_for(10)

        big_store = Store(all_rows() + [
            ("bulk%d" % i, "ding", 1, "valid", 10, 0) for i in range(200)
        ])
        try:
            big = big_store.federation(self.plan)
            big.close(10, shared_keys=SHARED)
            big_metrics = big.metrics_for(10)
        finally:
            big_store.close()

        # 200 extra ordinary orders change neither the shared candidates nor
        # the number of groups transferred.
        self.assertEqual(
            big_metrics["shared_candidates_sent"],
            small_metrics["shared_candidates_sent"],
        )
        self.assertLessEqual(
            big_metrics["group_rows_sent"], small_metrics["group_rows_sent"] + 1
        )


class TestReportValidation(TestCase):
    def test_rejects_wrong_measure_order(self):
        sql = """
        SELECT c.region, COUNT(o.order_no), COUNT(*), COUNT(o.amount),
               SUM(o.amount), COUNT(DISTINCT c.customer_id)
        FROM customers c LEFT JOIN orders o ON c.customer_id = o.customer_id
        GROUP BY c.region
        """
        with self.assertRaises(UnsupportedReport):
            plan_report(sql)

    def test_rejects_inner_join(self):
        sql = """
        SELECT c.region, COUNT(*), COUNT(o.order_no), COUNT(o.amount),
               SUM(o.amount), COUNT(DISTINCT c.customer_id)
        FROM customers c JOIN orders o ON c.customer_id = o.customer_id
        GROUP BY c.region
        """
        with self.assertRaises(UnsupportedReport):
            plan_report(sql)
