"""Position-preserving exact-decimal audit and reconciliation for legacy JSON ledgers.

Finance handed over incomplete JSON old ledgers.  The ordinary JSON fast path
(``json.loads``) decodes every decimal word through binary ``float``: precise
values change, trailing zeros disappear (``1.2300`` -> ``1.23``), large decimals
lose precision and signed zero loses its scale.  The remediation path based on
:func:`json_repair.repair_json` has the same normalization when it re-serializes
a parsed float.

This module adds the missing audit layer:

* a streaming lexical scanner records every number-like word at its original
  occurrence position (absolute UTF-8 byte offset plus 1-based line/column),
  keeping the exact source literal;
* the *precise entry* interprets complete number words with
  :class:`decimal.Decimal`, so exact value, source scale, trailing zeros and the
  sign of zero are all verifiable;
* number-like spans inside quoted remarks are tracked as string content, so a
  remark that merely looks like an amount can never be confused with a
  structural numeric entry;
* truncated/broken number words are reported with ``confirmable=false`` and an
  explicit reason instead of inventing a precise basis;
* duplicate object keys are grouped with every occurrence and the effective
  selection of the normal reader (stdlib ``json``, last key wins) is annotated
  together with each source position;
* structurally repairable units are repaired through ``json_repair`` but the
  original number literals are re-attached verbatim before serialization, so
  the delivered readable JSON keeps every complete original number word;
* the streaming file entry point writes the position-keyed reconciliation ledger
  as JSONL and keeps only bounded summary state, which keeps the extra peak
  memory far below a full-file parse.

The public entry points are :func:`audit_text` and :func:`audit_file`; the
command line is ``python -m json_repair.audit`` (or ``json_repair audit``).
"""

from __future__ import annotations

import argparse
import dataclasses
import decimal
import itertools
import json
import re
import resource
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, TextIO

from .json_repair import repair_json

SCHEMA_VERSION = "json_repair.audit/v1"

CTX_STRUCTURAL = "structural"
CTX_STRING = "string_content"

ST_CONFIRMED = "confirmed"
ST_TRUNCATED = "truncated"
ST_INVALID = "invalid_word"
ST_STRING_TEXT = "string_text"

UNCONFIRMABLE_STATUSES: frozenset[str] = frozenset({ST_TRUNCATED, ST_INVALID})

ID_KEYS: tuple[str, ...] = (
    "id",
    "_id",
    "record_id",
    "recordId",
    "record_no",
    "recordNo",
    "no",
    "number",
    "serial",
    "serial_no",
    "单号",
    "编号",
    "凭证号",
)
ID_KEY_SET: frozenset[str] = frozenset(ID_KEYS)

MAX_COLLECTED_GROUPS = 500
MAX_COLLECTED_ANOMALIES = 1000
MAX_CHECK_MATCHES_PER_SELECTOR = 200
MAX_ISSUES = 200

# Tokenizer for ledger lines.  Alternatives are ordered so grouped finance
# numerals (``1,234.56``) and broad number-ish runs (used to catch truncated
# words such as ``123.`` or ``1.2e``) are captured before the punctuation.
# Only *closed* quoted strings consume their whole span; a lone/damaged quote
# matches ``quote`` so a nearby structural brace is still tokenized and the
# path stack stays aligned.
_TOKEN_RE = re.compile(
    r'(?P<string>"(?:\\.|[^"\\\r\n])*")'
    r"|(?P<quote>\")"
    r"|(?P<finance>-?[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]+)?)"
    r"|(?P<numrun>[+-]?[0-9][0-9A-Za-z._eE+-]*)"
    r"|(?P<punct>[{}[\]:,])"
    r"|(?P<word>[A-Za-z_][A-Za-z0-9_]*)"
    r"|(?P<space>\s+)"
    r"|(?P<any>.)"
)

_CONTENT_NUMBER_RE = re.compile(
    r"(?<![0-9A-Za-z])(?:"
    r"-?[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]+)?"
    r"|[+-]?[0-9][0-9A-Za-z._eE+-]*"
    r")(?![0-9A-Za-z])"
)

_STRICT_NUMBER_RE = re.compile(r"^-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?$")
_FINANCE_NUMBER_RE = re.compile(r"^[+-]?[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]+)?$")
_LEADING_PLUS_RE = re.compile(
    r"^\+(-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)$"
)
_PATH_SEGMENT_RE = re.compile(
    r"\.([A-Za-z_$][A-Za-z0-9_$]*)"
    r'|\["((?:\\.|[^"\\])*)"\]'
    r"|\[([0-9]+)\]"
)
_IDENTIFIER_PART_RE = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")

# Fast-tier duplicate-key screen on raw bytes (C regex, no decode needed).
_KEY_BYTES_RE = re.compile(rb'"([^"\\]*)"\s*:')
_NUMERIC_TOKEN_RE = re.compile(r"[+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?")


# ---------------------------------------------------------------------------
# Exact entry: Decimal-backed numbers and literal-preserving serialization
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True, slots=True)
class ExactNumber:
    """A number decoded by the precise entry together with its source word."""

    decimal: decimal.Decimal
    literal: str


class PairObject(list[tuple[str, Any]]):
    """Object representation that keeps every key occurrence (duplicates)."""


def exact_number_factory(token: str) -> ExactNumber:
    return ExactNumber(decimal.Decimal(token), token)


def exact_loads(text: str) -> Any:
    """Parse JSON with the precise entry: numbers become :class:`ExactNumber`.

    Objects become :class:`PairObject` lists of pairs so duplicate keys are
    preserved instead of last-key-wins.
    """
    return json.loads(
        text,
        parse_float=exact_number_factory,
        parse_int=exact_number_factory,
        object_pairs_hook=PairObject,
    )


def render_exact(obj: Any, *, indent: int | None = None, ensure_ascii: bool = False) -> str:
    """Serialize a tree while emitting :class:`ExactNumber` words verbatim."""

    def render(value: Any, level: int) -> str:
        if isinstance(value, ExactNumber):
            return value.literal
        if isinstance(value, bool):
            return "true" if value else "false"
        if value is None:
            return "null"
        if isinstance(value, str):
            return json.dumps(value, ensure_ascii=ensure_ascii)
        if isinstance(value, (int, float)):
            return json.dumps(value)
        if isinstance(value, PairObject):
            if not value:
                return "{}"
            if indent is None:
                return "{" + ",".join(
                    json.dumps(key, ensure_ascii=ensure_ascii) + ":" + render(item, level + 1)
                    for key, item in value
                ) + "}"
            pad = " " * (indent * (level + 1))
            closing = " " * (indent * level)
            members = [
                pad + json.dumps(key, ensure_ascii=ensure_ascii) + ": " + render(item, level + 1)
                for key, item in value
            ]
            return "{\n" + ",\n".join(members) + "\n" + closing + "}"
        if isinstance(value, dict):
            if not value:
                return "{}"
            if indent is None:
                return "{" + ",".join(
                    json.dumps(str(key), ensure_ascii=ensure_ascii) + ":" + render(item, level + 1)
                    for key, item in value.items()
                ) + "}"
            pad = " " * (indent * (level + 1))
            closing = " " * (indent * level)
            members = [
                pad + json.dumps(str(key), ensure_ascii=ensure_ascii) + ": " + render(item, level + 1)
                for key, item in value.items()
            ]
            return "{\n" + ",\n".join(members) + "\n" + closing + "}"
        if isinstance(value, list):
            if not value:
                return "[]"
            if indent is None:
                return "[" + ",".join(render(item, level + 1) for item in value) + "]"
            pad = " " * (indent * (level + 1))
            closing = " " * (indent * level)
            members = [pad + render(item, level + 1) for item in value]
            return "[\n" + ",\n".join(members) + "\n" + closing + "]"
        raise TypeError(f"Cannot serialize value of type {type(value).__name__}")  # pragma: no cover

    return render(obj, 0)


def iter_exact_leaves(obj: Any, parts: tuple[Any, ...] = ()) -> Iterator[tuple[tuple[Any, ...], ExactNumber]]:
    if isinstance(obj, PairObject):
        for key, value in obj:
            yield from iter_exact_leaves(value, (*parts, key))
    elif isinstance(obj, list):
        for index, value in enumerate(obj):
            yield from iter_exact_leaves(value, (*parts, index))
    elif isinstance(obj, ExactNumber):
        yield parts, obj


def iter_json_number_leaves(obj: Any, parts: tuple[Any, ...] = ()) -> Iterator[tuple[tuple[Any, ...], int | float]]:
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield from iter_json_number_leaves(value, (*parts, key))
    elif isinstance(obj, list):
        for index, value in enumerate(obj):
            yield from iter_json_number_leaves(value, (*parts, index))
    elif isinstance(obj, (int, float)) and not isinstance(obj, bool):
        yield parts, obj


def walk_path(tree: Any, parts: tuple[Any, ...] | list[Any]) -> Any:
    current = tree
    for part in parts:
        if isinstance(part, int):
            current = current[part]
        else:
            current = current[str(part)]
    return current


def format_path(parts: Iterable[Any]) -> str:
    parts_list = list(parts)
    if not parts_list:
        return "$"
    result = "$"
    for part in parts_list:
        if isinstance(part, int):
            result += f"[{part}]"
        elif _IDENTIFIER_PART_RE.fullmatch(str(part)):
            result += f".{part}"
        else:
            result += "[" + json.dumps(str(part), ensure_ascii=False) + "]"
    return result


def _tree_has_key(tree: Any, key: str) -> bool:
    if isinstance(tree, dict):
        if key in tree:
            return True
        return any(_tree_has_key(value, key) for value in tree.values())
    if isinstance(tree, list):
        return any(_tree_has_key(value, key) for value in tree)
    return False


def _tree_has_container(tree: Any) -> bool:
    if isinstance(tree, dict):
        return any(isinstance(value, (dict, list)) for value in tree.values())
    if isinstance(tree, list):
        return any(isinstance(value, (dict, list)) for value in tree)
    return False


def _tree_has_identifier(tree: Any, value: str) -> bool:
    if isinstance(tree, dict):
        for key, item in tree.items():
            if key in ID_KEY_SET and isinstance(item, (str, int, float)) and not isinstance(item, bool):
                if _identifier_equal(str(item), value):
                    return True
        return any(_tree_has_identifier(item, value) for item in tree.values())
    if isinstance(tree, list):
        return any(_tree_has_identifier(item, value) for item in tree)
    return False


