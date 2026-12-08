"""ICS alarm attestation reconciliation.

A *sign* (核签记录) claims that an alarm was received on site at an observed
instant.  Every alarm firing defined by the original ICS data is a *token*;
every expanded recurrence is an *occurrence* (发生).  A sign names the alarm
definition (event, alarm index, repeat index and trigger anchor), but never the
recurrence number: the occurrence it actually verifies has to be inferred from
the observed time, so several occurrences whose alarm fires inside the accepted
clock tolerance are all legal candidates.

The engine never assumes that one feasible assignment is the truth:

* an occurrence is *forced* (必已核销) only when every legal assignment covers
  it, decided from the residual graph of a maximum token->occurrence matching
  (alternating paths from unmatched tokens and alternating cycles), not from a
  single greedy match, so pigeon-hole squeezes where two signs share the only
  usable occurrence are still recognised;
* every other occurrence that at least two distinct signs can explain is
  reported as *ambiguous* (仍可有别的解释), together with the competing signs;
* when no legal assignment exists, the oversubscribed half-hour windows are
  reported, naming the concrete signs and alarms that crowd each other out and
  the occurrences they compete for, instead of silently picking a winner.

All verdicts stay reproducible from the parsed ICS objects: each result carries
the recurrence sequence number, its origin (RRULE/RDATE/single) and the exact
alarm firing, and :meth:`Reconciliation.legal_assignment` returns a complete
witness assignment that can be checked independently.

Sign changes (a late sign or a rollback) return a new, independent result; the
previously issued result object is immutable and keeps verifying.  The matching
problem is split into bipartite connected components, and an alternating path
or cycle never crosses a component boundary, so only the components the changed
sign touches are re-solved while every other component is reused under its full
content signature.  This localisation is exact rather than a half-hour window
heuristic.  The recomputed share is measured in candidate-edge walks and kept
under half of a full run; if the touched component genuinely spans most of the
graph, the result stays correct, reports ``localized=False`` and, in strict
mode, raises :class:`IncrementalLimitExceeded` instead of pretending a cheap
local update happened.  The hot index lives in compact integer arrays.
"""

from array import array
from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta
from typing import (
    Dict,
    Iterable,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Set,
    Tuple,
)

import attr
import dateutil.rrule

from ics.alarm import BaseAlarm
from ics.contentline import ContentLine
from ics.event import Event
from ics.timezone import UTC, Timezone
from ics.valuetype.datetime import DatetimeConverter

__all__ = [
    "Occurrence",
    "AlarmFiring",
    "AlarmRef",
    "Sign",
    "AttestationEngine",
    "Reconciliation",
    "ConflictWindow",
    "IncrementalLimitExceeded",
    "WINDOW_SECONDS",
]

WINDOW_SECONDS = 30 * 60
_EPOCH_NAIVE = datetime(1970, 1, 1)


def _to_seconds(instant: datetime) -> int:
    """Canonical, collision-safe instant key.

    Aware values are normalised to UTC so that a wall-clock time shared across
    a DST or a timezone change never collapses two distinct occurrences.
    Naive (floating) values keep their own wall-clock scale and can never match
    aware values (floating-ness is compared separately).
    """
    if instant.tzinfo is None:
        return int((instant - _EPOCH_NAIVE).total_seconds())
    return int(instant.astimezone(UTC).timestamp())


def _window_key(seconds: int) -> int:
    return seconds // WINDOW_SECONDS


class AlarmRef(NamedTuple):
    """Identifies an alarm *definition*, independent of the recurrence."""

    event_uid: str
    alarm_index: int
    repeat_index: int
    anchor: str  # "START", "END" or "ABSOLUTE"


@attr.s(frozen=True, slots=True)
class Occurrence:
    """One concrete recurrence of an event."""

    event_uid: str = attr.ib()
    sequence: int = attr.ib()  # 1-based recurrence number, chronological
    begin: datetime = attr.ib()
    end: Optional[datetime] = attr.ib()
    floating: bool = attr.ib()
    origin: str = attr.ib()  # "RRULE", "RDATE" or "SINGLE"

    @property
    def label(self) -> str:
        return f"{self.event_uid}#{{{self.sequence}}}"


@attr.s(frozen=True, slots=True)
class AlarmFiring:
    """One concrete alarm firing derived from the ICS."""

    ref: AlarmRef = attr.ib()
    sequence: int = attr.ib()  # -1 marks an absolute (single) trigger
    time: datetime = attr.ib()
    occurrence_id: int = attr.ib()

    @property
    def label(self) -> str:
        if self.sequence < 0:
            return f"{self.ref.event_uid}/alarm[{self.ref.alarm_index}]@absolute"
        return (
            f"{self.ref.event_uid}/alarm[{self.ref.alarm_index}]"
            f"#{{{self.sequence}}}.{self.ref.repeat_index}"
        )


