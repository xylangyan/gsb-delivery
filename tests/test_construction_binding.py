"""Regression tests for dataclass construction binding.

The generated schema must keep three kinds of members apart:

* regular constructor parameters,
* inherited ``init=False`` fields the dataclass-generated constructor does
  not know about, which are bound after construction,
* and parameters genuinely declared by a custom ``__init__``.

Omission of a non-constructor field must remain distinct from explicitly
passing ``None`` or ``0`` for a given load, and that per-load distinction
must never be baked into the reusable, cached schema class.
"""

import dataclasses
import unittest
from dataclasses import field
from typing import Dict, List, Optional, Tuple

import marshmallow

from marshmallow_dataclass import class_schema, validate_for_load


class ConstructionCounter:
    """Counts actual constructor runs through ``__post_init__``."""

    def __init__(self) -> None:
        self.counts = {}

    def tick(self, name: str) -> None:
        self.counts[name] = self.counts.get(name, 0) + 1

    def snapshot(self):
        return dict(self.counts)


class TestInheritedNonInitBinding(unittest.TestCase):
    def setUp(self):
        builds = ConstructionCounter()

        @dataclasses.dataclass
        class Parent:
            count: int
            checked: Optional[int] = field(init=False, default=None)

            def __post_init__(self):
                builds.tick("Parent")
                if self.checked is None:
                    self.checked = self.count * 2

        @dataclasses.dataclass
        class Child(Parent):
            class Meta:
                include_non_init = True

            name: str = "child"
            checked: Optional[int] = field(
                init=False, default=None, metadata={"data_key": "check"}
            )

            def __post_init__(self):
                builds.tick("Child")
                super().__post_init__()

        self.builds = builds
        self.Parent = Parent
        self.Child = Child
        self.schema_cls = class_schema(Child)
        self.schema = self.schema_cls()

    def test_field_classification(self):
        self.assertEqual(
            self.schema_cls._constructor_parameter_names, frozenset({"count", "name"})
        )
        self.assertEqual(
            self.schema_cls._post_construct_fields, (("checked", "checked"),)
        )
        self.assertEqual(self.schema.fields["checked"].data_key, "check")

    def test_omit_vs_zero_vs_none_on_same_cached_schema(self):
        omitted = self.schema.load({"count": 3})
        explicit_zero = self.schema.load({"count": 3, "check": 0})
        explicit_none = self.schema.load({"count": 3, "check": None})

        self.assertEqual(omitted.checked, 6)
        self.assertEqual(explicit_zero.checked, 0)
        self.assertIsNone(explicit_none.checked)

        # Every load ran the real constructor chain exactly once.
        self.assertEqual(self.builds.counts, {"Parent": 3, "Child": 3})

    def test_omission_difference_is_not_cached(self):
        # Reusing the very same schema instance must keep the distinction.
        first = self.schema.load({"count": 3, "check": 0})
        second = self.schema.load({"count": 3})
        self.assertEqual(first.checked, 0)
        self.assertEqual(second.checked, 6)
        self.assertIsNone(self.schema.load({"count": 3, "check": None}).checked)


class TestCompositePostInitOrdering(unittest.TestCase):
    def setUp(self):
        builds = ConstructionCounter()

        @dataclasses.dataclass
        class Child:
            class Meta:
                include_non_init = True

            count: int
            checked: Optional[int] = field(init=False, default=None)

            def __post_init__(self):
                builds.tick("Child")
                if self.checked is None:
                    self.checked = self.count * 2

        @dataclasses.dataclass
        class Container:
            class Meta:
                include_non_init = True

            child: Child
            label: str = "label"
            summary: Optional[int] = field(init=False, default=None)

            def __post_init__(self):
                builds.tick("Container")
                # Must observe the child in its fully post-construct-bound state.
                self.seen_child_checked = self.child.checked
                self.summary = (
                    self.child.checked * 10
                    if self.child.checked is not None
                    else None
                )

        self.builds = builds
        self.Child = Child
        self.Container = Container
        self.schema = class_schema(Container)()

    def test_outer_post_init_sees_bound_child(self):
        result = self.schema.load({"child": {"count": 3, "checked": 0}})
        self.assertEqual(result.child.checked, 0)
        self.assertEqual(result.seen_child_checked, 0)
        self.assertEqual(result.summary, 0)
        self.assertEqual(self.builds.counts, {"Child": 1, "Container": 1})

    def test_outer_non_construct_field_backfilled_after_init(self):
        result = self.schema.load(
            {"child": {"count": 3}, "summary": 7}
        )
        # The child's derived value was visible to the outer __post_init__...
        self.assertEqual(result.seen_child_checked, 6)
        self.assertEqual(result.summary, 7)  # ...then the explicit value was bound.
        self.assertEqual(self.builds.counts, {"Child": 1, "Container": 1})

    def test_nested_collection_constructed_once_each(self):
        @dataclasses.dataclass
        class Bucket:
            class Meta:
                include_non_init = True

            children: List[self.Child]

        schema = class_schema(Bucket)()
        result = schema.load(
            {"children": [{"count": 1}, {"count": 2, "checked": 0}]}
        )
        self.assertEqual([child.checked for child in result.children], [2, 0])


