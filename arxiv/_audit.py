"""Offline authorship-credential auditing for archived arXiv results.

A :class:`Roster` is an append-only ledger of numbered credentials about signed
paper versions.  Versions are addressed by the versioned identifier recorded in
``Result.get_short_id()`` (for example ``2107.05580v2``) and by the author's
zero-based position in that version's original byline.  Credentials never carry
names: people are library author numbers chosen by the librarian.

Feed results in with :meth:`Roster.ingest` (or ``Result.audit``).  There are two
kinds of numbered credential:

* :meth:`Roster.add_credential` gives, for each position, the author numbers the
  librarian allows there.  Separate credentials for one position must all hold,
  so their allowed sets intersect.
* :meth:`Roster.add_same_person` confirms that the listed positions hold one
  person.

A credential-satisfying audit gives every mentioned position exactly one
person, keeps each position within its allowed numbers, keeps all positions of
one same-person credential on one person, and gives the positions of one
version different people.  Positions no credential mentions are unknown and are
never counted.  Names and name changes play no part.

Papers are unversioned arXiv identifiers, so several audited versions of one
paper count once.  One version delivered by two disciplines is audited once but
retains both arrivals.  :meth:`Roster.audit` reports the papers an author
definitely has, the papers they may have, and the *attainable* minimum and
maximum paper counts.  A paper may trade off against another (one group's B can
be exchanged for that group's C), so endpoints are computed by an exact dynamic
program over independent constraint components rather than by summing
definite papers.  :meth:`Roster.witness` and :meth:`Roster.claims` lay out a
complete satisfying claim for either endpoint and the papers it counts.
:meth:`Roster.at` reopens an earlier credential revision.
"""

from __future__ import annotations

import re
from collections import OrderedDict, defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from . import Result

__all__ = [
    "Arrival",
    "Assignment",
    "Audit",
    "Claim",
    "CredentialConflict",
    "PaperRef",
    "Roster",
    "Witness",
]


class CredentialConflict(Exception):
    """Raised instead of counts when no claim satisfies the credentials.

    ``core`` is a credential set that proves the conflict and is minimal by
    credential-level deletion: dropping any one member makes it insufficient to
    prove this conflict.  ``positions`` is every byline position those
    credentials mention, ordered by version then position.  Replaying ``core``
    on those paper versions reproduces the conflict.
    """

    core: tuple[int, ...]
    positions: tuple[tuple[str, int], ...]
    versioned_ids: tuple[str, ...]

    def __init__(
        self,
        core: Iterable[int],
        positions: Iterable[tuple[str, int]],
    ) -> None:
        self.core = tuple(sorted(set(core)))
        self.positions = tuple(
            sorted(set(positions), key=lambda item: (_version_key(item[0]), item[1]))
        )
        self.versioned_ids = tuple(dict.fromkeys(node[0] for node in self.positions))
        super().__init__(
            "credential conflict: core={} positions={}".format(self.core, self.positions)
        )

    def __reduce__(self) -> tuple[Any, ...]:
        return (self.__class__, (self.core, self.positions))

    def __repr__(self) -> str:
        return "{}(core={}, positions={})".format(
            _classname(self), repr(self.core), repr(self.positions)
        )


@dataclass(frozen=True)
class Arrival:
    """One delivery of a version through ``Result.audit``."""

    result: "Result"
    source: str

    @property
    def version(self) -> str:
        return self.result.get_short_id()

    @property
    def paper(self) -> str:
        return _paper_of(self.version)

    @property
    def title(self) -> str:
        return self.result.title

    @property
    def authors(self) -> tuple[str, ...]:
        return tuple(author.name for author in self.result.authors)


@dataclass(frozen=True)
class Claim:
    """One byline position claimed for one in-house author.

    ``credential`` is the smallest allow-list credential that admits ``author``
    at ``version``/``position``.  ``credentials`` are all credentials that
    mention the position, of either kind.
    """

    version: str
    position: int
    author: int
    credential: int | None
    credentials: tuple[int, ...]

    @property
    def paper(self) -> str:
        """The unversioned arXiv identifier for this claim's version."""
        return _paper_of(self.version)