@attr.s(frozen=True, slots=True)
class Sign:
    """A received sign record.

    ``observed`` maps each acknowledged alarm definition to the time actually
    observed on site.  Each entry becomes one independent token; the recurrence
    it verifies is inferred from the observed time.
    """

    sign_id: str = attr.ib()
    observed: Mapping[AlarmRef, datetime] = attr.ib(factory=dict)


@attr.s(frozen=True, slots=True)
class ConflictWindow:
    """A half-hour bucket with no legal assignment for its live tokens."""

    window_start_utc: datetime = attr.ib()
    sign_ids: Tuple[str, ...] = attr.ib()
    firing_labels: Tuple[str, ...] = attr.ib()
    occurrence_labels: Tuple[str, ...] = attr.ib()
    detail: str = attr.ib()


class IncrementalLimitExceeded(RuntimeError):
    """Raised when an incremental re-solve cannot honour the cost contract."""


@attr.s(frozen=True, slots=True)
class _Token:
    token_id: int = attr.ib()
    sign_id: str = attr.ib()
    ref: AlarmRef = attr.ib()
    observed: datetime = attr.ib()
    candidates: Tuple[int, ...] = attr.ib()  # occurrence ids


def _parse_recurrence_datetime(line: ContentLine, fallback_tz) -> datetime:
    params = dict(line.params) if line.params else {}
    context = {}
    if fallback_tz is not None and not line.value.endswith(("Z", "z")):
        if isinstance(fallback_tz, Timezone):
            context = {
                DatetimeConverter.CONTEXT_KEY_AVAILABLE_TZ: {
                    fallback_tz.tzid: fallback_tz
                }
            }
        params.setdefault(
            "TZID", [getattr(fallback_tz, "tzid", None) or str(fallback_tz)]
        )
    return DatetimeConverter.parse(line.value, params, context)


class _RecurrencePlan:
    """Expands the RRULE/EXRULE/RDATE/EXDATE lines an Event keeps in extra."""

    def __init__(self, event: Event):
        self.event = event
        self.begin = event.begin
        self.rdates: List[datetime] = []
        self.exdates: List[datetime] = []
        self.rrules: List[dateutil.rrule.rrule] = []
        self.exrules: List[dateutil.rrule.rrule] = []
        for line in event.extra:
            if not isinstance(line, ContentLine):
                continue
            if line.name in ("RRULE", "EXRULE"):
                rule = dateutil.rrule.rrulestr(
                    f"RRULE:{line.value}", dtstart=self.begin
                )
                if line.name == "RRULE":
                    self.rrules.append(rule)
                else:
                    self.exrules.append(rule)
            elif line.name in ("RDATE", "EXDATE"):
                instant = _parse_recurrence_datetime(
                    line, event.begin.tzinfo
                )
                if line.name == "RDATE":
                    self.rdates.append(instant)
                else:
                    self.exdates.append(instant)

    def is_open_ended(self) -> bool:
        return any(
            rule._count is None and rule._until is None for rule in self.rrules
        )

    def build_set(self) -> dateutil.rrule.rruleset:
        # Programmatic construction: dateutil's text parser rejects TZID
        # parameters on RDATE/EXDATE even though RFC 5545 allows them.
        rset = dateutil.rrule.rruleset(cache=True)
        if not self.rrules and not self.rdates:
            rset.rdate(self.begin)
        for rule in self.rrules:
            rset.rrule(rule)
        for rule in self.exrules:
            rset.exrule(rule)
        for rdate in self.rdates:
            rset.rdate(rdate)
        for exdate in self.exdates:
            rset.exdate(exdate)
        return rset

    def origin_of(self, instant: datetime) -> str:
        if instant in self.rdates:
            return "RDATE"
        if self.rrules:
            return "RRULE"
        return "SINGLE"


