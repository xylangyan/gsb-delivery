"""Record model for an archived RFC2217 carrier-audit window.

A case file is a JSON document whose ``timeline`` is the meter sheet (抄表):
ordered entries describing mask changes, collector samples, bridge pin-read
slots, recorded bridge status bytes and independent instrument readings.

The vocabulary mirrors the real RFC2217 objects in :mod:`serial.rfc2217`:

* a ``pin_read`` is one call of the native bridge's
  ``PortManager.check_modem_lines`` at a recorded time slot;
* its ``message.byte`` is the payload of a ``SERVER_NOTIFY_MODEMSTATE``
  subnegotiation (the status byte kept in the warehouse);
* ``mask`` is the ``SET_MODEMSTATE_MASK`` value in effect for that read;
* entries sharing ``sample_id`` are one physical sample instance and must
  be adjudicated with one pin level.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional


CARRIER_HIGH = 1
CARRIER_LOW = 0

LABEL_IN_CARRIER = "in_carrier"
LABEL_NO_CARRIER = "no_carrier"
LABEL_PENDING = "pending_supplement"


class CaseError(ValueError):
    """Raised when a case document is incomplete or internally inconsistent."""


@dataclass(frozen=True)
class PinRead:
    """One bridge pin-read slot with the status byte it emitted."""

    order: int
    t: float
    mask: int
    level_hint: Optional[int] = None
    slot: Optional[int] = None
    forced: bool = False
    trigger: Optional[str] = None
    recorded_byte: Optional[int] = None
    sample_id: Optional[str] = None
    byte_ids: tuple[str, ...] = ()
    note: str = ""

    @property
    def has_message(self) -> bool:
        return self.recorded_byte is not None


@dataclass(frozen=True)
class FixedObservation:
    """An external level observation attached to a sample or slot."""

    order: int
    t: float
    cd: int
    target_sample: Optional[str] = None
    target_slot: Optional[int] = None
    instrument: str = ""
    note: str = ""


@dataclass(frozen=True)
class MaskEpoch:
    order: int
    t: float
    mask: int
    note: str = ""


@dataclass(frozen=True)
class ByteRecord:
    byte_id: str
    t: float
    slot: Optional[int]
    sample_id: Optional[str]
    data_hex: Optional[str] = None


@dataclass(frozen=True)
class Window:
    """A single collected connection window."""

    case_id: str
    title: str
    origin_cd: int
    step_seconds: float
    reads: tuple[PinRead, ...]
    bytes_: tuple[ByteRecord, ...]
    observations: tuple[FixedObservation, ...]
    masks: tuple[MaskEpoch, ...]
    status_log_complete: bool = True
    head_id: str = "H-default"
    designated_byte: Optional[str] = None
    note: str = ""

    def read_by_sample(self, sample_id: str) -> Optional[PinRead]:
        for read in self.reads:
            if read.sample_id == sample_id:
                return read
        return None

    def fixed_level_for_read(self, read: PinRead) -> Optional[int]:
        """Return an external observation pinning this read's level."""
        for obs in self.observations:
            if obs.target_sample and read.sample_id == obs.target_sample:
                return obs.cd
            if obs.target_slot is not None and read.slot == obs.target_slot:
                return obs.cd
        return None


@dataclass(frozen=True)
class Gate:
    """One adjudication checkpoint (关卡) of an acquisition head."""

    gate_id: str
    byte_id: str
    byte_position: int
    observed_cd: int
    note: str = ""


@dataclass(frozen=True)
class CorrectionSpec:
    """A byte-to-status stopwatch correction with listed candidate offsets."""

    case_id: str
    head_id: str
    step_seconds: float
    candidates: tuple[int, ...]
    old_offset: int
    gates: tuple[Gate, ...]
    window: Window
    note: str = ""


@dataclass
class CaseBundle:
    small_cases: dict[str, Window] = field(default_factory=dict)
    correction: Optional[CorrectionSpec] = None
    roll: Optional[Window] = None


def _as_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise CaseError(f"{name} must be an integer, got boolean")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip():
        return int(value, 0) if value.strip().lower().startswith("0x") else int(value)
    raise CaseError(f"{name} must be an integer, got {value!r}")


def _as_float(value: Any, name: str, default: float = 1.0) -> float:
    if value is None:
        return default
    return float(value)


