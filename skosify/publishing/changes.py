# -*- coding: utf-8 -*-
"""Apply approved label changes and compute a per-change write receipt."""

from dataclasses import dataclass, field
from decimal import Decimal
from typing import List, Optional

from .index import build_collection_index, language_modes, validate_redirects
from .model import CollectionLabel, Conflict, clone_vocabulary
from .normalize import normalize_lookup_key

# Fields of a collection label that are part of the published graph.
_PUBLISHED_FIELDS = ("collection", "concept", "language", "value", "prop")

# Conflicts that can be confined to one collection.  A locked name claimed by
# another member is a local duplicate; it must not prevent a legal write in a
# different collection.  Signed-slot collisions are handled separately and
# always block the whole publication.
_SOFT_CONFLICT_CODES = {
    "locked_name",
    "locked_name_taken",
    "concept_not_member",
    "collection_missing",
}


@dataclass
class ChangeResult:
    change: str
    ticket: Optional[str]
    collections: List[str]
    concept: str
    language: str
    value: str
    status: str
    approvals: List[str] = field(default_factory=list)
    applied_collections: List[str] = field(default_factory=list)
    skipped_collections: List[str] = field(default_factory=list)
    fee: Optional[str] = None
    fee_charged: Optional[str] = "0"
    reason: Optional[str] = None
    slot: Optional[str] = None
    collisions: List[dict] = field(default_factory=list)
    slot_only_collections: List[str] = field(default_factory=list)
    already_satisfied_collections: List[str] = field(default_factory=list)

    def as_dict(self):
        return {
            "change": self.change,
            "ticket": self.ticket,
            "collections": self.collections,
            "concept": self.concept,
            "language": self.language,
            "value": self.value,
            "status": self.status,
            "approvals": self.approvals,
            "appliedCollections": self.applied_collections,
            "skippedCollections": self.skipped_collections,
            "fee": self.fee,
            "feeCharged": self.fee_charged,
            "reason": self.reason,
            "slot": self.slot,
            "collisions": self.collisions,
            "slotOnlyCollections": self.slot_only_collections,
            "alreadySatisfiedCollections": self.already_satisfied_collections,
        }


def _approval_is_approved(approval):
    return approval is not None and approval.approved is True


def select_approvals(vocab, change, collections=None):
    """Assign one approved approval to every target collection.

    An approval may cover one collection or several.  The change is usable
    only when every collection in scope is covered; otherwise there is no
    common usable approval and the existing publication must be kept.

    Returns ``(assignments, used_approvals)`` where assignments maps each
    collection to an approval URI.  Ties are resolved deterministically.
    """
    target = sorted(collections if collections is not None else change.collections)
    usable = []
    for approval_uri in sorted(change.approvals):
        approval = vocab.approvals.get(approval_uri)
        if approval is None or approval.approved is not True:
            continue
        covers = set(approval.collections)
        usable.append((approval_uri, covers))

    # Prefer approvals that cover the most target collections, then URI order.
    usable.sort(key=lambda item: (-len(item[1] & set(target)), item[0]))
    assignments = {}
    used = set()
    remaining = set(target)
    for approval_uri, covers in usable:
        covered = sorted(remaining & covers) if covers else sorted(remaining)
        if not covered:
            continue
        for collection in covered:
            assignments[collection] = approval_uri
        remaining.difference_update(covered)
        used.add(approval_uri)
    if remaining:
        return {}, []
    return assignments, sorted(used)


def _slot_value(vocab, collection, concept, language):
    locked = vocab.locked_names.get((collection, concept, language))
    if locked is not None:
        return locked.value, "locked"
    direct = vocab.collection_labels.get((collection, concept, language))
    if direct is not None and direct.prop == "pref":
        return direct.value, "collection"
    info = vocab.concepts.get(concept)
    if info is not None and info.pref.get(language):
        return sorted(info.pref[language])[0], "global"
    return None, None