@dataclass(frozen=True)
class PaperRef:
    """One paper in an audit report, represented by one audited version."""

    paper: str
    version: str
    title: str
    authors: tuple[str, ...]
    arrivals: tuple[Arrival, ...] = ()

    @property
    def sources(self) -> tuple[str, ...]:
        """Every distinct discipline that delivered this version."""
        return tuple(arrival.source for arrival in self.arrivals)


@dataclass(frozen=True)
class Assignment:
    """One paper in an endpoint witness, with the positions it actually counts."""

    paper: str
    positions: tuple[tuple[str, int], ...]
    arrivals: tuple[Arrival, ...] = ()

    @property
    def version(self) -> str:
        return self.positions[0][0] if self.positions else ""

    @property
    def count(self) -> int:
        return 1

    @property
    def title(self) -> str:
        return self.arrivals[0].title if self.arrivals else ""

    @property
    def sources(self) -> tuple[str, ...]:
        return tuple(arrival.source for arrival in self.arrivals)


@dataclass(frozen=True)
class Witness:
    """A complete claim for one endpoint and the papers that endpoint counts.

    ``claims`` is every position assigned to ``author`` by one complete,
    credential-satisfying assignment.  ``assignment`` is that whole assignment,
    one ``(version, position, person)`` per mentioned position.  ``papers``
    counts each paper once even when several versions or duplicate arrivals are
    involved.
    """

    author: int
    revision: int
    endpoint: str
    claims: tuple[Claim, ...]
    papers: tuple[Assignment, ...]
    assignment: tuple[tuple[str, int, int], ...] = ()

    @property
    def count(self) -> int:
        """The exact paper count this witness attains."""
        return len(self.papers)

    @property
    def minimum(self) -> int:
        return self.count

    @property
    def maximum(self) -> int:
        return self.count

    @property
    def definite(self) -> bool:
        return self.endpoint == "min"

    def __repr__(self) -> str:
        return "{}(author={}, revision={}, endpoint={!r}, count={})".format(
            _classname(self), repr(self.author), repr(self.revision), self.endpoint, self.count
        )


@dataclass(frozen=True)
class Audit:
    """Both endpoints of one author's audit at one credential revision.

    ``definite`` papers are counted in every satisfying claim; ``possible``
    papers are counted in some but not all.  ``minimum`` and ``maximum`` are the
    attainable endpoint counts, which can differ from ``len(definite)`` and
    ``len(definite) + len(possible)`` when papers compete for a slot.  The two
    endpoints are laid out in ``minimum_endpoint`` and ``maximum_endpoint``.
    """

    author: int
    revision: int
    definite: tuple[PaperRef, ...]
    possible: tuple[PaperRef, ...]
    minimum: int
    maximum: int
    minimum_endpoint: Witness = field(repr=False)
    maximum_endpoint: Witness = field(repr=False)

    @property
    def lower(self) -> Witness:
        return self.minimum_endpoint

    @property
    def upper(self) -> Witness:
        return self.maximum_endpoint

    @property
    def endpoints(self) -> tuple[Witness, Witness]:
        return (self.minimum_endpoint, self.maximum_endpoint)

    @property
    def papers(self) -> tuple[PaperRef, ...]:
        return self.definite + self.possible

    def definitely_has(self) -> tuple[PaperRef, ...]:
        """Papers this author has in every satisfying claim."""
        return self.definite

    def possibly_has(self) -> tuple[PaperRef, ...]:
        """Papers this author has in at least one satisfying claim."""
        return self.possible

    def __iter__(self) -> Iterator[Witness]:
        return iter(self.endpoints)

    def __repr__(self) -> str:
        return "{}(author={}, revision={}, minimum={}, maximum={})".format(
            _classname(self),
            repr(self.author),
            repr(self.revision),
            self.minimum,
            self.maximum,
        )


_VERSION_RE = re.compile(r"^(?P<paper>.+?)v(?P<version>\d+)$")


