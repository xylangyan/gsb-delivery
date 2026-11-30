"""Post-market reconciliation of request and confirmation logs.

Two collection endpoints each keep a sealed log for a trading day. The
request endpoint records the time at which it sends each reference-price
request. The confirmation endpoint records the time at which it receives
each confirmation. A confirmation can arrive without the identifier of
its request, although confirmations for the same instrument arrive in
the order in which the requests were sent, and requests can go
unconfirmed.

This module reconciles the two logs against the trading calendars of
the two markets. A request and a confirmation form a candidate pair
when the open time that each market accumulates between the send and
the confirm stays within the two waiting limits that the request
carries. Reconciliation pairs as many records as possible without
crossing pairs for the same instrument, and then reports which pairs
hold in every such maximal reconciliation.
"""

from __future__ import annotations

import enum
import itertools
from dataclasses import dataclass
from typing import TYPE_CHECKING

import pandas as pd

if TYPE_CHECKING:
    from collections.abc import Iterable

    from .exchange_calendar import ExchangeCalendar

UTC = "UTC"


@dataclass(frozen=True)
class RequestRecord:
    """A single entry of a request log.

    Parameters
    ----------
    instrument
        Instrument that the request concerns.
    timestamp
        Time at which the request endpoint sent the request. Must be
        timezone-aware.
    sequence
        Sequence number of the entry within the request log. Orders
        entries that share a timestamp.
    request_market_limit
        Maximum open time that the request market may accumulate
        between the send and the confirm.
    confirmation_market_limit
        Maximum open time that the confirmation market may accumulate
        between the send and the confirm.
    """

    instrument: str
    timestamp: pd.Timestamp
    sequence: int
    request_market_limit: pd.Timedelta
    confirmation_market_limit: pd.Timedelta


@dataclass(frozen=True)
class ConfirmationRecord:
    """A single entry of a confirmation log.

    Parameters
    ----------
    instrument
        Instrument that the confirmation concerns.
    timestamp
        Time at which the confirmation endpoint received the
        confirmation. Must be timezone-aware.
    sequence
        Sequence number of the entry within the confirmation log.
        Orders entries that share a timestamp.
    """

    instrument: str
    timestamp: pd.Timestamp
    sequence: int


class ReconciliationStatus(enum.Enum):
    """Conclusion that reconciliation reaches for a log record."""

    VERIFIED = "verified"
    """Record pairs with the same counterpart in every maximal
    reconciliation."""

    REVIEW = "review"
    """Record needs manual review. It can pair with more than one
    counterpart, or it can go unpaired in some maximal
    reconciliation."""

    UNMATCHED = "unmatched"
    """Record pairs with no counterpart in any maximal
    reconciliation."""

    OFF_MARKET = "off_market"
    """Record carries a timestamp at which its own market was
    closed."""


@dataclass(frozen=True)
class RequestFinding:
    """Conclusion that reconciliation reaches for one request.

    Parameters
    ----------
    request
        The request log entry.
    session
        Session of the request market that contains the request
        timestamp. None if the request market was closed at the
        timestamp.
    on_market
        Whether the request market was open at the request timestamp.
    status
        Conclusion for the request.
    confirmation
        The confirmation that pairs with the request. Set only when
        `status` is `ReconciliationStatus.VERIFIED`.
    confirmation_session
        Session of the confirmation market that contains the
        confirmation timestamp. Set only when `confirmation` is set.
    possible_confirmations
        Every confirmation that pairs with the request in at least
        one maximal reconciliation.
    may_be_unmatched
        Whether some maximal reconciliation leaves the request
        unpaired.
    """

    request: RequestRecord
    session: pd.Timestamp | None
    on_market: bool
    status: ReconciliationStatus
    confirmation: ConfirmationRecord | None
    confirmation_session: pd.Timestamp | None
    possible_confirmations: tuple[ConfirmationRecord, ...]
    may_be_unmatched: bool


