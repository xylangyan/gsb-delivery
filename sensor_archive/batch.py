"""Batch verification of sensor pages against partial code-table evidence.

A batch lists every count table that *might* apply, together with the
known slots / candidate symbols / distinctness constraints of each table.
All pages in one batch share one completed table, and every page is
decoded from the start again.  Receipts may pin only:

  - the value of the k-th decoded symbol, or
  - that value together with its original bit interval.

Verification keeps every completed table that survives *all* receipts on
*all* pages, and records per-page conflicting evidence for the rest.
"""

from dataclasses import dataclass, field

from bitarray import bitarray
from bitarray.util import canonical_decode

from .codes import TableSpec, code_lengths, complete_tables, native_reread

__all__ = [
    'Receipt', 'Violation', 'TableOutcome', 'SymbolHit', 'SymbolReport',
    'BatchVerification', 'scan_symbol_positions',
]


@dataclass(frozen=True)
class Receipt:
    """Evidence about one decoded symbol on one page.

    ordinal is 1-based.  span, when signed, is the half-open bit interval
    of the symbol inside the page's effective bit stream.
    """

    page_no: object
    ordinal: int
    symbol: object
    span: tuple = None

    def __post_init__(self):
        if self.ordinal < 1:
            raise ValueError('ordinal must be 1-based, got %d' % self.ordinal)
        if self.span is not None:
            if not isinstance(self.span, tuple) or len(self.span) != 2:
                raise ValueError('span must be a (start, end) pair')
            start, end = self.span
            if not 0 <= start < end:
                raise ValueError('span must satisfy 0 <= start < end, '
                                 'got %r' % (self.span,))


@dataclass
class Violation:
    kind: str                  # 'value' | 'span' | 'missing' | 'undecodable'
    page_no: object
    ordinal: int = None
    expected: object = None
    actual: object = None
    expected_span: tuple = None
    actual_span: tuple = None
    detail: str = ''


@dataclass
class TableOutcome:
    table_id: int
    count: tuple
    symbols: tuple
    alive: bool
    violations: list = field(default_factory=list)

    @property
    def key(self):
        return self.count, self.symbols


@dataclass
class SymbolHit:
    symbol: object
    span: tuple
    byte_offset: int
    span_bytes: bytes
    head_skip: int
    tail_keep: int


@dataclass
class SymbolReport:
    page_no: object
    symbol: object
    status: str                # 'ok' | 'symbol_absent' | 'no_valid_table'
    hits: list = field(default_factory=list)
    surviving_tables: list = field(default_factory=list)
    pending_reasons: list = field(default_factory=list)


def _page_stream(page):
    """Bit view over the page bytes plus its effective-bit limit.

    The view is built directly over the page bytes (no slicing, no copy);
    decoding stops at page.nbits so padding tail bits are never read.
    """
    return bitarray(buffer=page.data, endian='big'), page.nbits


