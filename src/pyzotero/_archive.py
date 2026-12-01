"""Ingest exported Zotero data from several library branches into one archive.

Two branch libraries can export items that share item keys, and their relation
records can name a target either by its full branch address (``"branch/key"``)
or by a bare key, with a later correction record binding the bare key to one
branch. Every assertion is kept, including superseded and withdrawn ones, and
two read-only views are derived from them:

* the citation view (:meth:`Archive.citations`): the relations that can be
  followed today, for tracing citations to more books;
* the provenance view (:meth:`Archive.provenance`): the record and voucher
  behind each relation assertion, for checking which source address an intake
  relied on, even after the target has been withdrawn.

An archive document is JSON. A document names its branches and holds ordered
batches; a batch holds the records received together::

    {
      "format": "pyzotero-archive",
      "version": 1,
      "branches": ["甲", "乙"],
      "batches": [
        {
          "received": 1,
          "records": [
            {
              "key": "r1",
              "branch": "乙",
              "voucher": "v1",
              "items": [{"key": "K", "data": {"title": "..."}}],
              "relations": [
                {"predicate": "dc:replaces", "target": "乙/K"}
              ]
            }
          ]
        }
      ]
    }

A later record may carry ``corrects`` (each entry names the original record
and predicate, and binds the relation to a full address) and ``withdrawals``
(full addresses of items the branch has cancelled).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ARCHIVE_FORMAT = "pyzotero-archive"
ARCHIVE_VERSION = 1

# Zotero's built-in relation predicates, kept here for callers and tests
REPLACES_PREDICATE = "dc:replaces"
RELATION_PREDICATE = "dc:relation"


class ArchiveError(ValueError):
    """Raised when an archive document or record is malformed or inconsistent."""


@dataclass(frozen=True)
class ItemRef:
    """A branch-scoped item identifier. The same key in two branches differs."""

    branch: str
    key: str

    def __str__(self) -> str:
        return f"{self.branch}/{self.key}"


@dataclass(frozen=True)
class Item:
    """One exported item, located by its :class:`ItemRef`."""

    ref: ItemRef
    data: dict[str, Any]
    record_key: str
    received: int


@dataclass(frozen=True)
class Relation:
    """A relation assertion made by one received record.

    A bare-key target that no record has bound to a branch yet leaves
    ``target`` as ``None``; ``raw_target`` always preserves the original
    wording. A correction replaces the assertion, moving the previous version
    to the archive history and recording its address in ``corrected_from``.
    """

    predicate: str
    raw_target: str
    source_record: str
    voucher: str | None
    source: ItemRef | None
    target: ItemRef | None
    corrected_from: str | None = None
    corrected_by: str | None = None


@dataclass(frozen=True)
class Record:
    """One received record: the items it brought and the relations it asserted."""

    key: str
    branch: str | None
    voucher: str | None
    received: int
    item_refs: tuple[ItemRef, ...]
    relation_ids: tuple[int, ...]


def _as_ref(value: str | ItemRef) -> ItemRef:
    if isinstance(value, ItemRef):
        return value
    branch, sep, key = value.strip().partition("/")
    if not sep or not branch or not key:
        msg = f"Not a full branch address: {value!r}"
        raise ArchiveError(msg)
    return ItemRef(branch, key)


def _split_address(value: str) -> tuple[str | None, str]:
    """Split ``"branch/key"`` into ``("branch", "key")``; bare keys give ``(None, key)``."""
    branch, sep, key = value.strip().partition("/")
    if sep:
        return branch, key
    return None, branch


class Archive:
    """Accumulates branch exports and answers citation and provenance queries.

    Build one with :func:`load_archive`, or instantiate directly and call
    :meth:`ingest_document` / :meth:`ingest_batch` as exports arrive.
    """

    def __init__(self, branches: list[str] | tuple[str, ...]) -> None:
        if not branches:
            msg = "An archive needs at least one branch"
            raise ArchiveError(msg)
        if len(set(branches)) != len(branches):
            msg = f"Duplicate branch names: {branches}"
            raise ArchiveError(msg)
        self._branches: tuple[str, ...] = tuple(branches)
        self._items: dict[ItemRef, Item] = {}
        self._withdrawn: set[ItemRef] = set()
        self._relations: dict[int, Relation] = {}
        self._history: list[Relation] = []
        self._records: dict[str, Record] = {}
        self._next_relation_id = 0

    @property
    def branches(self) -> tuple[str, ...]:
        """The branches this archive scopes items to."""
        return self._branches

    # Ingestion -----------------------------------------------------------------

    def ingest_document(self, document: dict[str, Any]) -> None:
        """Ingest a full archive document, batch by batch in document order."""
        if document.get("format") != ARCHIVE_FORMAT:
            msg = f"Expected format {ARCHIVE_FORMAT!r}, got {document.get('format')!r}"
            raise ArchiveError(msg)
        if document.get("version") != ARCHIVE_VERSION:
            msg = (
                f"Unsupported archive version {document.get('version')!r}; "
                f"this build understands {ARCHIVE_VERSION}"
            )
            raise ArchiveError(msg)
        branches = document.get("branches")
        if tuple(branches) != self._branches:
            msg = (
                f"Document branches {branches!r} do not match {list(self._branches)!r}"
            )
            raise ArchiveError(msg)
        batches = document.get("batches")
        if not isinstance(batches, list):
            msg = "Document needs a 'batches' list"
            raise ArchiveError(msg)
        for order, batch in enumerate(batches):
            received = batch.get("received", order)
            self.ingest_batch(batch, received=received)

    def ingest_batch(
        self, batch: dict[str, Any], *, received: int | None = None
    ) -> None:
        """Ingest one batch of records received together."""
        records = batch.get("records")
        if not isinstance(records, list) or not records:
            msg = "A batch needs a non-empty 'records' list"
            raise ArchiveError(msg)
        order = received if received is not None else batch.get("received", 0)
        for record in records:
            self._ingest_record(record, int(order))

    def _check_branch(self, branch: str | None) -> None:
        if branch is not None and branch not in self._branches:
            msg = f"Unknown branch {branch!r}; known branches: {list(self._branches)}"
            raise ArchiveError(msg)

    def _ingest_record(self, raw: dict[str, Any], received: int) -> None:
        key = raw.get("key")
        if not key or not isinstance(key, str):
            msg = f"Record needs a string 'key': {raw!r}"
            raise ArchiveError(msg)
        if key in self._records:
            msg = f"Duplicate record key: {key!r}"
            raise ArchiveError(msg)
        branch = raw.get("branch")
        self._check_branch(branch)
        record_source = (
            self._resolve_address(raw["source"]) if raw.get("source") else None
        )

        item_refs: list[ItemRef] = []
        for entry in raw.get("items", []):
            item_key = entry.get("key")
            if not item_key:
                msg = f"Record {key!r} has an item without a key"
                raise ArchiveError(msg)
            item_branch = entry.get("branch", branch)
            self._check_branch(item_branch)
            if item_branch is None:
                msg = f"Item {item_key!r} in record {key!r} has no branch"
                raise ArchiveError(msg)
            ref = ItemRef(item_branch, item_key)
            if ref in self._withdrawn:
                msg = f"Item {ref} was withdrawn and cannot be re-registered by {key!r}"
                raise ArchiveError(msg)
            if ref in self._items:
                msg = f"Item {ref} is already registered by record {self._items[ref].record_key!r}"
                raise ArchiveError(msg)
            self._items[ref] = Item(
                ref=ref,
                data=entry.get("data", {}),
                record_key=key,
                received=received,
            )
            item_refs.append(ref)

        relation_ids: list[int] = []
        for raw_relation in raw.get("relations", []):
            predicate = raw_relation.get("predicate")
            if not predicate:
                msg = f"Relation in record {key!r} needs a predicate"
                raise ArchiveError(msg)
            raw_target = raw_relation.get("target")
            if not raw_target:
                msg = f"Relation {predicate!r} in record {key!r} needs a target"
                raise ArchiveError(msg)
            source = (
                self._resolve_address(raw_relation["source"])
                if raw_relation.get("source")
                else record_source
            )
            relation = Relation(
                predicate=predicate,
                raw_target=raw_target,
                source_record=key,
                voucher=raw_relation.get("voucher", raw.get("voucher")),
                source=source,
                target=self._resolve_address(raw_target),
            )
            relation_ids.append(self._store_relation(relation))
        self._records[key] = Record(
            key=key,
            branch=branch,
            voucher=raw.get("voucher"),
            received=received,
            item_refs=tuple(item_refs),
            relation_ids=tuple(relation_ids),
        )

        for correction in raw.get("corrects", []):
            self._apply_correction(correction, by_record=key, received=received)
        for withdrawal in raw.get("withdrawals", []):
            self._withdraw(withdrawal)

    def _store_relation(self, relation: Relation) -> int:
        relation_id = self._next_relation_id
        self._next_relation_id += 1
        self._relations[relation_id] = relation
        return relation_id

    def _resolve_address(self, value: str) -> ItemRef | None:
        """Resolve a target address, or return ``None`` for an unbound bare key.

        Only a full ``"branch/key"`` address binds. A bare key never binds on
        its own, even when just one branch currently holds that key: both
        branches share the same numbering, so it stays pending until a
        correction record binds it explicitly.
        """
        branch, key = _split_address(value)
        if branch is None:
            return None
        self._check_branch(branch)
        return ItemRef(branch, key)

    def _apply_correction(
        self, correction: dict[str, Any], *, by_record: str, received: int
    ) -> None:
        record_key = correction.get("record")
        record = self._records.get(record_key) if record_key else None
        if record is None:
            msg = f"Correction in {by_record!r} names unknown record {record_key!r}"
            raise ArchiveError(msg)
        predicate = correction.get("predicate")
        matches = [
            relation_id
            for relation_id in record.relation_ids
            if self._relations[relation_id].predicate == predicate
            and (
                "was" not in correction
                or self._relations[relation_id].raw_target == correction["was"]
            )
        ]
        if not matches:
            msg = (
                f"Correction in {by_record!r} finds no {predicate!r} relation "
                f"in record {record_key!r}"
            )
            raise ArchiveError(msg)
        if len(matches) > 1:
            msg = (
                f"Correction in {by_record!r} matches several relations in "
                f"record {record_key!r}; add a 'was' address to select one"
            )
            raise ArchiveError(msg)
        relation_id = matches[0]
        previous = self._relations[relation_id]
        target = self._resolve_address(correction["target"])
        if target is None:
            msg = (
                f"Correction in {by_record!r} must give a full branch address, "
                f"got {correction['target']!r}"
            )
            raise ArchiveError(msg)
        corrected = Relation(
            predicate=previous.predicate,
            raw_target=correction["target"],
            source_record=previous.source_record,
            voucher=correction.get("voucher", previous.voucher),
            source=previous.source,
            target=target,
            corrected_from=previous.raw_target,
            corrected_by=by_record,
        )
        self._history.append(previous)
        self._relations[relation_id] = corrected

    def _withdraw(self, address: str) -> None:
        ref = _as_ref(address)
        self._check_branch(ref.branch)
        if ref not in self._items:
            msg = f"Cannot withdraw unknown item {ref}"
            raise ArchiveError(msg)
        self._withdrawn.add(ref)

    # Item and record access ----------------------------------------------------

    def item(self, ref: str | ItemRef) -> Item:
        """Return the item registered at ``ref``."""
        return self._items[_as_ref(ref)]

    def record(self, key: str) -> Record:
        """Return the received record with ``key``."""
        return self._records[key]

    def is_active(self, ref: str | ItemRef) -> bool:
        """Return whether the item at ``ref`` currently exists and is not withdrawn."""
        item_ref = _as_ref(ref)
        return item_ref in self._items and item_ref not in self._withdrawn

    def items(
        self,
        *,
        branch: str | None = None,
        key: str | None = None,
        include_withdrawn: bool = False,
    ) -> list[Item]:
        """List items, optionally restricted to a branch and/or key."""
        if branch is not None:
            self._check_branch(branch)
        out = []
        for item in self._items.values():
            if branch is not None and item.ref.branch != branch:
                continue
            if key is not None and item.ref.key != key:
                continue
            if not include_withdrawn and item.ref in self._withdrawn:
                continue
            out.append(item)
        return out

    def search(self, key: str, *, include_withdrawn: bool = False) -> list[ItemRef]:
        """Return the current refs registered under ``key``, across branches.

        Withdrawn items are hidden by default, so a key that two branches once
        shared returns only the branches that still hold it.
        """
        return [
            item.ref
            for item in self.items(key=key, include_withdrawn=include_withdrawn)
        ]

    # Relation views ------------------------------------------------------------

    def _all_relations(self) -> list[Relation]:
        return [self._relations[i] for i in sorted(self._relations)]

    def relations(self, *, include_unresolved: bool = True) -> list[Relation]:
        """Return every current relation assertion in assertion order.

        Withdrawn-target edges are included: they are historical facts. Pass
        ``include_unresolved=False`` to drop bare-key edges that still await a
        binding.
        """
        relations = self._all_relations()
        if include_unresolved:
            return relations
        return [relation for relation in relations if relation.target is not None]

    def citations(self) -> list[Relation]:
        """Return the relations that can be followed today.

        An edge qualifies only when its target item has been exported and has
        not been withdrawn. Corrections never revive an edge whose target is
        withdrawn, because activity is derived from the item's current state.
        """
        return [
            relation
            for relation in self._all_relations()
            if relation.target is not None and self.is_active(relation.target)
        ]

    def provenance(self, target: str | ItemRef) -> list[Relation]:
        """Return every assertion that ever pointed at ``target``.

        The result includes corrected and withdrawn edges, each carrying its
        source record and voucher, so an intake can be traced back to the exact
        source address it relied on.
        """
        item_ref = _as_ref(target)
        current = [
            relation
            for relation in self._all_relations()
            if relation.target == item_ref
        ]
        historical = [
            relation
            for relation in self._history
            if relation.target == item_ref
            or (
                relation.target is None and relation.raw_target.strip() == str(item_ref)
            )
        ]
        return current + historical

    def history(self) -> list[Relation]:
        """Return relation versions replaced by corrections, oldest first."""
        return list(self._history)


def _read_document(document_path: Path) -> dict[str, Any]:
    try:
        document = json.loads(document_path.read_text(encoding="utf-8"))
    except FileNotFoundError as e:
        msg = f"Archive document not found: {document_path}"
        raise ArchiveError(msg) from e
    except OSError as e:
        msg = f"Could not read {document_path}: {e}"
        raise ArchiveError(msg) from e
    except json.JSONDecodeError as e:
        msg = f"{document_path} is not valid JSON: {e}"
        raise ArchiveError(msg) from e
    if not isinstance(document, dict):
        msg = f"{document_path} does not contain a JSON object"
        raise ArchiveError(msg)
    return document


def load_archive(path: str | Path) -> Archive:
    """Load an archive from a JSON file, or every ``*.json`` file in a directory.

    Directory inputs are merged in filename order; each file must be a full
    archive document naming the same branches. Everything is read from the
    local filesystem, so no running Zotero instance is needed.
    """
    archive_path = Path(path)
    if archive_path.is_dir():
        documents = sorted(archive_path.glob("*.json"))
        if not documents:
            msg = f"No JSON documents found in {archive_path}"
            raise ArchiveError(msg)
    else:
        documents = [archive_path]
    first_document = _read_document(documents[0])
    branches = first_document.get("branches")
    if not isinstance(branches, list) or not branches:
        msg = f"{documents[0]} needs a non-empty 'branches' list"
        raise ArchiveError(msg)
    archive = Archive(branches)
    archive.ingest_document(first_document)
    for document_path in documents[1:]:
        archive.ingest_document(_read_document(document_path))
    return archive
