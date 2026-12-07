"""
Scenario tests for the reopenable XLSX audit sheet (审单) builder and its
traceability receipt (回条), covering the shared-segment reconstruction
rules from the GSB1109-PERSONAL-62265 brief.
"""

import zipfile

import openpyxl
import pytest

import agate
import agateexcel  # noqa: F401
from agateexcel import Placement, WorkOrder, build_audit_workbook
from tests.gsb_xlsx_factory import build_shared_pair

SPLIT_ORDER = [
    ("B4", "D3"),
    ("B5", "D4"),
    ("A4", "A7"),
    ("A5", "A9"),
    ("C1", "F2"),
]

SHARED_ORDER = [
    ("B4", "D3"),
    ("B5", "D4"),
    ("A4", "A7"),
    ("A5", "A8"),
    ("C1", "F2"),
]


def _reopen(path):
    values = openpyxl.load_workbook(path, data_only=True)
    formulas = openpyxl.load_workbook(path, data_only=False)
    return values, formulas


def _raw_sheet_xml(path, sheet_index=1):
    with zipfile.ZipFile(path) as archive:
        return archive.read(f"xl/worksheets/sheet{sheet_index}.xml").decode("utf-8")


class TestAuditSplitVariant:
    def test_incompatible_placement_uses_plain_formulas(self, tmp_path):
        source = build_shared_pair(str(tmp_path / "shared.xlsx"))
        output = str(tmp_path / "audit_split.xlsx")

        result = build_audit_workbook(
            source, SPLIT_ORDER, output, source_sheet="共享一页"
        )

        # D3's displaced shared formula would be =A8+$F$2, but D4's required
        # formula from A5->A9 is =A9+$F$2, so no vertical shared segment.
        assert result.segments == []
        d3 = result.entry_for("D3")
        d4 = result.entry_for("D4")
        assert d3.new_formula == "=A7+$F$2"
        assert d3.new_role == "plain"
        assert d3.new_shared_index is None
        assert d3.has_cache is True
        assert d3.cache_value == 0
        assert type(d3.cache_value) is int
        assert d4.new_formula == "=A9+$F$2"
        assert d4.new_role == "plain"
        assert d4.has_cache is False

        # Traceability back to the original shared group on page one.
        assert d4.source_sheet == "共享一页"
        assert d4.source_sheet_index == 0
        assert d4.source_physical_path == "xl/worksheets/sheet1.xml"
        assert d4.source_address == "B5"
        assert d4.source_shared_index == "0"
        assert d4.source_definition == "B2"
        assert d4.source_definition_formula == "=A2+$C$1"
        assert [(r.source_address, r.destination_address) for r in d4.references] == [
            ("A5", "A9"), ("C1", "F2"),
        ]
        assert d3.references[0].token == "A4"
        assert d3.references[0].column_absolute is False
        assert d3.references[0].row_absolute is False
        assert d3.references[1].token == "$C$1"
        assert d3.references[1].column_absolute is True
        assert d3.references[1].row_absolute is True

        # Reopenable product: caches moved with their own cells.
        wb_values, wb_formulas = _reopen(output)
        assert wb_values.sheetnames == ["审单", "回条"]
        audit_values = wb_values["审单"]
        audit_formulas = wb_formulas["审单"]
        assert audit_values["D3"].value == 0
        assert audit_values["D4"].value is None
        assert audit_formulas["D3"].value == "=A7+$F$2"
        assert audit_formulas["D4"].value == "=A9+$F$2"
        # Referenced raw cells were placed too, with their literal values.
        assert audit_values["A7"].value == 40
        assert audit_values["A9"].value == 50
        assert audit_values["F2"].value == 100

        xml = _raw_sheet_xml(output)
        assert '<c r="D3"><f>A7+$F$2</f><v>0</v></c>' in xml
        assert '<c r="D4"><f>A9+$F$2</f></c>' in xml
        assert xml.count("<f") == 2
        assert "shared" not in xml

        # The 回条 sheet is itself reopenable and carries the D4 lineage.
        receipt = wb_values["回条"]
        header = [cell.value for cell in receipt[1]]
        assert "成品格" in header and "原共享号" in header and "本页定义格" in header
        d4_row = None
        for row in receipt.iter_rows(min_row=2):
            if row[1].value == "D4":
                d4_row = [cell.value for cell in row]
                break
        assert d4_row is not None
        row_by_header = dict(zip(header, d4_row))
        assert row_by_header["来源页"] == "共享一页"
        assert row_by_header["原格"] == "B5"
        assert row_by_header["原共享号"] == "0"
        assert row_by_header["本页定义格"] == "B2"
        assert row_by_header["定义原文"] == "=A2+$C$1"
        assert row_by_header["成品新公式"] == "=A9+$F$2"
        assert "A5->A9" in row_by_header["引用去向"]
        assert "C1->F2" in row_by_header["引用去向"]


