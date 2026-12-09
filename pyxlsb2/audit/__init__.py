"""Evidence based auditing of XLSB cell provenance and cached values.

The audit package adds a read only verification layer on top of the stock
``pyxlsb2`` parser. It does not recalculate formulas or modify cached values.
Cells are addressed by stable workbook and sheet identities, formulas are
reduced to provenance carrying dependencies, and a cell revision plus its
dependency revisions are checked against an approval manifest.
"""

from .model import (
    ApprovalList,
    ApprovalEntry,
    CellRevision,
    EvidenceRecord,
    RenameRecord,
    SheetIdentity,
    WorkbookIdentity,
    ORIGIN_CONSTANT,
    ORIGIN_FORMULA_CACHE,
    ORIGIN_ERROR_CACHE,
    ORIGIN_NO_VALUE,
    VERDICT_VERIFIED,
    VERDICT_STALE,
    VERDICT_UNAPPROVED,
)
from .engine import AuditEngine, AuditReport
from .reader import PackageReader
from .dependencies import extract_dependencies
from .fixture import (
    WorkbookSpec,
    SheetSpec,
    CellSpec,
    DefinedNameSpec,
    ExternalLinkSpec,
    ExternSheetSpec,
    RenameSpec,
    build_workbook,
    write_workbook,
)

__all__ = [
    'ApprovalList',
    'ApprovalEntry',
    'CellRevision',
    'EvidenceRecord',
    'RenameRecord',
    'SheetIdentity',
    'WorkbookIdentity',
    'ORIGIN_CONSTANT',
    'ORIGIN_FORMULA_CACHE',
    'ORIGIN_ERROR_CACHE',
    'ORIGIN_NO_VALUE',
    'VERDICT_VERIFIED',
    'VERDICT_STALE',
    'VERDICT_UNAPPROVED',
    'AuditEngine',
    'AuditReport',
    'PackageReader',
    'extract_dependencies',
    'WorkbookSpec',
    'SheetSpec',
    'CellSpec',
    'DefinedNameSpec',
    'ExternalLinkSpec',
    'ExternSheetSpec',
    'RenameSpec',
    'build_workbook',
    'write_workbook',
]