@dataclass(frozen=True)
class ConfirmationFinding:
    """Conclusion that reconciliation reaches for one confirmation.

    Parameters
    ----------
    confirmation
        The confirmation log entry.
    session
        Session of the confirmation market that contains the
        confirmation timestamp. None if the confirmation market was
        closed at the timestamp.
    on_market
        Whether the confirmation market was open at the confirmation
        timestamp.
    status
        Conclusion for the confirmation.
    request
        The request that pairs with the confirmation. Set only when
        `status` is `ReconciliationStatus.VERIFIED`.
    request_session
        Session of the request market that contains the request
        timestamp. Set only when `request` is set.
    possible_requests
        Every request that pairs with the confirmation in at least
        one maximal reconciliation.
    may_be_unused
        Whether some maximal reconciliation leaves the confirmation
        unused.
    """

    confirmation: ConfirmationRecord
    session: pd.Timestamp | None
    on_market: bool
    status: ReconciliationStatus
    request: RequestRecord | None
    request_session: pd.Timestamp | None
    possible_requests: tuple[RequestRecord, ...]
    may_be_unused: bool


@dataclass(frozen=True)
class PinConflict:
    """A reviewer-pinned pair that violates the reconciliation rules.

    Parameters
    ----------
    pins
        The pinned pairs that take part in the violation. Holds one
        pair unless the violation involves two pairs, for example a
        crossing.
    reason
        Description of the violation.
    """

    pins: tuple[tuple[RequestRecord, ConfirmationRecord], ...]
    reason: str


class ReconciliationConflictError(ValueError):
    """Raised when reviewer-pinned pairs conflict with the rules.

    Reconciliation publishes no result in this case.

    Parameters
    ----------
    conflicts
        Every detected conflict. Each conflict identifies the pinned
        pairs that the reviewer must reconcile against the original
        evidence.
    """

    def __init__(self, conflicts: Iterable[PinConflict]):
        self.conflicts = tuple(conflicts)
        message = "; ".join(
            f"{c.reason} (request {c.pins[0][0]!r}, confirmation"
            f" {c.pins[0][1]!r})"
            + (
                f" crosses (request {c.pins[1][0]!r}, confirmation {c.pins[1][1]!r})"
                if len(c.pins) > 1
                else ""
            )
            for c in self.conflicts
        )
        super().__init__(message)


@dataclass(frozen=True)
class _OpenInterval:
    """One continuous open period of a market."""

    start: pd.Timestamp
    end: pd.Timestamp
    session: pd.Timestamp


def _open_intervals(
    calendar: ExchangeCalendar, start: pd.Timestamp, end: pd.Timestamp
) -> list[_OpenInterval]:
    """Return the open periods of `calendar` that can touch [start, end]."""
    first_day = (start - pd.Timedelta(days=1)).date()
    last_day = (end + pd.Timedelta(days=1)).date()
    sessions = calendar.sessions_in_range(str(first_day), str(last_day))
    intervals = []
    for session in sessions:
        open_ = calendar.session_open(session)
        close = calendar.session_close(session)
        break_start = calendar.session_break_start(session)
        if pd.isna(break_start):
            intervals.append(_OpenInterval(open_, close, session))
        else:
            break_end = calendar.session_break_end(session)
            intervals.append(_OpenInterval(open_, break_start, session))
            intervals.append(_OpenInterval(break_end, close, session))
    intervals.sort(key=lambda interval: interval.start)
    return intervals


def _locate(
    intervals: list[_OpenInterval], timestamp: pd.Timestamp
) -> _OpenInterval | None:
    """Return the open period that contains `timestamp`, if any.

    A period contains its start but not its end. A session open or a
    break end therefore counts as open, and a break start or a session
    close counts as closed.
    """
    for interval in intervals:
        if interval.start <= timestamp < interval.end:
            return interval
    return None


def _open_time_between(
    intervals: list[_OpenInterval], start: pd.Timestamp, end: pd.Timestamp
) -> pd.Timedelta:
    """Return the open time that the periods accumulate over [start, end]."""
    total = pd.Timedelta(0)
    for interval in intervals:
        low = max(interval.start, start)
        high = min(interval.end, end)
        if low < high:
            total += high - low
    return total


