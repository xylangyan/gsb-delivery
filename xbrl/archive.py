"""
档案台 — versioned archive reader for plain-text ``nonNumeric`` iXBRL facts.

A financial report fact only keeps its opening text on the entry page; the
rest is reached through iXBRL ``continuedAt`` references to continuation heads
that live in the same signed release.  This module builds an archive console
that can, for any signed version (签版), answer:

* the total number of Unicode code points of one fact's full text;
* the content of a half-open code-point window ``[start, end)``;
* the per-piece original locations: the immutable source file identity and
  the actual byte range inside the original bytes (XML escapes such as
  ``&amp;`` or ``&#x5df1;`` may span several original bytes).

Only plain-text ``nonNumeric`` content is read.  No format transformation and
no escaped markers are produced.  Inline tags (``<em>``, ``<b>``, ...) occupy
zero characters; the text inside them is counted in document order.  The whole
content of an ``ix:exclude`` subtree is skipped, while text after it is still
counted in order.  Character positions are code points of the text as produced
by a normal XML parse (``xml.parsers.expat``); source positions are byte
offsets into the original file.

The registration manifest (登记清单) is the unit that switches a group of
connection edges or introduces a new version's originals.  Every registered
version is an immutable snapshot: switching two connections with one slip
issues a new version and never rewrites an older signed version.

Canonical scenario (also runnable as ``python -m xbrl.archive demo``):

    entry.xml contains facts F and G with ``continuedAt="A"`` / ``"B"`` and
    empty continuation heads A and B.  K.xml and M.xml are different original
    files, both containing the decoded text ``己庚辛``.  F opens with::

        甲<em><b>乙</b>丙</em>丁<ix:exclude>隐</ix:exclude>戊

    so F's own visible text is ``甲乙丙丁戊`` (five code points; ``隐`` is
    excluded).  The old manifest binds ``A -> K`` and ``B -> M``; therefore
    ``F[4:7]`` is ``戊己庚`` and the last two characters come from K.  The new
    slip binds ``A -> M`` and ``B -> K`` atomically: F's value, length and
    window text are unchanged but the last two characters now point at M, while
    the old version still resolves them to K.

Basic usage::

    from xbrl.archive import Archive

    archive = Archive()
    archive.register_manifest({
        "version": "v1",
        "sources": {"entry": "entry.xml", "K": "K.xml", "M": "M.xml"},
        "connections": [{"from": "A", "to": "K"}, {"from": "B", "to": "M"}],
    }, base_dir="/path/to/originals")

    archive.length("v1", "F")                 # 8
    window = archive.window("v1", "F", 4, 7)  # window.text == "戊己庚"
    window.pieces[-1].source.path            # .../K.xml
    window.pieces[-1].byte_start, ...         # actual byte range in K.xml

    archive.issue_correction("v1", [
        {"from": "A", "to": "M"},
        {"from": "B", "to": "K"},
    ], new_version="v2")

The original ``xbrl`` parsing entry points are untouched by this module; this
reading mode is opt-in via ``xbrl.archive``.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import xml.parsers.expat
from bisect import bisect_right
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

__all__ = [
    "Archive",
    "ArchiveConsole",
    "ArchiveError",
    "ArchiveParseError",
    "ArchiveGraphError",
    "ManifestError",
    "VersionNotFoundError",
    "VersionExistsError",
    "FactNotFoundError",
    "WindowRangeError",
    "DuplicateContinuationIdError",
    "ContinuationOccupiedError",
    "ContinuationCycleError",
    "MissingOriginalError",
    "ContinuationAmbiguousError",
    "WindowResult",
    "Piece",
    "SourceLocation",
    "SegmentLocation",
    "ChainReport",
    "FactView",
    "ParsedSource",
    "SourceLibrary",
    "load_manifest",
    "parse_original_bytes",
    "write_canonical_fixtures",
    "canonical_manifest_v1",
    "canonical_manifest_v2",
    "canonical_partial_slip",
    "demo_self_check",
    "run_demo",
    "main",
]

IX_EXCLUDE_LOCAL = "exclude"
IX_NON_NUMERIC_LOCAL = "nonnumeric"
IX_CONTINUATION_LOCAL = "continuation"

_NAMED_ENTITIES = {"amp": 0x26, "lt": 0x3C, "gt": 0x3E, "quot": 0x22, "apos": 0x27}


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class ArchiveError(Exception):
    """Base class for every error raised by the archive console."""


class ArchiveParseError(ArchiveError):
    """An original file could not be parsed as XML/plain text."""

    def __init__(self, path: str, detail: str) -> None:
        self.path = path
        self.detail = detail
        super().__init__(f"原片解析失败 {path}: {detail}")


class ManifestError(ArchiveError):
    """A registration manifest (登记清单) is malformed or contradictory."""


class VersionNotFoundError(ArchiveError):
    """No signed version with the requested id is registered."""

    def __init__(self, version_id: str) -> None:
        self.version_id = version_id
        super().__init__(f"找不到已签版: {version_id}")


class VersionExistsError(ArchiveError):
    """A signed version id already exists; signed versions are immutable."""

    def __init__(self, version_id: str) -> None:
        self.version_id = version_id
        super().__init__(f"签版已存在且不可改写: {version_id}")


class FactNotFoundError(ArchiveError):
    """A fact key is not bound in the requested version."""

    def __init__(self, version_id: str, fact_key: str, available: Sequence[str]) -> None:
        self.version_id = version_id
        self.fact_key = fact_key
        self.available = list(available)
        super().__init__(
            f"版本 {version_id} 中找不到事实 {fact_key!r}; 可用事实: {', '.join(self.available) or '(无)'}"
        )


class WindowRangeError(ArchiveError):
    """A half-open window is outside the fact's full code-point length."""

    def __init__(self, version_id: str, fact_key: str, start: int, end: int, total: int) -> None:
        self.version_id = version_id
        self.fact_key = fact_key
        self.start = start
        self.end = end
        self.total_length = total
        super().__init__(f"版本 {version_id} 事实 {fact_key!r} 的字符窗 [{start}, {end}) 越界; 全长 {total}")


class ArchiveGraphError(ArchiveError):
    """Base class for continuation-chain / registration graph faults."""

    def __init__(
        self,
        message: str,
        *,
        version_id: str | None = None,
        edge: tuple[str, str | None] | None = None,
        continuation_id: str | None = None,
    ) -> None:
        self.version_id = version_id
        self.edge = edge
        self.continuation_id = continuation_id
        super().__init__(message)

    @staticmethod
    def format_edge(edge: tuple[str, str | None] | None) -> str:
        if edge is None:
            return "<未知边>"
        source, target = edge
        return f"{source} → {target if target is not None else '〈未登记后继〉'}"


class DuplicateContinuationIdError(ArchiveGraphError):
    """A continuation id is declared more than once inside one version."""


class ContinuationOccupiedError(ArchiveGraphError):
    """A continuation is claimed by more than one predecessor (续接重占)."""

    def __init__(self, version_id: str, continuation_id: str, occupants: Sequence[IncomingRef]) -> None:
        self.occupants = list(occupants)
        descriptions = "；".join(ref.description for ref in occupants)
        super().__init__(
            f"版本 {version_id} 内续接 {continuation_id!r} 被多个前驱占用（续接重占）: {descriptions}",
            version_id=version_id,
            continuation_id=continuation_id,
        )