def _parse_window(doc: dict[str, Any]) -> Window:
    case_id = str(doc.get("case_id") or doc.get("id") or "unnamed")
    title = str(doc.get("title", case_id))
    origin = doc.get("origin", {}) or {}
    origin_cd = _as_int(origin.get("cd", doc.get("origin_cd", 0)), "origin.cd")
    if origin_cd not in (0, 1):
        raise CaseError(f"{case_id}: origin.cd must be 0 or 1")
    step = _as_float(doc.get("step_seconds"), "step_seconds", 1.0)

    reads: list[PinRead] = []
    bytes_map: dict[str, ByteRecord] = {}
    observations: list[FixedObservation] = []
    masks: list[MaskEpoch] = []
    order_counter = 0

    for entry in doc.get("timeline", []):
        order_counter += 1
        order = _as_int(entry.get("order", order_counter), "timeline.order")
        kind = entry.get("type")
        t = _as_float(entry.get("t"), f"{case_id}:{kind}.t", float(order))
        if kind == "mask_change":
            masks.append(
                MaskEpoch(
                    order=order,
                    t=t,
                    mask=_as_int(entry.get("mask", 0), "mask_change.mask"),
                    note=str(entry.get("note", "")),
                )
            )
        elif kind in ("pin_read", "forced_read", "status_read"):
            message = entry.get("message") or {}
            recorded = entry.get("status_byte", message.get("byte"))
            recorded_byte = None if recorded is None else _as_int(recorded, "status_byte")
            byte_ids = tuple(str(b) for b in entry.get("byte_ids", ()))
            if entry.get("byte_id"):
                byte_ids = (str(entry["byte_id"]),) + byte_ids
            for byte_id in byte_ids:
                slot = entry.get("slot")
                bytes_map[byte_id] = ByteRecord(
                    byte_id=byte_id,
                    t=t,
                    slot=None if slot is None else _as_int(slot, "byte.slot"),
                    sample_id=entry.get("sample_id"),
                    data_hex=entry.get("data_hex"),
                )
            reads.append(
                PinRead(
                    order=order,
                    t=t,
                    mask=_as_int(entry.get("mask", 0), "pin_read.mask"),
                    level_hint=(
                        None
                        if entry.get("cd") is None
                        else _as_int(entry["cd"], "pin_read.cd")
                    ),
                    slot=None if entry.get("slot") is None else _as_int(entry["slot"], "pin_read.slot"),
                    forced=bool(entry.get("forced", kind == "forced_read")),
                    trigger=entry.get("trigger") or message.get("trigger"),
                    recorded_byte=recorded_byte,
                    sample_id=entry.get("sample_id"),
                    byte_ids=byte_ids,
                    note=str(entry.get("note", "")),
                )
            )
        elif kind == "sample":
            byte_id = entry.get("byte")
            sample_id = entry.get("sample_id")
            slot = entry.get("slot")
            if byte_id:
                bytes_map[str(byte_id)] = ByteRecord(
                    byte_id=str(byte_id),
                    t=t,
                    slot=None if slot is None else _as_int(slot, "sample.slot"),
                    sample_id=sample_id,
                    data_hex=entry.get("data_hex"),
                )
            if entry.get("read_slot", False):
                reads.append(
                    PinRead(
                        order=order,
                        t=t,
                        mask=_as_int(entry.get("mask", 0), "sample.mask"),
                        level_hint=(
                            None
                            if entry.get("cd") is None
                            else _as_int(entry["cd"], "sample.cd")
                        ),
                        slot=None if slot is None else _as_int(slot, "sample.slot"),
                        forced=bool(entry.get("forced", False)),
                        trigger=entry.get("trigger"),
                        recorded_byte=(
                            None
                            if entry.get("status_byte") is None
                            else _as_int(entry["status_byte"], "sample.status_byte")
                        ),
                        sample_id=sample_id,
                        byte_ids=(str(byte_id),) if byte_id else (),
                        note=str(entry.get("note", "")),
                    )
                )
        elif kind == "status":
            recorded = entry.get("byte")
            if recorded is None:
                continue
            reads.append(
                PinRead(
                    order=order,
                    t=t,
                    mask=_as_int(entry.get("mask", 0), "status.mask"),
                    slot=None if entry.get("slot") is None else _as_int(entry["slot"], "status.slot"),
                    forced=bool(entry.get("trigger") == "forced"),
                    trigger=str(entry.get("trigger", "notify")),
                    recorded_byte=_as_int(recorded, "status.byte"),
                    sample_id=entry.get("sample_id"),
                    note=str(entry.get("note", "")),
                )
            )
        elif kind in ("independent_reading", "meter_reading", "observation"):
            observations.append(
                FixedObservation(
                    order=order,
                    t=t,
                    cd=_as_int(entry.get("cd", entry.get("level")), "observation.cd"),
                    target_sample=entry.get("target_sample", entry.get("sample_id")),
                    target_slot=(
                        None
                        if entry.get("target_slot", entry.get("slot")) is None
                        else _as_int(entry.get("target_slot", entry.get("slot")), "observation.slot")
                    ),
                    instrument=str(entry.get("instrument", "")),
                    note=str(entry.get("note", "")),
                )
            )
        elif kind == "forced_query":
            reads.append(
                PinRead(
                    order=order,
                    t=t,
                    mask=_as_int(entry.get("mask", 0), "forced_query.mask"),
                    slot=None if entry.get("slot") is None else _as_int(entry["slot"], "forced_query.slot"),
                    forced=True,
                    trigger="forced",
                    recorded_byte=(
                        None
                        if entry.get("reply_byte") is None
                        else _as_int(entry["reply_byte"], "forced_query.reply_byte")
                    ),
                    sample_id=entry.get("sample_id"),
                    note=str(entry.get("note", "")),
                )
            )
        else:
            raise CaseError(f"{case_id}: unknown timeline entry type {kind!r}")

    reads.sort(key=lambda read: read.order)
    byte_records = list(bytes_map.values())
    for entry in doc.get("bytes", []):
        byte_id = str(entry["byte_id"])
        slot = entry.get("slot")
        byte_records.append(
            ByteRecord(
                byte_id=byte_id,
                t=_as_float(entry.get("t"), f"bytes.{byte_id}.t"),
                slot=None if slot is None else _as_int(slot, f"bytes.{byte_id}.slot"),
                sample_id=entry.get("sample_id"),
                data_hex=entry.get("data_hex"),
            )
        )
    byte_records.sort(key=lambda record: (record.slot is None, record.slot if record.slot is not None else record.t))
    return Window(
        case_id=case_id,
        title=title,
        origin_cd=origin_cd,
        step_seconds=step,
        reads=tuple(reads),
        bytes_=tuple(byte_records),
        observations=tuple(observations),
        masks=tuple(masks),
        status_log_complete=bool(doc.get("status_log_complete", True)),
        head_id=str(doc.get("head_id", "H-default")),
        designated_byte=doc.get("designated_byte"),
        note=str(doc.get("note", "")),
    )