def _analyze_segment(
    candidates: list[list[bool]],
) -> tuple[list[set[int]], list[bool], list[set[int]], list[bool]]:
    """Analyze one segment of one instrument.

    Parameters
    ----------
    candidates
        `candidates[i][j]` states whether request i and confirmation
        j of the segment form a candidate pair.

    Returns
    -------
    tuple
        [0] For each request, the confirmations that pair with it in
        at least one maximal reconciliation.
        [1] For each request, whether some maximal reconciliation
        leaves it unpaired.
        [2] For each confirmation, the requests that pair with it in
        at least one maximal reconciliation.
        [3] For each confirmation, whether some maximal
        reconciliation leaves it unused.
    """
    m = len(candidates)
    n = len(candidates[0]) if m else 0
    # prefix[i][j]: most pairs using requests[:i] and confirmations[:j].
    prefix = [[0] * (n + 1) for _ in range(m + 1)]
    for i in range(1, m + 1):
        row, previous = prefix[i], prefix[i - 1]
        candidate_row = candidates[i - 1]
        for j in range(1, n + 1):
            best = max(row[j - 1], previous[j])
            if candidate_row[j - 1]:
                best = max(best, previous[j - 1] + 1)
            row[j] = best
    # suffix[i][j]: most pairs using requests[i:] and confirmations[j:].
    suffix = [[0] * (n + 2) for _ in range(m + 2)]
    for i in range(m - 1, -1, -1):
        for j in range(n - 1, -1, -1):
            best = max(suffix[i + 1][j], suffix[i][j + 1])
            if candidates[i][j]:
                best = max(best, suffix[i + 1][j + 1] + 1)
            suffix[i][j] = best
    total = prefix[m][n]

    request_options: list[set[int]] = [set() for _ in range(m)]
    confirmation_options: list[set[int]] = [set() for _ in range(n)]
    for i in range(m):
        for j in range(n):
            if candidates[i][j] and prefix[i][j] + 1 + suffix[i + 1][j + 1] == total:
                request_options[i].add(j)
                confirmation_options[j].add(i)

    request_may_be_unmatched = [
        any(prefix[i][j] + suffix[i + 1][j] == total for j in range(n + 1))
        for i in range(m)
    ]
    confirmation_may_be_unused = [
        any(prefix[i][j] + suffix[i][j + 1] == total for i in range(m + 1))
        for j in range(n)
    ]
    return (
        request_options,
        request_may_be_unmatched,
        confirmation_options,
        confirmation_may_be_unused,
    )


def _status(option_count: int, may_be_unpaired: bool) -> ReconciliationStatus:
    if option_count == 0:
        return ReconciliationStatus.UNMATCHED
    if option_count == 1 and not may_be_unpaired:
        return ReconciliationStatus.VERIFIED
    return ReconciliationStatus.REVIEW


def _require_aware(timestamp: pd.Timestamp, side: str) -> pd.Timestamp:
    if not isinstance(timestamp, pd.Timestamp) or timestamp.tz is None:
        raise ValueError(
            f"{side} timestamps must be timezone-aware pandas Timestamps,"
            f" got {timestamp!r}."
        )
    return timestamp.tz_convert(UTC)