def _conflicts_for_change(vocab, change, collections):
    """Return concrete conflicts without mutating the vocabulary."""
    conflicts = []
    readers = language_modes(change.language) or [
        reader.mode for reader in vocab.readers.values()
    ]
    duplicate = [
        other for other in vocab.changes
        if other.uri != change.uri
        and other.concept == change.concept
        and other.language == change.language
        and set(other.collections) & set(collections)
    ]
    for other in duplicate:
        conflicts.append(
            Conflict(
                code="concurrent_change",
                collection=sorted(set(other.collections) & set(collections))[0],
                concept=change.concept,
                key=normalize_lookup_key(change.value),
                message="more than one change writes the same collection slot",
                details={
                    "changes": sorted([change.uri, other.uri]),
                    "value": other.value,
                },
            )
        )
    for collection in collections:
        if collection not in vocab.collections:
            conflicts.append(
                Conflict(
                    code="collection_missing",
                    collection=collection,
                    concept=change.concept,
                    key=normalize_lookup_key(change.value),
                    message="change names an unknown collection",
                )
            )
            continue
        if change.concept not in vocab.collections[collection].members:
            conflicts.append(
                Conflict(
                    code="concept_not_member",
                    collection=collection,
                    concept=change.concept,
                    key=normalize_lookup_key(change.value),
                    message="change concept is not a member of the collection",
                )
            )
            continue
        current_value, current_source = _slot_value(
            vocab, collection, change.concept, change.language
        )
        if current_source == "locked" and current_value != change.value:
            conflicts.append(
                Conflict(
                    code="locked_name",
                    collection=collection,
                    concept=change.concept,
                    key=normalize_lookup_key(change.value),
                    message="the collection has a locked name in this slot",
                    details={
                        "lockedValue": current_value,
                        "requestedValue": change.value,
                    },
                )
            )
            continue

        for record in sorted(
            vocab.locked_names.values(),
            key=lambda item: (item.collection, item.concept, item.language),
        ):
            if record.collection != collection or record.language != change.language:
                continue
            if record.concept == change.concept:
                continue
            if normalize_lookup_key(record.value) == normalize_lookup_key(change.value):
                conflicts.append(
                    Conflict(
                        code="locked_name_taken",
                        collection=collection,
                        concept=record.concept,
                        key=normalize_lookup_key(change.value),
                        message=(
                            "the normalized slot is locked to another concept "
                            "in this collection"
                        ),
                        details={
                            "lockedConcept": record.concept,
                            "lockedValue": record.value,
                            "requestedConcept": change.concept,
                        },
                    )
                )
    expanded = []
    for conflict in conflicts:
        if conflict.reader is None:
            for reader in sorted(set(readers)):
                clone = Conflict(
                    code=conflict.code,
                    collection=conflict.collection,
                    reader=reader,
                    concept=conflict.concept,
                    key=conflict.key,
                    message=conflict.message,
                    details=dict(conflict.details),
                )
                expanded.append(clone)
        else:
            expanded.append(conflict)
    return expanded


def _apply_to_vocab(vocab, change, collection):
    """Apply the change to one collection.

    Returns ``(changed, exact_slot)``.  When only the global label already
    matches, no collection-specific record is created: the change is reported
    as applied but does not add a redundant per-collection overlay.
    """
    key = (collection, change.concept, change.language)
    locked = vocab.locked_names.get(key)
    if locked is not None:
        if locked.value == change.value:
            return False, True
        locked.value = change.value
        locked.source_label = change.source_label
        locked.ticket = change.ticket
        return True, True

    direct = vocab.collection_labels.get(key)
    if direct is not None and direct.prop == "pref":
        if direct.value == change.value:
            return False, True
        direct.value = change.value
        direct.source_label = change.source_label
        direct.ticket = change.ticket
        return True, True

    info = vocab.concepts.get(change.concept)
    if info is not None and info.pref.get(change.language):
        if info.pref[change.language] == [change.value]:
            return False, True

    record = CollectionLabel(
        collection=collection,
        concept=change.concept,
        language=change.language,
        value=change.value,
        prop="pref",
        source_label=change.source_label,
        ticket=change.ticket,
        approval=change.approvals[0] if change.approvals else None,
    )
    vocab.collection_labels[key] = record
    return True, True


def _collection_indexes(vocab, collections):
    indexes = {}
    conflicts = []
    for collection in sorted(collections):
        index, found = build_collection_index(vocab, collection)
        indexes[collection] = index
        conflicts.extend(found)
    return indexes, conflicts


