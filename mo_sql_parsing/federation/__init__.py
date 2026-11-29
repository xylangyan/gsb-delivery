# encoding: utf-8
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at https://www.mozilla.org/en-US/MPL/2.0/.
#
"""
Federated execution of a report SELECT over warehouse-local SQLite stores.

The centre never sees the ledger.  Each warehouse keeps its customers and the
order revisions it holds; the report is rewritten once from the parsed SELECT
so that ordinary orders are folded into per-group aggregates in place.  Only
cross-warehouse order keys travel, one candidate revision each, plus the
per-customer detail needed to rebuild the LEFT JOIN exactly.  The answer is
the same rows the original SELECT would return from one SQLite file holding
every warehouse's revisions at that closing version.

Usage::

    plan = plan_report(sql)                 # parse + validate the SELECT
    centre = Federation(plan, customers, ["customer_id", "region"])
    centre.add_warehouse(Warehouse("A", conn_a, home={"jia"}, shared={"a", "x"}))
    centre.add_warehouse(Warehouse("B", conn_b, home={"yi", "bing"}, shared={"a", "x"}))
    result = centre.close(version=11, shared_keys={"a", "x"},
                          dirty_keys={"x"}, dirty_customers={"jia"})
    result.rows                            # the report's rows, in SELECT order
    centre.metrics_for(11)                 # transfer and reread counters

Supported report shape
----------------------

Five aggregate columns, in this order, after any customer-attribute group
keys:

    COUNT(*)
    COUNT(order number)
    COUNT(amount)
    SUM(amount)
    COUNT(DISTINCT customer) over customers with at least one valid order

The ``FROM`` is the customer table ``LEFT JOIN`` the order table, with the
customer key equality and any order-validity predicates in ``ON``.  ``WHERE``
may filter customer attributes; ``HAVING`` may compare the five aggregates or
group keys.  ``ORDER BY``/``LIMIT``/``OFFSET`` are applied at the centre.

Revision model
--------------

``orders(order_no, customer_id, amount, status, revision[, deleted])``

* Only the newest revision at or below the closing version is visible.
* A ``deleted`` revision is a cancellation: it hides older revisions until a
  newer live revision arrives.
* Revisions with the same number have identical content, so copies may exist
  in several warehouses; the centre keeps the newest candidate and treats
  ties as equal.
* Orders outside the cross-warehouse list sit, with all their revisions, in
  their customer's home warehouse.

Cost
----

Transferred rows are bounded by the number of cross-warehouse order keys plus
the number of report groups plus the detail for customers receiving an
exception order.  A customer's ordinary order stream never leaves its
warehouse.  When successive closes pass ``dirty_keys``/``dirty_customers``,
each warehouse re-reads only those customers and carries the rest forward.
"""
from mo_sql_parsing.federation.plan import ReportPlan, plan_report, UnsupportedReport
from mo_sql_parsing.federation.engine import Federation, CloseResult
from mo_sql_parsing.federation.warehouse import Warehouse

__all__ = [
    "ReportPlan",
    "plan_report",
    "UnsupportedReport",
    "Federation",
    "Warehouse",
    "CloseResult",
]
