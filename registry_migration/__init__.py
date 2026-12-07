"""Offline file-registry migration with dual URL reading ends.

See ``registry_migration.cli`` for the command line interface and
``registry_migration.engine.run_build`` for the programmatic entry point.
"""

from .engine import BuildOutcome, apply_revision, run_build
from .model import ReaderMode, Registration, Revision, VersionState
from .reading import KeyGroup, equality_signature, group_records, read_url
from .report import (
    conflict_document,
    format_reg_range,
    render_report_markdown,
    shared_document,
    write_report_artifacts,
)
from .store import IndexStore

__version__ = "1.0.0"

__all__ = [
    "BuildOutcome",
    "IndexStore",
    "KeyGroup",
    "ReaderMode",
    "Registration",
    "Revision",
    "VersionState",
    "apply_revision",
    "conflict_document",
    "equality_signature",
    "format_reg_range",
    "group_records",
    "read_url",
    "render_report_markdown",
    "run_build",
    "shared_document",
    "write_report_artifacts",
]