def _split_version(version: str) -> tuple[str, int]:
    """Split ``2107.05580v2`` into ``("2107.05580", 2)``."""
    match = _VERSION_RE.match(version.strip())
    if match is None:
        raise ValueError(
            "versioned identifiers must look like '<id>v<number>': {!r}".format(version)
        )
    return match.group("paper"), int(match.group("version"))


def _paper_of(version: str) -> str:
    return _split_version(version)[0]


def _version_key(version: str) -> tuple[str, int]:
    return _split_version(version)


class _UnionFind:
    def __init__(self, items: Iterable[Any]) -> None:
        self._parent = {item: item for item in items}
        self._rank = {item: 0 for item in self._parent}

    def add(self, item: Any) -> None:
        self._parent.setdefault(item, item)
        self._rank.setdefault(item, 0)

    def find(self, item: Any) -> Any:
        root = item
        while self._parent[root] != root:
            root = self._parent[root]
        while self._parent[item] != root:
            self._parent[item], item = root, self._parent[item]
        return root

    def union(self, left: Any, right: Any) -> None:
        self.add(left)
        self.add(right)
        left_root, right_root = self.find(left), self.find(right)
        if left_root == right_root:
            return
        if self._rank[left_root] < self._rank[right_root]:
            left_root, right_root = right_root, left_root
        self._parent[right_root] = left_root
        if self._rank[left_root] == self._rank[right_root]:
            self._rank[left_root] += 1


@dataclass(frozen=True)
class _Credential:
    number: int
    allow: tuple[tuple[str, int, frozenset[int]], ...] = ()
    same: tuple[tuple[str, int], ...] = ()

    def positions(self) -> tuple[tuple[str, int], ...]:
        return tuple(dict.fromkeys([(v, p) for v, p, _ in self.allow] + list(self.same)))


@dataclass
class _Version:
    version: str
    paper: str
    authors: int | None


@dataclass
class _Option:
    assignment: dict[int, int]


@dataclass
class _Component:
    classes: list[tuple[tuple[str, int], ...]]
    domains: list[tuple[int, ...]]
    groups: list[list[int]]
    positions: tuple[tuple[str, int], ...]
    papers: frozenset[str]
    options: list[_Option] | None = None

    def solve(self) -> list[_Option]:
        if self.options is not None:
            return self.options
        if not self.domains or len(self.domains) != len(self.classes):
            self.options = []
            return self.options
        n = len(self.classes)
        order = sorted(range(n), key=lambda i: len(self.domains[i]))
        assigned: dict[int, int] = {}
        used: dict[int, set[int]] = defaultdict(set)
        seen: dict[tuple[int, ...], _Option] = {}

        def record() -> None:
            key = tuple(assigned[index] for index in range(n))
            if key not in seen:
                seen[key] = _Option(dict(assigned))

        def backtrack(depth: int) -> None:
            if depth == n:
                record()
                return
            index = order[depth]
            groups = self.groups[index]
            for person in self.domains[index]:
                if any(person in used[group] for group in groups):
                    continue
                assigned[index] = person
                for group in groups:
                    used[group].add(person)
                backtrack(depth + 1)
                for group in groups:
                    used[group].discard(person)
                del assigned[index]

        backtrack(0)
        self.options = list(seen.values())
        return self.options


