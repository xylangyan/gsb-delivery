# coding: utf-8

# Copyright 2014-2025 Álvaro Justen <https://github.com/turicas/rows/>
#    This program is free software: you can redistribute it and/or modify it under the terms of the GNU Lesser General
#    Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option)
#    any later version.
#    This program is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the implied
#    warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU Lesser General Public License for
#    more details.
#    You should have received a copy of the GNU Lesser General Public License along with this program.  If not, see
#    <http://www.gnu.org/licenses/>.

from __future__ import unicode_literals

import unittest
from decimal import Decimal

import rows
from rows import fields
from rows.rowfile import (
    AmbiguityReport,
    Cell,
    CellState,
    MappingStatus,
    RowFile,
    SignedContentCache,
    TypeConflictError,
    apply_header_patch,
    combine_header_rows,
    expand_merged_row,
    map_field,
    map_fields,
    merge_rowfiles,
    unify_field_types,
)


class HeaderTestCase(unittest.TestCase):
    def test_expand_merged_fill_reads_from_previous_column(self):
        row = ["steel", None, "", "alloy", None]
        assert expand_merged_row(row, mode="fill") == ["steel", "steel", "steel", "alloy", "alloy"]

    def test_expand_merged_literal_keeps_real_names(self):
        row = ["steel", None, "", "alloy", None]
        assert expand_merged_row(row, mode="literal") == ["steel", None, None, "alloy", None]

    def test_expand_merged_invalid_mode(self):
        with self.assertRaises(ValueError):
            expand_merged_row(["a"], mode="unknown")

    def test_combine_two_row_header_with_merged_category(self):
        header = [["steel", None, "alloy"], ["qty", "weight", "qty"]]
        assert combine_header_rows(header, merged="fill") == ["steel_qty", "steel_weight", "alloy_qty"]

    def test_combine_same_looking_names_are_made_unique(self):
        header = [["steel", "alloy"], ["qty", "qty"]]
        assert combine_header_rows(header) == ["steel_qty", "alloy_qty"]
        header = [["steel", None], ["qty", "qty"]]
        assert combine_header_rows(header, merged="fill") == ["steel_qty", "steel_qty_2"]

    def test_collapsed_second_row_fill_vs_literal(self):
        # A collapsed segment on the second header row: one version reads the name from the
        # previous column, the other uses the real name written on the header.
        header = [["steel", "alloy"], ["weight", None]]
        assert combine_header_rows(header, merged="fill") == ["steel_weight", "alloy_weight"]
        assert combine_header_rows(header, merged="literal") == ["steel_weight", "alloy"]


class MappingTestCase(unittest.TestCase):
    def test_direct_attribution(self):
        mapping = map_field("steel_qty", ["steel_qty", "alloy_qty"])
        assert mapping.status == MappingStatus.DIRECT
        assert mapping.target == "steel_qty"

    def test_rename_correspondence_from_input(self):
        mapping = map_field("steel_qty", ["steel_quantity"], rename_map={"steel_qty": "steel_quantity"})
        assert mapping.status == MappingStatus.RENAMED
        assert mapping.target == "steel_quantity"

    def test_existing_attribution_wins_over_rename_map(self):
        mapping = map_field("steel_qty", ["steel_qty", "steel_quantity"], rename_map={"steel_qty": "steel_quantity"})
        assert mapping.status == MappingStatus.DIRECT
        assert mapping.target == "steel_qty"

    def test_ambiguous_and_missing(self):
        mapping = map_field("steel qty", ["steel_qty", "Steel_Qty"])
        assert mapping.status == MappingStatus.AMBIGUOUS
        assert set(mapping.candidates) == {"steel_qty", "Steel_Qty"}
        mapping = map_field("copper_qty", ["steel_qty"])
        assert mapping.status == MappingStatus.MISSING
        assert mapping.target is None

    def test_map_fields(self):
        mappings = map_fields(["a", "b"], ["a", "c"], rename_map={"b": "c"})
        assert mappings["a"].status == MappingStatus.DIRECT
        assert mappings["b"].status == MappingStatus.RENAMED


class TypeUnificationTestCase(unittest.TestCase):
    def test_numeric_promotion(self):
        assert unify_field_types([fields.IntegerField, fields.FloatField]) is fields.FloatField
        assert unify_field_types([fields.IntegerField, fields.DecimalField]) is fields.DecimalField
        assert unify_field_types([fields.IntegerField, fields.IntegerField]) is fields.IntegerField

    def test_percent_is_never_promoted_with_plain_numbers(self):
        # `15` (received quantity) and `15%` (rework ratio) on the same column position cannot be
        # promoted into the same float field.
        with self.assertRaises(TypeConflictError):
            unify_field_types([fields.IntegerField, fields.PercentField])
        with self.assertRaises(TypeConflictError):
            unify_field_types([fields.FloatField, fields.PercentField])
        assert unify_field_types([fields.PercentField, fields.PercentField]) is fields.PercentField

    def test_fallback_to_text(self):
        assert unify_field_types([fields.IntegerField, fields.TextField]) is fields.TextField
        assert unify_field_types([]) is fields.TextField