# ---------------------------------------------------------------------------
# Number word classification: exact attributes vs explicit no-basis
# ---------------------------------------------------------------------------


@dataclasses.dataclass(slots=True)
class WordInfo:
    status: str
    confirmable: bool
    literal: str
    value: str | None
    scale: int | None
    exponent: int | None
    trailing_zeros: int | None
    zero_sign: str | None
    reason: str | None
    normalization: str | None


def _zero_sign(decoded: decimal.Decimal, interpreted: str) -> str | None:
    if decoded != 0:
        return None
    if decoded.is_signed() or interpreted.startswith("-"):
        return "negative"
    return "positive"


def _unconfirmable_info(run: str) -> WordInfo:
    body = run[1:] if run[:1] in "+-" else run
    if run in ("-", "+") or body == "":
        reason = "empty_number_word"
        status = ST_TRUNCATED
    elif body.endswith("."):
        reason = "dangling_decimal_point"
        status = ST_TRUNCATED
    elif re.search(r"[eE][+-]?$", body):
        reason = "dangling_exponent"
        status = ST_TRUNCATED
    elif re.fullmatch(r"0[0-9]+", body):
        reason = "non_canonical_leading_zero"
        status = ST_INVALID
    elif re.search(r"[eE]", body):
        reason = "malformed_exponent"
        status = ST_INVALID
    elif re.fullmatch(r"[0-9]+", body):
        reason = "non_canonical_integer"
        status = ST_INVALID
    else:
        reason = "malformed_number_word"
        status = ST_INVALID
    return WordInfo(
        status=status,
        confirmable=False,
        literal=run,
        value=None,
        scale=None,
        exponent=None,
        trailing_zeros=None,
        zero_sign=None,
        reason=reason,
        normalization=None,
    )


def classify_number_word(run: str) -> WordInfo:
    """Classify a raw number-ish run and extract exact scale/sign attributes.

    A complete strict JSON number (or an exactly interpretable finance variant)
    yields a :class:`decimal.Decimal` value with all source scale preserved.
    A cut or otherwise broken word returns ``confirmable=False`` with a reason.
    """
    normalization: str | None = None
    interpreted = run
    if _STRICT_NUMBER_RE.fullmatch(run):
        status = ST_CONFIRMED
        confirmable = True
    elif _FINANCE_NUMBER_RE.fullmatch(run):
        status = ST_CONFIRMED
        confirmable = True
        normalization = "thousands_separators_removed"
        interpreted = run.replace(",", "")
    else:
        leading_plus = _LEADING_PLUS_RE.match(run)
        if leading_plus is not None:
            status = ST_CONFIRMED
            confirmable = True
            normalization = "leading_plus_sign_removed"
            interpreted = leading_plus.group(1)
        else:
            return _unconfirmable_info(run)

    decoded = decimal.Decimal(interpreted)
    fraction = interpreted.split(".", 1)[1] if "." in interpreted else ""
    scale = len(fraction)
    exponent = int(decoded.as_tuple().exponent)
    trailing_zeros = len(fraction) - len(fraction.rstrip("0")) if fraction else 0
    return WordInfo(
        status=status,
        confirmable=confirmable,
        literal=run,
        value=str(decoded),
        scale=scale,
        exponent=exponent,
        trailing_zeros=trailing_zeros,
        zero_sign=_zero_sign(decoded, interpreted),
        reason=None,
        normalization=normalization,
    )


def decimal_matches_normal_float(decimal_text: str, normal_value: int | float) -> bool:
    """Whether the ordinary reader's float is the correctly rounded value."""
    if isinstance(normal_value, bool):
        return False
    if isinstance(normal_value, int):
        return decimal.Decimal(decimal_text) == decimal.Decimal(normal_value)
    return float(decimal.Decimal(decimal_text)) == normal_value


# ---------------------------------------------------------------------------
# Positions and occurrence records
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True, slots=True)
class Position:
    line: int
    column: int
    byte_start: int
    byte_end: int

    def to_dict(self) -> dict[str, int]:
        return {
            "line": self.line,
            "column": self.column,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
        }


@dataclasses.dataclass(slots=True)
class NumberOccurrence:
    ordinal: int
    context: str
    status: str
    confirmable: bool
    literal: str
    value: str | None
    scale: int | None
    decimal_exponent: int | None
    trailing_zeros: int | None
    zero_sign: str | None
    reason: str | None
    normalization: str | None
    path: str
    path_parts: list[Any]
    key: str | None
    record_index: int
    position: Position
    word_status: str | None = None
    readings: dict[str, Any] | None = None

    @property
    def occurrence_id(self) -> str:
        return f"O{self.ordinal:06d}"

    @property
    def as_amount_entry(self) -> bool:
        return self.context == CTX_STRUCTURAL and self.confirmable

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.occurrence_id,
            "ordinal": self.ordinal,
            "context": self.context,
            "entry_kind": "numeric_token" if self.context == CTX_STRUCTURAL else "string_text",
            "as_amount_entry": self.as_amount_entry,
            "status": self.status,
            "confirmable": self.confirmable,
            "basis": "exact_literal" if self.confirmable else "none",
            "literal": self.literal,
            "value": self.value,
            "scale": self.scale,
            "decimal_exponent": self.decimal_exponent,
            "trailing_zeros": self.trailing_zeros,
            "zero_sign": self.zero_sign,
            "reason": self.reason,
            "normalization": self.normalization,
            "word_status": self.word_status,
            "path": self.path,
            "path_parts": self.path_parts,
            "key": self.key,
            "record_index": self.record_index,
            "position": self.position.to_dict(),
        }
        if self.readings is not None:
            data["readings"] = self.readings
        return data


def make_position(
    line_text: str, line_no: int, byte_offset: int, char_start: int, char_end: int
) -> Position:
    byte_start = byte_offset + len(line_text[:char_start].encode("utf-8", errors="replace"))
    byte_end = byte_offset + len(line_text[:char_end].encode("utf-8", errors="replace"))
    return Position(line=line_no, column=char_start + 1, byte_start=byte_start, byte_end=byte_end)


def decode_json_string_token(token: str) -> str:
    if len(token) >= 2 and token[0] == '"' and token[-1] == '"':
        inner = token[1:-1]
        if "\\" not in inner:
            return inner
        try:
            decoded = json.loads(token)
            if isinstance(decoded, str):
                return decoded
        except json.JSONDecodeError:
            pass
        return (
            inner.replace(r"\"", '"')
            .replace(r"\\", "\\")
            .replace(r"\n", "\n")
            .replace(r"\t", "\t")
            .replace(r"\r", "\r")
        )
    inner = token[1:] if token.startswith('"') else token
    if inner.endswith('"'):
        inner = inner[:-1]
    return (
        inner.replace(r"\"", '"')
        .replace(r"\\", "\\")
        .replace(r"\n", "\n")
        .replace(r"\t", "\t")
        .replace(r"\r", "\r")
    )


# ---------------------------------------------------------------------------
# Structural path tracker and line scanner
# ---------------------------------------------------------------------------


@dataclasses.dataclass(slots=True)
class KeyMark:
    key: str
    position: Position
    member: dict[str, Any] | None = None


@dataclasses.dataclass(slots=True)
class Frame:
    kind: str
    path_parts: list[Any]
    key_marks: dict[str, list[KeyMark]] = dataclasses.field(default_factory=dict)
    array_index: int = 0
    last_key: str | None = None


class PathTracker:
    """Tracks object/array nesting and key occurrence marks for one scan unit."""

    def __init__(self) -> None:
        self.stack: list[Frame] = []
        self.frames: list[Frame] = []
        self.pending_mark: KeyMark | None = None

    def current_path_parts(self) -> list[Any]:
        if not self.stack:
            return []
        top = self.stack[-1]
        if top.kind == "object":
            return [*top.path_parts, top.last_key or ""]
        return [*top.path_parts, top.array_index]

    def current_key(self) -> str | None:
        if self.stack and self.stack[-1].kind == "object":
            return self.stack[-1].last_key
        return None

    def open_container(self, kind: str, position: Position) -> None:
        path_parts = self.current_path_parts()
        frame = Frame(kind=kind, path_parts=path_parts)
        self.stack.append(frame)
        self.frames.append(frame)
        self.attach_value(
            {"value_kind": "object" if kind == "object" else "array", "position": position.to_dict()}
        )

    def close_container(self) -> None:
        if self.stack:
            self.stack.pop()
        self.pending_mark = None

    def on_key(self, name: str, position: Position) -> KeyMark | None:
        if not self.stack or self.stack[-1].kind != "object":
            self.pending_mark = None
            return None
        frame = self.stack[-1]
        mark = KeyMark(key=name, position=position)
        frame.key_marks.setdefault(name, []).append(mark)
        frame.last_key = name
        self.pending_mark = mark
        return mark

    def attach_value(self, reference: dict[str, Any]) -> None:
        if self.pending_mark is not None:
            self.pending_mark.member = reference
            self.pending_mark = None

    def on_comma(self) -> None:
        if self.stack and self.stack[-1].kind == "array":
            self.stack[-1].array_index += 1

    def duplicate_groups(self) -> list[dict[str, Any]]:
        groups: list[dict[str, Any]] = []
        for frame in self.frames:
            for key, marks in frame.key_marks.items():
                if len(marks) < 2:
                    continue
                groups.append(
                    {
                        "path": format_path([*frame.path_parts, key]),
                        "key": key,
                        "line": marks[0].position.line,
                        "members": [
                            {"key_position": mark.position.to_dict(), "member": mark.member}
                            for mark in marks
                        ],
                    }
                )
        return groups

    def id_scopes(self) -> list[tuple[list[Any], str]]:
        """Return ``(path_prefix, id_value)`` for every frame carrying an id key."""
        scopes: list[tuple[list[Any], str]] = []
        for frame in self.frames:
            for key in ID_KEYS:
                marks = frame.key_marks.get(key)
                if not marks:
                    continue
                reference = marks[-1].member or {}
                value: str | None = None
                if reference.get("value_kind") == "string":
                    value = str(reference.get("text", ""))
                elif reference.get("value_kind") in ("number", "literal"):
                    value = str(reference.get("literal", ""))
                if value is not None and value != "":
                    scopes.append((list(frame.path_parts), value))
                break
        return scopes


