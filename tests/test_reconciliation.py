import pandas as pd
import pytest

import exchange_calendars as ec
from exchange_calendars import (
    ConfirmationRecord,
    ReconciliationConflictError,
    ReconciliationStatus,
    RequestRecord,
    reconcile,
)

XHKG = ec.get_calendar("XHKG")
XTKS = ec.get_calendar("XTKS")

SESSION_1129 = pd.Timestamp("2024-11-29")
SESSION_1224 = pd.Timestamp("2024-12-24")


def make_request(
    instrument, timestamp, sequence, request_minutes, confirmation_minutes
):
    return RequestRecord(
        instrument=instrument,
        timestamp=pd.Timestamp(timestamp, tz="UTC"),
        sequence=sequence,
        request_market_limit=pd.Timedelta(minutes=request_minutes),
        confirmation_market_limit=pd.Timedelta(minutes=confirmation_minutes),
    )


def make_confirmation(instrument, timestamp, sequence):
    return ConfirmationRecord(
        instrument=instrument,
        timestamp=pd.Timestamp(timestamp, tz="UTC"),
        sequence=sequence,
    )


@pytest.fixture
def november_batch():
    # XHKG 2024-11-29: 01:30-04:00 and 05:00-08:00 UTC.
    # XTKS 2024-11-29: 00:00-02:30 and 03:30-06:30 UTC.
    s1 = make_request("I", "2024-11-29 02:23", 1, 64, 8)
    s2 = make_request("I", "2024-11-29 02:28", 2, 64, 8)
    t1 = make_confirmation("I", "2024-11-29 02:29", 1)
    t2 = make_confirmation("I", "2024-11-29 03:31", 2)
    return s1, s2, t1, t2


def findings_by_request(result, instrument="I"):
    return {f.request: f for f in result.request_findings(instrument)}


def findings_by_confirmation(result, instrument="I"):
    return {f.confirmation: f for f in result.confirmation_findings(instrument)}


def test_verified_pairs(november_batch):
    s1, s2, t1, t2 = november_batch
    result = reconcile([s1, s2], [t1, t2], XHKG, XTKS)

    requests = findings_by_request(result)
    assert requests[s1].status is ReconciliationStatus.VERIFIED
    assert requests[s1].confirmation == t1
    assert requests[s1].possible_confirmations == (t1,)
    assert not requests[s1].may_be_unmatched
    # S2 -> T2 accumulates 63 minutes of XHKG open time and 3 minutes
    # of XTKS open time, both within the 64 and 8 minute limits.
    assert requests[s2].status is ReconciliationStatus.VERIFIED
    assert requests[s2].confirmation == t2
    assert requests[s2].possible_confirmations == (t2,)
    assert not requests[s2].may_be_unmatched

    confirmations = findings_by_confirmation(result)
    assert confirmations[t1].status is ReconciliationStatus.VERIFIED
    assert confirmations[t1].request == s1
    assert confirmations[t2].status is ReconciliationStatus.VERIFIED
    assert confirmations[t2].request == s2


def test_session_labels(november_batch):
    s1, s2, t1, t2 = november_batch
    result = reconcile([s1, s2], [t1, t2], XHKG, XTKS)

    requests = findings_by_request(result)
    assert requests[s1].session == SESSION_1129
    assert requests[s1].confirmation_session == SESSION_1129
    assert requests[s2].session == SESSION_1129
    assert requests[s2].confirmation_session == SESSION_1129

    confirmations = findings_by_confirmation(result)
    assert confirmations[t1].session == SESSION_1129
    assert confirmations[t1].request_session == SESSION_1129


def test_paged_view_consistent_with_full_view(november_batch):
    s1, s2, t1, t2 = november_batch
    result = reconcile([s1, s2], [t1, t2], XHKG, XTKS)

    full = result.request_findings("I")
    pages = result.request_page("I", 0, 1) + result.request_page("I", 1, 1)
    assert pages == full

    # A page that holds only S2 still sees S1 claim T1.
    s2_page = result.request_page("I", 1, 1)
    assert len(s2_page) == 1
    assert s2_page[0].request == s2
    assert s2_page[0].status is ReconciliationStatus.VERIFIED
    assert s2_page[0].possible_confirmations == (t2,)


