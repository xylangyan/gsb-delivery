"""Independent re-verification of clearance decisions and manifests.

Every check here goes through exact pycountry field lookups
(:meth:`Database.get`); the fuzzy ``lookup()`` helper is never used.
The verifier accepts plain dictionaries so that a manifest persisted to
disk can be re-checked without the live :class:`WorkOrder`.
"""

from __future__ import annotations

from typing import Iterable, Optional

import pycountry

from clearance.engine import (
    KNOWN_FIELDS,
    Desk,
    ManifestEntry,
    NEW_DESK,
    OLD_DESK,
    exact_record,
    record_identity,
)

DESKS = (OLD_DESK, NEW_DESK)


def _as_dict(entry: ManifestEntry | dict) -> dict:
    if hasattr(entry, "as_dict"):
        return entry.as_dict()
    return dict(entry)


def verify_book_identity(entry: dict) -> list[str]:
    """The book's pinned record must exist under its exact field."""
    errors: list[str] = []
    record = exact_record(entry["original_field"], entry["original_value"])
    if record is None:
        errors.append(
            f"{entry['book_id']}: original language "
            f"{entry['original_field']}={entry['original_value']!r} has no "
            "exact pycountry record"
        )
    elif record.alpha_3 != entry["record_alpha_3"]:
        errors.append(
            f"{entry['book_id']}: original field resolves to "
            f"{record.alpha_3}, manifest claims {entry['record_alpha_3']}"
        )
    return errors


def verify_card_entry(entry: dict, desk: Desk) -> list[str]:
    errors: list[str] = []
    if entry["card_field"] not in KNOWN_FIELDS:
        errors.append(
            f"{entry['book_id']}: unknown card field "
            f"{entry['card_field']!r}"
        )
        return errors
    record = exact_record(entry["card_field"], entry["card_value"])
    if record is None:
        errors.append(
            f"{entry['book_id']}: card {entry['card_id']} fails exact "
            f"validation on {entry['card_field']}={entry['card_value']!r}"
        )
        return errors
    if not desk.accepts(record):
        errors.append(
            f"{entry['book_id']}: card {entry['card_id']} record "
            f"{record.alpha_3} carries no field queried by desk "
            f"{desk.desk_id} ({desk.queried_fields})"
        )
    if entry["record_alpha_3"] != record_identity(record) and not entry[
        "macro_substitute"
    ]:
        errors.append(
            f"{entry['book_id']}: card resolves to {record.alpha_3} but "
            "macrolanguage substitution is not flagged"
        )
    expected_preservation = (
        f"{entry['original_field']}={entry['original_value']}"
    )
    if entry["preserved_language"] != expected_preservation:
        errors.append(
            f"{entry['book_id']}: original language not preserved "
            f"({entry['preserved_language']!r} != {expected_preservation!r})"
        )
    return errors


def verify_macro_authorization(
    entries: Iterable[dict], macro_edges: dict[str, set[str]]
) -> list[str]:
    """A macro leg needs an authorized, work-order-declared edge."""
    errors: list[str] = []
    for raw in entries:
        entry = _as_dict(raw)
        if not entry["macro_substitute"]:
            continue
        record = exact_record(entry["card_field"], entry["card_value"])
        if record is None:
            continue
        macro_id = record.alpha_3
        if entry["record_alpha_3"] not in macro_edges.get(macro_id, set()):
            errors.append(
                f"{entry['book_id']}: macro leg {macro_id} -> "
                f"{entry['record_alpha_3']} is not declared on the work "
                "order"
            )
    return errors


def verify_same_card_both_manifests(
    manifests: dict[str, list[ManifestEntry | dict]]
) -> list[str]:
    errors: list[str] = []
    by_book: dict[str, set[str]] = {}
    for entries in manifests.values():
        for raw in entries:
            entry = _as_dict(raw)
            by_book.setdefault(entry["book_id"], set()).add(
                entry["card_id"]
            )
    for book_id, card_ids in by_book.items():
        if len(card_ids) != 1:
            errors.append(
                f"{book_id}: manifests disagree on the original card "
                f"({sorted(card_ids)})"
            )
    return errors


def verify_quotas(
    manifests: dict[str, list[ManifestEntry | dict]],
    card_quotas: dict[str, int],
) -> list[str]:
    errors: list[str] = []
    usage: dict[str, set[str]] = {}
    for entries in manifests.values():
        for raw in entries:
            entry = _as_dict(raw)
            usage.setdefault(entry["card_id"], set()).add(entry["book_id"])
    for card_id, books in usage.items():
        if card_id not in card_quotas:
            errors.append(f"{card_id}: card absent from the card snapshot")
            continue
        if len(books) > card_quotas[card_id]:
            errors.append(
                f"{card_id}: {len(books)} books lent but quota is "
                f"{card_quotas[card_id]}"
            )
    return errors


def verify_manifest_pair(
    manifests: dict[str, list[ManifestEntry | dict]],
    card_quotas: dict[str, int],
    macro_edges: Optional[dict[str, set[str]]] = None,
) -> list[str]:
    """Full re-verification of a persisted or in-memory manifest pair."""
    errors: list[str] = []
    desk_by_id = {desk.desk_id: desk for desk in DESKS}
    all_entries: list[dict] = []
    for desk_id, entries in manifests.items():
        desk = desk_by_id[desk_id]
        for raw in entries:
            entry = _as_dict(raw)
            all_entries.append(entry)
            errors.extend(verify_book_identity(entry))
            errors.extend(verify_card_entry(entry, desk))
    errors.extend(verify_same_card_both_manifests(manifests))
    errors.extend(verify_quotas(manifests, card_quotas))
    if macro_edges is not None:
        errors.extend(
            verify_macro_authorization(all_entries, macro_edges)
        )
    return errors


def fuzzy_lookup_demonstration(value: str) -> str:
    """Show why ``lookup()`` must never validate a card field."""
    return pycountry.languages.lookup(value).alpha_3
