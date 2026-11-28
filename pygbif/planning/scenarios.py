"""Compact review-scenario handling for collection sheets.

A monthly sheet can easily describe 24 independent stations, i.e. ``2**24``
review combinations.  The planner never materialises that product.  Stations
joined by a review announcement, or by a package that can supply several
stations, form a connected component; scenarios are enumerated per component
only.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass
from typing import Dict, Iterator, Mapping, Optional, Sequence

from .model import CollectionSheet, ReviewAnnouncement, SheetError


class TooManyScenarios(SheetError):
    """Raised when a single component still has too many review combinations."""


@dataclass(frozen=True)
class ReviewGroup:
    id: str
    stations: tuple[str, ...]
    domain: tuple[str, ...]
    review_day: int
    note: str = ""

    @property
    def size(self) -> int:
        return len(self.domain)


@dataclass(frozen=True)
class Component:
    id: str
    stations: tuple[str, ...]
    groups: tuple[ReviewGroup, ...]
    package_ids: tuple[str, ...]

    @property
    def scenario_count(self) -> int:
        total = 1
        for group in self.groups:
            total *= group.size
        return total

    def iter_scenarios(self, limit: Optional[int] = None) -> Iterator[Dict[str, str]]:
        if limit is not None and self.scenario_count > limit:
            raise TooManyScenarios(
                f"component {self.id!r} has {self.scenario_count} scenarios, "
                f"above the limit of {limit}"
            )
        choices = [group.domain for group in self.groups]
        for values in itertools.product(*choices):
            scenario: Dict[str, str] = {}
            for group, value in zip(self.groups, values):
                for station in group.stations:
                    scenario[station] = value
            yield scenario


class _UnionFind:
    def __init__(self, items: Sequence[str]) -> None:
        self.parent = {item: item for item in items}

    def find(self, item: str) -> str:
        root = item
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[item] != item:
            item, self.parent[item] = self.parent[item], root
        return root

    def union(self, left: str, right: str) -> None:
        left_root = self.find(left)
        right_root = self.find(right)
        if left_root != right_root:
            self.parent[right_root] = left_root


class ScenarioSpace:
    """Review groups and their connected components for a sheet."""

    def __init__(self, sheet: CollectionSheet) -> None:
        self.sheet = sheet
        self.groups = self._build_groups()
        self.components = self._build_components()

    def _build_groups(self) -> tuple[ReviewGroup, ...]:
        groups = []
        for index, members in enumerate(self.sheet.groups()):
            announcement = self._announcement_for(members)
            domain = self.sheet.group_domain(members)
            review_day = max(self.sheet.stations[s].review_day for s in members)
            group_id = announcement.id if announcement else members[0]
            groups.append(
                ReviewGroup(
                    id=group_id,
                    stations=tuple(members),
                    domain=domain,
                    review_day=review_day,
                    note=announcement.note if announcement else "",
                )
            )
        return tuple(groups)

    def _announcement_for(self, members: Sequence[str]) -> Optional[ReviewAnnouncement]:
        for announcement in self.sheet.announcements:
            if tuple(announcement.stations) == tuple(members):
                return announcement
        return None

    def _build_components(self) -> tuple[Component, ...]:
        station_ids = list(self.sheet.stations)
        union = _UnionFind(station_ids)
        for group in self.groups:
            for station in group.stations[1:]:
                union.union(group.stations[0], station)
        for package in self.sheet.packages.values():
            members = sorted(package.stations)
            for station in members[1:]:
                union.union(members[0], station)

        grouped: Dict[str, list[str]] = {}
        for station in station_ids:
            grouped.setdefault(union.find(station), []).append(station)

        components = []
        for root, stations in sorted(grouped.items()):
            members = tuple(sorted(stations))
            group_members = tuple(
                group for group in self.groups if group.stations[0] in members
            )
            package_ids = tuple(
                sorted(
                    package.id
                    for package in self.sheet.packages.values()
                    if package.stations & set(members)
                )
            )
            components.append(
                Component(
                    id=f"c{len(components) + 1}",
                    stations=members,
                    groups=group_members,
                    package_ids=package_ids,
                )
            )
        return tuple(components)

    @property
    def global_scenario_count(self) -> int:
        total = 1
        for group in self.groups:
            total *= group.size
        return total

    @property
    def max_component_scenarios(self) -> int:
        return max((component.scenario_count for component in self.components), default=1)

    def group_for(self, station: str) -> ReviewGroup:
        for group in self.groups:
            if station in group.stations:
                return group
        raise KeyError(station)

    def component_for(self, station: str) -> Component:
        for component in self.components:
            if station in component.stations:
                return component
        raise KeyError(station)

    def possible_outcomes(self, station: str) -> tuple[str, ...]:
        return self.group_for(station).domain

    def iter_global_scenarios(self, limit: Optional[int] = 4096) -> Iterator[Dict[str, str]]:
        """Iterate the full product; guarded because callers should not need it."""

        if limit is not None and self.global_scenario_count > limit:
            raise TooManyScenarios(
                f"sheet has {self.global_scenario_count} global scenarios; "
                "plan per component instead"
            )
        per_component = [
            list(component.iter_scenarios()) for component in self.components
        ]
        for pieces in itertools.product(*per_component):
            merged: Dict[str, str] = {}
            for piece in pieces:
                merged.update(piece)
            yield merged

    def summary(self) -> Dict[str, object]:
        return {
            "groups": [
                {
                    "id": group.id,
                    "stations": list(group.stations),
                    "domain": list(group.domain),
                    "review_day": group.review_day,
                }
                for group in self.groups
            ],
            "components": [
                {
                    "id": component.id,
                    "stations": list(component.stations),
                    "packages": list(component.package_ids),
                    "scenarios": component.scenario_count,
                }
                for component in self.components
            ],
            "global_scenarios": self.global_scenario_count,
            "max_component_scenarios": self.max_component_scenarios,
        }
