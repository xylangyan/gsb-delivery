"""Domain records and JSON helpers for the clock handover workflow."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


SCHEMA_WORK_ORDER = "gsb1109-clock-work-order/v1"
SCHEMA_TICKET = "gsb1109-clock-approval-ticket/v1"
SCHEMA_COUNTERSIGN = "gsb1109-clock-countersign/v1"
SCHEMA_PACKAGE = "gsb1109-clock-handover-package/v1"
SCHEMA_PRODUCT = "gsb1109-clock-handover-product/v1"


class PackageLoadError(ValueError):
    """Raised when a handover package or one of its documents is invalid."""


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_json(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_json(path: str | Path, value: Any) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2, sort_keys=False)
        handle.write("\n")
    return path


def read_json(path: str | Path) -> Any:
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


@dataclass
class ReferenceItem:
    """One clock reference entry inside a consumer property.

    ``cell_position`` is the zero-based index of the provider phandle word in
    the property's full u32 cell array.  ``provider_param_cells`` is the
    provider's ``#clock-cells`` value, i.e. the number of parameter words
    following the phandle in this entry.
    """

    item_id: str
    work_order_id: str
    tree_id: str
    source_dtb: str
    consumer_source_path: str
    source_node_path: str | None
    property: str
    cell_position: int
    entry_index: int
    phandle_offset: int
    phandle: int | None
    provider_param_cells: int | None
    param_values: list[int] = field(default_factory=list)
    reference_kind: str = "clocks"
    resolved: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ReferenceItem":
        known = {f.name for f in cls.__dataclass_fields__.values()}
        return cls(**{key: value for key, value in data.items() if key in known})

    @property
    def provider_identity(self) -> str | None:
        if self.source_node_path is None:
            return None
        return f"{self.tree_id}:{self.source_node_path}"

    def canonical_tuple(self) -> tuple[Any, ...]:
        return (
            self.consumer_source_path,
            self.source_node_path,
            self.property,
            self.cell_position,
            self.entry_index,
            self.phandle,
            self.provider_param_cells,
            tuple(self.param_values),
        )


@dataclass
class WorkOrder:
    work_order_id: str
    tree_id: str
    source_dtb: str
    branch_root: str | None
    items: list[ReferenceItem]
    schema: str = SCHEMA_WORK_ORDER
    generated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "work_order_id": self.work_order_id,
            "tree_id": self.tree_id,
            "source_dtb": self.source_dtb,
            "branch_root": self.branch_root,
            "generated_at": self.generated_at,
            "items": [item.to_dict() for item in self.items],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "WorkOrder":
        items = [ReferenceItem.from_dict(item) for item in data.get("items", [])]
        return cls(
            work_order_id=data["work_order_id"],
            tree_id=data["tree_id"],
            source_dtb=data["source_dtb"],
            branch_root=data.get("branch_root"),
            items=items,
            schema=data.get("schema", SCHEMA_WORK_ORDER),
            generated_at=data.get("generated_at", ""),
        )

    def item_by_id(self, item_id: str) -> ReferenceItem | None:
        for item in self.items:
            if item.item_id == item_id:
                return item
        return None


@dataclass
class ApprovalTicket:
    """Independent approval that preserves one source clock's phandle."""

    ticket_id: str
    work_order_id: str
    tree_id: str
    provider_source_path: str
    preserve_phandle: int
    allowed_phandles: list[int]
    authorized_item_ids: list[str]
    status: str = "approved"
    signer: str = "clock-approval-board"
    signed_at: str = ""
    note: str = ""
    schema: str = SCHEMA_TICKET

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ApprovalTicket":
        known = {f.name for f in cls.__dataclass_fields__.values()}
        return cls(**{key: value for key, value in data.items() if key in known})

    @property
    def provider_identity(self) -> str:
        return f"{self.tree_id}:{self.provider_source_path}"


@dataclass
class Countersign:
    """Local supplementary approval scoped to specific reference items."""

    countersign_id: str
    ticket_id: str
    scope_item_ids: list[str]
    add_allowed_phandles: list[int]
    signer: str = "local-countersign"
    signed_at: str = ""
    reason: str = ""
    schema: str = SCHEMA_COUNTERSIGN

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Countersign":
        known = {f.name for f in cls.__dataclass_fields__.values()}
        return cls(**{key: value for key, value in data.items() if key in known})


