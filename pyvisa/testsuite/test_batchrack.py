# -*- coding: utf-8 -*-
"""Tests for :mod:`pyvisa.batchrack`.

The tests pin down the coordination invariants from the GSB1109-PERSONAL-60055
task using the in-memory PyVISA driver:

* one status notification -> at most one actual read-clear;
* ``read_stb`` peeks and raw event waits are not claims;
* merged bits are decoded by driver position + original command number;
* identical word/bits in a later notification keep their own sequence;
* a timed-out/cancelled wait never loses already-arrived receipts;
* a stale event object cannot fetch/clear a newer epoch's bits;
* disconnect before the FSR request aborts the claim and ends the event;
* reopen opens a new session and reconciles device receipts vs 待核 batches;
* event close counts and register fetch counts are exact.

The full fixed-order scripted timeline lives in ``batch_rack_sample.py`` and is
executed by :func:`test_sample_fixed_order_scenario`.
"""

import sys
import threading
import uuid
from pathlib import Path

import pytest

from pyvisa import constants, errors
from pyvisa.batchrack import (
    AuditLedger,
    BatchDisconnected,
    BatchRackDuty,
    BatchRackInstrument,
    LedgerKind,
    LegacyRawListener,
    MemoryRackLibrary,
    WatchState,
)
from pyvisa.highlevel import VisaLibraryBase
from pyvisa.resources import MessageBasedResource

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from batch_rack_sample import run_scenario  # noqa: E402


def _new_duty(ledger=None):
    driver = MemoryRackLibrary(f"memory-rack-test-{uuid.uuid4().hex[:10]}")
    duty = BatchRackDuty.open(driver, ledger=ledger or AuditLedger())
    return driver, duty


def _start(duty, source, command, bit, value=0, batch=""):
    return duty.instrument.start_batch_command(
        source, command, bit, result_value=value, batch_id=batch
    )


# ---------------------------------------------------------------------------
# The end-to-end fixed-order sample
# ---------------------------------------------------------------------------


def test_sample_fixed_order_scenario():
    report = run_scenario(verbose=False)

    assert report.counters == {
        "register_fetch_count": 2,
        "stb_peek_count": 3,
        "receipt_query_count": 1,
        "receipt_journal_count": 3,
        "event_context_close_count": 4,
        "notification_count": 4,
        "fetch_log_count": 2,
        "ev1_close_calls": 2,
        "ev2_close_calls": 1,
        "evD_close_calls": 1,
    }
    assert len(report.passed_checks) >= 70

    driver = report.driver
    assert driver.fetch_count == 2
    assert [entry["seq"] for entry in driver.context_close_log] == [1, 2, 3, 4]
    assert [record.seq for record in driver.notification_log] == [1, 2, 3, 4]

    recon = report.reconciliation
    assert [item.source_no for item in recon.adopted] == ["A", "B", "C"]
    assert len(recon.pending) == 1
    pending_d = recon.pending[0]
    assert pending_d.source_no == "D"
    assert pending_d.status_word == 0x04
    assert pending_d.notification_seq == 3

    assert isinstance(report.disconnect_error, BatchDisconnected)
    assert report.events["seq1-AB"].close_count == 2
    assert report.events["seq2-C"].close_count == 1
    assert report.events["seq3-D"].close_count == 1

    rc = report.ledger.of_kind(LedgerKind.READ_CLEAR)
    assert [entry.cause for entry in rc] == ["claim:CLM-001", "claim:CLM-002"]
    assert [entry.detail["fetch_no"] for entry in rc] == [1, 2]


# ---------------------------------------------------------------------------
# PyVISA backend fidelity
# ---------------------------------------------------------------------------


