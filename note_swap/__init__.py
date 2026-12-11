# -*- coding: utf-8 -*-
"""note_swap: swap the two same-named ``note`` columns of inspection tables.

The package keeps the true occurrence identity of the device and manual
``note`` columns, distinguishes explicit clears (``""``), present-but-blank
slots (empty field between delimiters) and physically missing positions (row
too short), gates delivery on two independent CSV read ports, archives every
original record with byte spans, and writes an ordinary readable swapped CSV
atomically.

Public entry points:

* :func:`process_batch` - full provenance archive + gated deliverable;
* :func:`swap_file`     - streaming atomic swap to one destination;
* :func:`readback_product` - reopen source/product and verify;
* :func:`locate_cell`, :func:`locate_defect` - byte-level traceability;
* :func:`compare_block_sizes` - block-size invariance check.
"""

from .engine import (
    BatchReport,
    BatchUnderReview,
    NoteSwapError,
    locate_cell,
    locate_defect,
    process_batch,
    readback_product,
    swap_file,
    verify_archive,
    transform_stream,
)
from .policy import (
    LEGACY_MARKERS,
    MARKER_QUESTION,
    MARKER_SPACE_QUESTION,
    LockSet,
)
from .ports import compare_block_sizes, run_parallel_pair
from .scanner import ByteRecordScanner, RawRecord, Token, iter_raw_records, scan_file

__version__ = "1.0.0"

__all__ = [
    "BatchReport",
    "BatchUnderReview",
    "NoteSwapError",
    "ByteRecordScanner",
    "RawRecord",
    "Token",
    "LEGACY_MARKERS",
    "MARKER_QUESTION",
    "MARKER_SPACE_QUESTION",
    "LockSet",
    "__version__",
    "compare_block_sizes",
    "iter_raw_records",
    "locate_cell",
    "locate_defect",
    "process_batch",
    "readback_product",
    "run_parallel_pair",
    "scan_file",
    "swap_file",
    "transform_stream",
    "verify_archive",
]