class TestAuditSharedVariant:
    def test_compatible_placement_rebuilds_one_vertical_shared_segment(self, tmp_path):
        source = build_shared_pair(str(tmp_path / "shared.xlsx"))
        output = str(tmp_path / "audit_shared.xlsx")

        result = build_audit_workbook(
            source, WorkOrder(SHARED_ORDER), output, source_sheet="共享一页"
        )

        assert len(result.segments) == 1
        segment = result.segments[0]
        assert segment.new_index == "0"  # fresh index inside the product page
        assert segment.master_address == "D3"
        assert segment.range_ref == "D3:D4"
        assert segment.master_formula == "=A7+$F$2"
        assert segment.member_addresses == ["D3", "D4"]
        # The segment still knows its original shared group for the receipt.
        assert segment.source_group == ("xl/worksheets/sheet1.xml", "0", "B2")

        d3 = result.entry_for("D3")
        d4 = result.entry_for("D4")
        assert d3.new_role == "shared_master"
        assert d3.new_shared_index == "0"
        assert d3.new_definition == "D3"
        assert d3.new_range == "D3:D4"
        assert d3.new_formula == "=A7+$F$2"
        assert d3.has_cache is True and d3.cache_value == 0

        assert d4.new_role == "shared_follower"
        assert d4.new_shared_index == "0"
        assert d4.new_definition == "D3"
        assert d4.new_range == "D3:D4"
        # The follower's required new formula is the displacement of D3's master.
        assert d4.new_formula == "=A8+$F$2"
        assert d4.has_cache is False

        # Reopen both products... this is the shared variant product.
        wb_values, wb_formulas = _reopen(output)
        audit_values = wb_values["审单"]
        audit_formulas = wb_formulas["审单"]
        assert audit_values["D3"].value == 0
        assert audit_values["D4"].value is None
        # openpyxl re-displaces the rebuilt shared segment from the new master.
        assert audit_formulas["D3"].value == "=A7+$F$2"
        assert audit_formulas["D4"].value == "=A8+$F$2"
        assert audit_values["A8"].value == 50
        assert audit_values["A7"].value == 40
        assert audit_values["F2"].value == 100

        xml = _raw_sheet_xml(output)
        assert '<c r="D3"><f t="shared" si="0" ref="D3:D4">A7+$F$2</f><v>0</v></c>' in xml
        assert '<c r="D4"><f t="shared" si="0"/></c>' in xml

        # The product is itself readable through the credential API: the new
        # shared definition at D3 verifies D4's effective new formula.
        product_table = agate.Table.from_xlsx(
            output, sheet="审单", header=False, formula_credentials=True
        )
        product_creds = product_table.formula_credentials
        assert len(product_creds) == 5
        assert "D3" in product_creds
        pd3 = product_creds["D3"]
        pd4 = product_creds["D4"]
        assert pd3.formula_kind == "shared"
        assert pd3.is_shared_master is True
        assert pd3.shared_ref == "D3:D4"
        assert pd3.has_cache is True and pd3.cache_value == 0
        assert pd4.formula_kind == "shared"
        assert pd4.shared_index == "0"
        assert pd4.shared_definition == "D3"
        assert pd4.shared_definition_formula == "=A7+$F$2"
        assert pd4.effective_formula == "=A8+$F$2"
        assert pd4.has_cache is False

        # The receipt can start at D4 and reach the original B5/B2 lineage.
        receipt_d4 = result.entry_for("D4")
        assert receipt_d4.source_address == "B5"
        assert receipt_d4.source_definition == "B2"
        assert receipt_d4.source_definition_formula == "=A2+$C$1"
        assert any(ref.source_address == "A5" and ref.destination_address == "A8"
                   for ref in receipt_d4.references)
        assert any(ref.source_address == "C1" and ref.destination_address == "F2"
                   for ref in receipt_d4.references)


class TestAuditCrossPageSafety:
    def test_page_two_shared_zero_never_borrows_page_one_definition(self, tmp_path):
        source = build_shared_pair(str(tmp_path / "shared.xlsx"))
        output = str(tmp_path / "audit_page2.xlsx")
        order = [
            ("B4", "D3"),
            ("B5", "D4"),
            ("D4", "A7"),
            ("D5", "A8"),
            ("C1", "F2"),
        ]
        result = build_audit_workbook(
            source, order, output, source_sheet="共享二页"
        )
        d3 = result.entry_for("D3")
        d4 = result.entry_for("D4")
        assert d3.source_sheet == "共享二页"
        assert d3.source_physical_path == "xl/worksheets/sheet2.xml"
        assert d3.source_definition == "B2"
        assert d3.source_definition_formula == "=D2+$C$1"
        assert d4.source_definition_formula == "=D2+$C$1"
        # Remapped through page-two referenced cells.
        assert d3.new_formula == "=A7+$F$2"
        assert d4.new_formula == "=A8+$F$2"
        assert result.segments[0].source_group == ("xl/worksheets/sheet2.xml", "0", "B2")

        _wbv, wbf = _reopen(output)
        assert wbf["审单"]["D3"].value == "=A7+$F$2"
        assert wbf["审单"]["D4"].value == "=A8+$F$2"


