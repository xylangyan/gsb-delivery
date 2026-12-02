# SPDX-FileCopyrightText: 2026 GSB1109-PERSONAL-59919
#
# SPDX-License-Identifier: Apache-2.0

"""Offline forensic replay of migrated CacheControl cache checks.

This module answers the question behind the GSB1109-PERSONAL-59919 brief:

    "An old cache-hit receipt was preserved during migration together with the
    surviving ``Cache-Control`` response headers and the ordered event stream
    (writes / explicit clears / explicit revalidations).  Each work machine's
    recorded timestamps are offset by one unknown integer second delta before
    they become the clock handed to CacheControl.  The candidate delta interval
    comes from the clock-sync sheet; all requests inside one sync period share
    the same delta."

The replay never invokes the network and never fabricates a response for a
miss.  It replays only the given local cache checks against the given stream
facts, interpreting ``Date`` / freshness / request directives with the same
rules as :class:`cachecontrol.controller.CacheController` in this snapshot
(strict ``freshness_lifetime > current_age`` comparison, ``min-fresh`` added to
the age, request ``max-age`` overriding the response lifetime, ``no-cache``
bypassing before any cache load, stale responses without an ETag being purged
while ETag/Last-Modified entries stay available for revalidation).

Two engines are provided:

* :func:`replay_machine` is a exact integer model of the controller decision
  rules with an injected clock.  It is used for the symbolic partition, which
  derives threshold cut points arithmetically and therefore handles intervals
  of billions of seconds without iterating.
* :func:`cross_check_machine` drives the real
  :class:`~cachecontrol.controller.CacheController` entry point with a
  :func:`time.time` clock double, real ``requests.PreparedRequest`` objects and
  the real ``Serializer``/msgpack path.  It is meant for short ranges and
  asserts the symbolic model and the original entry point agree for every
  enumerated offset.

Evidence (saved hit receipts and preserved deletion traces) is treated as a
constraint over offset assignments.  ``analyze_check`` returns one of
``determined`` / ``ambiguous`` / ``conflict`` and, for the ambiguous case, two
concrete replay paths that each satisfy every saved receipt and deletion trace.

Run ``python -m cachecontrol.forensics sample`` for the canonical small sample
from the brief and ``python -m cachecontrol.forensics showcase`` for the three
verdict modes.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import time
from dataclasses import dataclass, field
from email.utils import formatdate, parsedate_tz
from itertools import product
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from requests.structures import CaseInsensitiveDict

from cachecontrol.cache import DictCache
from cachecontrol.controller import PERMANENT_REDIRECT_STATUSES, CacheController

# ---------------------------------------------------------------------------
# Outcome taxonomy (coarse keys shared by the symbolic and real-controller
# engines so their observations can be compared directly).
# ---------------------------------------------------------------------------

OUTCOME_HIT = "hit"
OUTCOME_BYPASS_NO_CACHE = "bypass_no_cache"
OUTCOME_BYPASS_MAX_AGE_ZERO = "bypass_max_age_zero"
OUTCOME_BYPASS_RANGE = "bypass_range"
OUTCOME_MISS_ABSENT = "miss_absent"
OUTCOME_STALE_PURGED = "stale_purged"
OUTCOME_STALE_RETAINED = "stale_retained"
OUTCOME_INVALID_DATE_RETAINED = "invalid_date_retained"
OUTCOME_NO_DATE_PURGED = "no_date_purged"
OUTCOME_NO_DATE_RETAINED = "no_date_retained"
OUTCOME_REVALIDATE_NO_OBJECT = "revalidate_no_object"
OUTCOME_REVALIDATE_READY = "revalidate_ready"
OUTCOME_REVALIDATE_UPDATED = "revalidate_updated"
OUTCOME_WRITE = "write"
OUTCOME_CLEAR = "clear"

CHECK_OUTCOMES = {
    OUTCOME_HIT,
    OUTCOME_BYPASS_NO_CACHE,
    OUTCOME_BYPASS_MAX_AGE_ZERO,
    OUTCOME_BYPASS_RANGE,
    OUTCOME_MISS_ABSENT,
    OUTCOME_STALE_PURGED,
    OUTCOME_STALE_RETAINED,
    OUTCOME_INVALID_DATE_RETAINED,
    OUTCOME_NO_DATE_PURGED,
    OUTCOME_NO_DATE_RETAINED,
}

VERDICT_DETERMINED = "determined"
VERDICT_AMBIGUOUS = "ambiguous"
VERDICT_CONFLICT = "conflict"

# A cell partition is never expected to exceed this many cells; the guard keeps
# pathological multi-period packages fast while remaining exact.
MAX_PARTITION_CELLS = 200_000
# Short ranges are enumerated second-by-second only up to this many offsets
# per machine; larger ranges stay on the symbolic path.
SHORT_RANGE_LIMIT = 5000


# ---------------------------------------------------------------------------
# Evidence model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SyncPeriod:
    """One clock-sync (校时段) record for a work machine.

    All events of ``machine`` carrying ``period_id`` share the single unknown
    integer offset ``delta`` added to their recorded seconds before the
    CacheControl clock sees them.
    """

    period_id: str
    machine: str
    offset_low: int
    offset_high: int
    recorded_start: int | None = None
    recorded_end: int | None = None

    def __post_init__(self) -> None:
        if self.offset_low > self.offset_high:
            raise ValueError(
                f"sync period {self.period_id}: offset_low {self.offset_low} "
                f"> offset_high {self.offset_high}"
            )

    def contains(self, recorded_at: int | None) -> bool:
        if recorded_at is None:
            return False
        if self.recorded_start is not None and recorded_at < self.recorded_start:
            return False
        if self.recorded_end is not None and recorded_at > self.recorded_end:
            return False
        return True

    def to_dict(self) -> dict[str, Any]:
        return {
            "period_id": self.period_id,
            "machine": self.machine,
            "offset_low": self.offset_low,
            "offset_high": self.offset_high,
            "recorded_start": self.recorded_start,
            "recorded_end": self.recorded_end,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SyncPeriod:
        return cls(
            period_id=str(data["period_id"]),
            machine=str(data["machine"]),
            offset_low=int(data["offset_low"]),
            offset_high=int(data["offset_high"]),
            recorded_start=None if data.get("recorded_start") is None else int(data["recorded_start"]),
            recorded_end=None if data.get("recorded_end") is None else int(data["recorded_end"]),
        )


@dataclass
class Occurrence:
    """One independent stored entity occurrence (独立发生号).

    Two occurrences may share ``url`` and ``name`` (same URL, same label); the
    ``occurrence_id`` is the only identity that tells which actual write was
    used by a check.  ``date_epoch`` is the integer-second Date coordinate from
    the migration record ("Date 秒 100"); when set it is authoritative for the
    integer model and is rendered as a real HTTP Date header for the
    CacheController oracle.
    """

    occurrence_id: str
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    status: int = 200
    name: str | None = None
    date_epoch: int | None = None
    body: bytes | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "occurrence_id": self.occurrence_id,
            "url": self.url,
            "name": self.name,
            "status": self.status,
            "date_epoch": self.date_epoch,
            "headers": dict(self.headers),
            "body": None if self.body is None else self.body.decode("utf-8", "replace"),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Occurrence:
        body = data.get("body")
        return cls(
            occurrence_id=str(data["occurrence_id"]),
            url=str(data["url"]),
            headers={str(k): str(v) for k, v in dict(data.get("headers", {})).items()},
            status=int(data.get("status", 200)),
            name=None if data.get("name") is None else str(data["name"]),
            date_epoch=None if data.get("date_epoch") is None else int(data["date_epoch"]),
            body=None if body is None else str(body).encode("utf-8"),
        )


@dataclass
class StreamEvent:
    """One ordered row of the migrated event stream (流水).

    ``kind`` is one of:

    * ``write``       - a confirmed cache write; ``occurrence_id`` names the
      entity occurrence that was stored.
    * ``clear``       - a confirmed explicit cache clear/deletion trace.
    * ``revalidate``  - a confirmed explicit conditional revalidation;
      ``request_headers`` holds the validators actually sent and
      ``result_headers`` the surviving 304 header snapshot when the stream
      records one (never invented by the replay).
    * ``check``       - one given local cache check; ``request_headers`` are the
      request Cache-Control / validator headers and ``saved_result`` is the
      preserved original receipt (``"hit"`` / ``"miss"``) to verify.
    """

    event_id: str
    machine: str
    recorded_at: int | None
    kind: str
    seq: int = 0
    period_id: str | None = None
    url: str | None = None
    occurrence_id: str | None = None
    check_id: str | None = None
    request_headers: dict[str, str] = field(default_factory=dict)
    result_headers: dict[str, str] = field(default_factory=dict)
    result: str | None = None
    saved_result: str | None = None
    trace_id: str | None = None
    clear_scope: str = "url"

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "event_id": self.event_id,
            "machine": self.machine,
            "period_id": self.period_id,
            "recorded_at": self.recorded_at,
            "kind": self.kind,
            "url": self.url,
            "occurrence_id": self.occurrence_id,
            "check_id": self.check_id,
            "request_headers": dict(self.request_headers),
            "result_headers": dict(self.result_headers),
            "result": self.result,
            "saved_result": self.saved_result,
            "trace_id": self.trace_id,
            "clear_scope": self.clear_scope,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], seq: int = 0) -> StreamEvent:
        return cls(
            seq=int(data.get("seq", seq)),
            event_id=str(data["event_id"]),
            machine=str(data["machine"]),
            recorded_at=None if data.get("recorded_at") is None else int(data["recorded_at"]),
            kind=str(data["kind"]),
            period_id=None if data.get("period_id") is None else str(data["period_id"]),
            url=None if data.get("url") is None else str(data["url"]),
            occurrence_id=None if data.get("occurrence_id") is None else str(data["occurrence_id"]),
            check_id=None if data.get("check_id") is None else str(data["check_id"]),
            request_headers={
                str(k): str(v) for k, v in dict(data.get("request_headers", {})).items()
            },
            result_headers={
                str(k): str(v) for k, v in dict(data.get("result_headers", {})).items()
            },
            result=None if data.get("result") is None else str(data["result"]),
            saved_result=None if data.get("saved_result") is None else str(data["saved_result"]),
            trace_id=None if data.get("trace_id") is None else str(data["trace_id"]),
            clear_scope=str(data.get("clear_scope", "url")),
        )


@dataclass
class DeletionTrace:
    """A preserved deletion trace (删除痕迹) the replay must reproduce.

    ``ref_event`` ties the trace to a stream row (typically the check whose
    controller-side stale purge deleted the entry).  Without it the trace is
    matched by machine + normalized URL + recorded second.
    """

    trace_id: str
    machine: str
    url: str
    recorded_at: int | None = None
    ref_event: str | None = None
    occurrence_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "machine": self.machine,
            "url": self.url,
            "recorded_at": self.recorded_at,
            "ref_event": self.ref_event,
            "occurrence_id": self.occurrence_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DeletionTrace:
        return cls(
            trace_id=str(data["trace_id"]),
            machine=str(data["machine"]),
            url=str(data["url"]),
            recorded_at=None if data.get("recorded_at") is None else int(data["recorded_at"]),
            ref_event=None if data.get("ref_event") is None else str(data["ref_event"]),
            occurrence_id=None
            if data.get("occurrence_id") is None
            else str(data["occurrence_id"]),
        )


@dataclass
class EvidencePackage:
    """A complete offline evidence package for one migration question."""

    sync_periods: list[SyncPeriod] = field(default_factory=list)
    occurrences: list[Occurrence] = field(default_factory=list)
    events: list[StreamEvent] = field(default_factory=list)
    deletion_traces: list[DeletionTrace] = field(default_factory=list)
    title: str = ""

    def __post_init__(self) -> None:
        self.events.sort(key=lambda e: (e.seq, e.event_id))
        for index, event in enumerate(self.events):
            if not event.seq:
                event.seq = index + 1

    # -- loading / serialization -------------------------------------------

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EvidencePackage:
        pkg = cls(
            title=str(data.get("title", "")),
            sync_periods=[SyncPeriod.from_dict(p) for p in data.get("sync_periods", [])],
            occurrences=[Occurrence.from_dict(o) for o in data.get("occurrences", [])],
            events=[
                StreamEvent.from_dict(e, seq=index + 1)
                for index, e in enumerate(data.get("events", []))
            ],
            deletion_traces=[DeletionTrace.from_dict(t) for t in data.get("deletion_traces", [])],
        )
        pkg.normalize()
        return pkg

    @classmethod
    def load(cls, path: str | Path) -> EvidencePackage:
        with Path(path).open("r", encoding="utf-8") as handle:
            return cls.from_dict(json.load(handle))

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "sync_periods": [p.to_dict() for p in self.sync_periods],
            "occurrences": [o.to_dict() for o in self.occurrences],
            "events": [e.to_dict() for e in self.events],
            "deletion_traces": [t.to_dict() for t in self.deletion_traces],
        }

    def dump(self, path: str | Path) -> None:
        Path(path).write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    # -- indexing ----------------------------------------------------------

    def normalize(self) -> None:
        """Normalize every cache URL the way ``CacheController`` keys do."""
        for occurrence in self.occurrences:
            occurrence.url = normalize_url(occurrence.url)
        for event in self.events:
            if event.url is not None:
                event.url = normalize_url(event.url)
        for trace in self.deletion_traces:
            trace.url = normalize_url(trace.url)

    def occurrence(self, occurrence_id: str) -> Occurrence:
        for occurrence in self.occurrences:
            if occurrence.occurrence_id == occurrence_id:
                return occurrence
        raise KeyError(f"unknown occurrence_id: {occurrence_id}")

    def event(self, event_id_or_check: str) -> StreamEvent:
        for event in self.events:
            if event.event_id == event_id_or_check or event.check_id == event_id_or_check:
                return event
        raise KeyError(f"unknown event/check: {event_id_or_check}")

    def machines(self) -> list[str]:
        seen: list[str] = []
        for event in self.events:
            if event.machine not in seen:
                seen.append(event.machine)
        for period in self.sync_periods:
            if period.machine not in seen:
                seen.append(period.machine)
        return seen

    def periods_for(self, machine: str) -> list[SyncPeriod]:
        return [p for p in self.sync_periods if p.machine == machine]

    def resolve_period(self, event: StreamEvent) -> SyncPeriod:
        periods = self.periods_for(event.machine)
        if event.period_id is not None:
            for period in periods:
                if period.period_id == event.period_id:
                    return period
            raise KeyError(
                f"event {event.event_id} references unknown period {event.period_id} "
                f"on machine {event.machine}"
            )
        containing = [p for p in periods if p.contains(event.recorded_at)]
        if len(containing) == 1:
            return containing[0]
        if len(periods) == 1:
            return periods[0]
        raise ValueError(
            f"event {event.event_id} on {event.machine} at {event.recorded_at} has no "
            f"period_id and no unique sync period matches"
        )


# ---------------------------------------------------------------------------
# Header / time helpers (same parsing as CacheController)
# ---------------------------------------------------------------------------

_PARSER = CacheController(DictCache())


def normalize_url(url: str) -> str:
    """Normalize a cache key with the real ``CacheController`` rule."""
    try:
        return CacheController.cache_url(url)
    except Exception:  # pragma: no cover - defensive for non-absolute fixtures
        return url


def parse_date_epoch(value: str | None) -> int | None:
    """Parse an HTTP Date/Expires header to integer seconds since the epoch."""
    if not value:
        return None
    time_tuple = parsedate_tz(value)
    if time_tuple is None:
        return None
    return calendar_timegm(time_tuple[:6])


def calendar_timegm(components: Sequence[int]) -> int:
    import calendar

    return calendar.timegm(components)


def http_date(epoch_seconds: int) -> str:
    """Render the integer-second Date coordinate as a real GMT HTTP date."""
    return formatdate(float(epoch_seconds), usegmt=True)


def parse_cache_control(headers: Mapping[str, str]) -> dict[str, int | None]:
    """Parse Cache-Control exactly like ``CacheController.parse_cache_control``."""
    return _PARSER.parse_cache_control(CaseInsensitiveDict(headers))


def resolve_date_epoch(occurrence: Occurrence) -> int | None:
    """Authoritative Date coordinate for an occurrence.

    An explicit integer ``date_epoch`` (the migration record form "Date 秒 100")
    wins; otherwise the surviving ``Date`` header is parsed with the same
    function the controller uses.
    """
    if occurrence.date_epoch is not None:
        return occurrence.date_epoch
    return parse_date_epoch(CaseInsensitiveDict(occurrence.headers).get("date", ""))


def oracle_headers(occurrence: Occurrence) -> CaseInsensitiveDict[str]:
    """Headers fed to the real CacheController oracle.

    The integer Date coordinate is materialized as an equivalent HTTP date so
    the original entry point performs its own parsing.
    """
    headers = CaseInsensitiveDict(occurrence.headers)
    if occurrence.date_epoch is not None:
        headers["Date"] = http_date(occurrence.date_epoch)
    return headers


# ---------------------------------------------------------------------------
# Pure freshness model
# ---------------------------------------------------------------------------


@dataclass
class FreshnessDecision:
    fresh: bool
    outcome: str
    now: int
    date_epoch: int | None
    current_age: int
    freshness_lifetime: int
    min_fresh: int
    used_request_max_age: bool
    reason: str


def evaluate_check(
    *,
    status: int,
    response_headers: Mapping[str, str],
    request_headers: Mapping[str, str],
    recorded_at: int | None,
    delta: int,
    explicit_date_epoch: int | None = None,
) -> FreshnessDecision:
    """Mirror ``CacheController.cached_request`` / ``_is_fresh`` for one check.

    The clock value seen by the library is ``recorded_at + delta``.  Integer
    arithmetic is used for the symbolic model; the strict comparison
    ``freshness_lifetime > current_age`` is preserved exactly.
    """
    req_ci = CaseInsensitiveDict(request_headers)
    resp_ci = CaseInsensitiveDict(response_headers)
    request_cc = parse_cache_control(req_ci)

    # Early bypasses in cached_request, before any cache load.
    if "no-cache" in request_cc:
        return FreshnessDecision(
            False, OUTCOME_BYPASS_NO_CACHE, 0, None, 0, 0, 0, False,
            'request Cache-Control contains "no-cache"; cache bypassed before load',
        )
    if request_cc.get("max-age") == 0:
        return FreshnessDecision(
            False, OUTCOME_BYPASS_MAX_AGE_ZERO, 0, None, 0, 0, 0, False,
            'request Cache-Control max-age=0; cache bypassed before load',
        )
    if "Range" in req_ci:
        return FreshnessDecision(
            False, OUTCOME_BYPASS_RANGE, 0, None, 0, 0, 0, False,
            "request carries a Range header; partial content is never loaded",
        )

    if explicit_date_epoch is not None:
        date_epoch: int | None = explicit_date_epoch
        has_raw_date = "date" in resp_ci
    else:
        date_epoch = parse_date_epoch(resp_ci.get("date", ""))
        has_raw_date = "date" in resp_ci

    now = int(recorded_at or 0) + delta
    if date_epoch is None:
        if has_raw_date:
            # Controller: unparseable Date -> keep entry, return False, no purge.
            return FreshnessDecision(
                False, OUTCOME_INVALID_DATE_RETAINED, now, None, 0, 0, 0, False,
                "Date header present but unparseable; entry retained for revalidation",
            )
        # No Date at all: the controller falls through to the ETag purge rule.
        if "etag" not in resp_ci:
            return FreshnessDecision(
                False, OUTCOME_NO_DATE_PURGED, now, None, 0, 0, 0, False,
                "no Date header and no ETag; controller purges the entry",
            )
        return FreshnessDecision(
            False, OUTCOME_NO_DATE_RETAINED, now, None, 0, 0, 0, False,
            "no Date header but ETag present; entry retained for revalidation",
        )

    current_age = max(0, now - date_epoch)
    response_cc = parse_cache_control(resp_ci)

    freshness_lifetime = 0
    reason = "no explicit lifetime; default 0"
    resp_max_age = response_cc.get("max-age")
    if resp_max_age is not None:
        freshness_lifetime = resp_max_age
        reason = f"response max-age={resp_max_age}"
    elif "expires" in resp_ci:
        expires_epoch = parse_date_epoch(resp_ci["expires"])
        if expires_epoch is not None:
            freshness_lifetime = max(0, expires_epoch - date_epoch)
            reason = f"Expires-Date = {freshness_lifetime}"
    elif int(status) in PERMANENT_REDIRECT_STATUSES:
        return FreshnessDecision(
            True, OUTCOME_HIT, now, date_epoch, current_age, freshness_lifetime, 0, False,
            "permanent redirect without explicit expiration; heuristically fresh",
        )

    used_request_max_age = False
    request_max_age = request_cc.get("max-age")
    if request_max_age is not None:
        freshness_lifetime = request_max_age
        used_request_max_age = True
        reason = f"request max-age={request_max_age} overrides response lifetime"

    min_fresh = request_cc.get("min-fresh") or 0
    adjusted_age = current_age + min_fresh

    if freshness_lifetime > adjusted_age:
        return FreshnessDecision(
            True, OUTCOME_HIT, now, date_epoch, current_age,
            freshness_lifetime, min_fresh, used_request_max_age,
            f"fresh: lifetime {freshness_lifetime} > age {current_age} + min-fresh {min_fresh} "
            f"= {adjusted_age}",
        )

    if "etag" not in resp_ci:
        outcome = OUTCOME_STALE_PURGED
        tail = "stale and no ETag; controller deletes the entry"
    else:
        outcome = OUTCOME_STALE_RETAINED
        tail = "stale but ETag present; entry retained with conditional validators"
    return FreshnessDecision(
        False, outcome, now, date_epoch, current_age,
        freshness_lifetime, min_fresh, used_request_max_age,
        f"stale: lifetime {freshness_lifetime} <= age {current_age} + min-fresh {min_fresh} "
        f"= {adjusted_age}; {tail}",
    )


def first_stale_offset(
    *,
    status: int,
    response_headers: Mapping[str, str],
    request_headers: Mapping[str, str],
    recorded_at: int,
    date_epoch: int,
) -> int | None:
    """Smallest integer delta for which this check is not a fresh hit.

    Derived from the strict inequality so huge intervals need no enumeration.
    Returns ``None`` when the decision is offset-independent (bypass / missing
    date / permanent-redirect heuristic).
    """
    req_cc = parse_cache_control(CaseInsensitiveDict(request_headers))
    if "no-cache" in req_cc or req_cc.get("max-age") == 0:
        return None
    if "Range" in CaseInsensitiveDict(request_headers):
        return None

    resp_cc = parse_cache_control(CaseInsensitiveDict(response_headers))
    lifetime = 0
    resp_max_age = resp_cc.get("max-age")
    if resp_max_age is not None:
        lifetime = resp_max_age
    elif "expires" in CaseInsensitiveDict(response_headers):
        expires_epoch = parse_date_epoch(
            CaseInsensitiveDict(response_headers).get("expires", "")
        )
        if expires_epoch is not None:
            lifetime = max(0, expires_epoch - date_epoch)
    elif int(status) in PERMANENT_REDIRECT_STATUSES:
        return None

    request_max_age = req_cc.get("max-age")
    if request_max_age is not None:
        lifetime = request_max_age
    min_fresh = req_cc.get("min-fresh") or 0

    # Fresh iff F > max(0, t + delta - d) + m.  In the unclamped region this
    # is delta < F - t + d - m; the clamp never flips the integer predicate
    # before that boundary (see module tests for the equality cases).
    return lifetime - recorded_at + date_epoch - min_fresh


# ---------------------------------------------------------------------------
# Concrete replay
# ---------------------------------------------------------------------------


@dataclass
class Mutation:
    kind: str  # write | delete | merge
    url: str
    reason: str
    occurrence_id: str | None = None
    trace_id: str | None = None


@dataclass
class StepTrace:
    seq: int
    event_id: str
    kind: str
    machine: str
    period_id: str | None
    recorded_at: int | None
    clock: int | None
    outcome: str | None
    detail: str
    served_occurrence_id: str | None
    mutations: list[Mutation]
    cache_after: dict[str, str]
    conditional_headers: dict[str, str]
    evidence: dict[str, bool] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "event_id": self.event_id,
            "kind": self.kind,
            "machine": self.machine,
            "period_id": self.period_id,
            "recorded_at": self.recorded_at,
            "clock": self.clock,
            "outcome": self.outcome,
            "detail": self.detail,
            "served_occurrence_id": self.served_occurrence_id,
            "mutations": [m.__dict__ for m in self.mutations],
            "cache_after": dict(self.cache_after),
            "conditional_headers": dict(self.conditional_headers),
            "evidence": dict(self.evidence),
        }


@dataclass
class ReplayTrace:
    machine: str
    offsets: dict[str, int]
    steps: list[StepTrace]

    def step(self, event_id: str) -> StepTrace:
        for step in self.steps:
            if step.event_id == event_id:
                return step
        raise KeyError(event_id)

    def outcome_of(self, check_id: str) -> str | None:
        return self.step(check_id).outcome

    def to_dict(self) -> dict[str, Any]:
        return {
            "machine": self.machine,
            "offsets": dict(self.offsets),
            "steps": [s.to_dict() for s in self.steps],
        }


@dataclass
class _Entry:
    occurrence_id: str
    headers: CaseInsensitiveDict[str]
    status: int
    source_event: str


def _conditional_headers(headers: Mapping[str, str]) -> dict[str, str]:
    ci = CaseInsensitiveDict(headers)
    result: dict[str, str] = {}
    if "etag" in ci:
        result["If-None-Match"] = ci["ETag"]
    if "last-modified" in ci:
        result["If-Modified-Since"] = ci["Last-Modified"]
    return result


class _MachineReplayer:
    def __init__(self, package: EvidencePackage, machine: str, offsets: Mapping[str, int]):
        self.pkg = package
        self.machine = machine
        self.offsets = dict(offsets)
        self.store: dict[str, _Entry] = {}
        self.steps: list[StepTrace] = []

    def _delta_for(self, event: StreamEvent) -> int:
        period = self.pkg.resolve_period(event)
        if period.period_id not in self.offsets:
            raise KeyError(
                f"missing offset for period {period.period_id} "
                f"(machine {self.machine})"
            )
        return int(self.offsets[period.period_id])

    def _snapshot(self) -> dict[str, str]:
        return {url: entry.occurrence_id for url, entry in self.store.items()}

    def run(self) -> ReplayTrace:
        for event in self.pkg.events:
            if event.machine != self.machine:
                continue
            handler = getattr(self, f"_handle_{event.kind}", None)
            if handler is None:
                raise ValueError(f"unknown event kind: {event.kind} ({event.event_id})")
            handler(event)
        return ReplayTrace(machine=self.machine, offsets=dict(self.offsets), steps=self.steps)

    def _append(
        self,
        event: StreamEvent,
        *,
        clock: int | None,
        outcome: str | None,
        detail: str,
        served: str | None,
        mutations: list[Mutation],
        conditional: dict[str, str] | None = None,
    ) -> StepTrace:
        step = StepTrace(
            seq=event.seq,
            event_id=event.event_id,
            kind=event.kind,
            machine=event.machine,
            period_id=event.period_id or self._safe_period(event),
            recorded_at=event.recorded_at,
            clock=clock,
            outcome=outcome,
            detail=detail,
            served_occurrence_id=served,
            mutations=mutations,
            cache_after=self._snapshot(),
            conditional_headers=dict(conditional or {}),
        )
        self.steps.append(step)
        return step

    def _safe_period(self, event: StreamEvent) -> str | None:
        try:
            return self.pkg.resolve_period(event).period_id
        except (KeyError, ValueError):
            return event.period_id

    def _handle_write(self, event: StreamEvent) -> None:
        assert event.occurrence_id is not None
        occurrence = self.pkg.occurrence(event.occurrence_id)
        url = normalize_url(event.url or occurrence.url)
        headers = CaseInsensitiveDict(occurrence.headers)
        self.store[url] = _Entry(
            occurrence_id=occurrence.occurrence_id,
            headers=headers,
            status=occurrence.status,
            source_event=event.event_id,
        )
        self._append(
            event,
            clock=event.recorded_at,
            outcome=OUTCOME_WRITE,
            detail=f"confirmed write of occurrence {occurrence.occurrence_id} at {url}",
            served=occurrence.occurrence_id,
            mutations=[
                Mutation(
                    kind="write", url=url, reason="stream write event",
                    occurrence_id=occurrence.occurrence_id,
                )
            ],
        )

    def _handle_clear(self, event: StreamEvent) -> None:
        mutations: list[Mutation] = []
        if event.clear_scope == "all" or event.url is None:
            for url, entry in list(self.store.items()):
                mutations.append(
                    Mutation(
                        kind="delete", url=url,
                        reason="explicit cache clear (scope=all)",
                        occurrence_id=entry.occurrence_id, trace_id=event.trace_id,
                    )
                )
            self.store.clear()
            detail = f"explicit clear of entire cache ({len(mutations)} entries)"
        else:
            url = normalize_url(event.url)
            entry = self.store.pop(url, None)
            mutations.append(
                Mutation(
                    kind="delete", url=url, reason="explicit cache clear event",
                    occurrence_id=entry.occurrence_id if entry else event.occurrence_id,
                    trace_id=event.trace_id,
                )
            )
            detail = (
                f"explicit clear of {url} ({entry.occurrence_id if entry else 'absent'})"
            )
        self._append(
            event, clock=event.recorded_at, outcome=OUTCOME_CLEAR, detail=detail,
            served=None, mutations=mutations,
        )

    def _handle_check(self, event: StreamEvent) -> None:
        delta = self._delta_for(event)
        clock = None if event.recorded_at is None else event.recorded_at + delta
        url = normalize_url(event.url or "")
        entry = self.store.get(url)

        if entry is None:
            decision = evaluate_check(
                status=200,
                response_headers={},
                request_headers=event.request_headers,
                recorded_at=event.recorded_at,
                delta=delta,
            )
            self._append(
                event, clock=clock, outcome=OUTCOME_MISS_ABSENT,
                detail=f"no cached occurrence at {url}; {decision.reason}",
                served=None, mutations=[],
            )
            return

        occurrence = self.pkg.occurrence(entry.occurrence_id)
        decision = evaluate_check(
            status=entry.status,
            response_headers=entry.headers,
            request_headers=event.request_headers,
            recorded_at=event.recorded_at,
            delta=delta,
            explicit_date_epoch=occurrence.date_epoch,
        )
        conditional = _conditional_headers(entry.headers)

        mutations: list[Mutation] = []
        served: str | None = None
        if decision.fresh:
            served = entry.occurrence_id
        elif decision.outcome in (OUTCOME_STALE_PURGED, OUTCOME_NO_DATE_PURGED):
            self.store.pop(url, None)
            mutations.append(
                Mutation(
                    kind="delete", url=url, reason=f"controller purge: {decision.reason}",
                    occurrence_id=entry.occurrence_id,
                )
            )

        self._append(
            event,
            clock=clock,
            outcome=decision.outcome,
            detail=decision.reason,
            served=served,
            mutations=mutations,
            conditional=conditional,
        )

    def _handle_revalidate(self, event: StreamEvent) -> None:
        delta = self._delta_for(event)
        clock = None if event.recorded_at is None else event.recorded_at + delta
        url = normalize_url(event.url or "")
        entry = self.store.get(url)
        validators = _conditional_headers(event.request_headers)

        if entry is None:
            self._append(
                event, clock=clock, outcome=OUTCOME_REVALIDATE_NO_OBJECT,
                detail=(
                    f"explicit revalidation at {url} but no cached object exists; "
                    "nothing to revalidate (no network response fabricated)"
                ),
                served=None, mutations=[],
                conditional={},
            )
            return

        current_validators = _conditional_headers(entry.headers)
        mismatched = {
            k: (validators.get(k), current_validators.get(k))
            for k in ("If-None-Match", "If-Modified-Since")
            if k in validators and validators[k] != current_validators.get(k)
        }

        mutations: list[Mutation] = []
        outcome = OUTCOME_REVALIDATE_READY
        detail_parts = [
            f"revalidation possible for occurrence {entry.occurrence_id} at {url}",
            f"validators={current_validators or 'none'}",
        ]
        if mismatched:
            detail_parts.append(f"WARNING validator mismatch: {mismatched}")

        if event.result == "304" and event.result_headers:
            # Mirror CacheController.update_cached_response: merge 304 headers
            # except Content-Length, restore status 200, keep the body.
            merged = CaseInsensitiveDict(entry.headers)
            for key, value in event.result_headers.items():
                if key.lower() == "content-length":
                    continue
                merged[key] = value
            entry.headers = merged
            entry.status = 200
            mutations.append(
                Mutation(
                    kind="merge", url=url,
                    reason="applied given 304 header snapshot (update_cached_response)",
                    occurrence_id=entry.occurrence_id,
                )
            )
            outcome = OUTCOME_REVALIDATE_UPDATED
            detail_parts.append("304 headers merged into the retained occurrence")
            current_validators = _conditional_headers(entry.headers)

        self._append(
            event,
            clock=clock,
            outcome=outcome,
            detail="; ".join(detail_parts),
            served=entry.occurrence_id,
            mutations=mutations,
            conditional=current_validators,
        )


def replay_machine(
    package: EvidencePackage, machine: str, offsets: Mapping[str, int]
) -> ReplayTrace:
    """Replay one machine's stream with a concrete offset assignment."""
    return _MachineReplayer(package, machine, offsets).run()