def test_memory_driver_is_a_real_pyvisa_backend():
    driver, duty = _new_duty()
    try:
        assert isinstance(driver, VisaLibraryBase)
        assert isinstance(duty.instrument, MessageBasedResource)
        assert isinstance(duty.instrument, BatchRackInstrument)
        _rm_session, status = driver.open_default_resource_manager()
        assert status == constants.StatusCode.success
        assert isinstance(duty.instrument.read_stb(), int)
        assert duty.instrument.session == duty.session_id
    finally:
        duty.instrument.close()


def test_read_stb_peek_is_non_destructive_and_not_a_claim():
    driver, duty = _new_duty()
    _start(duty, "A", "CMD-A", 0, 10)
    driver.arrive(["A"], session=duty.session_id)

    assert duty.instrument.read_stb() == 0x41
    assert duty.instrument.read_stb() == 0x41
    assert driver.stb_peek_count == 2
    assert driver.fetch_count == 0
    assert driver.fsr == 0x01

    event = duty.receive_event()
    claim = duty.claim_event(event, claimant="tester")
    duty.close_event(event, cause=f"claim:{claim.claim_id}")

    assert claim.performed_fetch is True
    assert driver.fetch_count == 1
    assert driver.stb_peek_count == 2
    assert driver.fsr == 0
    assert claim.outcomes["A"].status_word == 0x01


# ---------------------------------------------------------------------------
# Merged notification + two recipients
# ---------------------------------------------------------------------------


def test_merged_notification_delivers_to_both_recipients_once():
    driver, duty = _new_duty()
    _start(duty, "A", "CMD-A-1", 0, 101, "LIST-A")
    _start(duty, "B", "CMD-B-1", 1, 202, "LIST-B")
    watch_a = duty.watch("wa", "recipient-alpha", {"A-list": ["A"]})
    watch_b = duty.watch("wb", "recipient-beta", {"B-list": ["B"]})

    record = driver.arrive(["A", "B"], session=duty.session_id)
    assert record.seq == 1
    assert record.status_word == 0x03

    event = duty.receive_event()
    claim = duty.claim_event(event, claimant="loop")
    duty.close_event(event, cause=f"claim:{claim.claim_id}")

    assert driver.fetch_count == 1
    assert claim.fetch_no == 1
    assert set(claim.outcomes) == {"A", "B"}
    assert claim.delivered_to == {"wa": ["A"], "wb": ["B"]}
    assert watch_a.state is WatchState.DELIVERED
    assert watch_b.state is WatchState.DELIVERED
    assert watch_a.results["A"].command_no == "CMD-A-1"
    assert watch_b.results["B"].command_no == "CMD-B-1"
    assert watch_a.results["A"].status_word == 0x03
    assert len(driver.receipt_journal) == 2


def test_timeout_after_notification_then_source_reclaim_uses_cache():
    driver, duty = _new_duty()
    _start(duty, "A", "CMD-A-9", 0, 7)
    _start(duty, "B", "CMD-B-9", 1, 8)
    watch_a = duty.watch("wa", "alpha", {"A": ["A"]})
    watch_b = duty.watch("wb", "beta", {"B": ["B"]})

    driver.arrive(["A", "B"], session=duty.session_id)
    event = duty.receive_event()

    # A's wait expires in the gap after arrival and before result registration.
    assert watch_a.expire("timeout gate") is True
    assert watch_a.state is WatchState.TIMED_OUT

    claim = duty.claim_event(event, claimant="loop")
    duty.close_event(event, cause=f"claim:{claim.claim_id}")

    # Only the still-waiting B gets the push delivery.
    assert watch_b.state is WatchState.DELIVERED
    assert watch_a.results == {}
    assert claim.delivered_to == {"wb": ["B"]}
    assert driver.fetch_count == 1

    # A re-claims its original batch by source number: cached, no refetch.
    again = duty.claim_source("A", claimant="alpha-reclaim")
    assert again.source_no == "A"
    assert again.command_no == "CMD-A-9"
    assert again.notification_seq == 1
    assert again.claim_id == claim.claim_id
    assert again.served_from_cache is True
    assert driver.fetch_count == 1

    # A second reclaim is still a cache hit.
    again2 = duty.claim_source("A", claimant="alpha-reclaim-2")
    assert again2.fetch_no == claim.fetch_no
    assert driver.fetch_count == 1