class ContinuationCycleError(ArchiveGraphError):
    """The fact's continuation chain loops back to an already visited node."""

    def __init__(
        self,
        version_id: str,
        cycle: Sequence[str],
        closing_edge: tuple[str, str],
        reach_edge: tuple[str, str | None] | None = None,
    ) -> None:
        self.cycle = list(cycle)
        self.closing_edge = closing_edge
        chain = " → ".join(cycle)
        super().__init__(
            f"版本 {version_id} 续接成环: {chain}；闭合原边 {self.format_edge(closing_edge)}",
            version_id=version_id,
            edge=closing_edge,
            continuation_id=closing_edge[1],
        )
        self.reach_edge = reach_edge


class MissingOriginalError(ArchiveGraphError):
    """An edge points at a continuation/original that is not authorized/present."""

    def __init__(
        self,
        version_id: str | None,
        *,
        edge: tuple[str, str | None] | None,
        target: str,
        reason: str,
        path: str | None = None,
        authorized_sources: Sequence[str] = (),
        other_versions: Sequence[str] = (),
    ) -> None:
        self.target = target
        self.reason = reason
        self.path = path
        self.authorized_sources = list(authorized_sources)
        self.other_versions = list(other_versions)
        details = [f"所欠原边 {self.format_edge(edge)}", f"目标续接/原片 {target!r}", reason]
        if path is not None:
            details.append(f"文件路径 {path}")
        if self.authorized_sources:
            details.append(f"本版有权原片: {', '.join(self.authorized_sources)}")
        if self.other_versions:
            details.append(f"同一 ID 另见于版本: {', '.join(self.other_versions)}")
        super().__init__("；".join(details), version_id=version_id, edge=edge, continuation_id=target)


class ContinuationAmbiguousError(ArchiveGraphError):
    """A continuation id resolves to several original elements in one version."""


# ---------------------------------------------------------------------------
# Result / location value objects
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SourceLocation:
    """Identity of an original file plus integrity metadata."""

    source_id: str
    path: str
    sha256: str
    format: str

    def to_dict(self) -> dict[str, Any]:
        return {"source_id": self.source_id, "path": self.path, "sha256": self.sha256, "format": self.format}


@dataclass(frozen=True)
class Piece:
    """One contiguous run of counted code points from a single source run."""

    text: str
    start: int
    end: int
    byte_start: int
    byte_end: int
    source: SourceLocation
    node_id: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "char_start": self.start,
            "char_end": self.end,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "node_id": self.node_id,
            "source": self.source.to_dict(),
        }


@dataclass(frozen=True)
class SegmentLocation:
    """A whole chain segment contributed by one continuation node/source."""

    node_id: str
    source: SourceLocation
    start: int
    end: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "char_start": self.start,
            "char_end": self.end,
            "source": self.source.to_dict(),
        }


@dataclass(frozen=True)
class WindowResult:
    """Content and provenance of a half-open code-point window."""

    version: str
    fact: str
    start: int
    end: int
    total_length: int
    text: str
    pieces: tuple[Piece, ...]
    segments: tuple[SegmentLocation, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "fact": self.fact,
            "char_start": self.start,
            "char_end": self.end,
            "total_length": self.total_length,
            "text": self.text,
            "pieces": [piece.to_dict() for piece in self.pieces],
            "segments": [segment.to_dict() for segment in self.segments],
        }


@dataclass(frozen=True)
class ChainReport:
    """Diagnostic result of walking one fact's complete finite chain."""

    fact: str
    total_length: int
    nodes: tuple[str, ...]
    sources: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "fact": self.fact,
            "total_length": self.total_length,
            "nodes": list(self.nodes),
            "sources": list(self.sources),
        }


# ---------------------------------------------------------------------------
# Byte-accurate original parsing
# ---------------------------------------------------------------------------


@dataclass
class Run:
    """A decoded text callback region of an original file.

    ``byte_start``/``byte_end`` bracket the raw source region that produced the
    run; entity references inside that region keep their original raw bytes
    (e.g. ``&amp;`` is five bytes for one code point).
    """

    text: str
    byte_start: int
    byte_end: int
    cp_offsets: list[int] | None = field(default=None, repr=False)


@dataclass
class ElementInfo:
    element_id: str
    local_name: str
    run_ids: list[int]
    byte_start: int
    byte_end: int
    attrs: dict[str, str]


@dataclass
class FactInfo:
    key: str
    name: str | None
    element_id: str | None
    continued_at: str | None
    run_ids: list[int]


@dataclass
class ParsedSource:
    """Fully parsed index of one immutable original file (shared by versions)."""

    path: str
    sha256: str
    fmt: str
    raw: bytes
    runs: list[Run]
    elements: dict[str, ElementInfo]
    facts: dict[str, FactInfo]


@dataclass
class _Frame:
    local_name: str
    attrs: dict[str, str]
    start_byte: int
    run_ids: list[int] = field(default_factory=list)
    skipped: bool = False
    element_id: str | None = None


def _local_tag_name(name: str) -> str:
    return name.rsplit(":", 1)[-1].lower()


def _normalized_attrs(attrs: Mapping[str, str]) -> dict[str, str]:
    normalized: dict[str, str] = {}
    for raw_name, value in attrs.items():
        normalized[raw_name.lower()] = value
        normalized[_local_tag_name(raw_name)] = value
    return normalized


def _attr(attrs: Mapping[str, str], *names: str) -> str | None:
    for name in names:
        value = attrs.get(name.lower())
        if value is not None and value != "":
            return value
    return None


def _run_cp_offsets(run: Run, raw: bytes) -> list[int] | None:
    """Return absolute start byte of every code point plus the run end.

    The index is built at most once per run and cached on the run, so a tiny
    window deep inside a very long run is an O(1) slice afterwards.  Handles
    literal UTF-8 bytes and the ordinary XML character/entity references.
    Returns ``None`` when the raw region cannot be aligned with the
    expat-decoded text (e.g. a DTD-declared custom entity).
    """

    if run.cp_offsets is not None:
        return run.cp_offsets
    segment = raw[run.byte_start : run.byte_end]
    offsets = [run.byte_start]
    index = 0
    try:
        while index < len(segment):
            byte = segment[index]
            if byte == 0x26:  # '&'
                semicolon = segment.index(b";", index)
                reference = segment[index + 1 : semicolon].decode("ascii")
                if reference[:1] == "#":
                    if reference[1:2] in ("x", "X"):
                        int(reference[2:], 16)
                    else:
                        int(reference[1:])
                elif _NAMED_ENTITIES.get(reference) is None:
                    return None
                index = semicolon + 1
            else:
                if byte < 0x80:
                    char_length = 1
                elif byte < 0xE0:
                    char_length = 2
                elif byte < 0xF0:
                    char_length = 3
                else:
                    char_length = 4
                index += char_length
            offsets.append(run.byte_start + index)
    except (ValueError, UnicodeDecodeError):
        return None
    if len(offsets) != len(run.text) + 1:
        return None
    run.cp_offsets = offsets
    return offsets


def _piece_byte_range(run: Run, raw: bytes, local_start: int, local_end: int) -> tuple[int, int]:
    if local_start == 0 and local_end == len(run.text):
        return run.byte_start, run.byte_end
    offsets = _run_cp_offsets(run, raw)
    if offsets is not None:
        return offsets[local_start], offsets[local_end]
    return run.byte_start, run.byte_end


def _parse_plain_text(data: bytes, path: str, digest: str) -> ParsedSource:
    has_bom = data.startswith(b"\xef\xbb\xbf")
    text = data.decode("utf-8-sig")
    run = Run(text=text, byte_start=3 if has_bom else 0, byte_end=len(data))
    return ParsedSource(path=path, sha256=digest, fmt="text", raw=data, runs=[run], elements={}, facts={})