def replay_package(
    package: EvidencePackage, offsets: Mapping[str, Mapping[str, int]]
) -> dict[str, ReplayTrace]:
    return {
        machine: replay_machine(package, machine, offsets.get(machine, {}))
        for machine in package.machines()
    }


# ---------------------------------------------------------------------------
# Evidence evaluation (receipts + deletion traces)
# ---------------------------------------------------------------------------


@dataclass
class EvidenceReport:
    ok: bool
    receipt_checks: list[dict[str, Any]] = field(default_factory=list)
    deletion_traces: list[dict[str, Any]] = field(default_factory=list)
    revalidations: list[dict[str, Any]] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "receipt_checks": self.receipt_checks,
            "deletion_traces": self.deletion_traces,
            "revalidations": self.revalidations,
            "failures": self.failures,
        }


def evaluate_evidence(package: EvidencePackage, trace: ReplayTrace) -> EvidenceReport:
    """Check a concrete replay path against every saved receipt/trace."""
    report = EvidenceReport(ok=True)
    steps_by_id = {step.event_id: step for step in trace.steps}

    for event in package.events:
        if event.machine != trace.machine:
            continue
        if event.kind == "check" and event.saved_result is not None:
            step = steps_by_id.get(event.event_id)
            actual = step.outcome if step else None
            if event.saved_result == "hit":
                satisfied = actual == OUTCOME_HIT
                expected = OUTCOME_HIT
            elif event.saved_result == "miss":
                satisfied = actual is not None and actual != OUTCOME_HIT
                expected = "non-hit"
            else:
                satisfied = True
                expected = event.saved_result
            record = {
                "check_id": event.check_id or event.event_id,
                "event_id": event.event_id,
                "saved_result": event.saved_result,
                "replayed_outcome": actual,
                "satisfied": satisfied,
            }
            report.receipt_checks.append(record)
            if not satisfied:
                report.ok = False
                report.failures.append(
                    f"receipt {event.check_id or event.event_id} claims "
                    f"{event.saved_result} but replay gives {actual}"
                )

        if event.kind == "revalidate" and event.request_headers:
            step = steps_by_id.get(event.event_id)
            ready = step is not None and step.outcome in (
                OUTCOME_REVALIDATE_READY,
                OUTCOME_REVALIDATE_UPDATED,
            )
            record = {
                "event_id": event.event_id,
                "replayed_outcome": step.outcome if step else None,
                "revalidation_available": ready,
            }
            report.revalidations.append(record)
            if not ready:
                report.ok = False
                report.failures.append(
                    f"explicit revalidation {event.event_id} has conditional headers but "
                    "the replay has no matching retained object"
                )

    for trace_evidence in package.deletion_traces:
        if trace_evidence.machine != trace.machine:
            continue
        matched: StepTrace | None = None
        mutation: Mutation | None = None
        if trace_evidence.ref_event is not None:
            step = steps_by_id.get(trace_evidence.ref_event)
            if step is not None:
                for candidate in step.mutations:
                    if candidate.kind == "delete" and normalize_url(trace_evidence.url) == candidate.url:
                        if (
                            trace_evidence.occurrence_id is None
                            or candidate.occurrence_id == trace_evidence.occurrence_id
                        ):
                            matched, mutation = step, candidate
                            break
        else:
            for step in trace.steps:
                for candidate in step.mutations:
                    if candidate.kind != "delete":
                        continue
                    if normalize_url(trace_evidence.url) != candidate.url:
                        continue
                    if (
                        trace_evidence.recorded_at is not None
                        and step.recorded_at != trace_evidence.recorded_at
                    ):
                        continue
                    if (
                        trace_evidence.occurrence_id is not None
                        and candidate.occurrence_id != trace_evidence.occurrence_id
                    ):
                        continue
                    matched, mutation = step, candidate
                    break
                if matched is not None:
                    break

        satisfied = matched is not None
        record = {
            "trace_id": trace_evidence.trace_id,
            "url": trace_evidence.url,
            "ref_event": trace_evidence.ref_event,
            "recorded_at": trace_evidence.recorded_at,
            "satisfied": satisfied,
            "mutation_event": matched.event_id if matched else None,
            "mutation_reason": mutation.reason if mutation else None,
            "occurrence_id": mutation.occurrence_id if mutation else None,
        }
        report.deletion_traces.append(record)
        if not satisfied:
            report.ok = False
            report.failures.append(
                f"deletion trace {trace_evidence.trace_id} for {trace_evidence.url} "
                "has no matching delete mutation on this replay path"
            )

    # Clear events carrying trace ids are stream-confirmed deletions; the
    # replayer always applies them, so they are satisfied by construction and
    # are reported for completeness.
    for event in package.events:
        if event.machine != trace.machine or event.kind != "clear" or not event.trace_id:
            continue
        step = steps_by_id.get(event.event_id)
        report.deletion_traces.append(
            {
                "trace_id": event.trace_id,
                "url": event.url,
                "ref_event": event.event_id,
                "recorded_at": event.recorded_at,
                "satisfied": step is not None and any(
                    m.kind == "delete" for m in step.mutations
                ),
                "mutation_event": event.event_id,
                "mutation_reason": "stream clear event applied",
                "occurrence_id": None,
            }
        )

    return report