class RowFileTestCase(unittest.TestCase):
    def test_from_rows_detects_types_and_states(self):
        rowfile = RowFile.from_rows(
            [["steel", "alloy"], ["qty", "qty"]],
            [["15", "3"], [None, ""], ["7", None]],
            defaults={"alloy_qty": 0},
        )
        assert rowfile.field_names == ["steel_qty", "alloy_qty"]
        assert rowfile.fields["steel_qty"] is fields.IntegerField
        first, second, third = rowfile
        assert first[0] == Cell(15, CellState.FILLED)
        assert second[0] == Cell(None, CellState.MISSING)
        assert second[1] == Cell("", CellState.EMPTY)
        assert third[1] == Cell(0, CellState.DEFAULT)

    def test_from_rows_rejects_wide_rows(self):
        with self.assertRaises(ValueError):
            RowFile.from_rows([["a"], ["x"]], [["1", "2"]])

    def test_percent_and_integer_columns(self):
        rowfile = RowFile.from_rows([["qty", "ratio"]], [["15", "15%"]])
        assert rowfile.fields["qty"] is fields.IntegerField
        assert rowfile.fields["ratio"] is fields.PercentField
        assert rowfile[0][1] == Cell(Decimal("0.15"), CellState.FILLED)

    def test_to_table_flattens(self):
        rowfile = RowFile.from_rows([["qty"]], [["5"], [""], [None]])
        table = rowfile.to_table()
        assert isinstance(table, rows.Table)
        assert table[0].qty == 5
        assert table[1].qty is None  # empty string flattened to null on a non-text field
        assert table[2].qty is None


class ExportTestCase(unittest.TestCase):
    def test_export_csv_keeps_missing_empty_default_distinction(self):
        rowfile = RowFile.from_rows([["qty", "note"]], [["15", "hello"], ["", ""]])
        content = rowfile.export_csv()
        assert content.splitlines()[1] == "15,hello"
        assert content.splitlines()[2] == '"",""'
        rowfile2 = RowFile.from_rows([["qty"]], [[None], ["5"]], defaults={"qty": 5})
        content2 = rowfile2.export_csv()
        assert content2.splitlines()[1] == '"5"'  # default value used: quoted
        assert content2.splitlines()[2] == "5"  # explicitly filled: plain

    def test_csv_roundtrip_recovers_states(self):
        rowfile = RowFile.from_rows(
            [["qty", "note"]],
            [["15", "hello"], [None, ""], ["3", "world"]],
            defaults={"qty": 3},
        )
        content = rowfile.export_csv()
        import io

        reread = RowFile.import_state_csv(io.StringIO(content), defaults={"qty": 3})
        assert reread.field_names == rowfile.field_names
        for original, recovered in zip(rowfile, reread):
            assert original == recovered

    def test_csv_is_re_readable_by_rows(self):
        rowfile = RowFile.from_rows([["qty", "note"]], [["15", "hello"], ["3", "world"]])
        content = rowfile.export_csv()
        import io

        table = rows.import_from_csv(io.BytesIO(content.encode("utf-8")))
        assert table.field_names == ["qty", "note"]
        assert table[0].qty == 15
        assert table[1].note == "world"

    def test_export_postgres_sql_necessary_columns_and_null_distinction(self):
        rowfile = RowFile.from_rows(
            [["qty", "note"]],
            [["15", "hello"], [None, ""], [None, None]],
            defaults={"qty": 0},
        )
        sql = rowfile.export_postgres_sql("deliveries", fields=["qty"])
        assert 'CREATE TABLE IF NOT EXISTS "deliveries"' in sql
        assert '"qty" INTEGER DEFAULT 0' in sql
        assert '"note"' not in sql  # only the necessary columns go to the database
        assert "(15)" in sql
        assert "(0)" in sql
        sql = rowfile.export_postgres_sql("deliveries")
        assert "(15, 'hello')" in sql
        assert "(0, '')" in sql  # empty string is not NULL
        assert "(0, NULL)" in sql  # not filled is NULL

    def test_export_postgres_sql_unknown_fields(self):
        rowfile = RowFile.from_rows([["qty"]], [["15"]])
        with self.assertRaises(ValueError):
            rowfile.export_postgres_sql("deliveries", fields=["nope"])


