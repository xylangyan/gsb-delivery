"""Tests for mimesis.replay."""

from __future__ import annotations

import random as random_module

import pytest

from mimesis import Schema
from mimesis.exceptions import (
    ReplayCycleError,
    ReplayDeclarationError,
    ReplayFieldError,
)
from mimesis.locales import Locale
from mimesis.replay import (  # noqa: TC001
    Replay,
    ReplayColumnGroup,
    ReplayContext,
    ReplayField,
    ReplayPage,
    ReplayRow,
    ReplaySchema,
    ReplayTable,
    SchemaReplay,
    derive,
    nested,
    provided,
)


SEED = 0xFF


def build_positions(
    order: tuple[str, ...] = ("id", "name", "quantity"),
    *,
    reviewer: bool = False,
    table_id: str = "positions",
    version: str | int = "2026-11",
    seed: int = SEED,
) -> ReplaySchema:
    table = ReplaySchema(table_id, version=version, seed=seed, locale=Locale.EN)
    declarations = {
        "id": provided("increment"),
        "name": provided("word"),
        "quantity": provided("integer_number", start=1, end=100),
    }
    for field_id in order:
        table.field(field_id, declarations[field_id])
    if reviewer:
        table.field("reviewer", provided("full_name"))
    return table


class TestExports:
    def test_public_aliases(self) -> None:
        assert Replay is ReplaySchema
        assert ReplayTable is ReplaySchema
        assert SchemaReplay is ReplaySchema

    def test_importable_from_package_root(self) -> None:
        import mimesis

        assert mimesis.ReplaySchema is ReplaySchema
        assert mimesis.ReplayField is ReplayField
        assert mimesis.ReplayPage is ReplayPage


class TestStableIdentity:
    def test_same_ids_and_version_replay_identically(self) -> None:
        first = build_positions().create(rows=3)
        second = build_positions().create(rows=3)
        assert first.to_dicts() == second.to_dicts()

    def test_field_order_does_not_change_values(self) -> None:
        original = build_positions().create(rows=3)
        reordered = build_positions(("quantity", "name", "id")).create(rows=3)

        for old_row, new_row in zip(original, reordered, strict=True):
            for field_id in ("id", "name", "quantity"):
                assert old_row.by_id(field_id) == new_row.by_id(field_id)

    def test_adding_unrelated_field_does_not_change_values(self) -> None:
        original = build_positions().create(rows=3)
        extended = build_positions(reviewer=True).create(rows=3)

        for old_row, new_row in zip(original, extended, strict=True):
            for field_id in ("id", "name", "quantity"):
                assert old_row.by_id(field_id) == new_row.by_id(field_id)

    def test_different_seed_changes_values(self) -> None:
        first = build_positions(seed=1).create(rows=3)
        second = build_positions(seed=2).create(rows=3)
        assert first.to_dicts() != second.to_dicts()

    def test_different_version_changes_values(self) -> None:
        first = build_positions(version="v1").create(rows=3)
        second = build_positions(version="v2").create(rows=3)
        assert first.to_dicts() != second.to_dicts()

    def test_different_table_identity_changes_values(self) -> None:
        first = build_positions(table_id="positions").create(rows=3)
        second = build_positions(table_id="other").create(rows=3)
        assert first.to_dicts() != second.to_dicts()

    def test_explicit_row_ids_are_stable(self) -> None:
        table = build_positions()
        rows = table.create(row_ids=["a", "b", "c"])
        again = table.create(row_ids=["c", "b", "a"])

        assert rows[0].to_dict() == again[2].to_dict()
        assert rows[1].to_dict() == again[1].to_dict()
        assert rows[2].to_dict() == again[0].to_dict()

    def test_duplicate_row_ids_rejected(self) -> None:
        with pytest.raises(ReplayDeclarationError, match="Duplicate"):
            build_positions().create(row_ids=["x", "x"])