@pytest.fixture
def relaxed_batch(november_batch):
    _, _, t1, t2 = november_batch
    s1 = make_request("I", "2024-11-29 02:23", 1, 70, 8)
    s2 = make_request("I", "2024-11-29 02:28", 2, 5, 8)
    return s1, s2, t1, t2


def test_ambiguous_pairs_need_review(relaxed_batch):
    s1, s2, t1, t2 = relaxed_batch
    result = reconcile([s1, s2], [t1, t2], XHKG, XTKS)

    # At most one pair reconciles: S2 -> T2 exceeds S2's 5 minute
    # XHKG limit, and S1 -> T2 crosses S2 -> T1.
    requests = findings_by_request(result)
    assert requests[s1].status is ReconciliationStatus.REVIEW
    assert requests[s1].possible_confirmations == (t1, t2)
    assert requests[s1].may_be_unmatched
    assert requests[s2].status is ReconciliationStatus.REVIEW
    assert requests[s2].possible_confirmations == (t1,)
    assert requests[s2].may_be_unmatched

    confirmations = findings_by_confirmation(result)
    assert confirmations[t1].status is ReconciliationStatus.REVIEW
    assert confirmations[t1].possible_requests == (s1, s2)
    assert confirmations[t1].may_be_unused
    assert confirmations[t2].status is ReconciliationStatus.REVIEW
    assert confirmations[t2].possible_requests == (s1,)
    assert confirmations[t2].may_be_unused


def test_pinned_pair(relaxed_batch):
    s1, s2, t1, t2 = relaxed_batch
    result = reconcile([s1, s2], [t1, t2], XHKG, XTKS, pins=[(s2, t1)])

    requests = findings_by_request(result)
    assert requests[s2].status is ReconciliationStatus.VERIFIED
    assert requests[s2].confirmation == t1
    # The pin leaves S1 no confirmation: S1 -> T2 would cross S2 -> T1.
    assert requests[s1].status is ReconciliationStatus.UNMATCHED
    assert requests[s1].possible_confirmations == ()

    confirmations = findings_by_confirmation(result)
    assert confirmations[t1].status is ReconciliationStatus.VERIFIED
    assert confirmations[t1].request == s2
    assert confirmations[t2].status is ReconciliationStatus.UNMATCHED
    assert confirmations[t2].possible_requests == ()


def test_pin_violating_limits_conflicts(relaxed_batch):
    s1, s2, t1, t2 = relaxed_batch
    # S2 -> T2 accumulates 63 minutes of XHKG open time, over S2's
    # 5 minute limit.
    with pytest.raises(ReconciliationConflictError) as excinfo:
        reconcile([s1, s2], [t1, t2], XHKG, XTKS, pins=[(s2, t2)])
    assert excinfo.value.conflicts[0].pins == ((s2, t2),)


def test_crossing_pins_conflict(relaxed_batch):
    s1, s2, t1, t2 = relaxed_batch
    with pytest.raises(ReconciliationConflictError) as excinfo:
        reconcile([s1, s2], [t1, t2], XHKG, XTKS, pins=[(s1, t2), (s2, t1)])
    conflicts = excinfo.value.conflicts
    assert len(conflicts) == 1
    assert conflicts[0].pins == ((s1, t2), (s2, t1))


def test_pin_with_unknown_record_conflicts(relaxed_batch):
    s1, s2, t1, t2 = relaxed_batch
    stranger = make_confirmation("I", "2024-11-29 02:40", 3)
    with pytest.raises(ReconciliationConflictError):
        reconcile([s1, s2], [t1, t2], XHKG, XTKS, pins=[(s1, stranger)])


