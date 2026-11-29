"""
Extensible validation for Python dictionaries.

:copyright: 2012-2023 by Nicola Iarocci.
:license: ISC, see LICENSE for more details.

Full documentation is available at https://python-cerberus.org/

"""

from __future__ import absolute_import

from cerberus.adjudication import (
    AdjudicationError,
    AdjudicationReceipt,
    Approval,
    BatchAdjudicator,
    Permit,
    Rejection,
    RecordResult,
    adjudicate,
    adjudicate_batch,
)
from cerberus.platform import importlib_metadata
from cerberus.schema import rules_set_registry, schema_registry, SchemaError
from cerberus.utils import TypeDefinition
from cerberus.validator import DocumentError, Validator

try:
    __version__ = importlib_metadata.version("Cerberus")
except importlib_metadata.PackageNotFoundError:
    __version__ = "unknown"

__all__ = [
    AdjudicationError.__name__,
    AdjudicationReceipt.__name__,
    Approval.__name__,
    BatchAdjudicator.__name__,
    DocumentError.__name__,
    Permit.__name__,
    Rejection.__name__,
    RecordResult.__name__,
    SchemaError.__name__,
    TypeDefinition.__name__,
    Validator.__name__,
    "adjudicate",
    "adjudicate_batch",
    "schema_registry",
    "rules_set_registry",
    "__version__",
]