class TestPureFieldPreValidation(unittest.TestCase):
    def setUp(self):
        builds = ConstructionCounter()

        @dataclasses.dataclass
        class Child:
            class Meta:
                include_non_init = True

            count: int
            checked: Optional[int] = field(init=False, default=None)

            def __post_init__(self):
                builds.tick("Child")
                if self.checked is None:
                    self.checked = self.count * 2

        @dataclasses.dataclass
        class Outer:
            class Meta:
                include_non_init = True

            child: Child
            name: str
            extra: Optional[int] = field(init=False, default=None)

            def __post_init__(self):
                builds.tick("Outer")

        self.builds = builds
        self.Child = Child
        self.Outer = Outer
        # One cached schema class/instance reused across success and failure.
        self.schema = class_schema(Outer)()

    def test_successful_load_constructs_once_per_level(self):
        before = self.builds.snapshot()
        result = validate_for_load(
            self.schema, {"child": {"count": 3}, "name": "x", "extra": 5}
        )
        self.assertIsInstance(result, self.Outer)
        self.assertIsInstance(result.child, self.Child)
        self.assertEqual(result.child.checked, 6)
        self.assertEqual(result.extra, 5)
        self.assertEqual(
            self.builds.counts,
            {"Child": before.get("Child", 0) + 1, "Outer": before.get("Outer", 0) + 1},
        )

    def test_failure_builds_nothing_at_any_level(self):
        before = self.builds.snapshot()
        with self.assertRaises(marshmallow.ValidationError) as ctx:
            validate_for_load(
                self.schema,
                {"child": {"count": "nope"}, "name": 999},
            )
        # Existing nested error field localization is preserved.
        self.assertIn("child", ctx.exception.messages)
        self.assertIn("count", ctx.exception.messages["child"])
        self.assertIn("name", ctx.exception.messages)
        self.assertEqual(self.builds.counts, before)

    def test_cached_schema_still_works_after_failure(self):
        with self.assertRaises(marshmallow.ValidationError):
            validate_for_load(self.schema, {"child": {"count": "bad"}, "name": "x"})
        again = validate_for_load(self.schema, {"child": {"count": 4}, "name": "x"})
        self.assertEqual(again.child.checked, 8)

    def test_many(self):
        results = validate_for_load(
            self.schema,
            [
                {"child": {"count": 1}, "name": "a"},
                {"child": {"count": 2, "checked": None}, "name": "b"},
            ],
            many=True,
        )
        self.assertEqual([item.child.checked for item in results], [2, None])


class TestCustomConstructor(unittest.TestCase):
    def test_init_false_field_accepted_by_custom_init_is_constructor_arg(self):
        class WithCustomInit:
            class Meta:
                include_non_init = True

            value: int
            derived: int = field(init=False, default=0)

            def __init__(self, value: int, derived: int = -1):
                self.value = value
                self.derived = derived

        WithCustomInit = dataclasses.dataclass(WithCustomInit)
        schema_cls = class_schema(WithCustomInit)

        self.assertEqual(
            schema_cls._constructor_parameter_names, frozenset({"value", "derived"})
        )
        # The custom constructor owns this field, so it is never rebound later.
        self.assertEqual(schema_cls._post_construct_fields, ())

        result = schema_cls().load({"value": 3, "derived": 42})
        self.assertEqual((result.value, result.derived), (3, 42))


class TestFrozenDataclass(unittest.TestCase):
    def test_frozen_non_construct_field_is_not_reassigned(self):
        @dataclasses.dataclass(frozen=True)
        class Frozen:
            class Meta:
                include_non_init = True

            value: int
            memo: Optional[str] = field(init=False, default=None)

        schema = class_schema(Frozen)()
        self.assertTrue(schema._dataclass_frozen)
        self.assertEqual(schema.load({"value": 1}).memo, None)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            schema.load({"value": 1, "memo": "x"})

    def test_frozen_works_with_pure_prevalidation_when_omitted(self):
        @dataclasses.dataclass(frozen=True)
        class Frozen:
            class Meta:
                include_non_init = True

            value: int
            memo: Optional[str] = field(init=False, default=None)

        result = validate_for_load(class_schema(Frozen)(), {"value": 1})
        self.assertEqual(result, Frozen(value=1))

    def test_frozen_supplied_field_still_raises_after_validation(self):
        builds = ConstructionCounter()

        @dataclasses.dataclass(frozen=True)
        class Frozen:
            class Meta:
                include_non_init = True

            value: int
            memo: Optional[str] = field(init=False, default=None)

            def __post_init__(self):
                builds.tick("Frozen")

        schema = class_schema(Frozen)()
        with self.assertRaises(dataclasses.FrozenInstanceError):
            validate_for_load(schema, {"value": 1, "memo": "x"})
        # The constructor ran exactly once (no retry / double construction).
        self.assertEqual(builds.counts, {"Frozen": 1})


