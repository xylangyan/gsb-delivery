"""Archive several paper-receipt PDFs into one PDF with a table of contents.

The receipts may share annex pages. A page that is byte-identical on paper is
only printed once unless its internal navigation forces a separate copy:

* a shared page whose "back" link has to return to different conclusion pages
  must exist once per receipt;
* a page reachable from such a context-sensitive page (for example a glossary
  linked in both directions) must be split as well, even though its text,
  bookmark names and clickable areas do not change;
* a purely static page with one-way links keeps a single shared copy.

The planner turns the receipts, their initial page order, the pages the
administrator allows to copy and the internal destinations of every receipt
into the minimum set of physical pages. Internal jumps accept the three paper
forms: direct page references, zero-based page indices and named destinations.
The original attachments are opened read-only and never modified, and the
plain copy-free :meth:`PdfWriter.append` workflow is untouched.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, NamedTuple

from ._writer import PdfWriter
from .annotations import Link
from .errors import PyPdfError
from .generic import (
    ArrayObject,
    DictionaryObject,
    IndirectObject,
    NameObject,
    TextStringObject,
)

if TYPE_CHECKING:
    from ._page import PageObject
    from ._reader import PdfReader

# Internal jump target as supplied by the administrator.
# * an :class:`~pypdf.generic.IndirectObject` or
#   :class:`~pypdf._page.PageObject` references a source page directly,
# * an ``int`` is a zero-based page index inside the receipt document,
# * a ``str`` is a named destination.
DestinationInput = "IndirectObject | PageObject | int | str"

_TOC_WIDTH = 595.0
_TOC_HEIGHT = 842.0
_TOC_LEFT = 72.0
_TOC_RIGHT = 523.0
_TOC_TOP = 800.0
_TOC_LINE_HEIGHT = 22.0
_TOC_LINE_DEPTH = 18.0

# Annotation entries that are not part of the printed paper or that carry the
# navigation target (which is rewritten per receipt). Everything else, in
# particular the clickable /Rect area and non-link annotations, participates
# in the paper fingerprint so two pages with different marks never merge.
_ANNOT_NON_PAPER_KEYS = frozenset(
    {"/P", "/Dest", "/A", "/NM", "/M", "/StructParent", "/StructParents"}
)


class SourceRef(NamedTuple):
    """A physical source page: one page of one input document."""

    reader_id: int
    page_index: int


class _LinkSlot(NamedTuple):
    """One internal GoTo link, paired by annotation position on identical paper."""

    slot: int
    kind: str  # "direct" or "named"
    target_index: int | None
    name: str | None


@dataclass(frozen=True)
class _Entry:
    entry_index: int
    receipt_id: str
    reader_id: int
    page_index: int
    paper_key: str
    links: tuple[_LinkSlot, ...]


class DuplicationConflictError(PyPdfError):
    """Raised when internal navigation forces copying a page that may not be copied.

    Attributes:
        source_name: Name of the input document owning the protected page.
        page_index: Zero-based index of the protected source page.
        routes: The two entry routes whose conflicting back-navigation forces
            the duplication, as ``(receipt_id, source_name, page_index,
            link_path)`` tuples; ``link_path`` lists the zero-based source
            pages followed from an entry page of that receipt.
    """

    def __init__(
        self,
        source_name: str,
        page_index: int,
        routes: list[tuple[str, str, int, tuple[int, ...]]],
    ) -> None:
        self.source_name = source_name
        self.page_index = page_index
        self.routes = routes
        route_text = "；".join(
            f"回单「{receipt_id}」由 {name} 页序 {'→'.join(str(p + 1) for p in path)} 进入"
            for receipt_id, name, _index, path in routes
        )
        super().__init__(
            f"源页 {source_name} 第 {page_index + 1} 页不允许复制，"
            f"但内部动作要求按入口路线分开：{route_text}"
        )


@dataclass(frozen=True)
class ReceiptSpec:
    """Description of one receipt to archive.

    Args:
        receipt_id: Stable identifier of the receipt (for example ``"甲"``).
        source: The receipt PDF, as a :class:`PdfReader` or a path.
        order: Zero-based page indices in their initial archive order.
        conclusion: Index of the receipt's conclusion page.
        destinations: Optional ``(title, target)`` table-of-contents entries;
            targets may be direct page references, page indices or names.
            Same-named titles in different receipts never collide: each name is
            resolved inside its own receipt document.
        name: Human-readable name used in the page trace; defaults to the
            file name or to ``receipt_id``.
    """

    receipt_id: str
    source: "PdfReader | str | Path"
    order: Iterable[int]
    conclusion: int
    destinations: tuple[tuple[str, DestinationInput], ...] = ()
    name: str | None = None


@dataclass(frozen=True)
class EntryRecord:
    """One entry of the initial page order and the physical copy it maps to."""

    entry_index: int
    receipt_id: str
    source_name: str
    source_page: int
    physical_index: int


@dataclass(frozen=True)
class PhysicalPageRecord:
    """One physical page of the archived PDF (page 0 is the table of contents)."""

    physical_index: int
    source_name: str | None
    source_page: int | None
    receipt_ids: tuple[str, ...]
    is_copy: bool
    is_toc: bool = False

    @property
    def source_page_one_based(self) -> int | None:
        return None if self.source_page is None else self.source_page + 1


@dataclass(frozen=True)
class TocEntryRecord:
    """One resolved table-of-contents entry."""

    title: str
    receipt_id: str
    physical_index: int


@dataclass(frozen=True)
class JumpRecord:
    """One internal jump of the finished PDF, traced back to the source paper."""

    source_physical_index: int
    source_receipt_ids: tuple[str, ...]
    source_name: str
    source_page: int
    slot: int
    kind: str
    target_physical_index: int
    target_receipt_ids: tuple[str, ...]
    target_name: str
    target_page: int


@dataclass(frozen=True)
class ArchivePlan:
    """The resolved, minimum-size archive layout."""

    receipt_ids: tuple[str, ...]
    entries: tuple[EntryRecord, ...]
    physical_pages: tuple[PhysicalPageRecord, ...]
    toc_entries: tuple[TocEntryRecord, ...]
    jumps: tuple[JumpRecord, ...]
    graph: "_ArchiveGraph" = field(compare=False, repr=False)

    @property
    def physical_page_count(self) -> int:
        """Number of physical pages, including the table of contents."""
        return len(self.physical_pages)


class _ArchiveGraph:
    """Resolved source documents and the entry-to-block routing state."""

    def __init__(self, specs: list[ReceiptSpec]) -> None:
        self.specs = specs
        self.readers: dict[int, PdfReader] = {}
        self.names: dict[int, str] = {}
        self.page_index_by_id: dict[int, dict[int, int]] = {}
        self.entries: list[_Entry] = []
        self.entry_by_occurrence: dict[tuple[str, int], int] = {}
        # block id -> member entry indices
        self.blocks: dict[int, list[int]] = {}
        # entry index -> block id
        self.entry_block: list[int] = []
        self.split_papers: set[str] = set()
        # (source document, source name, target block) -> registered name
        self.named_registry: dict[tuple[int, str, int], str] = {}
        self.used_named_names: set[str] = set()


def paper_fingerprint(page: PageObject) -> str:
    """Hash the printable identity of a page, independent of object numbers.

    Pages with the same fingerprint are considered identical on paper: the
    hash covers the decoded content streams, the media box and the resolved
    resource objects (fonts, images, graphics states), so pages coming from
    different documents compare equal when they print identically.
    """
    digest = hashlib.sha256()
    media_box = page.get_inherited("/MediaBox", None)
    digest.update(repr(list(media_box) if media_box is not None else []).encode())
    contents = page.get_inherited("/Contents", None)
    if contents is not None:
        content_obj = contents.get_object() if isinstance(contents, IndirectObject) else contents
        streams = content_obj if isinstance(content_obj, ArrayObject) else [content_obj]
        for stream in streams:
            resolved = stream.get_object() if isinstance(stream, IndirectObject) else stream
            data = getattr(resolved, "get_data", lambda: b"")()
            digest.update(data)
    resources = page.get_inherited("/Resources", None)
    if resources is not None:
        digest.update(_canonical(resources, set()))
    annotations = page.get("/Annots", None)
    if annotations is not None:
        for annotation in annotations.get_object():
            resolved = annotation.get_object() if isinstance(annotation, IndirectObject) else annotation
            if isinstance(resolved, DictionaryObject):
                digest.update(_canonical_annotation(resolved, set()))
    return digest.hexdigest()


def _canonical_annotation(annotation: DictionaryObject, seen: set[int]) -> bytes:
    items = sorted(
        (str(key), _canonical(value, seen))
        for key, value in annotation.items()
        if key not in _ANNOT_NON_PAPER_KEYS
    )
    return b"{" + b",".join(key.encode() + b"=" + value for key, value in items) + b"}"


def _canonical(obj: Any, seen: set[int]) -> bytes:
    if isinstance(obj, IndirectObject):
        if obj.idnum in seen:
            return b"<cycle>"
        seen = seen | {obj.idnum}
        obj = obj.get_object()
    if isinstance(obj, DictionaryObject):
        stream_data = b""
        if hasattr(obj, "get_data"):
            stream_data = b"stream:" + obj.get_data()
        items = sorted((str(key), _canonical(value, seen)) for key, value in obj.items() if key != "/Length")
        return b"{" + b",".join(key.encode() + b"=" + value for key, value in items) + b"}" + stream_data
    if isinstance(obj, ArrayObject):
        return b"[" + b",".join(_canonical(item, seen) for item in obj) + b"]"
    if isinstance(obj, bool):
        return b"true" if obj else b"false"
    if obj is None:
        return b"null"
    return repr(obj).encode()


class ArchivePlanner:
    """Build minimum-size archive layouts from receipt specifications."""

    def __init__(
        self,
        receipts: Iterable[ReceiptSpec],
        *,
        allowed_copy_pages: Iterable[tuple[str, int]] | None = None,
    ) -> None:
        """
        Args:
            receipts: The receipts to archive, in archive order.
            allowed_copy_pages: ``(receipt_id, zero_based_page_index)`` pairs
                the administrator allows to duplicate. Pages absent from this
                list may only appear once. ``None`` allows every page to be
                copied.
        """
        self._specs = list(receipts)
        if not self._specs:
            raise ValueError("At least one receipt is required")
        if len({spec.receipt_id for spec in self._specs}) != len(self._specs):
            raise ValueError("receipt_id values must be unique")
        self._allowed: set[tuple[str, int]] | None = (
            None if allowed_copy_pages is None else set(allowed_copy_pages)
        )

    def build(self) -> ArchivePlan:
        """Resolve the layout or raise :class:`DuplicationConflictError`."""
        graph = self._load_sources()
        self._build_entries(graph)
        block_of = self._refine_blocks(graph)
        self._materialize_blocks(graph, block_of)
        self._check_copy_permissions(graph)
        return self._build_plan(graph)

    # ------------------------------------------------------------------ sources
    def _load_sources(self) -> _ArchiveGraph:
        from . import PdfReader

        graph = _ArchiveGraph(self._specs)
        for spec in self._specs:
            reader = spec.source
            if not isinstance(reader, PdfReader):
                reader = PdfReader(spec.source)
            reader_id = id(reader)
            if reader_id in graph.readers:
                continue
            graph.readers[reader_id] = reader
            graph.names[reader_id] = spec.name or self._default_name(spec, reader)
            graph.page_index_by_id[reader_id] = {
                page.indirect_reference.idnum: index
                for index, page in enumerate(reader.pages)
                if page.indirect_reference is not None
            }
        return graph

    @staticmethod
    def _default_name(spec: ReceiptSpec, reader: PdfReader) -> str:
        if isinstance(spec.source, (str, Path)):
            return Path(spec.source).name
        stream = getattr(reader, "stream", None)
        name = getattr(stream, "name", None)
        return Path(name).name if name else spec.receipt_id

    def _reader_id_of(self, graph: _ArchiveGraph, spec: ReceiptSpec) -> int:
        for reader_id, reader in graph.readers.items():
            if reader is spec.source:
                return reader_id
        raise KeyError(f"receipt {spec.receipt_id!r}: source document is not loaded")

    def _build_entries(self, graph: _ArchiveGraph) -> None:
        for spec in self._specs:
            reader_id = self._reader_id_of(graph, spec)
            reader = graph.readers[reader_id]
            page_count = len(reader.pages)
            for page_index in spec.order:
                if not 0 <= page_index < page_count:
                    raise IndexError(
                        f"receipt {spec.receipt_id!r} orders page {page_index} "
                        f"but {graph.names[reader_id]} only has {page_count} pages"
                    )
                key = (spec.receipt_id, page_index)
                if key in graph.entry_by_occurrence:
                    raise ValueError(
                        f"receipt {spec.receipt_id!r} lists page {page_index} more than once"
                    )
                page = reader.pages[page_index]
                entry = _Entry(
                    entry_index=len(graph.entries),
                    receipt_id=spec.receipt_id,
                    reader_id=reader_id,
                    page_index=page_index,
                    paper_key=paper_fingerprint(page),
                    links=self._read_links(graph, reader_id, page),
                )
                graph.entry_by_occurrence[key] = entry.entry_index
                graph.entries.append(entry)
            if (spec.receipt_id, spec.conclusion) not in graph.entry_by_occurrence:
                raise ValueError(
                    f"receipt {spec.receipt_id!r}: conclusion page {spec.conclusion} "
                    "must be part of the archived order"
                )

    # ------------------------------------------------------------- block refine
    def _refine_blocks(self, graph: _ArchiveGraph) -> list[int]:
        """Coarsest stable partition of the entries.

        Entries of identical paper start in one block. A block is split
        whenever its members' link slots would route to different blocks; the
        refinement is repeated until every shared copy has exactly one
        reachable target per slot, which is the minimum physical-page layout.
        """
        block_of = list(graph.entries[i].paper_key for i in range(len(graph.entries)))
        while True:
            labels: list[tuple[Any, ...]] = []
            for entry_index, entry in enumerate(graph.entries):
                transition = []
                for link in entry.links:
                    if link.target_index is None:
                        transition.append((link.slot, link.kind, link.name, None))
                        continue
                    target_entry = graph.entry_by_occurrence.get(
                        (entry.receipt_id, link.target_index)
                    )
                    target_block = None if target_entry is None else block_of[target_entry]
                    transition.append((link.slot, link.kind, link.name, target_block))
                labels.append((entry.paper_key, tuple(transition)))
            unique = {}
            new_block_of = []
            for label in labels:
                if label not in unique:
                    unique[label] = len(unique)
                new_block_of.append(unique[label])
            if new_block_of == block_of:
                return block_of
            block_of = new_block_of

    @staticmethod
    def _materialize_blocks(graph: _ArchiveGraph, block_of: list[int]) -> None:
        # Renumber blocks in first-appearance order so the physical layout
        # follows the initial page order.
        remap: dict[int, int] = {}
        for block_id in block_of:
            if block_id not in remap:
                remap[block_id] = len(remap)
        graph.entry_block = [remap[block_id] for block_id in block_of]
        graph.blocks = defaultdict(list)
        for entry_index, block_id in enumerate(graph.entry_block):
            graph.blocks[block_id].append(entry_index)
        paper_blocks: dict[str, set[int]] = defaultdict(set)
        for entry_index, entry in enumerate(graph.entries):
            paper_blocks[entry.paper_key].add(graph.entry_block[entry_index])
        graph.split_papers = {
            paper_key for paper_key, block_ids in paper_blocks.items() if len(block_ids) > 1
        }

    def _check_copy_permissions(self, graph: _ArchiveGraph) -> None:
        if self._allowed is None:
            return
        paper_entries: dict[str, list[int]] = defaultdict(list)
        for entry_index, entry in enumerate(graph.entries):
            paper_entries[entry.paper_key].append(entry_index)
        for paper_key, member_entries in paper_entries.items():
            block_ids = {graph.entry_block[index] for index in member_entries}
            if len(block_ids) <= 1:
                continue
            protected = [
                index
                for index in member_entries
                if (graph.entries[index].receipt_id, graph.entries[index].page_index)
                not in self._allowed
            ]
            if not protected:
                continue
            victim = graph.entries[protected[0]]
            routes = []
            for block_id in sorted(block_ids)[:2]:
                representative = graph.entries[graph.blocks[block_id][0]]
                path = self._entry_route(graph, representative)
                routes.append(
                    (
                        representative.receipt_id,
                        graph.names[representative.reader_id],
                        representative.page_index,
                        tuple(path),
                    )
                )
            raise DuplicationConflictError(
                graph.names[victim.reader_id],
                victim.page_index,
                routes,
            )

    def _entry_route(self, graph: _ArchiveGraph, entry: _Entry) -> list[int]:
        """Backtrack internal links from an entry page to a receipt entry point."""
        predecessors: dict[int, int] = {}
        for other in graph.entries:
            if other.receipt_id != entry.receipt_id:
                continue
            for link in other.links:
                if link.kind == "unresolved" or link.target_index is None:
                    continue
                predecessors.setdefault(link.target_index, other.page_index)
        path = [entry.page_index]
        current = entry.page_index
        while current in predecessors:
            previous = predecessors[current]
            if previous in path:
                break
            path.append(previous)
            current = previous
        path.reverse()
        return path

    # ------------------------------------------------------------------- plan
    def _build_plan(self, graph: _ArchiveGraph) -> ArchivePlan:
        entries = tuple(
            EntryRecord(
                entry_index=entry.entry_index,
                receipt_id=entry.receipt_id,
                source_name=graph.names[entry.reader_id],
                source_page=entry.page_index,
                physical_index=graph.entry_block[entry.entry_index] + 1,
            )
            for entry in graph.entries
        )
        copied_papers = graph.split_papers
        physical_pages = [
            PhysicalPageRecord(
                physical_index=0,
                source_name=None,
                source_page=None,
                receipt_ids=tuple(),
                is_copy=False,
                is_toc=True,
            )
        ]
        for block_id in sorted(graph.blocks):
            member_entries = graph.blocks[block_id]
            representative = graph.entries[member_entries[0]]
            physical_pages.append(
                PhysicalPageRecord(
                    physical_index=block_id + 1,
                    source_name=graph.names[representative.reader_id],
                    source_page=representative.page_index,
                    receipt_ids=tuple(
                        sorted({graph.entries[index].receipt_id for index in member_entries})
                    ),
                    is_copy=representative.paper_key in copied_papers,
                )
            )

        toc_entries = tuple(
            TocEntryRecord(
                title=title,
                receipt_id=spec.receipt_id,
                physical_index=self._resolve_destination(graph, spec, target) + 1,
            )
            for spec in self._specs
            for title, target in spec.destinations
        )
        jumps = tuple(self._build_jumps(graph))
        return ArchivePlan(
            receipt_ids=tuple(spec.receipt_id for spec in self._specs),
            entries=entries,
            physical_pages=tuple(physical_pages),
            toc_entries=toc_entries,
            jumps=jumps,
            graph=graph,
        )

    def _build_jumps(self, graph: _ArchiveGraph) -> Iterable[JumpRecord]:
        for block_id in sorted(graph.blocks):
            owner = graph.entries[graph.blocks[block_id][0]]
            for link in owner.links:
                if link.kind == "unresolved" or link.target_index is None:
                    continue
                target_entry_index = graph.entry_by_occurrence.get(
                    (owner.receipt_id, link.target_index)
                )
                if target_entry_index is None:
                    continue
                target_entry = graph.entries[target_entry_index]
                target_block = graph.entry_block[target_entry_index]
                target_members = graph.blocks[target_block]
                yield JumpRecord(
                    source_physical_index=block_id + 1,
                    source_receipt_ids=tuple(
                        sorted({graph.entries[i].receipt_id for i in graph.blocks[block_id]})
                    ),
                    source_name=graph.names[owner.reader_id],
                    source_page=owner.page_index,
                    slot=link.slot,
                    kind=link.kind,
                    target_physical_index=target_block + 1,
                    target_receipt_ids=tuple(
                        sorted({graph.entries[i].receipt_id for i in target_members})
                    ),
                    target_name=graph.names[target_entry.reader_id],
                    target_page=target_entry.page_index,
                )

    # ------------------------------------------------------------- link reading
    def _read_links(
        self, graph: _ArchiveGraph, reader_id: int, page: PageObject
    ) -> tuple[_LinkSlot, ...]:
        records: list[_LinkSlot] = []
        annotations = page.get("/Annots")
        if annotations is None:
            return ()
        slot = 0
        for annotation in annotations.get_object():
            link = annotation.get_object()
            if not isinstance(link, DictionaryObject) or link.get("/Subtype") != "/Link":
                continue
            holder, key = self._goto_holder(link)
            if holder is None:
                continue
            record = self._read_link_value(graph, reader_id, holder[key])
            if record is None:
                records.append(_LinkSlot(slot, "unresolved", None, None))
            else:
                kind, target_index, name = record
                records.append(_LinkSlot(slot, kind, target_index, name))
            slot += 1
        return tuple(records)

    @staticmethod
    def _goto_holder(link: DictionaryObject) -> tuple[DictionaryObject | None, str | None]:
        if "/Dest" in link:
            return link, "/Dest"
        action = link.get("/A")
        if isinstance(action, IndirectObject):
            action = action.get_object()
        if isinstance(action, DictionaryObject) and action.get("/S") == "/GoTo":
            return action, "/D"
        return None, None

    def _read_link_value(
        self, graph: _ArchiveGraph, reader_id: int, value: Any
    ) -> tuple[str, int | None, str | None] | None:
        if isinstance(value, TextStringObject):
            return "named", self._named_target_index(graph, reader_id, str(value)), str(value)
        if isinstance(value, ArrayObject) and value:
            return "direct", self._direct_target_index(graph, reader_id, value[0]), None
        return None

    def _named_target_index(
        self, graph: _ArchiveGraph, reader_id: int, name: str
    ) -> int | None:
        destination = graph.readers[reader_id].named_destinations.get(name)
        if destination is None or destination.page is None:
            return None
        return self._direct_target_index(graph, reader_id, destination.page)

    def _direct_target_index(
        self, graph: _ArchiveGraph, reader_id: int, page_ref: Any
    ) -> int | None:
        if isinstance(page_ref, bool):
            return None
        if isinstance(page_ref, int):
            return page_ref if 0 <= page_ref < len(graph.readers[reader_id].pages) else None
        if isinstance(page_ref, DictionaryObject):
            page_ref = page_ref.indirect_reference
        if isinstance(page_ref, IndirectObject):
            return graph.page_index_by_id[reader_id].get(page_ref.idnum)
        return None

    # --------------------------------------------------------- destination input
    def _resolve_destination(
        self,
        graph: _ArchiveGraph,
        spec: ReceiptSpec,
        target: DestinationInput,
    ) -> int:
        reader_id = self._reader_id_of(graph, spec)
        reader = graph.readers[reader_id]
        if isinstance(target, bool):
            raise TypeError("boolean is not a valid page destination")
        if isinstance(target, int):
            page_index = target
        elif isinstance(target, str):
            destination = reader.named_destinations.get(target)
            if destination is None or destination.page is None:
                raise KeyError(
                    f"receipt {spec.receipt_id!r}: unknown named destination {target!r}"
                )
            resolved = self._direct_target_index(graph, reader_id, destination.page)
            if resolved is None:
                raise KeyError(
                    f"receipt {spec.receipt_id!r}: named destination {target!r} "
                    "does not point to a page"
                )
            page_index = resolved
        else:
            page_object = target.get_object() if isinstance(target, IndirectObject) else target
            indirect = getattr(page_object, "indirect_reference", None)
            if indirect is None or indirect.idnum not in graph.page_index_by_id[reader_id]:
                raise KeyError(
                    f"receipt {spec.receipt_id!r}: destination page does not belong "
                    "to the receipt document"
                )
            page_index = graph.page_index_by_id[reader_id][indirect.idnum]

        entry_index = graph.entry_by_occurrence.get((spec.receipt_id, page_index))
        if entry_index is None:
            raise KeyError(
                f"receipt {spec.receipt_id!r}: destination page {page_index} "
                "is not part of the archived order"
            )
        return graph.entry_block[entry_index]


def build_archive_pdf(plan: ArchivePlan) -> PdfWriter:
    """Materialize an :class:`ArchivePlan` into a :class:`PdfWriter`.

    The source documents are opened read-only and never modified. Every
    internal GoTo link is rewritten to the physical copy reached from the
    receipt owning the link; named destinations of split pages are registered
    under unique names so same-named targets never collide.
    """
    graph = plan.graph
    writer = PdfWriter()
    writer.add_blank_page(width=_TOC_WIDTH, height=_TOC_HEIGHT)

    new_pages: list[PageObject] = []
    for block_id in sorted(graph.blocks):
        owner = graph.entries[graph.blocks[block_id][0]]
        reader = graph.readers[owner.reader_id]
        new_pages.append(writer.add_page(reader.pages[owner.page_index]))
    # add_page() registers its own link rewriter keyed by the last copied
    # source page; duplicated pages would all be redirected to that last copy.
    # The archive rewrites every link per copy below, so disable that pass.
    writer._unresolved_links.clear()

    for block_id in sorted(graph.blocks):
        _rewrite_block_links(plan, writer, new_pages[block_id], block_id)

    _build_toc(plan, writer)
    _build_outline(plan, writer)
    return writer


def _rewrite_block_links(
    plan: ArchivePlan, writer: PdfWriter, new_page: PageObject, block_id: int
) -> None:
    graph = plan.graph
    owner = graph.entries[graph.blocks[block_id][0]]
    annotations = new_page.get("/Annots")
    if annotations is None:
        return
    resolved_annotations = ArrayObject()
    goto_index = 0
    for raw_annotation in annotations.get_object():
        annotation = raw_annotation.get_object()
        if not (
            isinstance(annotation, DictionaryObject)
            and annotation.get("/Subtype") == "/Link"
            and ArchivePlanner._goto_holder(annotation)[0] is not None
        ):
            # Non-link annotations and external/non-GoTo links stay untouched.
            annotation[NameObject("/P")] = new_page.indirect_reference
            resolved_annotations.append(raw_annotation)
            continue
        if goto_index >= len(owner.links):
            raise PyPdfError(
                f"Internal link count changed while archiving "
                f"{graph.names[owner.reader_id]} page {owner.page_index + 1}"
            )
        link = owner.links[goto_index]
        goto_index += 1
        if link.kind == "unresolved" or link.target_index is None:
            continue
        target_entry_index = graph.entry_by_occurrence.get(
            (owner.receipt_id, link.target_index)
        )
        if target_entry_index is None:
            # The destination page is not part of the archive; a dangling
            # internal jump would be invalid, so drop this annotation.
            continue
        target_block = graph.entry_block[target_entry_index]
        target_page = writer.pages[target_block + 1]
        holder, key = ArchivePlanner._goto_holder(annotation)
        if holder is None or key is None:
            continue
        if link.kind == "direct":
            destination = holder[key]
            if isinstance(destination, ArrayObject) and destination:
                destination[0] = target_page.indirect_reference
        else:
            source_name = link.name or ""
            registry_key = (owner.reader_id, source_name, target_block)
            registered = graph.named_registry.get(registry_key)
            if registered is None:
                registered = _register_named_destination(
                    graph, writer, source_name, owner, target_block, target_page
                )
                graph.named_registry[registry_key] = registered
            holder[NameObject(key)] = TextStringObject(registered)
        annotation[NameObject("/P")] = new_page.indirect_reference
        resolved_annotations.append(raw_annotation)
    if goto_index != len(owner.links):
        raise PyPdfError(
            f"Internal link count changed while archiving "
            f"{graph.names[owner.reader_id]} page {owner.page_index + 1}"
        )
    new_page[NameObject("/Annots")] = resolved_annotations


def _register_named_destination(
    graph: _ArchiveGraph,
    writer: PdfWriter,
    source_name: str,
    link_owner: _Entry,
    target_block: int,
    target_page: PageObject,
) -> str:
    dest_array = _named_dest_array(graph, link_owner, source_name, target_page)
    receipt_id = link_owner.receipt_id
    if source_name and source_name not in graph.used_named_names:
        registered = source_name
    else:
        registered = f"{source_name}#{receipt_id}"
        suffix = 1
        while registered in graph.used_named_names:
            registered = f"{source_name}#{receipt_id}-{suffix}"
            suffix += 1
    writer.add_named_destination_array(
        TextStringObject(registered),
        writer._add_object(dest_array),
    )
    graph.used_named_names.add(registered)
    return registered


def _named_dest_array(
    graph: _ArchiveGraph, link_owner: _Entry, name: str, target_page: PageObject
) -> ArrayObject:
    # The name is defined in the link owner's own document, so its fit
    # parameters are read there even when the target copy is shared.
    destination = graph.readers[link_owner.reader_id].named_destinations.get(name)
    if destination is not None:
        tail = list(destination.dest_array[1:])
    else:
        tail = [NameObject("/Fit")]
    return ArrayObject([target_page.indirect_reference, *tail])


def _effective_toc_entries(plan: ArchivePlan) -> tuple[TocEntryRecord, ...]:
    if plan.toc_entries:
        return plan.toc_entries
    graph = plan.graph
    fallback = []
    for spec in graph.specs:
        entry_index = graph.entry_by_occurrence[(spec.receipt_id, spec.conclusion)]
        fallback.append(
            TocEntryRecord(
                title=spec.receipt_id,
                receipt_id=spec.receipt_id,
                physical_index=graph.entry_block[entry_index] + 1,
            )
        )
    return tuple(fallback)


def _build_toc(plan: ArchivePlan, writer: PdfWriter) -> None:
    for line, entry in enumerate(_effective_toc_entries(plan)):
        top = _TOC_TOP - line * _TOC_LINE_HEIGHT
        rect = (_TOC_LEFT, top - _TOC_LINE_DEPTH, _TOC_RIGHT, top)
        writer.add_annotation(
            page_number=0,
            annotation=Link(rect=rect, target_page_index=entry.physical_index),
        )


def _build_outline(plan: ArchivePlan, writer: PdfWriter) -> None:
    graph = plan.graph
    by_receipt: dict[str, list[TocEntryRecord]] = defaultdict(list)
    for entry in plan.toc_entries:
        by_receipt[entry.receipt_id].append(entry)
    for spec in graph.specs:
        entries = by_receipt.get(spec.receipt_id)
        if entries:
            parent = writer.add_outline_item(
                title=spec.receipt_id,
                page_number=entries[0].physical_index,
            )
            for entry in entries:
                writer.add_outline_item(
                    title=entry.title,
                    page_number=entry.physical_index,
                    parent=parent,
                )
        else:
            # Fall back to the receipt's conclusion page so every receipt is
            # reachable from the outline even without explicit destinations.
            entry_index = graph.entry_by_occurrence[(spec.receipt_id, spec.conclusion)]
            writer.add_outline_item(
                title=spec.receipt_id,
                page_number=graph.entry_block[entry_index] + 1,
            )


__all__ = [
    "ArchivePlan",
    "ArchivePlanner",
    "DuplicationConflictError",
    "EntryRecord",
    "JumpRecord",
    "PhysicalPageRecord",
    "ReceiptSpec",
    "SourceRef",
    "TocEntryRecord",
    "build_archive_pdf",
    "paper_fingerprint",
]
