# encoding: utf-8
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at https://www.mozilla.org/en-US/MPL/2.0/.
#
"""Warehouse-side reads: effective revisions and per-customer aggregates.

Everything here runs against one warehouse's SQLite file.  Ordinary orders
never leave the warehouse: they are folded into per-group totals.  Only
cross-warehouse order keys travel, one candidate revision each, plus the
per-customer detail the centre needs to correct the LEFT JOIN placeholder
for the customers that receive those exception orders.
"""
import copy


def quote(identifier):
    return '"' + str(identifier).replace('"', '""') + '"'


def placeholders(count):
    return ",".join("?" * count)


class Warehouse:
    """One warehouse connection plus the catalogue facts it owns.

    ``home`` is the set of customer ids whose primary warehouse this is.
    ``shared`` is the subset of cross-warehouse order keys physically held
    here.  Both come from the catalogue, so declaring them moves no ledger
    rows.
    """

    def __init__(self, name, conn, home=(), shared=(), order_table=None,
                 customer_table="__fed_customers"):
        self.name = name
        self.conn = conn
        self.home = set(home)
        self.shared = set(shared)
        self.order_table = order_table
        self.customer_table = customer_table

        self._has_deleted = None

        # (version, frozenset(shared keys)) -> {customer id: {group: measures}}
        self._states = {}

        # Diagnostics for the most recent call.
        self.reread_customers = set()
        self.reread_orders = set()

    # ---------------------------------------------------------------- metadata

    def _table(self, plan):
        return self.order_table or plan.order_table

    def columns(self, table=None):
        table = table or self.order_table or "orders"
        rows = self.conn.execute(f"PRAGMA table_info({quote(table)})").fetchall()
        return {r[1] for r in rows}

    def has_deleted(self, table=None):
        if self._has_deleted is None:
            self._has_deleted = "deleted" in self.columns(table)
        return self._has_deleted

    # ------------------------------------------------------------- fixed setup

    def install_customers(self, columns, rows):
        self.conn.execute(f"DROP TABLE IF EXISTS {quote(self.customer_table)}")
        column_sql = ", ".join(quote(c) for c in columns)
        self.conn.execute(
            f"CREATE TEMP TABLE {quote(self.customer_table)} ({column_sql})"
        )
        if rows:
            marks = placeholders(len(columns))
            self.conn.executemany(
                f"INSERT INTO {quote(self.customer_table)} VALUES ({marks})", rows
            )

    def install_shared(self, keys):
        self.conn.execute("DROP TABLE IF EXISTS __fed_shared")
        self.conn.execute("CREATE TEMP TABLE __fed_shared (order_no TEXT PRIMARY KEY)")
        if keys:
            self.conn.executemany(
                "INSERT INTO __fed_shared VALUES (?)", [(k,) for k in sorted(keys)]
            )

    # ------------------------------------------------------------- revision SQL

    def _effective_cte(self, plan, customer_ids):
        """Newest non-shared live revision at or below the close version.

        Cancellations are revisions too.  They are filtered after the window
        picks the winner, so a cancellation hides every older revision.
        """
        table = self._table(plan)
        key = plan.order_key_column
        deleted = self.has_deleted(table)

        inner = (
            f"SELECT t.*, ROW_NUMBER() OVER ("
            f"PARTITION BY t.{quote(key)} ORDER BY t.{quote('revision')} DESC"
            f") AS __rn FROM {quote(table)} AS t "
            f"WHERE t.{quote('revision')} <= ? "
            f"AND NOT EXISTS (SELECT 1 FROM __fed_shared AS s "
            f"WHERE s.order_no = t.{quote(key)})"
        )
        if customer_ids:
            marks = placeholders(len(customer_ids))
            inner += (
                f" AND t.{quote(key)} IN ("
                f"SELECT x.{quote(key)} FROM {quote(table)} AS x "
                f"WHERE x.{quote(plan.order_customer_column)} IN ({marks}) "
                f"AND x.{quote('revision')} <= ?)"
            )
        outer = f"SELECT * FROM ({inner}) WHERE __rn = 1"
        if deleted:
            outer += (
                f" AND ({quote('deleted')} IS NULL OR {quote('deleted')} = 0)"
            )
        return outer

    def _measure_select(self, plan):
        o = quote(plan.order_alias)
        key = quote(plan.order_key_column)
        amount = quote(plan.amount_column)
        return [
            f"COUNT(*) AS {quote('m0')}",
            f"COUNT({o}.{key}) AS {quote('m1')}",
            f"COUNT({o}.{amount}) AS {quote('m2')}",
            f"SUM({o}.{amount}) AS {quote('m3')}",
            f"CASE WHEN COUNT({o}.{key}) > 0 THEN 1 ELSE 0 END AS {quote('m4')}",
        ]

    def _aggregate_sql(self, plan, customer_ids):
        effective = self._effective_cte(plan, customer_ids)
        select = []
        group = []
        for i, expr in enumerate(plan.group_exprs):
            select.append(f"{expr} AS {quote('g' + str(i))}")
            group.append(expr)
        select.append(f"{plan.customer_key_ref} AS {quote('__cid')}")
        select += self._measure_select(plan)
        group.append(plan.customer_key_ref)

        on = plan.join_sql()
        extra = plan.on_extra_sql()
        if extra:
            on += " AND " + extra
        sql = (
            f"SELECT {', '.join(select)} FROM {quote(self.customer_table)} AS "
            f"{quote(plan.customer_alias)} LEFT JOIN ({effective}) AS "
            f"{quote(plan.order_alias)} ON {on}"
        )
        where = plan.where_sql()
        if where:
            sql += f" WHERE ({where})"
        if customer_ids:
            marks = placeholders(len(customer_ids))
            sql += (
                (" AND " if where else " WHERE ")
                + f"{plan.customer_key_ref} IN ({marks})"
            )
        sql += f" GROUP BY {', '.join(group)}"
        return sql

    def _aggregate_params(self, plan, version, customer_ids):
        params = [version]
        if customer_ids:
            params.extend(sorted(customer_ids))
            params.append(version)
            params.extend(sorted(customer_ids))
        return params

    # --------------------------------------------------------------- customer

    def _home_customer_ids(self, plan):
        key = plan.customer_key_column
        rows = self.conn.execute(
            f"SELECT {quote(key)} FROM {quote(self.customer_table)}"
        ).fetchall()
        return [r[0] for r in rows]

    def _scan_customers(self, plan, version, customer_ids):
        customer_ids = sorted(set(customer_ids))
        if not customer_ids:
            return {}
        self.reread_customers.update(customer_ids)
        sql = self._aggregate_sql(plan, customer_ids)
        params = self._aggregate_params(plan, version, customer_ids)
        cursor = self.conn.execute(sql, params)
        names = [d[0] for d in cursor.description]
        group_count = len(plan.group_exprs)

        result = {}
        for row in cursor.fetchall():
            record = dict(zip(names, row))
            cid = record["__cid"]
            gkey = tuple(record[f"g{i}"] for i in range(group_count))
            measures = tuple(record[f"m{i}"] for i in range(5))
            result.setdefault(cid, {})[gkey] = measures
        return result

    def _owners_for_keys(self, plan, version, keys):
        """Point-read which customers own any revision of these order keys."""
        keys = sorted(set(keys))
        if not keys:
            return set()
        self.reread_orders.update(keys)
        table = self._table(plan)
        sql = (
            f"SELECT DISTINCT {quote(plan.order_customer_column)} FROM {quote(table)} "
            f"WHERE {quote(plan.order_key_column)} IN ({placeholders(len(keys))}) "
            f"AND {quote('revision')} <= ?"
        )
        return {
            row[0]
            for row in self.conn.execute(sql, keys + [version])
            if row[0] is not None
        }

    def _state_for(self, plan, version, shared_set, dirty_keys, dirty_customers):
        state_key = (version, frozenset(shared_set))
        if state_key in self._states:
            return self._states[state_key]

        candidates = [
            (v, s) for (v, s) in self._states if v <= version
        ]
        home = set(self._home_customer_ids(plan))
        if not candidates:
            state = self._scan_customers(plan, version, sorted(home))
        else:
            base_version, base_shared = max(candidates, key=lambda item: item[0])
            state = copy.deepcopy(self._states[(base_version, base_shared)])

            affected = set(dirty_customers) & home
            affected |= self._owners_for_keys(
                plan, version, set(dirty_keys) | (set(shared_set) ^ set(base_shared))
            ) & home
            for cid in affected:
                state.pop(cid, None)
            state.update(self._scan_customers(plan, version, sorted(affected)))

        self._states[state_key] = state
        return state

    # ------------------------------------------------------------------ close

    def group_metrics(self, plan, version, shared_keys, dirty_keys=(), dirty_customers=(),
                      detail_customers=()):
        """Return group totals plus base detail for exception customers.

        Only customers whose streams can have changed since the previous
        close are read again; the rest of the cached per-customer state is
        carried forward.
        """
        self.reread_customers = set()
        self.reread_orders = set()

        shared_set = set(shared_keys)
        detail_customers = set(detail_customers) & self.home

        state = self._state_for(
            plan, version, shared_set, set(dirty_keys), set(dirty_customers)
        )

        detail = {}
        for cid in sorted(detail_customers):
            per_group = state.get(cid)
            if per_group is None:
                detail[cid] = {"included": False}
            else:
                gkey, measures = next(iter(per_group.items()))
                detail[cid] = {
                    "included": True,
                    "group": gkey,
                    "measures": tuple(measures),
                }

        groups = {}
        for cid, per_group in state.items():
            for gkey, measures in per_group.items():
                bucket = groups.setdefault(gkey, [0, 0, 0, 0, 0, False, 0])
                bucket[0] += measures[0]
                bucket[1] += measures[1]
                bucket[2] += measures[2]
                if measures[3] is not None:
                    bucket[3] += measures[3]
                    bucket[5] = True
                bucket[4] += measures[4]
                bucket[6] += 1

        rows = []
        for gkey, totals in groups.items():
            rows.append({
                "g": gkey,
                "m0": totals[0],
                "m1": totals[1],
                "m2": totals[2],
                "m3": totals[3] if totals[5] else None,
                "m4": totals[4],
                "customers": totals[6],
            })
        return {"groups": rows, "detail": detail}

    # --------------------------------------------------------- shared orders

    def shared_candidates(self, plan, version, keys):
        """At most one candidate revision per cross-warehouse order key held.

        The newest revision at or below *version* is the candidate.  If several
        warehouses hold copies, the centre keeps the newest of the candidates.
        """
        keys = sorted(set(keys) & self.shared)
        if not keys:
            return []
        self.reread_orders.update(keys)
        table = self._table(plan)
        key = plan.order_key_column
        sql = (
            f"SELECT * FROM ("
            f"SELECT t.*, ROW_NUMBER() OVER ("
            f"PARTITION BY t.{quote(key)} ORDER BY t.{quote('revision')} DESC"
            f") AS __rn FROM {quote(table)} AS t "
            f"WHERE t.{quote(key)} IN ({placeholders(len(keys))}) "
            f"AND t.{quote('revision')} <= ?"
            f") WHERE __rn = 1"
        )
        cursor = self.conn.execute(sql, keys + [version])
        names = [d[0] for d in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]
