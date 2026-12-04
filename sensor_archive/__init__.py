"""Sensor-page archive: recover canonical Huffman tables from remnants.

Public entry points:
  codes   - TableSpec, table completion, native canonical_decode re-read
  pages   - Page / FragmentStore / PageStore with footer bit limits
  batch   - Receipt, BatchVerification, symbol-position reporting
  ledger  - warehouse Ledger recording matching tables or pending reasons
"""

from .codes import (
    TableSpec, code_dict, code_lengths, code_words,
    complete_tables, completion_count, native_reread,
)
from .pages import FragmentStore, Page, PageStore
from .batch import (
    BatchVerification, Receipt, SymbolHit, SymbolReport, TableOutcome,
    Violation, scan_symbol_positions,
)
from .ledger import Ledger, PageRecord

__all__ = [
    'TableSpec', 'code_dict', 'code_lengths', 'code_words',
    'complete_tables', 'completion_count', 'native_reread',
    'FragmentStore', 'Page', 'PageStore',
    'BatchVerification', 'Receipt', 'SymbolHit', 'SymbolReport',
    'TableOutcome', 'Violation', 'scan_symbol_positions',
    'Ledger', 'PageRecord',
]
