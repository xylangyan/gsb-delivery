import os

import pytest

from pyxlsb import BLANK, Layout, open_workbook
from pyxlsb.approval import ApprovalLedger, make_approval
from pyxlsb.query import (CursorQueryMismatchError, DataChangedError,
                          RegionQuery)

HERE = os.path.dirname(__file__)
FIXTURE = os.path.join(HERE, 'fixture.xlsb')


@pytest.fixture(scope='module')
def workbook():
  if not os.path.exists(FIXTURE):
    from make_fixture import write
    write(FIXTURE)
  book = open_workbook(FIXTURE)
  yield book
  book.close()


def test_sheets_have_stable_ids(workbook):
  old = workbook.sheet_identity('Old')
  new = workbook.sheet_identity('New')
  assert old.sheet_id == 1
  assert new.sheet_id == 2
  assert old.part != new.part


def test_types_stay_distinct(workbook):
  with workbook.get_sheet('Old') as sheet:
    boolean = sheet.cell(1, 0)
    number = sheet.cell(1, 1)
    text = sheet.cell(1, 2)
    assert boolean.v is True and boolean.kind == 'bool'
    assert number.v == 1.0 and number.kind == 'number'
    assert text.v == 'Text 1' and text.kind == 'string'
    assert len({boolean.v, number.v, text.v}) == 2
    assert boolean.v is not number.v


def test_blank_absent_and_zero(workbook):
  with workbook.get_sheet('Old') as sheet:
    blank = sheet.cell(2, 0)
    absent = sheet.cell(2, 1)
    zero = sheet.cell(2, 2)
    assert blank.v is BLANK and blank.is_blank
    assert absent is None
    assert sheet.has_cell(2, 0) and not sheet.has_cell(2, 1)
    assert zero.v == 0.0 and zero.kind == 'number' and not zero.is_blank


def test_rows_keep_tuple_shape(workbook):
  with workbook.get_sheet('Old') as sheet:
    rows = list(sheet.rows(sparse=True))
    first = rows[0][0]
    assert tuple(first) == (0, 0, 'Old header')
    assert rows[1][0].kind == 'bool'


def test_boolerr_flag_selects_bool_or_error(workbook):
  with workbook.get_sheet('Old') as sheet:
    error = sheet.cell(1, 3)
    boolean = sheet.cell(4, 1)
    assert error.v == '0x7' and error.kind == 'formula_error'
    assert boolean.v is False and boolean.kind == 'bool'


def test_string_prefix_byte_is_not_the_value(workbook):
  with workbook.get_sheet('Old') as sheet:
    text = sheet.cell(1, 2)
    assert text.v == 'Text 1' and text.kind == 'string'


def test_formula_error_keeps_code(workbook):
  with workbook.get_sheet('Old') as sheet:
    assert sheet.cell(1, 3).v == '0x7'
    assert sheet.cell(1, 3).kind == 'formula_error'
    assert sheet.cell(1, 3).formula


def test_region_skips_absent_unless_requested(workbook):
  with workbook.get_sheet('Old') as sheet:
    report = sheet.region(2, 0, 2, 2)
    assert [cell.c for cell in report.rows[0]] == [0, 2]
    assert report.blanks == 1 and report.missing == 0
    expanded = sheet.region(2, 0, 2, 2, include_missing=True)
    assert [cell.c for cell in expanded.rows[0]] == [0, 1, 2]
    assert expanded.rows[0][1].v is None and expanded.missing == 1


def test_layout_maps_physical_to_business(workbook):
  layout = Layout(name='new', version=2, labels=['A', 'B', 'C', 'D', 'E', 'F'],
                  columns={0: 0, 1: 1, 2: 2, 3: 3, 4: 4, 5: 5})
  with workbook.get_sheet('New', layout=layout) as sheet:
    assert sheet.header_version(layout, 2).approved
    report = sheet.region(1, 1, 1, 1, layout=layout, approved_version=2)
    assert report.rows[0][0].address == 'B2'
    assert report.rows[0][0].v == 2.0
    assert report.header.labels[1] == 'B'


def test_wrong_version_is_rejected(workbook):
  layout = Layout(name='new', version=2, labels=['A', 'B', 'C', 'D', 'E', 'F'])
  with workbook.get_sheet('New', layout=layout) as sheet:
    with pytest.raises(ValueError):
      sheet.region(1, 1, 1, 1, layout=layout, approved_version=1,
                   require_approved=True)


def test_partial_confirmation_and_resume(workbook):
  with workbook.get_sheet('Old') as sheet:
    query = RegionQuery(sheet, (0, 0, 4, 4), page_size=1)
    page = query.read_page()
    assert len(page) == 1
    assert page.confirm(page[0]) == 1
    page.close()
    assert query.confirmed == 1
    receipt = query.receipt
    assert receipt.confirmed == 1 and receipt.pending == 3
    resumed = RegionQuery.resume(sheet, receipt)
    assert resumed.confirmed == 1
    assert [row[0].r for row in resumed.pending] == [1, 2, 4]


def test_receipt_is_pinned_to_identity(workbook):
  with workbook.get_sheet('Old') as sheet:
    query = RegionQuery(sheet, (0, 0, 4, 4), page_size=1)
    receipt = query.receipt
    other = workbook.get_sheet('New')
    with pytest.raises(DataChangedError):
      RegionQuery.resume(other, receipt)
    other.close()
  with pytest.raises(CursorQueryMismatchError):
    RegionQuery.resume(object(), {'rect': (0, 0, 0, 0)})


def test_sparse_query_does_not_materialize_whole_sheet(workbook):
  with workbook.get_sheet('Old') as sheet:
    query = RegionQuery(sheet, (1, 0, 1, 1), page_size=1)
    assert len(query.report.rows) == 1
    assert [row[0].r for row in query.report.rows] == [1]
    assert query.report.cells == 2
    assert query.report.row_index is None
  with workbook.get_sheet('Old') as sheet:
    assert sheet.row_index() == [0, 1, 2, 4]


def test_approval_ledger_and_origin_evidence(workbook):
  identity = workbook.sheet_identity('Old')
  ledger = ApprovalLedger()
  approval = make_approval(identity.source, identity.sheet_id, 1,
                           ['A', 'B', 'C', 'D', 'E'],
                           name='Old', part=identity.part)
  ledger.register(approval)
  with workbook.get_sheet('Old') as sheet:
    records = ledger.audit(sheet, 0, 0, 2, 4, approved_version=1)
    kinds = {record.address: record.kind for record in records}
    assert kinds['A2'] == 'constant'
    assert kinds['D2'] == 'formula-error-cache'
    assert kinds['A3'] == 'stored-blank'
    assert all(record.status in ('verified', 'stale', 'unapproved')
               for record in records)
    assert ledger.snapshot()['approvals'][0]['version'] == 1