class _Model:
    """One credential revision, reduced to independent exact components."""

    def __init__(self, roster: "Roster", numbers: Sequence[int]) -> None:
        self.roster = roster
        self.numbers = tuple(sorted(numbers))
        credentials = [roster._credentials[number] for number in self.numbers]

        # Each credential allows a set at a position; separate credentials on
        # the same position must all be satisfied, so their sets intersect.
        allowed: dict[tuple[str, int], set[int] | None] = {}
        constrained: set[tuple[str, int]] = set()
        same_groups: list[tuple[tuple[str, int], ...]] = []
        mentioned: set[tuple[str, int]] = set()
        for credential in credentials:
            for version, position, authors in credential.allow:
                node = (version, position)
                current = allowed.get(node)
                allowed[node] = set(authors) if current is None else current & set(authors)
                constrained.add(node)
                mentioned.add(node)
            if credential.same:
                same_groups.append(credential.same)
                mentioned.update(credential.same)

        self.positions = tuple(sorted(mentioned, key=lambda n: (_version_key(n[0]), n[1])))
        equality = _UnionFind(self.positions)
        for group in same_groups:
            for node in group[1:]:
                equality.union(group[0], node)

        members: dict[tuple[str, int], list[tuple[str, int]]] = defaultdict(list)
        for node in self.positions:
            members[equality.find(node)].append(node)
        self.classes: list[tuple[tuple[str, int], ...]] = [
            tuple(sorted(nodes, key=lambda n: (_version_key(n[0]), n[1])))
            for nodes in members.values()
        ]

        domains: list[tuple[int, ...]] = []
        synthetic = 0
        for nodes in self.classes:
            domain: set[int] | None = None
            for node in nodes:
                if node in constrained:
                    here = allowed[node]
                    assert here is not None
                    domain = set(here) if domain is None else domain & here
            if domain is None:
                domains.append((synthetic - 1,))
                synthetic -= 1
            else:
                domains.append(tuple(sorted(domain)))
        self.domains = domains

        version_classes: dict[str, list[int]] = defaultdict(list)
        for index, nodes in enumerate(self.classes):
            for version in dict.fromkeys(node[0] for node in nodes):
                version_classes[version].append(index)
        version_of_class: dict[int, list[str]] = defaultdict(list)
        for version, indices in version_classes.items():
            for index in indices:
                version_of_class[index].append(version)
        self.version_classes = version_classes

        class_parent = _UnionFind(range(len(self.classes)))
        for indices in version_classes.values():
            for index in indices[1:]:
                class_parent.union(indices[0], index)
        grouped: dict[Any, list[int]] = defaultdict(list)
        for index in range(len(self.classes)):
            grouped[class_parent.find(index)].append(index)

        self.components: list[_Component] = []
        for indices in grouped.values():
            indices.sort()
            positions = tuple(
                sorted(
                    (node for index in indices for node in self.classes[index]),
                    key=lambda n: (_version_key(n[0]), n[1]),
                )
            )
            papers = frozenset(_paper_of(node[0]) for node in positions)
            domains_here = [domains[index] for index in indices]
            infeasible = any(not domain for domain in domains_here)
            # A same-person class that holds two positions of one version would
            # force one person into two byline slots, which the version rule
            # forbids.
            for index in indices:
                versions = [node[0] for node in self.classes[index]]
                if len(versions) != len(set(versions)):
                    infeasible = True
            # Every position of one version must hold a different person, so
            # each version is its own inequality group; a class spanning
            # versions participates in each of them.  Group ids are local.
            local_versions = sorted(
                {
                    node[0]
                    for index in indices
                    for node in self.classes[index]
                },
                key=_version_key,
            )
            local_group = {version: position for position, version in enumerate(local_versions)}
            class_group_ids: list[list[int]] = [
                [
                    local_group[version]
                    for version in dict.fromkeys(node[0] for node in self.classes[index])
                ]
                for index in indices
            ]
            classes_here = [self.classes[index] for index in indices]
            component = _Component(
                classes=classes_here,
                domains=[] if infeasible else domains_here,
                groups=class_group_ids,
                positions=positions,
                papers=papers,
            )
            self.components.append(component)

        self._paper_versions: dict[str, set[str]] = defaultdict(set)
        for node in self.positions:
            if node[0] in roster._arrivals:
                self._paper_versions[_paper_of(node[0])].add(node[0])
        self._paper_components: dict[str, set[int]] = defaultdict(set)
        for index, component in enumerate(self.components):
            for paper in component.papers:
                if paper in self._paper_versions:
                    self._paper_components[paper].add(index)
        # Papers only count when the client delivered one of their versions.
        self._available = set(self._paper_versions)
        self._delivered_versions = {
            node[0] for node in self.positions if node[0] in roster._arrivals
        }

    # -- feasibility and conflict cores -----------------------------------

    def ensure_feasible(self) -> None:
        for component in self.components:
            if not component.solve():
                self._raise_conflict(component)

    def _raise_conflict(self, component: _Component) -> None:
        positions = set(component.positions)
        candidates = [
            number
            for number in self.numbers
            if positions & set(self.roster._credentials[number].positions())
        ]
        core = candidates
        while True:
            for number in core:
                trial = tuple(item for item in core if item != number)
                if _infeasible_within(self.roster, trial, positions):
                    core = trial
                    break
            else:
                break
        mentioned: set[tuple[str, int]] = {
            node
            for number in core
            for node in self.roster._credentials[number].positions()
            if node in positions
        }
        raise CredentialConflict(core, mentioned)

    # -- endpoint computation ---------------------------------------------

    def evaluate(self, author: int, revision: int) -> Audit:
        self.ensure_feasible()
        raw_options = [component.solve() for component in self.components]
        component_options: list[list[frozenset[str]]] = [
            [
                frozenset(
                    _paper_of(node[0])
                    for class_index, person in option.assignment.items()
                    if person == author
                    for node in component.classes[class_index]
                )
                for option in options
            ]
            for component, options in zip(self.components, raw_options)
        ]
        paper_owners = self._paper_components
        shared = {paper for paper, owners in paper_owners.items() if len(owners) > 1}
        local: set[str] = {paper for paper, owners in paper_owners.items() if len(owners) == 1}

        # state -> (min_sum, min_path, max_sum, max_path)
        states: dict[frozenset[str], tuple[int, tuple[int, ...], int, tuple[int, ...]]] = {
            frozenset(): (0, (), 0, ())
        }
        for index, options in enumerate(component_options):
            next_states: dict[
                frozenset[str], tuple[int, tuple[int, ...], int, tuple[int, ...]]
            ] = {}
            for state, (low, low_path, high, high_path) in states.items():
                for option_index, papers in enumerate(options):
                    key = state | (papers & shared)
                    added = len(papers & local)
                    proposal_low = (low + added, low_path + (option_index,))
                    proposal_high = (high + added, high_path + (option_index,))
                    existing = next_states.get(key)
                    if existing is None:
                        next_states[key] = (
                            proposal_low[0],
                            proposal_low[1],
                            proposal_high[0],
                            proposal_high[1],
                        )
                    else:
                        cur_low, cur_low_path, cur_high, cur_high_path = existing
                        next_states[key] = (
                            proposal_low[0] if proposal_low[0] < cur_low else cur_low,
                            proposal_low[1] if proposal_low[0] < cur_low else cur_low_path,
                            proposal_high[0] if proposal_high[0] > cur_high else cur_high,
                            proposal_high[1] if proposal_high[0] > cur_high else cur_high_path,
                        )
            states = next_states

        if not states:
            raise RuntimeError("no satisfying claim")
        minimum = min(len(state) + value[0] for state, value in states.items())
        maximum = max(len(state) + value[2] for state, value in states.items())
        low_key, low_path = self._pick(states, minimum, low=True)
        high_key, high_path = self._pick(states, maximum, low=False)

        definite: set[str] = set()
        possible: set[str] = set()
        for paper in shared:
            if all(paper in state for state in states):
                definite.add(paper)
            if any(paper in state for state in states):
                possible.add(paper)
        for index, options in enumerate(component_options):
            owned = [paper for paper in local if paper_owners[paper] == {index}]
            for paper in owned:
                if all(paper in papers for papers in options):
                    definite.add(paper)
                if any(paper in papers for papers in options):
                    possible.add(paper)

        low_witness = self._witness(
            author, revision, "min", raw_options, low_path, low_key
        )
        high_witness = self._witness(
            author, revision, "max", raw_options, high_path, high_key
        )
        return Audit(
            author=author,
            revision=revision,
            definite=tuple(self._paper_ref(paper) for paper in sorted(definite)),
            possible=tuple(self._paper_ref(paper) for paper in sorted(possible - definite)),
            minimum=minimum,
            maximum=maximum,
            minimum_endpoint=low_witness,
            maximum_endpoint=high_witness,
        )

    @staticmethod
    def _pick(
        states: dict[frozenset[str], tuple[int, tuple[int, ...], int, tuple[int, ...]]],
        target: int,
        low: bool,
    ) -> tuple[frozenset[str], tuple[int, ...]]:
        for state, value in states.items():
            total = len(state) + (value[0] if low else value[2])
            if total == target:
                return state, (value[1] if low else value[3])
        raise AssertionError("unreachable endpoint")

    def _witness(
        self,
        author: int,
        revision: int,
        endpoint: str,
        raw_options: list[list[_Option]],
        path: tuple[int, ...],
        key: frozenset[str],
    ) -> Witness:
        claims: list[Claim] = []
        assignment: list[tuple[str, int, int]] = []
        positions_by_paper: dict[str, list[tuple[str, int]]] = defaultdict(list)
        counted: set[str] = set()
        for index, option_index in enumerate(path):
            option = raw_options[index][option_index]
            component = self.components[index]
            for class_index, person in option.assignment.items():
                for node in component.classes[class_index]:
                    assignment.append((node[0], node[1], person))
                    if person == author:
                        claims.append(self._claim(author, node))
                        positions_by_paper[_paper_of(node[0])].append(node)
        counted |= set(key)
        # Local papers assigned to this author in the chosen options.
        for index, option_index in enumerate(path):
            option = raw_options[index][option_index]
            component = self.components[index]
            for class_index, person in option.assignment.items():
                if person != author:
                    continue
                for node in component.classes[class_index]:
                    paper = _paper_of(node[0])
                    if len(self._paper_components[paper]) == 1:
                        counted.add(paper)
        counted &= set(positions_by_paper)
        assignments = tuple(
            Assignment(
                paper=paper,
                positions=tuple(
                    sorted(positions_by_paper[paper], key=lambda n: (_version_key(n[0]), n[1]))
                ),
                arrivals=self._arrivals_for(paper),
            )
            for paper in sorted(counted)
        )
        claims.sort(key=lambda claim: (_version_key(claim.version), claim.position))
        assignment.sort(key=lambda item: (_version_key(item[0]), item[1]))
        return Witness(
            author=author,
            revision=revision,
            endpoint=endpoint,
            claims=tuple(claims),
            papers=assignments,
            assignment=tuple(assignment),
        )

    def _arrivals_for(self, paper: str) -> tuple[Arrival, ...]:
        versions = sorted(self._paper_versions[paper], key=_version_key)
        arrivals: list[Arrival] = []
        for version in versions:
            arrivals.extend(self.roster._arrivals.get(version, ()))
        return tuple(arrivals)

    def _claim(self, author: int, node: tuple[str, int]) -> Claim:
        credentials = tuple(
            number
            for number in self.numbers
            if node in self.roster._credentials[number].positions()
        )
        direct = tuple(
            number
            for number in self.numbers
            if any(
                (version, position) == node and author in authors
                for version, position, authors in self.roster._credentials[number].allow
            )
        )
        return Claim(
            version=node[0],
            position=node[1],
            author=author,
            credential=direct[0] if direct else None,
            credentials=credentials,
        )

    def _paper_ref(self, paper: str) -> PaperRef:
        versions = sorted(self._paper_versions[paper], key=_version_key)
        for version in versions:
            arrivals = tuple(self.roster._arrivals.get(version, ()))
            if arrivals:
                first = arrivals[0]
                return PaperRef(paper, version, first.title, first.authors, arrivals)
        version = versions[0]
        return PaperRef(paper, version, "", ())


