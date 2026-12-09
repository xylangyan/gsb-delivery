"""Legacy cross-batch aggregation (the defective baseline from the prompt).

The old summary merged registrations by converted ISBN equivalence and identical
publisher literal while several cross-library batch grants were enabled, and
then routed the physically picked ISBN-10 (old-cabinet) record under the
merged row's latest edition label. It therefore shipped edition A's book
under edition B's reservation.

This module exists ONLY to reproduce and regression-check that defect; the new
:class:`cabinet_isbn.planner.Planner` must never use this matching.
"""

from __future__ import annotations

from dataclasses import dataclass, asdict

from cabinet_isbn.models import Registration, Reservation
from cabinet_isbn.numbers import inspect_number


@dataclass
class LegacyMisroute:
    reservation_id: str
    reservation_edition_id: str
    assigned_registration_id: str
    assigned_edition_id: str
    recorded_edition_id: str
    canonical_key: str
    publisher_literal: str
    defect: str

    def to_dict(self) -> dict:
        return asdict(self)


def legacy_cross_aggregate(
    registrations: list[Registration],
    reservations: list[Reservation],
) -> list[LegacyMisroute]:
    """Reproduce the old aggregation's cross-edition misrouting.

    Defect chain:
    1. normalize ISBN-10/ISBN-13 to one canonical class and treat the pair as
       one aggregated book, ignoring the stable ``edition_id`` each source
       registered;
    2. treat equal publisher literal text as identity evidence;
    3. when multiple cross-library batch signs are enabled, label the merged
       row with the latest registration's edition (the new-cabinet ISBN-13
       side) while fulfillment picks the ISBN-10 record (old cabinet);
    4. assign that old-cabinet book to the reservation named after the merged
       label -- edition A's book goes under edition B's reservation.
    """
    by_class: dict[str, list[Registration]] = {}
    for registration in registrations:
        inspection = inspect_number(registration.raw_number)
        key = inspection.canonical_key or f"raw:{registration.raw_number}"
        by_class.setdefault(key, []).append(registration)

    misroutes: list[LegacyMisroute] = []
    for canonical, records in by_class.items():
        edition_ids = {record.edition_id for record in records}
        publisher_literals = {record.publisher_literal for record in records}
        if len(edition_ids) <= 1:
            continue
        latest = max(records, key=lambda record: (record.registered_at, record.registration_id))
        old_side = next(
            (
                record
                for record in records
                if inspect_number(record.raw_number).generation
                and inspect_number(record.raw_number).generation.value == "ISBN10"
            ),
            records[0],
        )
        recorded_edition = latest.edition_id
        publisher = sorted(publisher_literals)[0]
        for reservation in reservations:
            if reservation.edition_id != recorded_edition:
                continue
            if old_side.edition_id == reservation.edition_id:
                continue
            misroutes.append(
                LegacyMisroute(
                    reservation_id=reservation.reservation_id,
                    reservation_edition_id=reservation.edition_id,
                    assigned_registration_id=old_side.registration_id,
                    assigned_edition_id=old_side.edition_id,
                    recorded_edition_id=recorded_edition,
                    canonical_key=canonical,
                    publisher_literal=publisher,
                    defect=(
                        "旧汇总按互转号码+相同出版者字面合并，以较晚登记的书版 "
                        f"{recorded_edition} 作为汇总书版名，却从旧柜取 ISBN-10 记录 "
                        f"{old_side.registration_id}（真实书版 {old_side.edition_id}）"
                        f"发货，导致 {old_side.edition_id} 的书发到 "
                        f"{reservation.edition_id} 的预约名下"
                    ),
                )
            )
    return sorted(misroutes, key=lambda item: item.reservation_id)
