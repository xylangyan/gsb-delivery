"""Layout definitions and raw-byte aware parsing for the four-byte cells.

Layout ``A`` (machine family ``12AB``):

    bytes [0:2]  number  (``num``, two bytes, integer)
    bytes [2:4]  slot    (``loc``, two bytes, location code)

Layout ``B`` (machine family ``XG34``):

    byte  [0]    skipped (one padding byte)
    byte  [1]    slot    (``loc``, one byte, integer location digit)
    bytes [2:4]  number  (``num``, two bytes, integer)

Every native read goes through :func:`fixwidth.parse_lines` with
``type_errors='ignore'`` exactly as the brief requires.  The raw slices are
then classified separately because ``parse_lines`` collapses both an original
blank and a suppressed conversion failure to ``None``.
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any

from fixwidth import parse_lines, read_file_format
from fixwidth.converters import CONVERTERS

CELL_WIDTH = 4

#: Built-in specs used when no layout file is available.  The negative width
#: in B is a skip byte and therefore absent from yielded rows.
LAYOUT_SPECS: dict[str, list[tuple[int, str, str]]] = {
    "A": [
        (2, "int", "num"),
        (2, "str", "loc"),
    ],
    "B": [
        (-1, "str", "_skip"),
        (1, "int", "loc"),
        (2, "int", "num"),
    ],
}

#: Layout files shipped with the recovery tool, loadable by
#: :func:`fixwidth.read_file_format`.
LAYOUT_FILES: dict[str, Path] = {
    "A": Path(__file__).resolve().parent.parent / "layouts" / "A.layout",
    "B": Path(__file__).resolve().parent.parent / "layouts" / "B.layout",
}

NUMERIC_TYPES = {"int", "float"}


@dataclass
class FieldReport:
    """Raw evidence for one positive-width field of a parsed cell."""

    layout: str
    name: str
    dtype: str
    start: int
    end: int
    raw_hex: str
    raw_ascii: str
    native_value: Any
    classification: str  # "blank" | "valid" | "bad"
    converted_value: Any = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SignVerdict:
    """Result of validating a signed position from its original bytes."""

    valid: bool
    marker_expected: str | None
    marker_found: str | None
    slot_span: list[int]
    slot_raw_hex: str
    slot_classification: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def field_spans(spec: list[tuple[int, str, str]]) -> list[tuple[str, str, int, int]]:
    """Return ``(name, dtype, start, end)`` for every positive-width field."""
    cursor = 0
    spans: list[tuple[str, str, int, int]] = []
    for width, dtype, name in spec:
        if width < 0:
            cursor += -width
            continue
        start, end = cursor, cursor + width
        spans.append((name, dtype, start, end))
        cursor = end
    return spans


def load_spec(layout: str) -> list[tuple[int, str, str]]:
    """Load a layout spec from its pyfixwidth layout file, fallback to builtin."""
    path = LAYOUT_FILES.get(layout)
    if path is not None and path.is_file():
        _, spec = read_file_format(str(path))
        return [(f.width, f.datatype, f.name) for f in spec]
    return list(LAYOUT_SPECS[layout])


def _is_original_blank(raw: bytes) -> bool:
    """True when every original byte is an ASCII space (the fixed-width blank)."""
    return len(raw) > 0 and all(b == 0x20 for b in raw)


def classify_slice(raw: bytes, dtype: str) -> tuple[str, Any, str | None]:
    """Classify a raw field slice as ``blank``, ``valid`` or ``bad``.

    ``blank`` means the original bytes are spaces; pyfixwidth turns such a
    field into ``None`` before conversion.  ``bad`` means non-blank bytes that
    the declared converter rejects; under ``type_errors='ignore'`` pyfixwidth
    also yields ``None``, but the field is still a bad field.
    """
    if _is_original_blank(raw):
        return "blank", None, None
    text = raw.decode("utf-8", errors="replace").strip()
    if text == "":
        return "blank", None, None
    converter = CONVERTERS.get(dtype)
    if converter is None:
        return "valid", text, None
    try:
        return "valid", converter(text), None
    except (ValueError, TypeError) as exc:
        return "bad", None, f"{type(exc).__name__}: {exc}"


def parse_cell_native(
    raw: bytes,
    layout: str,
    type_errors: str = "ignore",
    encoding: str = "utf-8",
) -> dict[str, Any]:
    """Parse one four-byte cell with the real ``parse_lines``.

    A fresh one-line iterable is used so the call path is identical to parsing
    a delivered roll file.  Returns the yielded ordered mapping.
    """
    spec = load_spec(layout)
    rows = parse_lines(
        [bytes(raw)],
        spec,
        strip=True,
        type_errors=type_errors,
        encoding=encoding,
    )
    return dict(next(rows))


def parse_cell(
    raw: bytes,
    layout: str,
    type_errors: str = "ignore",
) -> tuple[dict[str, Any], list[FieldReport]]:
    """Parse a cell and attach raw-byte evidence for every visible field."""
    spec = load_spec(layout)
    native = parse_cell_native(raw, layout, type_errors=type_errors)
    reports: list[FieldReport] = []
    for name, dtype, start, end in field_spans(spec):
        slice_raw = bytes(raw[start:end])
        classification, converted, error = classify_slice(slice_raw, dtype)
        reports.append(
            FieldReport(
                layout=layout,
                name=name,
                dtype=dtype,
                start=start,
                end=end,
                raw_hex=slice_raw.hex(),
                raw_ascii=slice_raw.decode("ascii", errors="replace"),
                native_value=native.get(name),
                classification=classification,
                converted_value=converted,
                error=error,
            )
        )
    return native, reports


def evaluate_sign(raw: bytes, sign: dict[str, Any]) -> SignVerdict:
    """Validate a signed switch position from its original bytes.

    Sign annotations carry a marker token (e.g. ``XH`` for the shift-``H``
    procedure or ``SW`` for an independent switch) and a numeric value slot
    (defaulting to the final two bytes).  When ``expect_empty`` is set the
    signed number must be provably empty via original spaces; a letter-filled
    slot that only becomes ``None`` through ``type_errors='ignore'`` fails.
    """
    marker = sign.get("marker")
    marker_bytes = marker.encode("ascii") if marker else b""
    slot_span = sign.get("slot_span", [CELL_WIDTH - 2, CELL_WIDTH])
    start, end = int(slot_span[0]), int(slot_span[1])
    slot_raw = bytes(raw[start:end])
    slot_type = sign.get("slot_type", "int")
    slot_class, _value, error = classify_slice(slot_raw, slot_type)

    marker_found = raw[: len(marker_bytes)].decode("ascii", errors="replace") if marker_bytes else None
    marker_ok = (not marker_bytes) or raw[: len(marker_bytes)] == marker_bytes

    expect_empty = bool(sign.get("expect_empty", False))
    if not marker_ok:
        valid, reason = False, f"sign marker mismatch: expected {marker!r}, found {marker_found!r}"
    elif expect_empty and slot_class == "blank":
        valid, reason = True, "value slot is original blank (all spaces); empty number attested by raw bytes"
    elif expect_empty and slot_class == "bad":
        valid, reason = False, f"value slot is non-blank bad {slot_type} bytes {slot_raw.hex()} ({error}); ignore-None is not a vacuum"
    elif expect_empty and slot_class == "valid":
        valid, reason = False, f"value slot carries a concrete {slot_type} value, not an explicit empty"
    elif slot_class == "bad":
        valid, reason = False, f"sign value slot has bad {slot_type} bytes {slot_raw.hex()} ({error})"
    else:
        valid, reason = True, f"sign marker {marker!r} and value slot class {slot_class} accepted"

    return SignVerdict(
        valid=valid,
        marker_expected=marker,
        marker_found=marker_found,
        slot_span=[start, end],
        slot_raw_hex=slot_raw.hex(),
        slot_classification=slot_class,
        reason=reason,
    )
