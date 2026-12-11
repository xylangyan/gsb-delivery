# -*- coding: utf-8 -*-
"""Marker policy, original-writing locks and review blocker vocabulary.

The batch customer may choose exactly one of the two legacy markers that
historically denote a column position that never existed in the source row:

* ``?``   - bare question mark;
* `` ?``  - question mark with one approved leading space.

Marker recognition only applies to parsed fields whose original lexical form
was *unquoted* and whose exact original value matches the chosen marker.  A
quoted cell carrying the same wording is ordinary text and is kept as text.
Cells declared in a lock file preserve their single approved original writing
verbatim, even when that writing equals a marker.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional

MARKER_QUESTION = "?"
MARKER_SPACE_QUESTION = " ?"
LEGACY_MARKERS = (MARKER_QUESTION, MARKER_SPACE_QUESTION)

ROLE_DEVICE = "device"
ROLE_MANUAL = "manual"
ROLE_ORDER_DEFAULT = (ROLE_DEVICE, ROLE_MANUAL)
ROLE_ALIASES = {
    "device": ROLE_DEVICE,
    "设备": ROLE_DEVICE,
    "first": ROLE_DEVICE,
    "0": ROLE_DEVICE,
    0: ROLE_DEVICE,
    "manual": ROLE_MANUAL,
    "人工": ROLE_MANUAL,
    "human": ROLE_MANUAL,
    "second": ROLE_MANUAL,
    "1": ROLE_MANUAL,
    1: ROLE_MANUAL,
}

STATE_EXPLICIT_CLEARED = "explicit_cleared"
STATE_BLANK_UNTRANSCRIBED = "blank_untranscribed"
STATE_PHYSICAL_MISSING = "physical_missing"
STATE_LEGACY_MARKER = "legacy_marker"
STATE_LITERAL_QUOTED = "literal_quoted"
STATE_LOCKED_LITERAL = "locked_literal"
STATE_CONTENT = "content"

OUT_FORM_QUOTED_EMPTY_CLEAR = "quoted_empty_clear"
OUT_FORM_BARE_EMPTY = "bare_empty"
OUT_FORM_MARKER = "marker"
OUT_FORM_QUOTED_TEXT = "quoted_text"
OUT_FORM_LOCKED_VERBATIM = "locked_verbatim"
OUT_FORM_BARE_TEXT = "bare_text"

STATUS_READY = "ready"
STATUS_REVIEW = "review"

CODE_MARKER_REQUIRED = "marker_not_selected"
CODE_HEADER_NOTE_COUNT = "header_note_count_invalid"
CODE_PORT_RECORD_COUNT = "port_record_count_mismatch"
CODE_PORT_FIELD_COUNT = "port_field_count_mismatch"
CODE_MARKER_AMBIGUITY = "marker_ambiguity"
CODE_LOCK_CONFLICT = "lock_rule_invalid"
CODE_SOURCE_UNREADABLE = "source_unreadable"
CODE_READBACK_MISMATCH = "readback_mismatch"


def normalize_role(role: Any) -> Optional[str]:
    if role is None:
        return None
    if isinstance(role, int):
        return ROLE_DEVICE if role == 0 else ROLE_MANUAL if role == 1 else None
    return ROLE_ALIASES.get(str(role).strip().lower(), ROLE_ALIASES.get(str(role).strip()))


@dataclass
class LockRule:
    """A cell whose original writing must be preserved exactly."""

    row: Optional[int] = None
    role: Optional[str] = None
    offset: Optional[int] = None
    value: Optional[str] = None
    note_occurrence: Optional[int] = None
    reason: Optional[str] = None

    def matches(
        self,
        data_row: int,
        role_key: str,
        note_occurrence: int,
        token_start: int,
        exact_value: str,
    ) -> bool:
        if self.row is not None and self.row != data_row:
            return False
        if self.role is not None and self.role != role_key:
            return False
        if self.note_occurrence is not None and self.note_occurrence != note_occurrence:
            return False
        if self.offset is not None and self.offset != token_start:
            return False
        if self.value is not None and self.value != exact_value:
            return False
        return True

    def to_dict(self) -> Dict[str, Any]:
        return {
            key: value
            for key, value in (
                ("row", self.row),
                ("role", self.role),
                ("note_occurrence", self.note_occurrence),
                ("offset", self.offset),
                ("value", self.value),
                ("reason", self.reason),
            )
            if value is not None
        }


class LockSet:
    def __init__(self, rules: Optional[Iterable[LockRule]] = None):
        self.rules: List[LockRule] = list(rules or [])

    @classmethod
    def from_file(cls, path: str) -> "LockSet":
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        return cls.from_data(payload)

    @classmethod
    def from_data(cls, payload: Any) -> "LockSet":
        if payload is None:
            return cls()
        if isinstance(payload, dict):
            raw_rules = payload.get("locks", payload.get("rules", []))
        elif isinstance(payload, list):
            raw_rules = payload
        else:
            raise ValueError("lock policy must be a JSON object or list")
        rules: List[LockRule] = []
        for item in raw_rules:
            if isinstance(item, str):
                rules.append(cls._parse_cli_spec(item))
                continue
            role = normalize_role(item.get("role")) if item.get("role") is not None else None
            row = item.get("row", item.get("data_row"))
            occurrence = item.get("note_occurrence", item.get("occurrence"))
            rules.append(
                LockRule(
                    row=int(row) if row is not None else None,
                    role=role,
                    note_occurrence=int(occurrence) if occurrence is not None else None,
                    offset=int(item["offset"]) if item.get("offset") is not None else None,
                    value=item.get("value"),
                    reason=item.get("reason"),
                )
            )
        return cls(rules)

    @staticmethod
    def _parse_cli_spec(spec: str) -> LockRule:
        parts = [part.strip() for part in spec.split(":", 2)]
        rule = LockRule()
        if parts and parts[0].isdigit():
            rule.row = int(parts[0])
        if len(parts) > 1 and parts[1]:
            rule.role = normalize_role(parts[1])
        if len(parts) > 2 and parts[2]:
            if parts[2].isdigit():
                rule.offset = int(parts[2])
            else:
                rule.value = parts[2]
        return rule

    def matching(
        self,
        data_row: int,
        role_key: str,
        note_occurrence: int,
        token_start: int,
        exact_value: str,
    ) -> Optional[LockRule]:
        for rule in self.rules:
            if rule.matches(data_row, role_key, note_occurrence, token_start, exact_value):
                return rule
        return None

    def to_list(self) -> List[Dict[str, Any]]:
        return [rule.to_dict() for rule in self.rules]


def validate_marker(marker: Optional[str]) -> Optional[str]:
    if marker is None:
        return None
    if marker not in LEGACY_MARKERS:
        raise ValueError(
            "marker must be exactly one of the two legacy markers: "
            f"{LEGACY_MARKERS!r}, got {marker!r}"
        )
    return marker


def skip_initial_spaces(value: str) -> str:
    """Mirror CPython csv ``skipinitialspace`` for an unquoted field."""
    return value.lstrip(" ")


def make_blocker(
    code: str,
    message: str,
    *,
    data_row: Optional[int] = None,
    record_ordinal: Optional[int] = None,
    role: Optional[str] = None,
    note_occurrence: Optional[int] = None,
    column_index: Optional[int] = None,
    offset_start: Optional[int] = None,
    offset_end: Optional[int] = None,
    raw_hex: Optional[str] = None,
    raw_repr: Optional[str] = None,
    strict_value: Optional[str] = None,
    lenient_value: Optional[str] = None,
    **extra: Any,
) -> Dict[str, Any]:
    blocker: Dict[str, Any] = {"code": code, "message": message}
    coordinates = {
        "data_row": data_row,
        "record_ordinal": record_ordinal,
        "role": role,
        "note_occurrence": note_occurrence,
        "column_index": column_index,
        "offset_start": offset_start,
        "offset_end": offset_end,
        "raw_hex": raw_hex,
        "raw_repr": raw_repr,
        "strict_parsed": strict_value,
        "lenient_parsed": lenient_value,
    }
    blocker["cell"] = {key: value for key, value in coordinates.items() if value is not None}
    if extra:
        blocker["detail"] = extra
    return blocker