class TestPartialAndFieldDirections(unittest.TestCase):
    def test_partial(self):
        @dataclasses.dataclass
        class Partial:
            class Meta:
                include_non_init = True

            a: int = 0
            b: str = "default"
            note: Optional[str] = field(init=False, default=None)

        schema = class_schema(Partial)()
        result = schema.load({}, partial=True)
        self.assertEqual((result.a, result.b, result.note), (0, "default", None))
        self.assertEqual(schema.load({"a": 1, "note": "hi"}).note, "hi")
        self.assertEqual(
            validate_for_load(schema, {"note": "z"}, partial=True).note, "z"
        )

    def test_load_only_and_dump_only(self):
        @dataclasses.dataclass
        class Directed:
            class Meta:
                include_non_init = True

            secret: str = field(metadata={"load_only": True})
            visible: str = field(metadata={"dump_only": True}, default="v")
            memo: Optional[str] = field(
                init=False, default=None, metadata={"load_only": True}
            )

        schema = class_schema(Directed)()
        loaded = schema.load({"secret": "s", "memo": "m"})
        self.assertEqual((loaded.secret, loaded.visible, loaded.memo), ("s", "v", "m"))
        dumped = schema.dump(loaded)
        self.assertNotIn("secret", dumped)
        self.assertNotIn("memo", dumped)
        self.assertEqual(dumped["visible"], "v")


class TestDefaultPathUnchanged(unittest.TestCase):
    def test_init_false_excluded_without_opt_in(self):
        @dataclasses.dataclass
        class Plain:
            important: int = 0
            unimportant: int = field(init=False, default=0)

        schema = class_schema(Plain)()
        self.assertNotIn("unimportant", schema.fields)
        result = schema.load(
            {"important": 9, "unimportant": 9}, unknown=marshmallow.EXCLUDE
        )
        self.assertEqual(result, Plain(important=9))
        self.assertEqual(result.unimportant, 0)

    def test_error_field_location_preserved(self):
        @dataclasses.dataclass
        class Simple:
            name: str

        schema = class_schema(Simple)()
        with self.assertRaises(marshmallow.ValidationError) as ctx:
            schema.load({"name": 123})
        self.assertIn("name", ctx.exception.messages)


class TestPreValidationContainersAndDefaults(unittest.TestCase):
    def test_nested_list_tuple_and_dict_are_materialized(self):
        builds = ConstructionCounter()

        # A unique class name avoids marshmallow's name-based class registry
        # colliding with the other same-named ``Child`` classes in this file.
        @dataclasses.dataclass
        class ContainerChild:
            class Meta:
                include_non_init = True

            count: int
            checked: Optional[int] = field(init=False, default=None)

            def __post_init__(self):
                builds.tick("ContainerChild")
                if self.checked is None:
                    self.checked = self.count * 2

        @dataclasses.dataclass
        class Wrap:
            class Meta:
                include_non_init = True

            kids: List[ContainerChild]
            pair: Tuple[ContainerChild, ContainerChild]
            mapping: Dict[str, ContainerChild]

        schema = class_schema(Wrap)()
        result = validate_for_load(
            schema,
            {
                "kids": [{"count": 1}, {"count": 2, "checked": 0}],
                "pair": [{"count": 3}, {"count": 4}],
                "mapping": {"a": {"count": 5}},
            },
        )
        self.assertEqual([c.checked for c in result.kids], [2, 0])
        self.assertIsInstance(result.kids[0], ContainerChild)
        self.assertEqual(tuple(c.checked for c in result.pair), (6, 8))
        self.assertEqual(result.mapping["a"].checked, 10)
        self.assertEqual(builds.counts["ContainerChild"], 5)

    def test_explicit_load_default_honoured_on_omission(self):
        @dataclasses.dataclass
        class WithDefault:
            class Meta:
                include_non_init = True

            n: int
            tag: Optional[str] = field(
                init=False, default=None, metadata={"load_default": "auto"}
            )

        schema = class_schema(WithDefault)()
        self.assertEqual(schema.load({"n": 1}).tag, "auto")
        self.assertEqual(schema.load({"n": 1, "tag": "given"}).tag, "given")
        self.assertEqual(
            validate_for_load(schema, {"n": 1}).tag, "auto"
        )


if __name__ == "__main__":
    unittest.main()