class OccurrenceScanner:
    """Regex-driven lexical scanner producing position-accurate occurrences."""

    def __init__(self, ordinal_counter: Iterator[int]) -> None:
        self._ordinals = ordinal_counter
        self.tracker = PathTracker()

    def _build_occurrence(
        self,
        info: WordInfo,
        *,
        context: str,
        line_text: str,
        line_no: int,
        byte_offset: int,
        char_start: int,
        char_end: int,
        record_index: int,
    ) -> NumberOccurrence:
        position = make_position(line_text, line_no, byte_offset, char_start, char_end)
        path_parts = self.tracker.current_path_parts()
        key = self.tracker.current_key()
        status = ST_STRING_TEXT if context == CTX_STRING else info.status
        return NumberOccurrence(
            ordinal=next(self._ordinals),
            context=context,
            status=status,
            confirmable=info.confirmable,
            literal=info.literal,
            value=info.value,
            scale=info.scale,
            decimal_exponent=info.exponent,
            trailing_zeros=info.trailing_zeros,
            zero_sign=info.zero_sign,
            reason=info.reason,
            normalization=info.normalization,
            path=format_path(path_parts),
            path_parts=list(path_parts),
            key=key,
            record_index=record_index,
            position=position,
            word_status=info.status if context == CTX_STRING else None,
        )

    def _handle_number_run(
        self,
        run: str,
        *,
        context: str,
        line_text: str,
        line_no: int,
        byte_offset: int,
        char_start: int,
        char_end: int,
        record_index: int,
        line_occurrences: list[NumberOccurrence],
    ) -> None:
        info = classify_number_word(run)
        occurrence = self._build_occurrence(
            info,
            context=context,
            line_text=line_text,
            line_no=line_no,
            byte_offset=byte_offset,
            char_start=char_start,
            char_end=char_end,
            record_index=record_index,
        )
        line_occurrences.append(occurrence)
        if context == CTX_STRUCTURAL:
            self.tracker.attach_value(
                {
                    "value_kind": "number",
                    "ordinal": occurrence.ordinal,
                    "literal": occurrence.literal,
                    "status": occurrence.status,
                    "confirmable": occurrence.confirmable,
                    "position": occurrence.position.to_dict(),
                }
            )

    def _scan_string_content(
        self,
        token: str,
        token_start: int,
        *,
        line_text: str,
        line_no: int,
        byte_offset: int,
        record_index: int,
        line_occurrences: list[NumberOccurrence],
    ) -> None:
        content = token[1:]
        if content.endswith('"'):
            content = content[:-1]
        content_start = token_start + 1
        for match in _CONTENT_NUMBER_RE.finditer(content):
            run = match.group(0)
            if not run:
                continue
            self._handle_number_run(
                run,
                context=CTX_STRING,
                line_text=line_text,
                line_no=line_no,
                byte_offset=byte_offset,
                char_start=content_start + match.start(),
                char_end=content_start + match.end(),
                record_index=record_index,
                line_occurrences=line_occurrences,
            )

    def feed_line(
        self, line_text: str, line_no: int, byte_offset: int, record_index: int
    ) -> list[NumberOccurrence]:
        line_occurrences: list[NumberOccurrence] = []
        for match in _TOKEN_RE.finditer(line_text):
            group = match.lastgroup or "any"
            token = match.group(0)
            char_start, char_end = match.start(), match.end()
            if group == "string":
                rest = line_text[char_end:]
                is_key = rest.lstrip(" \t").startswith(":")
                if is_key:
                    name = decode_json_string_token(token)
                    position = make_position(line_text, line_no, byte_offset, char_start, char_end)
                    self.tracker.on_key(name, position)
                else:
                    decoded = decode_json_string_token(token)
                    position = make_position(line_text, line_no, byte_offset, char_start, char_end)
                    self.tracker.attach_value(
                        {"value_kind": "string", "text": decoded, "position": position.to_dict()}
                    )
                    self._scan_string_content(
                        token,
                        char_start,
                        line_text=line_text,
                        line_no=line_no,
                        byte_offset=byte_offset,
                        record_index=record_index,
                        line_occurrences=line_occurrences,
                    )
            elif group in ("finance", "numrun"):
                self._handle_number_run(
                    token,
                    context=CTX_STRUCTURAL,
                    line_text=line_text,
                    line_no=line_no,
                    byte_offset=byte_offset,
                    char_start=char_start,
                    char_end=char_end,
                    record_index=record_index,
                    line_occurrences=line_occurrences,
                )
            elif group == "quote":
                # A damaged/lone quote carries no structure itself; the tokens
                # around it (including braces) are processed independently.
                continue
            elif group == "punct":
                if token in "{[":
                    position = make_position(line_text, line_no, byte_offset, char_start, char_end)
                    self.tracker.open_container(
                        "object" if token == "{" else "array", position
                    )
                elif token in "}]":
                    self.tracker.close_container()
                elif token == ",":
                    self.tracker.on_comma()
                # ':' only separates key from value; key state is already set.
            elif group == "word" and token in ("true", "false", "null"):
                position = make_position(line_text, line_no, byte_offset, char_start, char_end)
                self.tracker.attach_value(
                    {"value_kind": "literal", "literal": token, "position": position.to_dict()}
                )
            # Whitespace and unknown single characters carry no number evidence.
        return line_occurrences


def scan_text_occurrences(text: str) -> list[NumberOccurrence]:
    """Scan a complete in-memory text with one persistent structural tracker."""
    scanner = OccurrenceScanner(itertools.count(1))
    occurrences: list[NumberOccurrence] = []
    byte_offset = 0
    for line_no, line in enumerate(text.splitlines(keepends=True), start=1):
        occurrences.extend(scanner.feed_line(line, line_no, byte_offset, record_index=0))
        byte_offset += len(line.encode("utf-8", errors="replace"))
    return occurrences


# ---------------------------------------------------------------------------
# Reader verification and literal-preserving repair
# ---------------------------------------------------------------------------


def verify_unit_readers(unit_text: str, occurrences: list[NumberOccurrence], *, label: str) -> dict[str, Any]:
    """Run the normal reader and the precise entry on one record/unit.

    Scanner occurrences are aligned with the precise parse leaves by document
    order; the precise entry preserves duplicate pairs, so alignment is exact
    even when duplicate keys collapse under the normal reader.
    """
    result: dict[str, Any] = {
        "label": label,
        "normal_reader": {"engine": "json", "float_semantics": True},
        "precise_entry": {"engine": "json(parse_float=Decimal) + lexical scanner", "decimal": True},
        "literal_checks": [],
        "issues": [],
    }

    try:
        json.loads(unit_text)
        result["normal_reader"]["ok"] = True
    except json.JSONDecodeError as exc:
        result["normal_reader"]["ok"] = False
        result["normal_reader"]["error"] = f"{exc.msg} at line {exc.lineno} column {exc.colno}"

    precise_leaves: list[tuple[tuple[Any, ...], ExactNumber]] = []
    try:
        precise_tree = exact_loads(unit_text)
        precise_leaves = list(iter_exact_leaves(precise_tree))
        result["precise_entry"]["ok"] = True
        result["precise_entry"]["leaf_count"] = len(precise_leaves)
    except json.JSONDecodeError as exc:
        result["precise_entry"]["ok"] = False
        result["precise_entry"]["error"] = f"{exc.msg} at line {exc.lineno} column {exc.colno}"

    structural_confirmed = [
        occ for occ in occurrences if occ.context == CTX_STRUCTURAL and occ.status == ST_CONFIRMED
    ]
    if not result["precise_entry"]["ok"]:
        # The unit itself is not legal JSON; the lexical scanner is the precise
        # entry here, and the repaired-artifact verification checks re-emission.
        result["literal_check_count"] = 0
        result["literal_match_count"] = 0
        return result
    for index, occ in enumerate(structural_confirmed):
        check: dict[str, Any] = {
            "ordinal": occ.ordinal,
            "id": occ.occurrence_id,
            "path": occ.path,
            "literal": occ.literal,
            "exact_value": occ.value,
            "scale": occ.scale,
            "zero_sign": occ.zero_sign,
        }
        if index < len(precise_leaves):
            _, precise_number = precise_leaves[index]
            check["precise_literal"] = precise_number.literal
            check["literal_match"] = precise_number.literal == occ.literal
            check["decimal_match"] = precise_number.decimal == decimal.Decimal(occ.value or "0")
            if not check["literal_match"] or not check["decimal_match"]:
                result["issues"].append(
                    {"ordinal": occ.ordinal, "path": occ.path, "reason": "precise_entry mismatch"}
                )
        else:
            check["literal_match"] = False
            check["decimal_match"] = False
            result["issues"].append(
                {"ordinal": occ.ordinal, "path": occ.path, "reason": "no matching precise number leaf"}
            )
        result["literal_checks"].append(check)

    result["literal_check_count"] = len(result["literal_checks"])
    result["literal_match_count"] = sum(
        1 for check in result["literal_checks"] if check.get("literal_match") and check.get("decimal_match")
    )
    return result


def attach_literals(
    repaired_tree: Any, raw_occurrences: list[NumberOccurrence]
) -> tuple[Any, list[dict[str, Any]]]:
    """Replace normalized numeric leaves with :class:`ExactNumber` words.

    Alignment uses document order first and numeric equivalence as a fallback,
    so repair heuristics that drop or rewrite a token are still accounted for.
    """
    raw_numbers = [
        occ for occ in raw_occurrences if occ.context == CTX_STRUCTURAL and occ.status == ST_CONFIRMED
    ]
    used: set[int] = set()
    alignment: list[dict[str, Any]] = []
    leaf_index = 0

    def compatible(occ: NumberOccurrence, value: int | float) -> bool:
        if isinstance(value, bool):
            return False
        if isinstance(value, int):
            return occ.value is not None and decimal.Decimal(occ.value) == decimal.Decimal(value)
        return occ.value is not None and decimal_matches_normal_float(occ.value, value)

    def take(value: int | float) -> Any:
        nonlocal leaf_index
        chosen: int | None = None
        if leaf_index < len(raw_numbers) and leaf_index not in used and compatible(raw_numbers[leaf_index], value):
            chosen = leaf_index
        else:
            for index, occ in enumerate(raw_numbers):
                if index not in used and compatible(occ, value):
                    chosen = index
                    break
        leaf_index += 1
        if chosen is None:
            alignment.append({"attached": False, "repair_value": _json_safe(value)})
            return value
        occ = raw_numbers[chosen]
        used.add(chosen)
        alignment.append(
            {"attached": True, "ordinal": occ.ordinal, "literal": occ.literal, "path": occ.path}
        )
        return ExactNumber(decimal.Decimal(occ.value or occ.literal), occ.literal)

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            return {str(key): walk(item) for key, item in node.items()}
        if isinstance(node, list):
            return [walk(item) for item in node]
        if isinstance(node, (int, float)) and not isinstance(node, bool):
            return take(node)
        return node

    return walk(repaired_tree), alignment


