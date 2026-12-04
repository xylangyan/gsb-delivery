"""Route-aware line provenance for approved revision graphs.

The module answers a deliberately narrower question than ``unified_diff``:
given a target version, a set of approved edges, and one or more target
lines, which earlier *occurrences* can those lines have come from along a
single complete route through the graph?

An occurrence is identified by ``(version, index)``.  It is created only
when a new version contains a line that the frozen pure-Python
``PatienceSequenceMatcher`` did not place in a matching block.  Matched
lines inherit the occurrence of the line they matched.  Identical text is
never merged: two occurrences with the same text remain two records.

The implementation keeps the matching blocks of every edge.  A later query
over a route reuses those cached blocks; it does not re-diff the whole
book.  Route origin maps are kept as spans, so a long equal block is not
expanded into one entry per source line.

The module is intentionally read-only with respect to history.  Nothing in
a ``ProvenanceGraph`` mutates version text or an already assigned
occurrence.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
from typing import (
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
)

from ._patiencediff_py import PatienceSequenceMatcher_py

__all__ = [
    "AmbiguousSourceError",
    "Block",
    "GraphCycleError",
    "LineOrigin",
    "Origin",
    "OriginRecord",
    "OriginSpan",
    "PointFinding",
    "ProvenanceGraph",
    "ProvenanceQuery",
    "RangeAccount",
    "RangePiece",
    "RangeResult",
    "Route",
    "RouteEvidence",
    "RouteFragment",
    "TextCollision",
    "Ticket",
    "TicketFeasibility",
    "UnknownVersionError",
    "find_roots",
    "lookup_roots",
]


class ProvenanceError(Exception):
    """Base class for provenance errors."""


class UnknownVersionError(ProvenanceError, KeyError):
    """A version id is not present in the graph."""


class GraphCycleError(ProvenanceError, ValueError):
    """The approved edge graph is not acyclic."""


class AmbiguousSourceError(ProvenanceError, ValueError):
    """The caller did not identify a source and more than one is possible."""


class RouteNotFoundError(ProvenanceError, ValueError):
    """No complete approved route satisfies the request."""


@dataclass(frozen=True, order=True)
class OriginRecord:
    """Identity of one actual occurrence of a line.

    ``index`` is zero based within ``version``.  Equality is identity, not
    text equality: two records with equal text are still different.
    """

    version: str
    index: int

    def as_tuple(self) -> Tuple[str, int]:
        return (self.version, self.index)

    def to_dict(self) -> Dict[str, object]:
        return {"version": self.version, "index": self.index}


@dataclass(frozen=True)
class Origin:
    """An occurrence together with the text stored at that occurrence."""

    record: OriginRecord
    text: str

    @property
    def version(self) -> str:
        return self.record.version

    @property
    def index(self) -> int:
        return self.record.index

    def to_dict(self) -> Dict[str, object]:
        return {
            "version": self.record.version,
            "index": self.record.index,
            "line": self.record.index + 1,
            "text": self.text,
        }


@dataclass(frozen=True)
class OriginSpan:
    """A run of target lines mapped one-for-one to a run of origin lines."""

    target_start: int
    length: int
    origin_version: str
    origin_start: int

    def __post_init__(self) -> None:
        if self.length < 0:
            raise ValueError("a span length cannot be negative")

    @property
    def target_end(self) -> int:
        return self.target_start + self.length

    @property
    def origin_end(self) -> int:
        return self.origin_start + self.length

    def origin_at(self, target_index: int) -> OriginRecord:
        offset = target_index - self.target_start
        if offset < 0 or offset >= self.length:
            raise IndexError("target index is outside this span")
        return OriginRecord(self.origin_version, self.origin_start + offset)

    def slice(self, start: int, end: int) -> "OriginSpan":
        """Return the part of this span covering target ``[start, end)``."""
        new_start = max(start, self.target_start)
        new_end = min(end, self.target_end)
        if new_start >= new_end:
            raise ValueError("empty span slice")
        offset = new_start - self.target_start
        return OriginSpan(
            new_start,
            new_end - new_start,
            self.origin_version,
            self.origin_start + offset,
        )

    def to_dict(self) -> Dict[str, object]:
        return {
            "target_start": self.target_start,
            "target_end": self.target_end,
            "target_first_line": self.target_start + 1,
            "target_last_line": self.target_end,
            "origin_version": self.origin_version,
            "origin_start": self.origin_start,
            "origin_end": self.origin_end,
            "origin_first_line": self.origin_start + 1,
            "origin_last_line": self.origin_end,
        }


Block = Tuple[int, int, int]


@dataclass(frozen=True)
class Route:
    """A complete approved route from a source to a target."""

    versions: Tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.versions:
            raise ValueError("a route needs at least one version")

    @property
    def source(self) -> str:
        return self.versions[0]

    @property
    def target(self) -> str:
        return self.versions[-1]

    @property
    def edges(self) -> Tuple[Tuple[str, str], ...]:
        return tuple(zip(self.versions, self.versions[1:]))

    def contains(self, versions: Sequence[str]) -> bool:
        """Return whether ``versions`` occurs here in order."""
        wanted = tuple(versions)
        if not wanted:
            return True
        at = 0
        for version in self.versions:
            if version == wanted[at]:
                at += 1
                if at == len(wanted):
                    return True
        return False

    def to_dict(self) -> Dict[str, object]:
        return {
            "versions": list(self.versions),
            "edges": [list(edge) for edge in self.edges],
            "source": self.source,
            "target": self.target,
        }


@dataclass(frozen=True)
class RouteFragment:
    """The retained part of an actually received route.

    ``versions`` is a subsequence that every matching complete route must
    contain in order.  ``edges`` optionally names actual hops.  ``origins``
    optionally requires that the route still carries those occurrence
    records somewhere.  This models acceptance records that kept only a
    few version numbers and source numbers.
    """

    versions: Tuple[str, ...] = ()
    edges: Tuple[Tuple[str, str], ...] = ()
    origins: Tuple[OriginRecord, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "versions", tuple(self.versions))
        object.__setattr__(
            self, "edges", tuple(tuple(edge) for edge in self.edges)
        )
        origins = tuple(
            origin
            if isinstance(origin, OriginRecord)
            else OriginRecord(origin[0], origin[1])
            for origin in self.origins
        )
        object.__setattr__(self, "origins", origins)

    @property
    def version_ids(self) -> Tuple[str, ...]:
        return self.versions

    def to_dict(self) -> Dict[str, object]:
        return {
            "versions": list(self.versions),
            "edges": [list(edge) for edge in self.edges],
            "origins": [
                {
                    "version": origin.version,
                    "index": origin.index,
                    "line": origin.index + 1,
                }
                for origin in self.origins
            ],
        }


@dataclass(frozen=True, order=True)
class Ticket:
    """A pinned claim that one target line came from one occurrence."""

    line: int
    origin: OriginRecord

    def __post_init__(self) -> None:
        if isinstance(self.origin, tuple) and not isinstance(
            self.origin, OriginRecord
        ):
            object.__setattr__(self, "origin", OriginRecord(*self.origin))

    @classmethod
    def from_source(
        cls, line: int, version: str, index: int
    ) -> "Ticket":
        return cls(line, OriginRecord(version, index))

    def to_dict(self) -> Dict[str, object]:
        return {
            "line": self.line + 1,
            "origin": self.origin.to_dict(),
        }


@dataclass(frozen=True)
class LineOrigin:
    """The origin of one queried target line under one complete route."""

    line: int
    origin: Origin
    status: str

    @property
    def record(self) -> OriginRecord:
        return self.origin.record

    @property
    def text(self) -> str:
        return self.origin.text

    def to_dict(self) -> Dict[str, object]:
        return {
            "line": self.line + 1,
            "origin": self.origin.to_dict(),
            "status": self.status,
        }


@dataclass(frozen=True)
class RouteEvidence:
    """A complete route and the origins it assigns to requested lines."""

    route: Route
    points: Tuple[LineOrigin, ...]

    def origin_for(self, line: int) -> Origin:
        for point in self.points:
            if point.line == line:
                return point.origin
        raise KeyError(f"line {line} was not part of this evidence")

    def to_dict(self) -> Dict[str, object]:
        return {
            "route": self.route.to_dict(),
            "points": [point.to_dict() for point in self.points],
        }


@dataclass(frozen=True)
class PointFinding:
    """The answer for one target line.

    ``determined`` is true only when every complete feasible route assigns
    the same occurrence.  For a pending point, ``evidence`` contains two
    complete legal routes that assign different occurrences; the records
    from those routes must not be mixed line by line.
    """

    line: int
    origins: Tuple[Origin, ...]
    determined: bool
    evidence: Tuple[RouteEvidence, ...]

    @property
    def status(self) -> str:
        return "determined" if self.determined else "pending"

    def to_dict(self) -> Dict[str, object]:
        return {
            "line": self.line + 1,
            "status": self.status,
            "origins": [origin.to_dict() for origin in self.origins],
            "evidence": [item.to_dict() for item in self.evidence],
        }


@dataclass(frozen=True)
class TicketFeasibility:
    """Routes that remain possible for one ticket by itself."""

    ticket: Ticket
    evidence: Tuple[RouteEvidence, ...]

    def to_dict(self) -> Dict[str, object]:
        ticket = self.ticket.to_dict()
        return {
            "ticket": ticket,
            "feasible": bool(self.evidence),
            "evidence": [item.to_dict() for item in self.evidence],
        }


@dataclass(frozen=True)
class ProvenanceQuery:
    """Result of a route-consistent provenance query."""

    sources: Tuple[str, ...]
    target: str
    lines: Tuple[int, ...]
    status: str
    findings: Tuple[PointFinding, ...]
    evidence: Tuple[RouteEvidence, ...]
    ticket_feasibility: Tuple[TicketFeasibility, ...] = ()

    @property
    def source(self) -> str:
        if len(self.sources) == 1:
            return self.sources[0]
        raise AmbiguousSourceError(
            "several sources reach the target; use sources"
        )

    def finding_for(self, line: int) -> PointFinding:
        for finding in self.findings:
            if finding.line == line:
                return finding
        raise KeyError(f"line {line} was not queried")

    @property
    def determined(self) -> bool:
        return self.status == "determined"

    def to_dict(self) -> Dict[str, object]:
        payload: Dict[str, object] = {
            "sources": list(self.sources),
            "target": self.target,
            "lines": [line + 1 for line in self.lines],
            "status": self.status,
            "findings": [finding.to_dict() for finding in self.findings],
            "evidence": [item.to_dict() for item in self.evidence],
            "ticket_feasibility": [
                item.to_dict() for item in self.ticket_feasibility
            ],
        }
        if len(self.sources) == 1:
            payload["source"] = self.sources[0]
        return payload


@dataclass(frozen=True)
class RangePiece:
    """A contiguous target range and its contiguous origin range."""

    target_start: int
    target_end: int
    origin_version: str
    origin_start: int
    origin_end: int

    def __post_init__(self) -> None:
        if self.target_end <= self.target_start:
            raise ValueError("a range piece must be non-empty")
        if self.origin_end - self.origin_start != (
            self.target_end - self.target_start
        ):
            raise ValueError("origin and target ranges must have equal length")

    @property
    def length(self) -> int:
        return self.target_end - self.target_start

    def is_source_from(self, source: str) -> bool:
        """Whether this piece is an occurrence in the route's source."""
        return self.origin_version == source

    def to_dict(self) -> Dict[str, object]:
        return {
            "target_start": self.target_start,
            "target_end": self.target_end,
            "target_first_line": self.target_start + 1,
            "target_last_line": self.target_end,
            "origin_version": self.origin_version,
            "origin_start": self.origin_start,
            "origin_end": self.origin_end,
            "origin_first_line": self.origin_start + 1,
            "origin_last_line": self.origin_end,
        }


