"""
Rebuild a PDF handover package according to an approval sheet.

A supplier handover package may expose the same attachment through several
entries at once: the embedded-files name tree of the document catalog, file
attachment annotations (the paperclip shown on a page) and the associated
files (/AF) of the document or of individual pages.  When an attachment
stream is revoked, every entry that still delivers it has to be disposed of:
the entry is either closed or its revoked reader path (/F or /UF of the file
specification's /EF dictionary) receives an approved replacement.

:func:`build_handover_package` applies an :class:`ApprovalSheet` to a
readable, unencrypted PDF and produces a new, completely written-out PDF
file together with a manifest that maps every original entry to the objects
the corresponding entry of the new package actually reads.

All positions mentioned by an approval sheet are interpreted against the
original document.  In particular, removing an array element never changes
which element a later approval of the same sheet refers to.  The original
document is never modified and stays usable for further approval sheets,
including after a rejected sheet.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from io import BytesIO
from pathlib import Path
from typing import IO, Any, cast

from ._reader import PdfReader
from ._writer import PdfWriter
from .errors import PyPdfError
from .generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    IndirectObject,
    NameObject,
    NullObject,
    StreamObject,
)

__all__ = [
    "AnnotationEntry",
    "ApprovalSheet",
    "AssociatedFileEntry",
    "CatalogEntry",
    "EntryAction",
    "EntryApproval",
    "EntryLocator",
    "HandoverError",
    "HandoverResult",
    "ManifestEntry",
    "StreamReference",
    "build_handover_package",
]


class HandoverError(PyPdfError):
    """
    Raised when an approval sheet cannot be turned into a new handover package.

    The ``problems`` attribute lists every problem that was found; each
    problem points at the original reference location it concerns.  No output
    is produced when this error is raised.
    """

    def __init__(self, problems: str | list[str] | tuple[str, ...]) -> None:
        if isinstance(problems, str):
            problems = (problems,)
        self.problems = tuple(problems)
        super().__init__(
            "the approval sheet was rejected; no handover package was produced:\n"
            + "\n".join(f"- {problem}" for problem in self.problems)
        )


@dataclass(frozen=True)
class StreamReference:
    """Identify an indirect object of a PDF by object number and generation number."""

    idnum: int
    generation: int = 0

    def __str__(self) -> str:
        return f"{self.idnum} {self.generation} R"


@dataclass(frozen=True)
class CatalogEntry:
    """
    Locate an entry of the document's embedded-files name tree.

    Attributes:
        key: The name-tree key of the entry.
        leaf: Object and generation number of the leaf name-tree node that
            holds the key in the original document.  ``None`` matches the key
            wherever it appears, provided it appears in exactly one leaf.

    """

    key: str
    leaf: StreamReference | None = None


@dataclass(frozen=True)
class AnnotationEntry:
    """
    Locate a file attachment annotation (paperclip) on a page.

    Both attributes are 0-based positions in the original document:
    ``page`` is the page index and ``annotation`` is the index in the page's
    /Annots array.
    """

    page: int
    annotation: int


@dataclass(frozen=True)
class AssociatedFileEntry:
    """
    Locate an element of an associated-files (/AF) array.

    ``page`` is ``None`` for the document-level /AF array or the 0-based page
    index for a page-level /AF array.  ``index`` is the 0-based position in
    that array in the original document.
    """

    page: int | None
    index: int


EntryLocator = CatalogEntry | AnnotationEntry | AssociatedFileEntry


class EntryAction(str, Enum):
    """The disposition a single entry receives from an approval sheet."""

    CLOSE = "close"
    """Remove the entry from the new package."""

    REPLACE = "replace"
    """Deliver approved replacement content through the entry's revoked reader path."""

    KEEP = "keep"
    """Explicitly approve the entry to be delivered unchanged."""