class BatchVerification:
    """Verify one batch of pages against a list of TableSpec candidates."""

    def __init__(self, page_store, specs):
        self.page_store = page_store
        self.specs = list(specs)
        self._receipts = []
        self._decode_cache = {}          # (count, page_no) -> (idx, spans)
        self._decode_failures = {}       # (count, page_no) -> ValueError
        self._outcomes = None

    # ------------------------------------------------------------------ #
    # receipts
    # ------------------------------------------------------------------ #
    def add_receipt(self, page_no, ordinal, symbol, span=None):
        self._receipts.append(Receipt(page_no, ordinal, symbol, span))
        self._outcomes = None
        return self

    def add_receipts(self, receipts):
        for receipt in receipts:
            self._receipts.append(receipt)
        self._outcomes = None
        return self

    @property
    def receipts(self):
        return list(self._receipts)

    # ------------------------------------------------------------------ #
    # native re-read, cached once per (count, page)
    # ------------------------------------------------------------------ #
    def _reread(self, count, page_no):
        key = (tuple(count), page_no)
        if key in self._decode_cache:
            return self._decode_cache[key]
        failure = self._decode_failures.get(key)
        if failure is not None:
            raise failure
        page = self.page_store.get_page(page_no)
        bits, limit = _page_stream(page)
        try:
            result = native_reread(bits, count, limit)
        except ValueError as exc:
            self._decode_failures[key] = exc
            raise
        self._decode_cache[key] = result
        return result

    # ------------------------------------------------------------------ #
    # verification
    # ------------------------------------------------------------------ #
    def run(self):
        outcomes = []
        table_id = 0
        receipts_by_page = {}
        for receipt in self._receipts:
            receipts_by_page.setdefault(receipt.page_no, []).append(receipt)

        for spec in self.specs:
            for symbols in complete_tables(spec):
                outcome = TableOutcome(
                    table_id=table_id, count=tuple(spec.count),
                    symbols=tuple(symbols), alive=True)
                table_id += 1
                self._check_completion(outcome, receipts_by_page)
                outcome.alive = not outcome.violations
                outcomes.append(outcome)
        self._outcomes = outcomes
        return outcomes

    @staticmethod
    def _receipt_violations(receipt, decoded, spans):
        violations = []
        if receipt.ordinal > len(decoded):
            violations.append(Violation(
                'missing', receipt.page_no, receipt.ordinal,
                expected=receipt.symbol,
                detail='page only decodes %d symbol(s)' % len(decoded)))
            return violations
        actual = decoded[receipt.ordinal - 1]
        if actual != receipt.symbol:
            violations.append(Violation(
                'value', receipt.page_no, receipt.ordinal,
                expected=receipt.symbol, actual=actual,
                detail='decoded symbol %r != receipt %r'
                       % (actual, receipt.symbol)))
        if receipt.span is not None:
            actual_span = spans[receipt.ordinal - 1]
            if actual_span != tuple(receipt.span):
                violations.append(Violation(
                    'span', receipt.page_no, receipt.ordinal,
                    expected=receipt.symbol, actual=actual,
                    expected_span=tuple(receipt.span),
                    actual_span=actual_span,
                    detail='decoded interval %r != receipt %r'
                           % (actual_span, tuple(receipt.span))))
        return violations

    def _check_completion(self, outcome, receipts_by_page):
        count = outcome.count
        symbols = outcome.symbols
        for page_no, page_receipts in receipts_by_page.items():
            try:
                indices, spans = self._reread(count, page_no)
            except ValueError as exc:
                for receipt in page_receipts:
                    outcome.violations.append(Violation(
                        'undecodable', page_no, receipt.ordinal,
                        expected=receipt.symbol, detail=str(exc)))
                continue
            decoded = [symbols[slot] for slot in indices]
            for receipt in page_receipts:
                outcome.violations.extend(
                    self._receipt_violations(receipt, decoded, spans))

    def outcomes(self):
        if self._outcomes is None:
            self.run()
        return list(self._outcomes)

    def survivors(self):
        return [o for o in self.outcomes() if o.alive]

    def conflicts(self, page_no=None):
        """Conflicting evidence as (table key, violation), per page."""
        result = []
        for outcome in self.outcomes():
            for violation in outcome.violations:
                if page_no is None or violation.page_no == page_no:
                    result.append((outcome.key, violation))
        return result

    def pending_reasons(self):
        """Human-readable reasons when no completed table survives."""
        reasons = []
        for outcome in self.outcomes():
            if outcome.alive:
                continue
            for violation in outcome.violations:
                reasons.append(
                    'table count=%s symbols=%r: page %r %s'
                    % (list(outcome.count), list(outcome.symbols),
                       violation.page_no, violation.detail))
        return reasons

    # ------------------------------------------------------------------ #
    # symbol-position query
    # ------------------------------------------------------------------ #
    def find_symbol(self, page_no, symbol):
        outcomes = self.outcomes()
        page = self.page_store.get_page(page_no)
        surviving = [o for o in outcomes if o.alive]
        if not surviving:
            return SymbolReport(
                page_no=page_no, symbol=symbol, status='no_valid_table',
                pending_reasons=self.pending_reasons())

        spans = set()
        for outcome in surviving:
            for span in scan_symbol_positions(
                    page, outcome.count, outcome.symbols, symbol):
                spans.add(span)
        if not spans:
            return SymbolReport(
                page_no=page_no, symbol=symbol, status='symbol_absent',
                surviving_tables=[o.key for o in surviving])

        report_hits = []
        for span in sorted(spans):
            byte_offset, span_bytes, head_skip, tail_keep = \
                page.bit_interval_bytes(*span)
            report_hits.append(SymbolHit(
                symbol=symbol, span=span, byte_offset=byte_offset,
                span_bytes=span_bytes, head_skip=head_skip,
                tail_keep=tail_keep))
        return SymbolReport(
            page_no=page_no, symbol=symbol, status='ok', hits=report_hits,
            surviving_tables=[o.key for o in surviving])


def scan_symbol_positions(page, count, symbols, target):
    """Stream one page and yield spans whose decoded symbol is target.

    Uses the native canonical_decode iterator directly over the buffered
    page bytes: the page is not sliced, no full symbol list is built, and
    registered prefixes are never expanded.  Decoding stops at the
    footer's effective bit count.
    """
    bits, limit = _page_stream(page)
    nslots = sum(count[1:])
    iterator = canonical_decode(bits, tuple(count), list(range(nslots)))
    lengths = code_lengths(count)
    symbols = tuple(symbols)
    start = 0
    while start < limit:
        slot = next(iterator)
        end = start + lengths[slot]
        if symbols[slot] == target:
            yield (start, end)
        start = end
