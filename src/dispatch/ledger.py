"""Typed loading of the structured material ledger (``materials.json``)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .time_windows import Interval, local_wall_to_utc, parse_utc

DEFAULT_LEDGER_PATH = Path(__file__).with_name("materials.json")


@dataclass(frozen=True)
class Site:
    id: str
    name_zh: str
    name_en: str
    tz: str
    open_local: tuple[dict[str, str], ...]
    notes: tuple[str, ...] = ()

    def open_intervals_utc(self) -> list[Interval]:
        intervals: list[Interval] = []
        for spec in self.open_local:
            start = local_wall_to_utc(spec["start"], self.tz)
            end = local_wall_to_utc(spec["end"], self.tz)
            intervals.append(Interval(start, end, label=f"{self.id}:open"))
        return intervals


@dataclass(frozen=True)
class Activity:
    id: str
    name: str
    site_id: str
    identity_note: str


@dataclass(frozen=True)
class ClosureSignoff:
    id: str
    reason_code: str
    site_id: str
    tz: str
    start_utc: Any
    end_utc: Any
    nominal_hebrew: dict[str, int]
    actual_hebrew: dict[str, int]
    approved_rule: str
    pyluach_verification: str
    applies_transfer_id: str
    applies_role: str
    signed_update: str
    note: str

    @property
    def interval(self) -> Interval:
        return Interval(self.start_utc, self.end_utc, label=self.id)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ClosureSignoff":
        return cls(
            id=data["id"],
            reason_code=data["reason_code"],
            site_id=data["site_id"],
            tz=data["tz"],
            start_utc=local_wall_to_utc(data["local_start"], data["tz"]),
            end_utc=local_wall_to_utc(data["local_end"], data["tz"]),
            nominal_hebrew=data["nominal_hebrew"],
            actual_hebrew=data["actual_hebrew"],
            approved_rule=data["approved_rule"],
            pyluach_verification=data["pyluach_verification"],
            applies_transfer_id=data["applies_to_edge"]["transfer_id"],
            applies_role=data["applies_to_edge"]["role"],
            signed_update=data["signed_update"],
            note=data["note"],
        )


@dataclass(frozen=True)
class BoardWindow:
    id: str
    board: str
    interval: Interval
    duration_min: int

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BoardWindow":
        return cls(
            id=data["id"],
            board=data["board"],
            interval=Interval(parse_utc(data["start_utc"]), parse_utc(data["end_utc"]), label=data["id"]),
            duration_min=data["duration_min"],
        )


@dataclass(frozen=True)
class Transfer:
    id: str
    label: str
    kind: str
    original_event_id: str
    nominal_hebrew: dict[str, int] | None
    nominal_index_note: str
    batch_id: str
    sender_site_id: str
    receiver_site_id: str
    courier_id: str
    activity_id: str | None
    committed_window: str | None
    committed_status: str
    approved_windows: tuple[str, ...]
    shift_policy: str
    required_duration_min: int = 40
    computed_approved_slot: str | None = None


@dataclass(frozen=True)
class CandidateSlot:
    id: str
    kind: str
    interval: Interval
    duration_min: int
    basis: str


@dataclass(frozen=True)
class Courier:
    id: str
    name_zh: str
    name_en: str
    availability: tuple[Interval, ...]


@dataclass
class MaterialLedger:
    ledger_id: str
    title: str
    convention: str
    couriers: tuple[Courier, ...]
    sites: tuple[Site, ...]
    activities: tuple[Activity, ...]
    closures: tuple[ClosureSignoff, ...]
    windows: tuple[BoardWindow, ...]
    transfers: tuple[Transfer, ...]
    case2_slots: tuple[CandidateSlot, ...]
    policy: dict[str, Any]

    def site(self, site_id: str) -> Site:
        for site in self.sites:
            if site.id == site_id:
                return site
        raise KeyError(f"unknown site {site_id}")

    def window(self, window_id: str) -> BoardWindow:
        for window in self.windows:
            if window.id == window_id:
                return window
        raise KeyError(f"unknown window {window_id}")

    def transfer(self, transfer_id: str) -> Transfer:
        for transfer in self.transfers:
            if transfer.id == transfer_id:
                return transfer
        raise KeyError(f"unknown transfer {transfer_id}")

    def courier(self, courier_id: str) -> Courier:
        for courier in self.couriers:
            if courier.id == courier_id:
                return courier
        raise KeyError(f"unknown courier {courier_id}")

    def closures_for_edge(self, transfer_id: str, role: str, site_id: str) -> list[ClosureSignoff]:
        return [
            closure
            for closure in self.closures
            if closure.site_id == site_id
            and closure.applies_transfer_id == transfer_id
            and closure.applies_role == role
        ]

    def activities_named(self, name: str) -> list[Activity]:
        return [activity for activity in self.activities if activity.name == name]


def load_ledger(path: str | Path | None = None) -> MaterialLedger:
    ledger_path = Path(path) if path is not None else DEFAULT_LEDGER_PATH
    data = json.loads(ledger_path.read_text(encoding="utf-8"))

    couriers = tuple(
        Courier(
            id=item["id"],
            name_zh=item["name_zh"],
            name_en=item["name_en"],
            availability=tuple(
                Interval(parse_utc(start), parse_utc(end), label=f"{item['id']}:avail")
                for start, end in item["availability_utc"]
            ),
        )
        for item in data["couriers"]
    )
    sites = tuple(
        Site(
            id=item["id"],
            name_zh=item["name_zh"],
            name_en=item["name_en"],
            tz=item["tz"],
            open_local=tuple(item["open_intervals_local"]),
            notes=tuple(
                spec.get("note", "") for spec in item["open_intervals_local"] if spec.get("note")
            ),
        )
        for item in data["sites"]
    )
    activities = tuple(
        Activity(
            id=item["id"],
            name=item["name"],
            site_id=item["site_id"],
            identity_note=item["identity_note"],
        )
        for item in data["activities"]
    )
    closures = tuple(ClosureSignoff.from_dict(item) for item in data["closure_signoffs"])
    windows = tuple(BoardWindow.from_dict(item) for item in data["board_windows"])
    transfers = tuple(
        Transfer(
            id=item["id"],
            label=item["label"],
            kind=item["kind"],
            original_event_id=item["original_event_id"],
            nominal_hebrew=item.get("nominal_hebrew"),
            nominal_index_note=item["nominal_index_note"],
            batch_id=item["batch_id"],
            sender_site_id=item["sender_site_id"],
            receiver_site_id=item["receiver_site_id"],
            courier_id=item["courier_id"],
            activity_id=item.get("activity_id"),
            committed_window=item.get("committed_window"),
            committed_status=item["committed_status"],
            approved_windows=tuple(item.get("approved_candidate_windows_after_update", [])),
            shift_policy=item["shift_policy"],
            required_duration_min=item.get("required_duration_min", 40),
            computed_approved_slot=item.get("computed_approved_slot"),
        )
        for item in data["transfers"]
    )
    case2_slots = tuple(
        CandidateSlot(
            id=item["id"],
            kind=item["kind"],
            interval=Interval(parse_utc(item["start_utc"]), parse_utc(item["end_utc"]), label=item["id"]),
            duration_min=item["duration_min"],
            basis=item["basis"],
        )
        for item in data["case2_candidate_slots"]
    )

    return MaterialLedger(
        ledger_id=data["ledger_id"],
        title=data["title"],
        convention=data["convention"],
        couriers=couriers,
        sites=sites,
        activities=activities,
        closures=closures,
        windows=windows,
        transfers=transfers,
        case2_slots=case2_slots,
        policy=data["decision_policy"],
    )