@dataclass(frozen=True)
class TextCollision:
    """Equal text that belongs to two or more distinct occurrence records."""

    text: str
    records: Tuple[OriginRecord, ...]
    target_lines: Tuple[int, ...]

    def to_dict(self) -> Dict[str, object]:
        return {
            "text": self.text,
            "records": [record.to_dict() for record in self.records],
            "target_lines": list(self.target_lines),
        }


@dataclass(frozen=True)
class RangeAccount:
    """One route-consistent account for a target line range.

    ``routes`` contains the complete legal routes that produce exactly this
    account.  ``pieces`` are coalesced spans, not one entry per line.
    ``collisions`` lists equal values that were nevertheless registered as
    separate occurrences.
    """

    sources: Tuple[str, ...]
    target: str
    routes: Tuple[Route, ...]
    pieces: Tuple[RangePiece, ...]
    collisions: Tuple[TextCollision, ...] = ()

    @property
    def route(self) -> Route:
        return self.routes[0]

    @property
    def source(self) -> str:
        return self.routes[0].source

    def to_dict(self) -> Dict[str, object]:
        source = self.source
        return {
            "source": source,
            "sources": list(self.sources),
            "target": self.target,
            "routes": [route.to_dict() for route in self.routes],
            "pieces": [_piece_dict(piece, source) for piece in self.pieces],
            "collisions": [
                collision.to_dict() for collision in self.collisions
            ],
        }


