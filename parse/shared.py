"""Shared-read entry point for append-only scan archives.

All implementation lives in :mod:`parse.archive`; this module is a stable
import path for the shared-read API.
"""

from .archive import (  # noqa: F401
    AppendOnlyArchive,
    Archive,
    ScanArchive,
    SharedArchive,
    SharedRead,
    SharedReader,
    CoReader,
    ArchiveReader,
    ScanReader,
    SearchWindow,
    Window,
    ReadWindow,
    WindowReader,
    ScreenedMatch,
    Screened,
    FieldMatch,
    ScanMatch,
    Registration,
    RegistrationPoint,
    FieldRange,
    ConversionMemo,
    ConversionCache,
    ResultCache,
    ConversionOutcome,
    Stamp,
    shared_read,
    open_archive,
    scan_archive,
    open_shared_read,
    read_shared,
    read_archive,
)