@dataclass(frozen=True)
class EntryApproval:
    """
    The disposition of one entry of the original document.

    ``replacement`` holds the approved content for ``EntryAction.REPLACE`` and
    must not be given for the other actions.  A replacement only substitutes
    the reader path (/F or /UF of the entry's /EF dictionary) that points to a
    revoked stream; the other path keeps its original name, content and usage.
    """

    locator: EntryLocator
    action: EntryAction
    replacement: bytes | None = None

    def __post_init__(self) -> None:
        action = EntryAction(self.action)
        object.__setattr__(self, "action", action)
        replacement = self.replacement
        if isinstance(replacement, str):
            replacement = replacement.encode("utf-8")
            object.__setattr__(self, "replacement", replacement)
        if action is EntryAction.REPLACE and replacement is None:
            raise ValueError("a replace approval requires replacement content")
        if action is not EntryAction.REPLACE and replacement is not None:
            raise ValueError("replacement content is only meaningful for a replace approval")


@dataclass(frozen=True)
class ApprovalSheet:
    """
    An approval sheet for rebuilding a handover package.

    Attributes:
        revoked_streams: The original attachment streams that are withdrawn,
            identified by object number and generation number.
        approvals: The disposition of individual entries.  Every entry of the
            document that still delivers a revoked stream must be disposed of
            by exactly one approval; entries that do not touch a revoked
            stream are kept unless the sheet says otherwise.

    """

    revoked_streams: tuple[StreamReference, ...] = ()
    approvals: tuple[EntryApproval, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "revoked_streams", tuple(self.revoked_streams))
        object.__setattr__(self, "approvals", tuple(self.approvals))


@dataclass(frozen=True)
class ManifestEntry:
    """
    The correspondence between an original entry and the new package.

    Attributes:
        locator: The position of the entry in the original document.  Closed
            entries keep their original position here so they can be traced
            back.
        action: ``"closed"``, ``"replaced"`` or ``"kept"``.
        filespec: The FileSpec object of the original entry, if it was an
            indirect object.
        original_streams: The objects the entry's /EF dictionary delivered
            through the /F and /UF reader paths in the original document.
        product_filespec: The FileSpec object the entry reads in the new
            package; ``None`` for closed entries.
        product_streams: The objects the entry's /F and /UF reader paths
            actually read in the new package; both ``None`` for closed
            entries.

    """

    locator: EntryLocator
    action: str
    filespec: StreamReference | None
    original_streams: dict[str, StreamReference | None]
    product_filespec: StreamReference | None
    product_streams: dict[str, StreamReference | None]


@dataclass(frozen=True)
class HandoverResult:
    """
    The outcome of :func:`build_handover_package`.

    ``stream`` holds the new, completely written-out PDF package and
    ``manifest`` maps every entry of the original document to the objects the
    corresponding entry of the new package actually reads.
    """

    stream: BytesIO
    manifest: tuple[ManifestEntry, ...]

    @property
    def pdf_bytes(self) -> bytes:
        """The new handover package as bytes."""
        return self.stream.getvalue()

    def write(self, target: str | Path | IO[bytes]) -> None:
        """Write the new handover package to a path or binary file object."""
        data = self.pdf_bytes
        if isinstance(target, (str, Path)):
            Path(target).write_bytes(data)
        else:
            target.write(data)


_EF_KEYS = ("/F", "/UF")


class _Entry:
    """An attachment entry of the original document and its disposition."""

    def __init__(
        self,
        locator: EntryLocator,
        filespec_ref: IndirectObject | None,
        filespec: DictionaryObject | None,
        container: tuple[Any, ...],
        position: int,
        leaf_path: tuple[Any, ...] | None = None,
        annotation: DictionaryObject | None = None,
    ) -> None:
        self.locator = locator
        self.filespec_ref = filespec_ref
        self.filespec = filespec
        ef = _dereference(filespec.get("/EF")) if filespec is not None else None
        self.ef = ef if isinstance(ef, DictionaryObject) else None
        # Identifies the container (name-tree leaf, /AF array, /Annots array)
        # and the 0-based position of the entry within it.
        self.container = container
        self.position = position
        # Path of dictionary keys / array indices from the document catalog to
        # the name-tree leaf holding this entry (catalog entries only).
        self.leaf_path = leaf_path
        # The annotation dictionary of a file attachment entry.
        self.annotation = annotation
        self.action = "kept"
        self.replace_key: str | None = None
        self.replacement: bytes | None = None
        # Position of the entry within its container in the new package.
        self.product_position: int | None = position