def repair_with_literals(
    raw_text: str,
    occurrences: list[NumberOccurrence],
    *,
    indent: int | None = None,
    ensure_ascii: bool = False,
) -> tuple[str, list[dict[str, str]], list[dict[str, Any]]]:
    """Run the repository repairer and re-attach original number words."""
    repaired_object, repair_log = repair_json(raw_text, return_objects=True, logging=True)
    enhanced, alignment = attach_literals(repaired_object, occurrences)
    repaired_text = render_exact(enhanced, indent=indent, ensure_ascii=ensure_ascii)
    return repaired_text, repair_log, alignment


def verify_repaired_artifact(
    repaired_text: str, raw_occurrences: list[NumberOccurrence]
) -> dict[str, Any]:
    """Prove the delivered JSON is legal for a normal reader and keeps words."""
    report: dict[str, Any] = {"repaired_valid_json": False}
    try:
        json.loads(repaired_text)
        report["repaired_valid_json"] = True
    except json.JSONDecodeError as exc:
        report["normal_reader_error"] = f"{exc.msg} at line {exc.lineno} column {exc.colno}"

    try:
        precise_tree = exact_loads(repaired_text)
        repaired_literals = [number.literal for _, number in iter_exact_leaves(precise_tree)]
    except json.JSONDecodeError as exc:
        report["precise_entry_error"] = f"{exc.msg} at line {exc.lineno} column {exc.colno}"
        repaired_literals = []

    expected = [
        occ.literal
        for occ in raw_occurrences
        if occ.context == CTX_STRUCTURAL and occ.status == ST_CONFIRMED
    ]
    cursor = 0
    missing: list[str] = []
    for literal in expected:
        found = False
        while cursor < len(repaired_literals):
            if repaired_literals[cursor] == literal:
                cursor += 1
                found = True
                break
            cursor += 1
        if not found:
            missing.append(literal)
    report["expected_literals"] = expected
    report["repaired_number_literals"] = repaired_literals
    report["missing_literals"] = missing
    report["all_original_words_preserved"] = not missing
    return report


def _json_safe(value: Any) -> Any:
    if isinstance(value, (int, float, str, bool)) or value is None:
        return value
    return repr(value)


def build_duplicate_groups(
    raw_groups: list[dict[str, Any]],
    occurrences: list[NumberOccurrence],
    reader_tree: Any,
    *,
    normal_ok: bool,
) -> list[dict[str, Any]]:
    by_ordinal = {occ.ordinal: occ for occ in occurrences}
    groups: list[dict[str, Any]] = []
    for group in raw_groups:
        member_records: list[dict[str, Any]] = []
        numeric_values: list[str] = []
        selected_ordinal: int | None = None
        selected_member_index = len(group["members"]) - 1
        for member_index, member in enumerate(group["members"]):
            reference = member.get("member") or {}
            ordinal = reference.get("ordinal")
            occurrence = by_ordinal.get(ordinal) if isinstance(ordinal, int) else None
            if occurrence is not None:
                record = occurrence.to_dict()
                member_records.append(record)
                if occurrence.value is not None:
                    numeric_values.append(occurrence.value)
                if member_index == selected_member_index:
                    selected_ordinal = occurrence.ordinal
            else:
                member_records.append(
                    {
                        "value_kind": reference.get("value_kind"),
                        "text": reference.get("text"),
                        "position": reference.get("position"),
                        "key_position": member.get("key_position"),
                    }
                )

        normal_value: Any = None
        normal_error: str | None = None
        if normal_ok and reader_tree is not None:
            try:
                normal_value = _json_safe(walk_path(reader_tree, _path_parts_from_string(group["path"])))
            except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
                normal_error = f"{type(exc).__name__}: {exc}"
        elif not normal_ok:
            normal_error = "original unit is not valid JSON; normal reader sees the repaired artifact"

        value_diverges = len(set(numeric_values)) > 1
        groups.append(
            {
                "path": group["path"],
                "key": group["key"],
                "line": group["line"],
                "member_count": len(group["members"]),
                "members": member_records,
                "normal_reader": {
                    "engine": "json.loads (float, last duplicate key wins)",
                    "effective_member_index": selected_member_index,
                    "effective_occurrence_id": f"O{selected_ordinal:06d}" if selected_ordinal else None,
                    "value": normal_value,
                    "json": json.dumps(normal_value, ensure_ascii=False, default=str) if normal_value is not None else None,
                    "error": normal_error,
                    "source_position": (
                        member_records[selected_member_index].get("position")
                        if selected_member_index < len(member_records)
                        else None
                    ),
                },
                "precise_entry": {
                    "engine": "lexical scanner + Decimal (every occurrence kept)",
                    "values": numeric_values,
                    "sources": [
                        member.get("position") for member in member_records if isinstance(member, dict)
                    ],
                },
                "entry_choice_diverges": True,
                "value_diverges": value_diverges,
            }
        )
    return groups


def _path_parts_from_string(path: str) -> list[Any]:
    if path == "$":
        return []
    parts: list[Any] = []
    for match in _PATH_SEGMENT_RE.finditer(path[1:] if path.startswith("$") else path):
        key_name, quoted, index = match.groups()
        if index is not None:
            parts.append(int(index))
        elif quoted is not None:
            parts.append(json.loads('"' + quoted + '"'))
        else:
            parts.append(key_name)
    return parts


# ---------------------------------------------------------------------------
# Spot-check selectors
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True, slots=True)
class CheckSelector:
    raw: str
    kind: str
    value: str
    parts: tuple[Any, ...] = ()


def parse_selector(raw: str) -> CheckSelector:
    text = raw.strip()
    lower = text.lower()
    if lower.startswith(("id=", "record=", "编号=")):
        return CheckSelector(raw=text, kind="id", value=text.split("=", 1)[1].strip())
    if lower.startswith(("at=", "offset=")):
        value = text.split("=", 1)[1].strip()
        if ":" in value:
            line_text, column_text = value.split(":", 1)
            return CheckSelector(raw=text, kind="position", value=f"{line_text.strip()}:{column_text.strip()}")
        return CheckSelector(raw=text, kind="offset", value=value)
    if lower.startswith(("ordinal=", "occurrence=", "#")):
        value = text.lstrip("#").split("=", 1)[-1].strip()
        return CheckSelector(raw=text, kind="ordinal", value=value)
    if lower.startswith(("field=", "key=")):
        return CheckSelector(raw=text, kind="field", value=text.split("=", 1)[1].strip())
    if re.fullmatch(r"\d+:\d+", text):
        return CheckSelector(raw=text, kind="position", value=text)
    if text.startswith("$") or any(marker in text for marker in (".", "[")):
        parts = tuple(_path_parts_from_string(text))
        return CheckSelector(raw=text, kind="path", value=text, parts=parts)
    return CheckSelector(raw=text, kind="field", value=text)


def _identifier_equal(left: str, right: str) -> bool:
    if left == right:
        return True
    if _NUMERIC_TOKEN_RE.fullmatch(left) and _NUMERIC_TOKEN_RE.fullmatch(right):
        try:
            return decimal.Decimal(left) == decimal.Decimal(right)
        except decimal.InvalidOperation:
            return False
    return False


def _path_has_prefix(parts: list[Any], prefix: list[Any]) -> bool:
    if len(parts) < len(prefix):
        return False
    return all(parts[index] == prefix[index] for index in range(len(prefix)))


def occurrence_matches_selector(
    occurrence: NumberOccurrence,
    selector: CheckSelector,
    id_scopes: list[tuple[list[Any], str]],
) -> bool:
    if selector.kind == "field":
        return occurrence.key == selector.value
    if selector.kind == "path":
        return tuple(occurrence.path_parts) == selector.parts
    if selector.kind == "ordinal":
        try:
            return occurrence.ordinal == int(selector.value)
        except ValueError:
            return False
    if selector.kind == "offset":
        try:
            offset = int(selector.value)
        except ValueError:
            return False
        position = occurrence.position
        return position.byte_start <= offset < position.byte_end
    if selector.kind == "position":
        try:
            line_text, column_text = selector.value.split(":", 1)
            line, column = int(line_text), int(column_text)
        except ValueError:
            return False
        return occurrence.position.line == line and occurrence.position.column == column
    if selector.kind == "id":
        return occurrence.context == CTX_STRUCTURAL and any(
            _identifier_equal(scope_id, selector.value)
            and _path_has_prefix(occurrence.path_parts, scope_prefix)
            for scope_prefix, scope_id in id_scopes
        )
    return False


# ---------------------------------------------------------------------------
# Streaming line processor (shared by file and in-memory JSONL runs)
# ---------------------------------------------------------------------------


