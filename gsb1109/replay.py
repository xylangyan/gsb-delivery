"""Deterministic per-region replay of the archive calendar.

The makeup slot for each original holiday is resolved by calling the holidays
library's own ``ObservedHolidayBase._get_next_workday`` on a custom source
calendar (the region's ``holidays`` 口径 plus its weekend rule).  Occupancy is
accumulated exactly as the task rules require:

1. original holidays and baseline stops occupy their dates from the start;
2. selected closure announcements insert their temporary stop *before* makeup
   computation and keep the announcement's own id;
3. selected cancel-makeup announcements skip the named holiday's transfer but
   leave the original day in place;
4. holidays are transferred in their fixed order; every assigned makeup is
   registered as occupied before the next holiday is resolved, so a workday
   already taken by an original/temporary/makeup entry can never be reused.

Every entry keeps its independent id and kind; equal display names never merge
or cancel entries.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Iterable

from holidays.observed_holiday_base import ObservedHolidayBase

from .model import Announcement, Instance, Region


class CustomSourceCalendar(ObservedHolidayBase):
    """A minimal custom source calendar with no country population."""

    def __init__(self, year: int, weekend: frozenset[int]):
        self._custom_weekend = frozenset(weekend)
        super().__init__(years=year, observed=False)
        self._year = year

    def _populate(self, year: int) -> None:  # noqa: D401 - framework hook
        self._year = year

    def _get_weekend(self, dt: date) -> set[int]:
        return set(self._custom_weekend)


@dataclass(frozen=True)
class LedgerEntry:
    eid: str
    kind: str  # "original" | "baseline" | "temp_closure" | "makeup"
    date: date
    source: str | None = None
    name: str | None = None

    def to_dict(self) -> dict:
        return {
            "id": self.eid,
            "kind": self.kind,
            "date": self.date.isoformat(),
            "source": self.source,
            "name": self.name,
        }


@dataclass
class RegionReplay:
    rid: str
    year: int
    weekend: frozenset[int]
    entries: list[LedgerEntry] = field(default_factory=list)
    makeup_of: dict[str, date] = field(default_factory=dict)
    makeup_id_of: dict[str, str] = field(default_factory=dict)
    cancelled: set[str] = field(default_factory=set)
    selected: frozenset[str] = frozenset()

    def entries_on(self, day: date) -> list[LedgerEntry]:
        return [entry for entry in self.entries if entry.date == day]

    def is_weekend_day(self, day: date) -> bool:
        return day.weekday() in self.weekend

    def is_closed(self, day: date) -> bool:
        return self.is_weekend_day(day) or bool(self.entries_on(day))

    def makeup_holder_on(self, day: date) -> str | None:
        for entry in self.entries_on(day):
            if entry.kind == "makeup" and entry.source is not None:
                return entry.source
        return None

    def closed_reason(self, day: date) -> str:
        reasons: list[str] = []
        if self.is_weekend_day(day):
            reasons.append("weekend")
        for entry in self.entries_on(day):
            reasons.append(f"{entry.kind}:{entry.eid}")
        return "+".join(reasons) if reasons else "workday-open"

    def to_dict(self) -> dict:
        return {
            "region": self.rid,
            "year": self.year,
            "weekend_weekdays": sorted(self.weekend),
            "entries": [
                {
                    "id": e.eid,
                    "kind": e.kind,
                    "date": e.date.isoformat(),
                    "source": e.source,
                    "name": e.name,
                }
                for e in sorted(self.entries, key=lambda e: (e.date, e.kind, e.eid))
            ],
            "holiday_effective_dates": [
                {
                    "holiday_id": holiday_id,
                    "original_date": next(
                        (e.date.isoformat() for e in self.entries
                         if e.kind == "original" and e.eid == holiday_id),
                        None,
                    ),
                    "makeup_date": self.makeup_of[holiday_id].isoformat()
                    if holiday_id in self.makeup_of else None,
                    "makeup_id": self.makeup_id_of.get(holiday_id),
                    "status": "makeup_assigned" if holiday_id in self.makeup_of
                    else "makeup_cancelled" if holiday_id in self.cancelled else "no_makeup",
                }
                for holiday_id in sorted({
                    e.eid for e in self.entries if e.kind == "original"
                })
            ],
        }


def _announcements_for_region(
    region: Region,
    selected: frozenset[str],
    announcements_by_id: dict[str, Announcement],
) -> list[Announcement]:
    affecting = [
        announcement
        for announcement in announcements_by_id.values()
        if announcement.aid in selected and region.rid in announcement.regions
    ]
    return sorted(affecting, key=lambda a: (a.order, a.aid))


def replay_region(
    region: Region,
    selected: Iterable[str] = (),
    announcements_by_id: dict[str, Announcement] | None = None,
    instance: Instance | None = None,
) -> RegionReplay:
    """Replay one region's effective calendar under ``selected`` announcements.

    ``instance`` may be passed instead of ``announcements_by_id``.
    """
    if instance is not None:
        announcements_by_id = instance.announcement_by_id()
    if announcements_by_id is None:
        announcements_by_id = {}

    selected_set = frozenset(selected)
    calendar = CustomSourceCalendar(region.year, region.weekend)
    replay = RegionReplay(rid=region.rid, year=region.year, weekend=region.weekend,
                          selected=selected_set)

    def occupy(uid: str, day: date) -> None:
        calendar._add_holiday(uid, day)

    for holiday in region.holidays:
        occupy(f"original:{holiday.hid}", holiday.date)
        replay.entries.append(LedgerEntry(
            eid=holiday.hid, kind="original", date=holiday.date,
            source=holiday.hid, name=holiday.name or holiday.hid))

    for baseline in region.baseline_closures:
        occupy(f"baseline:{baseline.cid}", baseline.date)
        replay.entries.append(LedgerEntry(
            eid=baseline.cid, kind="baseline", date=baseline.date,
            source=baseline.cid, name=baseline.name))

    affecting = _announcements_for_region(region, selected_set, announcements_by_id)

    for announcement in affecting:
        if announcement.is_closure():
            closure_date = announcement.closure_date(region.rid)
            if closure_date is None:
                continue
            occupy(f"temp:{announcement.aid}", closure_date)
            replay.entries.append(LedgerEntry(
                eid=announcement.aid, kind="temp_closure", date=closure_date,
                source=announcement.aid, name=announcement.name or announcement.aid))
        else:
            target = announcement.cancel_target(region.rid)
            if target is not None:
                replay.cancelled.add(target)

    for holiday in region.holidays_in_order():
        if holiday.hid in replay.cancelled:
            continue
        slot = calendar._get_next_workday(holiday.date, +1)
        makeup_id = holiday.makeup_id or f"makeup:{holiday.hid}"
        occupy(f"makeup:{holiday.hid}", slot)
        replay.entries.append(LedgerEntry(
            eid=makeup_id, kind="makeup", date=slot,
            source=holiday.hid, name=holiday.name or holiday.hid))
        replay.makeup_of[holiday.hid] = slot
        replay.makeup_id_of[holiday.hid] = makeup_id

    return replay


def resolve_holiday_id(replay: RegionReplay, holder: str) -> str:
    if holder in replay.makeup_of:
        return holder
    for entry in replay.entries:
        if entry.kind == "original" and (entry.eid == holder or entry.name == holder):
            return entry.eid
    return holder


def evaluate_check(check, replay: RegionReplay) -> dict:
    actual_closed = replay.is_closed(check.date)
    actual_holder = replay.makeup_holder_on(check.date)
    status_ok = actual_closed == check.closed
    resolved_holder = resolve_holiday_id(replay, check.holder) if check.holder else None
    holder_ok = check.holder is None or replay.makeup_of.get(resolved_holder) == check.date
    return {
        "cid": check.cid,
        "region": check.rid,
        "date": check.date.isoformat(),
        "expected_closed": check.closed,
        "expected_holder": check.holder,
        "resolved_holder_id": resolved_holder,
        "actual_closed": actual_closed,
        "actual_holder": actual_holder,
        "closed_reason": replay.closed_reason(check.date),
        "status_ok": status_ok,
        "holder_ok": holder_ok,
        "passed": status_ok and holder_ok,
    }