@dataclass(frozen=True)
class RangeResult:
    """All remaining route-consistent range accounts."""

    sources: Tuple[str, ...]
    target: str
    start: int
    end: int
    accounts: Tuple[RangeAccount, ...]

    @property
    def source(self) -> str:
        if len(self.sources) == 1:
            return self.sources[0]
        raise AmbiguousSourceError(
            "several sources reach the target; use sources"
        )

    @property
    def status(self) -> str:
        return "determined" if len(self.accounts) == 1 else "pending"

    def to_dict(self) -> Dict[str, object]:
        payload: Dict[str, object] = {
            "sources": list(self.sources),
            "target": self.target,
            "start": self.start,
            "end": self.end,
            "status": self.status,
            "accounts": [account.to_dict() for account in self.accounts],
        }
        if len(self.sources) == 1:
            payload["source"] = self.sources[0]
        return payload


def _piece_dict(
    piece: RangePiece, sources: Sequence[str]
) -> Dict[str, object]:
    data = piece.to_dict()
    data["status"] = (
        "source" if piece.origin_version in sources else "registered"
    )
    return data


class ProvenanceGraph:
    """A DAG of full versions plus approved old-to-new edges.

    Version text is copied into immutable tuples on construction.  Edges
    are never reordered into history: they describe the approved receiving
    graph only.  Matching blocks for each edge are computed once, with the
    frozen pure-Python matcher, and then reused.
    """

    def __init__(
        self,
        versions: Mapping[str, Sequence[str]],
        edges: Optional[
            Union[
                Iterable[Tuple[str, str]],
                Mapping[str, Iterable[str]],
            ]
        ] = None,
        *,
        matcher: object = PatienceSequenceMatcher_py,
        max_routes: int = 100000,
    ) -> None:
        """Build a read-only graph from full versions and approved edges."""
        self._versions: Dict[str, Tuple[str, ...]] = {}
        for version_id, lines in versions.items():
            if isinstance(lines, str):
                raise TypeError(
                    "version lines must be a sequence of lines, not a string"
                )
            self._versions[version_id] = tuple(lines)

        self._matcher = matcher
        self._max_routes = max_routes
        self._out: Dict[str, List[str]] = {
            version: [] for version in self._versions
        }
        self._in: Dict[str, List[str]] = {
            version: [] for version in self._versions
        }
        if edges is None:
            edge_items: Iterable[Tuple[str, str]] = ()
        elif isinstance(edges, Mapping):
            edge_items = [
                (parent, child)
                for child, parents in edges.items()
                for parent in parents
            ]
        else:
            edge_items = list(edges)
        seen_edges: Set[Tuple[str, str]] = set()
        for old, new in edge_items:
            self._check_version(old)
            self._check_version(new)
            if old == new:
                raise GraphCycleError(f"self edge on version {old!r}")
            if (old, new) in seen_edges:
                continue
            seen_edges.add((old, new))
            self._out[old].append(new)
            self._in[new].append(old)
        _check_acyclic(self._versions, self._out)
        self._blocks: Dict[Tuple[str, str], Tuple[Block, ...]] = {}
        self._block_starts: Dict[Tuple[str, str], Tuple[int, ...]] = {}
        self._paths: Dict[Tuple[str, str], Tuple[Route, ...]] = {}
        self._route_spans: Dict[Tuple[str, ...], Tuple[OriginSpan, ...]] = {}
        self._route_span_starts: Dict[Tuple[str, ...], Tuple[int, ...]] = {}
        self._version_texts: Dict[str, Dict[str, Tuple[int, ...]]] = {}
        self._duplicate_record_index: Dict[
            str, Dict[str, Tuple[OriginRecord, ...]]
        ] = {}

    # ------------------------------------------------------------------
    # Basic graph access
    # ------------------------------------------------------------------
    @property
    def version_ids(self) -> Tuple[str, ...]:
        return tuple(self._versions)

    def lines(self, version: str) -> Tuple[str, ...]:
        self._check_version(version)
        return self._versions[version]

    def parents(self, version: str) -> Tuple[str, ...]:
        self._check_version(version)
        return tuple(self._in[version])

    def children(self, version: str) -> Tuple[str, ...]:
        self._check_version(version)
        return tuple(self._out[version])

    def edges(self) -> Tuple[Tuple[str, str], ...]:
        result = []
        for old in self._versions:
            for new in self._out[old]:
                result.append((old, new))
        return tuple(result)

    @property
    def sources(self) -> Tuple[str, ...]:
        return tuple(
            version for version in self._versions if not self._in[version]
        )

    def _check_version(self, version: str) -> None:
        if version not in self._versions:
            raise UnknownVersionError(version)

    def _resolve_sources(
        self,
        target: str,
        source: Optional[str],
        sources: Optional[Sequence[str]],
    ) -> Tuple[str, ...]:
        """Return feasible source versions in version insertion order."""
        ancestors = self.ancestors(target)
        if source is not None and sources is not None:
            raise ValueError("pass either source or sources, not both")
        if source is not None:
            self._check_version(source)
            if source not in self._versions:
                raise UnknownVersionError(source)
            return (source,) if source in ancestors else ()
        if sources is not None:
            wanted = tuple(sources)
            for item in wanted:
                self._check_version(item)
            return tuple(
                version
                for version in self._versions
                if version in wanted and version in ancestors
            )
        return tuple(
            version
            for version in self._versions
            if version in ancestors and not self._in[version]
        )

    def _default_source(self, target: str) -> str:
        sources = self._resolve_sources(target, None, None)
        if len(sources) == 1:
            return sources[0]
        if not sources:
            raise RouteNotFoundError(f"no source reaches {target!r}")
        raise AmbiguousSourceError(
            "several sources reach the target; specify one of: "
            + ", ".join(sources)
        )

    def ancestors(self, version: str) -> Tuple[str, ...]:
        self._check_version(version)
        seen: Set[str] = set()
        stack = [version]
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            stack.extend(self._in[current])
        return tuple(seen)

    def descendants(self, version: str) -> Tuple[str, ...]:
        self._check_version(version)
        seen: Set[str] = set()
        stack = [version]
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            stack.extend(self._out[current])
        return tuple(seen)

    # ------------------------------------------------------------------
    # Edge matching, cached
    # ------------------------------------------------------------------
    def edge_blocks(self, old: str, new: str) -> Tuple[Block, ...]:
        """Return the actual non-empty matching blocks for one edge.

        The blocks come from the frozen pure-Python matcher and are cached
        per edge.  They are the only place that new-occurrence registration
        is decided.
        """
        self._check_version(old)
        self._check_version(new)
        if new not in self._out[old]:
            raise ValueError(f"{old!r} -> {new!r} is not an approved edge")
        key = (old, new)
        if key not in self._blocks:
            blocks = _matching_blocks(
                self._matcher, self._versions[old], self._versions[new]
            )
            self._blocks[key] = blocks
            self._block_starts[key] = tuple(block[1] for block in blocks)
        return self._blocks[key]

    def matching_blocks(self, old: str, new: str) -> Tuple[Block, ...]:
        """Alias for :meth:`edge_blocks`."""
        return self.edge_blocks(old, new)

    def verify_edge(self, old: str, new: str) -> bool:
        """Verify a cached edge against a fresh original-matcher run."""
        self._check_version(old)
        self._check_version(new)
        fresh = _matching_blocks(
            self._matcher, self._versions[old], self._versions[new]
        )
        cached = self.edge_blocks(old, new)
        if fresh != cached:
            raise AssertionError(
                f"matching blocks changed for edge {old!r} -> {new!r}"
            )
        return True

    def verify_all_edges(self) -> bool:
        for old, new in self.edges():
            self.verify_edge(old, new)
        return True

    def edge_origin(self, old: str, new: str, new_index: int) -> OriginRecord:
        """Return the immediate origin a new line keeps or gets.

        A matched line returns the occurrence in ``old`` that it matched.
        An unmatched line returns a fresh record in ``new``.  To resolve
        further back, use :meth:`origin_at` with a complete route.
        """
        self._check_version(new)
        if not 0 <= new_index < len(self._versions[new]):
            raise IndexError("new-version line index out of range")
        parent_index = self.edge_parent_line(old, new, new_index)
        if parent_index is None:
            return OriginRecord(new, new_index)
        return OriginRecord(old, parent_index)

    def new_occurrences(self, old: str, new: str) -> Tuple[OriginRecord, ...]:
        """Return the fresh records registered on one edge.

        These are exactly the new-version lines outside the actual
        matching blocks.  The list is not expanded further; long equal
        blocks contribute nothing here.
        """
        blocks = self.edge_blocks(old, new)
        new_length = len(self._versions[new])
        result: List[OriginRecord] = []
        previous_b = 0
        for _start_a, start_b, size in blocks:
            result.extend(
                OriginRecord(new, index)
                for index in range(previous_b, start_b)
            )
            previous_b = start_b + size
        result.extend(
            OriginRecord(new, index)
            for index in range(previous_b, new_length)
        )
        return tuple(result)

    def edge_parent_line(
        self, old: str, new: str, new_index: int
    ) -> Optional[int]:
        """Return the matched old index for one new line, or ``None``."""
        self._check_version(new)
        if not 0 <= new_index < len(self._versions[new]):
            raise IndexError("new-version line index out of range")
        blocks = self.edge_blocks(old, new)
        starts = self._block_starts[(old, new)]
        at = bisect_right(starts, new_index) - 1
        if at < 0:
            return None
        block = blocks[at]
        start_a, start_b, size = block
        if start_b <= new_index < start_b + size:
            return start_a + (new_index - start_b)
        return None

    # ------------------------------------------------------------------
    # Route enumeration
    # ------------------------------------------------------------------
    def routes(
        self,
        target: str,
        source: Optional[str] = None,
        fragment: Optional[RouteFragment] = None,
    ) -> Tuple[Route, ...]:
        """Enumerate complete approved routes from source to target."""
        self._check_version(target)
        if source is None:
            source = self._default_source(target)
        self._check_version(source)
        if source not in self.ancestors(target):
            return ()
        cached = self._paths.get((source, target))
        if cached is None:
            paths = []
            stack: List[Tuple[str, Tuple[str, ...]]] = [(source, (source,))]
            while stack:
                current, path = stack.pop()
                if current == target:
                    paths.append(Route(path))
                    if len(paths) > self._max_routes:
                        raise ProvenanceError(
                            "too many routes; narrow the graph or source"
                        )
                    continue
                # Reverse push keeps the graph's insertion order in the
                # yielded routes.
                for child in reversed(self._out[current]):
                    stack.append((child, path + (child,)))
            cached = tuple(paths)
            self._paths[(source, target)] = cached
        if fragment is None:
            return cached
        return tuple(
            route for route in cached if self._fits_fragment(route, fragment)
        )

    def _fits_fragment(self, route: Route, fragment: RouteFragment) -> bool:
        if fragment.versions and not route.contains(fragment.versions):
            return False
        if fragment.edges:
            edges = list(route.edges)
            at = 0
            for edge in fragment.edges:
                try:
                    at = edges.index(edge, at) + 1
                except ValueError:
                    return False
        for origin in fragment.origins:
            if not self._route_contains_origin(route, origin):
                return False
        return True

    # ------------------------------------------------------------------
    # Route origin spans
    # ------------------------------------------------------------------
    def route_spans(self, route: Route) -> Tuple[OriginSpan, ...]:
        """Return coalesced target-to-origin spans for a complete route."""
        key = route.versions
        cached = self._route_spans.get(key)
        if cached is not None:
            return cached
        source = route.source
        self._check_version(source)
        # Reuse the longest already-computed prefix of this route.  Many
        # queries share an initial path; only the new suffix is transformed.
        prefix_length = 0
        for length in range(len(route.versions), 0, -1):
            prefix = route.versions[:length]
            if prefix in self._route_spans:
                prefix_length = length
                break
        if prefix_length:
            spans = self._route_spans[route.versions[:prefix_length]]
        else:
            source_length = len(self._versions[source])
            spans = (
                (OriginSpan(0, source_length, source, 0),)
                if source_length
                else ()
            )
            prefix_length = 1
        for old, new in zip(
            route.versions[prefix_length - 1 : -1],
            route.versions[prefix_length:],
        ):
            spans = self._transform_spans(spans, old, new)
        self._route_spans[key] = spans
        self._route_span_starts[key] = tuple(
            span.target_start for span in spans
        )
        return spans

    def _transform_spans(
        self, parent_spans: Tuple[OriginSpan, ...], old: str, new: str
    ) -> Tuple[OriginSpan, ...]:
        blocks = self.edge_blocks(old, new)
        new_length = len(self._versions[new])
        result: List[OriginSpan] = []
        previous_b = 0
        for start_a, start_b, size in blocks:
            if start_b > previous_b:
                result.append(
                    OriginSpan(
                        previous_b,
                        start_b - previous_b,
                        new,
                        previous_b,
                    )
                )
            matched = self._slice_spans(
                parent_spans, start_a, start_a + size
            )
            for span in matched:
                result.append(
                    OriginSpan(
                        start_b + (span.target_start - start_a),
                        span.length,
                        span.origin_version,
                        span.origin_start,
                    )
                )
            previous_b = start_b + size
        if previous_b < new_length:
            result.append(
                OriginSpan(
                    previous_b,
                    new_length - previous_b,
                    new,
                    previous_b,
                )
            )
        return _coalesce_spans(result)

    def _slice_spans(
        self, spans: Tuple[OriginSpan, ...], start: int, end: int
    ) -> List[OriginSpan]:
        """Slice a set of spans covering parent ``[start, end)``."""
        if start >= end:
            return []
        result = []
        starts = tuple(span.target_start for span in spans)
        at = bisect_right(starts, start) - 1
        if at < 0:
            at = 0
        while at < len(spans) and spans[at].target_start < end:
            span = spans[at]
            slice_start = max(start, span.target_start)
            slice_end = min(end, span.target_end)
            if slice_start < slice_end:
                result.append(span.slice(slice_start, slice_end))
            at += 1
        return result

    def _route_span_for(self, route: Route, line: int) -> OriginSpan:
        if not 0 <= line < len(self._versions[route.target]):
            raise IndexError("target line index out of range")
        spans = self.route_spans(route)
        starts = self._route_span_starts[route.versions]
        at = bisect_right(starts, line) - 1
        if at < 0 or not (
            spans[at].target_start <= line < spans[at].target_end
        ):
            raise IndexError("no origin span covers the requested line")
        return spans[at]

    def _route_contains_origin(
        self, route: Route, origin: OriginRecord
    ) -> bool:
        if origin.version not in route.versions:
            return False
        for span in self.route_spans(route):
            if (
                span.origin_version == origin.version
                and span.origin_start <= origin.index < span.origin_end
            ):
                return True
        return False

    def origin_at(self, route: Route, line: int) -> Origin:
        """Resolve one target line on one complete route."""
        span = self._route_span_for(route, line)
        record = span.origin_at(line)
        return self._origin(record)

    def _origin(self, record: OriginRecord) -> Origin:
        self._check_version(record.version)
        if not 0 <= record.index < len(self._versions[record.version]):
            raise IndexError(
                f"origin {record.version}:{record.index} is out of range"
            )
        return Origin(record, self._versions[record.version][record.index])

    # ------------------------------------------------------------------
    # Point query
    # ------------------------------------------------------------------
    def query(
        self,
        target: str,
        lines: Sequence[int],
        source: Optional[str] = None,
        fragment: Optional[RouteFragment] = None,
        tickets: Sequence[
            Union[Ticket, Tuple[int, OriginRecord], Tuple[int, str, int]]
        ] = (),
        sources: Optional[Sequence[str]] = None,
    ) -> ProvenanceQuery:
        """Answer provenance for named lines using whole-route explanations.

        Every candidate explanation is one complete route.  Origins from
        different routes are never combined line by line.  When no single
        route satisfies all tickets, ``ticket_feasibility`` records the
        routes each ticket can still use by itself.
        """
        self._check_version(target)
        feasible_sources = self._resolve_sources(target, source, sources)
        if not feasible_sources:
            return ProvenanceQuery(
                sources=(),
                target=target,
                lines=tuple(int(line) for line in lines),
                status="no_route",
                findings=(),
                evidence=(),
            )
        query_lines = tuple(int(line) for line in lines)
        for line in query_lines:
            if not 0 <= line < len(self._versions[target]):
                raise IndexError("target line index out of range")
        normalized_tickets = tuple(
            _normalize_ticket(ticket) for ticket in tickets
        )
        ticket_lines = [ticket.line for ticket in normalized_tickets]
        for ticket in normalized_tickets:
            if not 0 <= ticket.line < len(self._versions[target]):
                raise IndexError("ticket target line index out of range")
        query_lines = tuple(sorted(set(query_lines) | set(ticket_lines)))
        routes = tuple(
            route
            for item in feasible_sources
            for route in self.routes(target, item, fragment)
        )
        if not routes:
            return ProvenanceQuery(
                sources=feasible_sources,
                target=target,
                lines=query_lines,
                status="no_route",
                findings=tuple(
                    PointFinding(line, (), False, ()) for line in query_lines
                ),
                evidence=(),
            )

        route_evidence = tuple(
            self._evidence(route, query_lines) for route in routes
        )
        if normalized_tickets:
            feasible = [
                item
                for item in route_evidence
                if all(
                    item.origin_for(ticket.line).record == ticket.origin
                    for ticket in normalized_tickets
                )
            ]
            if not feasible:
                feasibility = []
                for ticket in normalized_tickets:
                    solo = tuple(
                        item
                        for item in route_evidence
                        if item.origin_for(ticket.line).record == ticket.origin
                    )
                    feasibility.append(
                        TicketFeasibility(ticket, solo)
                    )
                status = (
                    "no_common_route"
                    if any(item.evidence for item in feasibility)
                    else "incompatible_ticket"
                )
                return ProvenanceQuery(
                    sources=feasible_sources,
                    target=target,
                    lines=query_lines,
                    status=status,
                    findings=tuple(
                        self._finding(line, route_evidence)
                        for line in query_lines
                    ),
                    evidence=(),
                    ticket_feasibility=tuple(feasibility),
                )
        else:
            feasible = list(route_evidence)

        findings = tuple(
            self._finding(line, tuple(feasible)) for line in query_lines
        )
        status = (
            "determined"
            if all(finding.determined for finding in findings)
            else "pending"
        )
        return ProvenanceQuery(
            sources=feasible_sources,
            target=target,
            lines=query_lines,
            status=status,
            findings=findings,
            evidence=tuple(feasible),
        )

    def find_origin(
        self,
        target: str,
        line: int,
        source: Optional[str] = None,
        fragment: Optional[RouteFragment] = None,
        sources: Optional[Sequence[str]] = None,
    ) -> ProvenanceQuery:
        """Convenience wrapper for one target line."""
        return self.query(target, [line], source, fragment, sources=sources)

    def _evidence(
        self, route: Route, lines: Sequence[int]
    ) -> RouteEvidence:
        points = []
        for line in lines:
            origin = self.origin_at(route, line)
            if origin.version == route.source:
                status = "source"
            else:
                status = "registered"
            points.append(LineOrigin(line, origin, status))
        return RouteEvidence(route, tuple(points))

    def _finding(
        self, line: int, evidence: Sequence[RouteEvidence]
    ) -> PointFinding:
        origins = _dedupe_origins(
            item.origin_for(line) for item in evidence
        )
        determined = len(origins) == 1
        if not evidence:
            return PointFinding(line, (), False, ())
        if determined:
            return PointFinding(line, origins, True, (evidence[0],))
        # Pick two complete routes that actually disagree on this point.
        different = []
        first = evidence[0]
        different.append(first)
        first_record = first.origin_for(line).record
        for item in evidence[1:]:
            if item.origin_for(line).record != first_record:
                different.append(item)
                break
        return PointFinding(line, origins, False, tuple(different))

    # ------------------------------------------------------------------
    # Range accounting
    # ------------------------------------------------------------------
    def range_account(
        self,
        target: str,
        start: int,
        end: Optional[int] = None,
        source: Optional[str] = None,
        route: Optional[Route] = None,
        fragment: Optional[RouteFragment] = None,
        include_collisions: bool = True,
        sources: Optional[Sequence[str]] = None,
    ) -> RangeResult:
        """Account for target lines ``[start, end)`` by occurrence spans.

        The result has one account per distinct whole-route explanation.
        ``start`` and ``end`` are zero-based, end-exclusive.  No route is
        re-diffed here; cached edge blocks and cached route spans are used.
        """
        self._check_version(target)
        if end is None:
            end = start + 1
        if not 0 <= start < end <= len(self._versions[target]):
            raise IndexError("target range is out of bounds")
        if route is not None:
            if source is not None or sources is not None:
                raise ValueError("pass either route or sources, not both")
            if route.target != target:
                raise ValueError("route does not match target")
            feasible_sources: Tuple[str, ...] = (route.source,)
            routes: Tuple[Route, ...] = (route,)
        else:
            feasible_sources = self._resolve_sources(target, source, sources)
            routes = tuple(
                item
                for feasible_source in feasible_sources
                for item in self.routes(target, feasible_source, fragment)
            )
        if not routes:
            return RangeResult(feasible_sources, target, start, end, ())

        accounts: Dict[
            Tuple[Tuple[RangePiece, ...], Tuple[TextCollision, ...]],
            List[Route],
        ] = {}
        for item in routes:
            pieces = self._range_pieces(item, start, end)
            collisions = (
                self._collisions(item, start, end, pieces)
                if include_collisions
                else ()
            )
            accounts.setdefault((pieces, collisions), []).append(item)
        result = [
            RangeAccount(
                feasible_sources,
                target,
                tuple(route_group),
                pieces,
                collisions,
            )
            for (pieces, collisions), route_group in accounts.items()
        ]
        result.sort(
            key=lambda account: (
                tuple(
                    (
                        piece.target_start,
                        piece.origin_version,
                        piece.origin_start,
                    )
                    for piece in account.pieces
                ),
                account.routes[0].versions,
            )
        )
        return RangeResult(
            feasible_sources, target, start, end, tuple(result)
        )

    def range_accounts(
        self,
        target: str,
        start: int,
        end: Optional[int] = None,
        source: Optional[str] = None,
        route: Optional[Route] = None,
        fragment: Optional[RouteFragment] = None,
        include_collisions: bool = True,
        sources: Optional[Sequence[str]] = None,
    ) -> RangeResult:
        """Alias for :meth:`range_account`."""
        return self.range_account(
            target,
            start,
            end,
            source,
            route,
            fragment,
            include_collisions,
            sources,
        )

    def _range_pieces(
        self, route: Route, start: int, end: int
    ) -> Tuple[RangePiece, ...]:
        pieces: List[RangePiece] = []
        for span in self.route_spans(route):
            if span.target_end <= start:
                continue
            if span.target_start >= end:
                break
            piece = span.slice(start, end)
            pieces.append(
                RangePiece(
                    piece.target_start,
                    piece.target_end,
                    piece.origin_version,
                    piece.origin_start,
                    piece.origin_end,
                )
            )
        return _coalesce_pieces(pieces)

    def _version_text_index(self, version: str) -> Dict[str, Tuple[int, ...]]:
        """Return text -> indices for every occurrence in one version.

        The index is cached so repeated range accounting does not rescan
        a whole version.
        """
        cached = self._version_texts.get(version)
        if cached is None:
            text_to_indices: Dict[str, List[int]] = defaultdict(list)
            for index, text in enumerate(self._versions[version]):
                text_to_indices[text].append(index)
            cached = {
                text: tuple(indices)
                for text, indices in text_to_indices.items()
            }
            self._version_texts[version] = cached
        return cached

    def _duplicate_records(
        self, version: str
    ) -> Dict[str, Tuple[OriginRecord, ...]]:
        """Return only texts occurring more than once in ``version``."""
        index = self._version_text_index(version)
        cached = self._duplicate_record_index.get(version)
        if cached is None:
            cached = {
                text: tuple(OriginRecord(version, at) for at in indices)
                for text, indices in index.items()
                if len(indices) > 1
            }
            self._duplicate_record_index[version] = cached
        return cached

    def _record_target_line(
        self, route: Route, record: OriginRecord
    ) -> Optional[int]:
        """Return the target line carrying ``record`` on ``route``."""
        for span in self.route_spans(route):
            if span.origin_version != record.version:
                continue
            if span.origin_start <= record.index < span.origin_end:
                return span.target_start + (record.index - span.origin_start)
        return None

    def _collisions(
        self,
        route: Route,
        start: int,
        end: int,
        pieces: Sequence[RangePiece],
    ) -> Tuple[TextCollision, ...]:
        """Find equal values that are distinct records on this route.

        A value is a collision when a target line in the query range and
        another retained occurrence on the same route share text but have
        different records.  Only texts that actually occur more than once
        are examined, so a long unique equal block costs no per-line scan.
        """
        collisions: Dict[str, Tuple[Set[OriginRecord], Set[int]]] = {}

        origin_versions = set(route.versions)
        candidate_texts: Set[str] = set()
        for version in origin_versions:
            candidate_texts.update(self._duplicate_records(version))

        for text in candidate_texts:
            retained_group: Set[OriginRecord] = set()
            lines_in_range: Set[int] = set()
            for version in origin_versions:
                for at in self._version_text_index(version).get(text, ()):
                    record = OriginRecord(version, at)
                    line = self._record_target_line(route, record)
                    if line is None:
                        continue
                    retained_group.add(record)
                    if start <= line < end:
                        lines_in_range.add(line)
            if not lines_in_range or len(retained_group) < 2:
                continue
            collisions[text] = (retained_group, lines_in_range)

        return tuple(
            TextCollision(text, tuple(sorted(records)), tuple(sorted(lines)))
            for text, (records, lines) in sorted(collisions.items())
        )

    # ------------------------------------------------------------------
    # Export
    # ------------------------------------------------------------------
    def to_dict(self) -> Dict[str, object]:
        return {
            "versions": {
                version: list(lines)
                for version, lines in self._versions.items()
            },
            "edges": [list(edge) for edge in self.edges()],
        }


