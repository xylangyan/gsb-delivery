"""Example declaration locations for the checker CLI.

``SITES`` is a small suite of real declaration sites illustrating:

* a compatible append-only evolution with a shortest whole-value witness,
* a changed trailing default with an explicit read-back difference,
* an explicit null that one generation accepts and another treats as omitted,
* two distinct real subtypes that display the same label.

Run with ``python -m tools.struct_compat check --sites tools.demo_sites``.
"""

from __future__ import annotations

from .struct_compat import Member, Site, define, generation


def _make() -> tuple[Site, ...]:
    append_v1 = define(
        "Order", [("id", int), ("sku", str)], tag="order", module="demo.v1"
    )
    append_v2 = define(
        "Order",
        [("id", int), ("sku", str), ("note", str, "")],
        tag="order",
        module="demo.v2",
    )
    append = Site(
        "append-only",
        (
            Member(
                "order",
                (generation("v1", append_v1), generation("v2", append_v2)),
                display="demo.Order",
            ),
        ),
    )

    default_v1 = define(
        "Quote", [("id", int), ("qty", int, 1)], tag="quote", module="demo.v3"
    )
    default_v2 = define(
        "Quote", [("id", int), ("qty", int, 2)], tag="quote", module="demo.v4"
    )
    default = Site(
        "changed-default",
        (
            Member(
                "quote",
                (generation("v1", default_v1), generation("v2", default_v2)),
                display="demo.Quote",
            ),
        ),
    )

    null_v1 = define(
        "Record",
        [("id", int), ("extra", str | None, None)],
        tag="rec",
        module="demo.v5",
    )
    null_v2 = define(
        "Record", [("id", int), ("extra", str, "filled")], tag="rec", module="demo.v6"
    )
    null = Site(
        "null-vs-supplied",
        (
            Member(
                "record",
                (generation("v1", null_v1), generation("v2", null_v2)),
                display="demo.Record",
            ),
        ),
    )

    left = define("Claim", [("id", int)], tag="claim", module="demo.shared")
    right = define(
        "Claim", [("id", int), ("amount", int, 0)], tag="payment", module="demo.shared"
    )
    labels = Site(
        "coincident-labels",
        (
            Member("claim", (generation("v1", left),), display="demo.shared.Claim"),
            Member("payment", (generation("v1", right),), display="demo.shared.Claim"),
        ),
    )
    return (append, default, null, labels)


SITES = _make()