def _parse_xml(data: bytes, path: str, digest: str) -> ParsedSource:
    parser = xml.parsers.expat.ParserCreate()
    runs: list[Run] = []
    marks: list[tuple[str, int]] = []
    run_mark_index: list[int] = []
    frames: list[_Frame] = []
    elements: dict[str, ElementInfo] = {}
    facts: dict[str, FactInfo] = {}

    def record_mark(kind: str) -> None:
        marks.append((kind, parser.CurrentByteIndex))

    def on_start(name: str, attrs: dict[str, str]) -> None:
        record_mark("start")
        start_byte = parser.CurrentByteIndex
        local_name = _local_tag_name(name)
        normalized_attrs = _normalized_attrs(attrs)
        parent_skipped = frames[-1].skipped if frames else False
        skipped = parent_skipped or local_name == IX_EXCLUDE_LOCAL
        element_id = _attr(normalized_attrs, "id", "xml:id")
        frames.append(
            _Frame(
                local_name=local_name,
                attrs=normalized_attrs,
                start_byte=start_byte,
                skipped=skipped,
                element_id=element_id,
            )
        )

    def on_end(name: str) -> None:
        record_mark("end")
        end_byte = parser.CurrentByteIndex
        frame = frames.pop()
        if frame.element_id is not None and frame.element_id not in elements:
            elements[frame.element_id] = ElementInfo(
                element_id=frame.element_id,
                local_name=frame.local_name,
                run_ids=list(frame.run_ids),
                byte_start=frame.start_byte,
                byte_end=end_byte,
                attrs=dict(frame.attrs),
            )
        if frame.local_name == IX_NON_NUMERIC_LOCAL:
            name_value = _attr(frame.attrs, "name")
            key = name_value or frame.element_id
            if key is not None and key not in facts:
                facts[key] = FactInfo(
                    key=key,
                    name=name_value,
                    element_id=frame.element_id,
                    continued_at=_attr(frame.attrs, "continuedat", "continuedAt"),
                    run_ids=list(frame.run_ids),
                )

    def on_character_data(text: str) -> None:
        record_mark("text")
        start_byte = parser.CurrentByteIndex
        current_frame = frames[-1] if frames else None
        if current_frame is not None and current_frame.skipped:
            return
        run_index = len(runs)
        runs.append(Run(text=text, byte_start=start_byte, byte_end=start_byte))
        run_mark_index.append(len(marks) - 1)
        if current_frame is not None:
            for ancestor in frames:
                ancestor.run_ids.append(run_index)

    parser.StartElementHandler = on_start
    parser.EndElementHandler = on_end
    parser.CharacterDataHandler = on_character_data

    try:
        parser.Parse(data, True)
    except xml.parsers.expat.ExpatError as exc:
        raise ArchiveParseError(path, f"line {exc.lineno} column {exc.offset}: {exc.code} {exc.message}") from exc

    for run, mark_index in zip(runs, run_mark_index, strict=True):
        run.byte_end = marks[mark_index + 1][1] if mark_index + 1 < len(marks) else len(data)

    return ParsedSource(path=path, sha256=digest, fmt="xml", raw=data, runs=runs, elements=elements, facts=facts)


def parse_original_bytes(data: bytes, *, path: str, fmt: str | None = None) -> ParsedSource:
    """Parse one immutable original file's bytes into a code-point index."""

    digest = hashlib.sha256(data).hexdigest()
    if fmt is None:
        fmt = "text" if Path(path).suffix.lower() in {".txt", ".text", ".plain"} else "xml"
    fmt = "text" if fmt in {"text", "plain", "txt"} else "xml"
    if fmt == "text":
        return _parse_plain_text(data, path, digest)
    return _parse_xml(data, path, digest)


class SourceLibrary:
    """Parses each original file at most once, keyed by resolved file identity."""

    def __init__(self) -> None:
        self._parsed_by_path: dict[str, ParsedSource] = {}
        self.parse_count_by_path: dict[str, int] = {}

    def obtain(self, path: str | Path, fmt: str | None = None) -> ParsedSource:
        resolved = str(Path(path).expanduser().resolve())
        cached = self._parsed_by_path.get(resolved)
        if cached is not None:
            return cached
        try:
            data = Path(resolved).read_bytes()
        except OSError as exc:
            raise MissingOriginalError(
                None, edge=None, target=resolved, reason=f"有权原片不可读: {exc}", path=resolved
            ) from exc
        parsed = parse_original_bytes(data, path=resolved, fmt=fmt)
        self._parsed_by_path[resolved] = parsed
        self.parse_count_by_path[resolved] = self.parse_count_by_path.get(resolved, 0) + 1
        return parsed

    def get(self, path: str | Path) -> ParsedSource | None:
        return self._parsed_by_path.get(str(Path(path).expanduser().resolve()))

    @property
    def total_parses(self) -> int:
        return sum(self.parse_count_by_path.values())


# ---------------------------------------------------------------------------
# Version graph
# ---------------------------------------------------------------------------


@dataclass
class SourceHandle:
    key: str
    path: str
    fmt: str
    parsed: ParsedSource


@dataclass
class FactBinding:
    key: str
    source_key: str
    element_id: str | None
    continued_at: str | None
    run_ids: list[int]


@dataclass
class NodeBinding:
    node_id: str
    source_key: str | None
    element_id: str | None
    unresolved: bool = False
    kind: str | None = None


@dataclass
class IncomingRef:
    kind: str
    owner: str
    edge: tuple[str, str | None]
    description: str


@dataclass
class Version:
    id: str
    sources: dict[str, SourceHandle]
    facts: dict[str, FactBinding]
    nodes: dict[str, NodeBinding]
    edges: dict[str, str]
    parents: dict[str, list[IncomingRef]]
    base_id: str | None = None


@dataclass
class Segment:
    owner: str
    node_id: str
    source_key: str
    source: SourceHandle
    run_ids: list[int]
    length: int
    start: int = 0
    end: int = 0


@dataclass
class ChainIndex:
    version_id: str
    fact: str
    segments: list[Segment]
    cumulative: list[int]
    total_length: int


@dataclass
class _SourceDecl:
    key: str
    path: str
    fmt: str | None


@dataclass
class _ConnectionDecl:
    source: str
    target: str


@dataclass
class _FactDecl:
    key: str
    source: str | None
    element: str | None
    continued_at: str | None


@dataclass
class _NodeDecl:
    node_id: str
    source: str | None
    element: str | None
    kind: str | None


@dataclass
class _ManifestSpec:
    version: str | None
    base: str | None
    sources: list[_SourceDecl]
    facts: list[_FactDecl]
    nodes: list[_NodeDecl]
    connections: list[_ConnectionDecl]


def _first_present(mapping: Mapping[str, Any], *names: str) -> Any:
    for name in names:
        value = mapping.get(name)
        if value is not None and value != "":
            return value
    return None


def _resolve_relative(path_text: str, base_dir: Path | str | None) -> str:
    path = Path(path_text).expanduser()
    if path.is_absolute() or base_dir is None:
        return str(path)
    return str(Path(base_dir) / path)


def _normalize_format(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).lower()
    if text in {"text", "plain", "txt", "plain-text", "plaintext"}:
        return "text"
    if text in {"xml", "xhtml", "html", "ixbrl"}:
        return "xml"
    return None


