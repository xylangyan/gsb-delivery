"""Synthetic monthly sheet with 24 stations."""

from typing import Iterable, Mapping

from pygbif.planning.model import (
    CollectionSheet,
    Package,
    Quotas,
    Requirement,
    ReviewAnnouncement,
    Station,
)


def _predicate(rows: Iterable[str]) -> dict:
    return {
        "type": "in",
        "key": "OCCURRENCE_ID",
        "values": [f"obs-{row}" for row in sorted(rows)],
    }


def _package(
    pid: str,
    rows: Iterable[int],
    stations: Iterable[str],
    pre: Iterable[str],
    release: Mapping[str, Iterable[str]],
    rows_estimate: int,
) -> Package:
    return Package(
        id=pid,
        predicate=_predicate(str(r) for r in rows),
        format="DWCA",
        rows=frozenset(str(r) for r in rows),
        fields=frozenset(["occurrenceID", "decimalLatitude", "decimalLongitude"]),
        stations=frozenset(stations),
        pre_stations=frozenset(pre),
        release={k: frozenset(v) for k, v in release.items()},
        estimated_rows=rows_estimate,
    )


def monthly_sheet(
    known: Mapping[str, str] | None = None,
    current_day: int = 1,
    name: str = "monthly-24",
) -> CollectionSheet:
    known = dict(known or {})
    stations: dict[str, Station] = {}
    packages: dict[str, Package] = {}

    for index in range(1, 25):
        sid = f"st-{index:02d}"
        base = index * 10
        rows = {base + 1, base + 2, base + 3}
        packages[f"pre-{sid}"] = _package(
            f"pre-{sid}",
            rows,
            [sid],
            [sid],
            {},
            rows_estimate=2,
        )
        packages[f"north-{sid}"] = _package(
            f"north-{sid}",
            {base + 4, base + 5},
            [sid],
            [],
            {sid: ["north"]},
            rows_estimate=2,
        )
        packages[f"south-{sid}"] = _package(
            f"south-{sid}",
            {base + 6, base + 7},
            [sid],
            [],
            {sid: ["south"]},
            rows_estimate=2,
        )
        stations[sid] = Station(
            id=sid,
            outcomes=("north", "south"),
            review_day=8,
            requirements=(
                Requirement(sid, frozenset([str(base + 1)]), "occurrenceID", 3, "base"),
                Requirement(
                    sid,
                    frozenset([str(base + 4)]),
                    "decimalLatitude",
                    14,
                    "north-detail",
                    frozenset(["north"]),
                ),
                Requirement(
                    sid,
                    frozenset([str(base + 6)]),
                    "decimalLatitude",
                    14,
                    "south-detail",
                    frozenset(["south"]),
                ),
            ),
            pre_packages=(f"pre-{sid}",),
            post_packages={"north": (f"north-{sid}",), "south": (f"south-{sid}",)},
        )

    announcements = (
        ReviewAnnouncement("adjacent-01-02", ("st-01", "st-02")),
        ReviewAnnouncement("adjacent-09-10", ("st-09", "st-10")),
    )
    return CollectionSheet(
        stations=stations,
        packages=packages,
        quotas=Quotas(max_requests=60, max_rows=150, default_per_day=24),
        announcements=announcements,
        known_replies=known,
        current_day=current_day,
        horizon=14,
        name=name,
    )


def shared_package_sheet(known=None):
    """Two stations where one DWCA package serves both reviews."""

    known = dict(known or {})
    shared = Package(
        id="shared",
        predicate={
            "type": "or",
            "predicates": [
                {"type": "in", "key": "OCCURRENCE_ID", "values": ["obs-1", "obs-2"]},
                {"type": "in", "key": "OCCURRENCE_ID", "values": ["obs-3", "obs-4"]},
            ],
        },
        format="DWCA",
        rows=frozenset(["1", "2", "3", "4"]),
        fields=frozenset(["occurrenceID", "decimalLatitude"]),
        stations=frozenset(["alpha", "beta"]),
        release={"alpha": frozenset(["north", "south"]), "beta": frozenset(["north", "south"])},
    )
    stations = {
        sid: Station(
            id=sid,
            outcomes=("north", "south"),
            review_day=2,
            requirements=(
                Requirement(sid, frozenset([rows]), "decimalLatitude", 3, f"{sid}-coords"),
            ),
            post_packages={"north": ("shared",), "south": ("shared",)},
        )
        for sid, rows in (("alpha", "1"), ("beta", "2"))
    }
    return CollectionSheet(
        stations=stations,
        packages={"shared": shared},
        quotas=Quotas(max_requests=2, max_rows=8),
        known_replies=known,
        current_day=1,
        horizon=3,
        name="shared",
    )
