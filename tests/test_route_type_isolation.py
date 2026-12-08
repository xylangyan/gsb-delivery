"""Regression tests for per-call type registration isolation.

The same dataclass graph can back two inventory routes whose senders register
different local type aliases for the same forward-reference name.  Both
aliases see the literal payload ``"007"``: one route wants a number
(``int`` backing, so ``"007"`` loads as ``7``) and the other wants the
original text preserved (``str`` backing, so ``"007"`` stays ``"007"``).

Schema resolution for every root and recursive child must follow the
registrations of the exact ``class_schema`` call that built it, and a failed
build must not leave state that corrupts another call.
"""

import unittest
from dataclasses import dataclass
from typing import List, NewType, Optional

import marshmallow

from marshmallow_dataclass import class_schema


CodeNumber = NewType("RouteCode", int)
CodeText = NewType("RouteCode", str)


@dataclass
class RouteLineItem:
    sku: "RouteCode"  # noqa: F821 - resolved from the call's localns


@dataclass
class RouteOrder:
    code: "RouteCode"  # noqa: F821 - resolved from the call's localns
    item: RouteLineItem
    items: List[RouteLineItem]
    note: Optional["RouteCode"] = None


@dataclass
class RouteNode:
    label: "RouteCode"  # noqa: F821 - resolved from the call's localns
    children: List["RouteNode"] = None  # type: ignore[assignment]


ORDER_PAYLOAD = {
    "code": "007",
    "item": {"sku": "007"},
    "items": [{"sku": "007"}, {"sku": "008"}],
    "note": "009",
}

NODE_PAYLOAD = {
    "label": "007",
    "children": [{"label": "008", "children": []}],
}


