"""
Scenario tests for the optional formula credentials added to
``agate.Table.from_xlsx``.

Every layout here mirrors the GSB1109-PERSONAL-62265 task brief: the small
receipt roll (remark row / header row / formula caches), the same-shaped
decoy page, and the two shared-formula pages that both use shared index 0.
"""

import decimal

import agate
import pytest

import agateexcel  # noqa: F401  (monkeypatches agate.Table.from_xlsx)
from agateexcel import read_xlsx_with_credentials
from tests.gsb_xlsx_factory import (
    build_plain_workbook,
    build_small_roll,
    build_shared_pair,
    build_zero_bool_workbook,
)


def _read_creds(path, **kwargs):
    table = agate.Table.from_xlsx(path, formula_credentials=True, **kwargs)
    return table, table.formula_credentials


class TestSmallRoll:
    def test_exact_three_rows_and_credentials(self, tmp_path):
        path = build_small_roll(str(tmp_path / "small.xlsx"))

        table, creds = _read_creds(
            path, sheet="小卷", skip_lines=1, header=True, row_limit=3
        )

        # Only original physical rows 3, 4, 5 are delivered; row 6 (80) is excluded.
        assert len(table.rows) == 3
        assert table.column_names == ("金额",)
        assert isinstance(table.columns[0].data_type, agate.Number)
        assert [list(row.values()) for row in table.rows] == [
            [decimal.Decimal("7")],
            [None],
            [decimal.Decimal("0")],
        ]

        assert creds.sheet_name == "小卷"
        assert creds.sheet_index == 0
        assert creds.physical_path == "xl/worksheets/sheet1.xml"
        assert creds.selected_rows == (3, 4, 5)
        assert set(creds.by_address) == {"A3", "A4", "A5"}

        literal = creds.by_address["A3"]
        assert literal.has_formula is False
        assert literal.formula is None
        assert literal.value == 7
        assert literal.value_source == "literal"

        uncomputed = creds.by_address["A4"]
        assert uncomputed.has_formula is True
        assert uncomputed.formula_kind == "normal"
        assert uncomputed.formula == "=1+1"
        assert uncomputed.formula_raw == "1+1"
        assert uncomputed.effective_formula == "=1+1"
        assert uncomputed.has_cache is False
        assert uncomputed.cache_value is None
        assert uncomputed.value is None
        assert uncomputed.value_source == "formula_uncomputed"

        zero_cache = creds.by_address["A5"]
        assert zero_cache.has_formula is True
        assert zero_cache.formula == "=2-2"
        assert zero_cache.has_cache is True
        assert zero_cache.cache_kind == "number"
        assert zero_cache.cache_value == 0
        assert type(zero_cache.cache_value) is int  # numeric zero, not boolean
        assert zero_cache.value == 0
        assert zero_cache.value_source == "formula_cache"

    def test_plain_read_without_credentials_matches(self, tmp_path):
        path = build_small_roll(str(tmp_path / "small.xlsx"))
        kwargs = dict(sheet="小卷", skip_lines=1, header=True, row_limit=3)

        credentialed, creds = _read_creds(path, **kwargs)
        plain = agate.Table.from_xlsx(path, **kwargs)

        assert [list(row.values()) for row in plain.rows] == \
            [list(row.values()) for row in credentialed.rows]
        assert plain.column_names == credentialed.column_names
        assert [type(c.data_type) for c in plain.columns] == \
            [type(c.data_type) for c in credentialed.columns]
        assert not hasattr(plain, "formula_credentials")

    def test_no_limit_reads_all_data_rows(self, tmp_path):
        path = build_small_roll(str(tmp_path / "small.xlsx"))
        table = agate.Table.from_xlsx(
            path, sheet="小卷", skip_lines=1, header=True
        )
        assert len(table.rows) == 4
        assert table.rows[0][0] == decimal.Decimal("7")
        assert table.rows[1][0] is None  # formula without cache
        assert table.rows[2][0] == decimal.Decimal("0")
        assert table.rows[3][0] == decimal.Decimal("80")

    def test_row_limit_zero_empty_table_and_credentials(self, tmp_path):
        path = build_small_roll(str(tmp_path / "small.xlsx"))
        table, creds = _read_creds(
            path, sheet="小卷", skip_lines=1, header=True, row_limit=0
        )
        assert len(table.rows) == 0
        assert table.column_names == ("金额",)  # header row still consumed
        assert creds.selected_rows == ()
        assert creds.rows == []
        assert creds.by_address == {}

    @pytest.mark.parametrize("fourth_row", ["space", "blank"])
    def test_space_or_blank_replaces_uncomputed_formula(self, tmp_path, fourth_row):
        formula_path = build_small_roll(
            str(tmp_path / "formula.xlsx"), fourth_row="formula"
        )
        replaced_path = build_small_roll(
            str(tmp_path / f"{fourth_row}.xlsx"), fourth_row=fourth_row
        )
        kwargs = dict(sheet="小卷", skip_lines=1, header=True, row_limit=3)

        formula_table, formula_creds = _read_creds(formula_path, **kwargs)
        replaced_table, replaced_creds = _read_creds(replaced_path, **kwargs)

        # The ordinary table is identical: the uncomputed formula and the
        # explicit space/blank both read as empty under Number inference.
        assert [list(r.values()) for r in replaced_table.rows] == \
            [list(r.values()) for r in formula_table.rows]
        assert [list(r.values()) for r in replaced_table.rows] == [
            [decimal.Decimal("7")], [None], [decimal.Decimal("0")],
        ]

        old_a4 = formula_creds.by_address["A4"]
        new_a4 = replaced_creds.by_address["A4"]
        assert old_a4.has_formula is True
        assert old_a4.has_cache is False
        assert new_a4.has_formula is False
        assert new_a4.formula is None
        assert new_a4.shared_index is None

        if fourth_row == "space":
            assert new_a4.cell_type == "inlineStr"
            assert new_a4.value == " "
            assert new_a4.value_source == "literal"
        else:
            assert new_a4.value is None
            assert new_a4.value_source == "empty"

        # A5 credentials are untouched by the A4 replacement.
        assert replaced_creds.by_address["A5"].formula == "=2-2"
        assert replaced_creds.by_address["A5"].cache_value == 0

    def test_decoy_page_not_cross_wired_by_address(self, tmp_path):
        path = build_small_roll(str(tmp_path / "small.xlsx"))
        kwargs = dict(skip_lines=1, header=True, row_limit=3)

        by_name, name_creds = _read_creds(path, sheet="同形假页", **kwargs)
        by_index, index_creds = _read_creds(path, sheet=1, **kwargs)
        real_index, real_creds = _read_creds(path, sheet=0, **kwargs)

        assert name_creds.sheet_name == "同形假页"
        assert index_creds.sheet_name == "同形假页"
        assert real_creds.sheet_name == "小卷"
        assert name_creds.physical_path == "xl/worksheets/sheet2.xml"
        assert index_creds.physical_path == "xl/worksheets/sheet2.xml"
        assert real_creds.physical_path == "xl/worksheets/sheet1.xml"

        decoy_a4 = index_creds.by_address["A4"]
        assert decoy_a4.formula == "=999+1"
        assert decoy_a4.has_cache is True
        assert decoy_a4.cache_value == 42
        # The same in-page address on the real page stays the uncached formula.
        assert real_creds.by_address["A4"].formula == "=1+1"
        assert real_creds.by_address["A4"].has_cache is False
        assert [list(r.values()) for r in by_name.rows] == \
            [list(r.values()) for r in by_index.rows]