class TestShardingAndReopen:
    def test_shards_cover_distinct_rows_with_stable_values(self) -> None:
        full = build_positions().create(rows=6)
        shards = [
            build_positions().create(rows=6, shard=index, shards=3)
            for index in range(3)
        ]

        seen = [row_id for shard in shards for row_id in shard.row_ids]
        assert sorted(seen) == sorted(full.row_ids)

        for shard in shards:
            for row_id, row in zip(shard.row_ids, shard, strict=True):
                expected = full.by_row_id(row_id)
                assert row.to_dict() == expected.to_dict()

    def test_resume_from_middle_matches_full_page(self) -> None:
        full = build_positions(reviewer=True).create(rows=5)
        resumed = build_positions(reviewer=True).resume(2, rows=3)

        assert resumed.row_ids == full.row_ids[2:5]
        assert resumed.to_dicts() == full.to_dicts()[2:5]

    def test_page_slicing(self) -> None:
        full = build_positions().create(rows=7)
        page = build_positions().create(page=1, page_size=3)
        assert page.row_ids == full.row_ids[3:6]
        assert page.to_dicts() == full.to_dicts()[3:6]

    def test_invalid_shard_spec(self) -> None:
        table = build_positions()
        with pytest.raises(ReplayDeclarationError, match="shard"):
            table.create(rows=4, shard=3, shards=3)
        with pytest.raises(ReplayDeclarationError, match="shards"):
            table.create(rows=4, shard=0, shards=0)

    def test_resume_and_start_conflict(self) -> None:
        table = build_positions()
        with pytest.raises(ReplayDeclarationError, match="resume_from"):
            table.create(rows=2, start=1, resume_from=1)


class TestDerivedFields:
    def _table(self) -> ReplaySchema:
        table = ReplaySchema("kpi", version=1, seed=7, locale=Locale.EN)
        table.field("base", provided("integer_number", start=1, end=10))
        table.field("other", provided("integer_number", start=1, end=10))
        table.field(
            "double",
            derive(lambda ctx: ctx["base"] * 2, depends_on=["base"]),
        )
        table.field(
            "indep",
            derive(lambda ctx: ctx["other"] + 1, depends_on=["other"]),
        )
        return table

    def test_derived_uses_sibling_fields(self) -> None:
        page = self._table().create(rows=4)
        for row in page:
            assert row["double"] == row["base"] * 2
            assert row["indep"] == row["other"] + 1

    def test_changing_dependency_only_changes_affected_chain(self) -> None:
        before = self._table().create(rows=8)

        table = self._table()
        table.replace_field_id("base", "base_renamed")
        after = table.create(rows=8)

        assert [row["base"] for row in after] != [row["base"] for row in before]
        assert [row["double"] for row in after] != [
            row["double"] for row in before
        ]
        assert [row["indep"] for row in after] == [
            row["indep"] for row in before
        ]

    def test_dependency_by_display_name(self) -> None:
        table = ReplaySchema("named", version=1, seed=3, locale=Locale.EN)
        table.field("f1", provided("integer_number", start=1, end=5), name="width")
        table.field(
            "f2",
            derive(lambda ctx: ctx["width"] * 3, depends_on=["width"]),
            name="triple",
        )
        page = table.create(rows=3)
        for row in page:
            assert row["triple"] == row["width"] * 3

    def test_context_exposes_identities_and_isolated_random(self) -> None:
        captured: list[ReplayContext] = []

        def capture(ctx: ReplayContext) -> int:
            captured.append(ctx)
            return ctx.random.randint(1, 100)

        table = ReplaySchema("ctx", version=1, seed=5, locale=Locale.EN)
        table.field("base", provided("integer_number", start=1, end=5))
        table.field(
            "derived",
            derive(capture, depends_on=["base"]),
            name="derived",
        )
        page = table.create(row_ids=["row-a"])

        context = captured[0]
        assert context.row_id == "row-a"
        assert context.field_id == "derived"
        assert context.seed == 5
        assert context["base"] == page[0]["base"]
        assert isinstance(context.random, random_module.Random)

    def test_derived_may_accept_two_arguments(self) -> None:
        table = ReplaySchema("arity", version=1, seed=5, locale=Locale.EN)
        table.field("base", provided("integer_number", start=1, end=5))
        table.field(
            "derived",
            derive(lambda ctx, rng: rng.randint(0, 9), depends_on=["base"]),
        )
        assert 0 <= table.create(rows=1)[0]["derived"] <= 9