class AttestationEngine:
    """Builds and keeps the compact occurrence / alarm-firing index."""

    def __init__(
        self,
        events: Iterable[Event],
        horizon: Optional[Tuple[datetime, datetime]] = None,
        tolerance: timedelta = timedelta(minutes=5),
    ):
        self.tolerance = tolerance
        self._tolerance_seconds = int(tolerance.total_seconds())
        self.occurrences: List[Occurrence] = []
        self.firings: List[AlarmFiring] = []
        # Compact integer arrays hold the hot index instead of parallel
        # datetime lists, keeping the retained footprint small even for tens of
        # thousands of occurrences.
        self._occ_seconds = array("q")
        self._occ_floating = array("b")
        self._firing_seconds = array("q")
        self._firing_floating = array("b")
        self._firings_by_ref: Dict[AlarmRef, List[int]] = {}
        self._horizon = horizon
        for event in events:
            self._index_event(event)
        # Per-alarm sorted firing index (seconds, occurrence id, floating
        # flag).  Firings of one alarm share the event's floating-ness, so the
        # flag is uniform within an AlarmRef and candidate lookups become a
        # binary search instead of scanning every recurrence.
        self._ref_seconds: Dict[AlarmRef, array] = {}
        self._ref_occ: Dict[AlarmRef, array] = {}
        self._ref_floating: Dict[AlarmRef, int] = {}
        for ref, firing_ids in self._firings_by_ref.items():
            ordered = sorted(
                firing_ids, key=lambda fid: self._firing_seconds[fid]
            )
            self._ref_seconds[ref] = array(
                "q", (self._firing_seconds[fid] for fid in ordered)
            )
            self._ref_occ[ref] = array(
                "i", (self.firings[fid].occurrence_id for fid in ordered)
            )
            self._ref_floating[ref] = int(
                self._firing_floating[ordered[0]]
            )
        # Cache of the id-independent token payload (observed time, canonical
        # seconds and candidate occurrences).  An unchanged sign keeps the same
        # key across reconciliations, so a re-sign only recomputes its own
        # tokens instead of re-walking every timestamp's timezone conversion.
        self._token_cache: Dict[
            Tuple[str, AlarmRef, str],
            Tuple[datetime, int, Tuple[int, ...]],
        ] = {}

    def _index_event(self, event: Event):
        plan = _RecurrencePlan(event)
        rset = plan.build_set()
        if self._horizon is None:
            if plan.is_open_ended():
                raise ValueError(
                    f"event {event.uid} has an open-ended RRULE; pass a "
                    "horizon to bound occurrence expansion"
                )
            instants = list(rset)
        else:
            lo, hi = self._horizon_bounds_for(rset)
            instants = list(rset.between(lo, hi, inc=True))
        duration = event.duration
        for seq, instant in enumerate(instants, start=1):
            end = instant + duration if duration is not None else None
            occ = Occurrence(
                event_uid=event.uid,
                sequence=seq,
                begin=instant,
                end=end,
                floating=instant.tzinfo is None,
                origin=plan.origin_of(instant),
            )
            oid = len(self.occurrences)
            self.occurrences.append(occ)
            self._occ_seconds.append(_to_seconds(instant))
            self._occ_floating.append(1 if occ.floating else 0)
            self._add_relative_alarms(event, occ, oid, seq)
        self._add_absolute_alarms(event)

    def _horizon_bounds_for(self, rset: dateutil.rrule.rruleset):
        lo, hi = self._horizon
        dtstart = rset._rrule[0]._dtstart if rset._rrule else None
        floating = dtstart is not None and dtstart.tzinfo is None
        if floating:
            # Floating rules compare naive wall-clock instants only.
            return (
                lo.replace(tzinfo=None) if lo.tzinfo is not None else lo,
                hi.replace(tzinfo=None) if hi.tzinfo is not None else hi,
            )
        # Aware rules need aware bounds; a naive bound is read as UTC.
        return (
            lo if lo.tzinfo is not None else lo.replace(tzinfo=UTC),
            hi if hi.tzinfo is not None else hi.replace(tzinfo=UTC),
        )

    def _add_relative_alarms(
        self, event: Event, occ: Occurrence, oid: int, seq: int
    ):
        for index, alarm in enumerate(event.alarms):
            trigger = alarm.trigger
            if trigger is None or isinstance(trigger, datetime):
                continue
            related = self._related_end(alarm)
            anchor = "END" if related else "START"
            base = occ.end if related and occ.end is not None else occ.begin
            start = base + trigger
            repeat = max(int(alarm.repeat or 0), 0)
            step = alarm.duration or timedelta(0)
            for repeat_index in range(repeat + 1):
                when = start + step * repeat_index
                ref = AlarmRef(event.uid, index, repeat_index, anchor)
                self._record_firing(ref, seq, when, oid)

    def _add_absolute_alarms(self, event: Event):
        for index, alarm in enumerate(event.alarms):
            if not isinstance(alarm.trigger, datetime):
                continue
            ref = AlarmRef(event.uid, index, 0, "ABSOLUTE")
            # An absolute trigger fires a single time; attach it to the
            # occurrence whose beginning is closest, still verified against the
            # observed time through the same tolerance machinery.
            oid = self._nearest_occurrence_id(event.uid, alarm.trigger)
            self._record_firing(ref, -1, alarm.trigger, oid)

    def _nearest_occurrence_id(self, uid: str, when: datetime) -> int:
        target = _to_seconds(when)
        best = None
        best_distance = None
        for oid, occ in enumerate(self.occurrences):
            if occ.event_uid != uid:
                continue
            distance = abs(self._occ_seconds[oid] - target)
            if best_distance is None or distance < best_distance:
                best, best_distance = oid, distance
        return best if best is not None else -1

    def _record_firing(
        self, ref: AlarmRef, seq: int, when: datetime, oid: int
    ):
        firing = AlarmFiring(ref, seq, when, oid)
        fid = len(self.firings)
        self.firings.append(firing)
        self._firings_by_ref.setdefault(ref, []).append(fid)
        self._firing_seconds.append(_to_seconds(when))
        self._firing_floating.append(1 if when.tzinfo is None else 0)

    @staticmethod
    def _related_end(alarm: BaseAlarm) -> bool:
        params = alarm.extra_params.get("TRIGGER", {})
        related = tuple(params.get("RELATED", ()))
        return bool(related) and related[0].upper() == "END"

    def memory_estimate(self) -> int:
        """Rough retained bytes of the compact integer index."""
        return (
            len(self._occ_seconds) * 8
            + len(self._occ_floating)
            + len(self._firing_seconds) * 8
            + len(self._firing_floating)
            + sum(len(values) * 8 for values in self._ref_seconds.values())
            + sum(len(values) * 4 for values in self._ref_occ.values())
        )

    def _candidate_occurrences(
        self, ref: AlarmRef, observed: datetime
    ) -> Tuple[int, ...]:
        seconds_array = self._ref_seconds.get(ref)
        if not seconds_array:
            return ()
        if self._ref_floating[ref] != int(observed.tzinfo is None):
            # Floating and aware timelines can never verify one another.
            return ()
        center = _to_seconds(observed)
        tolerance = self._tolerance_seconds
        left = bisect_left(seconds_array, center - tolerance)
        right = bisect_right(seconds_array, center + tolerance)
        occ_array = self._ref_occ[ref]
        return tuple(occ_array[index] for index in range(left, right))

    def reconcile(
        self,
        signs: Sequence[Sign],
        withdrawn: Iterable[str] = (),
    ) -> "Reconciliation":
        withdrawn_set = set(withdrawn)
        live_signs = [s for s in signs if s.sign_id not in withdrawn_set]
        tokens = self._build_tokens(live_signs)
        return Reconciliation._solve(self, tokens, live_signs)

    def _build_tokens(self, signs: Sequence[Sign]) -> List[_Token]:
        tokens: List[_Token] = []
        for sign in signs:
            for ref, observed in sign.observed.items():
                if ref not in self._firings_by_ref:
                    raise KeyError(
                        f"sign {sign.sign_id} references unknown alarm "
                        f"{ref}; the ICS defines no such alarm"
                    )
                firing = self.firings[self._firings_by_ref[ref][0]]
                if (firing.time.tzinfo is None) != (observed.tzinfo is None):
                    raise ValueError(
                        f"sign {sign.sign_id} mixes floating and aware time "
                        f"for {ref}"
                    )
                cache_key = (sign.sign_id, ref, observed.isoformat())
                payload = self._token_cache.get(cache_key)
                if payload is None:
                    candidates = self._candidate_occurrences(ref, observed)
                    payload = (
                        observed,
                        _to_seconds(observed),
                        candidates,
                    )
                    self._token_cache[cache_key] = payload
                tokens.append(
                    _Token(
                        token_id=len(tokens),
                        sign_id=sign.sign_id,
                        ref=ref,
                        observed=payload[0],
                        candidates=payload[2],
                    )
                )
        return tokens

    def build_ref(
        self, event: Event, alarm_index: int, repeat_index: int = 0
    ) -> AlarmRef:
        """Build the :class:`AlarmRef` a sign uses for an event's alarm."""
        alarm = event.alarms[alarm_index]
        if isinstance(alarm.trigger, datetime):
            return AlarmRef(event.uid, alarm_index, repeat_index, "ABSOLUTE")
        anchor = "END" if self._related_end(alarm) else "START"
        return AlarmRef(event.uid, alarm_index, repeat_index, anchor)

    def affected_window_span(self, sign: Sign) -> Tuple[int, int]:
        """Half-hour window span a sign can touch, tolerance included."""
        if not sign.observed:
            return (0, -1)
        seconds = [_to_seconds(value) for value in sign.observed.values()]
        return (
            _window_key(min(seconds) - self._tolerance_seconds),
            _window_key(max(seconds) + self._tolerance_seconds),
        )

    @staticmethod
    def connected_components(tokens: Sequence[_Token]) -> List[List[int]]:
        """Bipartite connected components, joined by shared candidate occs."""
        occ_owners: Dict[int, List[int]] = {}
        for token in tokens:
            for occ_id in token.candidates:
                occ_owners.setdefault(occ_id, []).append(token.token_id)
        components: List[List[int]] = []
        seen: Set[int] = set()
        for token in tokens:
            if token.token_id in seen:
                continue
            stack = [token.token_id]
            members: List[int] = []
            seen.add(token.token_id)
            while stack:
                current = stack.pop()
                members.append(current)
                for occ_id in tokens[current].candidates:
                    for other in occ_owners.get(occ_id, ()):
                        if other not in seen:
                            seen.add(other)
                            stack.append(other)
            components.append(sorted(members))
        return components