def _dereference(value: Any) -> Any:
    if isinstance(value, IndirectObject):
        return value.get_object()
    return value


def _resolve_filespec(
    value: Any,
) -> tuple[IndirectObject | None, DictionaryObject | None]:
    ref = value if isinstance(value, IndirectObject) else None
    obj = _dereference(value)
    return ref, obj if isinstance(obj, DictionaryObject) else None


def _walk_name_tree(start: Any, path: tuple[Any, ...]) -> Any:
    """Yield (path, node reference, names array) for each node holding /Names."""
    visited: set[int] = set()
    pending = [(start, path)]
    while pending:
        node_value, node_path = pending.pop(0)
        node_ref = node_value if isinstance(node_value, IndirectObject) else None
        node = _dereference(node_value)
        if not isinstance(node, DictionaryObject) or id(node) in visited:
            continue
        visited.add(id(node))
        kids = _dereference(node.get("/Kids"))
        if isinstance(kids, ArrayObject):
            for index, kid in enumerate(kids):
                pending.append((kid, (*node_path, "/Kids", index)))
        names = _dereference(node.get("/Names"))
        if isinstance(names, ArrayObject):
            yield node_path, node_ref, names


def _enumerate_entries(
    reader: PdfReader,
) -> tuple[list[_Entry], dict[tuple[Any, ...], dict[int, int]]]:
    """Find every catalog, annotation and associated-file entry of the document."""
    entries: list[_Entry] = []
    containers: dict[tuple[Any, ...], dict[int, int]] = {}

    def add(entry: _Entry) -> None:
        containers.setdefault(entry.container, {})[entry.position] = len(entries)
        entries.append(entry)

    root = reader.root_object
    names_dict = _dereference(root.get("/Names"))
    if isinstance(names_dict, DictionaryObject):
        ef_root = names_dict.get("/EmbeddedFiles")
        if ef_root is not None:
            for leaf_path, leaf_ref, names in _walk_name_tree(ef_root, ("/Names", "/EmbeddedFiles")):
                leaf = StreamReference(leaf_ref.idnum, leaf_ref.generation) if leaf_ref is not None else None
                for pair in range(len(names) // 2):
                    ref, filespec = _resolve_filespec(names[2 * pair + 1])
                    add(
                        _Entry(
                            locator=CatalogEntry(key=str(names[2 * pair]), leaf=leaf),
                            filespec_ref=ref,
                            filespec=filespec,
                            container=("leaf", leaf_path),
                            position=pair,
                            leaf_path=leaf_path,
                        )
                    )
    document_af = _dereference(root.get("/AF"))
    if isinstance(document_af, ArrayObject):
        for index, value in enumerate(document_af):
            ref, filespec = _resolve_filespec(value)
            add(
                _Entry(
                    locator=AssociatedFileEntry(page=None, index=index),
                    filespec_ref=ref,
                    filespec=filespec,
                    container=("document_af",),
                    position=index,
                )
            )
    for page_index, page in enumerate(reader.pages):
        page_af = _dereference(page.get("/AF"))
        if isinstance(page_af, ArrayObject):
            for index, value in enumerate(page_af):
                ref, filespec = _resolve_filespec(value)
                add(
                    _Entry(
                        locator=AssociatedFileEntry(page=page_index, index=index),
                        filespec_ref=ref,
                        filespec=filespec,
                        container=("page_af", page_index),
                        position=index,
                    )
                )
        annots = _dereference(page.get("/Annots"))
        if isinstance(annots, ArrayObject):
            for index, annot_value in enumerate(annots):
                annot = _dereference(annot_value)
                if not isinstance(annot, DictionaryObject):
                    continue
                if annot.get("/Subtype") != "/FileAttachment":
                    continue
                if "/FS" not in annot:
                    continue
                ref, filespec = _resolve_filespec(annot.get("/FS"))
                add(
                    _Entry(
                        locator=AnnotationEntry(page=page_index, annotation=index),
                        filespec_ref=ref,
                        filespec=filespec,
                        container=("annots", page_index),
                        position=index,
                        annotation=annot,
                    )
                )
    return entries, containers


def _describe_locator(locator: EntryLocator) -> str:
    if isinstance(locator, CatalogEntry):
        leaf = f" in leaf {locator.leaf}" if locator.leaf is not None else ""
        return f"catalog entry {locator.key!r}{leaf}"
    if isinstance(locator, AnnotationEntry):
        return f"annotation {locator.annotation} on page {locator.page}"
    where = "the document" if locator.page is None else f"page {locator.page}"
    return f"associated file {locator.index} of {where}"


def _find_entry(entries: list[_Entry], locator: EntryLocator) -> _Entry | None:
    for entry in entries:
        if entry.locator == locator:
            return entry
    if isinstance(locator, CatalogEntry) and locator.leaf is None:
        matches = [
            entry for entry in entries if isinstance(entry.locator, CatalogEntry) and entry.locator.key == locator.key
        ]
        if len(matches) == 1:
            return matches[0]
    return None


def _revoked_paths(entry: _Entry, revoked: set[tuple[int, int]]) -> list[str]:
    """The /EF reader paths of the entry that point to a revoked stream."""
    if entry.ef is None:
        return []
    return [
        key
        for key in _EF_KEYS
        if isinstance(entry.ef.raw_get(key), IndirectObject)
        and (entry.ef.raw_get(key).idnum, entry.ef.raw_get(key).generation) in revoked
    ]


def _replay_path(root: DictionaryObject, path: tuple[Any, ...]) -> Any:
    """Follow a path of dictionary keys / array indices, resolving references."""
    obj: Any = root
    for step in path:
        obj = _dereference(obj)
        obj = obj[step]
    return _dereference(obj)


def _build_replacement_filespec(writer: PdfWriter, entry: _Entry) -> IndirectObject:
    """Create a FileSpec that delivers the approved content through the revoked path."""
    assert entry.ef is not None
    assert entry.filespec is not None
    stream = DecodedStreamObject()
    stream.set_data(entry.replacement or b"")
    stream[NameObject("/Type")] = NameObject("/EmbeddedFile")
    old_stream = _dereference(entry.ef.get(entry.replace_key))
    if isinstance(old_stream, StreamObject) and "/Subtype" in old_stream:
        stream[NameObject("/Subtype")] = old_stream.raw_get("/Subtype")
    stream_ref = writer._add_object(stream)
    new_ef = DictionaryObject()
    for key, value in entry.ef.items():
        if key == entry.replace_key:
            new_ef[NameObject(key)] = stream_ref
        else:
            new_ef[NameObject(key)] = value.clone(writer)
    ef_ref = writer._add_object(new_ef)
    new_filespec = DictionaryObject()
    for key, value in entry.filespec.items():
        if key == "/EF":
            new_filespec[NameObject(key)] = ef_ref
        else:
            new_filespec[NameObject(key)] = value.clone(writer)
    return writer._add_object(new_filespec)


def _build_replacement_annotation(
    writer: PdfWriter, annotation: DictionaryObject, filespec_ref: IndirectObject
) -> IndirectObject:
    """Create a copy of a file attachment annotation with a new FileSpec."""
    new_annotation = DictionaryObject()
    for key, value in annotation.items():
        if key == "/FS":
            continue
        new_annotation[NameObject(key)] = value.clone(writer)
    new_annotation[NameObject("/FS")] = filespec_ref
    return writer._add_object(new_annotation)


def _rebuild_array(
    original: ArrayObject,
    positions: dict[int, int],
    entries: list[_Entry],
    replacement_values: dict[int, IndirectObject],
) -> ArrayObject:
    """Rebuild an /AF or /Annots array, applying close/replace dispositions.

    Positions always refer to the original array, so a removed element never
    changes which element another disposition of the same sheet refers to.
    """
    rebuilt = ArrayObject()
    for position in range(len(original)):
        entry_index = positions.get(position)
        entry = entries[entry_index] if entry_index is not None else None
        if entry is not None and entry.action == "closed":
            continue
        value = original[position]
        if entry is not None and entry.action == "replaced":
            assert entry_index is not None
            value = replacement_values[entry_index]
        if entry is not None:
            entry.product_position = len(rebuilt)
        rebuilt.append(value)
    return rebuilt


def _rebuild_names(
    original: ArrayObject,
    positions: dict[int, int],
    entries: list[_Entry],
    replacement_values: dict[int, IndirectObject],
) -> ArrayObject:
    """Rebuild the /Names array of a name-tree leaf (key/value pairs)."""
    rebuilt = ArrayObject()
    for pair in range(len(original) // 2):
        entry_index = positions.get(pair)
        entry = entries[entry_index] if entry_index is not None else None
        if entry is not None and entry.action == "closed":
            continue
        value = original[2 * pair + 1]
        if entry is not None and entry.action == "replaced":
            assert entry_index is not None
            value = replacement_values[entry_index]
        if entry is not None:
            entry.product_position = len(rebuilt) // 2
        rebuilt.append(original[2 * pair])
        rebuilt.append(value)
    return rebuilt


def _inspect_product_graph(
    writer: PdfWriter, translated: dict[int, int], watched: set[int]
) -> tuple[set[int], list[tuple[str, int]]]:
    """
    Collect the objects reachable from the document roots of the writer.

    Returns the reachable object numbers and, for every watched object number,
    the locations that still reference it (paths are annotated with the
    original object numbers where known).
    """
    reachable: set[int] = set()
    incidents: list[tuple[str, int]] = []
    visited: set[int] = set()
    reverse = {new: old for old, new in translated.items()}
    stack: list[tuple[Any, str]] = []
    root_ref = getattr(writer._root_object, "indirect_reference", None)
    if root_ref is not None:
        stack.append((root_ref, "/Root"))
    else:
        stack.append((writer._root_object, "/Root"))
    if writer._info_obj is not None:
        stack.append((writer._info_obj, "/Info"))
    while stack:
        obj, path = stack.pop()
        if isinstance(obj, IndirectObject):
            reachable.add(obj.idnum)
            if obj.idnum in watched:
                incidents.append((path, obj.idnum))
            target = writer._objects[obj.idnum - 1] if 0 < obj.idnum <= len(writer._objects) else None
            if target is None:
                continue
            original = reverse.get(obj.idnum)
            label = f"{original} R" if original is not None else f"object {obj.idnum}"
            obj = target
            path = f"{path} -> {label}"
        if id(obj) in visited:
            continue
        visited.add(id(obj))
        if isinstance(obj, DictionaryObject):
            for key, value in obj.items():
                stack.append((value, f"{path} {key}"))
        elif isinstance(obj, ArrayObject):
            for index, value in enumerate(obj):
                stack.append((value, f"{path}[{index}]"))
    return reachable, incidents


def _product_filespec_value(product: PdfReader, entry: _Entry) -> Any:
    """Read what the entry of the new package points at, at its new position."""
    locator = entry.locator
    if isinstance(locator, CatalogEntry):
        assert entry.leaf_path is not None
        leaf = _replay_path(product.root_object, entry.leaf_path)
        names = _dereference(leaf.get("/Names"))
        assert entry.product_position is not None
        return names[2 * entry.product_position + 1]
    if isinstance(locator, AssociatedFileEntry):
        parent = product.root_object if locator.page is None else product.pages[locator.page]
        array = _dereference(parent.get("/AF"))
        return array[entry.product_position]
    annots = _dereference(product.pages[locator.page].get("/Annots"))
    annotation = _dereference(annots[entry.product_position])
    return annotation.get("/FS") if isinstance(annotation, DictionaryObject) else None


def _stream_reference(value: Any) -> StreamReference | None:
    if isinstance(value, IndirectObject):
        return StreamReference(value.idnum, value.generation)
    return None


def _validate_sheet(
    reader: PdfReader,
    sheet: ApprovalSheet,
    entries: list[_Entry],
    revoked: set[tuple[int, int]],
) -> None:
    """
    Check the approval sheet against the original document.

    Sets the disposition of every entry.  Raises HandoverError listing every
    problem with its original reference location if the sheet cannot be
    applied.
    """
    problems: list[str] = []
    for ref in sheet.revoked_streams:
        obj = reader.get_object(IndirectObject(ref.idnum, ref.generation, reader))
        if obj is None or isinstance(obj, NullObject):
            problems.append(f"revoked stream {ref} does not exist")
        elif not isinstance(obj, StreamObject):
            problems.append(f"revoked object {ref} is not a stream")

    # Match every approval to its entry; positions are interpreted against
    # the original document, so approvals never influence each other here.
    dispositions: dict[int, EntryApproval] = {}
    for approval in sheet.approvals:
        entry = _find_entry(entries, approval.locator)
        if entry is None:
            problems.append(f"no entry found at {_describe_locator(approval.locator)}")
            continue
        index = entries.index(entry)
        previous = dispositions.get(index)
        if previous is not None:
            if previous.action != approval.action or previous.replacement != approval.replacement:
                problems.append(f"conflicting approvals for {_describe_locator(entry.locator)}")
            continue
        dispositions[index] = approval

    for index, entry in enumerate(entries):
        revoked_paths = _revoked_paths(entry, revoked)
        decision = dispositions.get(index)
        if decision is None:
            if revoked_paths:
                assert entry.ef is not None
                streams = ", ".join(
                    str(
                        StreamReference(
                            entry.ef.raw_get(key).idnum,
                            entry.ef.raw_get(key).generation,
                        )
                    )
                    for key in revoked_paths
                )
                problems.append(
                    f"entry {_describe_locator(entry.locator)} still delivers "
                    f"revoked stream(s) {streams} but the sheet does not dispose of it"
                )
            continue
        if decision.action is EntryAction.KEEP:
            if revoked_paths:
                problems.append(
                    f"entry {_describe_locator(entry.locator)} is approved to keep but still delivers a revoked stream"
                )
            continue
        if decision.action is EntryAction.CLOSE:
            entry.action = "closed"
            continue
        if not revoked_paths:
            problems.append(
                f"entry {_describe_locator(entry.locator)} does not deliver a "
                "revoked stream; there is nothing to replace"
            )
            continue
        if len(revoked_paths) > 1:
            problems.append(
                f"both reader paths (/F and /UF) of entry "
                f"{_describe_locator(entry.locator)} deliver revoked streams; "
                "a single replacement is ambiguous"
            )
            continue
        entry.action = "replaced"
        entry.replace_key = revoked_paths[0]
        entry.replacement = decision.replacement

    if problems:
        raise HandoverError(problems)


def _apply_dispositions(
    writer: PdfWriter,
    entries: list[_Entry],
    containers: dict[tuple[Any, ...], dict[int, int]],
) -> None:
    """Apply the disposition of every entry to the cloned document."""
    replacement_values: dict[int, IndirectObject] = {}
    for index, entry in enumerate(entries):
        if entry.action != "replaced":
            continue
        filespec_ref = _build_replacement_filespec(writer, entry)
        if isinstance(entry.locator, AnnotationEntry):
            assert entry.annotation is not None
            replacement_values[index] = _build_replacement_annotation(writer, entry.annotation, filespec_ref)
        else:
            replacement_values[index] = filespec_ref

    for container, positions in containers.items():
        if not any(entries[entry_index].action != "kept" for entry_index in positions.values()):
            continue
        kind = container[0]
        if kind == "leaf":
            leaf = _replay_path(writer.root_object, container[1])
            names = _dereference(leaf.get("/Names"))
            leaf[NameObject("/Names")] = _rebuild_names(names, positions, entries, replacement_values)
        elif kind == "document_af":
            array = _dereference(writer.root_object.get("/AF"))
            writer.root_object[NameObject("/AF")] = _rebuild_array(array, positions, entries, replacement_values)
        elif kind == "page_af":
            page = writer.pages[container[1]]
            array = _dereference(page.get("/AF"))
            page[NameObject("/AF")] = _rebuild_array(array, positions, entries, replacement_values)
        else:  # "annots"
            page = writer.pages[container[1]]
            array = _dereference(page.get("/Annots"))
            page[NameObject("/Annots")] = _rebuild_array(array, positions, entries, replacement_values)


def _reachable_after_dispositions(writer: PdfWriter, sheet: ApprovalSheet, translated: dict[int, int]) -> set[int]:
    """
    Return the objects reachable from the document roots of the writer.

    Raises HandoverError if a revoked stream is still referenced anywhere.
    """
    revoked_new: dict[int, StreamReference] = {}
    for ref in sheet.revoked_streams:
        new_idnum = translated.get(ref.idnum)
        if new_idnum is not None:
            revoked_new[new_idnum] = ref
    reachable, incidents = _inspect_product_graph(writer, translated, set(revoked_new))
    if incidents:
        raise HandoverError(
            [f"revoked stream {revoked_new[idnum]} is still referenced at {path}" for path, idnum in incidents]
        )
    return reachable


def _build_manifest(product: PdfReader, entries: list[_Entry]) -> tuple[ManifestEntry, ...]:
    """Map every original entry to what its entry of the new package reads."""
    manifest = []
    for entry in entries:
        product_filespec = None
        product_streams: dict[str, StreamReference | None] = dict.fromkeys(_EF_KEYS)
        if entry.action != "closed":
            ref, filespec = _resolve_filespec(_product_filespec_value(product, entry))
            product_filespec = _stream_reference(ref)
            ef = _dereference(filespec.get("/EF")) if filespec is not None else None
            if isinstance(ef, DictionaryObject):
                for key in _EF_KEYS:
                    product_streams[key] = _stream_reference(ef.get(key))
        manifest.append(
            ManifestEntry(
                locator=entry.locator,
                action=entry.action,
                filespec=_stream_reference(entry.filespec_ref),
                original_streams={key: _stream_reference(entry.ef.get(key)) if entry.ef else None for key in _EF_KEYS},
                product_filespec=product_filespec,
                product_streams=product_streams,
            )
        )
    return tuple(manifest)


def build_handover_package(reader: PdfReader, sheet: ApprovalSheet) -> HandoverResult:
    """
    Build a new handover package from a readable, unencrypted PDF.

    Args:
        reader: The original document.  It is only read, never modified, and
            stays usable for further approval sheets.  Its stream must stay
            open while the package is built.
        sheet: The approval sheet to apply.

    Returns:
        A :class:`HandoverResult` with the new package and the manifest.

    Raises:
        HandoverError: If the sheet cannot be applied.  The error lists every
            problem with its original reference location; no output is
            produced in that case.

    """
    if reader.is_encrypted:
        raise HandoverError("encrypted PDF files are not supported")
    revoked = {(ref.idnum, ref.generation) for ref in sheet.revoked_streams}
    entries, containers = _enumerate_entries(reader)
    _validate_sheet(reader, sheet, entries, revoked)

    # Clone the document and apply the dispositions to the clone only.
    writer = PdfWriter()
    writer.clone_document_from_reader(reader)
    translated = cast(dict[int, int], writer._id_translated.get(id(reader), {}))
    _apply_dispositions(writer, entries, containers)

    # The revoked streams must not be reachable any more, neither through the
    # disposed entries nor through any other reference of the document.
    reachable = _reachable_after_dispositions(writer, sheet, translated)

    # Drop everything that is no longer reachable, so no object content
    # carried over from a revoked stream remains in the new package, not even
    # unreferenced.
    for index in range(len(writer._objects)):
        if writer._objects[index] is not None and (index + 1) not in reachable:
            writer._objects[index] = None

    buffer = BytesIO()
    writer.write_stream(buffer)
    buffer.seek(0)

    # Re-open the finished package and record what every entry actually reads.
    product = PdfReader(BytesIO(buffer.getvalue()))
    return HandoverResult(stream=buffer, manifest=_build_manifest(product, entries))
