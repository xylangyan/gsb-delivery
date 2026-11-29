# encoding: utf-8
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at https://www.mozilla.org/en-US/MPL/2.0/.
#
"""Randomized differential check against one centralized SQLite database.

Each generated world obeys the closing invariants:

* every customer has a fixed home warehouse;
* an order's revisions all live in one warehouse unless the order key is in
  the cross-warehouse list (in which case copies may exist in both);
* a revision number identifies identical content, so duplicates are copies;
* a cancellation is a revision with ``deleted = 1``.
"""
import random
import sqlite3
from unittest import TestCase

from mo_sql_parsing.federation import Federation, Warehouse, plan_report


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


class World:
    def __init__(self, seed):
        rnd = random.Random(seed)
        self.customers = [
            {"customer_id": f"k{i}", "region": rnd.choice(["east", "west"])}
            for i in range(6)
        ]
        self.home = {c["customer_id"]: rnd.choice(["A", "B"]) for c in self.customers}
        self.revisions = []
        self.shared = set()

        for i in range(9):
            order_no = f"o{i}"
            is_shared = rnd.random() < 0.35
            if is_shared:
                self.shared.add(order_no)
            customer = rnd.choice([c["customer_id"] for c in self.customers])
            for revision in sorted(rnd.sample([1, 2, 3, 4, 5], rnd.randint(1, 3))):
                if is_shared and rnd.random() < 0.3:
                    customer = rnd.choice([c["customer_id"] for c in self.customers])
                self.revisions.append({
                    "order_no": order_no,
                    "customer_id": customer,
                    "amount": rnd.choice([None, 0, 10, 40, 120]),
                    "status": rnd.choice(["valid", "void"]),
                    "revision": revision,
                    "deleted": 1 if rnd.random() < 0.15 else 0,
                    "shared": is_shared,
                })

        self.physical = {"A": [], "B": []}
        for row in self.revisions:
            if row["shared"]:
                self.physical[rnd.choice(["A", "B"])].append(row)
            else:
                self.physical[self.home[row["customer_id"]]].append(row)
        for order_no in self.shared:
            rows = [r for r in self.revisions if r["order_no"] == order_no]
            for name in ("A", "B"):
                held = {self._key(r) for r in self.physical[name]}
                if self._key(rows[0]) not in held:
                    self.physical[name].append(dict(rows[0]))

    @staticmethod
    def _key(row):
        return row["order_no"], row["customer_id"], row["revision"]

    def effective(self, version):
        newest = {}
        for row in self.revisions:
            if row["revision"] <= version:
                if row["order_no"] not in newest or row["revision"] > newest[row["order_no"]]["revision"]:
                    newest[row["order_no"]] = row
        return [r for r in newest.values() if not r["deleted"]]

    def federation(self, plan):
        centre = Federation(
            plan, self.customers, ["customer_id", "region"]
        )
        for name in ("A", "B"):
            conn = sqlite3.connect(":memory:")
            conn.executescript(
                """
                CREATE TABLE customers (customer_id TEXT, region TEXT);
                CREATE TABLE orders (
                    order_no TEXT, customer_id TEXT, amount INTEGER,
                    status TEXT, revision INTEGER, deleted INTEGER
                );
                """
            )
            conn.executemany(
                "INSERT INTO customers VALUES (?, ?)",
                [(c["customer_id"], c["region"])
                 for c in self.customers if self.home[c["customer_id"]] == name],
            )
            seen = set()
            rows = []
            for row in self.physical[name]:
                key = self._key(row)
                if key in seen:
                    continue
                seen.add(key)
                rows.append((
                    row["order_no"], row["customer_id"], row["amount"],
                    row["status"], row["revision"], row["deleted"],
                ))
            conn.executemany("INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?)", rows)
            centre.add_warehouse(
                Warehouse(
                    name,
                    conn,
                    home=[cid for cid, w in self.home.items() if w == name],
                    shared=self.shared,
                )
            )
        return centre

    def central_rows(self, sql, version):
        conn = sqlite3.connect(":memory:")
        conn.executescript(
            """
            CREATE TABLE customers (customer_id TEXT, region TEXT);
            CREATE TABLE orders (
                order_no TEXT, customer_id TEXT, amount INTEGER,
                status TEXT, revision INTEGER, deleted INTEGER
            );
            """
        )
        conn.executemany(
            "INSERT INTO customers VALUES (?, ?)",
            [(c["customer_id"], c["region"]) for c in self.customers],
        )
        conn.executemany(
            "INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?)",
            [
                (r["order_no"], r["customer_id"], r["amount"],
                 r["status"], r["revision"], r["deleted"])
                for r in self.effective(version)
            ],
        )
        names = [d[0] for d in conn.execute(sql).description]
        return [dict(zip(names, row)) for row in conn.execute(sql).fetchall()]


class TestRandomizedDifferential(TestCase):
    def test_single_closes_match_central(self):
        plan = plan_report(REPORT)
        for seed in range(60):
            world = World(seed)
            version = max(r["revision"] for r in world.revisions)
            centre = world.federation(plan)
            got = [dict(r) for r in centre.close(
                version, shared_keys=world.shared
            ).rows]
            self.assertEqual(
                got, world.central_rows(REPORT, version), f"seed {seed}"
            )

    def test_incremental_closes_match_central(self):
        plan = plan_report(REPORT)
        for seed in range(40):
            world = World(seed)
            centre = world.federation(plan)
            by_revision = {}
            for row in world.revisions:
                by_revision.setdefault(row["revision"], set()).add(row["order_no"])
            for version in sorted(by_revision):
                dirty = by_revision[version]
                dirty_customers = {
                    r["customer_id"] for r in world.revisions
                    if r["order_no"] in dirty and r["revision"] <= version
                }
                got = [dict(r) for r in centre.close(
                    version,
                    shared_keys=world.shared,
                    dirty_keys=dirty,
                    dirty_customers=dirty_customers,
                ).rows]
                self.assertEqual(
                    got,
                    world.central_rows(REPORT, version),
                    f"seed {seed} version {version}",
                )
