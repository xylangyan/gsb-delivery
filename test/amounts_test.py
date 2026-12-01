import os.path
import struct
import unittest

from pyxlsb2 import open_workbook
from pyxlsb2.amounts import ACCEPTED, PENDING, AmountReview, review_cell
from pyxlsb2.numeric import decode_double, decode_rk


def _rk_integer(value, divide_by_100=False):
    flags = 0x02 | (0x01 if divide_by_100 else 0)
    return struct.pack('<i', (value << 2) | flags)


def _rk_double(value, divide_by_100=False):
    high = struct.unpack('<I', struct.pack('<d', value)[4:])[0]
    packed = (high & 0xFFFFFFFC) | (0x01 if divide_by_100 else 0)
    return struct.pack('<I', packed)


class _Cell(object):
    def __init__(self, row, col, evidence):
        self.row_num = row
        self.col = col
        self.evidence = evidence


class NumericEvidenceTestCase(unittest.TestCase):
    def test_rk_integer_divided_by_100_is_exact(self):
        evidence = decode_rk(_rk_integer(29, divide_by_100=True))
        self.assertEqual(evidence.form, 'rk_integer')
        self.assertEqual(evidence.exact_string, '0.29')
        self.assertEqual(evidence.cents, 29)
        self.assertTrue(evidence.divided_by_100)
        self.assertEqual(evidence.divisor, 100)
        self.assertEqual(evidence.stored_integer, 29)
        self.assertEqual(evidence.raw_hex, '77000000')
        self.assertEqual(evidence.packed_hex, '00000077')

    def test_rk_negative_integer_divided_by_100(self):
        evidence = decode_rk(_rk_integer(-1135, divide_by_100=True))
        self.assertEqual(evidence.exact_string, '-11.35')
        self.assertEqual(evidence.cents, -1135)

    def test_rk_double_divided_by_100_is_not_whole_cents(self):
        evidence = decode_rk(_rk_double(12.5, divide_by_100=True))
        self.assertEqual(evidence.form, 'rk_double')
        self.assertEqual(evidence.value, 0.125)
        self.assertEqual(evidence.exact_string, '0.125')
        self.assertIsNone(evidence.cents)
        self.assertTrue(evidence.divided_by_100)
        self.assertEqual(evidence.ieee754_bits_hex, '0000000000002940')

    def test_double_029_is_not_exactly_29_cents(self):
        evidence = decode_double(struct.pack('<d', 0.29))
        self.assertEqual(evidence.form, 'double')
        self.assertEqual(evidence.value, 0.29)
        self.assertEqual(evidence.exact_string,
                         '0.289999999999999980015985556747182272374629974365234375')
        self.assertIsNone(evidence.cents)
        self.assertEqual(evidence.ieee754_bits_hex, '8fc2f5285c8fd23f')

    def test_truncated_rk_keeps_raw_bytes(self):
        evidence = decode_rk(b'\x77\x00')
        self.assertEqual(evidence.raw_hex, '7700')
        self.assertIn('truncated', evidence.error)

    def test_rk_double_125_is_whole_cents(self):
        evidence = decode_rk(_rk_double(12.5))
        self.assertEqual(evidence.exact_string, '12.5')
        self.assertEqual(evidence.cents, 1250)


class AmountReviewTestCase(unittest.TestCase):
    def test_review_cell_accepts_exact_rk_integer(self):
        review = review_cell(_Cell(0, 0, decode_rk(
            _rk_integer(29, divide_by_100=True))))
        self.assertEqual(review.status, ACCEPTED)
        self.assertEqual(review.cents, 29)
        self.assertEqual(review.signed_amount, '0.29')

    def test_review_cell_pends_double_029(self):
        review = review_cell(_Cell(1, 0, decode_double(
            struct.pack('<d', 0.29))))
        self.assertEqual(review.status, PENDING)
        self.assertIsNone(review.cents)

    def test_signed_subtotal(self):
        review = AmountReview([
            review_cell(_Cell(0, 0, decode_rk(
                _rk_integer(29, divide_by_100=True)))),
            review_cell(_Cell(1, 0, decode_rk(
                _rk_integer(-1135, divide_by_100=True)))),
        ])
        self.assertEqual(review.verified_cents, -1106)
        self.assertEqual(review.verified_subtotal, '-11.06')


class AmountWorkbookTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.wb = open_workbook(os.path.join('test_files', 'amounts.xlsb'))

    @classmethod
    def tearDownClass(cls):
        cls.wb.close()

    def _review(self):
        with self.wb.get_sheet_by_index(0) as sheet:
            return sheet.review_amounts(columns=[0])

    def test_selected_column_only(self):
        review = self._review()
        self.assertEqual([cell.reference for cell in review.cells],
                         ['A1', 'A2', 'A3', 'A4', 'A5', 'A6'])

    def test_accepted_and_pending_cells(self):
        review = self._review()
        statuses = {cell.reference: cell.status for cell in review.cells}
        self.assertEqual(statuses['A1'], ACCEPTED)
        self.assertEqual(statuses['A2'], PENDING)
        self.assertEqual(statuses['A3'], PENDING)
        self.assertEqual(statuses['A4'], PENDING)
        self.assertEqual(statuses['A5'], ACCEPTED)
        self.assertEqual(statuses['A6'], PENDING)
        self.assertEqual(review.pending_references,
                         ['A2', 'A3', 'A4', 'A6'])

    def test_verified_subtotal_uses_signed_cents(self):
        review = self._review()
        self.assertEqual(review.verified_cents, -1106)
        self.assertEqual(review.verified_subtotal, '-11.06')

    def test_pending_125_pair_does_not_cancel(self):
        review = self._review()
        by_reference = {cell.reference: cell for cell in review.cells}
        self.assertEqual(by_reference['A3'].evidence.exact_string, '0.125')
        self.assertEqual(by_reference['A4'].evidence.exact_string, '-0.125')
        self.assertNotEqual(by_reference['A3'].status, ACCEPTED)
        self.assertNotEqual(by_reference['A4'].status, ACCEPTED)

    def test_short_rk_reports_original_cell(self):
        review = self._review()
        cell = [c for c in review.cells if c.reference == 'A6'][0]
        self.assertEqual(cell.status, PENDING)
        self.assertEqual(cell.evidence.raw_hex, '7700')
        self.assertIn('truncated RK', cell.reason)

    def test_ordinary_column_values_read_unchanged(self):
        with self.wb.get_sheet_by_index(0) as sheet:
            rows = list(sheet.rows())
        self.assertEqual(rows[0][1].value, 123)
        self.assertEqual(rows[1][1].value, 1.23)
        self.assertEqual(rows[2][1].value, 42.5)
        self.assertAlmostEqual(rows[3][1].value, -42.1337)
        self.assertEqual(rows[5][1].value, 7)


if __name__ == '__main__':
    unittest.main()
