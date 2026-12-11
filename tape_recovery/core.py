"""Constraint solving and FIX wire verification for the sealed tape case.

The domain rules implemented here are exactly the rules carried by the
delivered case statement:

* seals give the true boundaries of the two original FIX messages and the
  retained original ``9=`` body length and ``10=`` checksum stay authoritative;
* every gap has an original position and a list of usable fragments;
* byte-identical fragments still carry independent occurrence numbers
  (``A1`` and ``A2`` both carry byte ``A``);
* one occurrence may fill at most one gap in the whole tape volume;
* sign slips are hard permits: a slot may only use a licensed occurrence;
* the literal ``10=123`` inside tag 96 (RawData) is payload, never the tail.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from simplefix import FixParser

SOH = b"\x01"
CHECKSUM_RE = re.compile(rb"10=(\d{3})" + re.escape(SOH) + rb"$")

CANONICAL_CASE_PATH = Path(__file__).resolve().parent / "scenario_case.json"


@dataclass(frozen=True)
class Piece:
    """A physical fragment occurrence.

    ``occurrence_id`` is the independent occurrence number (for example
    ``A1``).  ``content`` is the opaque byte carried by the fragment; two
    pieces may share identical content while having different ids.
    """

    occurrence_id: str
    content: bytes
    label: str | None = None
    note: str = ""


@dataclass(frozen=True)
class Slot:
    """One one-byte (or multi-byte) gap inside a message."""

    key: str
    message_id: str
    slot_id: str
    license: frozenset[str]
    required_content: bytes | None = None
    position: int | None = None


@dataclass(frozen=True)
class MessageSpec:
    message_id: str
    name: str
    pool_grants: frozenset[str]
    content_multiset: tuple[bytes, ...] | None = None


@dataclass
class Case:
    case_id: str
    pieces: dict[str, Piece]
    messages: dict[str, MessageSpec]
    slots: list[Slot]
    supplements: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)

    def slot(self, key: str) -> Slot:
        for candidate in self.slots:
            if candidate.key == key:
                return candidate
        raise KeyError(key)


def _decode_content(entry: dict[str, Any], labels: dict[str, bytes]) -> bytes:
    if entry.get("content_hex"):
        return bytes.fromhex(entry["content_hex"])
    label = entry.get("label")
    if label is not None:
        return labels[label]
    raise ValueError(f"piece {entry.get('occurrence_id')} has no content")


def build_case(data: dict[str, Any], variant: str | None = None) -> Case:
    """Build a :class:`Case` from the declarative JSON description.

    ``variant`` selects a supplementary sign slip whose slot licenses override
    the initial permits (for example ``rear_b1_confirmed`` or
    ``rear_a1_only``).  ``None`` keeps the initial slip.
    """

    label_bytes: dict[str, bytes] = {}
    for piece_entry in data.get("pieces", []):
        label = piece_entry.get("label")
        if label is not None and label not in label_bytes:
            if piece_entry.get("content_hex"):
                label_bytes[label] = bytes.fromhex(piece_entry["content_hex"])
            else:
                label_bytes[label] = label.encode("ascii")

    pieces: dict[str, Piece] = {}
    for piece_entry in data.get("pieces", []):
        occurrence_id = piece_entry["occurrence_id"]
        pieces[occurrence_id] = Piece(
            occurrence_id=occurrence_id,
            content=_decode_content(piece_entry, label_bytes),
            label=piece_entry.get("label"),
            note=piece_entry.get("note", ""),
        )

    messages: dict[str, MessageSpec] = {}
    for message_entry in data.get("messages", []):
        multiset_labels = message_entry.get("content_multiset_labels")
        content_multiset = (
            tuple(label_bytes[label] for label in multiset_labels)
            if multiset_labels
            else None
        )
        messages[message_entry["message_id"]] = MessageSpec(
            message_id=message_entry["message_id"],
            name=message_entry.get("name", message_entry["message_id"]),
            pool_grants=frozenset(message_entry.get("pool_grants", [])),
            content_multiset=content_multiset,
        )

    overrides: dict[str, frozenset[str]] = {}
    supplements = data.get("supplements", {})
    if variant is not None:
        variant_entry = supplements.get(variant)
        if variant_entry is None:
            raise KeyError(f"unknown supplement variant: {variant}")
        for slot_key, licensed in variant_entry.get("slot_license_overrides", {}).items():
            overrides[slot_key] = frozenset(licensed)

    slots: list[Slot] = []
    for message_entry in data.get("messages", []):
        message_id = message_entry["message_id"]
        pool = messages[message_id].pool_grants
        for slot_entry in message_entry.get("slots", []):
            slot_id = slot_entry["slot_id"]
            key = f"{message_id}:{slot_id}"
            if key in overrides:
                license_ = overrides[key]
            elif slot_entry.get("license") is not None:
                license_ = frozenset(slot_entry["license"])
            else:
                license_ = pool
            required = None
            required_label = slot_entry.get("required_label")
            if required_label is not None:
                required = label_bytes[required_label]
            slots.append(
                Slot(
                    key=key,
                    message_id=message_id,
                    slot_id=slot_id,
                    license=license_,
                    required_content=required,
                    position=slot_entry.get("position"),
                )
            )

    return Case(
        case_id=data.get("case_id", ""),
        pieces=pieces,
        messages=messages,
        slots=slots,
        supplements=supplements,
        raw=data,
    )


def load_case(path: str | Path = CANONICAL_CASE_PATH, variant: str | None = None) -> Case:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return build_case(data, variant=variant)


def solve_assignments(case: Case) -> list[dict[str, str]]:
    """Enumerate every globally consistent slot -> occurrence assignment.

    The search enforces, for every solution:

    * the sign-slip license of each slot;
    * the known original byte of a slot when the manifest fixes it;
    * the per-message end-byte multiset constraint (the A/B ordering that
      the recovery form leaves open);
    * the once-per-occurrence rule across the whole volume.
    """

    solutions: list[dict[str, str]] = []
    assignment: dict[str, str] = {}
    used: set[str] = set()
    ordered_slots = list(case.slots)

    def message_multiset_ok() -> bool:
        for message_id, spec in case.messages.items():
            if spec.content_multiset is None:
                continue
            contents = sorted(
                case.pieces[assignment[slot.key]].content
                for slot in ordered_slots
                if slot.message_id == message_id and slot.key in assignment
            )
            if contents != sorted(spec.content_multiset):
                return False
        return True

    def search(index: int) -> None:
        if index == len(ordered_slots):
            if message_multiset_ok():
                solutions.append(dict(assignment))
            return

        slot = ordered_slots[index]
        for occurrence_id in sorted(slot.license):
            if occurrence_id in used or occurrence_id not in case.pieces:
                continue
            piece = case.pieces[occurrence_id]
            if slot.required_content is not None and piece.content != slot.required_content:
                continue
            assignment[slot.key] = occurrence_id
            used.add(occurrence_id)
            search(index + 1)
            used.remove(occurrence_id)
            del assignment[slot.key]

    search(0)
    return solutions


def local_slot_options(case: Case, slot_key: str) -> list[str]:
    """Return license-compatible occurrences for one slot ignoring global use."""

    slot = case.slot(slot_key)
    options = []
    for occurrence_id in sorted(slot.license):
        piece = case.pieces[occurrence_id]
        if slot.required_content is None or piece.content == slot.required_content:
            options.append(occurrence_id)
    return options


def diagnose_conflict(case: Case) -> dict[str, Any]:
    """Explain why a variant has no global assignment.

    The contention evidence is built from slots that are locally forced to a
    single occurrence (license plus known original byte leave one option).
    An occurrence forced by two or more slots cannot be used twice under the
    once-per-occurrence volume rule.
    """

    slot_options = {slot.key: local_slot_options(case, slot.key) for slot in case.slots}
    forced = {key: options[0] for key, options in slot_options.items() if len(options) == 1}

    demands: dict[str, list[str]] = {}
    for slot_key, occurrence_id in forced.items():
        demands.setdefault(occurrence_id, []).append(slot_key)

    contended = {
        occurrence_id: sorted(slot_keys)
        for occurrence_id, slot_keys in demands.items()
        if len(slot_keys) > 1
    }
    return {
        "feasible": False,
        "forced_assignments": forced,
        "contended_occurrences": contended,
        "slot_options": slot_options,
    }


def assignment_summary(case: Case, solutions: list[dict[str, str]]) -> dict[str, Any]:
    """Reduce solutions to per-message confirmed/candidate conclusions."""

    per_message: dict[str, dict[str, Any]] = {}
    for message_id, spec in case.messages.items():
        slot_keys = [slot.key for slot in case.slots if slot.message_id == message_id]
        possible: dict[str, set[str]] = {key: set() for key in slot_keys}
        for solution in solutions:
            for key in slot_keys:
                if key in solution:
                    possible[key].add(solution[key])

        slot_verdicts = {}
        confirmed = True
        for key, choices in possible.items():
            slot_verdicts[key] = {
                "candidate_occurrences": sorted(choices),
                "confirmed_occurrence": sorted(choices)[0] if len(choices) == 1 else None,
            }
            if len(choices) != 1:
                confirmed = False

        source_ids = sorted({pid for solution in solutions for key, pid in solution.items()
                             if key.startswith(message_id + ":")})
        per_message[message_id] = {
            "name": spec.name,
            "fully_confirmed": confirmed and bool(solutions),
            "slot_verdicts": slot_verdicts,
            "certain_sources": source_ids,
            "candidate_assignments": [
                {key: solution.get(key) for key in slot_keys} for solution in solutions
            ],
        }
    return per_message


def analyze_canonical_case(case_path: str | Path = CANONICAL_CASE_PATH) -> dict[str, Any]:
    """Run the initial slip and both supplementary-slip branches."""

    initial_case = load_case(case_path, variant=None)
    initial_solutions = solve_assignments(initial_case)
    initial = assignment_summary(initial_case, initial_solutions)

    result: dict[str, Any] = {
        "case_id": initial_case.case_id,
        "initial_slip": {
            "solutions": initial_solutions,
            "messages": initial,
        },
        "supplements": {},
    }

    for variant in ("rear_b1_confirmed", "rear_a1_only"):
        variant_case = load_case(case_path, variant=variant)
        solutions = solve_assignments(variant_case)
        entry: dict[str, Any] = {
            "description": variant_case.supplements[variant].get("description", variant),
            "solutions": solutions,
            "messages": assignment_summary(variant_case, solutions),
        }
        if not solutions:
            entry["conflict"] = diagnose_conflict(variant_case)
        result["supplements"][variant] = entry

    result["decoy_mechanics"] = demonstrate_embedded_decoy()
    result["unrelated_volume_demo"] = demonstrate_unrelated_messages()
    return result


def fix_checksum(data: bytes) -> int:
    """Standard FIX checksum: sum of all bytes modulo 256."""

    return sum(data) % 256


def verify_fix_checksum(wire: bytes) -> dict[str, Any]:
    """Verify the terminal ``10=ddd`` checksum of one complete wire message."""

    match = CHECKSUM_RE.search(wire)
    if match is None:
        return {"ok": False, "reason": "no terminal 10=ddd<SOH> field"}
    expected_text = match.group(1).decode("ascii")
    actual = int(expected_text)
    covered = wire[: match.start()]
    computed = fix_checksum(covered)
    return {
        "ok": computed == actual,
        "stored": actual,
        "computed": computed,
        "covered_bytes": len(covered),
    }


def parse_with_legacy_reader(wire: bytes) -> dict[str, Any]:
    """Read a wire message back through the in-repo simplefix reader."""

    parser = FixParser()
    parser.append_buffer(wire)
    message = parser.get_message()
    if message is None:
        return {"parsed": False}
    fields = {str(tag): value.decode("latin-1") for tag, value in message}
    checksum = message.get(10)
    return {
        "parsed": True,
        "field_count": message.count(),
        "fields": fields,
        "terminal_checksum": checksum.decode("ascii") if checksum is not None else None,
        "raw_96": message.get(96).decode("latin-1") if message.get(96) is not None else None,
    }


def scan_checksum_candidates(wire: bytes) -> list[str]:
    """Naive SOH-split view of every ``10=ddd`` token.

    This mirrors the misleading view that treats the embedded ``10=123``
    inside RawData as a message tail.
    """

    candidates = []
    for field in wire.split(SOH):
        if re.fullmatch(rb"10=\d{3}", field):
            candidates.append(field.decode("ascii"))
    return candidates


def demonstrate_embedded_decoy() -> dict[str, Any]:
    """Build a minimal wire message carrying the literal decoy inside tag 96."""

    from simplefix import FixMessage

    raw_payload = SOH + b"10=123" + SOH
    message = FixMessage()
    message.begin_string = b"FIX.4.4"
    message.message_type = b"ExecutionReport"
    message.append_pair(11, b"ORD-62485-1")
    message.append_data(95, 96, raw_payload)
    message.append_pair(39, b"0")
    wire = message.encode()

    read_back = parse_with_legacy_reader(wire)
    checksum = verify_fix_checksum(wire)
    return {
        "wire_visible": wire.replace(SOH, b"|").decode("latin-1"),
        "naive_checksum_candidates": scan_checksum_candidates(wire),
        "legacy_reader": read_back,
        "checksum_verification": checksum,
        "decoy_kept_inside_tag_96": read_back.get("raw_96") == raw_payload.decode("latin-1"),
        "terminal_checksum_is_not_123": read_back.get("terminal_checksum") != "123",
    }


def build_heartbeat_wire(sender: bytes, target: bytes, seq: int) -> bytes:
    from simplefix import FixMessage

    message = FixMessage()
    message.begin_string = b"FIX.4.4"
    message.message_type = b"0"
    message.append_pair(49, sender)
    message.append_pair(56, target)
    message.append_pair(34, str(seq).encode("ascii"))
    return message.encode()


def demonstrate_unrelated_messages() -> dict[str, Any]:
    """Show that unrelated sealed messages on the volume still read back.

    The stream is a synthetic mechanics fixture (not archive bytes): a
    recovered business message followed by an unrelated heartbeat, both
    segmented independently by the legacy reader.
    """

    first = build_heartbeat_wire(b"SENDER-A", b"TARGET-B", 101)
    second = build_heartbeat_wire(b"SENDER-C", b"TARGET-D", 202)
    stream = first + second

    parser = FixParser()
    parser.append_buffer(stream)
    parsed = []
    while True:
        message = parser.get_message()
        if message is None:
            break
        parsed.append(
            {
                "msg_type": message.get(35).decode("ascii"),
                "sender": message.get(49).decode("ascii"),
                "target": message.get(56).decode("ascii"),
                "seq": message.get(34).decode("ascii"),
                "terminal_checksum": message.get(10).decode("ascii"),
            }
        )

    return {
        "messages_read": len(parsed),
        "messages": parsed,
        "wire_checksums": [
            {"sender": "SENDER-A", "ok": verify_fix_checksum(first)["ok"]},
            {"sender": "SENDER-C", "ok": verify_fix_checksum(second)["ok"]},
        ],
        "note": "Synthetic mechanics fixture; unrelated sealed messages stay "
        "independently segmentable and readable on the same volume.",
    }


def segment_by_offsets(tape: bytes, spans: list[tuple[int, int]]) -> list[bytes]:
    """Cut a tape image into message spans given seal-derived offsets."""

    return [tape[start:end] for start, end in spans]