class TestSharedFormulas:
    def test_page_one_by_name(self, tmp_path):
        path = build_shared_pair(str(tmp_path / "shared.xlsx"))
        table, creds = _read_creds(
            path, sheet="共享一页", header=False, skip_lines=3, row_limit=2
        )

        assert len(table.rows) == 2
        assert creds.sheet_name == "共享一页"
        assert creds.physical_path == "xl/worksheets/sheet1.xml"
        assert creds.selected_rows == (4, 5)

        # The B2 definition sits in a skipped row but must still be found.
        definition = creds.evidence.definitions["0"]
        assert definition.master_address == "B2"
        assert definition.ref == "B2:B5"
        assert definition.formula == "=A2+$C$1"

        b4 = creds.by_address["B4"]
        assert b4.formula_kind == "shared"
        assert b4.shared_index == "0"
        assert b4.is_shared_master is False
        assert b4.shared_definition == "B2"
        assert b4.shared_definition_formula == "=A2+$C$1"
        assert b4.effective_formula == "=A4+$C$1"
        assert b4.has_cache is True
        assert b4.cache_value == 0
        assert type(b4.cache_value) is int
        assert b4.value_source == "formula_cache"

        b5 = creds.by_address["B5"]
        assert b5.shared_index == "0"
        assert b5.shared_definition == "B2"
        assert b5.shared_definition_formula == "=A2+$C$1"
        assert b5.effective_formula == "=A5+$C$1"
        assert b5.has_cache is False
        assert b5.cache_value is None
        assert b5.value_source == "formula_uncomputed"

        # The ordinary table takes each follower's own cache, never the master's.
        assert table.rows[0][1] == 0
        assert table.rows[1][1] is None

    def test_page_two_by_index_keeps_shared_index_page_scoped(self, tmp_path):
        path = build_shared_pair(str(tmp_path / "shared.xlsx"))
        table, creds = _read_creds(
            path, sheet=1, header=False, skip_lines=3, row_limit=2
        )

        assert len(table.rows) == 2
        assert creds.sheet_name == "共享二页"
        assert creds.physical_path == "xl/worksheets/sheet2.xml"
        assert creds.evidence.definitions["0"].master_address == "B2"
        assert creds.evidence.definitions["0"].formula == "=D2+$C$1"

        assert creds.by_address["B4"].effective_formula == "=D4+$C$1"
        assert creds.by_address["B5"].effective_formula == "=D5+$C$1"
        assert creds.by_address["B4"].shared_definition_formula == "=D2+$C$1"
        assert creds.by_address["B4"].has_cache is True
        assert creds.by_address["B4"].cache_value == 0
        assert creds.by_address["B5"].has_cache is False

        # Reverse selector directions also work.
        page_one_by_index, c1 = _read_creds(
            path, sheet=0, header=False, skip_lines=3, row_limit=2
        )
        page_two_by_name, c2 = _read_creds(
            path, sheet="共享二页", header=False, skip_lines=3, row_limit=2
        )
        assert c1.sheet_name == "共享一页"
        assert c1.by_address["B4"].effective_formula == "=A4+$C$1"
        assert c2.sheet_name == "共享二页"
        assert c2.by_address["B4"].effective_formula == "=D4+$C$1"
        assert len(page_one_by_index.rows) == 2
        assert len(page_two_by_name.rows) == 2

    @pytest.mark.parametrize("selector", ["共享一页", 1, "共享二页", 0])
    def test_row_limit_zero_empties_table_and_aligned_credentials(self, tmp_path, selector):
        path = build_shared_pair(str(tmp_path / "shared.xlsx"))
        table, creds = _read_creds(
            path, sheet=selector, header=False, skip_lines=3, row_limit=0
        )
        assert len(table.rows) == 0
        assert len(table.columns) == 0
        assert creds.selected_rows == ()
        assert creds.rows == []
        assert creds.by_address == {}
        # The one-pass page scan still retained the skipped-row definition.
        assert creds.evidence.definitions["0"].master_address == "B2"