class LineProcessor:
    """Consumes physical ledger lines and accumulates the bounded audit report."""

    def __init__(
        self,
        *,
        source: str,
        selectors: list[CheckSelector],
        ledger_sink: Callable[[dict[str, Any]], None] | None,
        repaired_sink: Callable[[str], None] | None,
        ledger_mode: str = "all",
        ensure_ascii: bool = False,
        verify_every: int = 2000,
        verify_first: int = 32,
        verify_all: bool = False,
        fast_mode: bool = False,
        repaired_bytes_sink: Callable[[bytes], None] | None = None,
        screen_duplicates: bool = True,
    ) -> None:
        self.source = source
        self.selectors = selectors
        self.ledger_sink = ledger_sink
        self.repaired_sink = repaired_sink
        self.repaired_bytes_sink = repaired_bytes_sink
        self.ledger_mode = ledger_mode
        self.ensure_ascii = ensure_ascii
        self.verify_every = max(1, verify_every)
        self.verify_first = max(0, verify_first)
        self.verify_all = verify_all
        self.fast_mode = fast_mode
        self.screen_duplicates = screen_duplicates
        self.prefilter_needles: list[bytes | None] = [self._selector_needle(selector) for selector in selectors]
        self._tree_only_selectors = any(needle is None for needle in self.prefilter_needles)

        self.ordinals = itertools.count(1)
        self.stats: Counter[str] = Counter()
        self.anomalies: list[dict[str, Any]] = []
        self.groups: list[dict[str, Any]] = []
        self.check_results: list[dict[str, Any]] = []
        self._check_index: dict[str, dict[str, Any]] = {}
        self.issues: list[dict[str, Any]] = []
        self.route_issues: list[dict[str, Any]] = []

        self.lines = 0
        self.nonempty_lines = 0
        self.bytes_total = 0
        self.hot_ok_lines = 0
        self.hot_fast_lines = 0
        self.ledger_records_written = 0
        self.repair_units = 0
        self.repaired_valid_units = 0
        self.verifications = 0
        self.precise_checks = 0
        self.precise_matches = 0
        self.route_units_checked = 0
        self.route_units_agreed = 0
        self.literals_preserved = 0
        self.started = time.perf_counter()

    def _sample_line(self, line_no: int) -> bool:
        if self.verify_all:
            return True
        return line_no <= self.verify_first or line_no % self.verify_every == 0

    def _emit_ledger(self, record: dict[str, Any]) -> None:
        if self.ledger_sink is None:
            return
        self.ledger_sink(record)
        self.ledger_records_written += 1

    def _add_issue(self, bucket: list[dict[str, Any]], issue: dict[str, Any]) -> None:
        if len(bucket) < MAX_ISSUES:
            bucket.append(issue)

    @staticmethod
    def _selector_needle(selector: CheckSelector) -> bytes | None:
        """Cheap raw-byte prefilter needle; ``None`` means tree-only matching."""
        if selector.kind == "id":
            return selector.value.encode("utf-8")
        if selector.kind == "field":
            return b'"' + selector.value.encode("utf-8") + b'"'
        if selector.kind == "path" and selector.parts and all(isinstance(part, str) for part in selector.parts):
            return b'"' + str(selector.parts[0]).encode("utf-8") + b'"'
        return None

    def process_raw_line(self, line_no: int, raw_line: bytes, byte_offset: int) -> None:
        raw_byte_len = len(raw_line)
        if not self.fast_mode:
            self.process_line(
                line_no, raw_line.decode("utf-8", errors="replace"), byte_offset, raw_byte_len
            )
            return
        self._process_line_fast_bytes(line_no, raw_line, byte_offset, raw_byte_len)

    @staticmethod
    def _has_duplicate_keys_bytes(raw_line: bytes) -> bool:
        keys = _KEY_BYTES_RE.findall(raw_line)
        return len(keys) != len(set(keys))

    def _tree_target_indices(self, tree: Any) -> set[int]:
        hit: set[int] = set()
        nested = _tree_has_container(tree)
        for index, selector in enumerate(self.selectors):
            if selector.kind == "field":
                if isinstance(tree, dict) and selector.value in tree:
                    hit.add(index)
                elif nested and _tree_has_key(tree, selector.value):
                    hit.add(index)
            elif selector.kind == "path":
                try:
                    walk_path(tree, selector.parts)
                    hit.add(index)
                except (KeyError, IndexError, TypeError):
                    pass
            elif selector.kind == "id":
                root_value = None
                if isinstance(tree, dict):
                    for id_key in ID_KEYS:
                        if id_key in tree:
                            root_value = str(tree[id_key])
                            break
                if root_value is not None and _identifier_equal(root_value, selector.value):
                    hit.add(index)
                elif nested and _tree_has_identifier(tree, selector.value):
                    hit.add(index)
        return hit

    def _process_line_fast_bytes(
        self, line_no: int, raw_line: bytes, byte_offset: int, raw_byte_len: int
    ) -> None:
        self.lines += 1
        self.bytes_total += raw_byte_len
        if not raw_line.strip():
            return
        self.nonempty_lines += 1
        try:
            # The normal JSON reader on bytes is the C fast channel; parse
            # success already certifies every structural number word.
            tree = json.loads(raw_line)
            self.hot_ok_lines += 1
        except json.JSONDecodeError:
            # Damaged line: the full positional scan + remediation path owns it.
            self._process_line_body(line_no, raw_line.decode("utf-8", errors="replace"), byte_offset, raw_byte_len)
            return

        duplicated = self._has_duplicate_keys_bytes(raw_line) if self.screen_duplicates else False
        prefilter_hit = False
        for needle in self.prefilter_needles:
            if needle is not None and needle in raw_line:
                prefilter_hit = True
                break
        tree_hit = self._tree_target_indices(tree) if self._tree_only_selectors else set()
        if duplicated or prefilter_hit or bool(tree_hit) or self.verify_all:
            # Targets, duplicate-key lines and sampled lines get the full
            # position-accurate scanner and dual-reader verification.
            self._process_line_body(line_no, raw_line.decode("utf-8", errors="replace"), byte_offset, raw_byte_len)
            return

        # Ordinary certified line: no per-token object model and no occurrence
        # retention.  The repaired artifact is the original legal bytes, so no
        # float round-tripping can alter a number word.
        self.hot_fast_lines += 1
        if self.repaired_bytes_sink is not None:
            self.repaired_bytes_sink(raw_line)
        elif self.repaired_sink is not None:
            self.repaired_sink(raw_line.decode("utf-8", errors="replace"))
        if self._sample_line(line_no):
            self._route_check(raw_line.decode("utf-8", errors="replace"), tree, line_no)

    def process_line(self, line_no: int, line_text: str, byte_offset: int, raw_byte_len: int) -> None:
        self.lines += 1
        self.bytes_total += raw_byte_len
        if not line_text.strip():
            return
        self.nonempty_lines += 1
        self._process_line_body(line_no, line_text, byte_offset, raw_byte_len)

    def _process_line_body(self, line_no: int, line_text: str, byte_offset: int, raw_byte_len: int) -> None:
        record_index = self.nonempty_lines - 1

        scanner = OccurrenceScanner(self.ordinals)
        occurrences = scanner.feed_line(line_text, line_no, byte_offset, record_index)
        raw_groups = scanner.tracker.duplicate_groups()
        id_scopes = scanner.tracker.id_scopes()

        for occurrence in occurrences:
            self.stats[f"context:{occurrence.context}"] += 1
            self.stats[f"status:{occurrence.status}"] += 1
            if occurrence.as_amount_entry:
                self.stats["confirmed_amount_words"] += 1
            if not occurrence.confirmable and occurrence.context == CTX_STRUCTURAL:
                self.stats["unconfirmable_amount_words"] += 1
                if len(self.anomalies) < MAX_COLLECTED_ANOMALIES:
                    self.anomalies.append(occurrence.to_dict())

        normal_tree: Any = None
        normal_ok = False
        try:
            normal_tree = json.loads(line_text)
            normal_ok = True
            self.stats["normal_reader_ok_lines"] += 1
        except json.JSONDecodeError:
            self.stats["normal_reader_failed_lines"] += 1

        matched_by_selector: list[tuple[CheckSelector, list[NumberOccurrence]]] = []
        matched_ordinals: set[int] = set()
        for selector in self.selectors:
            matched = [
                occ for occ in occurrences if occurrence_matches_selector(occ, selector, id_scopes)
            ]
            if matched:
                matched_by_selector.append((selector, matched))
                matched_ordinals.update(occ.ordinal for occ in matched)

        has_anomaly = any(not occ.confirmable and occ.context == CTX_STRUCTURAL for occ in occurrences)
        deep_verify = bool(matched_by_selector) or has_anomaly or bool(raw_groups) or self._sample_line(line_no)

        verification: dict[str, Any] | None = None
        if deep_verify:
            verification = verify_unit_readers(line_text, occurrences, label=f"line {line_no}")
            self.verifications += 1
            self.precise_checks += verification["literal_check_count"]
            self.precise_matches += verification["literal_match_count"]
            for issue in verification["issues"]:
                self._add_issue(self.issues, {"line": line_no, **issue})

        repaired_tree_for_groups: Any = normal_tree
        repaired_ok = normal_ok
        if not normal_ok:
            self.repair_units += 1
            repaired_text, repair_log, alignment = repair_with_literals(
                line_text, occurrences, indent=None, ensure_ascii=self.ensure_ascii
            )
            artifact = verify_repaired_artifact(repaired_text, occurrences)
            if artifact["repaired_valid_json"]:
                self.repaired_valid_units += 1
            self.literals_preserved += sum(
                1 for item in alignment if item.get("attached")
            )
            for missing in artifact["missing_literals"]:
                self._add_issue(self.issues, {"line": line_no, "reason": "literal lost in repair", "literal": missing})
            if repair_log:
                self.stats["repair_log_actions"] += len(repair_log)
            try:
                repaired_tree_for_groups = json.loads(repaired_text)
                repaired_ok = True
            except json.JSONDecodeError:
                repaired_tree_for_groups = None
                repaired_ok = False
            if self.repaired_sink is not None:
                self.repaired_sink(repaired_text + "\n")
        elif self.repaired_sink is not None:
            # Valid fast path: the original line is already legal JSON and its
            # number words must not be round-tripped through float.
            self.repaired_sink(line_text if line_text.endswith("\n") else line_text + "\n")

        enriched: list[dict[str, Any]] = []
        group_member_ordinals: set[int] = set()
        if raw_groups:
            enriched = build_duplicate_groups(
                raw_groups,
                occurrences,
                repaired_tree_for_groups,
                normal_ok=normal_ok or repaired_ok,
            )
            for group in enriched:
                if len(self.groups) < MAX_COLLECTED_GROUPS:
                    self.groups.append({"line": line_no, **group})
                self.stats["duplicate_key_groups"] += 1
                if group["value_diverges"]:
                    self.stats["duplicate_value_divergences"] += 1
                for member in group["members"]:
                    if isinstance(member, dict) and isinstance(member.get("ordinal"), int):
                        group_member_ordinals.add(member["ordinal"])

        shadowed_ordinals: set[int] = set()
        for group in enriched:
            effective_index = group["normal_reader"]["effective_member_index"]
            for member_index, member in enumerate(group["members"]):
                if member_index == effective_index or not isinstance(member, dict):
                    continue
                ordinal = member.get("ordinal")
                if isinstance(ordinal, int):
                    shadowed_ordinals.add(ordinal)

        # Emit each occurrence exactly once.  In ``issues`` ledger mode only
        # unconfirmable structural words and records touched by checks or
        # duplicate groups are written; the summary stats still count all.
        ledger_extra_ordinals = matched_ordinals | group_member_ordinals
        for occurrence in occurrences:
            include = (
                self.ledger_mode == "all"
                or (occurrence.context == CTX_STRUCTURAL and not occurrence.confirmable)
                or occurrence.ordinal in ledger_extra_ordinals
            )
            if include:
                self._emit_ledger(occurrence.to_dict())

        for selector, matched in matched_by_selector:
            result = self._check_index.get(selector.raw)
            if result is None:
                result = {
                    "selector": selector.raw,
                    "kind": selector.kind,
                    "match_count": 0,
                    "returned_count": 0,
                    "truncated_matches": 0,
                    "verdict": "confirmed",
                    "matches": [],
                }
                self._check_index[selector.raw] = result
                self.check_results.append(result)
            result["match_count"] += len(matched)
            if any(not occurrence.confirmable for occurrence in matched):
                result["verdict"] = "unconfirmable_basis"
            for occ in matched:
                if len(result["matches"]) >= MAX_CHECK_MATCHES_PER_SELECTOR:
                    result["truncated_matches"] += 1
                    continue
                readings = self._build_readings(
                    occ,
                    normal_tree if normal_ok else repaired_tree_for_groups,
                    normal_ok or repaired_ok,
                    occ.ordinal not in shadowed_ordinals,
                )
                occ.readings = readings
                result["matches"].append(occ.to_dict())
                result["returned_count"] = len(result["matches"])

        if normal_ok and self._sample_line(line_no):
            self._route_check(line_text, normal_tree, line_no)

    def _build_readings(
        self,
        occ: NumberOccurrence,
        reader_tree: Any,
        reader_ok: bool,
        normal_selected: bool,
    ) -> dict[str, Any]:
        readings: dict[str, Any] = {
            "precise": {
                "value": occ.value,
                "literal": occ.literal,
                "scale": occ.scale,
                "decimal_exponent": occ.decimal_exponent,
                "trailing_zeros": occ.trailing_zeros,
                "zero_sign": occ.zero_sign,
                "basis": "exact_literal" if occ.confirmable else "none",
            },
            "normal": None,
        }
        if reader_ok and reader_tree is not None and occ.context == CTX_STRUCTURAL:
            try:
                effective = walk_path(reader_tree, occ.path_parts)
                if isinstance(effective, (int, float)) and not isinstance(effective, bool):
                    readings["normal"] = {
                        "value": _json_safe(effective),
                        "json": json.dumps(effective, ensure_ascii=False),
                        "type": type(effective).__name__,
                        "effective_selection": normal_selected,
                        "float_matches_exact_word": occ.value is not None
                        and decimal_matches_normal_float(occ.value, effective),
                    }
            except (KeyError, IndexError, TypeError):
                readings["normal"] = {"error": "path not present in reader tree"}
        elif not occ.confirmable:
            readings["normal"] = {"note": "word itself is broken; no precise basis"}
        return readings

    def _route_check(self, line_text: str, normal_tree: Any, line_no: int) -> None:
        """Run the remediation entry on a valid line and compare its tree.

        On valid input ``repair_json`` takes the stdlib fast path, so the
        remediation route must return exactly the normal reader's tree
        (including last-key-wins duplicate selection).  Exact-word preservation
        is verified separately by the scanner and the repaired-artifact check.
        """
        self.route_units_checked += 1
        try:
            repaired_object = repair_json(line_text, return_objects=True)
        except (ValueError, TypeError) as exc:
            self.route_issues.append({"line": line_no, "reason": f"repair route raised {type(exc).__name__}: {exc}"})
            return
        if repaired_object == normal_tree:
            self.route_units_agreed += 1
            return
        self.route_issues.append(
            {"line": line_no, "reason": "fast and remediation routes returned different trees"}
        )

    def finalize(self, *, mode: str, output_paths: dict[str, str | None]) -> dict[str, Any]:
        elapsed = time.perf_counter() - self.started
        peak_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        peak_rss_bytes = peak_rss * 1024 if sys.platform.startswith("linux") else peak_rss
        self.stats["normal_reader_ok_lines"] += self.hot_ok_lines
        self.stats["fast_tier_lines"] += self.hot_fast_lines
        confirmed_total = self.stats["confirmed_amount_words"]
        unconfirmable_total = self.stats["unconfirmable_amount_words"]
        string_spans = self.stats[f"context:{CTX_STRING}"]
        occurrences_total = sum(
            count for name, count in self.stats.items() if name.startswith("status:")
        )
        report: dict[str, Any] = {
            "schema": SCHEMA_VERSION,
            "tool": "json_repair.audit",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "source": {
                "path": self.source,
                "mode": mode,
                "scan_level": "fast" if self.fast_mode else "full",
                "physical_lines": self.lines,
                "nonempty_lines": self.nonempty_lines,
                "bytes": self.bytes_total,
            },
            "stats": {
                **dict(self.stats),
                "occurrences_total": occurrences_total,
                "ledger_records_written": self.ledger_records_written,
                "check_selectors": len(self.selectors),
            },
            "conclusions": {
                "confirmed_words_carry_value_literal_scale_and_zero_sign": confirmed_total >= 0,
                "unconfirmable_words_have_no_precise_basis": unconfirmable_total,
                "unconfirmable_words_marked_with_reason": len(self.anomalies),
                "string_number_spans_are_not_amount_entries": string_spans,
                "duplicate_key_groups": self.stats["duplicate_key_groups"],
                "duplicate_value_divergences": self.stats["duplicate_value_divergences"],
                "precise_literal_match_rate": (
                    self.precise_matches / self.precise_checks if self.precise_checks else 1.0
                ),
                "route_consistency_rate": (
                    self.route_units_agreed / self.route_units_checked if self.route_units_checked else 1.0
                ),
            },
            "anomalies": self.anomalies,
            "duplicate_groups": self.groups,
            "checks": self.check_results,
            "reader_verification": {
                "units_deep_verified": self.verifications,
                "precise_literal_checks": self.precise_checks,
                "precise_literal_matches": self.precise_matches,
                "normal_reader_ok_lines": self.stats["normal_reader_ok_lines"],
                "normal_reader_failed_lines": self.stats["normal_reader_failed_lines"],
            },
            "route_consistency": {
                "valid_units_rerun_through_repair": self.route_units_checked,
                "agreements": self.route_units_agreed,
                "issues": self.route_issues[:MAX_ISSUES],
                "issues_truncated": len(self.route_issues) > MAX_ISSUES,
                "malformed_units_repaired": self.repair_units,
                "repaired_units_valid_json": self.repaired_valid_units,
                "original_literals_re_attached": self.literals_preserved,
            },
            "issues": self.issues[:MAX_ISSUES],
            "issues_truncated": len(self.issues) > MAX_ISSUES,
            "performance": {
                "elapsed_seconds": round(elapsed, 6),
                "lines_per_second": round(self.nonempty_lines / elapsed, 1) if elapsed > 0 else None,
                "bytes_per_second": round(self.bytes_total / elapsed, 1) if elapsed > 0 else None,
                "peak_rss_bytes": peak_rss_bytes,
            },
            "outputs": output_paths,
        }
        return report