class TestDuplicateDisplayNames:
    def test_same_display_name_is_kept_by_identity(self) -> None:
        table = ReplaySchema("dup", version=1, seed=3, locale=Locale.EN)
        table.field("name_a", provided("word"), name="label")
        table.field("name_b", provided("word"), name="label")
        row = table.create(rows=1)[0]

        assert isinstance(row["label"], ReplayColumnGroup)
        group = row["label"]
        assert set(group) == {"name_a", "name_b"}
        assert row.by_id("name_a") == group["name_a"]
        assert row.by_id("name_b") == group["name_b"]

        # The plain mapping identifies both values by field identity.
        assert row.to_dict() == {
            "label": {"name_a": group["name_a"], "name_b": group["name_b"]}
        }

    def test_field_order_does_not_affect_duplicates(self) -> None:
        def make(order: tuple[str, ...]) -> dict:
            table = ReplaySchema("dup", version=1, seed=3, locale=Locale.EN)
            for field_id in order:
                table.field(field_id, provided("word"), name="label")
            return table.create(row_ids=["r"])[0].to_dict()

        first = make(("a", "b"))
        second = make(("b", "a"))
        assert first == second


class TestCycles:
    def test_direct_self_cycle(self) -> None:
        table = ReplaySchema("cycle", version=1, seed=1, locale=Locale.EN)
        table.field(
            "a",
            derive(lambda ctx: ctx["a"], depends_on=["a"]),
        )
        with pytest.raises(ReplayCycleError) as error:
            table.create(rows=1)
        assert error.value.fields == ["a"]

    def test_two_field_cycle_names_actual_fields(self) -> None:
        table = ReplaySchema("cycle", version=1, seed=1, locale=Locale.EN)
        table.field(
            "alpha",
            derive(lambda ctx: ctx["beta"] + 1, depends_on=["beta"]),
        )
        table.field(
            "beta",
            derive(lambda ctx: ctx["alpha"] + 1, depends_on=["alpha"]),
        )
        with pytest.raises(ReplayCycleError) as error:
            table.create(rows=1)

        assert set(error.value.fields) == {"alpha", "beta"}
        message = str(error.value)
        assert "alpha" in message
        assert "beta" in message

    def test_cycle_is_detected_before_any_value_is_produced(self) -> None:
        produced: list[str] = []

        def provider() -> str:
            produced.append("x")
            return "x"

        table = ReplaySchema("cycle", version=1, seed=1, locale=Locale.EN)
        table.field("first", provider)
        table.field(
            "a",
            derive(lambda ctx: ctx["b"], depends_on=["b"]),
        )
        table.field(
            "b",
            derive(lambda ctx: ctx["a"], depends_on=["a"]),
        )

        with pytest.raises(ReplayCycleError):
            table.create(rows=1)
        assert produced == []

    def test_cycle_error_does_not_return_partial_page(self) -> None:
        table = ReplaySchema("cycle", version=1, seed=1, locale=Locale.EN)
        table.field("a", derive(lambda ctx: ctx["b"], depends_on=["b"]))
        table.field("b", derive(lambda ctx: ctx["a"], depends_on=["a"]))

        with pytest.raises(ReplayCycleError):
            table.create(rows=3)

    def test_unknown_dependency(self) -> None:
        table = ReplaySchema("missing", version=1, seed=1, locale=Locale.EN)
        table.field("a", derive(lambda ctx: 1, depends_on=["ghost"]))
        with pytest.raises(ReplayFieldError, match="ghost"):
            table.create(rows=1)

    def test_ambiguous_display_dependency(self) -> None:
        table = ReplaySchema("ambiguous", version=1, seed=1, locale=Locale.EN)
        table.field("a", provided("word"), name="label")
        table.field("b", provided("word"), name="label")
        table.field("c", derive(lambda ctx: 1, depends_on=["label"]))
        with pytest.raises(ReplayFieldError, match="label"):
            table.create(rows=1)