def _coerce_sources(raw: Any, base_dir: Path | None) -> list[_SourceDecl]:
    declarations: list[_SourceDecl] = []
    if raw is None:
        return declarations
    if isinstance(raw, Mapping):
        entries: Sequence[tuple[Any, Any]] = list(raw.items())
        for key, spec in entries:
            if isinstance(spec, (str, os.PathLike)):
                path_text, fmt = os.fspath(spec), None
            elif isinstance(spec, Mapping):
                path_text = _first_present(spec, "path", "file", "src", "source", "location", "路径", "文件")
                fmt = _normalize_format(_first_present(spec, "format", "fmt", "type", "格式"))
            else:
                raise ManifestError(f"原片登记 {key!r} 必须是路径字符串或 {{path, format}} 对象")
            if not path_text:
                raise ManifestError(f"原片登记 {key!r} 缺少路径")
            declarations.append(_SourceDecl(str(key), _resolve_relative(str(path_text), base_dir), fmt))
    elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        for item in raw:
            if not isinstance(item, Mapping):
                raise ManifestError("sources 列表中的每项必须是对象")
            key = _first_present(item, "key", "id", "name", "source_id", "标识")
            path_text = _first_present(item, "path", "file", "src", "source", "location", "路径")
            if key is None or path_text is None:
                raise ManifestError("sources 列表项必须包含 key/id 与 path")
            fmt = _normalize_format(_first_present(item, "format", "fmt", "type", "格式"))
            declarations.append(_SourceDecl(str(key), _resolve_relative(str(path_text), base_dir), fmt))
    else:
        raise ManifestError("sources 必须是映射或列表")
    return declarations


def _coerce_connections(raw: Any) -> list[_ConnectionDecl]:
    if raw is None:
        return []
    connections: list[_ConnectionDecl] = []
    if isinstance(raw, Mapping):
        for source, target in raw.items():
            connections.append(_ConnectionDecl(str(source), str(target)))
        return connections
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        for item in raw:
            if isinstance(item, Mapping):
                source = _first_present(
                    item, "from", "src", "source", "head", "continuation", "from_id", "起", "头", "续接头"
                )
                target = _first_present(item, "to", "dst", "target", "next", "to_id", "接", "目标", "后继", "原片")
            elif isinstance(item, (tuple, list)) and len(item) == 2:
                source, target = item[0], item[1]
            else:
                raise ManifestError(f"无法识别的连接声明: {item!r}")
            if source is None or target is None:
                raise ManifestError(f"连接声明缺少起点或目标: {item!r}")
            connections.append(_ConnectionDecl(str(source), str(target)))
        return connections
    raise ManifestError("connections 必须是 {from: to} 映射或 [{from, to}] 列表")


def _coerce_facts(raw: Any) -> list[_FactDecl]:
    if raw is None:
        return []
    declarations: list[_FactDecl] = []
    if isinstance(raw, Mapping):
        for key, spec in raw.items():
            if isinstance(spec, str):
                declarations.append(_FactDecl(str(key), None, spec, None))
            elif isinstance(spec, Mapping):
                declarations.append(
                    _FactDecl(
                        str(key),
                        _first_present(spec, "source", "src", "原片"),
                        _first_present(spec, "element", "element_id", "id", "元素"),
                        _first_present(spec, "continued_at", "continuedAt", "continuedat", "续接"),
                    )
                )
            else:
                raise ManifestError(f"事实登记 {key!r} 格式无效")
        return declarations
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        for item in raw:
            if not isinstance(item, Mapping) or "key" not in item:
                raise ManifestError("facts 列表项必须是带 key 的对象")
            declarations.append(
                _FactDecl(
                    str(item["key"]),
                    _first_present(item, "source", "src", "原片"),
                    _first_present(item, "element", "element_id", "id", "元素"),
                    _first_present(item, "continued_at", "continuedAt", "continuedat", "续接"),
                )
            )
        return declarations
    raise ManifestError("facts 必须是映射或列表")


def _coerce_nodes(raw: Any) -> list[_NodeDecl]:
    if raw is None:
        return []
    declarations: list[_NodeDecl] = []
    if isinstance(raw, Mapping):
        for node_id, spec in raw.items():
            if isinstance(spec, str):
                declarations.append(_NodeDecl(str(node_id), spec, None, None))
            elif isinstance(spec, Mapping):
                declarations.append(
                    _NodeDecl(
                        str(node_id),
                        _first_present(spec, "source", "src", "原片"),
                        _first_present(spec, "element", "element_id", "id", "元素"),
                        _first_present(spec, "kind", "type", "类型"),
                    )
                )
            else:
                raise ManifestError(f"续接节点登记 {node_id!r} 格式无效")
        return declarations
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        for item in raw:
            if not isinstance(item, Mapping) or "id" not in item:
                raise ManifestError("nodes 列表项必须是带 id 的对象")
            declarations.append(
                _NodeDecl(
                    str(item["id"]),
                    _first_present(item, "source", "src", "原片"),
                    _first_present(item, "element", "element_id", "id", "元素"),
                    _first_present(item, "kind", "type", "类型"),
                )
            )
        return declarations
    raise ManifestError("nodes 必须是映射或列表")


def coerce_manifest(raw: Mapping[str, Any], base_dir: Path | str | None = None) -> _ManifestSpec:
    """Normalize a user-supplied manifest dict into the internal spec."""

    if not isinstance(raw, Mapping):
        raise ManifestError("登记清单必须是 JSON 对象")
    base_path = Path(base_dir) if base_dir is not None else None
    version = _first_present(raw, "version", "version_id", "id", "release", "签版", "版本")
    base = _first_present(raw, "base", "base_version", "inherits", "based_on", "基线版", "基于")
    return _ManifestSpec(
        version=None if version is None else str(version),
        base=None if base is None else str(base),
        sources=_coerce_sources(raw.get("sources") or raw.get("originals") or raw.get("原片"), base_path),
        facts=_coerce_facts(raw.get("facts") or raw.get("事实")),
        nodes=_coerce_nodes(raw.get("nodes") or raw.get("continuations") or raw.get("续接头")),
        connections=_coerce_connections(
            raw.get("connections") or raw.get("links") or raw.get("edges") or raw.get("连接")
        ),
    )