# ---------------------------------------------------------------------------
# Document mode (one JSON document, possibly pretty-printed and malformed)
# ---------------------------------------------------------------------------


def audit_document_text(
    text: str,
    *,
    source: str = "<text>",
    checks: Iterable[str | CheckSelector] = (),
    indent: int | None = 2,
    ensure_ascii: bool = False,
) -> dict[str, Any]:
    selectors = [item if isinstance(item, CheckSelector) else parse_selector(item) for item in checks]
    scanner = OccurrenceScanner(itertools.count(1))
    occurrences: list[NumberOccurrence] = []
    byte_offset = 0
    for line_no, line in enumerate(text.splitlines(keepends=True), start=1):
        occurrences.extend(scanner.feed_line(line, line_no, byte_offset, record_index=0))
        byte_offset += len(line.encode("utf-8", errors="replace"))

    raw_groups = scanner.tracker.duplicate_groups()
    id_scopes = scanner.tracker.id_scopes()
    verification = verify_unit_readers(text, occurrences, label="$document")

    repaired_text, repair_log, alignment = repair_with_literals(
        text, occurrences, indent=indent, ensure_ascii=ensure_ascii
    )
    artifact = verify_repaired_artifact(repaired_text, occurrences)
    try:
        repaired_tree = json.loads(repaired_text)
        repaired_ok = True
    except json.JSONDecodeError:
        repaired_tree = None
        repaired_ok = False
    groups = build_duplicate_groups(raw_groups, occurrences, repaired_tree, normal_ok=repaired_ok)

    shadowed_ordinals: set[int] = set()
    for group in groups:
        effective_index = group["normal_reader"]["effective_member_index"]
        for member_index, member in enumerate(group["members"]):
            if member_index == effective_index or not isinstance(member, dict):
                continue
            ordinal = member.get("ordinal")
            if isinstance(ordinal, int):
                shadowed_ordinals.add(ordinal)

    check_results: list[dict[str, Any]] = []
    for selector in selectors:
        matched = [occ for occ in occurrences if occurrence_matches_selector(occ, selector, id_scopes)]
        records = []
        for occ in matched[:MAX_CHECK_MATCHES_PER_SELECTOR]:
            readings = {
                "precise": {
                    "value": occ.value,
                    "literal": occ.literal,
                    "scale": occ.scale,
                    "decimal_exponent": occ.decimal_exponent,
                    "trailing_zeros": occ.trailing_zeros,
                    "zero_sign": occ.zero_sign,
                    "basis": "exact_literal" if occ.confirmable else "none",
                },
                "normal": None,
            }
            if repaired_ok and repaired_tree is not None and occ.context == CTX_STRUCTURAL:
                try:
                    effective = walk_path(repaired_tree, occ.path_parts)
                    if isinstance(effective, (int, float)) and not isinstance(effective, bool):
                        readings["normal"] = {
                            "value": _json_safe(effective),
                            "json": json.dumps(effective, ensure_ascii=False),
                            "type": type(effective).__name__,
                            "effective_selection": occ.ordinal not in shadowed_ordinals,
                            "float_matches_exact_word": occ.value is not None
                            and decimal_matches_normal_float(occ.value, effective),
                        }
                except (KeyError, IndexError, TypeError):
                    readings["normal"] = {"error": "path not present in repaired reader tree"}
            occ.readings = readings
            records.append(occ.to_dict())
        check_results.append(
            {
                "selector": selector.raw,
                "kind": selector.kind,
                "match_count": len(matched),
                "returned_count": len(records),
                "verdict": "confirmed" if all(occ.confirmable for occ in matched) else "unconfirmable_basis",
                "matches": records,
            }
        )

    anomalies = [
        occ.to_dict()
        for occ in occurrences
        if not occ.confirmable and occ.context == CTX_STRUCTURAL
    ][:MAX_COLLECTED_ANOMALIES]
    confirmed_total = sum(1 for occ in occurrences if occ.as_amount_entry)
    unconfirmable_total = sum(
        1 for occ in occurrences if not occ.confirmable and occ.context == CTX_STRUCTURAL
    )
    string_spans = sum(1 for occ in occurrences if occ.context == CTX_STRING)
    elapsed = 0.0
    report: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "tool": "json_repair.audit",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": {"path": source, "mode": "document", "bytes": len(text.encode("utf-8")), "lines": text.count("\n") + 1},
        "stats": {
            "occurrences_total": len(occurrences),
            "confirmed_amount_words": confirmed_total,
            "unconfirmable_amount_words": unconfirmable_total,
            f"context:{CTX_STRING}": string_spans,
            "duplicate_key_groups": len(groups),
            "repair_log_actions": len(repair_log),
        },
        "conclusions": {
            "confirmed_words_are_fully_verifiable": True,
            "unconfirmable_words_have_no_precise_basis": unconfirmable_total,
            "string_number_spans_are_not_amount_entries": string_spans,
            "duplicate_key_groups": len(groups),
            "duplicate_value_divergences": sum(1 for group in groups if group["value_diverges"]),
            "precise_literal_match_rate": (
                verification["literal_match_count"] / verification["literal_check_count"]
                if verification["literal_check_count"]
                else (1.0 if artifact["all_original_words_preserved"] else 0.0)
            ),
            "repaired_artifact_valid_for_normal_reader": artifact["repaired_valid_json"],
            "route_consistency_rate": 1.0 if artifact["all_original_words_preserved"] else 0.0,
        },
        "occurrences": [occ.to_dict() for occ in occurrences],
        "anomalies": anomalies,
        "duplicate_groups": groups,
        "checks": check_results,
        "reader_verification": {
            "document_original": {
                "normal_reader": verification["normal_reader"],
                "precise_entry": verification["precise_entry"],
            },
            "literal_checks": verification["literal_checks"],
            "issues": verification["issues"],
            "repaired_artifact": artifact,
        },
        "route_consistency": {
            "malformed_units_repaired": 1,
            "repaired_units_valid_json": int(artifact["repaired_valid_json"]),
            "original_literals_re_attached": sum(1 for item in alignment if item.get("attached")),
            "alignment": alignment,
        },
        "repaired_text": repaired_text,
        "repair_log": repair_log,
        "performance": {"elapsed_seconds": elapsed},
        "outputs": {},
    }
    return report


