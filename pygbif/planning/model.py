"""Data model for collection sheets used by the harvest planner."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Mapping, Optional


class SheetError(ValueError):
    """Raised when a collection sheet is internally inconsistent."""


def _as_rows(values: Iterable[Any]) -> frozenset[str]:
    rows = frozenset(str(v) for v in values)
    if not rows:
        raise SheetError("a requirement or package must list at least one row")
    return rows


def _as_outcomes(values: Optional[Iterable[str]]) -> Optional[frozenset[str]]:
    if values is None:
        return None
    out = frozenset(str(v) for v in values)
    if not out:
        raise SheetError("an outcome set must not be empty")
    return out


@dataclass(frozen=True)
class Requirement:
    """One deliverable: rows with a field by a deadline for a station.

    ``outcomes`` restricts the requirement to some review outcomes (for
    example only the northern package needs ``obs-2``).  ``None`` means the
    requirement applies whatever the station's review says.
    """

    station: str
    rows: frozenset[str]
    field: str
    deadline: int
    label: str = ""
    outcomes: Optional[frozenset[str]] = None

    def applies_to(self, outcome: str) -> bool:
        return self.outcomes is None or outcome in self.outcomes

    def key(self) -> tuple[Any, ...]:
        return (
            self.station,
            tuple(sorted(self.rows)),
            self.field,
            self.deadline,
            self.label,
        )


@dataclass(frozen=True)
class Package:
    """A GBIF download request the sheet permits.

    ``rows`` are the occurrence rows the package is expected to return; every
    returned row is billed, even if another package already returned it.
    ``pre_stations`` lists stations for which the package may be sent before
    their review; ``release`` maps a station to the review outcomes that
    unlock the package for that station.
    """

    id: str
    predicate: Any
    format: str = "DWCA"
    rows: frozenset[str] = frozenset()
    fields: frozenset[str] = frozenset()
    stations: frozenset[str] = frozenset()
    pre_stations: frozenset[str] = frozenset()
    release: Mapping[str, frozenset[str]] = field(default_factory=dict)
    estimated_rows: Optional[int] = None
    label: str = ""

    @property
    def row_cost(self) -> int:
        if self.estimated_rows is not None:
            return int(self.estimated_rows)
        return len(self.rows)

    def authorized(
        self,
        known: Mapping[str, str],
        day: Optional[int] = None,
        stations: Optional[Mapping[str, "Station"]] = None,
    ) -> bool:
        if self.pre_stations:
            if day is None or stations is None:
                return True
            if any(day < stations[station_id].review_day for station_id in self.pre_stations):
                return True
        for station, outcomes in self.release.items():
            if known.get(station) not in outcomes:
                continue
            if day is not None and stations is not None:
                if day < stations[station].review_day:
                    continue
            return True
        return not self.release and not self.pre_stations

    def serves(self, station: str, outcome: str) -> bool:
        if station not in self.stations:
            return False
        if station in self.pre_stations:
            return True
        if not self.release:
            return True
        return outcome in self.release.get(station, ())

    def earliest_day(self, station_objects: Mapping[str, "Station"], known: Mapping[str, str]) -> int:
        days = []
        if self.pre_stations:
            days.append(1)
        for station, outcomes in self.release.items():
            if known.get(station) in outcomes and station in station_objects:
                days.append(station_objects[station].review_day)
        if not self.release and not self.pre_stations:
            days.append(1)
        return min(days) if days else 10**9

    def covers(self, requirement: Requirement, outcome: str, day: int) -> bool:
        return (
            requirement.deadline >= day
            and requirement.field in self.fields
            and requirement.rows.issubset(self.rows)
            and self.serves(requirement.station, outcome)
        )

    def download_args(self) -> dict[str, Any]:
        return {"predicate": self.predicate, "format": self.format}


@dataclass(frozen=True)
class Station:
    id: str
    outcomes: tuple[str, ...] = ("north", "south")
    review_day: int = 2
    requirements: tuple[Requirement, ...] = ()
    pre_packages: tuple[str, ...] = ()
    post_packages: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    def outcome_set(self) -> frozenset[str]:
        return frozenset(self.outcomes)


@dataclass(frozen=True)
class ReviewAnnouncement:
    """Stations that always receive the same review outcome."""

    id: str
    stations: tuple[str, ...]
    note: str = ""


@dataclass(frozen=True)
class Quotas:
    max_requests: Optional[int] = None
    max_rows: Optional[int] = None
    max_requests_per_day: Mapping[int, int] = field(default_factory=dict)
    default_per_day: Optional[int] = None

    def day_cap(self, day: int) -> Optional[int]:
        return self.max_requests_per_day.get(day, self.default_per_day)


def _normalise_day_map(value: Optional[Mapping[Any, Any]]) -> dict[int, int]:
    if not value:
        return {}
    return {int(k): int(v) for k, v in value.items()}


@dataclass
class CollectionSheet:
    stations: Mapping[str, Station]
    packages: Mapping[str, Package]
    quotas: Quotas = field(default_factory=Quotas)
    announcements: tuple[ReviewAnnouncement, ...] = ()
    known_replies: Mapping[str, str] = field(default_factory=dict)
    issued: Mapping[str, int] = field(default_factory=dict)
    current_day: int = 1
    horizon: int = 0
    name: str = "sheet"
    source: Optional[Mapping[str, Any]] = None

    def __post_init__(self) -> None:
        self.stations = dict(self.stations)
        self.packages = dict(self.packages)
        self.known_replies = dict(self.known_replies)
        self.issued = {str(k): int(v) for k, v in (self.issued or {}).items()}
        self._normalise_station_packages()
        if not self.horizon:
            days = [self.current_day]
            days.extend(s.review_day for s in self.stations.values())
            days.extend(r.deadline for s in self.stations.values() for r in s.requirements)
            days.extend(self.issued.values())
            self.horizon = max(days)
        self.validate()

    def _normalise_station_packages(self) -> None:
        pre: dict[str, set[str]] = {}
        rel: dict[str, dict[str, set[str]]] = {}
        for station in self.stations.values():
            for pid in station.pre_packages:
                if pid not in self.packages:
                    raise SheetError(f"station {station.id!r} references unknown package {pid!r}")
                pre.setdefault(pid, set()).add(station.id)
            for outcome, pids in station.post_packages.items():
                for pid in pids:
                    if pid not in self.packages:
                        raise SheetError(
                            f"station {station.id!r} references unknown package {pid!r}"
                        )
                    rel.setdefault(pid, {}).setdefault(station.id, set()).add(outcome)

        for pid, station_ids in pre.items():
            pkg = self.packages[pid]
            self.packages[pid] = replace(
                pkg,
                stations=pkg.stations | frozenset(station_ids),
                pre_stations=pkg.pre_stations | frozenset(station_ids),
            )
        for pid, per_station in rel.items():
            pkg = self.packages[pid]
            release = {k: set(v) for k, v in pkg.release.items()}
            for station_id, outcomes in per_station.items():
                release.setdefault(station_id, set()).update(outcomes)
            self.packages[pid] = replace(
                pkg,
                stations=pkg.stations | frozenset(per_station),
                release={k: frozenset(v) for k, v in release.items()},
            )

    def validate(self) -> None:
        if not self.stations:
            raise SheetError("sheet has no stations")
        if not self.packages:
            raise SheetError("sheet has no packages")
        if self.current_day < 1:
            raise SheetError("current_day must be >= 1")
        seen: dict[str, str] = {}
        for ann in self.announcements:
            for station_id in ann.stations:
                if station_id not in self.stations:
                    raise SheetError(
                        f"announcement {ann.id!r} references unknown station {station_id!r}"
                    )
                if station_id in seen and seen[station_id] != ann.id:
                    raise SheetError(
                        f"station {station_id!r} belongs to two announcements: "
                        f"{seen[station_id]!r} and {ann.id!r}"
                    )
                seen[station_id] = ann.id
            if len({self.stations[s].outcomes for s in ann.stations}) > 1:
                raise SheetError(f"announcement {ann.id!r} joins stations with different outcomes")

        for station in self.stations.values():
            if not station.outcomes:
                raise SheetError(f"station {station.id!r} has no review outcomes")
            if station.review_day < 1:
                raise SheetError(f"station {station.id!r} has an invalid review_day")
            for req in station.requirements:
                if req.station != station.id:
                    raise SheetError(
                        f"requirement on station {station.id!r} names {req.station!r}"
                    )
                if req.deadline < 1:
                    raise SheetError(f"requirement {req.label!r} has an invalid deadline")
                if req.outcomes is not None and not req.outcomes <= station.outcome_set():
                    raise SheetError(
                        f"requirement {req.label!r} uses outcomes outside station {station.id!r}"
                    )

        for pkg in self.packages.values():
            if not pkg.format:
                raise SheetError(f"package {pkg.id!r} has no format")
            if pkg.row_cost < 0:
                raise SheetError(f"package {pkg.id!r} has a negative row cost")
            for station_id in pkg.stations:
                if station_id not in self.stations:
                    raise SheetError(
                        f"package {pkg.id!r} references unknown station {station_id!r}"
                    )
            for station_id, outcomes in pkg.release.items():
                if station_id not in pkg.stations:
                    raise SheetError(
                        f"package {pkg.id!r} releases for station {station_id!r} it cannot supply"
                    )
                unknown = frozenset(outcomes) - self.stations[station_id].outcome_set()
                if unknown:
                    raise SheetError(
                        f"package {pkg.id!r} releases unknown outcomes {sorted(unknown)}"
                    )
            if pkg.pre_stations and not pkg.pre_stations <= pkg.stations:
                raise SheetError(f"package {pkg.id!r} is pre-review for stations it cannot supply")

        for station_id, outcome in self.known_replies.items():
            if station_id not in self.stations:
                raise SheetError(f"known reply for unknown station {station_id!r}")
            station = self.stations[station_id]
            if outcome not in station.outcomes:
                raise SheetError(
                    f"known reply {outcome!r} is not an outcome of station {station_id!r}"
                )
            group = self.group_of(station_id)
            if group:
                for other in group:
                    if other in self.known_replies and self.known_replies[other] != outcome:
                        raise SheetError(
                            f"announcement {self.group_id(station_id)!r} has conflicting replies"
                        )

    def group_id(self, station_id: str) -> Optional[str]:
        for ann in self.announcements:
            if station_id in ann.stations:
                return ann.id
        return None

    def group_of(self, station_id: str) -> Optional[tuple[str, ...]]:
        for ann in self.announcements:
            if station_id in ann.stations:
                return ann.stations
        return None

    def groups(self) -> list[tuple[str, ...]]:
        grouped: set[str] = set()
        out: list[tuple[str, ...]] = []
        for ann in self.announcements:
            out.append(ann.stations)
            grouped.update(ann.stations)
        for station_id in self.stations:
            if station_id not in grouped:
                out.append((station_id,))
        return out

    def effective_known(self) -> dict[str, str]:
        known = dict(self.known_replies)
        for ann in self.announcements:
            values = {known[s] for s in ann.stations if s in known}
            if len(values) > 1:
                raise SheetError(f"announcement {ann.id!r} has conflicting replies")
            if values:
                value = values.pop()
                for station_id in ann.stations:
                    known[station_id] = value
        return known

    def group_domain(self, group: Iterable[str]) -> tuple[str, ...]:
        members = tuple(group)
        known = self.effective_known()
        values = {known[s] for s in members if s in known}
        if len(values) > 1:
            raise SheetError("conflicting known replies inside a review group")
        if values:
            return (values.pop(),)
        domain = set(self.stations[members[0]].outcomes)
        for station_id in members[1:]:
            domain &= set(self.stations[station_id].outcomes)
        if not domain:
            raise SheetError(f"group {members!r} has no common review outcome")
        return tuple(sorted(domain))

    def requirements(self) -> list[Requirement]:
        return [r for s in self.stations.values() for r in s.requirements]

    def fingerprint(self) -> str:
        payload = self.source if self.source is not None else self.to_dict(include_source=False)
        blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]

    def to_dict(self, include_source: bool = True) -> dict[str, Any]:
        data = {
            "name": self.name,
            "current_day": self.current_day,
            "horizon": self.horizon,
            "quotas": {
                "max_requests": self.quotas.max_requests,
                "max_rows": self.quotas.max_rows,
                "max_requests_per_day": {
                    str(k): v for k, v in sorted(self.quotas.max_requests_per_day.items())
                },
                "default_per_day": self.quotas.default_per_day,
            },
            "known_replies": dict(self.known_replies),
            "issued": {k: v for k, v in sorted(self.issued.items())},
            "stations": [
                {
                    "id": s.id,
                    "outcomes": list(s.outcomes),
                    "review_day": s.review_day,
                    "pre_packages": list(s.pre_packages),
                    "post_packages": {k: list(v) for k, v in s.post_packages.items()},
                    "requirements": [
                        {
                            "station": r.station,
                            "rows": sorted(r.rows),
                            "field": r.field,
                            "deadline": r.deadline,
                            "label": r.label,
                            "outcomes": sorted(r.outcomes) if r.outcomes else None,
                        }
                        for r in s.requirements
                    ],
                }
                for s in self.stations.values()
            ],
            "packages": [
                {
                    "id": p.id,
                    "predicate": p.predicate,
                    "format": p.format,
                    "rows": sorted(p.rows),
                    "fields": sorted(p.fields),
                    "stations": sorted(p.stations),
                    "pre_stations": sorted(p.pre_stations),
                    "release": {k: sorted(v) for k, v in p.release.items()},
                    "estimated_rows": p.estimated_rows,
                    "label": p.label,
                }
                for p in self.packages.values()
            ],
            "announcements": [
                {"id": a.id, "stations": list(a.stations), "note": a.note}
                for a in self.announcements
            ],
        }
        if include_source and self.source is not None:
            data["source"] = self.source
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "CollectionSheet":
        quotas_raw = data.get("quotas", {}) or {}
        quotas = Quotas(
            max_requests=quotas_raw.get("max_requests"),
            max_rows=quotas_raw.get("max_rows"),
            max_requests_per_day=_normalise_day_map(
                quotas_raw.get("max_requests_per_day")
            ),
            default_per_day=quotas_raw.get("default_per_day"),
        )

        stations: dict[str, Station] = {}
        for raw in data.get("stations", []):
            station_id = str(raw["id"])
            reqs = []
            for req in raw.get("requirements", []):
                reqs.append(
                    Requirement(
                        station=str(req.get("station", station_id)),
                        rows=_as_rows(req.get("rows", [])),
                        field=str(req.get("field", "occurrenceID")),
                        deadline=int(req["deadline"]),
                        label=str(req.get("label", "")),
                        outcomes=_as_outcomes(req.get("outcomes")),
                    )
                )
            post = {
                str(outcome): tuple(str(p) for p in pids)
                for outcome, pids in (raw.get("post_packages") or {}).items()
            }
            stations[station_id] = Station(
                id=station_id,
                outcomes=tuple(str(o) for o in raw.get("outcomes", ["north", "south"])),
                review_day=int(raw.get("review_day", 2)),
                requirements=tuple(reqs),
                pre_packages=tuple(str(p) for p in raw.get("pre_packages", [])),
                post_packages=post,
            )

        packages: dict[str, Package] = {}
        for raw in data.get("packages", []):
            pid = str(raw["id"])
            station_ids = frozenset(str(s) for s in raw.get("stations", []))
            pre = frozenset(str(s) for s in raw.get("pre_stations", []))
            if raw.get("pre_review"):
                pre = pre | station_ids
            release = {
                str(station): frozenset(str(o) for o in outcomes)
                for station, outcomes in (raw.get("release") or {}).items()
            }
            packages[pid] = Package(
                id=pid,
                predicate=raw.get("predicate"),
                format=str(raw.get("format", "DWCA")),
                rows=_as_rows(raw.get("rows", [])) if raw.get("rows") is not None else frozenset(),
                fields=frozenset(str(f) for f in raw.get("fields", [])),
                stations=station_ids,
                pre_stations=pre,
                release=release,
                estimated_rows=raw.get("estimated_rows"),
                label=str(raw.get("label", "")),
            )

        announcements = tuple(
            ReviewAnnouncement(
                id=str(a["id"]),
                stations=tuple(str(s) for s in a.get("stations", [])),
                note=str(a.get("note", "")),
            )
            for a in data.get("announcements", [])
        )

        return cls(
            stations=stations,
            packages=packages,
            quotas=quotas,
            announcements=announcements,
            known_replies={str(k): str(v) for k, v in (data.get("known_replies") or {}).items()},
            issued={str(k): int(v) for k, v in (data.get("issued") or {}).items()},
            current_day=int(data.get("current_day", 1)),
            horizon=int(data.get("horizon", 0) or 0),
            name=str(data.get("name", "sheet")),
            source=dict(data),
        )

    @classmethod
    def load(cls, path: str) -> "CollectionSheet":
        with open(path, encoding="utf-8") as handle:
            return cls.from_dict(json.load(handle))

    def with_replies(self, replies: Mapping[str, str], current_day: Optional[int] = None) -> "CollectionSheet":
        merged = dict(self.known_replies)
        merged.update({str(k): str(v) for k, v in replies.items()})
        return CollectionSheet(
            stations=self.stations,
            packages=self.packages,
            quotas=self.quotas,
            announcements=self.announcements,
            known_replies=merged,
            issued=self.issued,
            current_day=self.current_day if current_day is None else current_day,
            horizon=self.horizon,
            name=self.name,
            source=self.source,
        )