def test_cancelled_wait_does_not_lose_other_arrived_reports():
    driver, duty = _new_duty()
    _start(duty, "A", "CMD-A-C", 0, 1)
    _start(duty, "B", "CMD-B-C", 1, 2)
    watch_a = duty.watch("wa", "alpha", {"A": ["A"]})
    watch_b = duty.watch("wb", "beta", {"B": ["B"]})

    driver.arrive(["A", "B"], session=duty.session_id)
    event = duty.receive_event()
    assert watch_a.cancel("recipient cancelled its wait") is True

    claim = duty.claim_event(event, claimant="loop")
    duty.close_event(event, cause=f"claim:{claim.claim_id}")

    assert watch_a.state is WatchState.CANCELLED
    assert watch_b.state is WatchState.DELIVERED
    assert "B" in watch_b.results
    # The cancelled party can still retrieve its already-arrived report.
    result_a = duty.claim_source("A", claimant="alpha-after-cancel")
    assert result_a.value == 1
    assert driver.fetch_count == 1


def test_claim_unknown_source_raises():
    _, duty = _new_duty()
    with pytest.raises(Exception):
        duty.claim_source("GHOST", claimant="x")


# ---------------------------------------------------------------------------
# Sequence identity and stale events
# ---------------------------------------------------------------------------


def test_identical_word_and_bits_later_notification_has_own_seq():
    driver, duty = _new_duty()
    _start(duty, "A", "CMD-A-0", bit=0, value=1)
    driver.arrive(["A"], session=duty.session_id)
    ev1 = duty.receive_event()
    c1 = duty.claim_event(ev1, claimant="first")
    duty.close_event(ev1, cause=f"claim:{c1.claim_id}")
    assert c1.outcomes["A"].notification_seq == 1

    # New job C reuses bit 0 and produces the exact same word 0x01.
    _start(duty, "C", "CMD-C-0", bit=0, value=2)
    record2 = driver.arrive(["C"], session=duty.session_id)
    assert record2.seq == 2
    assert record2.status_word == 0x01
    assert record2.correlations[0].command_no == "CMD-C-0"

    ev2 = duty.receive_event()
    c2 = duty.claim_event(ev2, claimant="second")
    duty.close_event(ev2, cause=f"claim:{c2.claim_id}")

    assert driver.fetch_count == 2
    assert c2.outcomes["C"].notification_seq == 2
    assert c2.outcomes["C"].claim_id != c1.claim_id

    # The old event still resolves to epoch 1 only.
    replay = duty.claim_event(ev1, claimant="late")
    assert replay.cached_replay is True
    assert replay.performed_fetch is False
    assert set(replay.outcomes) == {"A"}
    assert replay.outcomes["A"].notification_seq == 1
    assert driver.fetch_count == 2


def test_stale_event_claim_cannot_clear_newer_pending_bits():
    driver, duty = _new_duty()
    _start(duty, "A", "CMD-A-S", bit=0, value=11)
    driver.arrive(["A"], session=duty.session_id)
    ev_old = duty.receive_event()
    claim_old = duty.claim_event(ev_old, claimant="primary")
    duty.close_event(ev_old, cause=f"claim:{claim_old.claim_id}")
    assert driver.fetch_count == 1

    # C arrives with the same bit while the old event object is still held.
    _start(duty, "C", "CMD-C-S", bit=0, value=22)
    driver.arrive(["C"], session=duty.session_id)
    ev_new = duty.receive_event()
    assert driver.fsr == 0x01

    # Late wake through the stale event must not touch the register.
    stale = duty.claim_event(ev_old, claimant="late-listener")
    assert stale.cached_replay is True
    assert driver.fetch_count == 1
    assert driver.fsr == 0x01  # C's bit still present
    assert sorted(stale.outcomes) == ["A"]

    # The real new event performs the only C read-clear.
    claim_c = duty.claim_event(ev_new, claimant="current")
    duty.close_event(ev_new, cause=f"claim:{claim_c.claim_id}")
    assert driver.fetch_count == 2
    assert driver.fsr == 0
    assert claim_c.outcomes["C"].command_no == "CMD-C-S"
    assert claim_c.outcomes["C"].notification_seq == 2


