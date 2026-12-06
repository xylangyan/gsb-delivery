# SPDX-License-Identifier: MIT OR Apache-2.0
# This file is dual licensed under the terms of the Apache License, Version
# 2.0, and the MIT License.  See the LICENSE file in the root of this
# repository for complete details.

"""
A local sidecar index for lines rendered by
`structlog.processors.LogfmtRenderer`.

A rendered *logfmt* line is inherently ambiguous: ``key=`` can stand for a
missing field, a `None` value, or an empty string; ``key=false`` can stand
for either the boolean ``False`` or the string ``"false"``.  A *ticket*
records the finite set of permitted original values per field.  With it, the
exact number of permitted structures that render to a given line can be
counted, and a small ordinal can be stored next to that line to recover the
original structure unambiguously.

The rendered *logfmt* text is never altered.  Only the ordinal, as a fixed
width binary string, is stored separately.  Every byte of the rendered line
is produced by `structlog.processors.LogfmtRenderer` itself, so the sidecar
follows the renderer's quoting and escaping rules instead of re-implementing
a parser.

This is deliberately not a general *logfmt* parser: values are never guessed
by splitting words, whitespace, or by reusing identical literals.  Every
explanation must come from the ticket's candidates.

.. versionadded:: 26.2.0
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final


__all__ = [
    "ABSENT",
    "MISSING",
    "InvalidOrdinalError",
    "InvalidStructureError",
    "LogfmtLineAnalysis",
    "LogfmtSidecar",
    "LogfmtSidecarError",
    "LogfmtSidecarIndex",
    "LogfmtTicket",
    "SidecarAmbiguousError",
    "SidecarIndex",
    "SidecarTicket",
    "SidecarValue",
    "UnrecognizedLineError",
    "analyze",
    "count_explanations",
    "decode_ordinal",
    "encode_ordinal",
]


#: A permitted value in a ticket.
SidecarValue = str | int | bool | None


class _Missing:
    """
    Singleton marker for "the field is absent from the original structure".

    This is distinct from `None`, which is an explicit null.
    """

    __slots__ = ()

    def __repr__(self) -> str:
        return "MISSING"

    def __reduce__(self) -> str:
        return "MISSING"


MISSING: Final = _Missing()
ABSENT: Final = MISSING


class LogfmtSidecarError(ValueError):
    """
    Base class for lines or ordinals a ticket can't explain.

    Such lines and ordinals have to be reported separately; they must not be
    guessed at.
    """


class SidecarAmbiguousError(LogfmtSidecarError):
    """
    Historical name for `LogfmtSidecarError`.
    """


class UnrecognizedLineError(LogfmtSidecarError):
    """
    No permitted structure renders to the line.
    """


class InvalidOrdinalError(LogfmtSidecarError):
    """
    The ordinal is malformed or outside the line's permitted range.
    """


class InvalidStructureError(LogfmtSidecarError):
    """
    The structure isn't permitted by the ticket or doesn't render to the line.
    """


def _identity(value: Any) -> tuple[int, Any]:
    """
    Type-aware identity, so ``False`` and ``"false"`` stay different while
    duplicate equal values collapse.
    """
    if value is MISSING:
        return 0, None
    if isinstance(value, bool):
        return 1, value
    if isinstance(value, int):
        return 2, int(value)
    if isinstance(value, str):
        return 3, value
    if value is None:
        return 4, None

    return 5, value


def _normalize(value: Any) -> SidecarValue:
    """
    Limit candidates to plain strings, integers, booleans, `None`, and
    ``MISSING``.

    `bool` is checked before `int`, because `bool` is an `int` subclass.
    """
    if value is MISSING:
        return MISSING
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value
    if isinstance(value, int):
        return int(value)

    msg = (
        f"invalid sidecar candidate {value!r}: only plain str, int, bool, "
        "None, or MISSING are allowed"
    )
    raise TypeError(msg)


def _bit_width(count: int) -> int:
    """
    Minimum bits that can hold *count* zero-based ordinals.

    A line with a single explanation needs no bits at all.
    """
    return 0 if count <= 1 else (count - 1).bit_length()


@dataclass(frozen=True)
class LogfmtTicket:
    """
    The fixed codebook for one kind of record.

    Args:
        key_order:
            The exact field order, as passed to `LogfmtRenderer`.  Every key
            may appear only once.

        fields:
            Mapping from key to its finite candidate sequence.  Candidates
            are plain `str`, `int`, `bool`, `None`, or ``MISSING``.

            Candidate order is meaningful: it defines the order of ordinals.
            ``MISSING`` stands for a field that's absent from the original
            structure; `None` is an explicit null.

            With *drop_missing* off, a ``MISSING`` field and an explicit `None`
            are distinct original structures, but `LogfmtRenderer` renders
            both as ``key=`` -- just like an empty string.  All three therefore
            count as separate explanations of ``key=``.  With *drop_missing*
            on, a ``MISSING`` field is dropped and leaves no bytes in the line.

            Duplicate candidates of the same type and value collapse to their
            first occurrence.  Different types never collapse: ``False`` and
            ``"false"`` are two candidates although they render to the same
            bytes.

        drop_missing:
            As passed to `LogfmtRenderer`.

        bool_as_flag:
            As passed to `LogfmtRenderer`.

        missing:
            Convenience for tickets that keep ``MISSING`` out of *fields*.
            Each listed key gets a ``MISSING`` candidate at the front.

    Raises:
        ValueError: If keys are duplicated or a key has no candidates.

        TypeError: If a candidate isn't a plain string, integer, boolean,
            `None`, or ``MISSING``.

    .. versionadded:: 26.2.0
    """

    key_order: Sequence[str]
    fields: Mapping[str, Sequence[Any]]
    drop_missing: bool = False
    bool_as_flag: bool = False
    missing: Sequence[str] = ()

    def __post_init__(self) -> None:
        keys = tuple(self.key_order)
        if len(keys) != len(set(keys)):
            msg = "sidecar key_order must not contain duplicate keys"
            raise ValueError(msg)

        known = set(keys)
        unknown = set(self.fields) - known
        if unknown:
            msg = "sidecar fields not in key_order: " + ", ".join(
                sorted(map(repr, unknown))
            )
            raise ValueError(msg)

        unknown_missing = set(self.missing) - known
        if unknown_missing:
            msg = "sidecar missing keys not in key_order: " + ", ".join(
                sorted(map(repr, unknown_missing))
            )
            raise ValueError(msg)

        columns: dict[str, tuple[Any, ...]] = {}
        for key in keys:
            raw = self.fields.get(key)
            if raw is None:
                msg = f"sidecar key {key!r} has no candidates"
                raise ValueError(msg)
            if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
                msg = (
                    f"sidecar candidates for {key!r} must be a sequence, "
                    f"not {type(raw).__name__}"
                )
                raise TypeError(msg)

            candidates: list[Any] = []
            seen: set[tuple[int, Any]] = set()

            if key in self.missing:
                candidates.append(MISSING)

            for raw_candidate in raw:
                candidate = _normalize(raw_candidate)
                marker = _identity(candidate)
                if marker in seen:
                    continue
                seen.add(marker)
                candidates.append(candidate)

            if not candidates:
                msg = f"sidecar key {key!r} has no candidates"
                raise ValueError(msg)

            columns[key] = tuple(candidates)

        object.__setattr__(self, "key_order", keys)
        object.__setattr__(self, "fields", dict(self.fields))
        object.__setattr__(self, "missing", tuple(self.missing))
        object.__setattr__(self, "_columns", columns)

    @classmethod
    def from_dict(cls, ticket: Mapping[str, Any]) -> LogfmtTicket:
        """
        Build a ticket from a plain mapping with the field names as keys.
        """
        allowed = {
            "key_order",
            "fields",
            "drop_missing",
            "bool_as_flag",
            "missing",
        }
        unknown = set(ticket) - allowed
        if unknown:
            msg = "unknown ticket keys: " + ", ".join(
                sorted(map(repr, unknown))
            )
            raise ValueError(msg)

        return cls(**ticket)

    def candidates(self, key: str) -> tuple[Any, ...]:
        """
        Return the normalized, de-duplicated candidates for *key*.
        """
        if key not in self._columns:
            msg = f"sidecar key {key!r} isn't part of key_order"
            raise KeyError(msg)

        return self._columns[key]


def _advance(
    line: str, pos: int, started: bool, segment: str
) -> tuple[int, bool] | None:
    """
    Follow one rendered field segment, or return `None` if it doesn't fit.

    A non-empty segment is preceded by one space unless it's the first
    emitted field.  An empty segment means the field was dropped entirely.
    """
    if not segment:
        return pos, started

    prefix = (" " if started else "") + segment
    if not line.startswith(prefix, pos):
        return None

    return pos + len(prefix), True


class _Analyzer:
    """
    Prefix-pruned dynamic programming over ``(field, position, started)``.

    Only positions reachable by following prefixes that agree with the line
    are ever visited, so the full Cartesian product is never materialized,
    no matter how many columns a ticket has.
    """

    def __init__(self, line: str, columns: Sequence[Sequence[str]]) -> None:
        self.line = line
        self.columns = columns
        self.reachable = self._reachable()
        self.table = self._table()

    def _reachable(self) -> list[set[tuple[int, bool]]]:
        states: list[set[tuple[int, bool]]] = [{(0, False)}]

        for field_segments in self.columns:
            nxt: set[tuple[int, bool]] = set()
            for pos, started in states[-1]:
                for segment in field_segments:
                    advanced = _advance(self.line, pos, started, segment)
                    if advanced is not None:
                        nxt.add(advanced)
            states.append(nxt)

        return states

    def _table(self) -> list[dict[tuple[int, bool], int]]:
        last: dict[tuple[int, bool], int] = {
            (len(self.line), started): 1 for started in (False, True)
        }
        table = [last]

        for fidx in range(len(self.columns) - 1, -1, -1):
            counts: dict[tuple[int, bool], int] = {}
            for pos, started in self.reachable[fidx]:
                total = 0
                for segment in self.columns[fidx]:
                    advanced = _advance(self.line, pos, started, segment)
                    if advanced is None:
                        continue
                    total += table[0].get(advanced, 0)
                counts[(pos, started)] = total
            table.insert(0, counts)

        return table

    def total(self) -> int:
        return self.table[0].get((0, False), 0)

    def branch(self, fidx: int, pos: int, started: bool, idx: int) -> int:
        """
        Count completions after choosing candidate *idx* of field *fidx*.
        """
        advanced = _advance(self.line, pos, started, self.columns[fidx][idx])
        if advanced is None:
            return 0

        return self.table[fidx + 1].get(advanced, 0)

    def ordinal(self, indices: Sequence[int]) -> int:
        """
        Return the zero-based ordinal of a candidate combination.

        The ordering is the ticket's: fields by *key_order*, candidates within
        each field by ticket order.
        """
        pos = 0
        started = False
        ordinal = 0

        for fidx, idx in enumerate(indices):
            if not 0 <= idx < len(self.columns[fidx]):
                msg = f"candidate index {idx} out of range for field {fidx}"
                raise InvalidStructureError(msg)

            ordinal += sum(
                self.branch(fidx, pos, started, earlier)
                for earlier in range(idx)
            )

            advanced = _advance(
                self.line, pos, started, self.columns[fidx][idx]
            )
            if advanced is None:
                msg = "structure doesn't render to the given line"
                raise InvalidStructureError(msg)

            pos, started = advanced

        if (pos, started) not in self.table[-1]:
            msg = "structure doesn't render to the given line"
            raise InvalidStructureError(msg)

        return ordinal

    def indices(self, ordinal: int) -> list[int]:
        """
        Decode a zero-based ordinal into candidate indices.
        """
        total = self.total()
        if ordinal < 0 or ordinal >= total:
            msg = (
                f"ordinal {ordinal} is out of range for a line with "
                f"{total} explanation(s)"
            )
            raise InvalidOrdinalError(msg)

        pos = 0
        started = False
        result: list[int] = []

        for fidx in range(len(self.columns)):
            for idx in range(len(self.columns[fidx])):
                count = self.branch(fidx, pos, started, idx)
                if ordinal < count:
                    result.append(idx)
                    advanced = _advance(
                        self.line, pos, started, self.columns[fidx][idx]
                    )
                    if advanced is None:
                        msg = "ordinal doesn't map back to the line"
                        raise InvalidOrdinalError(msg)
                    pos, started = advanced
                    break
                ordinal -= count
            else:
                msg = "ordinal doesn't map back to the line"
                raise InvalidOrdinalError(msg)

        if (pos, started) not in self.table[-1]:
            msg = "ordinal doesn't map back to the line"
            raise InvalidOrdinalError(msg)

        return result


@dataclass(frozen=True)
class LogfmtLineAnalysis:
    """
    The ambiguity of one already-rendered line.

    Attributes:
        line: The *logfmt* line itself; it's never modified.

        count: Exact number of permitted structures that render to *line*.

        bit_width:
            Minimum number of binary digits that holds any ordinal of this
            line.  It's zero when there's exactly one explanation.
    """

    line: str
    count: int
    bit_width: int


class LogfmtSidecar:
    """
    Count, encode, and decode the ambiguity of rendered *logfmt* lines.

    Args:
        ticket:
            A `LogfmtTicket` (or a mapping accepted by
            `LogfmtTicket.from_dict`), or `None` to build one from the keyword
            arguments.

        key_order:
            Shorthand for ``ticket.key_order`` when *ticket* is `None`.

        fields:
            Shorthand for ``ticket.fields`` when *ticket* is `None`.

        drop_missing:
            Shorthand for ``ticket.drop_missing`` when *ticket* is `None`.

        bool_as_flag:
            Shorthand for ``ticket.bool_as_flag`` when *ticket* is `None`.

        missing:
            Shorthand for ``ticket.missing`` when *ticket* is `None`.

    .. versionadded:: 26.2.0
    """

    def __init__(
        self,
        ticket: LogfmtTicket | Mapping[str, Any] | None = None,
        *,
        key_order: Sequence[str] | None = None,
        fields: Mapping[str, Sequence[Any]] | None = None,
        drop_missing: bool = False,
        bool_as_flag: bool = False,
        missing: Sequence[str] = (),
    ) -> None:
        if isinstance(ticket, Mapping):
            ticket = LogfmtTicket.from_dict(ticket)

        if ticket is not None:
            if key_order is not None or fields is not None:
                msg = "pass either a ticket or key_order/fields, not both"
                raise TypeError(msg)
            self.ticket = ticket
        else:
            if key_order is None or fields is None:
                msg = "key_order and fields are required"
                raise TypeError(msg)
            self.ticket = LogfmtTicket(
                key_order=key_order,
                fields=fields,
                drop_missing=drop_missing,
                bool_as_flag=bool_as_flag,
                missing=missing,
            )

        self._segments = tuple(
            tuple(
                self._render_candidate(key, candidate)
                for candidate in self.ticket.candidates(key)
            )
            for key in self.ticket.key_order
        )

    @property
    def key_order(self) -> tuple[str, ...]:
        """
        The ticket's field order.
        """
        return tuple(self.ticket.key_order)

    def _renderer(self, key: str):
        from .processors import LogfmtRenderer

        return LogfmtRenderer(
            sort_keys=False,
            key_order=[key],
            drop_missing=self.ticket.drop_missing,
            bool_as_flag=self.ticket.bool_as_flag,
        )

    def _render_candidate(self, key: str, candidate: Any) -> str:
        """
        Render one candidate through the real renderer.

        A missing candidate is rendered as a field that's absent from the
        event dict; the renderer treats that exactly like a `None` value in a
        fixed *key_order*.
        """
        renderer = self._renderer(key)
        if candidate is MISSING:
            return renderer(None, "", {})

        return renderer(None, "", {key: candidate})

    def render(self, structure: Any) -> str:
        """
        Render *structure* with the real `LogfmtRenderer`.

        *structure* may be a mapping keyed by field, or a sequence of values
        in *key_order*.  ``MISSING`` (or an absent key in a mapping) means the
        field wasn't present in the original structure.
        """
        values = self._structure_values(structure)

        event_dict = {
            key: value
            for key, value in zip(self.ticket.key_order, values, strict=True)
            if value is not MISSING
        }

        from .processors import LogfmtRenderer

        return LogfmtRenderer(
            sort_keys=False,
            key_order=self.ticket.key_order,
            drop_missing=self.ticket.drop_missing,
            bool_as_flag=self.ticket.bool_as_flag,
        )(None, "", event_dict)

    def count(self, line: str) -> int:
        """
        Return the exact number of permitted structures rendering to *line*.

        Zero means the line can't be explained by this ticket.
        """
        return self._analyzer(line).total()

    match_count = count

    def analyze(self, line: str) -> LogfmtLineAnalysis:
        """
        Return the explanation count and the minimal sidecar width of *line*.

        Raises:
            UnrecognizedLineError: If the ticket permits no explanation.
        """
        count = self.count(line)
        if count == 0:
            msg = f"no permitted structure renders to {line!r}"
            raise UnrecognizedLineError(msg)

        return LogfmtLineAnalysis(
            line=line, count=count, bit_width=_bit_width(count)
        )

    def bit_width(self, line: str) -> int:
        """
        Return the minimum sidecar width for *line*.

        Raises:
            UnrecognizedLineError: If the ticket permits no explanation.
        """
        return self.analyze(line).bit_width

    def ordinal(self, line: str, structure: Any) -> int:
        """
        Return the zero-based ordinal of *structure* among all structures
        that render to *line*.

        The ordering follows the ticket's candidate order.  Raises
        `InvalidStructureError` if the structure isn't permitted or doesn't
        render to *line*.
        """
        analyzer = self._analyzer(line)

        return analyzer.ordinal(self._indices(structure))

    def encode(self, line: Any, structure: Any | None = None) -> str:
        """
        Return the fixed-width binary sidecar bits for one occurrence.

        Call it as ``encode(line, structure)`` for a known original
        structure, or as ``encode(structure)`` to render it first.

        The result is exactly ``bit_width(line)`` characters long.  A line
        with a single explanation yields ``""``.
        """
        if structure is None:
            rendered = self.render(line)
            original = line
        else:
            original = structure
            rendered = line if isinstance(line, str) else self.render(line)

        indices = self._indices(original)
        ordinal = self._analyzer(rendered).ordinal(indices)
        width = self.bit_width(rendered)

        if width == 0:
            return ""

        return format(ordinal, f"0{width}b")

    bits = encode

    def encode_structure(self, structure: Any) -> tuple[str, str]:
        """
        Render *structure* and return ``(line, sidecar_bits)``.
        """
        line = self.render(structure)

        return line, self.encode(line, structure)

    def decode(self, line: str, bits: str) -> dict[str, SidecarValue]:
        """
        Recover the original structure from *line* and its sidecar *bits*.

        Absent fields are omitted from the returned mapping; explicit nulls
        are present with a value of `None`.

        Raises:
            UnrecognizedLineError: If the ticket permits no explanation.

            InvalidOrdinalError: If *bits* is malformed or out of range.
        """
        if not isinstance(bits, str):
            msg = f"bits must be str, not {type(bits).__name__}"
            raise TypeError(msg)

        analysis = self.analyze(line)
        if analysis.bit_width == 0:
            if bits:
                msg = f"line needs no sidecar bits, got {bits!r}"
                raise InvalidOrdinalError(msg)
            ordinal = 0
        else:
            if len(bits) != analysis.bit_width or set(bits) - {"0", "1"}:
                msg = (
                    f"expected {analysis.bit_width} binary digits, "
                    f"got {bits!r}"
                )
                raise InvalidOrdinalError(msg)
            ordinal = int(bits, 2)

        indices = self._analyzer(line).indices(ordinal)

        return self._structure(indices)

    restore = decode

    def try_decode(
        self, line: str, bits: str
    ) -> dict[str, SidecarValue] | None:
        """
        Like `decode`, but return `None` instead of raising for lines or
        ordinals the ticket can't explain.
        """
        try:
            return self.decode(line, bits)
        except LogfmtSidecarError:
            return None

    def _analyzer(self, line: str) -> _Analyzer:
        if not isinstance(line, str):
            msg = f"line must be str, not {type(line).__name__}"
            raise TypeError(msg)

        return _Analyzer(line, self._segments)

    def _structure(self, indices: Sequence[int]) -> dict[str, SidecarValue]:
        result: dict[str, SidecarValue] = {}
        for key, idx in zip(self.ticket.key_order, indices, strict=True):
            candidate = self.ticket.candidates(key)[idx]
            if candidate is MISSING:
                continue
            result[key] = candidate

        return result

    def _structure_values(self, structure: Any) -> tuple[Any, ...]:
        if isinstance(structure, Mapping):
            unknown = set(structure) - set(self.ticket.key_order)
            if unknown:
                msg = "structure has keys not in the ticket: " + ", ".join(
                    sorted(map(repr, unknown))
                )
                raise InvalidStructureError(msg)

            return tuple(
                structure.get(key, MISSING) for key in self.ticket.key_order
            )

        if isinstance(structure, (str, bytes)) or not isinstance(
            structure, Sequence
        ):
            msg = (
                "structure must be a mapping or a sequence in key_order, "
                f"not {type(structure).__name__}"
            )
            raise InvalidStructureError(msg)

        if len(structure) != len(self.ticket.key_order):
            msg = (
                f"structure has {len(structure)} values, "
                f"expected {len(self.ticket.key_order)}"
            )
            raise InvalidStructureError(msg)

        return tuple(structure)

    def _indices(self, structure: Any) -> tuple[int, ...]:
        values = self._structure_values(structure)
        indices = []
        for key, value in zip(self.ticket.key_order, values, strict=True):
            normalized = _normalize(value)
            identity = _identity(normalized)
            for idx, candidate in enumerate(self.ticket.candidates(key)):
                if _identity(candidate) == identity:
                    indices.append(idx)
                    break
            else:
                msg = f"value {value!r} isn't a candidate for key {key!r}"
                raise InvalidStructureError(msg)

        return tuple(indices)


class LogfmtSidecarIndex:
    """
    A thin convenience wrapper around `LogfmtSidecar`.

    The index is stateless across lines: repeated identical lines are encoded
    independently, so each occurrence may carry a different ordinal.

    Args:
        ticket:
            As for `LogfmtSidecar`.

        kwargs:
            As for `LogfmtSidecar`.
    """

    def __init__(
        self,
        ticket: LogfmtTicket | Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        self.sidecar = LogfmtSidecar(ticket, **kwargs)

    def count(self, line: str) -> int:
        return self.sidecar.count(line)

    def analyze(self, line: str) -> LogfmtLineAnalysis:
        return self.sidecar.analyze(line)

    def encode(self, line: Any, structure: Any | None = None) -> str:
        return self.sidecar.encode(line, structure)

    def decode(self, line: str, bits: str) -> dict[str, SidecarValue]:
        return self.sidecar.decode(line, bits)

    def try_decode(
        self, line: str, bits: str
    ) -> dict[str, SidecarValue] | None:
        return self.sidecar.try_decode(line, bits)


#: Short aliases that read well in call sites.
SidecarTicket = LogfmtTicket
SidecarIndex = LogfmtSidecarIndex


def _as_sidecar(codebook: Any) -> LogfmtSidecar:
    if isinstance(codebook, LogfmtSidecar):
        return codebook
    if isinstance(codebook, LogfmtSidecarIndex):
        return codebook.sidecar
    if isinstance(codebook, LogfmtTicket):
        return LogfmtSidecar(codebook)
    if isinstance(codebook, Mapping):
        return LogfmtSidecar(codebook)

    msg = (
        "expected a LogfmtTicket, LogfmtSidecar, mapping, or "
        f"LogfmtSidecarIndex, not {type(codebook).__name__}"
    )
    raise TypeError(msg)


def count_explanations(codebook: Any, line: str) -> int:
    """
    Return how many permitted structures render to *line* under *codebook*.
    """
    return _as_sidecar(codebook).count(line)


def analyze(codebook: Any, line: str) -> LogfmtLineAnalysis:
    """
    Return the `LogfmtLineAnalysis` of *line* under *codebook*.
    """
    return _as_sidecar(codebook).analyze(line)


def encode_ordinal(codebook: Any, line: str, structure: Any) -> str:
    """
    Encode *structure* as fixed-width bits for *line* under *codebook*.
    """
    return _as_sidecar(codebook).encode(line, structure)


def decode_ordinal(
    codebook: Any, line: str, bits: str
) -> dict[str, SidecarValue]:
    """
    Decode *bits* for *line* under *codebook*.
    """
    return _as_sidecar(codebook).decode(line, bits)
