"""parquet - read parquet files."""

try:
    from fastparquet._version import __version__
except ImportError:
    __version__ = "2026.0.0"

from fastparquet.writer import write, overwrite, update_file_custom_metadata
from fastparquet.writer import BatchConflictError, transactional_overwrite
from fastparquet import core, schema, converted_types, api
from fastparquet.api import ParquetFile
from fastparquet.util import ParquetException
