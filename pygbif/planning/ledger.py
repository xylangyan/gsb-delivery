"""Ledger and hand-off records for harvest planning."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional, Tuple

from .model import CollectionSheet, Quotas, SheetError


@dataclass(frozen=True)
class IssuedRequest:
    package: str
    day: int
    predicate: Any
    format: str
    rows: int
    fields: Tuple[str, ...] = ()
    stations: Tuple[str, ...] = ()
    condition: Mapping[str, str] = field(default_factory=dict)
    note: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "package": self.package,
            "day": self.day,
            "predicate": self.predicate,
            "format": self.format,
            "rows": self.rows,
            "fields": list(self.fields),
            "stations": list(self.stations),
            "condition": dict(self.condition),
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "IssuedRequest":
        return cls(
            package=str(data["package"]),
            day=int(data["day"]),
            predicate=data.get("predicate"),
            format=str(data.get("format", "DWCA")),
            rows=int(data.get("rows", 0)),
            fields=tuple(str(f) for f in data.get("fields", [])),
            stations=tuple(str(s) for s in data.get("stations", [])),
            condition={str(k): str(v) for k, v in (data.get("condition") or {}).items()},
            note=str(data.get("note", "")),
        )


@dataclass(frozen=True)
class Reply:
    station: str
    outcome: str
    day: int
    source: str = "review"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "station": self.station,
            "outcome": self.outcome,
            "day": self.day,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Reply":
        return cls(
            station=str(data["station"]),
            outcome=str(data["outcome"]),
            day=int(data.get("day", 0)),
            source=str(data.get("source", "review")),
        )


@dataclass
class Ledger:
    sheet_name: str
    issued: list[IssuedRequest] = field(default_factory=list)
    replies: Dict[str, str] = field(default_factory=dict)
    reply_log: list[Reply] = field(default_factory=list)
    current_day: int = 1
    fingerprint: str = ""

    def __post_init__(self) -> None:
        self.issued = list(self.issued)
        self.replies = dict(self.replies)
        self.reply_log = list(self.reply_log)

    @property
    def issued_packages(self) -> frozenset[str]:
        return frozenset(record.package for record in self.issued)

    @property
    def billed_rows(self) -> int:
        return sum(record.rows for record in self.issued)

    @property
    def request_count(self) -> int:
        return len(self.issued)

    def billed_rows_on(self, day: int) -> int:
        return sum(record.rows for record in self.issued if record.day == day)

    def requests_on(self, day: int) -> int:
        return sum(1 for record in self.issued if record.day == day)

    def remaining(self, quotas: Quotas) -> Quotas:
        max_requests = (
            None
            if quotas.max_requests is None
            else max(0, quotas.max_requests - self.request_count)
        )
        max_rows = (
            None
            if quotas.max_rows is None
            else max(0, quotas.max_rows - self.billed_rows)
        )
        per_day: Dict[int, int] = {}
        if quotas.max_requests_per_day:
            for day, cap in quotas.max_requests_per_day.items():
                used = self.requests_on(day)
                per_day[day] = max(0, cap - used)
        return Quotas(
            max_requests=max_requests,
            max_rows=max_rows,
            max_requests_per_day=per_day,
            default_per_day=quotas.default_per_day,
        )

    def current_day_for(self, sheet: CollectionSheet) -> int:
        return max(self.current_day, sheet.current_day)

    def can_issue(self, package: str) -> bool:
        return package not in self.issued_packages

    def record(self, request: IssuedRequest) -> None:
        if request.package in self.issued_packages:
            raise SheetError(f"package {request.package!r} was already issued; issue it once")
        self.issued.append(request)

    def record_request(self, request: Any, condition: Optional[Mapping[str, str]] = None) -> IssuedRequest:
        record = IssuedRequest(
            package=request.package,
            day=request.day,
            predicate=request.predicate,
            format=request.format,
            rows=request.rows,
            fields=tuple(request.fields),
            stations=tuple(request.stations),
            condition=dict(condition or {}),
            note=getattr(request, "reason", ""),
        )
        self.record(record)
        return record

    def reveal(self, station: str, outcome: str, day: int, source: str = "review") -> None:
        existing = self.replies.get(station)
        if existing is not None and existing != outcome:
            raise SheetError(
                f"station {station!r} already replied {existing!r}, cannot change to {outcome!r}"
            )
        self.replies[station] = outcome
        self.reply_log.append(Reply(station=station, outcome=outcome, day=day, source=source))

    def reveal_all(self, replies: Mapping[str, str], day: int, source: str = "review") -> None:
        for station, outcome in replies.items():
            self.reveal(station, outcome, day, source)

    def advance(self, day: int) -> None:
        if day < self.current_day:
            raise SheetError("cannot move the ledger backwards in time")
        self.current_day = day

    def to_dict(self) -> Dict[str, Any]:
        return {
            "sheet": self.sheet_name,
            "fingerprint": self.fingerprint,
            "current_day": self.current_day,
            "issued": [record.to_dict() for record in self.issued],
            "billed_rows": self.billed_rows,
            "request_count": self.request_count,
            "replies": dict(self.replies),
            "reply_log": [reply.to_dict() for reply in self.reply_log],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Ledger":
        return cls(
            sheet_name=str(data.get("sheet", "sheet")),
            issued=[IssuedRequest.from_dict(r) for r in data.get("issued", [])],
            replies={str(k): str(v) for k, v in (data.get("replies") or {}).items()},
            reply_log=[Reply.from_dict(r) for r in data.get("reply_log", [])],
            current_day=int(data.get("current_day", 1)),
            fingerprint=str(data.get("fingerprint", "")),
        )

    @classmethod
    def load(cls, path: str) -> "Ledger":
        with open(path, encoding="utf-8") as handle:
            return cls.from_dict(json.load(handle))

    def dump(self, path: str) -> None:
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(self.to_dict(), handle, ensure_ascii=False, indent=2)
            handle.write("\n")

    def handoff(self, sheet: CollectionSheet, planner: Any) -> Dict[str, Any]:
        """Snapshot for the next shift: ledger, revealed replies, next requests."""

        active = sheet.with_replies(self.replies, current_day=self.current_day_for(sheet))
        plan = planner.solve(ledger=self)
        return {
            "ledger": self.to_dict(),
            "reply_conditions": dict(active.known_replies),
            "unresolved_stations": sorted(
                station
                for station in active.stations
                if station not in active.effective_known()
            ),
            "next_requests": [request.to_dict() for request in plan.next_requests],
            "feasible": plan.feasible,
            "worst_case_requests": plan.worst_case_requests,
            "worst_case_rows": plan.worst_case_rows,
            "diagnostics": list(plan.diagnostics),
        }