class ReconciliationResult:
    """Outcome of reconciling a request log against a confirmation log.

    The result covers every record of both logs. Views onto the result
    filter or page the same underlying conclusions, so a paged view
    stays consistent with the full view of the same instrument.
    """

    def __init__(
        self,
        request_findings: Iterable[RequestFinding],
        confirmation_findings: Iterable[ConfirmationFinding],
    ):
        self._requests = tuple(
            sorted(
                request_findings,
                key=lambda f: (
                    f.request.instrument,
                    f.request.timestamp,
                    f.request.sequence,
                ),
            )
        )
        self._confirmations = tuple(
            sorted(
                confirmation_findings,
                key=lambda f: (
                    f.confirmation.instrument,
                    f.confirmation.timestamp,
                    f.confirmation.sequence,
                ),
            )
        )

    @property
    def instruments(self) -> tuple[str, ...]:
        """Instruments that appear in either log, sorted."""
        names = {f.request.instrument for f in self._requests}
        names |= {f.confirmation.instrument for f in self._confirmations}
        return tuple(sorted(names))

    def request_findings(self, instrument: str | None = None) -> list[RequestFinding]:
        """Return the finding for every request, or for one instrument.

        Findings come ordered by instrument, then by request
        timestamp, then by log sequence number.
        """
        if instrument is None:
            return list(self._requests)
        return [f for f in self._requests if f.request.instrument == instrument]

    def confirmation_findings(
        self, instrument: str | None = None
    ) -> list[ConfirmationFinding]:
        """Return the finding for every confirmation, or for one instrument.

        Findings come ordered by instrument, then by confirmation
        timestamp, then by log sequence number.
        """
        if instrument is None:
            return list(self._confirmations)
        return [
            f for f in self._confirmations if f.confirmation.instrument == instrument
        ]

    def request_page(
        self, instrument: str, page: int, page_size: int
    ) -> list[RequestFinding]:
        """Return one page of request findings for an instrument.

        Pages order requests by timestamp and then by log sequence
        number. Records outside the page still constrain the findings
        on the page, and concatenating every page reproduces
        `request_findings(instrument)`.

        Parameters
        ----------
        instrument
            Instrument to page.
        page
            Zero-based page number.
        page_size
            Number of findings per page.
        """
        if page < 0 or page_size < 1:
            raise ValueError(
                f"`page` must be >= 0 and `page_size` >= 1, got page={page},"
                f" page_size={page_size}."
            )
        findings = self.request_findings(instrument)
        start = page * page_size
        return findings[start : start + page_size]


def _check_single_pin(
    pin: tuple[RequestRecord, ConfirmationRecord],
    request_positions: dict[RequestRecord, tuple[str, int]],
    confirmation_positions: dict[ConfirmationRecord, tuple[str, int]],
    request_records: dict[RequestRecord, bool],
    confirmation_records: dict[ConfirmationRecord, bool],
    candidates: set[tuple[str, int, int]],
) -> PinConflict | tuple[str, int, int]:
    """Validate one pinned pair against the time requirements.

    Returns the conflict for an invalid pin, and the (instrument,
    request position, confirmation position) key for a valid pin.
    """
    request, confirmation = pin
    reason = None
    if request not in request_records:
        reason = "request is not in the request log"
    elif confirmation not in confirmation_records:
        reason = "confirmation is not in the confirmation log"
    elif request.instrument != confirmation.instrument:
        reason = "request and confirmation name different instruments"
    elif not request_records[request]:
        reason = "request was logged while its market was closed"
    elif not confirmation_records[confirmation]:
        reason = "confirmation was logged while its market was closed"
    if reason is not None:
        return PinConflict((pin,), reason)
    key = (
        request.instrument,
        request_positions[request][1],
        confirmation_positions[confirmation][1],
    )
    if key not in candidates:
        return PinConflict(
            (pin,),
            "pair violates the waiting limits or the confirm precedes the send",
        )
    return key


def _check_pins(
    pins: Iterable[tuple[RequestRecord, ConfirmationRecord]],
    request_positions: dict[RequestRecord, tuple[str, int]],
    confirmation_positions: dict[ConfirmationRecord, tuple[str, int]],
    request_records: dict[RequestRecord, bool],
    confirmation_records: dict[ConfirmationRecord, bool],
    candidates: set[tuple[str, int, int]],
) -> dict[str, list[tuple[int, int]]]:
    """Validate pinned pairs and group them by instrument.

    Returns a mapping of instrument to the pinned (request position,
    confirmation position) pairs of that instrument, sorted by request
    position. Raises ReconciliationConflictError if any pin violates
    the time or ordering requirements.
    """
    conflicts: list[PinConflict] = []
    by_instrument: dict[str, list[tuple[tuple[int, int], tuple]]] = {}
    for pin in pins:
        outcome = _check_single_pin(
            pin,
            request_positions,
            confirmation_positions,
            request_records,
            confirmation_records,
            candidates,
        )
        if isinstance(outcome, PinConflict):
            conflicts.append(outcome)
            continue
        instrument, request_position, confirmation_position = outcome
        by_instrument.setdefault(instrument, []).append(
            ((request_position, confirmation_position), pin)
        )

    for entries in by_instrument.values():
        entries.sort(key=lambda entry: entry[0])
        for left, right in itertools.pairwise(entries):
            (left_request, left_confirmation), left_pin = left
            (right_request, right_confirmation), right_pin = right
            if left_request == right_request:
                conflicts.append(
                    PinConflict(
                        (left_pin, right_pin),
                        "two pinned pairs name the same request",
                    )
                )
            elif left_confirmation >= right_confirmation:
                conflicts.append(
                    PinConflict(
                        (left_pin, right_pin),
                        "pinned pairs cross or name the same confirmation",
                    )
                )
    if conflicts:
        raise ReconciliationConflictError(conflicts)
    return {
        instrument: [entry[0] for entry in entries]
        for instrument, entries in by_instrument.items()
    }