def load_manifest(path: str | Path) -> dict[str, Any]:
    """Load a JSON registration manifest from a local file."""

    manifest_path = Path(path)
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ManifestError(f"登记清单不存在: {manifest_path}") from exc
    except json.JSONDecodeError as exc:
        raise ManifestError(f"登记清单不是合法 JSON: {manifest_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ManifestError(f"登记清单顶层必须是对象: {manifest_path}")
    return data


# ---------------------------------------------------------------------------
# Fact view
# ---------------------------------------------------------------------------


class FactView:
    """Convenient handle for one fact in one signed version."""

    def __init__(self, archive: Archive, version: Version | str, fact_key: str) -> None:
        self._archive = archive
        self._version_id = version.id if isinstance(version, Version) else str(version)
        self.fact = fact_key

    @property
    def version(self) -> str:
        return self._version_id

    @property
    def length(self) -> int:
        return self._archive.length(self._version_id, self.fact)

    @property
    def text(self) -> str:
        return self._archive.text(self._version_id, self.fact)

    def window(self, start: int, end: int) -> WindowResult:
        return self._archive.window(self._version_id, self.fact, start, end)

    def __getitem__(self, item: slice) -> WindowResult:
        if not isinstance(item, slice) or item.step is not None:
            raise TypeError("FactView 只支持半开切片，例如 archive.fact('v1', 'F')[4:7]")
        total = self.length
        start = 0 if item.start is None else item.start
        end = total if item.stop is None else item.stop
        return self.window(start, end)

    def __len__(self) -> int:
        return self.length

    def __str__(self) -> str:
        return self.text


# ---------------------------------------------------------------------------
# Archive console
# ---------------------------------------------------------------------------


class Archive:
    """Versioned archive console for continuation-chained plain-text facts."""

    def __init__(self) -> None:
        self.library = SourceLibrary()
        self._versions: dict[str, Version] = {}
        self._index_cache: dict[tuple[str, str], ChainIndex] = {}
        self.index_builds = 0
        self.chain_hop_visits = 0
        self.window_queries = 0

    # -- registration -------------------------------------------------------

    def register_manifest(
        self, manifest: Mapping[str, Any] | str | Path, *, base_dir: Path | str | None = None
    ) -> Version:
        """Register a complete signed version or apply a correction slip.

        A manifest with a ``base``/``base_version`` field is a correction slip:
        its connection group is applied atomically on top of that signed
        version to issue a new immutable version.
        """

        if isinstance(manifest, (str, Path)):
            manifest_path = Path(manifest)
            manifest_data = load_manifest(manifest_path)
            if base_dir is None:
                base_dir = manifest_path.parent
            return self.register_manifest(manifest_data, base_dir=base_dir)

        spec = coerce_manifest(manifest, base_dir)
        if spec.base is not None:
            base_version = self._require_version(spec.base)
            version_id = spec.version or f"{base_version.id}#correction-{len(self._versions) + 1}"
            if version_id in self._versions:
                raise VersionExistsError(version_id)
            version = self._build_version(version_id, spec, base=base_version)
            self._assert_registration_graph(version)
            self._versions[version_id] = version
            return version

        if spec.version is None:
            raise ManifestError("完整登记清单必须包含 version（已签版标识）")
        if spec.version in self._versions:
            raise VersionExistsError(spec.version)
        version = self._build_version(spec.version, spec, base=None)
        self._versions[spec.version] = version
        return version

    def register_version(
        self,
        version_id: str,
        sources: Mapping[str, str] | Sequence[Mapping[str, Any]],
        connections: Sequence[Mapping[str, Any] | tuple[str, str]] = (),
        *,
        facts: Mapping[str, Any] | None = None,
        nodes: Mapping[str, Any] | None = None,
        base_dir: Path | str | None = None,
    ) -> Version:
        """Register a signed version from plain Python structures."""

        if isinstance(sources, Mapping):
            sources_payload: Any = dict(sources)
        else:
            sources_payload = list(sources)
        manifest: dict[str, Any] = {"version": version_id, "sources": sources_payload, "connections": list(connections)}
        if facts is not None:
            manifest["facts"] = facts
        if nodes is not None:
            manifest["nodes"] = nodes
        return self.register_manifest(manifest, base_dir=base_dir)

    def issue_correction(
        self,
        base_version: str | Version,
        changes: Sequence[Mapping[str, Any] | tuple[str, str]],
        new_version: str | None = None,
        *,
        sources: Mapping[str, str] | None = None,
        nodes: Mapping[str, Any] | None = None,
        facts: Mapping[str, Any] | None = None,
        base_dir: Path | str | None = None,
    ) -> Version:
        """Atomically switch one group of connection edges on a signed base.

        All changes in ``changes`` take effect together.  If the resulting graph
        violates the unique-predecessor rule (续接重占) the new version is not
        issued and the base signed version stays fully usable.
        """

        base_id = base_version.id if isinstance(base_version, Version) else base_version
        manifest: dict[str, Any] = {"base": base_id, "connections": list(changes)}
        if new_version is not None:
            manifest["version"] = new_version
        if sources is not None:
            manifest["sources"] = dict(sources)
        if nodes is not None:
            manifest["nodes"] = dict(nodes)
        if facts is not None:
            manifest["facts"] = dict(facts)
        return self.register_manifest(manifest, base_dir=base_dir)

    def version(self, version_id: str) -> Version:
        return self._require_version(version_id)

    def version_ids(self) -> list[str]:
        return list(self._versions)

    def fact_view(self, version: str | Version, fact_key: str) -> FactView:
        version_id = version.id if isinstance(version, Version) else version
        self._require_version(version_id)
        return FactView(self, version_id, fact_key)

    def _require_version(self, version_id: str) -> Version:
        try:
            return self._versions[version_id]
        except KeyError as exc:
            raise VersionNotFoundError(version_id) from exc

    # -- graph construction -------------------------------------------------

    def _build_version(self, version_id: str, spec: _ManifestSpec, *, base: Version | None) -> Version:
        sources: dict[str, SourceHandle] = dict(base.sources) if base is not None else {}
        for source_decl in spec.sources:
            parsed = self.library.obtain(source_decl.path, source_decl.fmt)
            sources[source_decl.key] = SourceHandle(
                key=source_decl.key, path=parsed.path, fmt=parsed.fmt, parsed=parsed
            )

        facts: dict[str, FactBinding] = dict(base.facts) if base is not None else {}
        for fact_decl in spec.facts:
            source_key = fact_decl.source
            if source_key is None:
                source_key = next(iter(sources), None)
            if source_key is None or source_key not in sources:
                raise ManifestError(f"事实 {fact_decl.key!r} 引用了未登记原片 {source_key!r}")
            handle = sources[source_key]
            element_id = fact_decl.element
            run_ids: list[int]
            if element_id is not None:
                element_info = handle.parsed.elements.get(element_id)
                if element_info is None:
                    raise ManifestError(
                        f"事实 {fact_decl.key!r} 指定的元素 id={element_id!r} 不在原片 {handle.path} 中"
                    )
                run_ids = list(element_info.run_ids)
            elif fact_decl.key in handle.parsed.facts:
                fact_info = handle.parsed.facts[fact_decl.key]
                element_id = fact_info.element_id
                run_ids = list(fact_info.run_ids)
            else:
                run_ids = list(range(len(handle.parsed.runs)))
            continued_at = fact_decl.continued_at
            if continued_at is None and element_id is not None:
                element_info = handle.parsed.elements.get(element_id)
                if element_info is not None:
                    continued_at = element_info.attrs.get("continuedat")
            facts[fact_decl.key] = FactBinding(
                key=fact_decl.key,
                source_key=source_key,
                element_id=element_id,
                continued_at=continued_at,
                run_ids=run_ids,
            )

        for handle in sources.values():
            if handle.parsed.fmt != "xml":
                continue
            for fact_key, fact_info in handle.parsed.facts.items():
                if fact_key in facts:
                    continue
                facts[fact_key] = FactBinding(
                    key=fact_key,
                    source_key=handle.key,
                    element_id=fact_info.element_id,
                    continued_at=fact_info.continued_at,
                    run_ids=list(fact_info.run_ids),
                )

        nodes: dict[str, NodeBinding] = dict(base.nodes) if base is not None else {}
        for node_decl in spec.nodes:
            source_key = node_decl.source
            if source_key is not None and source_key not in sources:
                raise ManifestError(f"续接节点 {node_decl.node_id!r} 引用了未登记原片 {source_key!r}")
            nodes[node_decl.node_id] = NodeBinding(
                node_id=node_decl.node_id, source_key=source_key, element_id=node_decl.element, kind=node_decl.kind
            )

        edges: dict[str, str] = dict(base.edges) if base is not None else {}
        group_sources: set[str] = set()
        for connection in spec.connections:
            if connection.source in group_sources:
                raise ManifestError(f"同一连接组内续接 {connection.source!r} 出现了多条边")
            group_sources.add(connection.source)
            edges[connection.source] = connection.target

        required_node_ids: set[str] = set(edges) | set(edges.values())
        for fact_binding in facts.values():
            if fact_binding.continued_at:
                required_node_ids.add(fact_binding.continued_at)
        for node_id in required_node_ids:
            if node_id not in nodes:
                nodes[node_id] = self._auto_resolve_node(node_id, sources, version_id)

        parents = self._build_parent_map(version_id, facts, edges)
        return Version(
            id=version_id,
            sources=sources,
            facts=facts,
            nodes=nodes,
            edges=edges,
            parents=parents,
            base_id=base.id if base is not None else None,
        )

    def _auto_resolve_node(self, node_id: str, sources: Mapping[str, SourceHandle], version_id: str) -> NodeBinding:
        if node_id in sources:
            return NodeBinding(node_id=node_id, source_key=node_id, element_id=None)
        candidates = [
            handle for handle in sources.values() if handle.parsed.fmt == "xml" and node_id in handle.parsed.elements
        ]
        if len(candidates) == 1:
            return NodeBinding(node_id=node_id, source_key=candidates[0].key, element_id=node_id)
        if len(candidates) > 1:
            candidate_paths = [handle.path for handle in candidates]
            raise ContinuationAmbiguousError(
                f"版本 {version_id} 内续接 ID {node_id!r} 同时出现在多个有权原片: "
                f"{', '.join(candidate_paths)}；登记清单必须用 nodes 显式指定原片",
                version_id=version_id,
                continuation_id=node_id,
            )
        return NodeBinding(node_id=node_id, source_key=None, element_id=None, unresolved=True)

    @staticmethod
    def _build_parent_map(
        version_id: str, facts: Mapping[str, FactBinding], edges: Mapping[str, str]
    ) -> dict[str, list[IncomingRef]]:
        parents: dict[str, list[IncomingRef]] = {}

        def add(target: str, ref: IncomingRef) -> None:
            parents.setdefault(target, []).append(ref)

        for fact_key, fact_binding in facts.items():
            if fact_binding.continued_at:
                head = fact_binding.continued_at
                add(
                    head,
                    IncomingRef(
                        kind="fact",
                        owner=fact_key,
                        edge=(fact_key, head),
                        description=f"事实 {fact_key} 的 continuedAt 指向 {head}",
                    ),
                )
        for source, target in edges.items():
            add(
                target,
                IncomingRef(
                    kind="edge", owner=source, edge=(source, target), description=f"连接边 {source} → {target}"
                ),
            )
        return parents

    def _assert_registration_graph(self, version: Version) -> None:
        for continuation_id, occupants in version.parents.items():
            if len(occupants) > 1:
                raise ContinuationOccupiedError(version.id, continuation_id, occupants)

    # -- validation ---------------------------------------------------------

    def validate(self, version_id: str | Version) -> list[ChainReport]:
        """Walk every fact's finite chain and raise the first graph fault.

        Returns one :class:`ChainReport` per fact when every chain resolves.
        """

        version = self._require_version(version_id.id if isinstance(version_id, Version) else version_id)
        reports: list[ChainReport] = []
        for fact_key in version.facts:
            index = self._chain_index(version.id, fact_key)
            reports.append(
                ChainReport(
                    fact=fact_key,
                    total_length=index.total_length,
                    nodes=tuple(segment.node_id for segment in index.segments),
                    sources=tuple(f"{segment.source.key}:{segment.source.path}" for segment in index.segments),
                )
            )
        # Chain resolution surfaces cycles and missing edges with their edge
        # identity first; the ownership invariant is then checked across the
        # whole registration (续接重占).
        self._assert_registration_graph(version)
        return reports

    def versions_defining_id(self, node_id: str, *, exclude: str | None = None) -> list[str]:
        """List signed versions whose graph mentions a continuation id."""

        result = []
        for version_id, version in self._versions.items():
            if version_id == exclude:
                continue
            if node_id in version.nodes or node_id in version.edges or node_id in version.edges.values():
                result.append(version_id)
        return result

    # -- queries ------------------------------------------------------------

    def length(self, version_id: str | Version, fact_key: str) -> int:
        return self._chain_index(self._vid(version_id), fact_key).total_length

    def text(self, version_id: str | Version, fact_key: str) -> str:
        index = self._chain_index(self._vid(version_id), fact_key)
        parts: list[str] = []
        for segment in index.segments:
            runs = segment.source.parsed.runs
            parts.extend(runs[run_id].text for run_id in segment.run_ids)
        return "".join(parts)

    def window(self, version_id: str | Version, fact_key: str, start: int, end: int) -> WindowResult:
        version_id_text = self._vid(version_id)
        index = self._chain_index(version_id_text, fact_key)
        total = index.total_length
        if not isinstance(start, int) or not isinstance(end, int) or isinstance(start, bool) or isinstance(end, bool):
            raise WindowRangeError(version_id_text, fact_key, int(start), int(end), total)
        if start < 0 or end > total or start > end:
            raise WindowRangeError(version_id_text, fact_key, start, end, total)

        self.window_queries += 1
        pieces: list[Piece] = []
        segment_locations: list[SegmentLocation] = []
        first_segment = bisect_right(index.cumulative, start)
        for segment in index.segments[first_segment:]:
            if segment.start >= end:
                break
            if segment.end <= start:
                continue
            source_location = SourceLocation(
                source_id=segment.source.key,
                path=segment.source.path,
                sha256=segment.source.parsed.sha256,
                format=segment.source.parsed.fmt,
            )
            segment_locations.append(
                SegmentLocation(node_id=segment.node_id, source=source_location, start=segment.start, end=segment.end)
            )
            local_start = max(start, segment.start) - segment.start
            local_end = min(end, segment.end) - segment.start
            run_cursor = 0
            for run_id in segment.run_ids:
                run = segment.source.parsed.runs[run_id]
                run_length = len(run.text)
                run_end_cursor = run_cursor + run_length
                if run_end_cursor <= local_start:
                    run_cursor = run_end_cursor
                    continue
                if run_cursor >= local_end:
                    break
                slice_start = max(local_start, run_cursor) - run_cursor
                slice_end = min(local_end, run_end_cursor) - run_cursor
                piece_text = run.text[slice_start:slice_end]
                byte_start, byte_end = _piece_byte_range(run, segment.source.parsed.raw, slice_start, slice_end)
                pieces.append(
                    Piece(
                        text=piece_text,
                        start=segment.start + run_cursor + slice_start,
                        end=segment.start + run_cursor + slice_end,
                        byte_start=byte_start,
                        byte_end=byte_end,
                        source=source_location,
                        node_id=segment.node_id,
                    )
                )
                run_cursor = run_end_cursor

        return WindowResult(
            version=version_id_text,
            fact=fact_key,
            start=start,
            end=end,
            total_length=total,
            text="".join(piece.text for piece in pieces),
            pieces=tuple(pieces),
            segments=tuple(segment_locations),
        )

    def _vid(self, version: str | Version) -> str:
        return version.id if isinstance(version, Version) else str(version)

    def _chain_index(self, version_id: str, fact_key: str) -> ChainIndex:
        cache_key = (version_id, fact_key)
        cached = self._index_cache.get(cache_key)
        if cached is not None:
            return cached

        self.index_builds += 1
        version = self._require_version(version_id)
        binding = version.facts.get(fact_key)
        if binding is None:
            raise FactNotFoundError(version_id, fact_key, sorted(version.facts))
        if binding.source_key not in version.sources:
            raise MissingOriginalError(
                version_id,
                edge=(fact_key, binding.continued_at),
                target=binding.source_key,
                reason="事实绑定的入口原片不在本版登记中",
                authorized_sources=sorted(version.sources),
            )

        segments: list[Segment] = []
        fact_handle = version.sources[binding.source_key]
        fact_length = sum(len(fact_handle.parsed.runs[run_id].text) for run_id in binding.run_ids)
        segments.append(
            Segment(
                owner=fact_key,
                node_id=fact_key,
                source_key=binding.source_key,
                source=fact_handle,
                run_ids=list(binding.run_ids),
                length=fact_length,
            )
        )

        current_node: str | None = binding.continued_at
        reach_edge: tuple[str, str | None] | None = (fact_key, current_node) if current_node is not None else None
        path: list[str] = []
        seen_positions: dict[str, int] = {}

        while current_node is not None:
            self.chain_hop_visits += 1
            if current_node in seen_positions:
                cycle = path[seen_positions[current_node] :] + [current_node]
                raise ContinuationCycleError(
                    version_id,
                    cycle=cycle,
                    closing_edge=(path[-1] if path else fact_key, current_node),
                    reach_edge=reach_edge,
                )
            seen_positions[current_node] = len(path)
            path.append(current_node)

            node_binding = version.nodes.get(current_node)
            if node_binding is None or node_binding.unresolved or node_binding.source_key is None:
                raise MissingOriginalError(
                    version_id,
                    edge=reach_edge,
                    target=current_node,
                    reason="续接 ID 在本版没有可解析的续接头或有权原片",
                    authorized_sources=sorted(version.sources),
                    other_versions=self.versions_defining_id(current_node, exclude=version_id),
                )

            node_handle = version.sources[node_binding.source_key]
            run_ids = self._node_run_ids(node_handle.parsed, node_binding, version_id, current_node, reach_edge)
            segment_length = sum(len(node_handle.parsed.runs[run_id].text) for run_id in run_ids)
            segments.append(
                Segment(
                    owner=current_node,
                    node_id=current_node,
                    source_key=node_binding.source_key,
                    source=node_handle,
                    run_ids=run_ids,
                    length=segment_length,
                )
            )

            next_node = version.edges.get(current_node)
            if next_node is None:
                if segment_length == 0:
                    raise MissingOriginalError(
                        version_id,
                        edge=(current_node, None),
                        target=current_node,
                        reason="续接头本身没有可见文字，登记清单也未为其登记后继原片",
                        authorized_sources=sorted(version.sources),
                        other_versions=self.versions_defining_id(current_node, exclude=version_id),
                    )
                break
            reach_edge = (current_node, next_node)
            current_node = next_node

        cumulative: list[int] = []
        offset = 0
        for segment in segments:
            segment.start = offset
            segment.end = offset + segment.length
            offset = segment.end
            cumulative.append(offset)

        index = ChainIndex(
            version_id=version_id, fact=fact_key, segments=segments, cumulative=cumulative, total_length=offset
        )
        self._index_cache[cache_key] = index
        return index

    @staticmethod
    def _node_run_ids(
        parsed: ParsedSource,
        node_binding: NodeBinding,
        version_id: str,
        node_id: str,
        reach_edge: tuple[str, str | None] | None,
    ) -> list[int]:
        if node_binding.element_id is not None:
            element_info = parsed.elements.get(node_binding.element_id)
            if element_info is None:
                raise MissingOriginalError(
                    version_id,
                    edge=reach_edge,
                    target=node_id,
                    reason=f"原片 {parsed.path} 中找不到元素 id={node_binding.element_id!r}",
                    path=parsed.path,
                )
            return list(element_info.run_ids)
        return list(range(len(parsed.runs)))


ArchiveConsole = Archive


# ---------------------------------------------------------------------------
# Canonical self-check scenario (the F/G/A/B/K/M fixture from the task brief)
# ---------------------------------------------------------------------------

ENTRY_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<ix:html xmlns:ix="http://www.xbrl.org/2013/inlineXBRL">\n'
    "  <ix:body>\n"
    '    <ix:nonNumeric id="fact-F" name="F" contextRef="c1" continuedAt="A">'
    "甲<em><b>乙</b>丙</em>丁<ix:exclude>隐</ix:exclude>戊"
    "</ix:nonNumeric>\n"
    '    <ix:nonNumeric id="fact-G" name="G" contextRef="c1" continuedAt="B">G</ix:nonNumeric>\n'
    '    <ix:continuation id="A"></ix:continuation>\n'
    '    <ix:continuation id="B"></ix:continuation>\n'
    "  </ix:body>\n"
    "</ix:html>\n"
)