class TestNesting:
    def _tables(self) -> tuple[ReplaySchema, ReplaySchema]:
        parts = ReplaySchema("parts", version=1, seed=3, locale=Locale.EN)
        parts.field("part_id", provided("increment"), name="part_id")
        parts.field("name", provided("word"), name="name")

        warehouses = ReplaySchema("warehouses", version=1, seed=3, locale=Locale.EN)
        warehouses.field("warehouse_id", provided("increment"), name="warehouse_id")
        warehouses.field("parts", nested(parts, count=2), name="parts")
        return parts, warehouses

    def test_nested_rows_have_nested_name_field(self) -> None:
        _, warehouses = self._tables()
        page = warehouses.create(rows=2)

        for row in page:
            assert len(row["parts"]) == 2
            for part in row["parts"]:
                assert "name" in part
                assert isinstance(part["name"], str)

    def test_nested_values_are_stable(self) -> None:
        _, first = self._tables()
        _, second = self._tables()
        assert first.create(rows=2).to_dicts() == second.create(rows=2).to_dicts()

    def test_self_nesting_is_a_cycle(self) -> None:
        table = ReplaySchema("nodes", version=1, seed=1, locale=Locale.EN)
        table.field("name", provided("word"), name="name")
        table.field("children", nested(table, count=1), name="children")

        with pytest.raises(ReplayCycleError):
            table.create(rows=1)


class TestIsolation:
    def test_global_seed_is_not_shared_with_plain_field(self) -> None:
        state_before = random_module.getstate()
        table = build_positions(seed=123)
        table.create(rows=5)
        assert random_module.getstate() == state_before

    def test_replay_does_not_disturb_regular_schema_order(self) -> None:
        def build_regular() -> list[dict]:
            field = __import__("mimesis").Field(Locale.EN, seed=SEED)
            schema = Schema(
                lambda: {
                    "id": field("increment"),
                    "word": field("word"),
                },
                iterations=3,
            )
            return schema.create()

        baseline = build_regular()
        build_positions().create(rows=5)
        assert build_regular() == baseline

    def test_reseed_only_affects_replay_instance(self) -> None:
        table = build_positions(seed=1)
        before = table.create(rows=2)
        table.reseed(2)
        after = table.create(rows=2)
        assert before.to_dicts() != after.to_dicts()


class TestDeclaration:
    def test_field_requires_non_empty_identity(self) -> None:
        with pytest.raises(ReplayDeclarationError):
            ReplaySchema("", seed=1)

    def test_duplicate_field_identity_rejected(self) -> None:
        table = ReplaySchema("dup-field", seed=1)
        table.field("a", provided("word"))
        with pytest.raises(ReplayDeclarationError, match="already declared"):
            table.field("a", provided("word"))

    def test_multiple_value_sources_rejected(self) -> None:
        with pytest.raises(ReplayDeclarationError, match="more than one"):
            ReplayField("a", "word", value="x")

    def test_constant_value(self) -> None:
        table = ReplaySchema("const", seed=1)
        table.field("kind", value="depot")
        assert table.create(rows=2)[0]["kind"] == "depot"

    def test_dotted_path_creates_nested_mapping(self) -> None:
        table = ReplaySchema("path", seed=1, locale=Locale.EN)
        table.field("part_name", provided("word"), path="warehouse.name")
        row = table.create(rows=1)[0]
        assert isinstance(row["warehouse"], dict)
        assert row["warehouse"]["name"] == row.by_id("part_name")

    def test_remove_field(self) -> None:
        table = ReplaySchema("remove", seed=1)
        table.field("a", provided("word"))
        table.remove_field("a")
        assert table.field_ids == ()
        with pytest.raises(ReplayFieldError):
            table.remove_field("a")

    def test_replace_field_id_updates_dependencies(self) -> None:
        table = ReplaySchema("replace", seed=1, locale=Locale.EN)
        table.field("a", provided("integer_number", start=1, end=3))
        table.field("b", derive(lambda ctx: ctx["a"], depends_on=["a"]))
        table.replace_field_id("a", "base")
        row = table.create(rows=1)[0]
        assert row.by_id("b") == row.by_id("base")

    def test_page_helpers(self) -> None:
        page = build_positions().create(rows=3)
        assert page.column("name") == [row["name"] for row in page]
        assert page.to_dicts() == [row.to_dict() for row in page]
        assert page.to_dicts(by="id")[0]["id"] == 1
        assert isinstance(page.rows, ReplayPage)

    def test_row_helpers(self) -> None:
        row = build_positions().create(rows=1)[0]
        assert isinstance(row, ReplayRow)
        assert row["id"] == row.by_id("id")
        assert row.get_by_id("missing") is None
        assert set(row.identity) == {"id", "name", "quantity"}

    def test_repr(self) -> None:
        table = build_positions()
        assert "positions" in repr(table)
        assert "ReplayField" in repr(table.fields[0])
