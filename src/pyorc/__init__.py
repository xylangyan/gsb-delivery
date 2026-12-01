import os
import sys
from typing import NamedTuple

if sys.platform.startswith("win32") and "TZDIR" not in os.environ:
    # Windows does not come with a standard IANA time zone database,
    # but the ORC lib requires it. Set the TZDIR environment variable
    # to the tzdata module's data directory.
    import tzdata

    os.environ["TZDIR"] = os.path.join(os.path.dirname(tzdata.__file__), "zoneinfo")

from pyorc._pyorc import _orc_version, _protobuf_version

from .backfill import (
    BRANCH_SAME_ELEMENT,
    BRANCH_TOP_LEVEL,
    COMBINE_AND,
    COMBINE_OR,
    DECISION_SCAN,
    DECISION_SKIP,
    EVIDENCE_COMPLETE,
    EVIDENCE_MISSING_FIELDS,
    STATE_MATCHED,
    STATE_NOT_MATCHED,
    STATE_NOT_REQUESTED,
    STATE_UNEVALUABLE,
    VERDICT_EMPTY_OBSERVATIONS,
    VERDICT_HIT_SAME_ELEMENT,
    VERDICT_HIT_TOP_LEVEL,
    VERDICT_MISSING_FIELD_EVIDENCE,
    VERDICT_NO_MATCH,
    VERDICT_NO_SAME_ELEMENT_MATCH,
    BackfillHit,
    BackfillQuery,
    BackfillReport,
    BackfillService,
    Condition,
    GroupScan,
    ObservationCheck,
    ParentAudit,
    PruningReport,
    SourceReport,
    backfill,
    eq,
    example_queries,
    ge,
    gt,
    le,
    lt,
    ne,
)
from .enums import *
from .errors import *
from .predicates import PredicateColumn
from .reader import Column, Reader, Stripe
from .typedescription import *
from .writer import Writer

__version__ = "0.12.0"

orc_version = _orc_version()
protobuf_version = _protobuf_version()

ORCVersionInfo = NamedTuple(
    "ORCVersionInfo",
    [("major", int), ("minor", int), ("patch", int), ("releaselevel", str)],
)

ProtobufVersionInfo = NamedTuple(
    "ProtobufVersionInfo",
    [("major", int), ("minor", int), ("micro", int)],
)


def __extract_version_info() -> ORCVersionInfo:
    parts = _orc_version().split("-")
    ver = parts[0]
    rel_level = parts[1] if len(parts) > 1 else ""
    major, minor, patch = map(int, ver.split("."))
    return ORCVersionInfo(major, minor, patch, rel_level)


orc_version_info = __extract_version_info()

protobuf_version_info = ProtobufVersionInfo(*map(int, protobuf_version.split(".")))

__all__ = [
    "Column",
    "PredicateColumn",
    "Reader",
    "Stripe",
    "Writer",
    # Observation backfill service
    "BackfillService",
    "BackfillQuery",
    "BackfillReport",
    "BackfillHit",
    "ParentAudit",
    "SourceReport",
    "PruningReport",
    "GroupScan",
    "ObservationCheck",
    "Condition",
    "backfill",
    "example_queries",
    "eq",
    "ne",
    "lt",
    "le",
    "gt",
    "ge",
    "BRANCH_SAME_ELEMENT",
    "BRANCH_TOP_LEVEL",
    "COMBINE_OR",
    "COMBINE_AND",
    "EVIDENCE_COMPLETE",
    "EVIDENCE_MISSING_FIELDS",
    "VERDICT_HIT_SAME_ELEMENT",
    "VERDICT_HIT_TOP_LEVEL",
    "VERDICT_EMPTY_OBSERVATIONS",
    "VERDICT_NO_SAME_ELEMENT_MATCH",
    "VERDICT_MISSING_FIELD_EVIDENCE",
    "VERDICT_NO_MATCH",
    "STATE_MATCHED",
    "STATE_NOT_MATCHED",
    "STATE_UNEVALUABLE",
    "STATE_NOT_REQUESTED",
    "DECISION_SCAN",
    "DECISION_SKIP",
    # Enums
    "CompressionKind",
    "CompressionStrategy",
    "TypeKind",
    "StructRepr",
    "WriterVersion",
    # Errors
    "ORCError",
    "ParseError",
    # Type descriptions
    "TypeDescription",
    "Boolean",
    "TinyInt",
    "SmallInt",
    "Int",
    "BigInt",
    "Float",
    "Double",
    "String",
    "Binary",
    "Timestamp",
    "TimestampInstant",
    "Date",
    "Char",
    "VarChar",
    "Decimal",
    "Union",
    "Array",
    "Map",
    "Struct",
    # Version info
    "orc_version",
    "orc_version_info",
    "protobuf_version",
    "protobuf_version_info",
]
