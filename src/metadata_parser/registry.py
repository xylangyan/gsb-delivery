"""A queryable handoff registry built on archived page declarations.

The registry only knows about pages that were already archived.  It never
fetches a URL that is missing from the archive.

For every archived page the *original declarations* are read independently by
:class:`metadata_parser.MetadataParser` (a ``canonical`` ``<link>`` and an
``og:url`` ``<meta>`` are separate, independent sources).  Each declared
target is then made absolute against the *local response context* of the page
that carries it -- the response URL at which that document was actually
captured.  The same link text found inside two different response directories
is therefore two different pieces of evidence, and a relative name can only be
resolved by the page that actually hosts it.

A handoff line may sign a subset of a page's declarations, each at its own
(usually secondary) price.  The legal chain is the least-cost route whose
signed links hop, declaration by declaration, until they reach a homepage that
is both fully described in the archive and permitted for the line's archive
group.  Ties fall back to the handoff's original declaration order.
"""

# stdlib
from dataclasses import dataclass
from dataclasses import field
from typing import Dict
from typing import List
from typing import Mapping
from typing import Optional
from typing import Sequence
from typing import Tuple
from urllib.parse import urljoin

# local
from . import MetadataParser

#: Hand-off ordering of the independently parsed declaration sources.
#: canonical is the primary declaration, og:url the secondary one.
DECLARATION_ORDER: Tuple[str, ...] = ("canonical", "og:url")

#: Sentinel statuses for a ledger entry.
STATUS_RESOLVED = "resolved"
STATUS_UNRESOLVED = "unresolved"


@dataclass(frozen=True)
class Declaration:
    """A single original declaration hosted by one archived page.

    ``target_url`` is the absolute target reconstructed against the hosting
    page's own response context, so it can never be answered by a different
    directory that merely contains the same link text.
    """

    page_url: str
    kind: str
    target_raw: str
    target_url: str
    position: int


@dataclass
class Page:
    """An archived document captured at ``actual_url``."""

    actual_url: str
    html: str
    declarations: Tuple[Declaration, ...] = ()

    def declaration(self, kind: str) -> Optional[Declaration]:
        for decl in self.declarations:
            if decl.kind == kind:
                return decl
        return None


@dataclass
class ArchiveGroup:
    """An archive group and the homepages it is permitted to use."""

    name: str
    homepages: set = field(default_factory=set)

    def permits(self, home_url: str) -> bool:
        return home_url in self.homepages


@dataclass(frozen=True)
class HandoffOption:
    """A signed declaration kind and the price of using it on this line."""

    kind: str
    cost: int


@dataclass
class HandoffLine:
    """One signed handoff: an entry page bound to an archive group."""

    entry_url: str
    archive: str
    options: Tuple[HandoffOption, ...]

    def option_index(self, kind: str) -> int:
        for idx, option in enumerate(self.options):
            if option.kind == kind:
                return idx
        raise KeyError(kind)


@dataclass(frozen=True)
class ChainLink:
    """One signed hop in a resolved chain."""

    page_url: str
    kind: str
    target_url: str
    cost: int


@dataclass(frozen=True)
class LedgerEntry:
    """The queryable record produced for a single handoff line."""

    entry_url: str
    archive: str
    home: Optional[str]
    links: Tuple[ChainLink, ...]
    total_cost: int
    status: str
    reason: Optional[str] = None

    @property
    def declaration_kinds(self) -> Tuple[str, ...]:
        return tuple(link.kind for link in self.links)


def build_page(actual_url: str, html: str) -> Page:
    """Parse one archived document in its own local response context.

    The canonical and og:url declarations are pulled independently from the
    supplied HTML.  Relative targets are joined to the page's actual response
    URL.  Nothing is fetched.
    """
    parser = MetadataParser(url=actual_url, html=html)
    declarations: List[Declaration] = []
    for position, kind in enumerate(DECLARATION_ORDER):
        if kind == "canonical":
            raw = parser.get_url_canonical(require_public_global=False)
        else:
            raw = parser.get_url_opengraph(require_public_global=False)
        if not raw:
            continue
        target_url = urljoin(actual_url, raw)
        declarations.append(
            Declaration(
                page_url=actual_url,
                kind=kind,
                target_raw=raw,
                target_url=target_url,
                position=position,
            )
        )
    return Page(actual_url=actual_url, html=html, declarations=tuple(declarations))


def build_pages(documents: Mapping[str, str]) -> Dict[str, Page]:
    """Build pages keyed by their actual response URL."""
    return {url: build_page(url, html) for url, html in documents.items()}