K_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<ix:continuation xmlns:ix="http://www.xbrl.org/2013/inlineXBRL" id="K">己庚辛</ix:continuation>\n'
)

M_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<ix:continuation xmlns:ix="http://www.xbrl.org/2013/inlineXBRL" id="M">己庚辛</ix:continuation>\n'
)

CYCLE_ENTRY_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    "<root>\n"
    '  <ix:nonNumeric name="FC" continuedAt="H">环首</ix:nonNumeric>\n'
    '  <ix:continuation id="H"></ix:continuation>\n'
    '  <ix:continuation id="C1"></ix:continuation>\n'
    '  <ix:continuation id="C2"></ix:continuation>\n'
    "</root>\n"
)

MISSING_ENTRY_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    "<root>\n"
    '  <ix:nonNumeric name="FM" continuedAt="A">缺边</ix:nonNumeric>\n'
    '  <ix:continuation id="A"></ix:continuation>\n'
    "</root>\n"
)


def write_canonical_fixtures(root: str | Path) -> dict[str, Path]:
    """Write the immutable local originals of the F/G/A/B/K/M scenario."""

    root_path = Path(root)
    root_path.mkdir(parents=True, exist_ok=True)
    paths = {
        "entry": root_path / "entry.xml",
        "K": root_path / "K.xml",
        "M": root_path / "M.xml",
        "cycle_entry": root_path / "cycle-entry.xml",
        "missing_entry": root_path / "missing-entry.xml",
    }
    paths["entry"].write_text(ENTRY_XML, encoding="utf-8")
    paths["K"].write_text(K_XML, encoding="utf-8")
    paths["M"].write_text(M_XML, encoding="utf-8")
    paths["cycle_entry"].write_text(CYCLE_ENTRY_XML, encoding="utf-8")
    paths["missing_entry"].write_text(MISSING_ENTRY_XML, encoding="utf-8")
    return paths


