# encoding: utf-8
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at https://www.mozilla.org/en-US/MPL/2.0/.
#
"""Parse and classify the report SELECT that is to run federated.

The report shape this supports is the one the closing reports use:

    SELECT <customer attrs>,
           COUNT(*), COUNT(order_no), COUNT(amount), SUM(amount),
           COUNT(DISTINCT customer_with_orders)
    FROM customers c
    LEFT JOIN orders o
      ON c.customer_id = o.customer_id AND <order-side validity predicates>
    WHERE <customer predicates>
    GROUP BY <customer attrs>
    HAVING <predicates over the five aggregates>

Only the shape is read here; no warehouse data is touched.
"""
import copy
import json

from mo_sql_parsing import parse
from mo_sql_parsing.formatting import Formatter


_MEASURE_SQL = {
    0: "COUNT(*)",
    1: "COUNT(order)",
    2: "COUNT(amount)",
    3: "SUM(amount)",
    4: "COUNT(DISTINCT customer with orders)",
}


class UnsupportedReport(ValueError):
    pass


def _listwrap(value):
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def split_ref(ref):
    """Return ``(alias, column)`` for a column reference, else ``(None, None)``."""
    if not isinstance(ref, str):
        return None, None
    text = ref.strip().strip('`"[]')
    if "." in text:
        alias, column = text.rsplit(".", 1)
        return alias.strip('`"[]'), column.strip('`"[]')
    return None, text


def _column(ref):
    return split_ref(ref)[1]


def _canon(value):
    """Canonical form for comparing expressions, ignoring table qualifiers."""
    if isinstance(value, dict):
        return "{" + ",".join(
            f"{json.dumps(str(k))}:{_canon(v)}"
            for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))
        ) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_canon(v) for v in value) + "]"
    if isinstance(value, str):
        return "s:" + (_column(value) or value)
    return "v:" + json.dumps(value, sort_keys=True, default=str)


def _and_terms(expr):
    if expr is None:
        return []
    if isinstance(expr, dict) and set(expr.keys()) == {"and"}:
        return list(expr["and"])
    return [expr]


def _contains_ref(value, aliases, column=None):
    if isinstance(value, str):
        alias, col = split_ref(value)
        if alias is None or alias in aliases:
            return column is None or col == column
        return False
    if isinstance(value, dict):
        return any(_contains_ref(v, aliases, column) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_ref(v, aliases, column) for v in value)
    return False


def _formatter():
    return Formatter()