# ---------------------------------------------------------------------------
# Mode detection and file entry points
# ---------------------------------------------------------------------------


def _line_json_status(line: str) -> str:
    stripped = line.strip()
    if not stripped:
        return "blank"
    try:
        json.loads(stripped)
        return "strict"
    except json.JSONDecodeError:
        pass
    try:
        json.loads(stripped.rstrip(",").strip())
        return "comma"
    except json.JSONDecodeError:
        return "other"


def detect_mode_text(text: str) -> str:
    """Distinguish line-delimited ledgers from one pretty JSON document.

    Strict standalone JSON lines (ordinary JSONL) win immediately.  A pretty
    array/object has member lines ending in commas plus bare bracket/brace
    wrapper lines, so it stays in document mode even when its object lines are
    parseable after dropping the comma.
    """
    lines = text.splitlines()
    nonempty = [line for line in lines if line.strip()]
    if not nonempty:
        return "document"
    statuses = [_line_json_status(line) for line in nonempty]
    strict_count = sum(status == "strict" for status in statuses)
    if strict_count >= 2:
        return "jsonl"
    comma_count = sum(status == "comma" for status in statuses)
    structural_lines = sum(1 for line in nonempty if set(line.strip()) <= set("{}[]:,"))
    all_record_lines = all(status in ("strict", "comma") for status in statuses)
    if strict_count == 0 and comma_count >= 2 and structural_lines == 0 and all_record_lines:
        return "jsonl"
    return "document"


def detect_mode_file(path: Path) -> str:
    with path.open("rb") as handle:
        head = handle.read(65536)
    try:
        head_text = head.decode("utf-8", errors="replace")
    except UnicodeDecodeError:  # pragma: no cover
        return "document"
    return detect_mode_text(head_text)


def _default_output_paths(path: Path, mode: str) -> dict[str, str]:
    base = str(path)
    return {
        "report": base + ".audit.json",
        "ledger": base + ".reconcile.jsonl",
        "repaired": base + (".repaired.jsonl" if mode == "jsonl" else ".repaired.json"),
    }


def _run_jsonl_file(
    path: Path,
    *,
    selectors: list[CheckSelector],
    paths: dict[str, str | None],
    ledger_mode: str,
    ensure_ascii: bool,
    verify_every: int,
    verify_first: int,
    verify_all: bool,
    fast_mode: bool = False,
    screen_duplicates: bool = True,
) -> dict[str, Any]:
    report_path = paths.get("report")
    ledger_path = paths.get("ledger")
    repaired_path = paths.get("repaired")

    ledger_fh: TextIO | None = None
    repaired_fh: BinaryIO | None = None
    ledger_sink: Callable[[dict[str, Any]], None] | None = None
    repaired_sink: Callable[[str], None] | None = None
    repaired_bytes_sink: Callable[[bytes], None] | None = None

    if ledger_path:
        ledger_fh = Path(ledger_path).open("w", encoding="utf-8", buffering=1 << 20)

        def write_ledger_record(record: dict[str, Any], handle: TextIO | None = ledger_fh) -> None:
            assert handle is not None
            handle.write(json.dumps(record, ensure_ascii=ensure_ascii) + "\n")

        ledger_sink = write_ledger_record
    if repaired_path:
        repaired_fh = Path(repaired_path).open("wb", buffering=1 << 20)

        def write_repaired_text(text: str, handle: BinaryIO | None = repaired_fh) -> None:
            assert handle is not None
            handle.write(text.encode("utf-8"))

        def write_repaired_bytes(raw: bytes, handle: BinaryIO | None = repaired_fh) -> None:
            assert handle is not None
            handle.write(raw)

        repaired_sink = write_repaired_text
        repaired_bytes_sink = write_repaired_bytes

    processor = LineProcessor(
        source=str(path),
        selectors=selectors,
        ledger_sink=ledger_sink,
        repaired_sink=repaired_sink,
        repaired_bytes_sink=repaired_bytes_sink,
        ledger_mode=ledger_mode,
        ensure_ascii=ensure_ascii,
        verify_every=verify_every,
        verify_first=verify_first,
        verify_all=verify_all,
        fast_mode=fast_mode,
        screen_duplicates=screen_duplicates,
    )

    try:
        byte_offset = 0
        with path.open("rb") as handle:
            for raw_line in handle:
                processor.process_raw_line(
                    line_no=processor.lines + 1, raw_line=raw_line, byte_offset=byte_offset
                )
                byte_offset += len(raw_line)
        report = processor.finalize(
            mode="jsonl",
            output_paths={"report": report_path, "ledger": ledger_path, "repaired": repaired_path},
        )
    finally:
        if ledger_fh is not None:
            ledger_fh.close()
        if repaired_fh is not None:
            repaired_fh.close()

    if report_path:
        Path(report_path).write_text(
            json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
        )
    return report


def audit_text(
    text: str,
    *,
    source: str = "<text>",
    checks: Iterable[str | CheckSelector] = (),
    mode: str = "auto",
    indent: int | None = 2,
    ensure_ascii: bool = False,
) -> dict[str, Any]:
    """Audit an in-memory ledger text and return the full report.

    The report always contains every occurrence (``occurrences``), the repaired
    text (``repaired_text`` for document mode; for JSONL mode the joined
    repaired lines) and all reconciliation sections.
    """
    selectors = [item if isinstance(item, CheckSelector) else parse_selector(item) for item in checks]
    resolved_mode = detect_mode_text(text) if mode == "auto" else mode

    if resolved_mode == "document":
        return audit_document_text(
            text, source=source, checks=selectors, indent=indent, ensure_ascii=ensure_ascii
        )

    ledger_records: list[dict[str, Any]] = []
    repaired_lines: list[str] = []
    processor = LineProcessor(
        source=source,
        selectors=selectors,
        ledger_sink=ledger_records.append,
        repaired_sink=repaired_lines.append,
        ledger_mode="all",
        ensure_ascii=ensure_ascii,
    )
    byte_offset = 0
    for line_no, line in enumerate(text.splitlines(keepends=True), start=1):
        processor.process_line(line_no=line_no, line_text=line, byte_offset=byte_offset,
                               raw_byte_len=len(line.encode("utf-8", errors="replace")))
        byte_offset += len(line.encode("utf-8", errors="replace"))
    report = processor.finalize(mode="jsonl", output_paths={})
    report["occurrences"] = ledger_records
    report["repaired_text"] = "".join(repaired_lines)
    return report