class TestCacheTypesAndApi:
    def test_numeric_zero_and_boolean_false_are_distinct(self, tmp_path):
        path = build_zero_bool_workbook(str(tmp_path / "zero.xlsx"))
        _table, creds = _read_creds(path, sheet="零与假", header=False)

        numeric_zero = creds.by_address["A2"]
        assert numeric_zero.has_cache is True
        assert numeric_zero.cache_kind == "number"
        assert numeric_zero.cache_value == 0
        assert type(numeric_zero.cache_value) is int

        boolean_false = creds.by_address["B2"]
        assert boolean_false.has_formula is True
        assert boolean_false.has_cache is True
        assert boolean_false.cache_kind == "boolean"
        assert boolean_false.cache_value is False
        assert type(boolean_false.cache_value) is bool

        literal_bool = creds.by_address["C2"]
        assert literal_bool.has_formula is False
        assert literal_bool.value is False
        assert type(literal_bool.value) is bool

        literal_zero = creds.by_address["D2"]
        assert literal_zero.value == 0
        assert type(literal_zero.value) is int

    def test_file_like_input(self, tmp_path):
        path = build_small_roll(str(tmp_path / "small.xlsx"))
        with open(path, "rb") as handle:
            table = agate.Table.from_xlsx(
                handle, sheet="小卷", skip_lines=1, header=True,
                row_limit=3, formula_credentials=True,
            )
        assert table.formula_credentials.by_address["A5"].cache_value == 0
        assert table.formula_credentials.by_address["A4"].has_cache is False

    def test_credentials_alias_and_tuple_helper(self, tmp_path):
        path = build_small_roll(str(tmp_path / "small.xlsx"))
        table = agate.Table.from_xlsx(
            path, sheet="小卷", skip_lines=1, header=True, row_limit=3,
            credentials=True,
        )
        assert table.formula_credentials.sheet_name == "小卷"

        pair_table, pair_creds = read_xlsx_with_credentials(
            path, sheet="小卷", skip_lines=1, header=True, row_limit=3
        )
        assert pair_table is not None
        assert pair_creds is pair_table.formula_credentials
        assert pair_creds.by_address["A5"].cache_value == 0

        tables, creds_map = read_xlsx_with_credentials(
            path, sheet=["小卷", "同形假页"], skip_lines=1, header=True, row_limit=3
        )
        assert list(tables.keys()) == ["小卷", "同形假页"]
        assert set(creds_map) == {"小卷", "同形假页"}
        assert creds_map["小卷"].by_address["A4"].formula == "=1+1"
        assert creds_map["同形假页"].by_address["A4"].formula == "=999+1"

    def test_plain_workbook_without_formulas(self, tmp_path):
        path = build_plain_workbook(str(tmp_path / "plain.xlsx"))
        table, creds = _read_creds(path)
        assert [list(r.values()) for r in table.rows] == [
            ["alpha", decimal.Decimal("1")],
            ["beta", decimal.Decimal("2")],
        ]
        assert all(not record.has_formula for record in creds.by_address.values())
        assert creds.formula_cells() == []
        assert creds.cached_formula_cells() == []
        assert creds.uncomputed_formula_cells() == []

        review = creds.to_agate_table()
        assert len(review.rows) == len(creds.by_address)
        assert "effective_formula" in review.column_names