class TestRouteTypeIsolation(unittest.TestCase):
    def test_number_route_loads_numeric_python_values(self):
        schema_cls = class_schema(RouteOrder, localns={"RouteCode": CodeNumber})
        order = schema_cls().load(ORDER_PAYLOAD)

        self.assertEqual(order.code, 7)
        self.assertIs(type(order.code), int)
        self.assertEqual(order.item.sku, 7)
        self.assertIs(type(order.item.sku), int)
        self.assertEqual([item.sku for item in order.items], [7, 8])
        self.assertEqual(order.note, 9)
        self.assertIs(type(order.note), int)

        with self.assertRaises(marshmallow.ValidationError) as caught:
            schema_cls().load({**ORDER_PAYLOAD, "code": "not-a-number"})
        self.assertIn("code", caught.exception.messages)
        self.assertIn("integer", caught.exception.messages["code"][0].lower())

        with self.assertRaises(marshmallow.ValidationError) as caught:
            schema_cls().load({**ORDER_PAYLOAD, "item": {"sku": "xx"}})
        self.assertIn("item", caught.exception.messages)
        self.assertIn("sku", caught.exception.messages["item"])

    def test_text_route_preserves_original_text(self):
        schema_cls = class_schema(RouteOrder, localns={"RouteCode": CodeText})
        order = schema_cls().load(ORDER_PAYLOAD)

        self.assertEqual(order.code, "007")
        self.assertIs(type(order.code), str)
        self.assertEqual(order.item.sku, "007")
        self.assertIs(type(order.item.sku), str)
        self.assertEqual([item.sku for item in order.items], ["007", "008"])
        self.assertEqual(order.note, "009")
        self.assertIs(type(order.note), str)

        dumped = schema_cls().dump(order)
        self.assertEqual(dumped["code"], "007")

        with self.assertRaises(marshmallow.ValidationError) as caught:
            schema_cls().load({**ORDER_PAYLOAD, "code": 7})
        self.assertIn("code", caught.exception.messages)
        self.assertIn("string", caught.exception.messages["code"][0].lower())

    def test_order_independence_and_shared_inner_class(self):
        number_first = class_schema(RouteOrder, localns={"RouteCode": CodeNumber})
        text_after_number = class_schema(RouteOrder, localns={"RouteCode": CodeText})

        num_order = number_first().load(ORDER_PAYLOAD)
        txt_order = text_after_number().load(ORDER_PAYLOAD)
        self.assertIs(type(num_order.code), int)
        self.assertIs(type(txt_order.code), str)
        self.assertIs(type(num_order.item.sku), int)
        self.assertIs(type(txt_order.item.sku), str)

        # Reverse registration order on a fresh shared root.
        @dataclass
        class ReverseOrder:
            code: "RouteCode"  # noqa: F821
            item: RouteLineItem

        text_first = class_schema(ReverseOrder, localns={"RouteCode": CodeText})
        number_after_text = class_schema(ReverseOrder, localns={"RouteCode": CodeNumber})

        txt = text_first().load({"code": "007", "item": {"sku": "007"}})
        num = number_after_text().load({"code": "007", "item": {"sku": "007"}})
        self.assertEqual((txt.code, txt.item.sku), ("007", "007"))
        self.assertEqual((num.code, num.item.sku), (7, 7))

    def test_alternating_interleaved_calls_stay_correct(self):
        number_schemas = []
        text_schemas = []
        for _ in range(4):
            number_schemas.append(
                class_schema(RouteOrder, localns={"RouteCode": CodeNumber})
            )
            text_schemas.append(
                class_schema(RouteOrder, localns={"RouteCode": CodeText})
            )

        self.assertIs(number_schemas[0], number_schemas[-1])
        self.assertIs(text_schemas[0], text_schemas[-1])
        self.assertIsNot(number_schemas[0], text_schemas[0])

        num_order = number_schemas[-1]().load(ORDER_PAYLOAD)
        txt_order = text_schemas[-1]().load(ORDER_PAYLOAD)
        self.assertEqual(num_order.code, 7)
        self.assertEqual(txt_order.code, "007")
        self.assertIs(type(num_order.item.sku), int)
        self.assertIs(type(txt_order.item.sku), str)

    def test_recursive_inner_class_follows_each_route(self):
        number_node = class_schema(RouteNode, localns={"RouteCode": CodeNumber})
        text_node = class_schema(RouteNode, localns={"RouteCode": CodeText})

        num_node = number_node().load(NODE_PAYLOAD)
        txt_node = text_node().load(NODE_PAYLOAD)
        self.assertEqual((num_node.label, num_node.children[0].label), (7, 8))
        self.assertIs(type(num_node.label), int)
        self.assertEqual((txt_node.label, txt_node.children[0].label), ("007", "008"))
        self.assertIs(type(txt_node.label), str)

        deep = {
            "label": "001",
            "children": [
                {"label": "002", "children": [{"label": "003", "children": []}]}
            ],
        }
        self.assertEqual(
            number_node().load(deep).children[0].children[0].label, 3
        )
        self.assertEqual(
            text_node().load(deep).children[0].children[0].label, "003"
        )

    def test_failed_resolution_does_not_pollute_other_routes(self):
        @dataclass
        class BrokenOrder:
            code: "MissingAlias"  # noqa: F821

        for _ in range(3):
            with self.assertRaises(NameError):
                class_schema(BrokenOrder, localns={})

        number_schema = class_schema(RouteOrder, localns={"RouteCode": CodeNumber})
        text_schema = class_schema(RouteOrder, localns={"RouteCode": CodeText})
        self.assertEqual(number_schema().load(ORDER_PAYLOAD).code, 7)
        self.assertEqual(text_schema().load(ORDER_PAYLOAD).code, "007")

    def test_earlier_schemas_keep_their_original_round_trip(self):
        early_number = class_schema(RouteOrder, localns={"RouteCode": CodeNumber})
        early_text = class_schema(RouteOrder, localns={"RouteCode": CodeText})

        for _ in range(50):
            class_schema(RouteOrder, localns={"RouteCode": CodeNumber})
            class_schema(RouteOrder, localns={"RouteCode": CodeText})
            with self.assertRaises(NameError):
                _build_broken()

        self.assertEqual(early_number().load(ORDER_PAYLOAD).code, 7)
        self.assertEqual(early_text().load(ORDER_PAYLOAD).code, "007")


def _build_broken():
    @dataclass
    class ChurnBroken:
        code: "MissingAlias"  # noqa: F821

    return class_schema(ChurnBroken, localns={})


if __name__ == "__main__":
    unittest.main()
