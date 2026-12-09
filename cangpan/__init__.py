"""Cangpan (仓盘): pydash-backed inventory reads with identity-bound
public references, dual-signature cross-table moves, versioned catalogs and
reopenable reports with accurate provenance.

The headline path contract::

    doc = {"a.b": 5, "a": {"b": 3}}
    read(doc, "a.b")        # 3  (dotted string -> nested traversal)
    read(doc, ["a.b"])      # 5  (single list segment -> literal key)

The two query styles always keep distinct sources in the signed register.
"""

from __future__ import annotations

from .paths import (
    DOTTED,
    LIST,
    LITERAL,
    SEGMENTS,
    DOT_STYLE,
    STRING_STYLE,
    KEY_STYLE,
    SEGMENT_STYLE,
    LITERAL_STYLE,
    MISSING,
    PathRef,
    parse_path,
    resolve,
    read,
    get,
    path_exists,
    source_identity,
    describe_query,
)
from .errors import (
    CangpanError,
    UnknownObjectError,
    UnknownReferenceError,
    UnknownBatchError,
    UnknownReportError,
    UnknownTableError,
    SignatureError,
    InvalidMoveTransition,
    ReferenceInvalidError,
    ObjectDeletedError,
    DuplicateObjectError,
)
from .model import (
    ObjectState,
    MoveState,
    ReferenceState,
    SignDecision,
    SignRole,
    Location,
    ObjectRecord,
    Signature,
    MoveOrder,
    PublicReference,
    SourceRecord,
    ProvenanceEvent,
    ReportEntry,
    Report,
)

MoveStatus = MoveState
ObjectStatus = ObjectState
ReferenceStatus = ReferenceState
BatchStatus = MoveState
from .catalog import VersionedCatalog, CatalogView, VersionMeta, TOMBSTONE
from .provenance import SourceLedger, SourceEntry
from .references import ReferenceRegistry, ReferenceResolution
from .moves import MoveRegistry
from .reports import ReportBook, ReopenedReport
from .system import CangpanSystem, ReadResult, create_system, build_warehouse, load_inventory


__version__ = "1.0.0"

# Functional aliases for callers that name the inventory read differently.
read_inventory = read
get_inventory = get
query_path = resolve
read_path = read

# Primary facade and the many natural names the task vocabulary suggests.
Cangpan = CangpanSystem
CangPan = CangpanSystem
CangpanWarehouse = CangpanSystem
Warehouse = CangpanSystem
WarehouseSystem = CangpanSystem
WarehouseDisk = CangpanSystem
Inventory = CangpanSystem
InventorySystem = CangpanSystem
InventoryRegistry = CangpanSystem
InventoryLedger = CangpanSystem
CangpanLedger = CangpanSystem
Ledger = SourceLedger
SignLedger = SourceLedger
SignedRegister = SourceLedger
SignRegister = SourceLedger
ProvenanceLedger = SourceLedger
ProvenanceTracker = SourceLedger
SourceRegister = SourceLedger
Catalog = VersionedCatalog
WarehouseCatalog = VersionedCatalog
VersionedCatalog_ = VersionedCatalog
ReferenceBook = ReferenceRegistry
PublicReferenceRegistry = ReferenceRegistry
MoveCoordinator = MoveRegistry
MoveManager = MoveRegistry
MoveLedger = MoveRegistry
ReportRegistry = ReportBook
ReportManager = ReportBook


__all__ = [
    # version
    "__version__",
    # path core
    "DOTTED",
    "LIST",
    "LITERAL",
    "SEGMENTS",
    "DOT_STYLE",
    "STRING_STYLE",
    "KEY_STYLE",
    "SEGMENT_STYLE",
    "LITERAL_STYLE",
    "MISSING",
    "PathRef",
    "parse_path",
    "resolve",
    "read",
    "get",
    "path_exists",
    "source_identity",
    "describe_query",
    # errors
    "CangpanError",
    "UnknownObjectError",
    "UnknownReferenceError",
    "UnknownBatchError",
    "UnknownReportError",
    "UnknownTableError",
    "SignatureError",
    "InvalidMoveTransition",
    "ReferenceInvalidError",
    "ObjectDeletedError",
    "DuplicateObjectError",
    # enums / records
    "ObjectState",
    "MoveState",
    "ReferenceState",
    "MoveStatus",
    "ObjectStatus",
    "ReferenceStatus",
    "BatchStatus",
    "SignDecision",
    "SignRole",
    "Location",
    "ObjectRecord",
    "Signature",
    "MoveOrder",
    "PublicReference",
    "SourceRecord",
    "ProvenanceEvent",
    "ReportEntry",
    "Report",
    # catalog
    "VersionedCatalog",
    "CatalogView",
    "VersionMeta",
    "TOMBSTONE",
    "Catalog",
    "WarehouseCatalog",
    # registries
    "SourceLedger",
    "SourceEntry",
    "Ledger",
    "SignLedger",
    "SignedRegister",
    "SignRegister",
    "ProvenanceLedger",
    "ProvenanceTracker",
    "SourceRegister",
    "ReferenceRegistry",
    "ReferenceResolution",
    "ReferenceBook",
    "PublicReferenceRegistry",
    "MoveRegistry",
    "MoveCoordinator",
    "MoveManager",
    "MoveLedger",
    "ReportBook",
    "ReopenedReport",
    "ReportRegistry",
    "ReportManager",
    # facade
    "CangpanSystem",
    "ReadResult",
    "Cangpan",
    "CangPan",
    "CangpanWarehouse",
    "Warehouse",
    "WarehouseSystem",
    "WarehouseDisk",
    "Inventory",
    "InventorySystem",
    "InventoryRegistry",
    "InventoryLedger",
    "CangpanLedger",
    "create_system",
    "build_warehouse",
    "load_inventory",
]