# ---------------------------------------------------------------------------
# Symbolic partition over offset intervals
# ---------------------------------------------------------------------------


@dataclass
class Segment:
    low: int
    high: int

    def __contains__(self, value: int) -> bool:
        return self.low <= value <= self.high

    def to_dict(self) -> dict[str, Any]:
        return {"low": self.low, "high": self.high}


@dataclass
class PeriodPartition:
    period: SyncPeriod
    segments: list[Segment]
    cuts: list[int]


@dataclass
class Cell:
    offsets: dict[str, int]
    ranges: dict[str, Segment]
    trace: ReplayTrace
    evidence: EvidenceReport


@dataclass
class MachinePartition:
    machine: str
    period_partitions: list[PeriodPartition]
    cells: list[Cell]

    def feasible_cells(self) -> list[Cell]:
        return [cell for cell in self.cells if cell.evidence.ok]


def _collect_cuts(package: EvidencePackage, machine: str) -> dict[str, list[int]]:
    cuts_by_period: dict[str, set[int]] = {
        period.period_id: set() for period in package.periods_for(machine)
    }
    occurrences_by_url: dict[str, list[Occurrence]] = {}
    for occurrence in package.occurrences:
        occurrences_by_url.setdefault(occurrence.url, []).append(occurrence)

    for event in package.events:
        if event.machine != machine or event.kind != "check" or event.recorded_at is None:
            continue
        period = package.resolve_period(event)
        url = normalize_url(event.url or "")
        candidates = occurrences_by_url.get(url, [])
        if not candidates:
            continue
        for occurrence in candidates:
            date_epoch = resolve_date_epoch(occurrence)
            # Occurrences without a parseable Date coordinate have no
            # offset-dependent freshness threshold.
            if date_epoch is None:
                continue
            cut = first_stale_offset(
                status=occurrence.status,
                response_headers=oracle_headers(occurrence),
                request_headers=event.request_headers,
                recorded_at=event.recorded_at,
                date_epoch=date_epoch,
            )
            if cut is not None:
                cuts_by_period[period.period_id].add(cut)
    return {pid: sorted(cuts) for pid, cuts in cuts_by_period.items()}


