import os

import openpyxl
from openpyxl.workbook.defined_name import DefinedName
from openpyxl.worksheet.datavalidation import DataValidation

from pyexcel_xlsx import check_intake, get_data

from .nose_tools import eq_


SHEET_A = "甲页"
SHEET_B = "乙页"
WORDS = "Words"
CALC = "Calc"
DETAIL = {SHEET_A: "D2:D10", SHEET_B: "D2:D10"}


def _add_list(sheet, formula, cell_range, allow_blank):
    validation = DataValidation(
        type="list",
        formula1=formula,
        allowBlank=allow_blank,
    )
    validation.sqref = cell_range
    sheet.add_data_validation(validation)


def _build_workbook(path):
    workbook = openpyxl.Workbook()
    sheet_a = workbook.active
    sheet_a.title = SHEET_A
    sheet_b = workbook.create_sheet(SHEET_B)
    words = workbook.create_sheet(WORDS)
    words["A1"] = "通过"
    words["A2"] = "返工"
    words["B1"] = "通过"
    words["B2"] = "待核"

    workbook.defined_names["StatusCodes"] = DefinedName(
        "StatusCodes", attr_text="'{0}'!$A$1:$A$2".format(WORDS)
    )
    sheet_a.defined_names["StatusCodes"] = DefinedName(
        "StatusCodes", attr_text="'{0}'!$B$1:$B$2".format(WORDS)
    )

    for sheet in (sheet_a, sheet_b):
        _add_list(sheet, "StatusCodes", "D2:D10", allow_blank=False)

    _add_list(sheet_a, '"待核"', "D6:D10", allow_blank=True)

    sheet_a["D2"] = "返工"
    sheet_b["D2"] = "返工"
    sheet_a["D4"] = "通过"
    sheet_a["D6"] = "通过"
    sheet_b["D4"] = "通过"
    sheet_b["D6"] = "通过"

    sheet_a.row_dimensions[5].hidden = True
    sheet_b.row_dimensions[5].hidden = True

    _add_list(sheet_a, '"通过"', "E7", allow_blank=True)
    _add_list(sheet_a, '"通过"', "E7", allow_blank=False)

    calc = workbook.create_sheet(CALC)
    calc["A1"] = "=1+1"
    calc["A2"] = "通过"
    workbook.defined_names["CalcCodes"] = DefinedName(
        "CalcCodes", attr_text="'{0}'!$A$1:$A$2".format(CALC)
    )
    _add_list(sheet_a, "CalcCodes", "F8", allow_blank=True)
    sheet_a["F8"] = "通过"

    workbook.save(path)
    workbook.close()


def _report(path, **keywords):
    return check_intake(path, DETAIL, **keywords)


def _statuses(report, sheet):
    return {
        item.cell: item.status
        for item in report
        if item.sheet == sheet and item.cell in ("D2", "D4", "D6")
    }


def _fixture(tmpdir):
    path = os.path.join(str(tmpdir), "intake.xlsx")
    _build_workbook(path)
    return path


def test_name_scope_and_rules(tmpdir):
    path = _fixture(tmpdir)
    report = _report(path)

    eq_(report["甲页!D2"].status, "rejected")
    eq_(report["乙页!D2"].status, "accepted")
    eq_(report["甲页!D4"].status, "accepted")
    eq_(report["乙页!D4"].status, "accepted")
    eq_(report["甲页!D6"].status, "rejected")
    eq_(report["乙页!D6"].status, "accepted")
    eq_(report.ok, False)

    item = report["甲页!D6"]
    eq_(item.value, "通过")
    eq_(len(item.sources), 2)
    eq_(
        [source.formula for source in item.sources],
        ["StatusCodes", '"待核"'],
    )
    eq_(item.sources[0].scope, "sheet")
    eq_(item.sources[0].target, "Words!$B$1:$B$2")


def test_hidden_rows_only_change_output(tmpdir):
    path = _fixture(tmpdir)
    skipped = _report(path, skip_hidden_rows=True)
    complete = _report(path, skip_hidden_rows=False)

    eq_(skipped.get_for("甲页", "D5"), None)
    eq_([item.cell for item in skipped.skipped_rows], ["D5", "D5"])
    eq_(complete["甲页!D5"].hidden, True)
    eq_(
        skipped["甲页!D6"].to_dict()["sources"],
        complete["甲页!D6"].to_dict()["sources"],
    )
    eq_(complete["甲页!D6"].cell, "D6")
    eq_(_statuses(skipped, "甲页"), _statuses(complete, "甲页"))
    for sheet in (SHEET_A, SHEET_B):
        eq_(
            [
                item.cell
                for item in skipped.checked
                if item.sheet == sheet
            ],
            ["D2", "D3", "D4", "D6", "D7", "D8", "D9", "D10"],
        )


def test_blank_needs_every_rule_to_allow_it(tmpdir):
    path = _fixture(tmpdir)
    report = check_intake(path, {SHEET_A: "E7"})
    item = report["甲页!E7"]
    eq_(item.status, "rejected")
    eq_(len(item.sources), 2)
    eq_(
        [source.allow_blank for source in item.sources],
        [True, False],
    )


def test_unsupported_declaration_is_reviewed_in_place(tmpdir):
    path = _fixture(tmpdir)
    report = check_intake(path, {SHEET_A: "F8"})
    item = report["甲页!F8"]
    eq_(item.status, "needs_review")
    eq_(item.sources[0].position, "甲页!F8")
    eq_(item.sources[0].kind, "list")
    eq_(item.sources[0].formula, "CalcCodes")
    assert "formula" in item.reasons[0]

    unaffected = _report(path)
    eq_(unaffected["乙页!D2"].status, "accepted")
    eq_(unaffected["甲页!D6"].status, "rejected")


def test_reader_still_returns_values_only(tmpdir):
    path = _fixture(tmpdir)
    data = get_data(path, library="pyexcel-xlsx")
    eq_(data[SHEET_A][1][3], "返工")
    eq_(data[SHEET_B][1][3], "返工")


def test_rule_sources_and_status_aliases(tmpdir):
    path = _fixture(tmpdir)
    report = _report(path)
    item = report["甲页!D2"]

    eq_(item.status, "拒收")
    eq_(item.status, "rejected")
    eq_(item.get("original_value"), "返工")
    eq_(item.get("rule_sources")[0].position, "甲页!D2:D10")
    eq_(item.sources[0].formula, "StatusCodes")
    eq_(item.reasons[0], "甲页!D2:D10 does not allow '返工'")
    eq_(
        [source.position for source in item.sources],
        ["甲页!D2:D10"],
    )


def test_name_aliases_and_hidden_word_sheet(tmpdir):
    path = os.path.join(str(tmpdir), "alias.xlsx")
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Check"
    words = workbook.create_sheet("Hidden Words")
    words.sheet_state = "hidden"
    words["A1"] = "通过"
    words["A2"] = "返工"

    workbook.defined_names["Base"] = DefinedName(
        "Base", attr_text="'Hidden Words'!$A$1:$A$2"
    )
    workbook.defined_names["Alias"] = DefinedName(
        "Alias", attr_text="Base"
    )
    _add_list(sheet, "Alias", "B2:B3", allow_blank=False)
    sheet["B2"] = "返工"
    sheet["B3"] = "待核"
    workbook.save(path)
    workbook.close()

    report = check_intake(path, "Check!B2:B3")
    eq_(report["Check!B2"].status, "accepted")
    eq_(report["Check!B3"].status, "rejected")
    eq_(report["Check!B2"].sources[0].scope, "workbook")
    eq_(report["Check!B2"].sources[0].name, "Alias")