def load_window(path: str | Path) -> Window:
    """Load a single window case JSON file."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return _parse_window(data)


def load_correction(path: str | Path) -> CorrectionSpec:
    """Load a standalone correction case JSON file."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return _parse_correction(data)


def _parse_correction(doc: dict[str, Any]) -> CorrectionSpec:
    window_doc = doc.get("window")
    if window_doc is None:
        raise CaseError("correction case missing 'window'")
    window = _parse_window(window_doc)
    candidates = tuple(_as_int(v, "candidates") for v in doc.get("candidates", []))
    if not candidates:
        raise CaseError("correction case must list adjacent equidistant candidate offsets")
    gates = tuple(
        Gate(
            gate_id=str(g["gate_id"]),
            byte_id=str(g["byte_id"]),
            byte_position=_as_int(g["byte_position"], "gate.byte_position"),
            observed_cd=_as_int(g["observed_cd"], "gate.observed_cd"),
            note=str(g.get("note", "")),
        )
        for g in doc.get("gates", [])
    )
    if not gates:
        raise CaseError("correction case must list gates")
    return CorrectionSpec(
        case_id=str(doc.get("case_id", "correction")),
        head_id=str(doc.get("head_id", window.head_id)),
        step_seconds=_as_float(doc.get("step_seconds"), "step_seconds", window.step_seconds),
        candidates=candidates,
        old_offset=_as_int(doc.get("old_offset", candidates[0]), "old_offset"),
        gates=gates,
        window=window,
        note=str(doc.get("note", "")),
    )


def load_bundle(path: str | Path) -> CaseBundle:
    """Load a bundle containing ``small_cases``, ``correction`` and/or ``roll``."""
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    bundle = CaseBundle()
    for case in doc.get("small_cases", []):
        window = _parse_window(case)
        bundle.small_cases[window.case_id] = window
    if "correction" in doc:
        bundle.correction = _parse_correction(doc["correction"])
    if "roll" in doc:
        bundle.roll = _parse_window(doc["roll"])
    return bundle


def window_to_dict(window: Window) -> dict[str, Any]:
    """Serialize a parsed window back to a plain JSON-friendly dict."""
    return {
        "case_id": window.case_id,
        "title": window.title,
        "origin": {"cd": window.origin_cd},
        "step_seconds": window.step_seconds,
        "head_id": window.head_id,
        "designated_byte": window.designated_byte,
        "status_log_complete": window.status_log_complete,
        "timeline": [
            {
                "order": read.order,
                "type": "pin_read",
                "t": read.t,
                "slot": read.slot,
                "mask": read.mask,
                "forced": read.forced,
                "trigger": read.trigger,
                "status_byte": read.recorded_byte,
                "sample_id": read.sample_id,
                "byte_ids": list(read.byte_ids),
                "note": read.note,
            }
            for read in window.reads
        ],
    }