def _segments_for(period: SyncPeriod, cuts: Sequence[int]) -> list[Segment]:
    boundaries = sorted({
        cut for cut in cuts if period.offset_low < cut <= period.offset_high
    })
    segments: list[Segment] = []
    start = period.offset_low
    for cut in boundaries:
        if start <= cut - 1:
            segments.append(Segment(start, cut - 1))
        start = cut
    segments.append(Segment(start, period.offset_high))
    return segments


def partition_machine(package: EvidencePackage, machine: str) -> MachinePartition:
    """Partition each period domain into uniform outcome cells.

    Every freshness flip is an integer threshold collected arithmetically, so
    cell outcomes are constant inside a segment without scanning seconds.
    """
    periods = package.periods_for(machine)
    cuts_by_period = _collect_cuts(package, machine)
    period_partitions: list[PeriodPartition] = []
    segment_choices: list[tuple[SyncPeriod, list[Segment]]] = []
    for period in periods:
        segments = _segments_for(period, cuts_by_period.get(period.period_id, []))
        period_partitions.append(
            PeriodPartition(period=period, segments=segments, cuts=cuts_by_period.get(period.period_id, []))
        )
        segment_choices.append((period, segments))

    cells: list[Cell] = []
    for combo in product(*(segments for _, segments in segment_choices)):
        if len(cells) >= MAX_PARTITION_CELLS:
            raise RuntimeError(
                f"partition for machine {machine} exceeds {MAX_PARTITION_CELLS} cells; "
                "narrow the sync intervals or split the package"
            )
        offsets = {
            period.period_id: segment.low
            for (period, _), segment in zip(segment_choices, combo)
        }
        ranges = {
            period.period_id: segment
            for (period, _), segment in zip(segment_choices, combo)
        }
        trace = replay_machine(package, machine, offsets)
        evidence = evaluate_evidence(package, trace)
        cells.append(Cell(offsets=offsets, ranges=ranges, trace=trace, evidence=evidence))

    return MachinePartition(machine=machine, period_partitions=period_partitions, cells=cells)


