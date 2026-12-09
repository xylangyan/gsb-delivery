"""ISBN identity layer for the two cabinets.

The layer wraps :mod:`stdnum.isbn` and adds the domain notion of a *number
identity class*: an ISBN-10 and its exact 978-prefixed ISBN-13 conversion are
the same identity, while a 979-prefixed ISBN-13 has no ISBN-10 counterpart.
Cabinet acceptance is a separate gate from ISBN validity: the legacy cabinet
only accepts ten-digit numbers, the new cabinet accepts thirteen-digit
numbers (both 978 and 979).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from stdnum import isbn as std_isbn
from stdnum.exceptions import ValidationError

CABINET_OLD = "CAB-OLD"
CABINET_NEW = "CAB-NEW"

CABINET_LABELS_ZH = {
    CABINET_OLD: "旧柜（只收 ISBN-10）",
    CABINET_NEW: "新柜（收 ISBN-13：978 与 979）",
}

CABINET_IDS = (CABINET_OLD, CABINET_NEW)


class NumberGeneration(str, Enum):
    """The ISBN generation / Bookland prefix of a valid number."""

    ISBN10 = "ISBN10"
    ISBN13_978 = "ISBN13-978"
    ISBN13_979 = "ISBN13-979"


CABINET_ACCEPTED_GENERATIONS = {
    CABINET_OLD: frozenset({NumberGeneration.ISBN10}),
    CABINET_NEW: frozenset(
        {NumberGeneration.ISBN13_978, NumberGeneration.ISBN13_979}
    ),
}


class NumberErrorCode(str, Enum):
    OK = "ok"
    INVALID_FORMAT = "invalid_format"
    INVALID_LENGTH = "invalid_length"
    INVALID_CHECKSUM = "invalid_checksum"
    INVALID_PREFIX = "invalid_prefix"


_EXCEPTION_CODE = {
    "InvalidFormat": NumberErrorCode.INVALID_FORMAT,
    "InvalidLength": NumberErrorCode.INVALID_LENGTH,
    "InvalidChecksum": NumberErrorCode.INVALID_CHECKSUM,
    "InvalidComponent": NumberErrorCode.INVALID_PREFIX,
}


@dataclass(frozen=True)
class NumberInspection:
    """Result of inspecting one raw registration number.

    ``canonical_key`` is the equivalence class used by the registry: the compact
    ISBN-13 (978 form) for an ISBN-10/978 pair and the compact number itself for
    a 979 ISBN-13. Two numbers are mutually convertible exactly when they are
    valid, belong to the 10/978 family and share a ``canonical_key``.
    """

    raw: str
    valid: bool
    error_code: str | None
    error_message: str | None
    compact: str | None
    generation: NumberGeneration | None
    canonical_key: str | None
    companion_compact: str | None

    def to_dict(self) -> dict:
        return {
            "raw": self.raw,
            "valid": self.valid,
            "error_code": self.error_code.value
            if isinstance(self.error_code, NumberErrorCode)
            else self.error_code,
            "error_message": self.error_message,
            "compact": self.compact,
            "generation": self.generation.value if self.generation else None,
            "canonical_key": self.canonical_key,
            "companion_compact": self.companion_compact,
        }


def inspect_number(raw: str | None) -> NumberInspection:
    """Validate ``raw`` and derive its identity class without raising."""
    text = (raw or "").strip()
    try:
        compact = std_isbn.validate(text, convert=False)
    except ValidationError as exc:
        code = _EXCEPTION_CODE.get(type(exc).__name__, NumberErrorCode.INVALID_FORMAT)
        return NumberInspection(
            raw=text,
            valid=False,
            error_code=code.value,
            error_message=str(exc),
            compact=None,
            generation=None,
            canonical_key=None,
            companion_compact=None,
        )

    if len(compact) == 10:
        generation = NumberGeneration.ISBN10
        canonical = std_isbn.compact(std_isbn.to_isbn13(compact))
        companion = canonical
    elif compact.startswith("978"):
        generation = NumberGeneration.ISBN13_978
        canonical = compact
        companion = std_isbn.compact(std_isbn.to_isbn10(compact))
    else:  # valid 13-digit ISBN with 979 prefix (validate rejects others)
        generation = NumberGeneration.ISBN13_979
        canonical = compact
        companion = None

    return NumberInspection(
        raw=text,
        valid=True,
        error_code=NumberErrorCode.OK.value,
        error_message=None,
        compact=compact,
        generation=generation,
        canonical_key=canonical,
        companion_compact=companion,
    )


def are_mutually_convertible(first: NumberInspection, second: NumberInspection) -> bool:
    """True when two inspections are the two forms of one 10/978 ISBN class."""
    if not first.valid or not second.valid:
        return False
    if first.canonical_key != second.canonical_key:
        return False
    generations = {first.generation, second.generation}
    return generations == {
        NumberGeneration.ISBN10,
        NumberGeneration.ISBN13_978,
    }


def cabinet_accepts(cabinet_id: str, inspection: NumberInspection) -> bool:
    """Whether ``cabinet_id`` accepts the inspected number's generation."""
    accepted = CABINET_ACCEPTED_GENERATIONS.get(cabinet_id)
    if accepted is None or not inspection.valid or inspection.generation is None:
        return False
    return inspection.generation in accepted