def _sorted_log(records: list, side: str) -> list[tuple]:
    """Return (record, UTC timestamp) pairs ordered for reconciliation.

    Pairs order by timestamp and then by log sequence number.
    """
    times = [_require_aware(record.timestamp, side) for record in records]
    return sorted(
        zip(records, times, strict=True),
        key=lambda item: (item[1], item[0].sequence),
    )


def _group_on_market(
    ordered: list[tuple], locations: dict, instruments: list[str]
) -> dict[str, list[tuple]]:
    """Group a log's on-market records by instrument."""
    return {
        instrument: [
            (record, timestamp)
            for record, timestamp in ordered
            if record.instrument == instrument and locations[record] is not None
        ]
        for instrument in instruments
    }


def _find_candidates(
    instruments: list[str],
    on_market_requests: dict[str, list[tuple[RequestRecord, pd.Timestamp]]],
    on_market_confirmations: dict[str, list[tuple[ConfirmationRecord, pd.Timestamp]]],
    request_intervals: list[_OpenInterval],
    confirmation_intervals: list[_OpenInterval],
) -> set[tuple[str, int, int]]:
    """Return every candidate pair of the two logs.

    A pair is a candidate when the confirm does not precede the send
    and both markets accumulate no more open time between the two
    than the request's limits allow.
    """
    candidates = set()
    for instrument in instruments:
        for i, (request, request_time) in enumerate(on_market_requests[instrument]):
            for j, (_, confirmation_time) in enumerate(
                on_market_confirmations[instrument]
            ):
                if confirmation_time < request_time:
                    continue
                request_wait = _open_time_between(
                    request_intervals, request_time, confirmation_time
                )
                confirmation_wait = _open_time_between(
                    confirmation_intervals, request_time, confirmation_time
                )
                if (
                    request_wait <= request.request_market_limit
                    and confirmation_wait <= request.confirmation_market_limit
                ):
                    candidates.add((instrument, i, j))
    return candidates


def _segment_options(
    instrument: str,
    request_count: int,
    confirmation_count: int,
    instrument_pins: list[tuple[int, int]],
    candidates: set[tuple[str, int, int]],
) -> tuple[list[set[int]], list[bool], list[set[int]], list[bool]]:
    """Combine the analyses of an instrument's pinned and free segments."""
    request_options: list[set[int]] = [set() for _ in range(request_count)]
    confirmation_options: list[set[int]] = [set() for _ in range(confirmation_count)]
    request_may_be_unmatched = [True] * request_count
    confirmation_may_be_unused = [True] * confirmation_count

    for pin_request, pin_confirmation in instrument_pins:
        request_options[pin_request] = {pin_confirmation}
        confirmation_options[pin_confirmation] = {pin_request}
        request_may_be_unmatched[pin_request] = False
        confirmation_may_be_unused[pin_confirmation] = False

    # Pinned pairs split the instrument into independent segments.
    request_start = confirmation_start = 0
    for pin_request, pin_confirmation in [
        *instrument_pins,
        (request_count, confirmation_count),
    ]:
        rows = pin_request - request_start
        columns = pin_confirmation - confirmation_start
        if rows and columns:
            matrix = [
                [
                    (instrument, i, j) in candidates
                    for j in range(confirmation_start, pin_confirmation)
                ]
                for i in range(request_start, pin_request)
            ]
            (
                segment_request_options,
                segment_request_unmatched,
                segment_confirmation_options,
                segment_confirmation_unused,
            ) = _analyze_segment(matrix)
            for i in range(rows):
                request_options[request_start + i] = {
                    confirmation_start + j for j in segment_request_options[i]
                }
                request_may_be_unmatched[request_start + i] = segment_request_unmatched[
                    i
                ]
            for j in range(columns):
                confirmation_options[confirmation_start + j] = {
                    request_start + i for i in segment_confirmation_options[j]
                }
                confirmation_may_be_unused[confirmation_start + j] = (
                    segment_confirmation_unused[j]
                )
        request_start = pin_request + 1
        confirmation_start = pin_confirmation + 1

    return (
        request_options,
        request_may_be_unmatched,
        confirmation_options,
        confirmation_may_be_unused,
    )