class TestAuditUnresolvedReferences:
    def test_missing_destination_is_reported_with_original_reference(self, tmp_path):
        source = build_shared_pair(str(tmp_path / "shared.xlsx"))
        output = str(tmp_path / "audit_unresolved.xlsx")
        # A4 is referenced by B4's formula but is not in the work order.
        order = [("B4", "D3"), ("C1", "F2")]
        result = build_audit_workbook(
            source, order, output, source_sheet="共享一页"
        )
        d3 = result.entry_for("D3")
        assert d3.new_formula == "=A4+$F$2"  # original A4 token kept literally
        assert len(d3.unresolved) == 1
        unresolved = d3.unresolved[0]
        assert unresolved.token == "A4"
        assert unresolved.source_address == "A4"
        assert unresolved.destination_address is None
        assert unresolved.mapped is False
        assert result.unresolved and result.unresolved[0].source_address == "A4"

        wb_values, wb_formulas = _reopen(output)
        assert wb_formulas["审单"]["D3"].value == "=A4+$F$2"
        assert wb_values["审单"]["D3"].value == 0  # cache still moves

        receipt = openpyxl.load_workbook(output, data_only=True)["回条"]
        header = [c.value for c in receipt[1]]
        for row in receipt.iter_rows(min_row=2):
            if row[1].value == "D3":
                record = dict(zip(header, [c.value for c in row]))
                assert "A4" in record["未解析引用"]

    def test_colliding_literal_reference_is_neutralized(self, tmp_path):
        source = build_shared_pair(str(tmp_path / "shared.xlsx"))
        output = str(tmp_path / "audit_collision.xlsx")
        # A5 is placed at product A4, so keeping token A4 in D3's formula would
        # silently point at the moved A5 cell.
        order = [("B4", "D3"), ("C1", "F2"), ("A5", "A4")]
        result = build_audit_workbook(
            source, order, output, source_sheet="共享一页"
        )
        d3 = result.entry_for("D3")
        assert d3.unresolved[0].neutralized is True
        assert "#REF!" in d3.new_formula
        _wbv, wbf = _reopen(output)
        assert "#REF!" in wbf["审单"]["D3"].value


class TestAuditApiAndSourceSafety:
    @pytest.mark.parametrize("order_factory", [
        lambda: SPLIT_ORDER,
        lambda: {src: dst for src, dst in SPLIT_ORDER},
        lambda: WorkOrder([Placement(src, dst) for src, dst in SPLIT_ORDER]),
    ])
    def test_work_order_forms(self, tmp_path, order_factory):
        source = build_shared_pair(str(tmp_path / "shared.xlsx"))
        output = str(tmp_path / "forms.xlsx")
        order = order_factory()
        result = build_audit_workbook(source, order, output, source_sheet="共享一页")
        assert result.entry_for("D3").new_formula == "=A7+$F$2"
        assert result.entry_for("D4").new_formula == "=A9+$F$2"

    def test_classmethod_alias_writes_file(self, tmp_path):
        source = build_shared_pair(str(tmp_path / "shared.xlsx"))
        output = str(tmp_path / "alias.xlsx")
        result = agate.Table.from_audit_work_order(
            source, SHARED_ORDER, output, source_sheet="共享一页"
        )
        assert result.output_path == output
        assert openpyxl.load_workbook(output)["审单"]["D3"].value == "=A7+$F$2"

    def test_source_workbook_is_not_modified(self, tmp_path):
        source = build_shared_pair(str(tmp_path / "shared.xlsx"))
        before = open(source, "rb").read()
        build_audit_workbook(
            source, SPLIT_ORDER, str(tmp_path / "out.xlsx"), source_sheet="共享一页"
        )
        after = open(source, "rb").read()
        assert before == after

    def test_receipt_agate_table(self, tmp_path):
        source = build_shared_pair(str(tmp_path / "shared.xlsx"))
        result = build_audit_workbook(
            source, SHARED_ORDER, str(tmp_path / "out.xlsx"), source_sheet="共享一页"
        )
        receipt_table = result.to_receipt_table()
        assert len(receipt_table.rows) == len(SHARED_ORDER)
        assert "new_formula" in receipt_table.column_names