def canonical_manifest_v1(paths: Mapping[str, Path]) -> dict[str, Any]:
    return {
        "version": "v1-old",
        "sources": {"entry": str(paths["entry"]), "K": str(paths["K"]), "M": str(paths["M"])},
        "connections": [{"from": "A", "to": "K"}, {"from": "B", "to": "M"}],
    }


def canonical_manifest_v2(paths: Mapping[str, Path]) -> dict[str, Any]:
    return {
        "version": "v2-swap",
        "sources": {"entry": str(paths["entry"]), "K": str(paths["K"]), "M": str(paths["M"])},
        "connections": [{"from": "A", "to": "M"}, {"from": "B", "to": "K"}],
    }


def canonical_partial_slip() -> dict[str, Any]:
    """A correction slip carrying only one of the two swap lines."""

    return {"base": "v1-old", "connections": [{"from": "A", "to": "M"}]}


@dataclass(frozen=True)
class CheckResult:
    label: str
    ok: bool
    detail: str


def _check(checks: list[CheckResult], label: str, condition: bool, detail: str) -> None:
    checks.append(CheckResult(label=label, ok=bool(condition), detail=detail))


def demo_self_check(root: str | Path) -> list[CheckResult]:
    """Run every headline requirement from the brief against local fixtures."""

    paths = write_canonical_fixtures(root)
    checks: list[CheckResult] = []
    archive = Archive()
    archive.register_manifest(canonical_manifest_v1(paths))

    length_f = archive.length("v1-old", "F")
    _check(checks, "旧版 F 全文字符数为 8", length_f == 8, f"length={length_f}")
    full_f = archive.text("v1-old", "F")
    _check(checks, "旧版 F 全文为 甲乙丙丁戊己庚辛", full_f == "甲乙丙丁戊己庚辛", repr(full_f))

    window_old = archive.window("v1-old", "F", 4, 7)
    _check(checks, "旧版 F[4,7) 得 戊己庚", window_old.text == "戊己庚", repr(window_old.text))
    if len(window_old.pieces) == 2:
        first, second = window_old.pieces
        _check(
            checks,
            "窗口首片为入口文件中的 戊（码点 4）",
            first.text == "戊" and first.start == 4 and first.source.path == str(paths["entry"].resolve()),
            f"{first.to_dict()}",
        )
        k_raw = paths["K"].read_bytes()
        expected_k_bytes = k_raw.index("己庚".encode("utf-8"))
        _check(
            checks,
            "窗口后两字来自 K 且字节范围精确",
            second.text == "己庚"
            and second.source.path == str(paths["K"].resolve())
            and second.byte_start == expected_k_bytes
            and k_raw[second.byte_start : second.byte_end] == "己庚".encode("utf-8"),
            f"piece={second.to_dict()} expected_byte={expected_k_bytes}",
        )
    else:
        _check(checks, "窗口拆成入口戊与 K 己庚两片", False, f"pieces={[p.to_dict() for p in window_old.pieces]}")

    g_old = archive.window("v1-old", "G", 1, 4)
    _check(
        checks,
        "旧版 G[1,4) 为 M 的 己庚辛",
        g_old.text == "己庚辛" and g_old.pieces[-1].source.path == str(paths["M"].resolve()),
        repr(g_old.text),
    )

    archive.register_manifest(canonical_manifest_v2(paths))
    window_new = archive.window("v2-swap", "F", 4, 7)
    _check(
        checks,
        "新单两条一起生效后 F 窗文本不变",
        archive.length("v2-swap", "F") == 8 and archive.text("v2-swap", "F") == full_f and window_new.text == "戊己庚",
        f"length={archive.length('v2-swap', 'F')} window={window_new.text!r}",
    )
    moved_piece = window_new.pieces[-1]
    _check(
        checks,
        "新版后两字改指 M 原片与字节范围",
        moved_piece.text == "己庚" and moved_piece.source.path == str(paths["M"].resolve()),
        f"{moved_piece.to_dict()}",
    )
    window_old_again = archive.window("v1-old", "F", 4, 7)
    _check(
        checks,
        "旧签版仍可回查 K",
        window_old_again.pieces[-1].source.path == str(paths["K"].resolve()) and window_old_again.text == "戊己庚",
        f"{window_old_again.pieces[-1].source.path}",
    )
    g_new = archive.window("v2-swap", "G", 1, 4)
    _check(
        checks, "新版 G 改指 K", g_new.pieces[-1].source.path == str(paths["K"].resolve()), g_new.pieces[-1].source.path
    )

    try:
        archive.register_manifest(canonical_partial_slip())
        _check(checks, "只收一条更正的整份单触发续接重占", False, "未抛出 ContinuationOccupiedError")
    except ContinuationOccupiedError as exc:
        _check(
            checks,
            "只收一条更正的整份单触发续接重占",
            exc.continuation_id == "M" and len(exc.occupants) == 2 and "A → M" in str(exc) and "B → M" in str(exc),
            str(exc),
        )
    _check(
        checks,
        "重占更正被拒后旧签版仍可用且仍指 K",
        archive.window("v1-old", "F", 4, 7).pieces[-1].source.path == str(paths["K"].resolve()),
        "v1-old still queryable",
    )

    cycle_manifest = {
        "version": "v-cycle",
        "sources": {"entry": str(paths["cycle_entry"])},
        "connections": [{"from": "H", "to": "C1"}, {"from": "C1", "to": "C2"}, {"from": "C2", "to": "C1"}],
    }
    archive.register_manifest(cycle_manifest)
    try:
        archive.window("v-cycle", "FC", 0, 10)
        _check(checks, "续接成环指认闭合原边", False, "未抛出 ContinuationCycleError")
    except ContinuationCycleError as exc:
        _check(
            checks,
            "续接成环指认闭合原边 C2 → C1",
            exc.cycle == ["C1", "C2", "C1"] and exc.closing_edge == ("C2", "C1"),
            str(exc),
        )

    missing_manifest = {
        "version": "v-missing",
        "sources": {"entry": str(paths["missing_entry"])},
        "connections": [{"from": "A", "to": "GHOST"}],
    }
    archive.register_manifest(missing_manifest)
    try:
        archive.window("v-missing", "FM", 0, 10)
        _check(checks, "找不到有权原片时指认所欠原边 A → GHOST", False, "未抛出 MissingOriginalError")
    except MissingOriginalError as exc:
        _check(
            checks,
            "找不到有权原片时指认所欠原边 A → GHOST",
            exc.edge == ("A", "GHOST") and exc.target == "GHOST",
            str(exc),
        )

    parse_count_entry = archive.library.parse_count_by_path.get(str(paths["entry"].resolve()), 0)
    _check(checks, "入口原片在两版中只完整解析一次", parse_count_entry == 1, f"parse_count={parse_count_entry}")
    _check(
        checks,
        "K/M 虽文本相同但身份不同、解析各自一次",
        archive.library.parse_count_by_path.get(str(paths["K"].resolve())) == 1
        and archive.library.parse_count_by_path.get(str(paths["M"].resolve())) == 1
        and archive.library.get(paths["K"]) is not archive.library.get(paths["M"]),
        f"counts={archive.library.parse_count_by_path}",
    )
    return checks


