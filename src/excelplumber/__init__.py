"""ExcelPlumber: edge-case-hardened CSV/Excel parsing for RAG chunking.

Quickstart:

    import excelplumber

    blocks = excelplumber.parse("report.xlsx")
    chunks = excelplumber.chunk(blocks)
"""

from .chunker import chunk, iter_chunks, register_serializer
from .config import ChunkOptions, ParseOptions
from .corrections import CorrectionResult, apply_mapped_correction, write_correction
from .errors import (
    ConfigError,
    CorruptFileError,
    EncodingError,
    ExcelPlumberError,
    LimitExceededError,
    PendingReviewError,
    SourceError,
    StructureError,
)
from .models import (
    Chunk,
    ChunkMetadata,
    Column,
    ParseWarning,
    TableBlock,
    WarningCode,
)
from .normalizers import register_normalizer
from .parser import iter_tables, parse
from .readers import register_reader
from .reconcile import (
    CorrectionPlan,
    Mapping,
    Position,
    ReconciliationReport,
    Relation,
    ReviewState,
    map_address,
    reconcile_workbooks,
    resolve_correction,
)
from .tokens import TokenCounter, estimate_tokens
from .window import (
    MergeIndex,
    MergeRegion,
    WindowCell,
    WindowQuery,
    WindowReader,
    list_sheet_names,
    query_window,
    read_cell,
    read_grid,
    read_window,
)

__version__ = "0.1.0"

__all__ = [
    "parse",
    "iter_tables",
    "chunk",
    "iter_chunks",
    "estimate_tokens",
    "TokenCounter",
    "TableBlock",
    "Column",
    "Chunk",
    "ChunkMetadata",
    "ParseWarning",
    "WarningCode",
    "ParseOptions",
    "ChunkOptions",
    "ExcelPlumberError",
    "SourceError",
    "CorruptFileError",
    "EncodingError",
    "StructureError",
    "LimitExceededError",
    "ConfigError",
    "PendingReviewError",
    "register_reader",
    "register_normalizer",
    "register_serializer",
    # Merged-cell-aware small-window reads
    "WindowReader",
    "WindowCell",
    "WindowQuery",
    "MergeRegion",
    "MergeIndex",
    "read_cell",
    "read_window",
    "read_grid",
    "query_window",
    "list_sheet_names",
    # Old/new workbook correspondence and correction routing
    "ReconciliationReport",
    "Mapping",
    "Position",
    "CorrectionPlan",
    "Relation",
    "ReviewState",
    "reconcile_workbooks",
    "resolve_correction",
    "map_address",
    "write_correction",
    "apply_mapped_correction",
    "CorrectionResult",
    "__version__",
]