def merge_intervals(values: Sequence[int]) -> list[tuple[int, int]]:
    """Merge a sorted/unsorted integer value set into inclusive intervals."""
    if not values:
        return []
    ordered = sorted(values)
    intervals: list[list[int]] = [[ordered[0], ordered[0]]]
    for value in ordered[1:]:
        if value == intervals[-1][1] + 1:
            intervals[-1][1] = value
        else:
            intervals.append([value, value])
    return [(lo, hi) for lo, hi in intervals]


def merge_interval_ranges(ranges: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    """Merge inclusive integer ranges without expanding their seconds."""
    if not ranges:
        return []
    ordered = sorted((lo, hi) for lo, hi in ranges if lo <= hi)
    merged: list[list[int]] = [[ordered[0][0], ordered[0][1]]]
    for low, high in ordered[1:]:
        if low <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], high)
        else:
            merged.append([low, high])
    return [(lo, hi) for lo, hi in merged]


def feasible_offset_intervals(
    partition: MachinePartition,
) -> dict[str, list[tuple[int, int]]]:
    """Project feasible cells onto each period as merged integer intervals.

    Segment ranges are merged arithmetically, so billion-second domains never
    get expanded second by second.
    """
    result: dict[str, list[tuple[int, int]]] = {}
    for pp in partition.period_partitions:
        pid = pp.period.period_id
        ranges = [
            (cell.ranges[pid].low, cell.ranges[pid].high)
            for cell in partition.feasible_cells()
        ]
        result[pid] = merge_interval_ranges(ranges)
    return result


# ---------------------------------------------------------------------------
# Verdict analysis
# ---------------------------------------------------------------------------


@dataclass
class ReplayPath:
    """One concrete offset assignment and its fully replayed evidence path."""

    offsets: dict[str, int]
    target_outcome: str
    cell_ranges: dict[str, Segment]
    trace: ReplayTrace
    evidence: EvidenceReport
    is_boundary_pair: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "offsets": dict(self.offsets),
            "target_outcome": self.target_outcome,
            "cell_ranges": {pid: seg.to_dict() for pid, seg in self.cell_ranges.items()},
            "trace": self.trace.to_dict(),
            "evidence": self.evidence.to_dict(),
            "is_boundary_pair": self.is_boundary_pair,
        }


@dataclass
class Verdict:
    check_id: str
    machine: str
    status: str
    target_outcome: str | None
    saved_result: str | None
    receipt_supported: bool | None
    feasible_intervals: dict[str, list[tuple[int, int]]]
    paths: list[ReplayPath]
    contradictions: list[str]
    branch_points: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "machine": self.machine,
            "status": self.status,
            "target_outcome": self.target_outcome,
            "saved_result": self.saved_result,
            "receipt_supported": self.receipt_supported,
            "feasible_intervals": {
                pid: [[lo, hi] for lo, hi in intervals]
                for pid, intervals in self.feasible_intervals.items()
            },
            "paths": [path.to_dict() for path in self.paths],
            "contradictions": self.contradictions,
            "branch_points": self.branch_points,
        }


def _concrete_paths_for_outcomes(
    package: EvidencePackage,
    partition: MachinePartition,
    check_event: StreamEvent,
) -> list[ReplayPath]:
    """Pick one concrete replay path per distinct target outcome.

    For single-period machines the chosen offsets are boundary-neighbour values
    (the closest pair across outcome regions), which is exactly the
    ``delta = -2`` / ``delta = -1`` style pair the brief calls the two replay
    paths.
    """
    target_id = check_event.event_id
    feasible = partition.feasible_cells()
    by_outcome: dict[str, list[Cell]] = {}
    for cell in feasible:
        step = cell.trace.step(target_id)
        by_outcome.setdefault(step.outcome or "unknown", []).append(cell)

    paths: list[ReplayPath] = []
    single_period = len(partition.period_partitions) == 1
    if single_period:
        pid = partition.period_partitions[0].period.period_id
        cut_values = sorted(
            cut
            for pp in partition.period_partitions
            for cut in pp.cuts
        )
        # Concrete candidates are the segment endpoints of feasible cells;
        # outcomes are constant inside a segment by the cut partition.
        concrete: dict[int, tuple[str, ReplayTrace, EvidenceReport, Cell]] = {}
        for cell in feasible:
            segment = cell.ranges[pid]
            for value in (segment.low, segment.high):
                if value in concrete:
                    continue
                trace = replay_machine(package, partition.machine, {pid: value})
                evidence = evaluate_evidence(package, trace)
                outcome = trace.step(target_id).outcome or "unknown"
                concrete[value] = (outcome, trace, evidence, cell)

        values_by_outcome: dict[str, list[int]] = {}
        for value, (outcome, *_rest) in concrete.items():
            values_by_outcome.setdefault(outcome, []).append(value)

        def make_path(value: int, *, boundary_pair: bool) -> ReplayPath:
            outcome, trace, evidence, cell = concrete[value]
            return ReplayPath(
                offsets={pid: value},
                target_outcome=outcome,
                cell_ranges={pid: cell.ranges[pid]},
                trace=trace,
                evidence=evidence,
                is_boundary_pair=boundary_pair,
            )

        if len(values_by_outcome) >= 2:
            # Pick the closest pair of offsets with different target outcomes:
            # these are the two boundary-neighbour replay paths (e.g. -2 hit
            # and -1 stale-purge in the canonical sample).
            pair: tuple[int, int] | None = None
            best_distance: int | None = None
            values = sorted(concrete)
            for i, value_a in enumerate(values):
                for value_b in values[i + 1 :]:
                    outcome_a = concrete[value_a][0]
                    outcome_b = concrete[value_b][0]
                    if outcome_a == outcome_b:
                        continue
                    distance = value_b - value_a
                    if best_distance is None or distance < best_distance:
                        best_distance = distance
                        pair = (value_a, value_b)
            if pair is not None:
                paths.append(make_path(pair[0], boundary_pair=True))
                paths.append(make_path(pair[1], boundary_pair=True))
            # Remaining outcome regions get one representative each.
            represented = {concrete[v][0] for v in pair} if pair else set()
            for outcome, outcome_values in values_by_outcome.items():
                if outcome in represented:
                    continue
                paths.append(make_path(sorted(outcome_values)[0], boundary_pair=False))
        else:
            # For a single determined outcome choose the candidate adjacent to
            # a partition cut (the edge that a competing offset would cross).
            chosen_value = sorted(concrete)[0]
            best_gap: int | None = None
            for value in concrete:
                gap = min(
                    (min(abs(value - cut), abs(value - (cut - 1))) for cut in cut_values),
                    default=0,
                )
                if best_gap is None or gap < best_gap:
                    best_gap = gap
                    chosen_value = value
            paths.append(make_path(chosen_value, boundary_pair=False))
        return paths

    for outcome, cells in by_outcome.items():
        cell = cells[0]
        paths.append(
            ReplayPath(
                offsets=dict(cell.offsets),
                target_outcome=outcome,
                cell_ranges=dict(cell.ranges),
                trace=cell.trace,
                evidence=cell.evidence,
                is_boundary_pair=len(by_outcome) == 2,
            )
        )
    return paths


def branch_points(cells: Sequence[Cell]) -> list[dict[str, Any]]:
    """Earliest stream positions where cell outcomes diverge, in order."""
    if not cells:
        return []
    event_ids = [step.event_id for step in cells[0].trace.steps]
    points: list[dict[str, Any]] = []
    for index, event_id in enumerate(event_ids):
        outcomes = {
            cell.trace.step(event_id).outcome for cell in cells
        }
        if len(outcomes) > 1:
            downstream: list[dict[str, Any]] = []
            for later in cells[0].trace.steps[index + 1 :]:
                later_outcomes = {
                    cell.trace.step(later.event_id).outcome for cell in cells
                }
                if len(later_outcomes) > 1:
                    downstream.append(
                        {
                            "seq": later.seq,
                            "event_id": later.event_id,
                            "kind": later.kind,
                            "outcomes": sorted(o for o in later_outcomes if o),
                        }
                    )
                    if len(downstream) >= 5:
                        break
            points.append(
                {
                    "seq": cells[0].trace.step(event_id).seq,
                    "event_id": event_id,
                    "kind": cells[0].trace.step(event_id).kind,
                    "outcomes": sorted(o for o in outcomes if o),
                    "first_downstream_changes": downstream,
                }
            )
    return points