def run_demo(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    work_dir: Path | None = None
    if "--dir" in args:
        index = args.index("--dir")
        if index + 1 >= len(args):
            print("用法: python -m xbrl.archive demo [--dir DIR]", file=sys.stderr)
            return 2
        work_dir = Path(args[index + 1])
    temporary_dir: tempfile.TemporaryDirectory[str] | None = None
    if work_dir is None:
        temporary_dir = tempfile.TemporaryDirectory(prefix="xbrl-archive-demo-")
        work_dir = Path(temporary_dir.name)
    try:
        checks = demo_self_check(work_dir)
    finally:
        if temporary_dir is not None:
            temporary_dir.cleanup()
    passed = sum(1 for check in checks if check.ok)
    for check in checks:
        marker = "PASS" if check.ok else "FAIL"
        print(f"[{marker}] {check.label} — {check.detail}")
    print(f"DEMO RESULT: {passed}/{len(checks)} checks passed")
    return 0 if passed == len(checks) else 1


def _cli_query(argv: Sequence[str]) -> int:
    if len(argv) < 3:
        print("用法: python -m xbrl.archive query <manifest.json> <version> <fact> [start] [end]", file=sys.stderr)
        return 2
    manifest_path = Path(argv[0])
    version_id = argv[1]
    fact_key = argv[2]
    start = int(argv[3]) if len(argv) > 3 else 0
    end = int(argv[4]) if len(argv) > 4 else None
    archive = Archive()
    archive.register_manifest(manifest_path)
    total = archive.length(version_id, fact_key)
    if end is None:
        result = archive.window(version_id, fact_key, start, total)
    else:
        result = archive.window(version_id, fact_key, start, end)
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in {"-h", "--help", "help"}:
        print(__doc__)
        print("子命令:")
        print("  demo [--dir DIR]                 运行 F/G/A/B/K/M 全场景自检")
        print("  query <manifest.json> <ver> <F> [start] [end]  查询字符窗并输出 JSON")
        return 0
    command = args[0]
    if command == "demo":
        return run_demo(args[1:])
    if command == "query":
        try:
            return _cli_query(args[1:])
        except ArchiveError as exc:
            print(json.dumps({"error": type(exc).__name__, "message": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 1
    print(f"未知子命令: {command}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
