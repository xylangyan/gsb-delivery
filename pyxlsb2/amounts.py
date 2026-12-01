"""Amount review for XLSB literal cells.

Only values that can be proven to be exact whole cents from their stored
representation are accepted into the verified subtotal.  A binary64 literal
that merely *prints* as ``0.29`` is not accepted: its stored bits are a
different value, so it stays pending with the raw bits attached as evidence.
"""

import argparse
import json
import sys

from .cellreference import CellReference


ACCEPTED = 'accepted'
PENDING = 'pending'
SKIPPED = 'skipped'


def _reference(row, col):
    return '{}{}'.format(CellReference.index_to_col(col), row + 1)


def _format_cents(cents):
    if cents is None:
        return None
    sign = '-' if cents < 0 else ''
    cents = abs(cents)
    return '{}{}.{:02d}'.format(sign, cents // 100, cents % 100)


class CellReview(object):
    """One cell's stored value, evidence, disposition, and signed cents."""

    __slots__ = ('row', 'col', 'reference', 'evidence', 'status', 'reason',
                 'cents')

    def __init__(self, row, col, evidence, status, reason, cents=None):
        self.row = row
        self.col = col
        self.reference = _reference(row, col)
        self.evidence = evidence
        self.status = status
        self.reason = reason
        self.cents = cents

    @property
    def is_accepted(self):
        return self.status == ACCEPTED

    @property
    def is_pending(self):
        return self.status == PENDING

    @property
    def signed_amount(self):
        return _format_cents(self.cents)

    def to_dict(self):
        result = {
            'cell': self.reference,
            'row': self.row,
            'col': self.col,
            'status': self.status,
            'reason': self.reason,
            'signed_amount': self.signed_amount,
        }
        if self.evidence is None:
            return result
        evidence = self.evidence
        result['stored_form'] = evidence.form
        result['stored_divisor'] = evidence.divisor
        result['stored_value'] = evidence.exact_string
        result['stored_integer'] = evidence.stored_integer
        result['raw_hex'] = evidence.raw_hex
        result['raw_bits'] = evidence.raw_bits
        result['packed_hex'] = evidence.packed_hex
        result['packed_bits'] = evidence.packed_bits
        result['ieee754_hex'] = evidence.ieee754_bits_hex
        result['ieee754_bits'] = evidence.ieee754_bits
        result['numeric_error'] = evidence.error
        return result

    def __repr__(self):
        return ('CellReview(cell={!r}, status={!r}, reason={!r}, '
                'signed_amount={!r})').format(
                    self.reference, self.status, self.reason, self.signed_amount)


class AmountReview(object):
    """Aggregate review of selected numeric cells in a worksheet.

    Attributes:
        cells (list(CellReview)): Every cell examined, in row/column order.
    """

    def __init__(self, cells):
        self.cells = list(cells)

    @property
    def accepted(self):
        return [cell for cell in self.cells if cell.status == ACCEPTED]

    @property
    def pending(self):
        return [cell for cell in self.cells if cell.status == PENDING]

    @property
    def skipped(self):
        return [cell for cell in self.cells if cell.status == SKIPPED]

    @property
    def verified_cents(self):
        return sum(cell.cents for cell in self.accepted)

    @property
    def verified_subtotal(self):
        return _format_cents(self.verified_cents)

    @property
    def pending_references(self):
        return [cell.reference for cell in self.pending]

    def to_dict(self):
        return {
            'cells': [cell.to_dict() for cell in self.cells],
            'verified_cents': self.verified_cents,
            'verified_subtotal': self.verified_subtotal,
            'pending_cells': self.pending_references,
        }

    def to_json(self, **kwargs):
        kwargs.setdefault('sort_keys', True)
        return json.dumps(self.to_dict(), **kwargs)

    def __repr__(self):
        return ('AmountReview(accepted={}, pending={}, verified_subtotal={!r})'
                ).format(len(self.accepted), len(self.pending),
                         self.verified_subtotal)


def review_cell(cell):
    """Return the amount-review record for one cell.

    Cells without numeric literal evidence are skipped; this keeps the review
    scoped to RK and plain binary64 literals.
    """
    evidence = cell.evidence
    if evidence is None:
        return CellReview(cell.row_num, cell.col, None, SKIPPED,
                          'not a numeric literal')

    if evidence.error:
        return CellReview(cell.row_num, cell.col, evidence, PENDING,
                          evidence.error)

    if evidence.form not in ('rk_integer', 'rk_double', 'double'):
        return CellReview(cell.row_num, cell.col, evidence, SKIPPED,
                          'unsupported numeric form')

    cents = evidence.cents
    if cents is None:
        return CellReview(
            cell.row_num, cell.col, evidence, PENDING,
            'stored value is not provably whole cents ({})'.format(
                evidence.exact_string))

    if evidence.form == 'double':
        source = 'binary64 literal exactly equals {} cents'.format(cents)
    elif evidence.form == 'rk_integer':
        source = 'RK integer {} / {} = {} cents'.format(
            evidence.stored_integer, evidence.divisor, cents)
    else:
        source = 'RK binary64 value exactly equals {} cents'.format(cents)

    return CellReview(cell.row_num, cell.col, evidence, ACCEPTED, source,
                      cents)


def review_sheet(sheet, columns=None):
    """Review RK and binary64 literals in a worksheet.

    Args:
        sheet (Worksheet): The worksheet to review.
        columns (iterable(int), optional): Zero-based column indices to
            examine.  If omitted, all cells with numeric evidence are reviewed.
    """
    selected = None if columns is None else set(columns)
    reviews = []
    for row in sheet.rows():
        for cell in row:
            if cell.col < 0:
                continue
            if selected is not None and cell.col not in selected:
                continue
            review = review_cell(cell)
            if review.status != SKIPPED:
                reviews.append(review)
    return AmountReview(reviews)


def format_report(review):
    """Render a compact, auditor-friendly text table for ``review``."""
    lines = []
    header = ('Cell', 'Form', 'Stored / exact', 'Raw evidence',
              'Status', 'Signed amount')
    rows = [header]
    for cell in review.cells:
        evidence = cell.evidence
        if evidence is None:
            continue
        stored = evidence.exact_string
        if evidence.form == 'rk_integer':
            stored = '{} / {} = {}'.format(
                evidence.stored_integer, evidence.divisor, stored)
        if evidence.form == 'rk':
            raw = '{} ({} bits)'.format(evidence.raw_hex, evidence.raw_bits)
        elif evidence.storage == 'rk':
            raw = '{} ({} bits)'.format(evidence.packed_hex,
                                        evidence.packed_bits)
        else:
            raw = '{} ({} bits)'.format(evidence.raw_hex,
                                        evidence.raw_bits)
        rows.append((cell.reference, evidence.form, stored, raw,
                     cell.status, cell.signed_amount or '-'))
    widths = [max(len(str(row[i])) for row in rows) for i in range(len(header))]
    for row in rows:
        lines.append('  '.join(str(value).ljust(width)
                               for value, width in zip(row, widths)).rstrip())
    lines.append('Verified subtotal: {}'.format(review.verified_subtotal))
    if review.pending_references:
        lines.append('Pending: {}'.format(', '.join(review.pending_references)))
    return '\n'.join(lines)


def _parse_columns(values):
    columns = []
    for value in values:
        columns.extend(int(part) for part in value.split(','))
    return columns


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Review RK and binary64 amount literals in an XLSB sheet.')
    parser.add_argument('workbook', help='path to an .xlsb file')
    parser.add_argument('--sheet', default=None,
                        help='sheet name (default: first worksheet)')
    parser.add_argument('--columns', action='append', default=None,
                        help='zero-based column indices, e.g. 0 or 0,2')
    parser.add_argument('--json', action='store_true',
                        help='emit JSON instead of the text table')
    args = parser.parse_args(argv)

    from . import open_workbook

    columns = _parse_columns(args.columns) if args.columns else None
    with open_workbook(args.workbook) as wb:
        if args.sheet is None:
            sheet = wb.get_sheet_by_index(0)
        else:
            sheet = wb.get_sheet_by_name(args.sheet)
        with sheet:
            review = sheet.review_amounts(columns)

    if args.json:
        print(review.to_json(indent=2))
    else:
        print(format_report(review))
    return 0


if __name__ == '__main__':
    sys.exit(main())