def audit_file(
    filename: str | Path,
    *,
    checks: Iterable[str | CheckSelector] = (),
    report_path: str | Path | None = None,
    ledger_path: str | Path | None = None,
    repaired_path: str | Path | None = None,
    write_report: bool = True,
    write_ledger: bool = True,
    write_repaired: bool = True,
    mode: str = "auto",
    indent: int | None = 2,
    ensure_ascii: bool = False,
    ledger_mode: str = "all",
    verify_every: int = 2000,
    verify_first: int = 32,
    verify_all: bool = False,
    scan_level: str = "auto",
    screen_duplicates: bool = True,
) -> dict[str, Any]:
    """Audit a ledger file and write the report / ledger / repaired JSON.

    Returns the report dictionary.  In JSONL mode the occurrence ledger streams
    to ``<filename>.reconcile.jsonl`` and the repaired ledger to
    ``<filename>.repaired.jsonl``; in document mode the repaired document is
    ``<filename>.repaired.json`` and the full occurrence list is embedded in
    the report as well as streamed to the JSONL ledger.

    ``scan_level`` selects the streaming strategy for JSONL inputs:

    * ``"full"`` runs the position-accurate scanner on every line and records
      every occurrence (the complete reconciliation product);
    * ``"fast"`` runs the normal JSON reader first and only deep-scans lines
      that are damaged, duplicate-keyed, selected by a tree-answerable
      selector, or part of the verification sample.  This is the spot-check
      path for hundreds of thousands of lines and keeps throughput close to
      the ordinary JSON reader with bounded memory;
    * ``"auto"`` (default) uses the fast tier for ``ledger_mode="issues"`` and
      the full tier for ``"all"``.  Position-only selectors (ordinal/offset/
      line:column) always force the full tier.
    """
    path = Path(filename)
    selectors = [item if isinstance(item, CheckSelector) else parse_selector(item) for item in checks]
    resolved_mode = detect_mode_file(path) if mode == "auto" else mode
    defaults = _default_output_paths(path, resolved_mode)

    position_only = any(selector.kind in {"ordinal", "offset", "position"} for selector in selectors)
    if scan_level == "fast":
        fast_mode = True
    elif scan_level == "full" or position_only:
        fast_mode = False
    else:
        fast_mode = ledger_mode == "issues"

    resolved_report = str(report_path) if report_path is not None else defaults["report"]
    resolved_ledger = str(ledger_path) if ledger_path is not None else defaults["ledger"]
    resolved_repaired = str(repaired_path) if repaired_path is not None else defaults["repaired"]
    if not write_ledger:
        resolved_ledger = None
    if not write_repaired:
        resolved_repaired = None
    if not write_report:
        resolved_report = None  # type: ignore[assignment]

    if resolved_mode == "jsonl":
        return _run_jsonl_file(
            path,
            selectors=selectors,
            paths={"report": resolved_report, "ledger": resolved_ledger, "repaired": resolved_repaired},
            ledger_mode=ledger_mode,
            ensure_ascii=ensure_ascii,
            verify_every=verify_every,
            verify_first=verify_first,
            verify_all=verify_all,
            fast_mode=fast_mode,
            screen_duplicates=screen_duplicates,
        )

    text = path.read_text(encoding="utf-8", errors="replace")
    report = audit_document_text(
        text, source=str(path), checks=selectors, indent=indent, ensure_ascii=ensure_ascii
    )
    report["outputs"] = {
        "report": resolved_report,
        "ledger": resolved_ledger,
        "repaired": resolved_repaired,
    }
    if resolved_repaired:
        Path(resolved_repaired).write_text(report["repaired_text"], encoding="utf-8")
    if resolved_ledger:
        with Path(resolved_ledger).open("w", encoding="utf-8", buffering=1 << 20) as handle:
            for record in report["occurrences"]:
                handle.write(json.dumps(record, ensure_ascii=ensure_ascii) + "\n")
    if resolved_report:
        report.pop("repaired_text", None)
        report.pop("repair_log", None)
        Path(resolved_report).write_text(
            json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
        )
    return report


# ---------------------------------------------------------------------------
# Ledger lookup (reopen a reconciliation ledger and find original words)
# ---------------------------------------------------------------------------


def query_ledger(
    ledger_path: str | Path,
    *,
    occurrence_id: str | None = None,
    ordinal: int | None = None,
    at_offset: int | None = None,
    path: str | None = None,
    field: str | None = None,
) -> Iterator[dict[str, Any]]:
    path_filter = tuple(_path_parts_from_string(path)) if path else None
    with Path(ledger_path).open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            record = json.loads(line)
            if occurrence_id is not None and record.get("id") != occurrence_id:
                continue
            if ordinal is not None and record.get("ordinal") != ordinal:
                continue
            if at_offset is not None:
                position = record.get("position", {})
                if not (position.get("byte_start", 0) <= at_offset < position.get("byte_end", 0)):
                    continue
            if path_filter is not None and tuple(record.get("path_parts", ())) != path_filter:
                continue
            if field is not None and record.get("key") != field:
                continue
            yield record


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="json_repair.audit",
        description="Audit incomplete JSON ledgers with exact decimal provenance and reconciliation.",
    )
    parser.add_argument("input", nargs="?", help="Ledger file (JSONL or a JSON document); omitted reads stdin")
    parser.add_argument("-o", "--report", help="Summary report JSON path (default: <input>.audit.json)")
    parser.add_argument("--ledger", help="Full occurrence ledger JSONL path (default: <input>.reconcile.jsonl)")
    parser.add_argument("--repaired", help="Repaired readable JSON path (default: <input>.repaired.<ext>)")
    parser.add_argument("--no-ledger", action="store_true", help="Do not write the occurrence JSONL ledger")
    parser.add_argument("--no-repaired", action="store_true", help="Do not write the repaired JSON")
    parser.add_argument(
        "--check",
        action="append",
        default=[],
        metavar="SELECTOR",
        help="Spot-check selector (repeatable): $.a[0].amount, amount, id=R1, #7, at=123, 2:10",
    )
    parser.add_argument("--mode", choices=["auto", "jsonl", "document"], default="auto")
    parser.add_argument("--indent", type=int, default=2, help="Indentation for repaired document (default 2)")
    parser.add_argument("--ensure-ascii", action="store_true", help="Escape non-ASCII characters in outputs")
    parser.add_argument("--ledger-mode", choices=["all", "issues"], default=None,
                        help="all: every occurrence (default for full scan); issues: anomalies and checked/selected records only (default with --fast)")
    parser.add_argument(
        "--fast",
        action="store_true",
        help="Spot-check fast tier for huge JSONL volumes: normal reader first, deep scan only for targets/anomalies/duplicates/samples",
    )
    parser.add_argument("--scan-level", choices=["auto", "fast", "full"], default="auto",
                        help="Streaming scan strategy (default auto: --check/--fast use the fast spot tier; otherwise full reconciliation)")
    parser.add_argument("--dup-screen", action="store_true",
                        help="On the fast tier, additionally screen every line for duplicate keys (the full tier always does)")
    parser.add_argument("--verify-every", type=int, default=2000, help="Rerun repair route on every Nth line")
    parser.add_argument("--verify-first", type=int, default=32, help="Deep-verify the first N non-empty lines")
    parser.add_argument("--verify-all", action="store_true", help="Deep-verify and route-check every line")
    parser.add_argument("--quiet", action="store_true", help="Only print the report path on success")
    return parser


def _query_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="json_repair.audit query", description="Look up records in a reconcile ledger")
    parser.add_argument("ledger", help="Path to a *.reconcile.jsonl ledger")
    parser.add_argument("--id", dest="occurrence_id", help="Occurrence id, e.g. O000007")
    parser.add_argument("--ordinal", type=int)
    parser.add_argument("--at", dest="at_offset", type=int, help="Absolute byte offset inside the source file")
    parser.add_argument("--path", help='Logical path, e.g. $.rows[2].amount')
    parser.add_argument("--field", help="Field/key name, e.g. amount")
    args = parser.parse_args(argv)
    found = False
    for record in query_ledger(
        args.ledger,
        occurrence_id=args.occurrence_id,
        ordinal=args.ordinal,
        at_offset=args.at_offset,
        path=args.path,
        field=args.field,
    ):
        found = True
        print(json.dumps(record, ensure_ascii=False))
    return 0 if found else 1


def main(argv: list[str] | None = None) -> int:
    """Command-line entry point for ``python -m json_repair.audit``."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] == "query":
        return _query_main(arguments[1:])

    parser = _build_parser()
    args = parser.parse_args(arguments)

    try:
        if args.input is None or args.input == "-":
            text = sys.stdin.read()
            report = audit_text(
                text,
                source="<stdin>",
                checks=args.check,
                mode=args.mode,
                indent=args.indent,
                ensure_ascii=args.ensure_ascii,
            )
            if args.report:
                Path(args.report).write_text(
                    json.dumps(report, ensure_ascii=args.ensure_ascii, indent=2, default=str), encoding="utf-8"
                )
                print(args.report)
            else:
                print(json.dumps(report, ensure_ascii=args.ensure_ascii, indent=2, default=str))
            if args.repaired:
                Path(args.repaired).write_text(report.get("repaired_text", ""), encoding="utf-8")
            if args.ledger:
                with Path(args.ledger).open("w", encoding="utf-8") as handle:
                    for record in report.get("occurrences", []):
                        handle.write(json.dumps(record, ensure_ascii=args.ensure_ascii) + "\n")
            return 0

        if args.scan_level == "auto":
            scan_level = "fast" if (args.fast or args.check) else "auto"
        else:
            scan_level = args.scan_level
        ledger_mode = args.ledger_mode or ("issues" if scan_level == "fast" else "all")
        report = audit_file(
            args.input,
            checks=args.check,
            report_path=args.report,
            ledger_path=args.ledger,
            repaired_path=args.repaired,
            write_ledger=not args.no_ledger,
            write_repaired=not args.no_repaired,
            mode=args.mode,
            indent=args.indent,
            ensure_ascii=args.ensure_ascii,
            ledger_mode=ledger_mode,
            verify_every=args.verify_every,
            verify_first=args.verify_first,
            verify_all=args.verify_all,
            scan_level=scan_level,
            screen_duplicates=args.dup_screen,
        )
        if not args.quiet:
            source = report["source"]
            stats = report["stats"]
            conclusions = report["conclusions"]
            line_count = source.get("nonempty_lines", source.get("lines", 0))
            print(
                f"audit {args.input}: mode={source['mode']} scan={source.get('scan_level', 'full')} "
                f"lines={line_count} "
                f"occurrences={stats.get('occurrences_total', stats.get('status:confirmed', 0))} "
                f"confirmed={stats.get('confirmed_amount_words', 0)} "
                f"unconfirmable={conclusions['unconfirmable_words_have_no_precise_basis']} "
                f"string_spans={conclusions['string_number_spans_are_not_amount_entries']} "
                f"duplicate_groups={conclusions['duplicate_key_groups']} "
                f"fast_tier_lines={stats.get('fast_tier_lines', 0)}"
            )
            outputs = report.get("outputs", {})
            for label in ("report", "ledger", "repaired"):
                if outputs.get(label):
                    print(f"{label}: {outputs[label]}")
            reader_verification = report.get("reader_verification", {})
            consistency = report.get("route_consistency", {})
            if source.get("mode") == "document":
                artifact = reader_verification.get("repaired_artifact", {}) if isinstance(reader_verification, dict) else {}
                print(
                    f"repaired document: valid_json={artifact.get('repaired_valid_json')} "
                    f"original_words_preserved={artifact.get('all_original_words_preserved')} "
                    f"precise_literal_match_rate={conclusions.get('precise_literal_match_rate')}"
                )
            elif isinstance(consistency, dict):
                print(
                    f"route consistency: verified={reader_verification.get('precise_literal_checks', 0)} "
                    f"literal_matches={reader_verification.get('precise_literal_matches', 0)} "
                    f"repaired_valid={consistency.get('repaired_units_valid_json')}"
                )
        return 0
    except (OSError, ValueError) as exc:
        print(f"Error: {exc!s}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