# ---------------------------------------------------------------------------
# Disconnect and reopen reconciliation
# ---------------------------------------------------------------------------


def test_disconnect_after_event_before_request_aborts_and_ends_event():
    driver, duty = _new_duty()
    _start(duty, "D", "CMD-D-1", bit=2, value=0x0404)
    driver.arrive(["D"], session=duty.session_id)
    event_d = duty.receive_event()
    old_session = duty.session_id

    duty.drop_connection("link lost")
    with pytest.raises(errors.VisaIOError) as excinfo:
        duty.instrument.read_stb()
    assert excinfo.value.error_code == constants.StatusCode.error_connection_lost

    with pytest.raises(BatchDisconnected) as exc:
        duty.claim_event(event_d, claimant="loop-d")
    assert exc.value.session == old_session
    assert exc.value.claim_id == "CLM-001"

    assert driver.fetch_count == 0
    assert driver.fsr == 0x04
    close_count = duty.close_event(event_d, cause=f"disconnect:session-{old_session}")
    assert close_count == 1
    assert driver.context_close_count == 1

    end_entries = duty.ledger.of_kind(LedgerKind.EVENT_END)
    assert end_entries[-1].cause == f"disconnect:session-{old_session}"
    assert duty.ledger.of_kind(LedgerKind.READ_CLEAR_FAILED)


def test_reopen_adopts_old_device_receipts():
    driver, duty = _new_duty()
    _start(duty, "A", "CMD-A-R", bit=0, value=1)
    _start(duty, "B", "CMD-B-R", bit=1, value=2)
    driver.arrive(["A", "B"], session=duty.session_id)
    event = duty.receive_event()
    claim = duty.claim_event(event, claimant="before-reopen")
    duty.close_event(event, cause=f"claim:{claim.claim_id}")
    assert len(driver.receipt_journal) == 2

    report = duty.reopen()
    assert report.new_session != report.old_session
    assert duty.session_id == report.new_session

    recon = duty.reconcile(["A", "B"])
    assert [item.source_no for item in recon.adopted] == ["A", "B"]
    assert recon.pending == ()
    assert recon.device_receipt_count == 2
    # Receipt lookup is non-clearing.
    assert driver.fetch_count == 1
    assert len(driver.receipt_journal) == 2


def test_reopen_with_only_new_records_marks_old_batch_pending():
    driver, duty = _new_duty()

    # Old batch D: event received, then disconnect before any read-clear.
    _start(duty, "D", "CMD-D-P", bit=2, value=4)
    driver.arrive(["D"], session=duty.session_id)
    event_d = duty.receive_event()
    duty.drop_connection("unplug")
    with pytest.raises(BatchDisconnected):
        duty.claim_event(event_d, claimant="d-loop")
    duty.close_event(event_d, cause="disconnect:session-dead")

    # Reopen on a new session.  The vendor device purges the stale group left
    # by the aborted session (no receipt was ever produced for D).
    reopen = duty.reopen()
    driver.reset_factory_register()
    assert driver.fsr == 0

    # Process a genuinely new batch E on the new session: its receipt is the
    # only record the reopened duty can find.
    _start(duty, "E", "CMD-E-NEW", bit=3, value=5)
    driver.arrive(["E"], session=reopen.new_session)
    event_e = duty.receive_event()
    claim_e = duty.claim_event(event_e, claimant="new-session-loop")
    duty.close_event(event_e, cause=f"claim:{claim_e.claim_id}")

    assert [r.source_no for r in driver.receipt_journal] == ["E"]
    assert driver.fetch_count == 1

    # Reconciling the old batch D against a store containing only new records
    # must mark D 待核 rather than fabricate or re-clear it.
    recon = duty.reconcile(["D"])
    assert recon.adopted == ()
    assert len(recon.pending) == 1
    pending = recon.pending[0]
    assert pending.source_no == "D"
    assert pending.status_word == 0x04
    assert pending.notification_seq == 1
    assert pending.new_session == reopen.new_session
    assert "no_old_device_receipt" in pending.reason
    assert driver.fsr == 0  # E's group was cleared by its own claim