def plan_changes(vocab, collections=None, index_all=False):
    """Validate and apply all changes, returning a plan/receipt.

    The vocabulary is copied first, so the caller can decide whether to
    commit or to keep an existing publication untouched.
    """
    target_collections = (
        sorted(collections) if collections else sorted(vocab.collections)
    )
    working = clone_vocabulary(vocab)
    results = []

    for change in sorted(working.changes, key=lambda item: item.uri):
        change_collections = [
            collection
            for collection in change.collections
            if collection in target_collections
        ]
        if not change_collections:
            results.append(
                ChangeResult(
                    change=change.uri,
                    ticket=change.ticket,
                    collections=list(change.collections),
                    concept=change.concept,
                    language=change.language,
                    value=change.value,
                    status="out_of_scope",
                    approvals=list(change.approvals),
                    reason="change does not target the requested collections",
                )
            )
            continue

        # No common usable approval is a publication-wide veto: the existing
        # issued image must remain the current generation.  The conflict is
        # reported with the exact collection, reader and concept.

        assignments, common = select_approvals(working, change, change_collections)
        missing = [
            collection for collection in change_collections
            if collection not in assignments
        ]
        if missing:
            conflicts = []
            for collection in missing:
                for mode_name in sorted(
                    {reader.mode for reader in working.readers.values()}
                ):
                    conflicts.append(
                        Conflict(
                            code="approval_missing",
                            collection=collection,
                            reader=mode_name,
                            concept=change.concept,
                            key=normalize_lookup_key(change.value),
                            message=(
                                "no approved approval applies to every target "
                                "collection"
                            ),
                            details={
                                "ticket": change.ticket,
                                "change": change.uri,
                                "approvals": list(change.approvals),
                                "targetCollections": list(change.collections),
                            },
                        )
                    )
            results.append(
                ChangeResult(
                    change=change.uri,
                    ticket=change.ticket,
                    collections=list(change.collections),
                    concept=change.concept,
                    language=change.language,
                    value=change.value,
                    status="blocked",
                    approvals=list(change.approvals),
                    skipped_collections=list(change_collections),
                    reason="no common approved approval",
                    slot=normalize_lookup_key(change.value),
                    collisions=[conflict.as_dict() for conflict in conflicts],
                )
            )
            continue

        apply_collections = list(change_collections)
        change_conflicts = _conflicts_for_change(
            working, change, apply_collections
        )
        hard_conflicts = [
            conflict for conflict in change_conflicts
            if conflict.code not in _SOFT_CONFLICT_CODES
        ]
        if hard_conflicts:
            results.append(
                ChangeResult(
                    change=change.uri,
                    ticket=change.ticket,
                    collections=list(change.collections),
                    concept=change.concept,
                    language=change.language,
                    value=change.value,
                    status="blocked",
                    approvals=list(change.approvals),
                    skipped_collections=list(change_collections),
                    reason="label slot conflict",
                    slot=normalize_lookup_key(change.value),
                    collisions=[conflict.as_dict() for conflict in hard_conflicts],
                )
            )
            continue

        soft_by_collection = {}
        for conflict in change_conflicts:
            soft_by_collection.setdefault(conflict.collection, []).append(conflict)
        conflict_collections = set(soft_by_collection)

        applied = []
        skipped = []
        slot_only = []
        already_satisfied = []
        fee_charged = Decimal("0")
        for collection in apply_collections:
            if collection in conflict_collections:
                skipped.append(collection)
                continue
            changed, exact_slot = _apply_to_vocab(working, change, collection)
            if changed:
                applied.append(collection)
                if not exact_slot:
                    slot_only.append(collection)
            else:
                skipped.append(collection)
                already_satisfied.append(collection)

        if applied:
            used_approvals = {
                assignments[collection] for collection in applied
                if collection in assignments
            }
            fee = sum(
                (
                    working.approvals[approval_uri].fee
                    for approval_uri in used_approvals
                    if working.approvals.get(approval_uri) is not None
                    and working.approvals[approval_uri].fee is not None
                ),
                Decimal("0"),
            )
            fee_charged = fee

        results.append(
            ChangeResult(
                change=change.uri,
                ticket=change.ticket,
                collections=list(change.collections),
                concept=change.concept,
                language=change.language,
                value=change.value,
                status=(
                    "applied" if applied
                    else ("skipped_conflicts" if conflict_collections else "no_change")
                ),
                approvals=list(common),
                applied_collections=sorted(applied),
                skipped_collections=sorted(skipped),
                slot_only_collections=sorted(slot_only),
                already_satisfied_collections=sorted(already_satisfied),
                fee=fee_charged.__str__(),
                fee_charged=str(fee_charged),
                reason=(
                    "confined to collections with a legal slot"
                    if conflict_collections else None
                ),
                slot=normalize_lookup_key(change.value),
                collisions=[
                    conflict.as_dict()
                    for collection in sorted(conflict_collections)
                    for conflict in soft_by_collection[collection]
                ],
            )
        )

    # Determine which collections actually changed.  Only those indexes are
    # rebuilt; every other published collection stays untouched.
    changed_collections = {
        record.collection
        for key, record in working.collection_labels.items()
        if (
            key not in vocab.collection_labels
            or any(
                getattr(record, field) != getattr(vocab.collection_labels[key], field)
                for field in _PUBLISHED_FIELDS
            )
        )
    }
    changed_collections.update(
        record.collection
        for key, record in working.locked_names.items()
        if (
            key not in vocab.locked_names
            or any(
                getattr(record, field) != getattr(vocab.locked_names[key], field)
                for field in _PUBLISHED_FIELDS
            )
        )
    )
    if not index_all:
        changed_collections = sorted(
            collection for collection in changed_collections
            if collection in target_collections
        )

    indexed_collections = target_collections if index_all else changed_collections
    indexes, index_conflicts = _collection_indexes(working, indexed_collections)
    for collection, index in indexes.items():
        for redirect in working.redirects:
            if redirect.collection != collection:
                continue
            index_conflicts.extend(validate_redirects(working, index))
            break

    # Attach index collisions to the change that introduced them.
    blame = {}
    for conflict in index_conflicts:
        blame.setdefault(
            (conflict.collection, conflict.key), []
        ).append(conflict)
    for result in results:
        if result.status not in ("applied", "no_change"):
            continue
        for collection in result.applied_collections:
            found = blame.get((collection, normalize_lookup_key(result.value)))
            if found:
                result.collisions.extend(item.as_dict() for item in found)

    return working, results, indexes, index_conflicts, sorted(changed_collections)