class _ComponentVerdict(NamedTuple):
    feasible: bool
    assignment: Tuple[Tuple[str, AlarmRef, int], ...]
    forced: Tuple[int, ...]
    ambiguous: Tuple[Tuple[int, Tuple[str, ...]], ...]
    conflicts: Tuple[ConflictWindow, ...]
    edge_visits: int
    edge_count: int


class Reconciliation:
    """Immutable verdict for one concrete set of live signs.

    The token -> occurrence bipartite graph splits into connected components,
    and an alternating path or cycle never leaves a component, so each
    component is matched (iterative Hopcroft-Karp, ``O(E sqrt V)``) and
    classified (linear residual-graph SCC) independently.  A component verdict
    is cached under its full content signature.

    A sign change only alters the components its tokens belong to: every
    component with an unchanged signature is reused verbatim and only the
    changed components are re-solved.  This localisation is exact, never a
    window heuristic, so globally swappable occurrences can never be mislabeled
    as forced.  When the changed components genuinely exceed half of a full
    run's work (e.g. one pathological component spanning the whole graph), the
    result stays correct and :attr:`localized` is set to ``False``; with
    ``strict=True`` :class:`IncrementalLimitExceeded` is raised instead.
    """

    def __init__(self):
        self.engine: Optional[AttestationEngine] = None
        self.tokens: Tuple[_Token, ...] = ()
        self.sign_ids: Tuple[str, ...] = ()
        self.feasible: bool = False
        self.forced: Tuple[Occurrence, ...] = ()
        self.ambiguous: Tuple[
            Tuple[Occurrence, Tuple[str, ...]], ...
        ] = ()
        self.conflicts: Tuple[ConflictWindow, ...] = ()
        self._edge_assignment: Dict[Tuple[str, AlarmRef], int] = {}
        self._cache: Dict[
            Tuple[Tuple[str, AlarmRef, str, Tuple[int, ...]], ...],
            _ComponentVerdict,
        ] = {}
        self.full_edge_visits: int = 0
        self.edge_visits: int = 0
        self.incremental_windows: Tuple[int, int] = (0, -1)
        self.incremental_token_share: float = 0.0
        self.incremental_edge_share: float = 0.0
        self.localized: bool = True
        self.budget_breach_visits: int = 0
        self.reused_components: int = 0
        self.resolved_components: int = 0

    @classmethod
    def _solve(
        cls,
        engine: AttestationEngine,
        tokens: List[_Token],
        signs: Sequence[Sign],
        previous: Optional["Reconciliation"] = None,
        changed: Optional[Sign] = None,
        affected_span: Optional[Tuple[int, int]] = None,
        strict: bool = False,
    ) -> "Reconciliation":
        result = cls()
        result.engine = engine
        result.tokens = tuple(tokens)
        result.sign_ids = tuple(sign.sign_id for sign in signs)
        prior_cache = previous._cache if previous is not None else {}

        aggregate_forced: Set[int] = set()
        aggregate_ambiguous: Dict[int, Set[str]] = {}
        aggregate_conflicts: List[ConflictWindow] = []
        all_feasible = True
        full_visits = 0
        recompute_visits = 0
        recompute_tokens = 0

        for member_ids in engine.connected_components(tokens):
            member_tokens = [tokens[i] for i in member_ids]
            signature = cls._component_signature(member_tokens)
            cached = prior_cache.get(signature)
            if cached is not None:
                verdict = cached
                result._cache[signature] = verdict
                result.reused_components += 1
            else:
                verdict = cls._solve_component(engine, member_tokens)
                result._cache[signature] = verdict
                result.resolved_components += 1
                recompute_visits += verdict.edge_visits
                recompute_tokens += len(member_tokens)
            full_visits += verdict.edge_visits
            all_feasible = all_feasible and verdict.feasible
            aggregate_forced.update(verdict.forced)
            for occ_id, sign_ids in verdict.ambiguous:
                aggregate_ambiguous.setdefault(occ_id, set()).update(sign_ids)
            aggregate_conflicts.extend(verdict.conflicts)
            for sign_id, ref, occ_id in verdict.assignment:
                result._edge_assignment[(sign_id, ref)] = occ_id

        result.full_edge_visits = full_visits
        result.feasible = all_feasible
        if previous is None:
            result.edge_visits = full_visits
            result.localized = True
        else:
            result.edge_visits = recompute_visits
            result.incremental_windows = affected_span or (0, -1)
            result.incremental_token_share = recompute_tokens / max(
                len(tokens), 1
            )
            result.incremental_edge_share = recompute_visits / max(
                previous.full_edge_visits, 1
            )
            budget = max(previous.full_edge_visits, 1) / 2
            result.localized = recompute_visits <= budget
            result.budget_breach_visits = (
                0 if result.localized else recompute_visits
            )
            if not result.localized and strict:
                raise IncrementalLimitExceeded(
                    f"the changed components need {recompute_visits} edge "
                    f"walks, over half of the {previous.full_edge_visits} a "
                    "full run uses"
                )

        result.forced = tuple(
            sorted(
                (engine.occurrences[i] for i in aggregate_forced),
                key=lambda occ: (occ.event_uid, occ.sequence),
            )
        )
        result.ambiguous = tuple(
            sorted(
                (
                    (
                        engine.occurrences[occ_id],
                        tuple(sorted(sign_ids)),
                    )
                    for occ_id, sign_ids in aggregate_ambiguous.items()
                    if len(sign_ids) >= 2 and occ_id not in aggregate_forced
                ),
                key=lambda pair: (pair[0].event_uid, pair[0].sequence),
            )
        )
        result.conflicts = tuple(
            sorted(
                aggregate_conflicts,
                key=lambda conflict: conflict.window_start_utc,
            )
        )
        return result

    @staticmethod
    def _component_signature(
        member_tokens: Sequence[_Token],
    ) -> Tuple[Tuple[str, AlarmRef, str, Tuple[int, ...]], ...]:
        # Equality of this tuple is exactly "same matching subproblem", so it
        # is safe to reuse the cached verdict directly.
        return tuple(
            sorted(
                (
                    token.sign_id,
                    token.ref,
                    token.observed.isoformat(),
                    token.candidates,
                )
                for token in member_tokens
            )
        )

    @classmethod
    def _solve_component(
        cls, engine: AttestationEngine, member_tokens: Sequence[_Token]
    ) -> _ComponentVerdict:
        # Local positional ids for matching; occurrence ids stay global.
        local = [
            attr.evolve(token, token_id=index)
            for index, token in enumerate(member_tokens)
        ]
        edge_count = sum(len(token.candidates) for token in local)
        empty = [token for token in local if not token.candidates]
        if empty:
            conflicts = cls._window_conflicts(engine, local, empty)
            forced, ambiguous = cls._cover_labels(engine, local)
            return _ComponentVerdict(
                feasible=False,
                assignment=(),
                forced=forced,
                ambiguous=ambiguous,
                conflicts=conflicts,
                edge_visits=edge_count,
                edge_count=edge_count,
            )

        match_token, match_visits = cls._hopcroft_karp(local)
        feasible = len(match_token) == len(local)
        reachable_occ, cyclic_occ = cls._residual_components(
            local, match_token
        )
        forced, ambiguous = cls._labels_from_residual(
            engine, local, reachable_occ, cyclic_occ
        )
        assignment = tuple(
            sorted(
                (
                    local[token_id].sign_id,
                    local[token_id].ref,
                    occ_id,
                )
                for token_id, occ_id in match_token.items()
            )
        )
        if feasible:
            conflicts: Tuple[ConflictWindow, ...] = ()
        else:
            unmatched = [
                token
                for token in local
                if token.token_id not in match_token
            ]
            conflicts = cls._window_conflicts(engine, local, unmatched)
        return _ComponentVerdict(
            feasible=feasible,
            assignment=assignment,
            forced=forced,
            ambiguous=ambiguous,
            conflicts=conflicts,
            edge_visits=match_visits + edge_count,
            edge_count=edge_count,
        )

    @staticmethod
    def _hopcroft_karp(
        tokens: Sequence[_Token],
    ) -> Tuple[Dict[int, int], int]:
        """Iterative Hopcroft-Karp maximum matching, O(E sqrt V)."""
        match_occ: Dict[int, int] = {}
        match_token: Dict[int, int] = {}
        visits = 0
        count = len(tokens)
        nil = -1
        infinity = count + 2

        def bfs() -> Tuple[bool, Dict[int, int], int]:
            nonlocal visits
            dist: Dict[int, int] = {}
            queue: List[int] = []
            for token_id in range(count):
                if token_id not in match_token:
                    dist[token_id] = 0
                    queue.append(token_id)
            nil_dist = infinity
            head = 0
            while head < len(queue):
                current = queue[head]
                head += 1
                if dist[current] >= nil_dist:
                    continue
                for occ_id in tokens[current].candidates:
                    visits += 1
                    owner = match_occ.get(occ_id)
                    if owner is None:
                        nil_dist = dist[current] + 1
                    elif owner not in dist:
                        dist[owner] = dist[current] + 1
                        queue.append(owner)
            return nil_dist != infinity, dist, nil_dist

        def dfs(start: int, dist: Dict[int, int], nil_dist: int) -> bool:
            nonlocal visits
            # Frame: [token, candidate cursor, occurrence taken on descent].
            frames: List[List[int]] = [[start, 0, nil]]
            while frames:
                current, cursor, _ = frames[-1]
                candidates = tokens[current].candidates
                advanced = False
                while cursor < len(candidates):
                    occ_id = candidates[cursor]
                    frames[-1][1] = cursor + 1
                    visits += 1
                    owner = match_occ.get(occ_id)
                    if owner is None:
                        layer_ok = dist[current] + 1 == nil_dist
                        next_owner = nil
                    else:
                        layer_ok = dist.get(owner, -1) == dist[current] + 1
                        next_owner = owner
                    if layer_ok:
                        if next_owner == nil:
                            frames[-1][2] = occ_id
                            for token_id, _, taken in frames:
                                match_occ[taken] = token_id
                                match_token[token_id] = taken
                            return True
                        frames[-1][2] = occ_id
                        frames.append([owner, 0, nil])
                        advanced = True
                        break
                    cursor = frames[-1][1]
                if not advanced:
                    dist[current] = infinity
                    frames.pop()
            return False

        while True:
            found, dist, nil_dist = bfs()
            if not found:
                break
            for start in range(count):
                if start not in match_token:
                    dfs(start, dist, nil_dist)
        return dict(match_token), visits

    @classmethod
    def _labels_from_residual(
        cls,
        engine: AttestationEngine,
        tokens: Sequence[_Token],
        reachable_occ: Set[int],
        cyclic_occ: Set[int],
    ) -> Tuple[
        Tuple[int, ...], Tuple[Tuple[int, Tuple[str, ...]], ...]
    ]:
        covered: Dict[int, Set[int]] = {}
        for token in tokens:
            for occ_id in token.candidates:
                covered.setdefault(occ_id, set()).add(token.token_id)
        forced: List[int] = []
        ambiguous: List[Tuple[int, Tuple[str, ...]]] = []
        for occ_id, token_ids in covered.items():
            if occ_id not in reachable_occ and occ_id not in cyclic_occ:
                forced.append(occ_id)
                continue
            explaining = tuple(
                sorted({tokens[i].sign_id for i in token_ids})
            )
            if len(explaining) >= 2:
                ambiguous.append((occ_id, explaining))
        return tuple(sorted(forced)), tuple(sorted(ambiguous))

    @classmethod
    def _cover_labels(
        cls, engine: AttestationEngine, tokens: Sequence[_Token]
    ) -> Tuple[
        Tuple[int, ...], Tuple[Tuple[int, Tuple[str, ...]], ...]
    ]:
        # Used when a component is infeasible: label from raw coverage.
        covered: Dict[int, Set[int]] = {}
        for token in tokens:
            for occ_id in token.candidates:
                covered.setdefault(occ_id, set()).add(token.token_id)
        forced: List[int] = []
        ambiguous: List[Tuple[int, Tuple[str, ...]]] = []
        for occ_id, token_ids in covered.items():
            explaining = tuple(
                sorted({tokens[i].sign_id for i in token_ids})
            )
            if len(token_ids) == 1:
                forced.append(occ_id)
            elif len(explaining) >= 2:
                ambiguous.append((occ_id, explaining))
        return tuple(sorted(forced)), tuple(sorted(ambiguous))

    @staticmethod
    def _residual_components(
        tokens: Sequence[_Token], match_token: Dict[int, int]
    ) -> Tuple[Set[int], Set[int]]:
        """Residual digraph: matched occ->token, unmatched token->occ.

        A matched occurrence is not forced when an alternating path reaches an
        unmatched occurrence from it or it shares an SCC with another
        occurrence (alternating cycle).
        """
        nodes: Set[Tuple[str, int]] = set()
        adjacency: Dict[Tuple[str, int], List[Tuple[str, int]]] = {}
        matched_occ: Set[int] = set(match_token.values())
        all_occ: Set[int] = set()
        for token in tokens:
            t_node = ("T", token.token_id)
            nodes.add(t_node)
            for occ_id in token.candidates:
                o_node = ("O", occ_id)
                nodes.add(o_node)
                all_occ.add(occ_id)
                if match_token.get(token.token_id) == occ_id:
                    adjacency.setdefault(o_node, []).append(t_node)
                else:
                    adjacency.setdefault(t_node, []).append(o_node)
        reversed_adjacency: Dict[
            Tuple[str, int], List[Tuple[str, int]]
        ] = {}
        for source, targets in adjacency.items():
            for target in targets:
                reversed_adjacency.setdefault(target, []).append(source)

        reachable_occ: Set[int] = set()
        stack: List[Tuple[str, int]] = [
            ("O", occ_id) for occ_id in all_occ if occ_id not in matched_occ
        ]
        seen: Set[Tuple[str, int]] = set()
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            if node[0] == "O":
                reachable_occ.add(node[1])
            for predecessor in reversed_adjacency.get(node, ()):
                if predecessor not in seen:
                    stack.append(predecessor)

        # Iterative Kosaraju for alternating-cycle detection.
        visited: Set[Tuple[str, int]] = set()
        finish_order: List[Tuple[str, int]] = []
        for start in nodes:
            if start in visited:
                continue
            stack = [(start, False)]
            while stack:
                node, expanded = stack.pop()
                if expanded:
                    finish_order.append(node)
                    continue
                if node in visited:
                    continue
                visited.add(node)
                stack.append((node, True))
                for target in adjacency.get(node, ()):
                    if target not in visited:
                        stack.append((target, False))
        component_of: Dict[Tuple[str, int], int] = {}
        component_occ_count: Dict[int, int] = {}
        component_id = 0
        for node in reversed(finish_order):
            if node in component_of:
                continue
            stack = [node]
            occ_count = 0
            while stack:
                current = stack.pop()
                if current in component_of:
                    continue
                component_of[current] = component_id
                if current[0] == "O":
                    occ_count += 1
                for target in reversed_adjacency.get(current, ()):
                    if target not in component_of:
                        stack.append(target)
            component_occ_count[component_id] = occ_count
            component_id += 1
        cyclic_occ = {
            node[1]
            for node in nodes
            if node[0] == "O"
            and component_occ_count[component_of[node]] >= 2
        }
        return reachable_occ, cyclic_occ

    @classmethod
    def _window_conflicts(
        cls,
        engine: AttestationEngine,
        tokens: Sequence[_Token],
        problematic: Sequence[_Token],
    ) -> Tuple[ConflictWindow, ...]:
        token_window = {
            token.token_id: _window_key(_to_seconds(token.observed))
            for token in tokens
        }
        windows: Dict[int, List[_Token]] = {}
        for token in problematic:
            windows.setdefault(token_window[token.token_id], []).append(token)
        conflicts = []
        for key, group in sorted(windows.items()):
            competing = [
                token for token in tokens
                if token_window[token.token_id] == key
            ]
            occ_ids: Set[int] = set()
            for token in competing:
                occ_ids.update(token.candidates)
            sign_ids = tuple(sorted({t.sign_id for t in competing}))
            conflicts.append(
                ConflictWindow(
                    window_start_utc=datetime.fromtimestamp(
                        key * WINDOW_SECONDS, UTC
                    ),
                    sign_ids=sign_ids,
                    firing_labels=tuple(
                        sorted(
                            {cls._firing_label(engine, t) for t in competing}
                        )
                    ),
                    occurrence_labels=tuple(
                        sorted(
                            engine.occurrences[i].label
                            for i in occ_ids if i >= 0
                        )
                    ),
                    detail=(
                        f"{len(group)} alarm token(s) from {len(sign_ids)} "
                        f"sign(s) compete for {len(occ_ids)} legal "
                        "occurrence(s) in this half-hour window"
                    ),
                )
            )
        return tuple(conflicts)

    @staticmethod
    def _firing_label(engine: AttestationEngine, token: _Token) -> str:
        ids = engine._firings_by_ref.get(token.ref, ())
        if ids:
            return engine.firings[ids[0]].label
        return f"{token.ref.event_uid}/alarm[{token.ref.alarm_index}]"

    def legal_assignment(
        self,
    ) -> Optional[Dict[str, Tuple[AlarmFiring, Occurrence]]]:
        """A complete witness assignment, or ``None`` when none exists.

        Keys are ``sign_id`` plus the alarm reference; every firing can be
        recomputed directly from the original ICS alarm definitions.
        """
        if not self.feasible:
            return None
        engine = self.engine
        witness: Dict[str, Tuple[AlarmFiring, Occurrence]] = {}
        for (sign_id, ref), occ_id in self._edge_assignment.items():
            firing = self._firing_for(ref, occ_id)
            witness[f"{sign_id}:{ref}"] = (
                firing,
                engine.occurrences[occ_id],
            )
        return witness

    def _firing_for(self, ref: AlarmRef, occ_id: int) -> AlarmFiring:
        engine = self.engine
        for fid in engine._firings_by_ref[ref]:
            firing = engine.firings[fid]
            if firing.occurrence_id == occ_id:
                return firing
        return engine.firings[engine._firings_by_ref[ref][0]]

    def with_change(
        self,
        signs: Sequence[Sign],
        added: Optional[Sign] = None,
        withdrawn: Optional[str] = None,
        strict: bool = False,
    ) -> "Reconciliation":
        """Independent result after a late sign or a rollback.

        The current object is never mutated, so an already issued version keeps
        verifying.  Only components touched by the changed sign are re-solved;
        every other component is reused.  With ``strict=True`` a change whose
        re-solved components exceed half of a full run raises
        :class:`IncrementalLimitExceeded`; otherwise the result is still
        correct and :attr:`localized` reports whether the budget held.
        """
        if added is not None and withdrawn is not None:
            raise ValueError("process an addition and a rollback separately")
        next_signs = list(signs)
        if added is not None:
            next_signs = [
                sign for sign in next_signs if sign.sign_id != added.sign_id
            ]
            next_signs.append(added)
            changed = added
        else:
            changed = self._find_sign(next_signs, withdrawn)
        withdrawn_set = {withdrawn} if withdrawn else set()
        live_signs = [
            sign for sign in next_signs if sign.sign_id not in withdrawn_set
        ]
        if changed is not None:
            lo_window, hi_window = self.engine.affected_window_span(changed)
            affected_span = (lo_window - 1, hi_window + 1)
        else:
            affected_span = (0, -1)
        tokens = self.engine._build_tokens(live_signs)
        return Reconciliation._solve(
            self.engine,
            tokens,
            live_signs,
            previous=self,
            changed=changed,
            affected_span=affected_span,
            strict=strict,
        )

    @staticmethod
    def _find_sign(signs: Sequence[Sign], wanted_id: Optional[str]):
        if wanted_id is None:
            return None
        for sign in signs:
            if sign.sign_id == wanted_id:
                return sign
        return None
