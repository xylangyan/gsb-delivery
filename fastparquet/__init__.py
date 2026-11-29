"""parquet - read parquet files."""

try:
    from fastparquet._version import __version__
except ImportError:
    __version__ = "2026.0.0"

from fastparquet.writer import write, update_file_custom_metadata
from fastparquet import core, schema, converted_types, api, reconcile
from fastparquet.api import ParquetFile
from fastparquet.reconcile import (Criterion, Reconciler, Reconciler as ReconcileSession,
                                   ReconcileResult, RowEvidence, RowGroupRef,
                                   reconcile as reconcile_archives)
from fastparquet.util import ParquetException
