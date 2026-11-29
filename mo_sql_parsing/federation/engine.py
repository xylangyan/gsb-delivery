# encoding: utf-8
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at https://www.mozilla.org/en-US/MPL/2.0/.
#
"""The centre: merge warehouse group totals and resolve shared orders.

The merged answer must equal the original report run over one SQLite file
holding every warehouse's revisions.  That report is a LEFT JOIN, so a
customer with no matching order still contributes one ``COUNT(*)`` row.

The decomposition used here is exact:

* A warehouse aggregates only the orders it owns outright (shared keys are
  excluded), so its per-customer numbers are the "local" half.
* The centre picks one newest candidate revision per shared key and adds the
  live ones to their final customer's group.
* For a customer whose local order count is zero the warehouse total holds a
  LEFT JOIN placeholder (``COUNT(*)=1``).  Adding the first shared order must
  remove that placeholder; ``COUNT(DISTINCT customer)`` is set to one for the
  same reason.

Only shared candidates, per-group totals, and per-customer detail for the
customers that receive shared orders leave a warehouse.
"""
import sqlite3

from mo_sql_parsing import format as format_sql
from mo_sql_parsing.federation.plan import split_ref


class CloseResult:
    def __init__(self, version, rows, metrics, cached=False):
        self.version = version
        self.rows = rows
        self.metrics = metrics
        self.cached = cached

    def __iter__(self):
        return iter(self.rows)

    def __len__(self):
        return len(self.rows)

    def __eq__(self, other):
        return isinstance(other, CloseResult) and self.rows == other.rows