def analyze_check(package: EvidencePackage, check_id: str) -> Verdict:
    """Classify one specified check as determined / ambiguous / conflict."""
    check_event = package.event(check_id)
    if check_event.kind != "check":
        raise ValueError(f"{check_id} is not a check event (kind={check_event.kind})")

    partition = partition_machine(package, check_event.machine)
    feasible = partition.feasible_cells()
    intervals = feasible_offset_intervals(partition)
    # Verdicts describe the evidence-admissible paths; with no admissible path
    # fall back to the raw partition for diagnostic branch locations.
    points = branch_points(feasible if feasible else partition.cells)

    contradictions: list[str] = []
    if not feasible:
        # Replay at domain representatives to collect the concrete failures.
        for cell in partition.cells[:5]:
            for failure in cell.evidence.failures:
                if failure not in contradictions:
                    contradictions.append(f"offset {cell.offsets}: {failure}")
        status = VERDICT_CONFLICT
        target_outcome = None
        paths: list[ReplayPath] = []
    else:
        target_outcomes = {
            cell.trace.step(check_event.event_id).outcome for cell in feasible
        }
        if len(target_outcomes) == 1:
            status = VERDICT_DETERMINED
            target_outcome = next(iter(target_outcomes))
            paths = _concrete_paths_for_outcomes(package, partition, check_event)
        else:
            status = VERDICT_AMBIGUOUS
            target_outcome = "|".join(sorted(o for o in target_outcomes if o))
            paths = _concrete_paths_for_outcomes(package, partition, check_event)

    receipt_supported: bool | None = None
    if check_event.saved_result == "hit":
        if status == VERDICT_CONFLICT:
            receipt_supported = False
        elif paths:
            receipt_supported = all(p.target_outcome == OUTCOME_HIT for p in paths)
    elif check_event.saved_result == "miss" and paths:
        receipt_supported = all(p.target_outcome != OUTCOME_HIT for p in paths)

    return Verdict(
        check_id=check_event.check_id or check_event.event_id,
        machine=check_event.machine,
        status=status,
        target_outcome=target_outcome,
        saved_result=check_event.saved_result,
        receipt_supported=receipt_supported,
        feasible_intervals=intervals,
        paths=paths,
        contradictions=contradictions,
        branch_points=points,
    )


# ---------------------------------------------------------------------------
# Machine / entity queries and explicit divergence
# ---------------------------------------------------------------------------


@dataclass
class MachineReport:
    machine: str
    periods: list[dict[str, Any]]
    feasible_intervals: dict[str, list[tuple[int, int]]]
    branch_points: list[dict[str, Any]]
    cell_count: int
    feasible_cell_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "machine": self.machine,
            "periods": self.periods,
            "feasible_intervals": {
                pid: [[lo, hi] for lo, hi in intervals]
                for pid, intervals in self.feasible_intervals.items()
            },
            "branch_points": self.branch_points,
            "cell_count": self.cell_count,
            "feasible_cell_count": self.feasible_cell_count,
        }


def machine_report(package: EvidencePackage, machine: str) -> MachineReport:
    partition = partition_machine(package, machine)
    return MachineReport(
        machine=machine,
        periods=[p.to_dict() for p in package.periods_for(machine)],
        feasible_intervals=feasible_offset_intervals(partition),
        branch_points=branch_points(partition.cells),
        cell_count=len(partition.cells),
        feasible_cell_count=len(partition.feasible_cells()),
    )


@dataclass
class EntityReport:
    occurrence_id: str
    url: str
    name: str | None
    machine: str
    period_id: str | None
    headers: dict[str, str]
    date_epoch: int | None
    same_url_occurrences: list[dict[str, Any]]
    lifecycle: list[dict[str, Any]]
    feasible_intervals: dict[str, list[tuple[int, int]]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "occurrence_id": self.occurrence_id,
            "url": self.url,
            "name": self.name,
            "machine": self.machine,
            "period_id": self.period_id,
            "headers": self.headers,
            "date_epoch": self.date_epoch,
            "same_url_occurrences": self.same_url_occurrences,
            "lifecycle": self.lifecycle,
            "feasible_intervals": {
                pid: [[lo, hi] for lo, hi in intervals]
                for pid, intervals in self.feasible_intervals.items()
            },
        }


def entity_report(package: EvidencePackage, occurrence_id: str) -> EntityReport:
    occurrence = package.occurrence(occurrence_id)
    write_event = next(
        (e for e in package.events if e.kind == "write" and e.occurrence_id == occurrence_id),
        None,
    )
    if write_event is None:
        raise ValueError(f"occurrence {occurrence_id} has no write event in the stream")
    period = package.resolve_period(write_event)
    partition = partition_machine(package, write_event.machine)

    lifecycle: list[dict[str, Any]] = []
    for cell in partition.feasible_cells():
        for step in cell.trace.steps:
            touched = (
                step.served_occurrence_id == occurrence_id
                or any(m.occurrence_id == occurrence_id for m in step.mutations)
            )
            if touched:
                lifecycle.append(
                    {
                        "offset": cell.offsets.get(period.period_id),
                        "event_id": step.event_id,
                        "seq": step.seq,
                        "kind": step.kind,
                        "outcome": step.outcome,
                        "served": step.served_occurrence_id,
                        "mutations": [m.__dict__ for m in step.mutations],
                    }
                )
    # Deduplicate lifecycle rows by (event, outcome) while keeping offset info.
    deduped: list[dict[str, Any]] = []
    seen: set[tuple[str, str | None]] = set()
    for row in lifecycle:
        key = (row["event_id"], row["outcome"])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(row)

    same_url = [
        {
            "occurrence_id": other.occurrence_id,
            "name": other.name,
            "date_epoch": other.date_epoch,
            "status": other.status,
            "write_event": next(
                (e.event_id for e in package.events
                 if e.kind == "write" and e.occurrence_id == other.occurrence_id),
                None,
            ),
        }
        for other in package.occurrences
        if other.url == occurrence.url
    ]

    return EntityReport(
        occurrence_id=occurrence.occurrence_id,
        url=occurrence.url,
        name=occurrence.name,
        machine=write_event.machine,
        period_id=period.period_id,
        headers=dict(occurrence.headers),
        date_epoch=occurrence.date_epoch,
        same_url_occurrences=same_url,
        lifecycle=deduped,
        feasible_intervals=feasible_offset_intervals(partition),
    )


@dataclass
class DivergenceReport:
    machine: str
    offset_a: dict[str, int]
    offset_b: dict[str, int]
    first_seq: int | None
    first_event_id: str | None
    first_detail: str | None
    comparison: list[dict[str, Any]]
    downstream_changes: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "machine": self.machine,
            "offset_a": self.offset_a,
            "offset_b": self.offset_b,
            "first_seq": self.first_seq,
            "first_event_id": self.first_event_id,
            "first_detail": self.first_detail,
            "comparison": self.comparison,
            "downstream_changes": self.downstream_changes,
        }


def first_divergence(
    package: EvidencePackage,
    machine: str,
    offset_a: int | Mapping[str, int],
    offset_b: int | Mapping[str, int],
) -> DivergenceReport:
    """Replay two assignments and locate the first event whose result differs.

    Also reports the first later checks whose conclusion changes because of the
    earlier divergence (the "first position that changes subsequent
    conclusions").
    """
    periods = package.periods_for(machine)

    def normalize(value: int | Mapping[str, int]) -> dict[str, int]:
        if isinstance(value, Mapping):
            return dict(value)
        if len(periods) != 1:
            raise ValueError("integer offset requires exactly one sync period for the machine")
        return {periods[0].period_id: int(value)}

    offsets_a = normalize(offset_a)
    offsets_b = normalize(offset_b)
    trace_a = replay_machine(package, machine, offsets_a)
    trace_b = replay_machine(package, machine, offsets_b)

    comparison: list[dict[str, Any]] = []
    first_index: int | None = None
    for index, (step_a, step_b) in enumerate(zip(trace_a.steps, trace_b.steps)):
        differs = (
            step_a.outcome != step_b.outcome
            or [m.kind + ":" + (m.occurrence_id or "") for m in step_a.mutations]
            != [m.kind + ":" + (m.occurrence_id or "") for m in step_b.mutations]
            or step_a.cache_after != step_b.cache_after
        )
        row = {
            "seq": step_a.seq,
            "event_id": step_a.event_id,
            "kind": step_a.kind,
            "outcome_a": step_a.outcome,
            "outcome_b": step_b.outcome,
            "detail_a": step_a.detail,
            "detail_b": step_b.detail,
            "differs": differs,
        }
        comparison.append(row)
        if differs and first_index is None:
            first_index = index

    downstream: list[dict[str, Any]] = []
    if first_index is not None:
        for step_a, step_b in zip(trace_a.steps[first_index + 1 :], trace_b.steps[first_index + 1 :]):
            if step_a.outcome != step_b.outcome or step_a.cache_after != step_b.cache_after:
                downstream.append(
                    {
                        "seq": step_a.seq,
                        "event_id": step_a.event_id,
                        "kind": step_a.kind,
                        "outcome_a": step_a.outcome,
                        "outcome_b": step_b.outcome,
                        "detail_a": step_a.detail,
                        "detail_b": step_b.detail,
                    }
                )

    first_step_a = trace_a.steps[first_index] if first_index is not None else None
    return DivergenceReport(
        machine=machine,
        offset_a=offsets_a,
        offset_b=offsets_b,
        first_seq=first_step_a.seq if first_step_a else None,
        first_event_id=first_step_a.event_id if first_step_a else None,
        first_detail=(
            f"path A ({offsets_a}): {first_step_a.outcome} - {first_step_a.detail}; "
            f"path B ({offsets_b}): {trace_b.steps[first_index].outcome} - "
            f"{trace_b.steps[first_index].detail}"
            if first_step_a and first_index is not None
            else None
        ),
        comparison=comparison,
        downstream_changes=downstream,
    )


# ---------------------------------------------------------------------------
# Real CacheController oracle with a clock double
# ---------------------------------------------------------------------------


class _OracleResponse:
    """Minimal urllib3/requests-compatible response double for the Serializer."""

    version = 11
    reason = "OK"
    decode_content = False

    def __init__(
        self, status: int, headers: Mapping[str, str], body: bytes = b"forensic-body"
    ) -> None:
        self.status = status
        self.headers = CaseInsensitiveDict(headers)
        self._body = body

    def read(self, decode_content: bool = False) -> bytes:  # noqa: ARG002
        return self._body


@contextlib.contextmanager
def clock_double(now: float) -> Iterator[None]:
    """Replace the stdlib clock that ``cachecontrol.controller.time`` calls."""
    real_time = time.time
    time.time = lambda: now  # type: ignore[assignment]
    try:
        yield
    finally:
        time.time = real_time


def _prepared_request(url: str, headers: Mapping[str, str] | None = None):
    import requests

    return requests.Request("GET", url, headers=dict(headers or {})).prepare()


@dataclass
class OracleObservation:
    event_id: str
    outcome: str | None
    presence_after: bool
    conditional_headers: dict[str, str]
    served_validator: str | None


@dataclass
class CrossCheckReport:
    machine: str
    offsets: dict[str, int]
    ok: bool
    mismatches: list[dict[str, Any]] = field(default_factory=list)
    observations: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "machine": self.machine,
            "offsets": dict(self.offsets),
            "ok": self.ok,
            "mismatches": self.mismatches,
            "observations": self.observations,
        }