def _matching_blocks(
    matcher: object, old: Sequence[str], new: Sequence[str]
) -> Tuple[Block, ...]:
    if not old or not new:
        return ()
    factory = matcher
    if factory is None:
        factory = PatienceSequenceMatcher_py
    matcher_obj = factory(None, old, new)  # type: ignore[operator]
    blocks = []
    for match in matcher_obj.get_matching_blocks():
        if match.size == 0:
            continue
        if old[match.a : match.a + match.size] != new[
            match.b : match.b + match.size
        ]:
            raise AssertionError(
                "matcher returned a block whose texts do not match"
            )
        blocks.append((match.a, match.b, match.size))
    return tuple(blocks)


def _coalesce_spans(spans: Sequence[OriginSpan]) -> Tuple[OriginSpan, ...]:
    result: List[OriginSpan] = []
    for span in spans:
        if span.length == 0:
            continue
        if (
            result
            and result[-1].target_end == span.target_start
            and result[-1].origin_version == span.origin_version
            and result[-1].origin_end == span.origin_start
        ):
            last = result[-1]
            result[-1] = OriginSpan(
                last.target_start,
                last.length + span.length,
                last.origin_version,
                last.origin_start,
            )
        else:
            result.append(span)
    return tuple(result)


def _coalesce_pieces(pieces: Sequence[RangePiece]) -> Tuple[RangePiece, ...]:
    result: List[RangePiece] = []
    for piece in pieces:
        if (
            result
            and result[-1].target_end == piece.target_start
            and result[-1].origin_version == piece.origin_version
            and result[-1].origin_end == piece.origin_start
        ):
            last = result[-1]
            result[-1] = RangePiece(
                last.target_start,
                piece.target_end,
                last.origin_version,
                last.origin_start,
                piece.origin_end,
            )
        else:
            result.append(piece)
    return tuple(result)


