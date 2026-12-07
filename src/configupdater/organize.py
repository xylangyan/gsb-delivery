"""Offline consolidation of legacy INI scrolls with duplicate sections/keys.

The collection station keeps old INI papers that allow several sections with the
same name and several configuration items whose keys only differ in casing
(``Port`` vs ``PORT``).  The successor tool reads such a scroll with a fixed
:class:`~configupdater.configupdater.ConfigUpdater` setup (by default
``strict=False`` and the default ``str.lower`` case folding).  Whenever a
supervisor withdraws the current first item for a key, the successor deletes
that first item and reads the next candidate from the *same* section block it
reached -- which is always the first section block carrying the requested name
(``document["name"]``).  Backup entries written on later pages therefore have
to be moved, as whole original blocks with their bytes untouched, to approved
sockets inside the sections the tickets actually read.

This module adds the offline entry point for that job.  It takes a *work order*
(the original INI text, the fixed reader setups, the exact movable original
blocks with their locations and the approved sockets together with the signed
tickets), searches the minimum number of one-time block moves that lets every
ticket pass when replayed from a fresh copy of the single shared finished
scroll, and returns:

* the finished ``scroll`` text (the "整理卷"), with section headers in their
  original order and every comment, blank line and unmoved item kept in its
  original bytes and relative order;
* the ``moves`` manifest with the destination of every original block (the
  "原块去向");
* per-ticket step ledgers (values, missing items and the exact original block
  each read resolves to) produced by re-opening the same scroll with the
  ticket's own reader setup and performing the signed delete-first sequence
  through the normal ConfigUpdater entries;
* diagnostics when no arrangement is feasible, naming the mutually occupying
  original blocks or the segment that blocks lookup (e.g. a backup swallowed as
  a continuation of the preceding option).

The search screens candidates with a small line-local model of the parser's
option/continuation rules (it never re-parses the whole scroll per candidate);
only the winning arrangement -- and the best-effort candidate on failure -- is
verified with the real ConfigUpdater replay.

Work orders are plain JSON-compatible mappings.  Minimal example::

    {
      "source": "[ingest]\\nPort=cold\\n[ingest]\\nPORT=warm\\n[retry]\\nPort=hot\\n",
      "readers": {"default": {"strict": false, "optionxform": "lower"}},
      "blocks": [
        {"id": "warm",
         "location": {"section": "ingest", "section_occurrence": 1,
                      "option": "PORT", "option_occurrence": 0},
         "sockets": ["after-cold", "after-hot"]}
      ],
      "sockets": [
        {"id": "after-cold", "section": "ingest", "section_occurrence": 0,
         "anchor": {"kind": "option", "raw_key": "Port", "occurrence": 0},
         "position": "after"},
        {"id": "after-hot", "section": "retry", "section_occurrence": 0,
         "anchor": {"kind": "option", "raw_key": "Port", "occurrence": 0},
         "position": "after"}
      ],
      "tickets": [
        {"id": "jia", "reader": "default", "section": "ingest",
         "steps": [
           {"op": "delete_first", "key": "port"},
           {"op": "read", "key": "port",
            "expect": {"state": "value", "value": "warm", "origin": "warm"}}
         ]}
      ]
    }

The command line reads such a work order::

    python -m configupdater.organize work_order.json --scroll-out scroll.ini \\
        --report-out report.json

The finished scroll never executes the ticket deletions: every deletion happens
on a fresh copy inside the verification replay only.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, cast

from .block import Block, Comment, Space
from .configupdater import ConfigUpdater
from .option import Option
from .parser import Parser
from .section import Section

__all__ = [
    "Diagnostic",
    "Expectation",
    "MovableBlock",
    "MoveRecord",
    "Observation",
    "OrganizeError",
    "OrganizeResult",
    "Organizer",
    "ReaderSpec",
    "Socket",
    "StepReport",
    "StepSpec",
    "Ticket",
    "TicketReport",
    "WorkOrder",
    "main",
    "organize",
    "organize_ini",
    "organize_work_order",
]

# ---------------------------------------------------------------------------
# Specs (the declarative work-order vocabulary)
# ---------------------------------------------------------------------------

XformName = Literal["lower", "upper", "keep"]
ReadState = Literal["value", "empty", "no_value", "missing", "section_missing"]


class OrganizeError(ValueError):
    """The work order is malformed or references blocks/sockets that do not exist."""


def _tuple_str(value: Any, field_name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        return tuple(str(item) for item in value)
    raise OrganizeError(f"Field {field_name!r} must be a string or a list of strings")


def _mapping(value: Any, field_name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise OrganizeError(f"Field {field_name!r} must be a JSON object")
    return value


@dataclass(frozen=True)
class ReaderSpec:
    """A fixed ConfigUpdater reading setup used by one or more tickets.

    Args:
        name: stable name referenced by tickets.
        strict: passed to :class:`ConfigUpdater` (the legacy papers require
            ``False`` for duplicate sections).
        allow_no_value: allow valueless options (``Key`` without delimiter).
        empty_lines_in_values: ``True`` keeps blank lines inside multi-line
            values; ``False`` makes a blank line end the current value.
        optionxform: ``"lower"`` (default, like :meth:`Document.optionxform`),
            ``"upper"``, ``"keep"`` (case-sensitive) or a callable.
    """

    name: str = "default"
    strict: bool = False
    allow_no_value: bool = False
    delimiters: tuple[str, ...] = ("=", ":")
    comment_prefixes: tuple[str, ...] = ("#", ";")
    inline_comment_prefixes: tuple[str, ...] | None = None
    empty_lines_in_values: bool = True
    space_around_delimiters: bool = True
    optionxform: XformName | Callable[[str], str] = "lower"

    @classmethod
    def coerce(cls, data: Any, name: str = "default") -> ReaderSpec:
        if isinstance(data, ReaderSpec):
            return data
        if isinstance(data, str):
            return cls(name=data)
        mapping = _mapping(data, f"reader {name!r}")
        xform = mapping.get("optionxform", "lower")
        if not callable(xform) and xform not in ("lower", "upper", "keep"):
            raise OrganizeError(
                f"Reader {name!r}: optionxform must be 'lower', 'upper', 'keep' "
                "or a callable"
            )
        return cls(
            name=str(mapping.get("name", name)),
            strict=bool(mapping.get("strict", False)),
            allow_no_value=bool(mapping.get("allow_no_value", False)),
            delimiters=_tuple_str(mapping.get("delimiters"), "delimiters")
            or ("=", ":"),
            comment_prefixes=_tuple_str(
                mapping.get("comment_prefixes"), "comment_prefixes"
            )
            or ("#", ";"),
            inline_comment_prefixes=(
                _tuple_str(
                    mapping["inline_comment_prefixes"], "inline_comment_prefixes"
                )
                if mapping.get("inline_comment_prefixes") is not None
                else None
            ),
            empty_lines_in_values=bool(mapping.get("empty_lines_in_values", True)),
            space_around_delimiters=bool(mapping.get("space_around_delimiters", True)),
            optionxform=cast("XformName | Callable[[str], str]", xform),
        )

    def xform_fn(self) -> Callable[[str], str]:
        if callable(self.optionxform):
            return self.optionxform
        if self.optionxform == "upper":
            return str.upper
        if self.optionxform == "keep":
            return str
        return str.lower

    def kwargs(self) -> dict[str, Any]:
        """Constructor keyword arguments accepted by :class:`ConfigUpdater`."""
        return {
            "allow_no_value": self.allow_no_value,
            "delimiters": self.delimiters,
            "comment_prefixes": self.comment_prefixes,
            "inline_comment_prefixes": self.inline_comment_prefixes,
            "strict": self.strict,
            "empty_lines_in_values": self.empty_lines_in_values,
            "space_around_delimiters": self.space_around_delimiters,
        }

    def open(self, text: str) -> ConfigUpdater:
        """Open a fresh ConfigUpdater reading ``text`` with this setup."""
        updater = ConfigUpdater(**self.kwargs())
        # ConfigUpdater has no optionxform constructor argument; override the
        # Document method on the instance exactly like _instantiate_copy does.
        updater.optionxform = self.xform_fn()  # type: ignore[assignment]
        updater.read_string(text)
        return updater


@dataclass(frozen=True)
class BlockLocation:
    """Locator for one exact original option block.

    At least one of ``start_line`` or ``section`` (+ key selectors) should be
    given.  ``section_occurrence`` is the 0-based ordinal of the section header
    with ``section`` name among all same-named headers.  ``option_occurrence``
    counts options with the same raw key spelling inside that section;
    ``option_index`` counts all option blocks instead.
    """

    section: str | None = None
    section_occurrence: int = 0
    option: str | None = None
    option_occurrence: int = 0
    option_index: int | None = None
    start_line: int | None = None
    raw_text: str | None = None

    @classmethod
    def coerce(cls, data: Any) -> BlockLocation:
        if isinstance(data, BlockLocation):
            return data
        mapping = _mapping(data, "location")
        return cls(
            section=mapping.get("section"),
            section_occurrence=int(mapping.get("section_occurrence", 0)),
            option=mapping.get("option"),
            option_occurrence=int(mapping.get("option_occurrence", 0)),
            option_index=(
                int(mapping["option_index"])
                if mapping.get("option_index") is not None
                else None
            ),
            start_line=(
                int(mapping["start_line"])
                if mapping.get("start_line") is not None
                else None
            ),
            raw_text=mapping.get("raw_text"),
        )


@dataclass(frozen=True)
class MovableBlock:
    """One movable original option: its identity/location and approved sockets.

    ``sockets`` is the work-order's alternative socket order (most preferred
    first); the planner honors it on ties and prefers fewer moved blocks.
    """

    id: str
    location: BlockLocation
    sockets: tuple[str, ...] = ()
    raw_text: str | None = None

    @classmethod
    def coerce(cls, data: Any) -> MovableBlock:
        mapping = _mapping(data, "block")
        block_id = mapping.get("id")
        if not isinstance(block_id, str) or not block_id:
            raise OrganizeError("Every movable block needs a non-empty string 'id'")
        return cls(
            id=block_id,
            location=BlockLocation.coerce(mapping.get("location", {})),
            sockets=_tuple_str(mapping.get("sockets"), f"blocks[{block_id!r}].sockets"),
            raw_text=mapping.get("raw_text"),
        )


@dataclass(frozen=True)
class Anchor:
    """Anchor of a socket inside the original document.

    Kinds:

    * ``option``: the ``occurrence``-th option whose raw key is ``raw_key``.
    * ``space``: the ``occurrence``-th :class:`~configupdater.block.Space`
      block of the section.
    * ``space_after_option``: the Space block immediately following the
      ``occurrence``-th option with raw key ``raw_key`` (e.g. the blank line
      right after ``Rate=0``).
    * ``section_start`` / ``section_end``: the section boundaries.
    * ``line``: the block owning source line ``line`` (1-based).
    """

    kind: str
    raw_key: str | None = None
    occurrence: int = 0
    line: int | None = None

    @classmethod
    def coerce(cls, data: Any) -> Anchor:
        if isinstance(data, Anchor):
            return data
        mapping = _mapping(data, "anchor")
        kind = mapping.get("kind")
        if kind not in {
            "option",
            "space",
            "space_after_option",
            "section_start",
            "section_end",
            "line",
        }:
            raise OrganizeError(f"Unknown socket anchor kind {kind!r}")
        return cls(
            kind=str(kind),
            raw_key=mapping.get("raw_key"),
            occurrence=int(mapping.get("occurrence", 0)),
            line=int(mapping["line"]) if mapping.get("line") is not None else None,
        )


@dataclass(frozen=True)
class Socket:
    """An approved insertion socket inside one section occurrence."""

    id: str
    section: str
    anchor: Anchor
    position: Literal["after", "before"] = "after"
    section_occurrence: int = 0
    sign_order: tuple[str, ...] = ()

    @classmethod
    def coerce(cls, data: Any) -> Socket:
        mapping = _mapping(data, "socket")
        socket_id = mapping.get("id")
        section = mapping.get("section")
        if not isinstance(socket_id, str) or not socket_id:
            raise OrganizeError("Every socket needs a non-empty string 'id'")
        if not isinstance(section, str) or not section:
            raise OrganizeError(f"Socket {socket_id!r} needs a string 'section'")
        position = mapping.get("position", "after")
        if position not in {"after", "before"}:
            raise OrganizeError(
                f"Socket {socket_id!r}: position must be 'after' or 'before'"
            )
        anchor_data = mapping.get("anchor")
        if anchor_data is None:
            anchor = Anchor(
                kind="section_end" if position == "after" else "section_start"
            )
        else:
            anchor = Anchor.coerce(anchor_data)
        return cls(
            id=socket_id,
            section=section,
            anchor=anchor,
            position=cast("Literal['after', 'before']", position),
            section_occurrence=int(mapping.get("section_occurrence", 0)),
            sign_order=_tuple_str(
                mapping.get("sign_order"), f"socket {socket_id!r}.sign_order"
            ),
        )


@dataclass(frozen=True)
class Expectation:
    """Expected observation of a ``read`` ticket step."""

    state: ReadState | None = None
    value: str | None = None
    origin: str | None = None
    origins: tuple[str, ...] = ()
    raw_text: str | None = None

    @classmethod
    def coerce(cls, data: Any) -> Expectation | None:
        if data is None:
            return None
        if isinstance(data, Expectation):
            return data
        mapping = _mapping(data, "expect")
        state = mapping.get("state")
        if state is not None and state not in {
            "value",
            "empty",
            "no_value",
            "missing",
            "section_missing",
        }:
            raise OrganizeError(f"Unknown expected state {state!r}")
        return cls(
            state=cast("ReadState | None", state),
            value=mapping.get("value"),
            origin=mapping.get("origin"),
            origins=_tuple_str(mapping.get("origins"), "expect.origins"),
            raw_text=mapping.get("raw_text"),
        )


@dataclass(frozen=True)
class StepSpec:
    """One signed ticket action: a read or a delete-first-item operation."""

    op: Literal["read", "delete_first"]
    key: str | None = None
    section: str | None = None
    expect: Expectation | None = None
    label: str | None = None

    @classmethod
    def coerce(cls, data: Any) -> StepSpec:
        mapping = _mapping(data, "step")
        op = mapping.get("op")
        if op not in {"read", "delete_first"}:
            raise OrganizeError(
                f"Ticket step op must be 'read' or 'delete_first', got {op!r}"
            )
        key = mapping.get("key")
        if key is not None and not isinstance(key, str):
            raise OrganizeError("Ticket step 'key' must be a string")
        section = mapping.get("section")
        if section is not None and not isinstance(section, str):
            raise OrganizeError("Ticket step 'section' must be a string")
        return cls(
            op=cast("Literal['read', 'delete_first']", op),
            key=key,
            section=section,
            expect=Expectation.coerce(mapping.get("expect")),
            label=mapping.get("label"),
        )


@dataclass(frozen=True)
class Ticket:
    """A signed verification ticket replayed from the shared finished scroll."""

    id: str
    steps: tuple[StepSpec, ...]
    reader: ReaderSpec | str = "default"
    section: str = ""
    section_occurrence: int = 0

    @classmethod
    def coerce(cls, data: Any, readers: Mapping[str, ReaderSpec]) -> Ticket:
        mapping = _mapping(data, "ticket")
        ticket_id = mapping.get("id")
        if not isinstance(ticket_id, str) or not ticket_id:
            raise OrganizeError("Every ticket needs a non-empty string 'id'")
        raw_steps = mapping.get("steps")
        if not isinstance(raw_steps, Sequence) or isinstance(raw_steps, str):
            raise OrganizeError(f"Ticket {ticket_id!r} needs a list of 'steps'")
        steps = tuple(StepSpec.coerce(step) for step in raw_steps)
        reader_data = mapping.get("reader", "default")
        if isinstance(reader_data, str):
            reader: ReaderSpec | str = reader_data
            if reader_data not in readers:
                raise OrganizeError(
                    f"Ticket {ticket_id!r} references unknown reader {reader_data!r}; "
                    f"known readers: {sorted(readers)}"
                )
        else:
            reader = ReaderSpec.coerce(reader_data, name=f"ticket-{ticket_id}-reader")
        section = mapping.get("section", "")
        if not isinstance(section, str):
            raise OrganizeError(f"Ticket {ticket_id!r}: 'section' must be a string")
        return cls(
            id=ticket_id,
            steps=steps,
            reader=reader,
            section=section,
            section_occurrence=int(mapping.get("section_occurrence", 0)),
        )

    def reader_spec(self, readers: Mapping[str, ReaderSpec]) -> ReaderSpec:
        if isinstance(self.reader, ReaderSpec):
            return self.reader
        return readers[self.reader]


@dataclass
class WorkOrder:
    """The complete offline organizing job."""

    source: str
    blocks: list[MovableBlock]
    sockets: list[Socket]
    tickets: list[Ticket]
    readers: dict[str, ReaderSpec] = field(default_factory=dict)
    organizer_reader: ReaderSpec = field(
        default_factory=lambda: ReaderSpec(name="organizer")
    )
    source_path: str | None = None

    @classmethod
    def coerce(
        cls, data: Mapping[str, Any], *, base_dir: Path | None = None
    ) -> WorkOrder:
        if not isinstance(data, Mapping):
            raise OrganizeError("Work order must be a JSON object")
        source = data.get("source")
        source_path = data.get("source_path")
        if source is None and isinstance(source_path, str):
            path = Path(source_path)
            if base_dir is not None and not path.is_absolute():
                path = base_dir / path
            source = path.read_text(encoding="utf-8")
        if not isinstance(source, str):
            raise OrganizeError("Work order needs 'source' (INI text) or 'source_path'")
        raw_readers = data.get("readers", {})
        readers: dict[str, ReaderSpec] = {}
        if raw_readers is not None:
            reader_map = _mapping(raw_readers, "readers")
            for name, spec_data in reader_map.items():
                readers[str(name)] = ReaderSpec.coerce(spec_data, name=str(name))
        readers.setdefault("default", ReaderSpec(name="default"))
        organizer_data = data.get("organizer_reader")
        organizer_reader = (
            ReaderSpec.coerce(organizer_data, name="organizer")
            if organizer_data is not None
            else ReaderSpec(name="organizer")
        )
        raw_blocks = data.get("blocks", [])
        raw_sockets = data.get("sockets", [])
        raw_tickets = data.get("tickets", [])
        if not isinstance(raw_blocks, Sequence) or isinstance(raw_blocks, str):
            raise OrganizeError("'blocks' must be a list")
        if not isinstance(raw_sockets, Sequence) or isinstance(raw_sockets, str):
            raise OrganizeError("'sockets' must be a list")
        if not isinstance(raw_tickets, Sequence) or isinstance(raw_tickets, str):
            raise OrganizeError("'tickets' must be a list")
        blocks = [MovableBlock.coerce(item) for item in raw_blocks]
        sockets = [Socket.coerce(item) for item in raw_sockets]
        tickets = [Ticket.coerce(item, readers) for item in raw_tickets]
        block_ids = [block.id for block in blocks]
        if len(set(block_ids)) != len(block_ids):
            raise OrganizeError("Movable block ids must be unique")
        socket_ids = [socket.id for socket in sockets]
        if len(set(socket_ids)) != len(socket_ids):
            raise OrganizeError("Socket ids must be unique")
        ticket_ids = [ticket.id for ticket in tickets]
        if len(set(ticket_ids)) != len(ticket_ids):
            raise OrganizeError("Ticket ids must be unique")
        socket_id_set = set(socket_ids)
        for block in blocks:
            for socket_id in block.sockets:
                if socket_id not in socket_id_set:
                    raise OrganizeError(
                        f"Block {block.id!r} approves unknown socket {socket_id!r}"
                    )
        return cls(
            source=source,
            blocks=blocks,
            sockets=sockets,
            tickets=tickets,
            readers=readers,
            organizer_reader=organizer_reader,
            source_path=source_path if isinstance(source_path, str) else None,
        )


# ---------------------------------------------------------------------------
# Source index: exact block identities and physical line ownership
# ---------------------------------------------------------------------------


@dataclass
class BlockRecord:
    bid: str
    option: Option
    section: Section
    section_ordinal: int
    section_occurrence: int
    option_ordinal: int
    same_key_occurrence: int
    start_line: int | None
    raw_text: str

    def location_dict(self) -> dict[str, Any]:
        return {
            "block_id": self.bid,
            "section": self.section.name,
            "section_occurrence": self.section_occurrence,
            "section_ordinal": self.section_ordinal,
            "raw_key": self.option.raw_key,
            "option_ordinal": self.option_ordinal,
            "same_key_occurrence": self.same_key_occurrence,
            "start_line": self.start_line,
        }


class SourceIndex:
    """Parses the original scroll once and resolves locators to exact blocks."""

    def __init__(self, source: str, reader: ReaderSpec):
        self.source = source
        self.doc = reader.open(source)
        self.source_lines = source.splitlines(keepends=True)
        self.records: list[BlockRecord] = []
        self.by_id: dict[str, BlockRecord] = {}
        self.line_owner: list[Block | None] = [None] * len(self.source_lines)
        self._build_line_owners()
        self._build_records()

    def _build_line_owners(self) -> None:
        """Walk the tree and assign every physical source line to its block."""
        line_idx = 0

        def consume(block: Block | None, lines: list[str]) -> None:
            nonlocal line_idx
            for _line in lines:
                if line_idx < len(self.line_owner):
                    self.line_owner[line_idx] = block
                line_idx += 1

        for top in self.doc._structure:
            if isinstance(top, Section):
                consume(top, top._lines)
                for child in top._structure:
                    consume(child, child.lines)
            else:
                consume(top, top.lines)

    def _build_records(self) -> None:
        section_name_counts: dict[str, int] = {}
        for section_ordinal, section in enumerate(self.doc.section_blocks()):
            sec_occ = section_name_counts.get(section.name, 0)
            section_name_counts[section.name] = sec_occ + 1
            key_counts: dict[str, int] = {}
            option_ordinal = -1
            for child in section.structure:
                if not isinstance(child, Option):
                    continue
                option_ordinal += 1
                raw_key = child.raw_key
                same_key = key_counts.get(raw_key, 0)
                key_counts[raw_key] = same_key + 1
                start_line = self._start_line_of(child)
                canonical = f"{section.name}#{sec_occ}:{raw_key}#{same_key}"
                record = BlockRecord(
                    bid=canonical,
                    option=child,
                    section=section,
                    section_ordinal=section_ordinal,
                    section_occurrence=sec_occ,
                    option_ordinal=option_ordinal,
                    same_key_occurrence=same_key,
                    start_line=start_line,
                    raw_text=str(child),
                )
                self.records.append(record)
                self.by_id[canonical] = record

    def _start_line_of(self, option: Option) -> int | None:
        for lineno, owner in enumerate(self.line_owner, start=1):
            if owner is option:
                return lineno
        return None

    def register_alias(self, alias: str, record: BlockRecord) -> None:
        self.by_id[alias] = record

    def resolve_location(self, location: BlockLocation) -> BlockRecord:
        if location.start_line is not None:
            lineno = location.start_line
            if not 1 <= lineno <= len(self.line_owner):
                raise OrganizeError(f"Location start_line {lineno} is out of range")
            owner = self.line_owner[lineno - 1]
            if not isinstance(owner, Option):
                raise OrganizeError(
                    f"Line {lineno} does not start an option block "
                    f"(owner={type(owner).__name__})"
                )
            record = self._record_for_option(owner)
            if location.raw_text is not None and location.raw_text != record.raw_text:
                raise OrganizeError(
                    f"Block at line {lineno} is not the literal approved block: "
                    f"expected {location.raw_text!r}, found {record.raw_text!r}"
                )
            return record
        if location.section is None:
            raise OrganizeError("Block location needs 'section' or 'start_line'")
        sections = [s for s in self.doc.section_blocks() if s.name == location.section]
        if location.section_occurrence >= len(sections):
            raise OrganizeError(
                f"Section {location.section!r} occurrence {location.section_occurrence} "
                f"not found (only {len(sections)} same-named headers)"
            )
        section = sections[location.section_occurrence]
        options = [b for b in section.structure if isinstance(b, Option)]
        if location.option_index is not None:
            if not 0 <= location.option_index < len(options):
                raise OrganizeError(
                    f"option_index {location.option_index} out of range in "
                    f"section {location.section!r}#{location.section_occurrence}"
                )
            target = options[location.option_index]
        elif location.option is not None:
            matches = [o for o in options if o.raw_key == location.option]
            if location.option_occurrence >= len(matches):
                raise OrganizeError(
                    f"Option {location.option!r} occurrence {location.option_occurrence} "
                    f"not found in section {location.section!r}#"
                    f"{location.section_occurrence} ({len(matches)} matches)"
                )
            target = matches[location.option_occurrence]
        else:
            if not options:
                raise OrganizeError(
                    f"Section {location.section!r}#{location.section_occurrence} has no options"
                )
            target = options[0]
        record = self._record_for_option(target)
        if location.raw_text is not None and location.raw_text != record.raw_text:
            raise OrganizeError(
                f"Resolved block is not the literal approved block: "
                f"expected {location.raw_text!r}, found {record.raw_text!r}"
            )
        return record

    def _record_for_option(self, option: Option) -> BlockRecord:
        for record in self.records:
            if record.option is option:
                return record
        raise OrganizeError("Internal error: option block has no source record")

    def section_at(self, name: str, occurrence: int) -> Section:
        sections = [s for s in self.doc.section_blocks() if s.name == name]
        if occurrence >= len(sections):
            raise OrganizeError(
                f"Socket/ticket section {name!r} occurrence {occurrence} not found "
                f"({len(sections)} same-named headers)"
            )
        return sections[occurrence]

    def resolve_anchor(self, socket: Socket) -> tuple[Section, Block | None]:
        section = self.section_at(socket.section, socket.section_occurrence)
        anchor = socket.anchor
        structure = section.structure
        if anchor.kind == "section_start":
            return section, None
        if anchor.kind == "section_end":
            return section, None
        if anchor.kind == "line":
            if anchor.line is None:
                raise OrganizeError(f"Socket {socket.id!r}: line anchor needs 'line'")
            if not 1 <= anchor.line <= len(self.line_owner):
                raise OrganizeError(
                    f"Socket {socket.id!r}: anchor line {anchor.line} out of range"
                )
            owner = self.line_owner[anchor.line - 1]
            if owner is None or owner not in structure:
                raise OrganizeError(
                    f"Socket {socket.id!r}: anchor line {anchor.line} is outside"
                )
            return section, owner
        if anchor.kind == "option":
            matches = [
                b
                for b in structure
                if isinstance(b, Option) and b.raw_key == anchor.raw_key
            ]
            if anchor.occurrence >= len(matches):
                raise OrganizeError(
                    f"Socket {socket.id!r}: anchor option {anchor.raw_key!r} occurrence "
                    f"{anchor.occurrence} not found in [{socket.section}]"
                )
            return section, matches[anchor.occurrence]
        if anchor.kind == "space":
            spaces = [b for b in structure if isinstance(b, Space)]
            if anchor.occurrence >= len(spaces):
                raise OrganizeError(
                    f"Socket {socket.id!r}: anchor Space occurrence {anchor.occurrence} not found"
                )
            return section, spaces[anchor.occurrence]
        if anchor.kind == "space_after_option":
            options = [
                (idx, b)
                for idx, b in enumerate(structure)
                if isinstance(b, Option) and b.raw_key == anchor.raw_key
            ]
            if anchor.occurrence >= len(options):
                raise OrganizeError(
                    f"Socket {socket.id!r}: anchor option {anchor.raw_key!r} not found"
                )
            opt_idx, _opt = options[anchor.occurrence]
            for idx in range(opt_idx + 1, len(structure)):
                if isinstance(structure[idx], Space):
                    return section, structure[idx]
            raise OrganizeError(
                f"Socket {socket.id!r}: no Space block after {anchor.raw_key!r}"
            )
        raise OrganizeError(
            f"Socket {socket.id!r}: unsupported anchor kind {anchor.kind!r}"
        )


# ---------------------------------------------------------------------------
# Fast line-local read model (parser rules, no whole-scroll re-parse)
# ---------------------------------------------------------------------------


@dataclass
class FastOption:
    raw_key: str
    norm_key: str
    value: str | None
    state: ReadState
    lines: list[int]
    header_tag: str | None
    tags: list[str | None]
    value_parts: list[str] = field(default_factory=list)

    @property
    def start_line(self) -> int:
        return self.lines[0] + 1

    @property
    def end_line(self) -> int:
        return self.lines[-1] + 1


@dataclass
class FastSection:
    name: str
    occurrence: int
    options: list[FastOption]


@dataclass
class FastDoc:
    sections: list[FastSection]


class FastReader:
    """Minimal ConfigUpdater/ConfigParser-style boundary model.

    It reproduces the rules that decide whether an inserted original block is
    read as an independent option or swallowed as a continuation of the
    preceding item, including the two ``empty_lines_in_values`` modes and the
    end-of-parse Space merge used by :meth:`Parser._check_values_with_blank_lines`.
    """

    def __init__(self, reader: ReaderSpec):
        self.reader = reader
        parser = Parser(
            allow_no_value=reader.allow_no_value,
            delimiters=reader.delimiters,
            comment_prefixes=reader.comment_prefixes,
            inline_comment_prefixes=reader.inline_comment_prefixes,
            strict=False,
            empty_lines_in_values=reader.empty_lines_in_values,
            space_around_delimiters=reader.space_around_delimiters,
        )
        self._sectcre = Parser.SECTCRE
        self._optcre = parser._optcre
        self._nonspace = Parser.NONSPACECRE
        self._maxsize = sys.maxsize

    def parse(self, lines: list[str], tags: list[str | None]) -> FastDoc:
        sections: list[FastSection] = []
        section_name_counts: dict[str, int] = {}
        cur_section: FastSection | None = None
        cur_option: FastOption | None = None
        optname: str | None = None
        indent_level = 0
        xform = self.reader.xform_fn()
        comment_prefixes = self.reader.comment_prefixes
        empty_in_values = self.reader.empty_lines_in_values

        # Pseudo sibling blocks of the current section: ("opt", FastOption) or
        # ("space", [physical line indices routed into that Space block]).
        children: list[tuple[str, FastOption | list[int]]] = []
        space_buf: list[int] | None = None

        def tag_at(i: int) -> str | None:
            return tags[i] if i < len(tags) else None

        for i, line in enumerate(lines):
            is_comment = any(
                line.rstrip().startswith(prefix) for prefix in comment_prefixes
            )
            value = line.strip()
            if is_comment:
                if not empty_in_values:
                    indent_level = self._maxsize
                continue
            if not value:
                if not empty_in_values:
                    indent_level = self._maxsize
                # Blank lines become (or extend) the section's trailing Space block.
                if space_buf is None:
                    space_buf = [i]
                    children.append(("space", space_buf))
                else:
                    space_buf.append(i)
                continue
            first_nonspace = self._nonspace.search(line)
            cur_indent = first_nonspace.start() if first_nonspace else 0
            if (
                cur_section is not None
                and optname is not None
                and cur_indent > indent_level
            ):
                assert cur_option is not None
                if space_buf is not None:
                    # Routed into the trailing Space; merged into the option later.
                    space_buf.append(i)
                else:
                    # Direct continuation of the option block.
                    cur_option.value_parts.append(value)
                    cur_option.lines.append(i)
                    cur_option.tags.append(tag_at(i))
                continue
            indent_level = cur_indent
            sect_match = self._sectcre.match(value)
            if sect_match:
                self._finalize_section(children, lines, tags)
                children = []
                space_buf = None
                name = sect_match.group("header")
                occurrence = section_name_counts.get(name, 0)
                section_name_counts[name] = occurrence + 1
                cur_section = FastSection(name=name, occurrence=occurrence, options=[])
                sections.append(cur_section)
                cur_option = None
                optname = None
                continue
            if cur_section is None:
                continue
            opt_match = self._optcre.match(value)
            if opt_match:
                raw_key = opt_match.group("option").rstrip()
                optval = opt_match.group("value")
                if optval is None:
                    state: ReadState = "no_value"
                    option_value: str | None = None
                elif optval == "":
                    state = "empty"
                    option_value = ""
                else:
                    state = "value"
                    option_value = optval.strip()
                tag = tag_at(i)
                cur_option = FastOption(
                    raw_key=raw_key,
                    norm_key=xform(raw_key),
                    value=option_value,
                    state=state,
                    lines=[i],
                    header_tag=tag,
                    tags=[tag],
                    value_parts=[] if option_value is None else [option_value],
                )
                cur_section.options.append(cur_option)
                children.append(("opt", cur_option))
                space_buf = None
                optname = raw_key
            # Indented comments and bogus lines do not create options.
        self._finalize_section(children, lines, tags)
        for section in sections:
            for option in section.options:
                if option.state != "no_value" and option.value_parts:
                    option.value = "\n".join(option.value_parts).rstrip()
        return FastDoc(sections=sections)

    def _finalize_section(
        self,
        children: list[tuple[str, FastOption | list[int]]],
        lines: list[str],
        tags: list[str | None],
    ) -> None:
        """Mirror ``_check_values_with_blank_lines`` / ``_merge_option_with_space``."""
        for idx, (kind, block) in enumerate(children):
            if kind != "opt":
                continue
            option = cast(FastOption, block)
            if idx + 1 >= len(children):
                continue
            next_kind, next_block = children[idx + 1]
            if next_kind != "space":
                continue
            space_lines = cast(list[int], next_block)
            if not space_lines:
                continue
            nonblank = [
                j for j, line_idx in enumerate(space_lines) if lines[line_idx].strip()
            ]
            if not nonblank:
                continue
            last_val_idx = max(nonblank)
            merged_indices = space_lines[: last_val_idx + 1]
            merge_vals = "".join(
                lines[line_idx].lstrip(" ") for line_idx in merged_indices
            )
            option.value_parts.append(merge_vals)
            option.lines.extend(merged_indices)
            option.tags.extend(
                tags[line_idx] if line_idx < len(tags) else None
                for line_idx in merged_indices
            )


@dataclass
class Candidate:
    """A complete arrangement rendered as tagged physical lines."""

    lines: list[str]
    tags: list[str | None]
    assignment: dict[str, str | None]
    socket_order: dict[str, int]
    emitted_records: list[BlockRecord]

    @property
    def text(self) -> str:
        return "".join(self.lines)


@dataclass
class FastStepResult:
    index: int
    op: str
    passed: bool
    observation: dict[str, Any] | None
    mismatches: list[str]


# ---------------------------------------------------------------------------
# Public result objects
# ---------------------------------------------------------------------------


@dataclass
class Observation:
    """One native read/delete observation from a ticket replay."""

    step_index: int
    op: str
    section: str
    key: str
    state: ReadState
    raw_key: str | None = None
    value: str | None = None
    origin: str | None = None
    raw_text: str | None = None
    location: dict[str, Any] | None = None
    swallowed: list[dict[str, Any]] = field(default_factory=list)
    deleted: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "step": self.step_index,
            "op": self.op,
            "section": self.section,
            "key": self.key,
            "state": self.state,
            "raw_key": self.raw_key,
            "value": self.value,
            "origin": self.origin,
            "raw_text": self.raw_text,
            "location": self.location,
            "swallowed": self.swallowed,
            "deleted": self.deleted,
        }


@dataclass
class StepReport:
    index: int
    op: str
    passed: bool
    observation: Observation | None
    expected: dict[str, Any] | None
    mismatches: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "op": self.op,
            "passed": self.passed,
            "expected": self.expected,
            "mismatches": self.mismatches,
            "observation": self.observation.to_dict() if self.observation else None,
        }


@dataclass
class TicketReport:
    id: str
    reader: str
    passed: bool
    steps: list[StepReport]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "reader": self.reader,
            "passed": self.passed,
            "steps": [step.to_dict() for step in self.steps],
        }


@dataclass
class MoveRecord:
    block_id: str
    exact_text: str
    original: dict[str, Any]
    destination: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "block_id": self.block_id,
            "exact_bytes": self.exact_text.encode("utf-8").hex(),
            "exact_text": self.exact_text,
            "original": self.original,
            "destination": self.destination,
        }


@dataclass
class Diagnostic:
    kind: str
    message: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "message": self.message, "details": self.details}


@dataclass
class OrganizeResult:
    ok: bool
    scroll: str | None
    moves: list[MoveRecord]
    tickets: list[TicketReport]
    diagnostics: list[Diagnostic]
    summary: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "scroll": self.scroll,
            "moves": [move.to_dict() for move in self.moves],
            "ticket_reports": [ticket.to_dict() for ticket in self.tickets],
            "diagnostics": [diag.to_dict() for diag in self.diagnostics],
            "summary": self.summary,
        }


# ---------------------------------------------------------------------------
# The organizer
# ---------------------------------------------------------------------------


EvaluatedCandidate = tuple[
    dict[str, str | None],
    Candidate,
    dict[str, list[FastStepResult]],
    int,
]


class Organizer:
    """Resolve a :class:`WorkOrder` into the minimal valid shared scroll."""

    def __init__(self, order: WorkOrder):
        self.order = order
        self.index = SourceIndex(order.source, order.organizer_reader)
        self.blocks: dict[str, MovableBlock] = {
            block.id: block for block in order.blocks
        }
        self.sockets: dict[str, Socket] = {
            socket.id: socket for socket in order.sockets
        }
        self._resolved_blocks: dict[str, BlockRecord] = {}
        self._resolved_sockets: dict[str, tuple[Socket, Section, Block | None]] = {}
        self._prepare()

    def _prepare(self) -> None:
        for spec in self.order.blocks:
            record = self.index.resolve_location(spec.location)
            if spec.raw_text is not None and spec.raw_text != record.raw_text:
                raise OrganizeError(
                    f"Block {spec.id!r}: approved literal bytes do not match the resolved "
                    f"original block ({spec.raw_text!r} != {record.raw_text!r})"
                )
            record.bid = spec.id
            self.index.register_alias(spec.id, record)
            self._resolved_blocks[spec.id] = record
        for socket in self.order.sockets:
            section, anchor = self.index.resolve_anchor(socket)
            self._resolved_sockets[socket.id] = (socket, section, anchor)

    # -- candidate rendering -------------------------------------------------

    def _socket_emission_order(self, socket_id: str, assigned: set[str]) -> list[str]:
        socket = self.sockets[socket_id]
        listed = [bid for bid in socket.sign_order if bid in assigned]
        rest = [bid for bid in assigned if bid not in set(listed)]
        block_order = {bid: i for i, bid in enumerate(self.blocks)}
        rest.sort(key=lambda bid: block_order.get(bid, 10**9))
        return [*listed, *rest]

    def render_candidate(self, assignment: dict[str, str | None]) -> Candidate:
        """Render the arrangement as tagged physical lines without mutating the tree."""
        moved_to_socket = {bid for bid, sid in assignment.items() if sid is not None}
        socket_members: dict[str, set[str]] = {}
        for bid, sid in assignment.items():
            if sid is not None:
                socket_members.setdefault(sid, set()).add(bid)
        socket_order_rank = {sid: i for i, sid in enumerate(self.sockets)}

        # Hooks per target section: anchor object identity -> socket ids.
        before_hooks: dict[int, list[str]] = {}
        after_hooks: dict[int, list[str]] = {}
        start_sockets: dict[int, list[str]] = {}
        end_sockets: dict[int, list[str]] = {}
        section_id_by_obj: dict[int, int] = {}
        for sid, (socket, section, anchor) in self._resolved_sockets.items():
            section_id_by_obj[id(section)] = self.index.doc.section_blocks().index(
                section
            )
            if socket.anchor.kind == "section_start" or (
                anchor is None
                and socket.position == "before"
                and socket.anchor.kind == "section_start"
            ):
                start_sockets.setdefault(id(section), []).append(sid)
            elif socket.anchor.kind == "section_end" or (
                anchor is None
                and socket.position == "after"
                and socket.anchor.kind == "section_end"
            ):
                end_sockets.setdefault(id(section), []).append(sid)
            elif anchor is not None:
                hooks = before_hooks if socket.position == "before" else after_hooks
                hooks.setdefault(id(anchor), []).append(sid)
        for hooks in (before_hooks, after_hooks, start_sockets, end_sockets):
            for key in hooks:
                hooks[key].sort(key=lambda sid: socket_order_rank[sid])

        lines: list[str] = []
        tags: list[str | None] = []
        emitted_records: list[BlockRecord] = []

        def emit_block_lines(block: Block, tag: str | None) -> None:
            for line in block.lines:
                lines.append(line)
                tags.append(tag)

        def emit_socket(sid: str) -> None:
            members = socket_members.get(sid, set())
            for bid in self._socket_emission_order(sid, members):
                record = self._resolved_blocks[bid]
                emit_block_lines(record.option, bid)
                emitted_records.append(record)

        def emit_socket_list(sids: Sequence[str]) -> None:
            for sid in sids:
                emit_socket(sid)

        for top in self.index.doc._structure:
            if isinstance(top, Section):
                emit_block_lines(top, f"section:{top.name}")
                emit_socket_list(start_sockets.get(id(top), []))
                for child in top._structure:
                    emit_socket_list(before_hooks.get(id(child), []))
                    child_record = self._record_of_child(child)
                    if (
                        isinstance(child, Option)
                        and child_record is not None
                        and child_record.bid in moved_to_socket
                        and assignment.get(child_record.bid) is not None
                    ):
                        # Relocated original: emitted at its destination socket instead.
                        pass
                    else:
                        tag = child_record.bid if child_record is not None else None
                        emit_block_lines(child, tag)
                        if child_record is not None:
                            emitted_records.append(child_record)
                    emit_socket_list(after_hooks.get(id(child), []))
                emit_socket_list(end_sockets.get(id(top), []))
            else:
                emit_block_lines(top, None)

        return Candidate(
            lines=lines,
            tags=tags,
            assignment=dict(assignment),
            socket_order=socket_order_rank,
            emitted_records=emitted_records,
        )

    def _record_of_child(self, child: Block) -> BlockRecord | None:
        if isinstance(child, Option):
            return self.index._record_for_option(child)
        return None

    # -- fast ticket replay --------------------------------------------------

    def fast_replay(self, candidate: Candidate, ticket: Ticket) -> list[FastStepResult]:
        reader = ticket.reader_spec(self.order.readers)
        model = FastReader(reader)
        lines = list(candidate.lines)
        tags = list(candidate.tags)
        results: list[FastStepResult] = []
        for index, step in enumerate(ticket.steps):
            section_name = step.section or ticket.section
            key = step.key or ""
            if step.op == "read":
                doc = model.parse(lines, tags)
                obs = self._fast_observe(
                    doc, lines, tags, ticket, step, index, section_name, key
                )
                mismatches = self._compare(obs, step.expect, self.order.readers)
                results.append(
                    FastStepResult(
                        index=index,
                        op="read",
                        passed=not mismatches,
                        observation=obs,
                        mismatches=mismatches,
                    )
                )
            else:
                doc = model.parse(lines, tags)
                obs = self._fast_observe(
                    doc, lines, tags, ticket, step, index, section_name, key
                )
                removed: list[int] = []
                target_section = self._find_fast_section(
                    doc, section_name, ticket.section_occurrence
                )
                target_opt = None
                if target_section is not None:
                    xform = reader.xform_fn()
                    target_opt = next(
                        (o for o in target_section.options if o.norm_key == xform(key)),
                        None,
                    )
                if target_opt is not None:
                    removed = list(target_opt.lines)
                    for line_idx in sorted(removed, reverse=True):
                        del lines[line_idx]
                        del tags[line_idx]
                    obs["deleted"] = {
                        "raw_key": target_opt.raw_key,
                        "value": target_opt.value,
                        "origin": target_opt.header_tag,
                    }
                    results.append(
                        FastStepResult(
                            index=index,
                            op="delete_first",
                            passed=True,
                            observation=obs,
                            mismatches=[],
                        )
                    )
                else:
                    obs["state"] = "missing"
                    results.append(
                        FastStepResult(
                            index=index,
                            op="delete_first",
                            passed=False,
                            observation=obs,
                            mismatches=[
                                f"delete_first: no first {key!r} item to delete"
                            ],
                        )
                    )
        return results

    def _find_fast_section(
        self, doc: FastDoc, name: str, occurrence: int
    ) -> FastSection | None:
        matches = [section for section in doc.sections if section.name == name]
        return matches[occurrence] if occurrence < len(matches) else None

    def _fast_observe(
        self,
        doc: FastDoc,
        lines: list[str],
        tags: list[str | None],
        ticket: Ticket,
        step: StepSpec,
        index: int,
        section_name: str,
        key: str,
    ) -> dict[str, Any]:
        section = self._find_fast_section(doc, section_name, ticket.section_occurrence)
        base: dict[str, Any] = {
            "step": index,
            "op": "read",
            "section": section_name,
            "key": key,
            "state": "section_missing",
            "raw_key": None,
            "value": None,
            "origin": None,
            "raw_text": None,
            "location": None,
            "swallowed": [],
            "deleted": None,
        }
        if section is None:
            return base
        reader = ticket.reader_spec(self.order.readers)
        xform = reader.xform_fn()
        option = next((o for o in section.options if o.norm_key == xform(key)), None)
        if option is None:
            base["state"] = "missing"
            base["location"] = {
                "section": section_name,
                "section_occurrence": section.occurrence,
                "option_count": len(section.options),
            }
            return base
        raw_text = "".join(lines[i] for i in option.lines if i < len(lines))
        swallowed: list[dict[str, Any]] = []
        header_origin = option.header_tag
        for bid, record in self._resolved_blocks.items():
            if bid == header_origin:
                continue
            if record.raw_text and (
                record.raw_text in raw_text
                or any(
                    line and line in raw_text for line in record.raw_text.splitlines()
                )
            ):
                swallowed.append(
                    {
                        "block_id": bid,
                        "exact_text": record.raw_text,
                        "actual_owner": {
                            "section": section_name,
                            "section_occurrence": section.occurrence,
                            "raw_key": option.raw_key,
                            "value": option.value,
                            "raw_text": raw_text,
                        },
                    }
                )
        base.update(
            {
                "state": option.state,
                "raw_key": option.raw_key,
                "value": option.value,
                "origin": option.header_tag,
                "raw_text": raw_text,
                "location": {
                    "section": section_name,
                    "section_occurrence": section.occurrence,
                    "option_ordinal": section.options.index(option),
                    "start_line": option.start_line,
                    "end_line": option.end_line,
                },
                "swallowed": swallowed,
            }
        )
        return base

    @staticmethod
    def _expectation_dict(expect: Expectation | None) -> dict[str, Any] | None:
        if expect is None:
            return None
        return {
            "state": expect.state,
            "value": expect.value,
            "origin": expect.origin,
            "origins": list(expect.origins),
            "raw_text": expect.raw_text,
        }

    def _normalize_origin(self, origin: str) -> str:
        if origin in self.index.by_id:
            return self.index.by_id[origin].bid
        return origin

    def _compare(
        self,
        obs: dict[str, Any],
        expect: Expectation | None,
        readers: Mapping[str, ReaderSpec],
    ) -> list[str]:
        if expect is None:
            return []
        mismatches: list[str] = []
        if expect.state is not None and obs["state"] != expect.state:
            mismatches.append(f"state: expected {expect.state!r}, got {obs['state']!r}")
        if expect.value is not None and obs["value"] != expect.value:
            mismatches.append(f"value: expected {expect.value!r}, got {obs['value']!r}")
        if expect.origin is not None:
            wanted_origin = self._normalize_origin(expect.origin)
            if obs["origin"] != wanted_origin:
                mismatches.append(
                    f"origin: expected exact block {wanted_origin!r}, got {obs['origin']!r}"
                )
        if expect.origins:
            wanted_origins = {self._normalize_origin(o) for o in expect.origins}
            if obs["origin"] not in wanted_origins:
                mismatches.append(
                    f"origin: expected one of {sorted(wanted_origins)}, got {obs['origin']!r}"
                )
        if expect.raw_text is not None and obs["raw_text"] != expect.raw_text:
            mismatches.append(
                f"raw_text: expected {expect.raw_text!r}, got {obs['raw_text']!r}"
            )
        return mismatches

    # -- authoritative ConfigUpdater replay ----------------------------------

    def verify_native(self, ticket: Ticket, scroll: str) -> TicketReport:
        reader = ticket.reader_spec(self.order.readers)
        text = scroll
        reports: list[StepReport] = []
        for index, step in enumerate(ticket.steps):
            section_name = step.section or ticket.section
            key = step.key or ""
            if step.op == "read":
                updater = reader.open(text)
                observation = self._native_observe(
                    updater, ticket, step, index, section_name, key
                )
                mismatches = self._compare_observation(observation, step.expect)
                reports.append(
                    StepReport(
                        index=index,
                        op="read",
                        passed=not mismatches,
                        observation=observation,
                        expected=self._expectation_dict(step.expect),
                        mismatches=mismatches,
                    )
                )
            else:
                updater = reader.open(text)
                observation = self._native_observe(
                    updater, ticket, step, index, section_name, key
                )
                try:
                    section = self._native_section(
                        updater, section_name, ticket.section_occurrence
                    )
                    xform = reader.xform_fn()
                    target = next(
                        (o for o in section.option_blocks() if o.key == xform(key)),
                        None,
                    )
                    if target is None:
                        raise KeyError(key)
                    observation.deleted = {
                        "raw_key": target.raw_key,
                        "value": target.value,
                        "raw_text": str(target),
                        "origin": self._origin_for_option(target),
                    }
                    del section[key]
                    text = str(updater)
                    reports.append(
                        StepReport(
                            index=index,
                            op="delete_first",
                            passed=True,
                            observation=observation,
                            expected=None,
                            mismatches=[],
                        )
                    )
                except KeyError:
                    observation.state = "missing"
                    reports.append(
                        StepReport(
                            index=index,
                            op="delete_first",
                            passed=False,
                            observation=observation,
                            expected=None,
                            mismatches=[
                                f"delete_first: no first {key!r} item to delete"
                            ],
                        )
                    )
        return TicketReport(
            id=ticket.id,
            reader=reader.name,
            passed=all(r.passed for r in reports),
            steps=reports,
        )

    def _native_section(
        self, updater: ConfigUpdater, name: str, occurrence: int
    ) -> Section:
        sections = [s for s in updater.section_blocks() if s.name == name]
        if occurrence >= len(sections):
            raise KeyError(f"section {name!r}#{occurrence}")
        return sections[occurrence]

    def _native_observe(
        self,
        updater: ConfigUpdater,
        ticket: Ticket,
        step: StepSpec,
        index: int,
        section_name: str,
        key: str,
    ) -> Observation:
        base = Observation(
            step_index=index,
            op="read",
            section=section_name,
            key=key,
            state="section_missing",
        )
        sections = [s for s in updater.section_blocks() if s.name == section_name]
        if ticket.section_occurrence >= len(sections):
            return base
        section = sections[ticket.section_occurrence]
        reader = ticket.reader_spec(self.order.readers)
        xform = reader.xform_fn()
        options = section.option_blocks()
        target = next((o for o in options if o.key == xform(key)), None)
        if target is None:
            base.state = "missing"
            base.location = {
                "section": section_name,
                "section_occurrence": ticket.section_occurrence,
                "option_count": len(options),
            }
            return base
        if target.value is None:
            state: ReadState = "no_value"
        elif target.value == "":
            state = "empty"
        else:
            state = "value"
        raw_text = str(target)
        base.state = state
        base.raw_key = target.raw_key
        base.value = target.value
        base.raw_text = raw_text
        base.origin = self._origin_for_option(target)
        base.location = {
            "section": section_name,
            "section_occurrence": ticket.section_occurrence,
            "option_ordinal": options.index(target),
            "raw_key": target.raw_key,
        }
        base.swallowed = self._detect_native_swallow(
            target, section_name, ticket.section_occurrence
        )
        return base

    def _origin_for_option(self, option: Option) -> str | None:
        raw = str(option)
        matches = [record for record in self.index.records if record.raw_text == raw]
        if len(matches) == 1:
            return matches[0].bid
        if len(matches) > 1:
            return None
        header = option.lines[0] if option.lines else ""
        header_matches = [
            record for record in self.index.records if record.option.lines[0] == header
        ]
        if len(header_matches) == 1:
            return header_matches[0].bid
        return None

    def _detect_native_swallow(
        self, option: Option, section_name: str, occurrence: int
    ) -> list[dict[str, Any]]:
        raw = str(option)
        found: list[dict[str, Any]] = []
        for bid, record in self._resolved_blocks.items():
            if bid == self._origin_for_option(option):
                continue
            if record.raw_text and (
                record.raw_text in raw
                or any(line and line in raw for line in record.raw_text.splitlines())
            ):
                found.append(
                    {
                        "block_id": bid,
                        "exact_text": record.raw_text,
                        "actual_owner": {
                            "section": section_name,
                            "section_occurrence": occurrence,
                            "raw_key": option.raw_key,
                            "value": option.value,
                            "raw_text": raw,
                        },
                    }
                )
        return found

    def _compare_observation(
        self, obs: Observation, expect: Expectation | None
    ) -> list[str]:
        if expect is None:
            return []
        mismatches: list[str] = []
        if expect.state is not None and obs.state != expect.state:
            mismatches.append(f"state: expected {expect.state!r}, got {obs.state!r}")
        if expect.value is not None and obs.value != expect.value:
            mismatches.append(f"value: expected {expect.value!r}, got {obs.value!r}")
        if expect.origin is not None:
            wanted_origin = self._normalize_origin(expect.origin)
            if obs.origin is not None and obs.origin != wanted_origin:
                mismatches.append(
                    f"origin: expected exact block {wanted_origin!r}, got {obs.origin!r}"
                )
            elif obs.origin is None and obs.state in {"value", "empty", "no_value"}:
                # Duplicate byte-identical originals: the tagged replay owns identity.
                mismatches.append(
                    f"origin: could not disambiguate exact block for {wanted_origin!r}"
                )
        if expect.origins:
            wanted_origins = {self._normalize_origin(o) for o in expect.origins}
            if obs.origin is not None and obs.origin not in wanted_origins:
                mismatches.append(
                    f"origin: expected one of {sorted(wanted_origins)}, got {obs.origin!r}"
                )
        if expect.raw_text is not None and obs.raw_text != expect.raw_text:
            mismatches.append(
                f"raw_text: expected {expect.raw_text!r}, got {obs.raw_text!r}"
            )
        return mismatches

    def finalize_reports(
        self,
        reports: list[TicketReport],
        fast_by_ticket: Mapping[str, list[FastStepResult]],
    ) -> None:
        """Attach tagged exact-origin evidence and recompute step verdicts.

        The native ConfigUpdater replay is the acceptance truth for values and
        states; the screened tagged replay resolves which exact original block
        a byte-identical candidate corresponds to.
        """
        tickets_by_id = {ticket.id: ticket for ticket in self.order.tickets}
        for report in reports:
            ticket = tickets_by_id[report.id]
            fast_steps = fast_by_ticket.get(report.id, [])
            for step_report in report.steps:
                observation = step_report.observation
                if observation is None:
                    continue
                fast = next(
                    (f for f in fast_steps if f.index == step_report.index), None
                )
                if fast is not None and fast.observation is not None:
                    if observation.origin is None:
                        observation.origin = fast.observation.get("origin")
                    if not observation.swallowed:
                        observation.swallowed = fast.observation.get("swallowed", [])
                    if observation.location is None:
                        observation.location = fast.observation.get("location")
                    fast_deleted = fast.observation.get("deleted")
                    if (
                        observation.deleted is not None
                        and fast_deleted
                        and not observation.deleted.get("origin")
                    ):
                        observation.deleted["origin"] = fast_deleted.get("origin")
                step_spec = ticket.steps[step_report.index]
                if step_spec.op == "read":
                    step_report.mismatches = self._compare_observation(
                        observation, step_spec.expect
                    )
                    step_report.passed = not step_report.mismatches
            report.passed = all(step.passed for step in report.steps)

    # -- tree mutation for the delivered scroll ------------------------------

    def apply_assignment_to_doc(self, assignment: dict[str, str | None]) -> str:
        """Move the exact original block objects and serialize the shared scroll."""
        moved = {bid for bid, sid in assignment.items() if sid is not None}
        # Detach every moved block from its original parent.
        for bid in moved:
            record = self._resolved_blocks[bid]
            if record.option.has_container():
                record.option.detach()
        socket_members: dict[str, list[str]] = {}
        for bid, sid in assignment.items():
            if sid is not None:
                socket_members.setdefault(sid, []).append(bid)
        for sid, members in socket_members.items():
            ordered = self._socket_emission_order(sid, set(members))
            socket_members[sid] = ordered

        before_hooks: dict[int, list[str]] = {}
        after_hooks: dict[int, list[str]] = {}
        start_hooks: dict[int, list[str]] = {}
        end_hooks: dict[int, list[str]] = {}
        for sid, (socket, section, anchor) in self._resolved_sockets.items():
            if sid not in socket_members:
                continue
            if socket.anchor.kind == "section_start":
                start_hooks.setdefault(id(section), []).append(sid)
            elif socket.anchor.kind == "section_end":
                end_hooks.setdefault(id(section), []).append(sid)
            elif anchor is not None:
                hooks = before_hooks if socket.position == "before" else after_hooks
                hooks.setdefault(id(anchor), []).append(sid)

        for section in self.index.doc.section_blocks():
            new_structure: list[Option | Comment | Space] = []
            self._emit_socket_blocks(
                start_hooks.get(id(section), []), socket_members, section, new_structure
            )
            for child in list(section._structure):
                self._emit_socket_blocks(
                    before_hooks.get(id(child), []),
                    socket_members,
                    section,
                    new_structure,
                )
                child_record = self._record_of_child(child)
                is_relocated_origin = (
                    child_record is not None
                    and child_record.bid in moved
                    and assignment.get(child_record.bid) is not None
                )
                if not is_relocated_origin:
                    new_structure.append(child)
                self._emit_socket_blocks(
                    after_hooks.get(id(child), []),
                    socket_members,
                    section,
                    new_structure,
                )
            self._emit_socket_blocks(
                end_hooks.get(id(section), []), socket_members, section, new_structure
            )
            section._structure = new_structure
        return str(self.index.doc)

    def _emit_socket_blocks(
        self,
        sids: Sequence[str],
        socket_members: Mapping[str, list[str]],
        section: Section,
        structure: list[Option | Comment | Space],
    ) -> None:
        """Append the exact original blocks signed to the given sockets."""
        for sid in sids:
            for bid in socket_members.get(sid, []):
                option = self._resolved_blocks[bid].option
                option.attach(section)
                structure.append(option)

    # -- search --------------------------------------------------------------

    def _enumerate_assignments(self) -> Sequence[dict[str, str | None]]:
        """Yield assignments by increasing move count, then work-order socket order."""
        block_ids = list(self.blocks)
        choices: dict[str, list[tuple[str, str | None]]] = {}
        for bid in block_ids:
            block = self.blocks[bid]
            block_choices: list[tuple[str, str | None]] = [("stay", None)]
            block_choices.extend(("socket", sid) for sid in block.sockets)
            choices[bid] = block_choices

        assignments: list[dict[str, str | None]] = []
        for move_count in range(len(block_ids) + 1):
            assignments.extend(
                self._assignments_with_count(block_ids, choices, move_count)
            )
        return assignments

    @staticmethod
    def _assignments_with_count(
        block_ids: Sequence[str],
        choices: Mapping[str, Sequence[tuple[str, str | None]]],
        move_count: int,
    ) -> list[dict[str, str | None]]:
        """All assignments using exactly ``move_count`` socket placements.

        Order follows the work-order block order and each block's ordered
        alternative sockets, which gives the required tie-break.
        """
        result: list[dict[str, str | None]] = []
        total = len(block_ids)

        def dfs(pos: int, current: dict[str, str | None], used: int) -> None:
            if used > move_count or used + (total - pos) < move_count:
                return
            if pos == total:
                if used == move_count:
                    result.append(dict(current))
                return
            bid = block_ids[pos]
            for _kind, sid in choices[bid]:
                current[bid] = sid
                dfs(pos + 1, current, used + (1 if sid is not None else 0))
                del current[bid]

        dfs(0, {}, 0)
        return result

    def run(self) -> OrganizeResult:
        assignments = self._enumerate_assignments()
        evaluated: list[EvaluatedCandidate] = []

        for assignment in assignments:
            candidate = self.render_candidate(assignment)
            fast_by_ticket = {
                ticket.id: self.fast_replay(candidate, ticket)
                for ticket in self.order.tickets
            }
            score = self._fast_expectation_score(fast_by_ticket)
            all_fast_pass = all(
                all(step.passed for step in steps) for steps in fast_by_ticket.values()
            )
            evaluated.append((assignment, candidate, fast_by_ticket, score))
            if not all_fast_pass:
                continue
            # Authoritative confirmation on the real ConfigUpdater replay.
            scroll = self.apply_assignment_to_doc(assignment)
            native_reports = [
                self.verify_native(ticket, scroll) for ticket in self.order.tickets
            ]
            self.finalize_reports(native_reports, fast_by_ticket)
            if all(report.passed for report in native_reports):
                return self._success_result(
                    assignment, scroll, native_reports, len(evaluated)
                )
            # The guarded line model mirrors the parser rules; a disagreement here
            # means the model needs work rather than silently shipping a bad scroll.
            raise OrganizeError(
                "Internal verification mismatch between local placement model and "
                "ConfigUpdater replay; please report the work order"
            )

        return self._failure_result(evaluated)

    def _primary_assignment(self) -> dict[str, str | None]:
        """The work-order's first-choice arrangement (first socket per block)."""
        return {
            block.id: (block.sockets[0] if block.sockets else None)
            for block in self.order.blocks
        }

    def _fast_expectation_score(
        self, fast_by_ticket: Mapping[str, list[FastStepResult]]
    ) -> int:
        score = 0
        for ticket in self.order.tickets:
            steps = fast_by_ticket[ticket.id]
            for step_index, step_spec in enumerate(ticket.steps):
                if step_spec.op == "read" and step_spec.expect is not None:
                    fast_step = next((f for f in steps if f.index == step_index), None)
                    if fast_step is not None and fast_step.passed:
                        score += 1
        return score

    # -- result assembly ------------------------------------------------------

    def _move_records(self, assignment: dict[str, str | None]) -> list[MoveRecord]:
        records: list[MoveRecord] = []
        for bid, sid in assignment.items():
            if sid is None:
                continue
            record = self._resolved_blocks[bid]
            socket = self.sockets[sid]
            _spec, section, anchor = self._resolved_sockets[sid]
            members = {
                other for other, other_sid in assignment.items() if other_sid == sid
            }
            order = self._socket_emission_order(sid, members).index(bid)
            destination = {
                "section": section.name,
                "section_occurrence": socket.section_occurrence,
                "socket_id": sid,
                "anchor": self._anchor_dict(socket, anchor),
                "position": socket.position,
                "socket_order": order,
                "shared_socket_size": len(members),
            }
            records.append(
                MoveRecord(
                    block_id=bid,
                    exact_text=record.raw_text,
                    original=record.location_dict(),
                    destination=destination,
                )
            )
        return records

    @staticmethod
    def _anchor_dict(socket: Socket, anchor: Block | None) -> dict[str, Any]:
        data: dict[str, Any] = {"kind": socket.anchor.kind}
        if socket.anchor.raw_key is not None:
            data["raw_key"] = socket.anchor.raw_key
        data["occurrence"] = socket.anchor.occurrence
        if socket.anchor.line is not None:
            data["line"] = socket.anchor.line
        if anchor is not None and isinstance(anchor, Option):
            data["resolved_raw_key"] = anchor.raw_key
        if anchor is not None and isinstance(anchor, Space):
            data["resolved_block"] = "Space"
        return data

    def _success_result(
        self,
        assignment: dict[str, str | None],
        scroll: str,
        reports: list[TicketReport],
        candidates_tried: int,
    ) -> OrganizeResult:
        moves = self._move_records(assignment)
        original_lines = self.order.source.splitlines(keepends=True)
        scroll_lines = scroll.splitlines(keepends=True)
        bytes_preserved = sorted(original_lines) == sorted(scroll_lines)
        unique_blocks = sum(
            1
            for section in self.index.doc.section_blocks()
            for child in section.structure
            if isinstance(child, Option)
        )
        return OrganizeResult(
            ok=True,
            scroll=scroll,
            moves=moves,
            tickets=reports,
            diagnostics=[],
            summary={
                "moves": len(moves),
                "moved_block_ids": [move.block_id for move in moves],
                "assignment": assignment,
                "candidates_tried": candidates_tried,
                "search": "minimize moved blocks; ties follow work-order socket order",
                "byte_line_multiset_preserved": bytes_preserved,
                "option_blocks_in_scroll": unique_blocks,
                "readers": sorted(
                    {
                        ticket.reader
                        if isinstance(ticket.reader, str)
                        else ticket.reader.name
                        for ticket in self.order.tickets
                    }
                ),
                "tickets_passed": [report.id for report in reports],
            },
        )

    def _failure_result(
        self, evaluated: Sequence[EvaluatedCandidate]
    ) -> OrganizeResult:
        diagnostics = self._mutual_occupation_diagnostics()
        reports: list[TicketReport] = []
        primary = self._primary_assignment()
        primary_entry = next(
            (entry for entry in evaluated if entry[0] == primary), None
        )
        if primary_entry is not None:
            assignment, _candidate, fast_by_ticket, _score = primary_entry
            scroll = self.apply_assignment_to_doc(assignment)
            reports = [
                self.verify_native(ticket, scroll) for ticket in self.order.tickets
            ]
            self.finalize_reports(reports, fast_by_ticket)
            diagnostics.extend(self._swallow_diagnostics(evaluated))
            diagnostics.extend(self._failed_step_diagnostics(reports))
        if not any(d.kind == "no_feasible_arrangement" for d in diagnostics):
            diagnostics.append(
                Diagnostic(
                    kind="no_feasible_arrangement",
                    message=(
                        "No arrangement of the approved sockets lets every ticket pass its "
                        "delete-first replay from one shared finished scroll."
                    ),
                    details={"candidates_evaluated": len(evaluated)},
                )
            )
        return OrganizeResult(
            ok=False,
            scroll=None,
            moves=[],
            tickets=reports,
            diagnostics=diagnostics,
            summary={
                "moves": 0,
                "primary_assignment": primary,
                "candidates_evaluated": len(evaluated),
                "reason": "all tickets cannot be satisfied jointly",
            },
        )

    def _mutual_occupation_diagnostics(self) -> list[Diagnostic]:
        claims: dict[str, list[dict[str, Any]]] = {}
        for ticket in self.order.tickets:
            for step_index, step in enumerate(ticket.steps):
                if step.op != "read" or step.expect is None:
                    continue
                wanted: list[str] = []
                if step.expect.origin:
                    wanted.append(self._normalize_origin(step.expect.origin))
                wanted.extend(self._normalize_origin(o) for o in step.expect.origins)
                section_name = step.section or ticket.section
                for bid in wanted:
                    claims.setdefault(bid, []).append(
                        {
                            "ticket": ticket.id,
                            "step": step_index,
                            "section": section_name,
                            "key": step.key,
                            "reader": ticket.reader
                            if isinstance(ticket.reader, str)
                            else ticket.reader.name,
                        }
                    )
        diagnostics: list[Diagnostic] = []
        for bid, claim_list in claims.items():
            sections = {claim["section"] for claim in claim_list}
            if len(sections) <= 1:
                continue
            block = self.blocks.get(bid)
            socket_info = []
            if block is not None:
                for sid in block.sockets:
                    socket = self.sockets[sid]
                    socket_info.append(
                        {
                            "socket_id": sid,
                            "section": socket.section,
                            "section_occurrence": socket.section_occurrence,
                        }
                    )
            record = self._resolved_blocks.get(bid) or self.index.by_id.get(bid)
            diagnostics.append(
                Diagnostic(
                    kind="mutual_occupation",
                    message=(
                        f"Original block {bid!r} is claimed by tickets targeting different "
                        f"sections {sorted(sections)}; one original block can be moved at most "
                        "once and cannot occupy two sockets/sections."
                    ),
                    details={
                        "block_id": bid,
                        "original": record.location_dict()
                        if isinstance(record, BlockRecord)
                        else None,
                        "claims": claim_list,
                        "approved_sockets": socket_info,
                    },
                )
            )
        return diagnostics

    def _swallow_diagnostics(
        self,
        evaluated: Sequence[EvaluatedCandidate],
    ) -> list[Diagnostic]:
        seen: set[tuple[str, str, str]] = set()
        diagnostics: list[Diagnostic] = []
        for assignment, _candidate, fast_by_ticket, _score in evaluated:
            for ticket in self.order.tickets:
                for fast_step in fast_by_ticket[ticket.id]:
                    obs = fast_step.observation
                    if obs is None:
                        continue
                    for swallowed in obs.get("swallowed", []):
                        key = (
                            ticket.id,
                            swallowed["block_id"],
                            swallowed["actual_owner"]["raw_key"],
                        )
                        if key in seen:
                            continue
                        seen.add(key)
                        sid = assignment.get(swallowed["block_id"])
                        swallowed_record = self._resolved_blocks.get(
                            swallowed["block_id"]
                        )
                        diagnostics.append(
                            Diagnostic(
                                kind="blocking_segment",
                                message=(
                                    f"Socket {sid!r} places original block "
                                    f"{swallowed['block_id']!r} as a continuation of "
                                    f"{swallowed['actual_owner']['raw_key']!r} in section "
                                    f"{swallowed['actual_owner']['section']!r}; it is not an "
                                    "independent option, so the ticket cannot read its value."
                                ),
                                details={
                                    "ticket": ticket.id,
                                    "reader": ticket.reader
                                    if isinstance(ticket.reader, str)
                                    else ticket.reader.name,
                                    "socket_id": sid,
                                    "block_id": swallowed["block_id"],
                                    "original_location": (
                                        swallowed_record.location_dict()
                                        if swallowed_record is not None
                                        else None
                                    ),
                                    "segment": swallowed["exact_text"],
                                    "actual_owner": swallowed["actual_owner"],
                                    "step": fast_step.index,
                                },
                            )
                        )
        return diagnostics

    def _failed_step_diagnostics(self, reports: list[TicketReport]) -> list[Diagnostic]:
        diagnostics: list[Diagnostic] = []
        for report in reports:
            for step in report.steps:
                if step.passed or step.observation is None:
                    continue
                obs = step.observation
                if obs.swallowed:
                    continue  # already reported as blocking_segment
                diagnostics.append(
                    Diagnostic(
                        kind="ticket_failure",
                        message=(
                            f"Ticket {report.id!r} step {step.index} ({step.op} "
                            f"{obs.key!r} in [{obs.section}]) does not match the signed "
                            f"expectation: {'; '.join(step.mismatches) or 'check failed'}."
                        ),
                        details={
                            "ticket": report.id,
                            "reader": report.reader,
                            "step": step.index,
                            "mismatches": step.mismatches,
                            "observation": obs.to_dict(),
                            "expected": step.expected,
                        },
                    )
                )
        return diagnostics