def cross_check_machine(
    package: EvidencePackage, machine: str, offsets: Mapping[str, int]
) -> CrossCheckReport:
    """Replay one assignment through the REAL CacheController entry point.

    Writes go through ``CacheController.cache_response`` with the real
    Serializer/msgpack; checks go through ``cached_request`` under a
    ``time.time`` double; clear/revalidate rows use ``cache.delete`` and
    ``update_cached_response`` exactly as the adapter would.
    """
    controller = CacheController(DictCache())
    observations: list[OracleObservation] = []
    mismatches: list[dict[str, Any]] = []

    pure_trace = replay_machine(package, machine, offsets)
    pure_by_event = {step.event_id: step for step in pure_trace.steps}

    for event in package.events:
        if event.machine != machine:
            continue
        url = normalize_url(event.url or "")

        if event.kind == "write":
            occurrence = package.occurrence(event.occurrence_id or "")
            write_req = _prepared_request(normalize_url(event.url or occurrence.url))
            response = _OracleResponse(
                status=occurrence.status,
                headers=oracle_headers(occurrence),
                body=occurrence.body or b"forensic-body",
            )
            controller.cache_response(write_req, response, body=response._body)
            observations.append(
                OracleObservation(event.event_id, OUTCOME_WRITE, True, {}, occurrence.occurrence_id)
            )

        elif event.kind == "clear":
            if event.clear_scope == "all" or event.url is None:
                controller.cache.data.clear()
            else:
                controller.cache.delete(controller.cache_url(url))
            observations.append(
                OracleObservation(
                    event.event_id, OUTCOME_CLEAR,
                    controller.cache.get(controller.cache_url(url)) is not None
                    if event.url else False,
                    {},
                    None,
                )
            )

        elif event.kind == "check":
            period = package.resolve_period(event)
            delta = int(offsets[period.period_id])
            now = (event.recorded_at or 0) + delta
            req = _prepared_request(url, event.request_headers)
            key = controller.cache_url(url)
            presence_before = controller.cache.get(key) is not None
            with clock_double(float(now)):
                cached = controller.cached_request(req)
            if cached is not False and cached is not None:
                with contextlib.suppress(Exception):
                    cached.close()
                oracle_outcome = OUTCOME_HIT
            else:
                presence_after = controller.cache.get(key) is not None
                if not presence_before:
                    oracle_outcome = OUTCOME_MISS_ABSENT
                elif not presence_after:
                    oracle_outcome = OUTCOME_STALE_PURGED
                else:
                    req_cc = parse_cache_control(event.request_headers)
                    if "no-cache" in req_cc:
                        oracle_outcome = OUTCOME_BYPASS_NO_CACHE
                    elif req_cc.get("max-age") == 0:
                        oracle_outcome = OUTCOME_BYPASS_MAX_AGE_ZERO
                    elif "Range" in CaseInsensitiveDict(event.request_headers):
                        oracle_outcome = OUTCOME_BYPASS_RANGE
                    else:
                        oracle_outcome = OUTCOME_STALE_RETAINED
            presence_after = controller.cache.get(key) is not None
            conditional = controller.conditional_headers(_prepared_request(url))
            served_validator = conditional.get("If-None-Match")
            observations.append(
                OracleObservation(
                    event.event_id, oracle_outcome, presence_after, conditional,
                    served_validator,
                )
            )

        elif event.kind == "revalidate":
            req = _prepared_request(url, event.request_headers or None)
            key = controller.cache_url(url)
            if controller.cache.get(key) is None:
                oracle_outcome = OUTCOME_REVALIDATE_NO_OBJECT
                conditional: dict[str, str] = {}
            else:
                conditional = controller.conditional_headers(_prepared_request(url))
                if event.result == "304" and event.result_headers:
                    response304 = _OracleResponse(304, event.result_headers, body=b"")
                    controller.update_cached_response(req, response304)
                    oracle_outcome = OUTCOME_REVALIDATE_UPDATED
                    conditional = controller.conditional_headers(_prepared_request(url))
                else:
                    oracle_outcome = OUTCOME_REVALIDATE_READY
            observations.append(
                OracleObservation(
                    event.event_id, oracle_outcome,
                    controller.cache.get(key) is not None, conditional,
                    conditional.get("If-None-Match"),
                )
            )

    # Compare against the symbolic trace.
    for obs in observations:
        pure_step = pure_by_event.get(obs.event_id)
        if pure_step is None:
            continue
        if obs.outcome != pure_step.outcome:
            mismatches.append(
                {
                    "event_id": obs.event_id,
                    "kind": pure_step.kind,
                    "symbolic_outcome": pure_step.outcome,
                    "controller_outcome": obs.outcome,
                    "detail": pure_step.detail,
                }
            )
        event_url = normalize_url(package.event(obs.event_id).url or "")
        if pure_step.kind in ("check", "revalidate", "clear") and event_url:
            pure_presence = event_url in pure_step.cache_after
            if obs.presence_after != pure_presence:
                mismatches.append(
                    {
                        "event_id": obs.event_id,
                        "mismatch": "cache presence after step",
                        "symbolic_present": pure_presence,
                        "controller_present": obs.presence_after,
                    }
                )
        # Compare validator headers for checks/revalidations where the entry
        # survives in either engine.
        if pure_step.kind in ("check", "revalidate") and (
            pure_step.conditional_headers or obs.conditional_headers
        ):
            pure_cond = {
                k: v for k, v in pure_step.conditional_headers.items()
                if k in ("If-None-Match", "If-Modified-Since")
            }
            oracle_cond = {
                k: v for k, v in obs.conditional_headers.items()
                if k in ("If-None-Match", "If-Modified-Since")
            }
            if pure_cond != oracle_cond:
                mismatches.append(
                    {
                        "event_id": obs.event_id,
                        "mismatch": "conditional headers",
                        "symbolic": pure_cond,
                        "controller": oracle_cond,
                    }
                )

    return CrossCheckReport(
        machine=machine,
        offsets=dict(offsets),
        ok=not mismatches,
        mismatches=mismatches,
        observations=[obs.__dict__ for obs in observations],
    )


def cross_check_enumeration(
    package: EvidencePackage, machine: str, limit: int = SHORT_RANGE_LIMIT
) -> list[CrossCheckReport]:
    """Enumerate a short single-period range and cross-check every offset."""
    periods = package.periods_for(machine)
    if len(periods) != 1:
        raise ValueError("enumeration cross-check supports one sync period per machine")
    period = periods[0]
    span = period.offset_high - period.offset_low + 1
    if span > limit:
        raise ValueError(
            f"range {period.offset_low}..{period.offset_high} has {span} values "
            f"(limit {limit}); use the symbolic partition for large ranges"
        )
    return [
        cross_check_machine(package, machine, {period.period_id: delta})
        for delta in range(period.offset_low, period.offset_high + 1)
    ]


# ---------------------------------------------------------------------------
# Built-in small sample (小样) and verdict showcase
# ---------------------------------------------------------------------------

SAMPLE_URL = "http://gsb1109-forensics.invalid/sample/item"
SAMPLE_MACHINE = "WORKER-01"
SAMPLE_PERIOD = "SYNC-1"


def _sample_package_common(*, etag: bool) -> EvidencePackage:
    headers = {"Cache-Control": "max-age=10"}
    if etag:
        headers["ETag"] = '"sample-v1"'
    occurrence = Occurrence(
        occurrence_id="O-SAMPLE-1",
        url=SAMPLE_URL,
        name="sample-item",
        status=200,
        date_epoch=100,
        headers=headers,
        body=b"sample-body",
    )
    period = SyncPeriod(
        period_id=SAMPLE_PERIOD,
        machine=SAMPLE_MACHINE,
        offset_low=-3,
        offset_high=3,
        recorded_start=90,
        recorded_end=120,
    )
    events = [
        StreamEvent(
            event_id="W1", seq=1, machine=SAMPLE_MACHINE, period_id=SAMPLE_PERIOD,
            recorded_at=100, kind="write", url=SAMPLE_URL, occurrence_id=occurrence.occurrence_id,
        ),
        StreamEvent(
            event_id="C1", seq=2, machine=SAMPLE_MACHINE, period_id=SAMPLE_PERIOD,
            recorded_at=105, kind="check", url=SAMPLE_URL, check_id="C1",
            request_headers={"Cache-Control": "min-fresh=6"},
        ),
        StreamEvent(
            event_id="C2", seq=3, machine=SAMPLE_MACHINE, period_id=SAMPLE_PERIOD,
            recorded_at=112, kind="check", url=SAMPLE_URL, check_id="C2",
            request_headers={"Cache-Control": "max-age=30"},
        ),
    ]
    return EvidencePackage(
        title="GSB1109-PERSONAL-59919 small sample (Date=100, max-age=10)",
        sync_periods=[period],
        occurrences=[occurrence],
        events=events,
    )


def build_sample_package(variant: str = "bare") -> EvidencePackage:
    """Build the brief's 小样.

    ``bare``    - Date seconds 100, max-age 10, no ETag; C1 min-fresh=6 @105,
                  C2 max-age=30 @112; delta in [-3, 3].
    ``no-cache``- C1 request changed to ``no-cache``.
    ``etag``    - same late timing with a saved ETag plus a given 304
                  revalidation row, contrasting retained-for-recheck vs purged.
    """
    if variant == "bare":
        return _sample_package_common(etag=False)
    if variant == "no-cache":
        package = _sample_package_common(etag=False)
        package.events[1].request_headers = {"Cache-Control": "no-cache"}
        package.title = "Small sample variant: first check uses no-cache"
        return package
    if variant == "etag":
        package = _sample_package_common(etag=True)
        package.title = "Small sample variant: late checks with saved ETag"
        package.events.append(
            StreamEvent(
                event_id="R1", seq=4, machine=SAMPLE_MACHINE, period_id=SAMPLE_PERIOD,
                recorded_at=113, kind="revalidate", url=SAMPLE_URL,
                request_headers={"If-None-Match": '"sample-v1"'},
                result="304",
                result_headers={"ETag": '"sample-v2"', "Cache-Control": "max-age=10"},
            )
        )
        package.events.sort(key=lambda e: e.seq)
        return package
    raise ValueError(f"unknown sample variant: {variant}")