@dataclass
class BranchSpec:
    branch_id: str
    tree_id: str
    order_file: str
    mount: str

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BranchSpec":
        return cls(
            branch_id=data["branch_id"],
            tree_id=data["tree_id"],
            order_file=data["order"],
            mount=data["mount"],
        )


@dataclass
class HandoverPackage:
    root_dir: Path
    case_id: str
    receive_file: str
    locks_file: str | None
    sources: dict[str, dict[str, str]]
    branches: list[BranchSpec]
    ticket_files: list[str]
    countersign_files: list[str]
    package_file: Path
    schema: str = SCHEMA_PACKAGE

    def _resolve(self, relative: str) -> Path:
        path = Path(relative)
        if path.is_absolute():
            return path
        return (self.root_dir / path).resolve()

    @property
    def receive_path(self) -> Path:
        return self._resolve(self.receive_file)

    def source_path(self, tree_id: str) -> Path:
        if tree_id not in self.sources:
            raise PackageLoadError(f"package has no source tree '{tree_id}'")
        return self._resolve(self.sources[tree_id]["dtb"])

    @property
    def locks_path(self) -> Path | None:
        return self._resolve(self.locks_file) if self.locks_file else None

    def order_path(self, branch: BranchSpec) -> Path:
        return self._resolve(branch.order_file)

    def ticket_path(self, relative: str) -> Path:
        return self._resolve(relative)

    def countersign_path(self, relative: str) -> Path:
        return self._resolve(relative)

    def load_locks(self) -> dict[str, Any]:
        if self.locks_path is None or not self.locks_path.exists():
            return {"locked_node_paths": [], "locked_phandles": []}
        data = read_json(self.locks_path)
        return {
            "locked_node_paths": list(data.get("locked_node_paths", [])),
            "locked_phandles": list(data.get("locked_phandles", [])),
        }


def load_package(path: str | Path) -> HandoverPackage:
    target = Path(path).resolve()
    package_file = target / "package.json" if target.is_dir() else target
    if not package_file.is_file():
        raise PackageLoadError(f"package manifest not found: {package_file}")
    data = read_json(package_file)
    if data.get("schema") not in (None, SCHEMA_PACKAGE):
        raise PackageLoadError(
            f"unsupported package schema '{data.get('schema')}'"
        )
    root_dir = package_file.parent
    branches = [BranchSpec.from_dict(item) for item in data.get("branches", [])]
    if not branches:
        raise PackageLoadError("package defines no branches")
    sources = data.get("sources", {})
    for branch in branches:
        if branch.tree_id not in sources:
            raise PackageLoadError(
                f"branch '{branch.branch_id}' references unknown tree "
                f"'{branch.tree_id}'"
            )
    ticket_files = list(data.get("tickets", []))
    countersign_files = list(data.get("countersigns", []))
    cs_dir = root_dir / "countersigns"
    if cs_dir.is_dir():
        for cs_file in sorted(cs_dir.glob("*.json")):
            if cs_file.name.endswith(".closure.json"):
                continue
            rel = cs_file.relative_to(root_dir).as_posix()
            if rel not in countersign_files:
                countersign_files.append(rel)
    return HandoverPackage(
        root_dir=root_dir,
        case_id=data.get("case_id", root_dir.name),
        receive_file=data["receive"],
        locks_file=data.get("receive_locks"),
        sources=sources,
        branches=branches,
        ticket_files=ticket_files,
        countersign_files=countersign_files,
        package_file=package_file,
        schema=data.get("schema", SCHEMA_PACKAGE),
    )


def load_orders(package: HandoverPackage) -> list[WorkOrder]:
    orders: list[WorkOrder] = []
    for branch in package.branches:
        orders.append(WorkOrder.from_dict(read_json(package.order_path(branch))))
    return orders


def load_tickets(package: HandoverPackage) -> list[ApprovalTicket]:
    tickets = []
    for relative in package.ticket_files:
        ticket = ApprovalTicket.from_dict(read_json(package.ticket_path(relative)))
        if ticket.status != "approved":
            raise PackageLoadError(
                f"ticket '{ticket.ticket_id}' status is '{ticket.status}'; "
                "only approved tickets authorize transfer"
            )
        tickets.append(ticket)
    return tickets


def load_countersigns(package: HandoverPackage) -> list[Countersign]:
    return [
        Countersign.from_dict(read_json(package.countersign_path(relative)))
        for relative in package.countersign_files
    ]
