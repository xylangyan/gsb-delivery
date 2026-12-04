"""Warehouse ledger: archive which table really fits (or why it is pending).

Every entry keeps the original page number, the effective bit intervals
of the queried business symbols, and the mapping back to source bytes.
Repeated byte fragments stay in the shared FragmentStore; the ledger only
stores references and intervals, never a regenerated full expansion.
"""

from dataclasses import dataclass, field

from .batch import BatchVerification
from .pages import FragmentStore, PageStore

__all__ = ['PageRecord', 'Ledger']


@dataclass
class PageRecord:
    batch: str
    page_no: object
    status: str                    # 'verified' | 'pending'
    matching_tables: list = field(default_factory=list)
    pending_reasons: list = field(default_factory=list)
    symbol_reports: dict = field(default_factory=dict)


class Ledger:
    def __init__(self):
        self.fragments = FragmentStore()
        self.pages = PageStore(self.fragments)
        self._verifications = {}    # batch -> BatchVerification
        self._records = {}          # (batch, page_no) -> PageRecord

    def add_page(self, batch, page_no, data, nbits):
        self.pages.add_page(page_no, data, nbits)
        return self

    def add_repeated_page(self, batch, page_no, pieces, nbits):
        self.pages.add_repeated_page(page_no, pieces, nbits)
        return self

    def verify_batch(self, batch, specs, receipts=()):
        verification = BatchVerification(self.pages, specs)
        verification.add_receipts(list(receipts))
        verification.run()
        self._verifications[batch] = verification
        page_nos = {receipt.page_no for receipt in verification.receipts}
        for page_no in page_nos:
            self._archive_page(batch, page_no, verification)
        return verification

    def _archive_page(self, batch, page_no, verification):
        survivors = verification.survivors()
        if survivors:
            record = PageRecord(
                batch=batch, page_no=page_no, status='verified',
                matching_tables=[o.key for o in survivors])
        else:
            record = PageRecord(
                batch=batch, page_no=page_no, status='pending',
                pending_reasons=verification.pending_reasons())
        self._records[(batch, page_no)] = record
        return record

    def record_symbol(self, batch, page_no, symbol):
        verification = self._verifications[batch]
        report = verification.find_symbol(page_no, symbol)
        key = (batch, page_no)
        record = self._records.get(key)
        if record is None:
            record = self._archive_page(batch, page_no, verification)
        record.symbol_reports[symbol] = report
        return report

    def get_record(self, batch, page_no):
        return self._records[(batch, page_no)]

    def conflicts(self, batch, page_no=None):
        return self._verifications[batch].conflicts(page_no)

    def source_bytes(self, page_no, span):
        """Map an archived bit interval back onto the original page bytes."""
        page = self.pages.get_page(page_no)
        return page.bit_interval_bytes(*span)

    def fragment_at(self, page_no, bit_pos):
        return self.pages.locate_fragment(page_no, bit_pos)