def _dedupe_origins(origins: Iterable[Origin]) -> Tuple[Origin, ...]:
    seen: Set[OriginRecord] = set()
    result = []
    for origin in origins:
        if origin.record in seen:
            continue
        seen.add(origin.record)
        result.append(origin)
    return tuple(result)


def _normalize_ticket(
    ticket: Union[Ticket, Tuple[int, OriginRecord], Tuple[int, str, int]]
) -> Ticket:
    if isinstance(ticket, Ticket):
        return ticket
    if (
        isinstance(ticket, tuple)
        and len(ticket) == 2
        and isinstance(ticket[1], OriginRecord)
    ):
        return Ticket(int(ticket[0]), ticket[1])
    if isinstance(ticket, tuple) and len(ticket) == 3:
        return Ticket(
            int(ticket[0]),
            OriginRecord(str(ticket[1]), int(ticket[2])),
        )
    raise TypeError("tickets must be Ticket objects or (line, origin) tuples")


def _check_acyclic(
    versions: Mapping[str, Sequence[str]], out: Mapping[str, Sequence[str]]
) -> None:
    indegree = {version: 0 for version in versions}
    # ``out`` may contain duplicate targets if the caller supplied
    # duplicate edges; construction removes those first.
    for old in versions:
        for new in out[old]:
            indegree[new] += 1
    queue = [version for version, degree in indegree.items() if degree == 0]
    visited = 0
    while queue:
        current = queue.pop()
        visited += 1
        for new in out[current]:
            indegree[new] -= 1
            if indegree[new] == 0:
                queue.append(new)
    if visited != len(versions):
        raise GraphCycleError("the approved edge graph contains a cycle")


def find_roots(
    versions: Mapping[str, Sequence[str]],
    edges: Optional[
        Union[Iterable[Tuple[str, str]], Mapping[str, Iterable[str]]]
    ],
    target: str,
    lines: Sequence[int],
    source: Optional[str] = None,
    fragment: Optional[RouteFragment] = None,
    tickets: Sequence[
        Union[Ticket, Tuple[int, OriginRecord], Tuple[int, str, int]]
    ] = (),
    *,
    sources: Optional[Sequence[str]] = None,
    matcher: object = PatienceSequenceMatcher_py,
) -> ProvenanceQuery:
    """One-call root lookup entry point."""
    graph = ProvenanceGraph(versions, edges, matcher=matcher)
    return graph.query(
        target,
        lines,
        source=source,
        fragment=fragment,
        tickets=tickets,
        sources=sources,
    )


lookup_roots = find_roots