class Registry:
    """Holds the archived pages, archive permissions and handoff lines."""

    def __init__(
        self,
        pages: Mapping[str, Page],
        groups: Sequence[ArchiveGroup],
        lines: Sequence[HandoffLine],
    ) -> None:
        self.pages: Dict[str, Page] = dict(pages)
        self.groups: Dict[str, ArchiveGroup] = {
            group.name: group for group in groups
        }
        self.lines: Tuple[HandoffLine, ...] = tuple(lines)
        # Entries stay aligned with `self.lines`; the dict mirrors them by the
        # (entry, archive) identity because the same entry page can be signed by
        # different archive groups.
        self._index: Dict[Tuple[str, str], int] = {
            self._key(line): idx for idx, line in enumerate(self.lines)
        }
        self._entries: List[LedgerEntry] = [
            self._resolve(line) for line in self.lines
        ]

    @staticmethod
    def _key(line: HandoffLine) -> Tuple[str, str]:
        return (line.entry_url, line.archive)

    # ------------------------------------------------------------------
    # query surface
    # ------------------------------------------------------------------
    def rebuild(self, only_archive: Optional[str] = None) -> None:
        """Recompute ledger entries, optionally for one archive group only.

        Entries belonging to other groups keep the same objects, so a revision
        to a single entry's permission never re-issues an unrelated group's
        records.
        """
        for idx, line in enumerate(self.lines):
            if only_archive is not None and line.archive != only_archive:
                continue
            self._entries[idx] = self._resolve(line)

    def query(self, entry_url: str, archive: Optional[str] = None) -> LedgerEntry:
        if archive is not None:
            return self._entries[self._index[(entry_url, archive)]]
        matches = [
            idx
            for idx, line in enumerate(self.lines)
            if line.entry_url == entry_url
        ]
        if not matches:
            raise KeyError(entry_url)
        if len(matches) > 1:
            raise ValueError(
                "entry %s is signed by multiple archives; pass an archive name"
                % entry_url
            )
        return self._entries[matches[0]]

    def ledger(self) -> Tuple[LedgerEntry, ...]:
        return tuple(self._entries)

    # ------------------------------------------------------------------
    # permission revisions
    # ------------------------------------------------------------------
    def set_home_permission(
        self, archive: str, home_url: str, permitted: bool
    ) -> None:
        """Change a single homepage permission and re-account that group only."""
        group = self.groups[archive]
        if permitted:
            group.homepages.add(home_url)
        else:
            group.homepages.discard(home_url)
        self.rebuild(only_archive=archive)

    def replace_line(self, line: HandoffLine) -> None:
        """Swap one handoff line, then re-account only its archive group."""
        key = self._key(line)
        if key not in self._index:
            raise KeyError(key)
        idx = self._index[key]
        lines = list(self.lines)
        lines[idx] = line
        self.lines = tuple(lines)
        self.rebuild(only_archive=line.archive)

    # ------------------------------------------------------------------
    # core resolution
    # ------------------------------------------------------------------
    def _resolve(self, line: HandoffLine) -> LedgerEntry:
        group = self.groups[line.archive]
        entry = line.entry_url
        if entry not in self.pages:
            return self._unresolved(line, "entry page is not archived")

        candidates: List[
            Tuple[int, Tuple[int, ...], Tuple[ChainLink, ...], str]
        ] = []
        self._search(
            line, group, entry, frozenset({entry}), [], 0, candidates
        )

        if not candidates:
            return self._unresolved(
                line,
                "no legal chain reaches a permitted homepage with a complete record",
            )

        # Least total cost; equal costs keep the handoff declaration order,
        # compared across the signed hops.
        _, _, links, home = min(candidates, key=lambda item: (item[0], item[1]))
        return LedgerEntry(
            entry_url=entry,
            archive=line.archive,
            home=home,
            links=links,
            total_cost=sum(link.cost for link in links),
            status=STATUS_RESOLVED,
        )

    def _search(
        self,
        line: HandoffLine,
        group: ArchiveGroup,
        current: str,
        visited: frozenset,
        links: List[ChainLink],
        total_cost: int,
        candidates: List[
            Tuple[int, Tuple[int, ...], Tuple[ChainLink, ...], str]
        ],
    ) -> None:
        page = self.pages[current]
        for option in self._eligible_options(line, page):
            declaration = page.declaration(option.kind)
            assert declaration is not None
            target = declaration.target_url
            hop = ChainLink(
                page_url=current,
                kind=option.kind,
                target_url=target,
                cost=option.cost,
            )
            next_links = links + [hop]
            next_cost = total_cost + option.cost

            if group.permits(target):
                # A homepage only counts when its complete record is archived.
                if target in self.pages:
                    order = tuple(
                        line.option_index(link.kind) for link in next_links
                    )
                    candidates.append(
                        (next_cost, order, tuple(next_links), target)
                    )
                # A permitted URL without an archived document cannot be signed.
                continue

            # Otherwise the target must be another archived entry page.  Never
            # fetch an unarchived URL, and never loop back through a page.
            if target not in self.pages or target in visited:
                continue

            self._search(
                line,
                group,
                target,
                visited | {target},
                next_links,
                next_cost,
                candidates,
            )

    def _eligible_options(
        self, line: HandoffLine, page: Page
    ) -> List[HandoffOption]:
        """Signed declarations the page actually carries, cheapest first.

        Only declarations present in this page's own response are eligible.
        Equal prices keep the handoff's original declaration order.
        """
        candidates = [
            option
            for option in line.options
            if page.declaration(option.kind) is not None
        ]
        candidates.sort(
            key=lambda option: (
                option.cost,
                line.option_index(option.kind),
            )
        )
        return candidates

    def _unresolved(
        self,
        line: HandoffLine,
        reason: str,
        links: Optional[List[ChainLink]] = None,
        total_cost: int = 0,
    ) -> LedgerEntry:
        return LedgerEntry(
            entry_url=line.entry_url,
            archive=line.archive,
            home=None,
            links=tuple(links or ()),
            total_cost=total_cost,
            status=STATUS_UNRESOLVED,
            reason=reason,
        )
