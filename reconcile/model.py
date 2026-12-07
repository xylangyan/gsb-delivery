"""Plain-data domain model for shift reconciliation.

Everything that is archived or persisted is made only of ordinary mappings,
ordinary scalars and timezone-aware ISO dates (or BSON UTC datetimes read by
the vendored ``bson`` library).  No custom class is ever required to restore
an archive: :meth:`CaseBundle.from_plain` accepts the JSON/JSONL shape and
:meth:`CaseBundle.to_plain` emits one.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

from .timebase import DEFAULT_BASE_ISO, parse_iso

POINT_REF_SEP = "/"

ATTRIBUTION = "attribution"
RECEIPT_INTERVAL = "receipt_interval"
POINT_INTERVAL = "point_interval"
TICKET_KINDS = (ATTRIBUTION, RECEIPT_INTERVAL, POINT_INTERVAL)

KIND_ALIASES = {
    "attribution": ATTRIBUTION,
    "assign": ATTRIBUTION,
    "归属": ATTRIBUTION,
    "指定归属": ATTRIBUTION,
    "receipt_interval": RECEIPT_INTERVAL,
    "receipt-gap": RECEIPT_INTERVAL,
    "收件间距": RECEIPT_INTERVAL,
    "收件间距票": RECEIPT_INTERVAL,
    "point_interval": POINT_INTERVAL,
    "point-gap": POINT_INTERVAL,
    "测点间距": POINT_INTERVAL,
    "测点间距票": POINT_INTERVAL,
}


def point_ref(device_id: str, point_id: str) -> str:
    return f"{device_id}{POINT_REF_SEP}{point_id}"


def parse_point_ref(ref: str) -> tuple[str, str]:
    if not isinstance(ref, str) or POINT_REF_SEP not in ref:
        raise ValueError(f"point reference must look like 'device/point', got {ref!r}")
    device_id, point_id = ref.split(POINT_REF_SEP, 1)
    if not device_id or not point_id:
        raise ValueError(f"empty device or point in reference {ref!r}")
    return device_id, point_id


def normalize_kind(kind: str) -> str:
    key = str(kind).strip().lower()
    if key in KIND_ALIASES:
        return KIND_ALIASES[key]
    if kind in TICKET_KINDS:
        return kind
    raise ValueError(f"unknown evidence kind {kind!r}; expected one of {TICKET_KINDS}")


@dataclass(frozen=True)
class Receipt:
    """One old archived receipt, in original signing/receipt order."""

    rid: str
    order: int
    bson_ms: int
    business_key: str = ""
    shift_id: str = ""
    archived_at_iso: str | None = None
    source: str = ""

    @property
    def ordinal(self) -> int:
        """1-based position among receipts (the narrative 第一收件...)."""
        return self.order + 1

    def to_plain(self) -> dict[str, Any]:
        return {
            "rid": self.rid,
            "order": self.order,
            "bson_ms": self.bson_ms,
            "business_key": self.business_key,
            "shift_id": self.shift_id,
            "archived_at_iso": self.archived_at_iso,
            "source": self.source,
        }

    @classmethod
    def from_plain(cls, obj: dict[str, Any], business_key: str = "",
                  shift_id: str = "") -> "Receipt":
        if "bson_ms" in obj and obj["bson_ms"] is not None:
            bson_ms = int(obj["bson_ms"])
            archived_iso = obj.get("archived_at_iso")
        elif obj.get("archived_at"):
            dt = parse_iso(str(obj["archived_at"]))
            from .timebase import bson_utc_ms
            bson_ms = bson_utc_ms(dt)
            archived_iso = dt.isoformat()
        elif obj.get("archived_at_iso"):
            dt = parse_iso(obj["archived_at_iso"])
            from .timebase import bson_utc_ms
            bson_ms = bson_utc_ms(dt)
            archived_iso = dt.isoformat()
        else:
            raise ValueError(f"receipt {obj.get('rid')!r} needs bson_ms or an archived date")
        return cls(
            rid=str(obj["rid"]),
            order=int(obj.get("order", 0)),
            bson_ms=bson_ms,
            business_key=str(obj.get("business_key", business_key)),
            shift_id=str(obj.get("shift_id", shift_id)),
            archived_at_iso=archived_iso,
            source=str(obj.get("source", "")),
        )


@dataclass(frozen=True)
class Point:
    """One raw microsecond measurement on a device sheet, in sheet order."""

    pid: str
    raw_us: int
    seq: int
    label: str | None = None

    def ref(self, device_id: str) -> str:
        return point_ref(device_id, self.pid)

    def to_plain(self) -> dict[str, Any]:
        return {"pid": self.pid, "raw_us": int(self.raw_us), "seq": self.seq,
                "label": self.label}

    @classmethod
    def from_plain(cls, obj: dict[str, Any]) -> "Point":
        return cls(
            pid=str(obj["pid"]),
            raw_us=int(obj["raw_us"]),
            seq=int(obj.get("seq", 0)),
            label=obj.get("label"),
        )


@dataclass(frozen=True)
class Device:
    """A device's microsecond sheet plus the shift-approved calibration offsets."""

    did: str
    label: str
    points: tuple[Point, ...]
    permits: tuple[int, ...]

    def point(self, pid: str) -> Point:
        for point in self.points:
            if point.pid == pid:
                return point
        raise KeyError(f"device {self.did!r} has no point {pid!r}")

    def point_refs(self) -> tuple[str, ...]:
        return tuple(point.ref(self.did) for point in self.points)

    def to_plain(self) -> dict[str, Any]:
        return {
            "did": self.did,
            "label": self.label,
            "permits": [int(offset) for offset in self.permits],
            "points": [point.to_plain() for point in self.points],
        }

    @classmethod
    def from_plain(cls, obj: dict[str, Any]) -> "Device":
        points = tuple(Point.from_plain(p) for p in obj.get("points", []))
        permits = tuple(int(v) for v in obj.get("permits", [0]))
        if not permits:
            raise ValueError(f"device {obj.get('did')!r} has no approved calibration permit")
        return cls(did=str(obj["did"]), label=str(obj.get("label", obj["did"])),
                   points=points, permits=permits)