def test_early_close_session():
    # XHKG 2024-12-24 closes early at 04:00 UTC. XTKS trades its
    # regular 00:00-02:30 and 03:30-06:30 UTC sessions.
    r1 = make_request("I", "2024-12-24 03:59", 1, 64, 8)
    c1 = make_confirmation("I", "2024-12-24 04:02", 1)
    r2 = make_request("I", "2024-12-24 04:00", 2, 64, 8)
    result = reconcile([r1, r2], [c1], XHKG, XTKS)

    requests = findings_by_request(result)
    # R1 -> C1 accumulates 1 minute of XHKG open time and 3 minutes
    # of XTKS open time.
    assert requests[r1].status is ReconciliationStatus.VERIFIED
    assert requests[r1].confirmation == c1
    assert requests[r1].session == SESSION_1224
    # R2 arrives at the close, which counts as closed.
    assert requests[r2].status is ReconciliationStatus.OFF_MARKET
    assert not requests[r2].on_market
    assert requests[r2].session is None

    confirmations = findings_by_confirmation(result)
    assert confirmations[c1].status is ReconciliationStatus.VERIFIED
    assert confirmations[c1].request == r1


def test_boundary_instants():
    at_open = make_request("I", "2024-11-29 01:30", 1, 64, 8)
    at_close = make_request("I", "2024-11-29 04:00", 2, 64, 8)
    at_break_end = make_confirmation("I", "2024-11-29 03:30", 1)
    at_break_start = make_confirmation("I", "2024-11-29 02:30", 2)
    result = reconcile([at_open, at_close], [at_break_end, at_break_start], XHKG, XTKS)

    requests = findings_by_request(result)
    assert requests[at_open].on_market
    assert requests[at_open].session == SESSION_1129
    assert requests[at_close].status is ReconciliationStatus.OFF_MARKET

    confirmations = findings_by_confirmation(result)
    assert confirmations[at_break_end].on_market
    assert confirmations[at_break_end].session == SESSION_1129
    assert confirmations[at_break_start].status is ReconciliationStatus.OFF_MARKET


def test_same_timestamp_events_follow_log_sequence():
    first = make_request("I", "2024-11-29 02:00", 1, 60, 60)
    second = make_request("I", "2024-11-29 02:00", 2, 60, 60)
    conf_first = make_confirmation("I", "2024-11-29 02:01", 1)
    conf_second = make_confirmation("I", "2024-11-29 02:01", 2)
    result = reconcile([second, first], [conf_second, conf_first], XHKG, XTKS)

    requests = findings_by_request(result)
    assert requests[first].status is ReconciliationStatus.VERIFIED
    assert requests[first].confirmation == conf_first
    assert requests[second].status is ReconciliationStatus.VERIFIED
    assert requests[second].confirmation == conf_second


def test_confirmation_preceding_send_stays_unmatched():
    request = make_request("I", "2024-11-29 02:00", 1, 60, 60)
    confirmation = make_confirmation("I", "2024-11-29 01:59", 1)
    result = reconcile([request], [confirmation], XHKG, XTKS)

    requests = findings_by_request(result)
    assert requests[request].status is ReconciliationStatus.UNMATCHED
    confirmations = findings_by_confirmation(result)
    assert confirmations[confirmation].status is ReconciliationStatus.UNMATCHED


def test_instruments_reconcile_independently():
    request_a = make_request("A", "2024-11-29 02:00", 1, 60, 60)
    request_b = make_request("B", "2024-11-29 02:00", 2, 60, 60)
    confirmation_b = make_confirmation("B", "2024-11-29 02:01", 1)
    confirmation_a = make_confirmation("A", "2024-11-29 02:01", 2)
    result = reconcile(
        [request_a, request_b], [confirmation_b, confirmation_a], XHKG, XTKS
    )

    requests = findings_by_request(result, "A") | findings_by_request(result, "B")
    assert requests[request_a].confirmation == confirmation_a
    assert requests[request_b].confirmation == confirmation_b
    assert result.instruments == ("A", "B")


def test_naive_timestamp_rejected():
    record = RequestRecord(
        instrument="I",
        timestamp=pd.Timestamp("2024-11-29 02:00"),
        sequence=1,
        request_market_limit=pd.Timedelta(minutes=60),
        confirmation_market_limit=pd.Timedelta(minutes=60),
    )
    with pytest.raises(ValueError, match="timezone-aware"):
        reconcile([record], [], XHKG, XTKS)


def test_duplicate_entries_rejected(november_batch):
    s1, _s2, t1, t2 = november_batch
    with pytest.raises(ValueError, match="duplicate"):
        reconcile([s1, s1], [t1, t2], XHKG, XTKS)