# ---------------------------------------------------------------------------
# Legacy raw listener compatibility
# ---------------------------------------------------------------------------


def test_legacy_raw_listener_can_wait_on_original_event_only():
    driver, duty = _new_duty()
    _start(duty, "L", "CMD-L-LEG", bit=3, value=9)
    record = driver.arrive(["L"], session=duty.session_id)

    legacy = LegacyRawListener(duty.instrument)
    response = legacy.wait_original_event(timeout_ms=2000)

    assert response.timed_out is False
    assert response.event.event_type == constants.EventType.service_request
    context_id = response.event._context
    assert driver.contexts[context_id].record.seq == record.seq == 1

    LegacyRawListener.close_response(response)
    assert driver.context_close_count == 1
    # The legacy program never claims and never reads the FSR.
    assert driver.fetch_count == 0
    assert driver.stb_peek_count == 0
    assert driver.fsr == 0x08


# ---------------------------------------------------------------------------
# Real threading behavior
# ---------------------------------------------------------------------------


def test_watch_real_wallclock_delivery_and_timeout():
    driver, duty = _new_duty()

    # Delivery path: a blocked recipient thread is woken by the claim fan-out.
    _start(duty, "T", "CMD-T-TH", bit=0, value=77)
    watch = duty.watch("wt", "thread-recipient", {"T-list": ["T"]})
    outcome: dict = {}

    def recipient() -> None:
        outcome["results"] = watch.wait(timeout=2.0)

    thread = threading.Thread(target=recipient)
    thread.start()
    threading.Event().wait(0.05)  # let the thread enter the condition wait

    driver.arrive(["T"], session=duty.session_id)
    event = duty.receive_event()
    claim = duty.claim_event(event, claimant="threaded-loop")
    duty.close_event(event, cause=f"claim:{claim.claim_id}")

    thread.join(timeout=3.0)
    assert not thread.is_alive()
    assert outcome["results"]["T"].value == 77
    assert watch.state is WatchState.DELIVERED

    # Timeout path with no notification.
    idle = duty.watch("wi", "idle-recipient", {"U-list": ["U"]})
    results = idle.wait(timeout=0.05)
    assert results == {}
    assert idle.state is WatchState.TIMED_OUT


def test_concurrent_claims_for_same_epoch_perform_one_fetch():
    driver, duty = _new_duty()
    _start(duty, "A", "CMD-A-CONC", bit=0, value=3)
    driver.arrive(["A"], session=duty.session_id)
    event = duty.receive_event()

    barrier = threading.Barrier(2)
    records: list = []
    errors: list = []

    def claimer(name: str) -> None:
        barrier.wait()
        try:
            records.append(duty.claim_event(event, claimant=name))
        except Exception as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=claimer, args=("worker-1",)),
        threading.Thread(target=claimer, args=("worker-2",)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5.0)

    assert errors == []
    assert len(records) == 2
    assert driver.fetch_count == 1
    performed = [record for record in records if record.performed_fetch]
    replays = [record for record in records if record.cached_replay]
    assert len(performed) == 1
    assert len(replays) == 1
    assert all(record.claim_id == "CLM-001" for record in records)
    assert set(records[0].outcomes) == {"A"}