class Federation:
    """Coordinate one report across the warehouses of a close."""

    def __init__(self, plan, customer_rows, customer_columns):
        self.plan = plan
        self.customer_rows = list(customer_rows)
        self.customer_columns = list(customer_columns)
        self.customer_key = plan.customer_key_column
        self.warehouses = {}

        # version -> rows already produced for that immutable close
        self._version_rows = {}
        self._version_metrics = {}

    # --------------------------------------------------------------- register

    def add_warehouse(self, warehouse):
        self.warehouses[warehouse.name] = warehouse
        return warehouse

    # ------------------------------------------------------------------ close

    def close(self, version, shared_keys=(), dirty_keys=(), dirty_customers=()):
        """Run the report at *version*.

        ``shared_keys`` is the catalogue's full list of cross-warehouse order
        keys.  ``dirty_keys``/``dirty_customers`` are what changed since the
        previous close; when they are given, untouched customers keep their
        cached summaries.  A version already produced is returned as-is.
        """
        if version in self._version_rows:
            metrics = dict(self._version_metrics[version])
            metrics["cached"] = True
            return CloseResult(
                version, self._version_rows[version], metrics, cached=True
            )

        self._install_customers()
        shared = set(shared_keys)
        for warehouse in self.warehouses.values():
            warehouse.install_shared(shared)

        resolutions, candidates = self._resolve_shared(version, shared)

        detail_customers = {
            row[self.plan.order_customer_column]
            for row in resolutions.values()
            if row is not None
        }

        per_warehouse = {}
        reread = {}
        for name, warehouse in self.warehouses.items():
            result = warehouse.group_metrics(
                self.plan,
                version,
                shared_keys=shared,
                dirty_keys=dirty_keys,
                dirty_customers=dirty_customers,
                detail_customers=detail_customers,
            )
            per_warehouse[name] = result
            reread[name] = {
                "customers": sorted(warehouse.reread_customers),
                "orders": sorted(warehouse.reread_orders),
            }

        merged = self._merge_group_totals(per_warehouse)
        detail = {}
        for result in per_warehouse.values():
            detail.update(result["detail"])

        live = {
            key: row for key, row in resolutions.items() if row is not None
        }
        self._apply_shared(merged, detail, live)

        rows = self._evaluate(merged)
        metrics = {
            "version": version,
            "cached": False,
            "shared_order_keys": len(shared),
            "shared_candidates_sent": candidates,
            "group_rows_sent": sum(len(r["groups"]) for r in per_warehouse.values()),
            "detail_rows_sent": sum(len(r["detail"]) for r in per_warehouse.values()),
            "reread": reread,
        }
        metrics["center_records"] = (
            metrics["shared_candidates_sent"]
            + metrics["group_rows_sent"]
            + metrics["detail_rows_sent"]
        )
        self._version_rows[version] = rows
        self._version_metrics[version] = metrics
        return CloseResult(version, rows, metrics)

    def metrics_for(self, version):
        return self._version_metrics.get(version)

    # ------------------------------------------------------------- resolution

    def _resolve_shared(self, version, shared):
        """Choose one newest candidate revision per shared key across houses."""
        candidates = {}
        sent = 0
        for name, warehouse in self.warehouses.items():
            rows = warehouse.shared_candidates(self.plan, version, shared)
            sent += len(rows)
            for row in rows:
                key = row[self.plan.order_key_column]
                candidates.setdefault(key, []).append((name, row))

        resolved = {}
        for key in shared:
            options = candidates.get(key)
            if not options:
                resolved[key] = None
                continue
            winner_name, winner = options[0]
            for name, row in options[1:]:
                if row.get("revision", 0) > winner.get("revision", 0):
                    winner_name, winner = name, row
            if winner is None or not self._is_live(winner):
                resolved[key] = None
            else:
                resolved[key] = winner
        return resolved, sent

    def _is_live(self, row):
        deleted = row.get("deleted")
        if deleted not in (None, 0, False, "0", ""):
            return False
        if not self.plan.on_extra:
            return True
        conn = sqlite3.connect(":memory:")
        try:
            columns = list(row.keys())
            cols = ", ".join('"' + str(c).replace('"', '""') + '"' for c in columns)
            marks = ",".join("?" * len(columns))
            conn.execute(f"CREATE TABLE __cand ({cols})")
            conn.execute(
                f"INSERT INTO __cand VALUES ({marks})",
                [row[c] for c in columns],
            )
            sql = (
                f"SELECT COUNT(*) FROM __cand AS {self.plan.order_alias} "
                f"WHERE ({self.plan.on_extra_sql()})"
            )
            return conn.execute(sql).fetchone()[0] > 0
        except sqlite3.Error:
            # An ON term the centre cannot evaluate alone is treated as part
            # of the report's validity rule at the warehouse already.
            return True
        finally:
            conn.close()

    # -------------------------------------------------------------- folding

    def _merge_group_totals(self, per_warehouse):
        merged = {}
        for result in per_warehouse.values():
            for row in result["groups"]:
                gkey = tuple(row["g"])
                bucket = merged.setdefault(
                    gkey, {"m0": 0, "m1": 0, "m2": 0, "m3": None, "m4": 0}
                )
                bucket["m0"] += row["m0"]
                bucket["m1"] += row["m1"]
                bucket["m2"] += row["m2"]
                if row["m3"] is not None:
                    bucket["m3"] = (bucket["m3"] or 0) + row["m3"]
                bucket["m4"] += row["m4"]
        return merged

    def _apply_shared(self, merged, detail, live):
        """Fold resolved shared orders into their final customers' groups."""
        if not live:
            return

        per_customer = {}
        for key, row in live.items():
            cid = row[self.plan.order_customer_column]
            per_customer.setdefault(cid, []).append(row)

        for cid, rows in per_customer.items():
            info = detail.get(cid)
            if not info or not info.get("included"):
                # The report's customer filter excludes this customer, so the
                # original query never shows the order either.
                continue
            gkey = tuple(info["group"])
            local_m1 = info["measures"][1]
            bucket = merged.setdefault(
                gkey, {"m0": 0, "m1": 0, "m2": 0, "m3": None, "m4": 0}
            )
            for row in rows:
                bucket["m0"] += 1
                bucket["m1"] += 1
                amount = row.get(self.plan.amount_column)
                if amount is not None:
                    bucket["m2"] += 1
                    bucket["m3"] = (bucket["m3"] or 0) + amount
            if local_m1 == 0:
                # Replace the empty LEFT JOIN placeholder with the real rows.
                bucket["m0"] -= 1
                bucket["m4"] += 1

    # ------------------------------------------------------------- evaluation

    def _install_customers(self):
        by_warehouse = {name: [] for name in self.warehouses}
        for row in self.customer_rows:
            cid = row[self.customer_key]
            for name, warehouse in self.warehouses.items():
                if cid in warehouse.home:
                    by_warehouse[name].append([row[c] for c in self.customer_columns])
                    break
        for name, warehouse in self.warehouses.items():
            warehouse.install_customers(self.customer_columns, by_warehouse[name])

    def _evaluate(self, merged):
        plan = self.plan
        group_count = len(plan.group_exprs)
        conn = sqlite3.connect(":memory:")
        try:
            columns = ["g" + str(i) for i in range(group_count)]
            columns += ["__m0", "__m1", "__m2", "__m3", "__m4"]
            conn.execute(f"CREATE TABLE __groups ({', '.join(columns)})")
            marks = ",".join("?" * len(columns))
            for gkey, bucket in merged.items():
                conn.execute(
                    f"INSERT INTO __groups VALUES ({marks})",
                    list(gkey)
                    + [bucket["m0"], bucket["m1"], bucket["m2"],
                       bucket["m3"], bucket["m4"]],
                )
            sql = format_sql(plan.rewrite_for_groups())
            cursor = conn.execute(sql)
            names = [d[0] for d in cursor.description]
            rows = []
            for row in cursor.fetchall():
                record = dict(zip(names, row))
                rows.append({
                    plan.output_names[i]: record[f"__o{i}"]
                    for i in range(len(plan.output_names))
                })
            return rows
        finally:
            conn.close()

    # ---------------------------------------------------------------- helper

    def customer(self, customer_id):
        for row in self.customer_rows:
            if row[self.customer_key] == customer_id:
                return row
        return None

    def group_of_customer(self, customer_id):
        row = self.customer(customer_id)
        values = []
        for expr in self.plan.group_exprs:
            _, column = split_ref(expr)
            values.append(None if row is None else row[column])
        return tuple(values)