class MergeTestCase(unittest.TestCase):
    def test_merge_same_position_integer_and_percent_not_promoted(self):
        first = RowFile.from_rows([["qty"]], [["15"], ["7"]])
        second = RowFile.from_rows([["qty"]], [["15%"]])
        report = AmbiguityReport()
        merged = merge_rowfiles([first, second], report=report)
        # The existing attribution is kept for the first delivery; the conflicting percent column
        # gets its own field instead of being promoted into a shared float field.
        assert merged.field_names == ["qty", "qty_percent"]
        assert merged.fields["qty"] is fields.IntegerField
        assert merged.fields["qty_percent"] is fields.PercentField
        assert merged[0][0] == Cell(15, CellState.FILLED)
        assert merged[0][1] == Cell(None, CellState.MISSING)
        assert merged[2][0] == Cell(None, CellState.MISSING)
        assert merged[2][1] == Cell(Decimal("0.15"), CellState.FILLED)
        # The report records the actual header, the original row, the default behavior and the
        # remaining legal mappings.
        assert len(report) == 1
        record = report.records[0]
        assert record.header == (("qty",),)
        assert record.row == ("15%",)
        assert "qty_percent" in record.default_behavior
        assert any("text" in mapping for mapping in record.legal_mappings)
        rendered = report.render()
        assert "actual header" in rendered
        assert "original row" in rendered
        assert "legal mappings" in rendered

    def test_merge_compatible_types(self):
        first = RowFile.from_rows([["qty"]], [["15"]])
        second = RowFile.from_rows([["qty"]], [["1.5"]])
        merged = merge_rowfiles([first, second])
        assert merged.field_names == ["qty"]
        assert merged.fields["qty"] is fields.FloatField
        assert len(merged) == 2

    def test_merge_rename_map_from_input(self):
        first = RowFile.from_rows([["qty"]], [["15"]])
        second = RowFile.from_rows([["quantity"]], [["7"]])
        merged = merge_rowfiles([first, second], rename_map={"quantity": "qty"})
        assert merged.field_names == ["qty"]
        assert [row[0].value for row in merged] == [15, 7]


class HeaderPatchTestCase(unittest.TestCase):
    def test_apply_header_patch_reuses_signed_cells(self):
        rowfile = RowFile.from_rows([["steel"], ["qty"]], [["15"]])
        patched, mappings, report = apply_header_patch(
            rowfile,
            [["steel"], ["quantity"]],
            rename_map={"steel_qty": "steel_quantity"},
        )
        assert mappings["steel_qty"].status == MappingStatus.RENAMED
        assert patched.field_names == ["steel_quantity"]
        assert not report
        # The signed content was not re-read: the very same cells are reused.
        assert patched[0][0] == rowfile[0][0]

    def test_apply_header_patch_unattributed_field_is_reported(self):
        rowfile = RowFile.from_rows([["steel"], ["qty"]], [["15"]])
        patched, mappings, report = apply_header_patch(rowfile, [["steel"], ["weight"]])
        assert mappings["steel_qty"].status == MappingStatus.MISSING
        assert patched.field_names == ["steel_qty"]  # kept under its signed name
        assert len(report) == 1
        record = report.records[0]
        assert record.header == (("steel",), ("weight",))
        assert record.row == ("15",)
        assert "steel_qty" in record.default_behavior
        assert record.legal_mappings

    def test_header_patch_does_not_re_read_signed_content(self):
        cache = SignedContentCache()
        data = [["15"], ["7"]]
        first = RowFile.from_rows([["qty"]], data, cache=cache)
        assert cache.misses == 1
        assert cache.hits == 0
        # The factory supplies only a small header patch: the unchanged signed content is not
        # re-read (cache hit) and the cells are identical.
        second = RowFile.from_rows([["quantity"]], data, cache=cache)
        assert cache.hits == 1
        assert second.field_names == ["quantity"]
        assert list(first.value_rows()) == list(second.value_rows())
        assert second[0][0] == Cell(15, CellState.FILLED)


class AmbiguityReportTestCase(unittest.TestCase):
    def test_empty_report(self):
        report = AmbiguityReport()
        assert not report
        assert report.render() == "No ambiguities."

    def test_render(self):
        report = AmbiguityReport()
        report.add(
            header=[["steel", None], ["qty", "qty"]],
            row=["15", "15%"],
            default_behavior="kept as separate fields",
            legal_mappings=["read as text", "rename through rename_map"],
        )
        assert len(report) == 1
        assert bool(report)
        rendered = report.render()
        assert "actual header: [['steel', None], ['qty', 'qty']]" in rendered
        assert "original row: ['15', '15%']" in rendered
        assert "default behavior: kept as separate fields" in rendered
        assert "- read as text" in rendered


if __name__ == "__main__":
    unittest.main()