def _request_finding(
    request: RequestRecord,
    session: pd.Timestamp,
    options: set[int],
    may_be_unmatched: bool,
    confirmations: list[tuple[ConfirmationRecord, pd.Timestamp]],
    confirmation_sessions: dict[ConfirmationRecord, pd.Timestamp],
) -> RequestFinding:
    status = _status(len(options), may_be_unmatched)
    confirmation = (
        confirmations[next(iter(options))][0]
        if status is ReconciliationStatus.VERIFIED
        else None
    )
    return RequestFinding(
        request=request,
        session=session,
        on_market=True,
        status=status,
        confirmation=confirmation,
        confirmation_session=(
            confirmation_sessions[confirmation] if confirmation is not None else None
        ),
        possible_confirmations=tuple(confirmations[j][0] for j in sorted(options)),
        may_be_unmatched=may_be_unmatched,
    )


def _confirmation_finding(
    confirmation: ConfirmationRecord,
    session: pd.Timestamp,
    options: set[int],
    may_be_unused: bool,
    requests: list[tuple[RequestRecord, pd.Timestamp]],
    request_sessions: dict[RequestRecord, pd.Timestamp],
) -> ConfirmationFinding:
    status = _status(len(options), may_be_unused)
    request = (
        requests[next(iter(options))][0]
        if status is ReconciliationStatus.VERIFIED
        else None
    )
    return ConfirmationFinding(
        confirmation=confirmation,
        session=session,
        on_market=True,
        status=status,
        request=request,
        request_session=request_sessions[request] if request is not None else None,
        possible_requests=tuple(requests[i][0] for i in sorted(options)),
        may_be_unused=may_be_unused,
    )