class ReportPlan:
    """The parts of the report SELECT that the federation engine needs."""

    def __init__(self, sql, ast, order_key=None, customer_key=None):
        self.sql = sql
        self.ast = ast
        self.order_key_override = order_key
        self.customer_key_override = customer_key

        self.customer_table = None
        self.customer_alias = None
        self.order_table = None
        self.order_alias = None

        self.customer_key_ref = None
        self.customer_key_column = None
        self.order_customer_ref = None
        self.order_customer_column = None

        self.order_key_ref = None
        self.order_key_column = None
        self.amount_ref = None
        self.amount_column = None

        self.on_extra = []
        self.where = None
        self.having = None
        self.orderby = None
        self.limit = None
        self.offset = None

        self.group_exprs = []
        self.select_items = []
        self.measures_in_select = []

    # ------------------------------------------------------------------ parse

    def classify(self):
        ast = self.ast
        if not isinstance(ast, dict) or "select" not in ast:
            raise UnsupportedReport("expecting a SELECT report")

        from_clause = ast.get("from")
        if isinstance(from_clause, list):
            if len(from_clause) != 2:
                raise UnsupportedReport("expecting a customer table and one order join")
            customer, join = from_clause
        else:
            raise UnsupportedReport("expecting a customer table and one order join")
        if isinstance(customer, str):
            customer = {"value": customer}
        if not isinstance(customer, dict) or "value" not in customer:
            raise UnsupportedReport("expecting a named customer table in FROM")

        self.customer_table = customer["value"]
        self.customer_alias = customer.get("name") or self.customer_table
        if not isinstance(self.customer_table, str):
            raise UnsupportedReport("customer table must be a plain table name")

        join_keys = [k for k in join if isinstance(k, str) and k.endswith("join")]
        if len(join_keys) != 1:
            raise UnsupportedReport("expecting exactly one order join")
        join_key = join_keys[0]
        if "left" not in join_key.lower():
            raise UnsupportedReport("the order join must be LEFT JOIN")

        order = join[join_key]
        if isinstance(order, str):
            order = {"value": order}
        if not isinstance(order, dict) or "value" not in order:
            raise UnsupportedReport("expecting a named order table in the join")
        self.order_table = order["value"]
        self.order_alias = order.get("name") or self.order_table
        if not isinstance(self.order_table, str):
            raise UnsupportedReport("order table must be a plain table name")

        on_terms = _and_terms(join.get("on"))
        link_index = None
        for i, term in enumerate(on_terms):
            if isinstance(term, dict) and set(term) == {"eq"}:
                left, right = term["eq"]
                la, lc = split_ref(left)
                ra, rc = split_ref(right)
                if la == self.customer_alias and ra == self.order_alias:
                    link_index, cust_ref, ord_ref = i, left, right
                    break
                if ra == self.customer_alias and la == self.order_alias:
                    link_index, cust_ref, ord_ref = i, right, left
                    break
        if link_index is None:
            raise UnsupportedReport("expecting an equality link between customer and order")

        self.customer_key_ref = cust_ref
        self.customer_key_column = _column(cust_ref)
        self.order_customer_ref = ord_ref
        self.order_customer_column = _column(ord_ref)
        self.on_extra = [t for i, t in enumerate(on_terms) if i != link_index]

        self.where = ast.get("where")
        self.having = ast.get("having")
        self.orderby = ast.get("orderby")
        self.limit = ast.get("limit")
        self.offset = ast.get("offset")

        groups = _listwrap(ast.get("groupby"))
        self.group_exprs = [g["value"] if isinstance(g, dict) and "value" in g else g for g in groups]
        if not self.group_exprs:
            raise UnsupportedReport("report must GROUP BY at least one customer attribute")

        self.select_items = _listwrap(ast.get("select"))
        if not self.select_items:
            raise UnsupportedReport("report has no SELECT list")

        self._find_columns()
        self._verify_measures()

    def _find_columns(self):
        # SUM(amount) identifies the nullable amount column.
        for item in self.select_items:
            value = item.get("value") if isinstance(item, dict) else None
            if isinstance(value, dict) and set(value) == {"sum"}:
                arg = value["sum"]
                if not isinstance(arg, str):
                    raise UnsupportedReport("SUM must be over an order column")
                column = _column(arg)
                if self.amount_column and self.amount_column != column:
                    raise UnsupportedReport("only one amount column is supported")
                self.amount_ref = arg
                self.amount_column = column
        if not self.amount_column:
            raise UnsupportedReport("report has no SUM(amount) column")

        # COUNT(order key) identifies the order number column.
        for item in self.select_items:
            value = item.get("value") if isinstance(item, dict) else None
            if isinstance(value, dict) and set(value) == {"count"}:
                arg = value["count"]
                if isinstance(arg, str):
                    column = _column(arg)
                    if column and column != self.amount_column:
                        alias, _ = split_ref(arg)
                        if alias in (None, self.order_alias) and column != self.customer_key_column:
                            self.order_key_ref = arg
                            self.order_key_column = column
        if self.order_key_override:
            self.order_key_column = self.order_key_override
            self.order_key_ref = f"{self.order_alias}.{self.order_key_override}"
        if not self.order_key_column:
            self.order_key_column = "order_no"
            self.order_key_ref = f"{self.order_alias}.{self.order_key_column}"

        # The CASE form of the distinct measure also names the order key.
        for item in self.select_items:
            value = item.get("value") if isinstance(item, dict) else None
            if isinstance(value, dict) and value.get("distinct") is True:
                arg = value.get("count")
                if isinstance(arg, dict) and "case" in arg:
                    for case_item in arg["case"]:
                        if isinstance(case_item, dict) and "when" in case_item:
                            when = case_item["when"]
                            if isinstance(when, dict) and "missing" in when:
                                self.order_key_column = _column(when["missing"]) or self.order_key_column
                                self.order_key_ref = f"{self.order_alias}.{self.order_key_column}"

    def _verify_measures(self):
        positions = []
        for index, item in enumerate(self.select_items):
            if not isinstance(item, dict) or "value" not in item:
                raise UnsupportedReport("only plain SELECT items are supported")
            measure = self.measure_index(item["value"])
            if measure is not None:
                positions.append((index, measure))
            else:
                value = item["value"]
                if any(_canon(value) == _canon(g) for g in self.group_exprs):
                    continue
                if _contains_ref(value, {self.order_alias}):
                    raise UnsupportedReport(
                        "non-aggregate SELECT expressions must be customer attributes"
                    )

        if [m for _, m in positions] != [0, 1, 2, 3, 4]:
            raise UnsupportedReport(
                "the five aggregate columns must appear in order: "
                + ", ".join(_MEASURE_SQL[i] for i in range(5))
            )
        self.measures_in_select = positions

        for expr in self.group_exprs:
            if _contains_ref(expr, {self.order_alias}):
                raise UnsupportedReport("group keys must be customer attributes")

    # --------------------------------------------------------------- measures

    def measure_index(self, value):
        """Return 0..4 when *value* is one of the five supported aggregates."""
        if not isinstance(value, dict):
            return None
        keys = set(value)

        if keys == {"count"} and value["count"] in ("*", 1):
            return 0

        if keys == {"count"} and isinstance(value["count"], str):
            arg = value["count"]
            column = _column(arg)
            alias, _ = split_ref(arg)
            if column == self.amount_column:
                return 2
            if column == self.order_key_column and alias in (None, self.order_alias):
                return 1
            return None

        if keys == {"sum"}:
            arg = value["sum"]
            if isinstance(arg, str) and _column(arg) == self.amount_column:
                return 3
            return None

        if value.get("distinct") is True and "count" in value:
            if self._distinct_customer_ref(value["count"]) is not None:
                return 4
            return None

        return None

    def _distinct_customer_ref(self, arg):
        if isinstance(arg, str):
            if _column(arg) == self.customer_key_column:
                return arg
            return None
        if isinstance(arg, dict) and "case" in arg:
            case = arg["case"]
            for part in case:
                if isinstance(part, dict) and ("when" in part or "then" in part):
                    continue
                if isinstance(part, str) and _column(part) == self.customer_key_column:
                    return part
        return None

    # --------------------------------------------------------------- rendering

    def group_sql_list(self):
        formatter = _formatter()
        return [formatter.dispatch(g) for g in self.group_exprs]

    def where_sql(self):
        if self.where is None:
            return ""
        return _formatter().dispatch(self.where)

    def on_extra_sql(self):
        if not self.on_extra:
            return ""
        formatter = _formatter()
        if len(self.on_extra) == 1:
            return formatter.dispatch(self.on_extra[0])
        return " AND ".join("(" + formatter.dispatch(t) + ")" for t in self.on_extra)

    def join_sql(self):
        return f"{self.customer_key_ref} = {self.order_customer_ref}"

    def select_item_name(self, item, index):
        """The name SQLite gives this select item in the original query."""
        if isinstance(item, dict) and "name" in item:
            return item["name"]
        value = item.get("value") if isinstance(item, dict) else item
        if isinstance(value, str):
            return _column(value)
        if isinstance(value, dict):
            if set(value) == {"count"} and value["count"] == "*":
                return "COUNT(*)"
            if set(value) == {"count"} and isinstance(value["count"], (int, float)):
                return f"COUNT({value['count']})"
        return _formatter().dispatch(value)

    # ------------------------------------------------------- centre-side query

    def rewrite_for_groups(self):
        """Return a SELECT AST that reads the centre's ``__groups`` table."""
        ast = copy.deepcopy(self.ast)
        group_index = {_canon(expr): i for i, expr in enumerate(self.group_exprs)}

        def rewrite(value):
            if isinstance(value, dict):
                measure = self.measure_index(value)
                if measure is not None:
                    return {"sum": f"__m{measure}"}
                key = _canon(value)
                if key in group_index:
                    return f"g{group_index[key]}"
                return {k: rewrite(v) for k, v in value.items()}
            if isinstance(value, list):
                return [rewrite(v) for v in value]
            if isinstance(value, tuple):
                return tuple(rewrite(v) for v in value)
            if isinstance(value, str):
                key = _canon(value)
                if key in group_index:
                    return f"g{group_index[key]}"
            return value

        select_items = []
        self.output_names = []
        for index, item in enumerate(_listwrap(ast["select"])):
            new_item = {"value": rewrite(item["value"]), "name": f"__o{index}"}
            select_items.append(new_item)
            self.output_names.append(self.select_item_name(item, index))
        ast["select"] = select_items
        ast["from"] = "__groups"

        ast.pop("where", None)
        if self.having is not None:
            ast["having"] = rewrite(self.having)
        else:
            ast.pop("having", None)
        if self.orderby is not None:
            ast["orderby"] = rewrite(self.orderby)
        else:
            ast.pop("orderby", None)

        ast["groupby"] = [{"value": f"g{i}"} for i in range(len(self.group_exprs))]
        if self.limit is not None:
            ast["limit"] = self.limit
        else:
            ast.pop("limit", None)
        if self.offset is not None:
            ast["offset"] = self.offset
        else:
            ast.pop("offset", None)
        return ast


def plan_report(sql, order_key=None, customer_key=None):
    """Parse *sql* and return a :class:`ReportPlan` for it."""
    plan = ReportPlan(sql, parse(sql, null=None), order_key=order_key, customer_key=customer_key)
    plan.classify()
    return plan