def build_showcase_package(case: str) -> EvidencePackage:
    """Build the three verdict-mode demonstration packages."""
    if case == "determined":
        package = build_sample_package("bare")
        package.title = "Verdict showcase: determined hit receipt"
        package.events[1].saved_result = "hit"  # C1 preserved original hit receipt
        package.events.append(
            StreamEvent(
                event_id="D1", seq=4, machine=SAMPLE_MACHINE, period_id=SAMPLE_PERIOD,
                recorded_at=120, kind="clear", url=SAMPLE_URL, trace_id="DEL-AFTER",
            )
        )
        return package

    if case == "ambiguous":
        package = build_sample_package("bare")
        package.title = "Verdict showcase: two paths both fit hit receipt + deletion trace"
        package.events[1].saved_result = "hit"  # C1 original hit receipt
        # Extra plain check at the same recorded second as C2 but ordered
        # before it: its strict boundary sits at delta=-2, splitting the
        # receipt-feasible region {-3,-2} into two paths with different C2
        # conclusions.
        package.events.insert(
            2,
            StreamEvent(
                event_id="CP", seq=3, machine=SAMPLE_MACHINE, period_id=SAMPLE_PERIOD,
                recorded_at=112, kind="check", url=SAMPLE_URL, check_id="CP",
                request_headers={},
            ),
        )
        for index, event in enumerate(package.events):
            event.seq = index + 1
        package.events.append(
            StreamEvent(
                event_id="D1", seq=5, machine=SAMPLE_MACHINE, period_id=SAMPLE_PERIOD,
                recorded_at=120, kind="clear", url=SAMPLE_URL, trace_id="DEL-1",
            )
        )
        return package

    if case == "conflict":
        package = build_sample_package("bare")
        package.title = "Verdict showcase: evidence conflict (clear before the hit check)"
        package.events[1].saved_result = "hit"
        package.events.insert(
            1,
            StreamEvent(
                event_id="D0", seq=2, machine=SAMPLE_MACHINE, period_id=SAMPLE_PERIOD,
                recorded_at=104, kind="clear", url=SAMPLE_URL, trace_id="DEL-BEFORE",
            ),
        )
        for index, event in enumerate(package.events):
            event.seq = index + 1
        return package

    raise ValueError(f"unknown showcase case: {case}")


# ---------------------------------------------------------------------------
# Text rendering + CLI
# ---------------------------------------------------------------------------


def render_offset_table(package: EvidencePackage) -> str:
    period = package.periods_for(SAMPLE_MACHINE)[0]
    lines = [
        f"Package: {package.title or package!r}",
        f"Machine {SAMPLE_MACHINE} / period {period.period_id}: "
        f"delta in [{period.offset_low}, {period.offset_high}] (integer seconds)",
        "",
        f"{'delta':>6} | {'clock C1@' + str(package.events[1].recorded_at):>10} "
        f"| C1 outcome                              | "
        f"{'clock C2@' + str(package.events[2].recorded_at):>10} | C2 outcome",
        "-" * 118,
    ]
    for delta in range(period.offset_low, period.offset_high + 1):
        trace = replay_machine(package, SAMPLE_MACHINE, {period.period_id: delta})
        c1 = trace.step("C1")
        c2 = trace.step("C2")
        c1_clock = c1.clock
        c2_clock = c2.clock
        lines.append(
            f"{delta:>6} | {c1_clock:>10} | {c1.outcome:<40} | "
            f"{c2_clock:>10} | {c2.outcome}"
        )
    return "\n".join(lines)


def render_sample_report(variant: str = "bare") -> str:
    package = build_sample_package(variant)
    lines = [render_offset_table(package), ""]

    occurrence = package.occurrences[0]
    period = package.periods_for(SAMPLE_MACHINE)[0]
    for check_id in ("C1", "C2"):
        event = package.event(check_id)
        cut = first_stale_offset(
            status=occurrence.status,
            response_headers=oracle_headers(occurrence),
            request_headers=event.request_headers,
            recorded_at=event.recorded_at or 0,
            date_epoch=resolve_date_epoch(occurrence) or 0,
        )
        if cut is None:
            lines.append(f"{check_id}: offset-independent decision ({event.request_headers})")
        else:
            lines.append(
                f"{check_id} {event.request_headers}: fresh-hit iff delta < {cut} "
                f"(largest hitting delta = {cut - 1}; first stale delta = {cut})"
            )

    cross = cross_check_enumeration(package, SAMPLE_MACHINE)
    bad = [report for report in cross if not report.ok]
    lines.append(
        f"Real CacheController cross-check over {len(cross)} offsets: "
        f"{'ALL MATCH' if not bad else f'{len(bad)} MISMATCHES'}"
    )
    for report in bad:
        for mismatch in report.mismatches:
            lines.append(f"  MISMATCH delta={report.offsets}: {mismatch}")
    return "\n".join(lines)


def render_verdict(verdict: Verdict) -> str:
    status_text = {
        VERDICT_DETERMINED: "确定 (determined)",
        VERDICT_AMBIGUOUS: "仍可两解 (ambiguous)",
        VERDICT_CONFLICT: "证据冲突 (conflict)",
    }[verdict.status]
    lines = [
        f"Check {verdict.check_id} on {verdict.machine}: {status_text}",
        f"  replayed target outcome: {verdict.target_outcome}",
        f"  saved receipt: {verdict.saved_result or '(none)'} "
        f"-> receipt supported: {verdict.receipt_supported}",
        "  feasible offset intervals: "
        + ", ".join(f"{pid}={intervals}" for pid, intervals in verdict.feasible_intervals.items()),
    ]
    for contradiction in verdict.contradictions:
        lines.append(f"  contradiction: {contradiction}")
    for point in verdict.branch_points:
        lines.append(
            f"  first branch at seq {point['seq']} {point['event_id']}: "
            f"outcomes {point['outcomes']}; downstream changes: "
            + ", ".join(f"{d['event_id']}={d['outcomes']}"
                        for d in point["first_downstream_changes"])
        )
    for index, path in enumerate(verdict.paths, start=1):
        lines.append(
            f"  path {index}: offsets={path.offsets} target={path.target_outcome} "
            f"evidence_ok={path.evidence.ok} boundary_pair={path.is_boundary_pair}"
        )
        for step in path.trace.steps:
            mutations = ",".join(
                f"{m.kind}:{m.occurrence_id or m.url}({m.reason})" for m in step.mutations
            ) or "-"
            lines.append(
                f"    seq {step.seq:>2} {step.event_id:<6} {step.kind:<10} "
                f"clock={step.clock} outcome={step.outcome:<24} served={step.served_occurrence_id} "
                f"mutations=[{mutations}]"
            )
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m cachecontrol.forensics",
        description="Offline forensic replay for migrated CacheControl hit receipts.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_sample = sub.add_parser("sample", help="run the canonical small sample")
    p_sample.add_argument("--variant", choices=["bare", "no-cache", "etag", "all"], default="bare")
    p_sample.add_argument("--json", action="store_true")

    p_show = sub.add_parser("showcase", help="show determined/ambiguous/conflict cases")
    p_show.add_argument("--case", choices=["determined", "ambiguous", "conflict", "all"], default="all")
    p_show.add_argument("--json", action="store_true")

    p_analyze = sub.add_parser("analyze", help="verdict for one check in a package JSON")
    p_analyze.add_argument("package")
    p_analyze.add_argument("check_id")
    p_analyze.add_argument("--json", action="store_true", default=True)

    p_machine = sub.add_parser("machine", help="offset intervals + branch points for a machine")
    p_machine.add_argument("package")
    p_machine.add_argument("machine")
    p_machine.add_argument("--json", action="store_true", default=True)

    p_entity = sub.add_parser("entity", help="lifecycle + intervals for an occurrence id")
    p_entity.add_argument("package")
    p_entity.add_argument("occurrence_id")
    p_entity.add_argument("--json", action="store_true", default=True)

    p_div = sub.add_parser("diverge", help="first divergence between two offsets")
    p_div.add_argument("package")
    p_div.add_argument("machine")
    p_div.add_argument("offset_a", type=int)
    p_div.add_argument("offset_b", type=int)
    p_div.add_argument("--json", action="store_true", default=True)

    p_cc = sub.add_parser("crosscheck", help="real CacheController oracle over a short range")
    p_cc.add_argument("package")
    p_cc.add_argument("machine")
    p_cc.add_argument("--limit", type=int, default=SHORT_RANGE_LIMIT)
    p_cc.add_argument("--json", action="store_true", default=True)

    p_init = sub.add_parser("init-sample", help="write the bare sample package as JSON")
    p_init.add_argument("path")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "sample":
        variants = ["bare", "no-cache", "etag"] if args.variant == "all" else [args.variant]
        if args.json:
            payload = {}
            for variant in variants:
                package = build_sample_package(variant)
                verdict_c2 = analyze_check(package, "C2")
                payload[variant] = {
                    "package": package.to_dict(),
                    "report": render_sample_report(variant),
                    "verdict_c2": verdict_c2.to_dict(),
                }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            for index, variant in enumerate(variants):
                if index:
                    print("\n" + "=" * 118 + "\n")
                print(render_sample_report(variant))
        return 0

    if args.command == "showcase":
        cases = ["determined", "ambiguous", "conflict"] if args.case == "all" else [args.case]
        if args.json:
            payload = {
                case: analyze_check(build_showcase_package(case), "C2" if case == "ambiguous"
                                   else "C1").to_dict()
                for case in cases
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            for index, case in enumerate(cases):
                if index:
                    print("\n" + "=" * 118 + "\n")
                check = "C2" if case == "ambiguous" else "C1"
                verdict = analyze_check(build_showcase_package(case), check)
                print(f"### Showcase: {case} (target {check})\n")
                print(render_verdict(verdict))
        return 0

    if args.command == "analyze":
        package = EvidencePackage.load(args.package)
        verdict = analyze_check(package, args.check_id)
        print(json.dumps(verdict.to_dict(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "machine":
        package = EvidencePackage.load(args.package)
        print(json.dumps(machine_report(package, args.machine).to_dict(),
                         ensure_ascii=False, indent=2))
        return 0

    if args.command == "entity":
        package = EvidencePackage.load(args.package)
        print(json.dumps(entity_report(package, args.occurrence_id).to_dict(),
                         ensure_ascii=False, indent=2))
        return 0

    if args.command == "diverge":
        package = EvidencePackage.load(args.package)
        report = first_divergence(package, args.machine, args.offset_a, args.offset_b)
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "crosscheck":
        package = EvidencePackage.load(args.package)
        reports = cross_check_enumeration(package, args.machine, limit=args.limit)
        print(json.dumps([r.to_dict() for r in reports], ensure_ascii=False, indent=2))
        return 0

    if args.command == "init-sample":
        build_sample_package("bare").dump(args.path)
        print(f"wrote {args.path}")
        return 0

    parser.error(f"unknown command {args.command}")  # pragma: no cover
    return 1  # pragma: no cover


if __name__ == "__main__":
    raise SystemExit(main())