def _infeasible_within(
    roster: "Roster", numbers: Sequence[int], positions: set[tuple[str, int]]
) -> bool:
    """Whether *numbers* make a component wholly inside *positions* infeasible.

    Only components whose every position lies within *positions* are judged, so
    a conflict in an unrelated version does not keep a core alive.
    """
    model = _Model(roster, numbers)
    for component in model.components:
        component_positions = set(component.positions)
        if component_positions and component_positions <= positions and not component.solve():
            return True
    return False


class Roster:
    """An append-only ledger of numbered credentials about archived versions."""

    def __init__(self) -> None:
        self._arrivals: dict[str, list[Arrival]] = defaultdict(list)
        self._versions: dict[str, _Version] = {}
        self._credentials: dict[int, _Credential] = {}
        self._withdrawn: set[int] = set()
        self._next_credential = 1
        self._models: "OrderedDict[tuple[int, ...], _Model]" = OrderedDict()

    # -- ingestion ---------------------------------------------------------

    def add(self, result: "Result", source: str | None = None) -> str:
        """Archive a result and return its versioned identifier."""
        self.ingest(result, source=source)
        return result.get_short_id()

    def ingest(self, result: "Result", source: str | None = None) -> Arrival:
        """Archive one result under *source* (default: its primary category)."""
        version = result.get_short_id()
        paper, _number = _split_version(version)
        source = source if source is not None else (result.primary_category or "unknown")
        for arrival in self._arrivals[version]:
            if arrival.source == source:
                return arrival
        names = tuple(author.name for author in result.authors)
        existing = self._versions.get(version)
        if existing is None:
            self._versions[version] = _Version(version=version, paper=paper, authors=len(names))
        else:
            if existing.authors is not None and existing.authors != len(names):
                raise ValueError(
                    "version {} arrived with {} and {} authors".format(
                        version, existing.authors, len(names)
                    )
                )
            first = self._arrivals[version][0]
            if first.authors != names:
                raise ValueError(
                    "version {} arrived with differing bylines from {} and {}".format(
                        version, first.source, source
                    )
                )
        arrival = Arrival(result=result, source=source)
        self._arrivals[version].append(arrival)
        return arrival

    def __len__(self) -> int:
        return len(self._credentials)

    @property
    def credentials(self) -> tuple[int, ...]:
        """Every credential number ever issued, including withdrawn ones."""
        return tuple(sorted(self._credentials))

    @property
    def active_credentials(self) -> tuple[int, ...]:
        return tuple(
            number for number in sorted(self._credentials) if number not in self._withdrawn
        )

    @property
    def versions(self) -> tuple[str, ...]:
        return tuple(sorted(self._versions, key=_version_key))

    def arrivals(self, version: str) -> tuple[Arrival, ...]:
        """Every discipline delivery of *version*."""
        return tuple(self._arrivals.get(version, ()))

    def sources(self, version: str) -> tuple[str, ...]:
        return tuple(arrival.source for arrival in self.arrivals(version))

    # -- credentials -------------------------------------------------------

    def add_credential(
        self,
        positions: Iterable[tuple[str, int, int | Iterable[int]]],
    ) -> int:
        """Issue an allow-list credential and return its number.

        Each item is ``(versioned_id, zero_based_position, author_or_authors)``.
        """
        entries: list[tuple[str, int, frozenset[int]]] = []
        for version, position, allowed in positions:
            _split_version(version)
            if not isinstance(position, int) or position < 0:
                raise ValueError("positions are zero-based integers")
            if isinstance(allowed, int):
                authors = (allowed,)
            else:
                authors = tuple(dict.fromkeys(allowed))
            if not authors or any(not isinstance(author, int) or author < 1 for author in authors):
                raise ValueError("author numbers start at 1")
            entries.append((version, position, frozenset(authors)))
        return self._store(_Credential(self._next_credential, allow=tuple(entries)))

    def add_same_person(self, positions: Iterable[tuple[str, int]]) -> int:
        """Issue a credential asserting the listed positions hold one person."""
        nodes = tuple(dict.fromkeys((version, position) for version, position in positions))
        if len(nodes) < 2:
            raise ValueError("a same-person credential needs at least two positions")
        for version, position in nodes:
            _split_version(version)
            if not isinstance(position, int) or position < 0:
                raise ValueError("positions are zero-based integers")
        return self._store(_Credential(self._next_credential, same=nodes))

    def add_same_identity(self, positions: Iterable[tuple[str, int]]) -> int:
        """Alias for :meth:`add_same_person`."""
        return self.add_same_person(positions)

    def _store(self, credential: _Credential) -> int:
        number = self._next_credential
        self._next_credential += 1
        self._credentials[number] = credential
        for version in dict.fromkeys(version for version, _ in credential.positions()):
            self._versions.setdefault(version, _Version(version, _paper_of(version), None))
        self._models.clear()
        return number

    def withdraw(self, number: int) -> None:
        """Retract a credential; later audits behave as if it was never issued."""
        if number not in self._credentials:
            raise ValueError("unknown credential {}".format(number))
        self._withdrawn.add(number)
        self._models.clear()

    def restore(self, number: int) -> None:
        """Undo :meth:`withdraw` for a credential."""
        if number not in self._credentials:
            raise ValueError("unknown credential {}".format(number))
        self._withdrawn.discard(number)
        self._models.clear()

    # -- revisions ---------------------------------------------------------

    def at(self, revision: int) -> "_Revision":
        """Reopen the ledger as it stood after *revision* credentials."""
        if revision < 0 or revision > len(self._credentials):
            raise ValueError("revision must be between 0 and {}".format(len(self._credentials)))
        return _Revision(self, revision)

    def reopen(self, revision: int) -> "_Revision":
        """Alias for :meth:`at`."""
        return self.at(revision)

    def _numbers(self, revision: int) -> tuple[int, ...]:
        return tuple(
            number
            for number in sorted(self._credentials)
            if number <= revision and number not in self._withdrawn
        )

    def _model(self, revision: int) -> _Model:
        numbers = self._numbers(revision)
        model = self._models.get(numbers)
        if model is None:
            model = _Model(self, numbers)
            self._models[numbers] = model
        return model

    def audit(self, author: int, revision: int | None = None) -> Audit:
        """Audit *author* at *revision* (default: all active credentials).

        Returns both endpoints: definitely-held and possibly-held papers and the
        least and greatest attainable paper counts.
        """
        revision = len(self._credentials) if revision is None else revision
        return self._model(revision).evaluate(author, revision)

    def witness(
        self, author: int, revision: int | None = None, endpoint: str = "min"
    ) -> Witness:
        """One endpoint: a complete claim and the papers it actually counts."""
        if endpoint not in ("min", "max"):
            raise ValueError("endpoint must be 'min' or 'max'")
        audit = self.audit(author, revision)
        return audit.minimum_endpoint if endpoint == "min" else audit.maximum_endpoint

    def claims(
        self, author: int, revision: int | None = None, endpoint: str = "min"
    ) -> tuple[Claim, ...]:
        """The complete claim this author holds at one endpoint."""
        return self.witness(author, revision, endpoint).claims

    def audit_min(self, author: int, revision: int | None = None) -> Witness:
        return self.witness(author, revision, "min")

    def audit_max(self, author: int, revision: int | None = None) -> Witness:
        return self.witness(author, revision, "max")

    def __repr__(self) -> str:
        return "{}(credentials={}, versions={}, arrivals={})".format(
            _classname(self),
            len(self._credentials),
            len(self._versions),
            sum(len(value) for value in self._arrivals.values()),
        )


class _Revision:
    """A roster view frozen at one credential revision."""

    def __init__(self, roster: Roster, revision: int) -> None:
        self.roster = roster
        self.revision = revision

    def audit(self, author: int) -> Audit:
        return self.roster.audit(author, self.revision)

    def witness(self, author: int, endpoint: str = "min") -> Witness:
        return self.roster.witness(author, self.revision, endpoint)

    def claims(self, author: int, endpoint: str = "min") -> tuple[Claim, ...]:
        return self.roster.claims(author, self.revision, endpoint)

    def audit_min(self, author: int) -> Witness:
        return self.witness(author, "min")

    def audit_max(self, author: int) -> Witness:
        return self.witness(author, "max")

    def sources(self, version: str) -> tuple[str, ...]:
        return self.roster.sources(version)

    def __repr__(self) -> str:
        return "{}(revision={})".format(_classname(self), self.revision)


def _classname(o: object) -> str:
    return "{}.{}".format(o.__class__.__module__, o.__class__.__qualname__)