def reconcile(
    requests: Iterable[RequestRecord],
    confirmations: Iterable[ConfirmationRecord],
    request_calendar: ExchangeCalendar,
    confirmation_calendar: ExchangeCalendar,
    pins: Iterable[tuple[RequestRecord, ConfirmationRecord]] = (),
) -> ReconciliationResult:
    """Reconcile a sealed request log against a sealed confirmation log.

    A request and a confirmation for the same instrument form a
    candidate pair when the confirm does not precede the send and the
    open time that each market accumulates between the two stays
    within the request's two waiting limits. Each market accumulates
    open time on its own calendar, so one market's breaks and closes
    do not pause the other market's count, and a close does not
    withdraw a request that is already sent. Reconciliation pairs as
    many records as possible without crossing pairs for the same
    instrument, and verifies a pair only when every maximal
    reconciliation pairs the same two records.

    Parameters
    ----------
    requests
        The request log. Each entry must carry a timezone-aware
        timestamp that falls within the request market's open time.
        Entries that fall outside receive the
        `ReconciliationStatus.OFF_MARKET` status.
    confirmations
        The confirmation log, under the same rules as `requests`.
    request_calendar
        Calendar of the market that the request endpoint watches.
    confirmation_calendar
        Calendar of the market that the confirmation endpoint
        watches.
    pins
        Pairs that a reviewer has verified against the original
        evidence. Each pinned pair must satisfy the same time and
        ordering requirements as any other pair.

    Returns
    -------
    ReconciliationResult
        The conclusion for every record of both logs.

    Raises
    ------
    ReconciliationConflictError
        If any pinned pair violates the time or ordering
        requirements. The error identifies the conflicting pairs and
        no result is published.
    ValueError
        If a timestamp is timezone-naive or a log contains duplicate
        entries.
    """
    request_list = list(requests)
    confirmation_list = list(confirmations)
    if len(set(request_list)) != len(request_list) or len(
        set(confirmation_list)
    ) != len(confirmation_list):
        raise ValueError("logs must not contain duplicate entries.")

    ordered_requests = _sorted_log(request_list, "request")
    ordered_confirmations = _sorted_log(confirmation_list, "confirmation")

    all_times = [time for _, time in ordered_requests + ordered_confirmations]
    if all_times:
        request_intervals = _open_intervals(
            request_calendar, min(all_times), max(all_times)
        )
        confirmation_intervals = _open_intervals(
            confirmation_calendar, min(all_times), max(all_times)
        )
    else:
        request_intervals = []
        confirmation_intervals = []

    request_locations = {
        record: _locate(request_intervals, timestamp)
        for record, timestamp in ordered_requests
    }
    confirmation_locations = {
        record: _locate(confirmation_intervals, timestamp)
        for record, timestamp in ordered_confirmations
    }
    request_sessions = {
        record: location.session if location is not None else None
        for record, location in request_locations.items()
    }
    confirmation_sessions = {
        record: location.session if location is not None else None
        for record, location in confirmation_locations.items()
    }

    instruments = sorted(
        {record.instrument for record, _ in ordered_requests}
        | {record.instrument for record, _ in ordered_confirmations}
    )
    on_market_requests = _group_on_market(
        ordered_requests, request_locations, instruments
    )
    on_market_confirmations = _group_on_market(
        ordered_confirmations, confirmation_locations, instruments
    )
    candidates = _find_candidates(
        instruments,
        on_market_requests,
        on_market_confirmations,
        request_intervals,
        confirmation_intervals,
    )

    pinned = _check_pins(
        pins,
        {
            record: (instrument, i)
            for instrument in instruments
            for i, (record, _) in enumerate(on_market_requests[instrument])
        },
        {
            record: (instrument, j)
            for instrument in instruments
            for j, (record, _) in enumerate(on_market_confirmations[instrument])
        },
        {
            record: request_locations[record] is not None
            for record, _ in ordered_requests
        },
        {
            record: confirmation_locations[record] is not None
            for record, _ in ordered_confirmations
        },
        candidates,
    )

    request_findings: list[RequestFinding] = []
    confirmation_findings: list[ConfirmationFinding] = []
    for instrument in instruments:
        segment_requests = on_market_requests[instrument]
        segment_confirmations = on_market_confirmations[instrument]
        (
            request_options,
            request_may_be_unmatched,
            confirmation_options,
            confirmation_may_be_unused,
        ) = _segment_options(
            instrument,
            len(segment_requests),
            len(segment_confirmations),
            pinned.get(instrument, []),
            candidates,
        )
        for i, (request, _) in enumerate(segment_requests):
            request_findings.append(
                _request_finding(
                    request,
                    request_sessions[request],
                    request_options[i],
                    request_may_be_unmatched[i],
                    segment_confirmations,
                    confirmation_sessions,
                )
            )
        for j, (confirmation, _) in enumerate(segment_confirmations):
            confirmation_findings.append(
                _confirmation_finding(
                    confirmation,
                    confirmation_sessions[confirmation],
                    confirmation_options[j],
                    confirmation_may_be_unused[j],
                    segment_requests,
                    request_sessions,
                )
            )

    for record, _ in ordered_requests:
        if request_locations[record] is None:
            request_findings.append(
                RequestFinding(
                    request=record,
                    session=None,
                    on_market=False,
                    status=ReconciliationStatus.OFF_MARKET,
                    confirmation=None,
                    confirmation_session=None,
                    possible_confirmations=(),
                    may_be_unmatched=True,
                )
            )
    for record, _ in ordered_confirmations:
        if confirmation_locations[record] is None:
            confirmation_findings.append(
                ConfirmationFinding(
                    confirmation=record,
                    session=None,
                    on_market=False,
                    status=ReconciliationStatus.OFF_MARKET,
                    request=None,
                    request_session=None,
                    possible_requests=(),
                    may_be_unused=True,
                )
            )

    return ReconciliationResult(request_findings, confirmation_findings)
