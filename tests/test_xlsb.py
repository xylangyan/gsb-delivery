import os
import tempfile
import unittest

from pyxlsb import open_workbook, BLANK
from tests.make_xlsb import build_workbook


class InspectionSheetTest(unittest.TestCase):
  @classmethod
  def setUpClass(cls):
    cls.tmpdir = tempfile.mkdtemp()
    cls.path = build_workbook(os.path.join(cls.tmpdir, 'inspection.xlsb'))

  def setUp(self):
    # A fresh worksheet per test because rows() consumes the stream.
    self.wb = open_workbook(self.path)
    self.sheet = self.wb.get_sheet(1, rels=True)

  def tearDown(self):
    self.sheet.close()
    self.wb.close()

  # -- Row numbers / sparse vs non-sparse --------------------------------

  def test_sparse_keeps_real_row_numbers(self):
    rows = list(self.sheet.rows(sparse=True))
    # Stored rows are 0, 2, 3, 4; the never-generated row 1 is skipped.
    self.assertEqual([row[0].r for row in rows], [0, 2, 3, 4])
    for row in rows:
      self.assertTrue(all(cell.r == row[0].r for cell in row))

  def test_non_sparse_synthesises_missing_row_with_its_number(self):
    rows = list(self.sheet.rows(sparse=False))
    self.assertEqual([row[0].r for row in rows], [0, 1, 2, 3, 4])
    for row in rows:
      self.assertTrue(all(cell.r == row[0].r for cell in row))

  # -- Provenance: explicit blank vs synthetic empty row vs formula error -

  def test_explicit_blank_is_distinct_sentinel(self):
    cell = self.sheet.cell(2, 0)
    self.assertIsNotNone(cell)
    self.assertIs(cell.v, BLANK)
    self.assertTrue(self.sheet.has_cell(2, 0))
    # Falsy, so legacy `if cell.v:` filtering still treats it as empty.
    self.assertFalse(bool(cell.v))

  def test_synthetic_empty_row_has_no_cell_records(self):
    self.assertFalse(self.sheet.has_cell(1, 0))
    self.assertIsNone(self.sheet.cell(1, 0))
    empty = next(row for row in self.sheet.rows(sparse=False) if row[0].r == 1)
    self.assertTrue(all(cell.v is None for cell in empty))

  def test_real_blank_and_synthetic_blank_are_not_confused(self):
    explicit = self.sheet.cell(2, 0)
    synthetic = self.sheet.cell(1, 0)
    self.assertIs(explicit.v, BLANK)
    self.assertIsNone(synthetic)
    self.assertTrue(self.sheet.has_cell(2, 0))
    self.assertFalse(self.sheet.has_cell(1, 0))

  def test_formula_error_is_kept_as_its_own_value(self):
    cell = self.sheet.cell(2, 1)
    self.assertIsNotNone(cell)
    self.assertEqual(cell.v, '0x7')
    self.assertIsNot(cell.v, BLANK)
    self.assertIsNotNone(cell.v)

  # -- Hyperlink evidence independent of cell records ---------------------

  def test_range_link_visible_without_a_cell_record(self):
    # Row 3, col 1 has no cell record but is covered by the range link.
    self.assertFalse(self.sheet.has_cell(3, 1))
    self.assertTrue(self.sheet.has_hyperlink(3, 1))
    self.assertEqual(self.sheet.hyperlink(3, 1),
                     'http://example.com/responsible-area')

  def test_range_link_covers_both_rows_of_the_range(self):
    self.assertTrue(self.sheet.has_hyperlink(2, 1))
    self.assertTrue(self.sheet.has_hyperlink(3, 1))
    self.assertFalse(self.sheet.has_hyperlink(0, 1))

  def test_first_value_not_contaminated_by_later_link(self):
    first = self.sheet.cell(0, 1)
    self.assertEqual(first.v, 1.5)
    self.assertIsNone(self.sheet.hyperlink(0, 1))

  # -- Broken shared-string reference -------------------------------------

  def test_bad_shared_string_reference_is_isolated(self):
    # The record exists (index 99 is out of range) but yields no value.
    self.assertTrue(self.sheet.has_cell(3, 0))
    self.assertIsNone(self.sheet.cell(3, 0).v)

  def test_parsing_continues_after_bad_reference(self):
    self.assertEqual(self.sheet.cell(4, 0).v, 'beta')
    self.assertEqual(self.sheet.cell(4, 1).v, 2.5)

  # -- Explicit-record index ----------------------------------------------

  def test_cells_lists_only_explicit_records_with_real_coordinates(self):
    cells = list(self.sheet.cells())
    coordinates = {(cell.r, cell.c) for cell in cells}
    expected = {(0, 0), (0, 1), (2, 0), (2, 1), (3, 0), (4, 0), (4, 1)}
    self.assertEqual(coordinates, expected)
    # The synthetic row and the link-only address never appear as records.
    self.assertNotIn((1, 0), coordinates)
    self.assertNotIn((3, 1), coordinates)

  # -- Legacy export-script compatibility ---------------------------------

  def test_legacy_row_shape_and_empty_value_filtering(self):
    for row in self.sheet.rows(sparse=False):
      self.assertEqual(len(row), self.sheet.dimension.c + self.sheet.dimension.w)
    values_by_row = {
      row[0].r: [cell.v for cell in row if cell.v]
      for row in self.sheet.rows(sparse=False)
    }
    # Synthetic empty row contributes nothing.
    self.assertEqual(values_by_row[1], [])
    # Explicit blank is filtered like an empty value; the error code stays.
    self.assertEqual(values_by_row[2], ['0x7'])
    self.assertEqual(values_by_row[0], ['alpha', 1.5])


if __name__ == '__main__':
  unittest.main()
