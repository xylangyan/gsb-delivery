"""Large-roll accounting without status actions in every segment.

For long windows where status actions are sparse, bytes are accounted by
byte-number ranges (or equal-step time intervals). The carrier level of a
quiet stretch is adjudicated with the collector's last actually sampled
carrier value (hold-last), anchored by the nearest bridge read that the
complete notification log makes compatible.

``build_roll_evidence`` returns, for one designated byte, a clock/carrier
evidence sheet whose witness pin process is checked against *every* status
notification of the whole window.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional, Sequence

from .model import (
    LABEL_IN_CARRIER,
    LABEL_NO_CARRIER,
    LABEL_PENDING,
    Window,
    ByteRecord,
)
from .process import AuditResult, check_witness, classify_window


@dataclass(frozen=True)
class Segment:
    segment_id: str
    byte_start: int
    byte_end: int
    t_start: float
    t_end: float
    level: int
    label: str
    anchor_read_orders: tuple[int, ...]
    accounting: str


@dataclass(frozen=True)
class NotificationCompatibility:
    order: int
    slot: Optional[int]
    t: float
    mask: int
    trigger: Optional[str]
    recorded_byte: Optional[int]
    simulated_byte: Optional[int]
    ok: bool


@dataclass(frozen=True)
class ByteEvidence:
    window_id: str
    byte_id: str
    byte_index: Optional[int]
    clock_t: float
    step_seconds: float
    slot: Optional[int]
    ledger_label: str
    evidential_label: str
    witness_level: int
    basis: str
    segment: Segment
    anchor_read_orders: tuple[int, ...]
    compatibility: tuple[NotificationCompatibility, ...]
    witness_slot_levels: dict[int, int]
    all_notifications_compatible: bool
    range_accounting_text: str


def build_slot_witness(window: Window, audit: AuditResult) -> dict[int, int]:
    """Construct the hold-last step witness over the byte grid.

    Read slots take the solver's feasible witness levels; every grid slot
    before the first read and between reads holds the last anchored level,
    starting from the window origin CD state.
    """
    if audit.witness is None:
        return {}
    read_slot_levels: dict[int, int] = {}
    for index, read in enumerate(window.reads):
        if read.slot is not None:
            read_slot_levels[read.slot] = audit.witness[index]

    byte_slots = [record.slot for record in window.bytes_ if record.slot is not None]
    max_slot = max(byte_slots, default=max(read_slot_levels, default=0))
    levels: dict[int, int] = {}
    current = window.origin_cd
    read_slots = sorted(read_slot_levels)
    read_cursor = 0
    for slot in range(max_slot + 1):
        while read_cursor < len(read_slots) and read_slots[read_cursor] <= slot:
            current = read_slot_levels[read_slots[read_cursor]]
            read_cursor += 1
        levels[slot] = current
    return levels


def segment_accounting(
    window: Window,
    slot_levels: dict[int, int],
) -> tuple[Segment, ...]:
    """Group consecutive byte-number positions sharing one hold-last level."""
    ordered_bytes = sorted(
        (record for record in window.bytes_ if record.slot is not None),
        key=lambda record: record.slot,
    )
    if not ordered_bytes:
        return ()
    segments: list[Segment] = []
    start_index = 0
    for position in range(1, len(ordered_bytes) + 1):
        previous = ordered_bytes[position - 1]
        previous_level = slot_levels.get(previous.slot, window.origin_cd)
        boundary = position == len(ordered_bytes)
        if not boundary:
            current = ordered_bytes[position]
            current_level = slot_levels.get(current.slot, window.origin_cd)
            if current_level == previous_level:
                continue
        end_record = ordered_bytes[position - 1]
        start_record = ordered_bytes[start_index]
        level = slot_levels.get(start_record.slot, window.origin_cd)
        covering = tuple(
            read.order
            for read in window.reads
            if read.slot is not None and start_record.slot <= read.slot <= end_record.slot
        )
        label = LABEL_IN_CARRIER if level == 1 else LABEL_NO_CARRIER
        segments.append(
            Segment(
                segment_id=f"SEG-{len(segments) + 1:02d}",
                byte_start=start_index,
                byte_end=position - 1,
                t_start=start_record.t,
                t_end=end_record.t,
                level=level,
                label=label,
                anchor_read_orders=covering,
                accounting=(
                    f"byte-number range {start_record.byte_id}..{end_record.byte_id} "
                    f"(slots {start_record.slot}..{end_record.slot}); "
                    f"equal-step interval [{start_record.t:.3f}, {end_record.t:.3f}] "
                    f"x{window.step_seconds:g}s; hold-last carrier CD={level}"
                ),
            )
        )
        start_index = position
    return tuple(segments)


def _find_byte(window: Window, byte_id: Optional[str]) -> ByteRecord:
    wanted = byte_id or window.designated_byte
    if wanted is None:
        raise ValueError("no byte id given and window has no designated_byte")
    for record in window.bytes_:
        if record.byte_id == wanted:
            return record
    raise KeyError(f"byte {wanted!r} not found in window {window.case_id}")


def build_roll_evidence(
    window: Window,
    byte_id: Optional[str] = None,
    audit: Optional[AuditResult] = None,
) -> ByteEvidence:
    """Produce the full clock/carrier evidence sheet for one byte."""
    audit = audit or classify_window(window)
    target = _find_byte(window, byte_id)
    if target.slot is None:
        raise ValueError(f"byte {target.byte_id} has no equidistant slot position")

    slot_levels = build_slot_witness(window, audit)
    witness_level = slot_levels.get(target.slot, window.origin_cd)
    segments = segment_accounting(window, slot_levels)
    segment = next(
        (
            segment
            for segment in segments
            if segment.byte_start
            <= sum(1 for record in window.bytes_ if record.slot is not None and record.slot < target.slot)
            <= segment.byte_end
            or (
                segment.t_start <= target.t <= segment.t_end
            )
        ),
        segments[-1] if segments else None,
    )
    if segment is None:
        raise ValueError("could not build segment accounting")

    check = check_witness(window, audit.witness or {})
    compatibility: list[NotificationCompatibility] = []
    for trace in check.traces:
        read = trace.read
        simulated = trace.prediction.payload if trace.prediction.emitted else None
        ok = (read.recorded_byte == simulated) and (
            read.recorded_byte is None or trace.prediction.emitted
        )
        compatibility.append(
            NotificationCompatibility(
                order=read.order,
                slot=read.slot,
                t=read.t,
                mask=read.mask,
                trigger=read.trigger,
                recorded_byte=read.recorded_byte,
                simulated_byte=simulated,
                ok=ok,
            )
        )
    all_ok = all(item.ok for item in compatibility) and check.ok

    direct_read = next(
        (read for read in window.reads if read.slot == target.slot),
        None,
    )
    anchor_orders = segment.anchor_read_orders
    if direct_read is not None and direct_read.recorded_byte is not None:
        evidential_label = (
            LABEL_IN_CARRIER if witness_level == 1 else LABEL_NO_CARRIER
        )
        basis = (
            f"byte {target.byte_id} sits at slot {target.slot} (t={target.t:g}s), "
            f"which is itself a bridge read with status 0x{direct_read.recorded_byte:02x} "
            f"under mask 0x{direct_read.mask:02x}; witness CD={witness_level}"
        )
    else:
        nearest = [read for read in window.reads if read.slot is not None and read.slot <= target.slot]
        anchor = max(nearest, key=lambda read: read.slot or -1, default=None)
        evidential_label = segment.label
        if anchor is not None:
            basis = (
                f"no status action at byte {target.byte_id}'s slot {target.slot}; "
                f"hold-last from bridge read order={anchor.order} slot={anchor.slot} "
                f"(status="
                f"{('0x%02x' % anchor.recorded_byte) if anchor.recorded_byte is not None else 'silent'}"
                f", mask=0x{anchor.mask:02x}); witness CD={witness_level}; "
                "the witness satisfies every window notification"
            )
        else:
            basis = (
                f"no preceding bridge read; window origin CD={window.origin_cd} "
                f"governs by hold-last; witness CD={witness_level}"
            )

    byte_index = next(
        (index for index, record in enumerate(sorted(window.bytes_, key=lambda r: r.slot or 0))
         if record.byte_id == target.byte_id),
        None,
    )
    range_text = (
        f"{target.byte_id} at byte ordinal #{byte_index}, clock t={target.t:g}s "
        f"= slot {target.slot} x step {window.step_seconds:g}s; "
        f"segment {segment.segment_id}: {segment.accounting}"
    )
    return ByteEvidence(
        window_id=window.case_id,
        byte_id=target.byte_id,
        byte_index=byte_index,
        clock_t=target.t,
        step_seconds=window.step_seconds,
        slot=target.slot,
        ledger_label=segment.label,
        evidential_label=evidential_label,
        witness_level=witness_level,
        basis=basis,
        segment=segment,
        anchor_read_orders=anchor_orders,
        compatibility=tuple(compatibility),
        witness_slot_levels=dict(slot_levels),
        all_notifications_compatible=all_ok,
        range_accounting_text=range_text,
    )