@dataclass(frozen=True)
class CaseBundle:
    """One independently reconcilable (business key, shift) bundle."""

    business_key: str
    shift_id: str
    receipts: tuple[Receipt, ...]
    devices: tuple[Device, ...]
    base_iso: str = DEFAULT_BASE_ISO
    source: str = ""

    def __post_init__(self) -> None:
        rids = [r.rid for r in self.receipts]
        if len(set(rids)) != len(rids):
            raise ValueError("receipt ids must be unique within a bundle")
        for device in self.devices:
            pids = [p.pid for p in device.points]
            if len(set(pids)) != len(pids):
                raise ValueError(f"point ids must be unique within device {device.did}")
        receipt_count = len(self.receipts)
        point_count = sum(len(d.points) for d in self.devices)
        if receipt_count != point_count:
            raise ValueError(
                f"bundle {self.business_key}/{self.shift_id} has {receipt_count} receipts "
                f"but {point_count} points; every point must occupy exactly one receipt")

    @property
    def ordered_receipts(self) -> tuple[Receipt, ...]:
        return tuple(sorted(self.receipts, key=lambda r: r.order))

    def receipt(self, rid: str) -> Receipt:
        for receipt in self.receipts:
            if receipt.rid == rid:
                return receipt
        raise KeyError(f"receipt {rid!r} not in bundle {self.business_key}/{self.shift_id}")

    def device(self, did: str) -> Device:
        for device in self.devices:
            if device.did == did:
                return device
        raise KeyError(f"device {did!r} not in bundle {self.business_key}/{self.shift_id}")

    def resolve_point(self, ref: str) -> tuple[Device, Point]:
        did, pid = parse_point_ref(ref)
        return self.device(did), self.device(did).point(pid)

    def display_point(self, ref: str) -> str:
        device, point = self.resolve_point(ref)
        label = point.label or point.pid
        return f"{device.label}·{label}µs"

    def to_plain(self) -> dict[str, Any]:
        return {
            "format": "gsb-reconcile-case/1",
            "business_key": self.business_key,
            "shift_id": self.shift_id,
            "base_iso": self.base_iso,
            "source": self.source,
            "receipts": [r.to_plain() for r in self.ordered_receipts],
            "devices": [d.to_plain() for d in self.devices],
        }

    @classmethod
    def from_plain(cls, obj: dict[str, Any], source: str = "") -> "CaseBundle":
        business_key = str(obj["business_key"])
        shift_id = str(obj["shift_id"])
        receipts = tuple(
            Receipt.from_plain(r, business_key=business_key, shift_id=shift_id)
            for r in obj.get("receipts", [])
        )
        devices = tuple(Device.from_plain(d) for d in obj.get("devices", []))
        return cls(
            business_key=business_key,
            shift_id=shift_id,
            receipts=receipts,
            devices=devices,
            base_iso=str(obj.get("base_iso", DEFAULT_BASE_ISO)),
            source=str(obj.get("source", source)),
        )


@dataclass(frozen=True)
class Ticket:
    """One supplementary evidence ticket.

    Directed intervals are always ``t(to) - t(frm) == delta_us`` measured in
    microseconds on the corrected UTC timeline of a single explanation.
    """

    tid: str
    kind: str
    receipt: str | None = None
    point: str | None = None
    frm: str | None = None
    to: str | None = None
    delta_us: int | None = None
    note: str = ""

    @property
    def is_attribution(self) -> bool:
        return self.kind == ATTRIBUTION

    def to_plain(self) -> dict[str, Any]:
        return {
            "tid": self.tid,
            "kind": self.kind,
            "receipt": self.receipt,
            "point": self.point,
            "frm": self.frm,
            "to": self.to,
            "delta_us": self.delta_us,
            "note": self.note,
        }

    @classmethod
    def from_plain(cls, obj: dict[str, Any], index: int = 0) -> "Ticket":
        kind = normalize_kind(obj["kind"])
        tid = str(obj.get("tid") or f"E{index + 1:02d}")
        common = {"tid": tid, "kind": kind, "note": str(obj.get("note", ""))}
        if kind == ATTRIBUTION:
            receipt = obj.get("receipt") or obj.get("receipt_id") or obj.get("rid")
            point = obj.get("point") or obj.get("point_ref")
            if receipt is None or point is None:
                raise ValueError(f"attribution ticket {tid} needs 'receipt' and 'point'")
            return cls(receipt=str(receipt), point=str(point), **common)
        frm = obj.get("frm") or obj.get("from") or obj.get("a")
        to = obj.get("to") or obj.get("b")
        delta = obj.get("delta_us", obj.get("delta", obj.get("distance_us")))
        if frm is None or to is None or delta is None:
            raise ValueError(f"interval ticket {tid} needs 'frm', 'to' and 'delta_us'")
        return cls(frm=str(frm), to=str(to), delta_us=int(delta), **common)


def tickets_from_plain(value: Iterable[dict[str, Any]]) -> tuple[Ticket, ...]:
    return tuple(Ticket.from_plain(item, index=i) for i, item in enumerate(value))