# ---------------------------------------------------------------------------
# Convenience entry points and CLI
# ---------------------------------------------------------------------------


def organize(
    order: WorkOrder | Mapping[str, Any] | None = None,
    **kwargs: Any,
) -> OrganizeResult:
    """Run the offline organizer for a :class:`WorkOrder` or JSON-compatible mapping.

    Pass either a :class:`WorkOrder`/mapping as ``order`` or the work-order
    fields as keyword arguments (``source``, ``blocks``, ``sockets``,
    ``tickets``, ``readers``, ...).
    """
    if order is None:
        order = WorkOrder.coerce(kwargs)
    elif isinstance(order, Mapping):
        order = WorkOrder.coerce(order)
    if not isinstance(order, WorkOrder):
        raise OrganizeError(
            "organize() expects a WorkOrder or a JSON-compatible mapping"
        )
    return Organizer(order).run()


# Descriptive alias for the offline INI consolidation entry point.
organize_ini = organize


def organize_work_order(data: Mapping[str, Any]) -> dict[str, Any]:
    """Coerce a JSON-compatible work order and return the JSON-serializable report."""
    return organize(data).to_dict()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m configupdater.organize",
        description="Offline organizer for legacy INI scrolls with duplicate sections/keys.",
    )
    parser.add_argument(
        "work_order", help="Path to the JSON work order (use '-' for stdin)"
    )
    parser.add_argument(
        "--scroll-out", help="Write the finished 整理卷 INI here on success"
    )
    parser.add_argument("--report-out", help="Write the JSON verification report here")
    parser.add_argument(
        "--pretty", action="store_true", help="Pretty-print the JSON report"
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Command-line entry point: ``python -m configupdater.organize WORK_ORDER.json``."""
    args = _build_parser().parse_args(argv)
    try:
        if args.work_order == "-":
            data = json.loads(sys.stdin.read())
            base_dir = Path.cwd()
        else:
            order_path = Path(args.work_order)
            data = json.loads(order_path.read_text(encoding="utf-8"))
            base_dir = order_path.resolve().parent
        order = WorkOrder.coerce(data, base_dir=base_dir)
        result = Organizer(order).run()
        report = result.to_dict()
        report_text = json.dumps(
            report, ensure_ascii=False, indent=2 if args.pretty else None
        )
        if args.report_out:
            Path(args.report_out).write_text(report_text + "\n", encoding="utf-8")
        else:
            sys.stdout.write(report_text + "\n")
        if result.ok and args.scroll_out and result.scroll is not None:
            Path(args.scroll_out).write_text(result.scroll, encoding="utf-8")
        if not result.ok:
            for diagnostic in result.diagnostics:
                print(f"[{diagnostic.kind}] {diagnostic.message}", file=sys.stderr)
            return 2
        return 0
    except (OrganizeError, json.JSONDecodeError, OSError) as exc:
        print(f"organize: error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
