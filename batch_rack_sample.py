#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Fixed-order verification sample for the PyVISA batch-notification rack.

This script drives the whole scenario from the task description against the
in-memory PyVISA backend in :mod:`pyvisa.batchrack` and checks every
invariant in a deterministic local order (no real threads, no timing
dependence):

  1. Jobs A and B are started through real PyVISA write commands.
  2. The first status notification merges A/B completion bits (word 0x03).
     A's wait times out *after* the notification arrived but *before* the
     read-clear result is registered.
  3. The single read-clear (register fetch #1) produces receipts for A and
     B; only B, still waiting, receives the current result.
  4. A re-claims its original batch by source number and gets its cached
     result without a second register fetch.
  5. New batch C reuses A's bit (bit 0, word 0x01) as notification seq #2.
     A late listener still holding the old seq-#1 event wakes and claims
     through the stale event: cache replay only, zero fetches, C's bit stays
     in the register.  C's proper claim is fetch #2 and its receipt is
     attributed to the new command number / seq.
  6. Job D receives the real PyVISA event (seq #3) and then the connection
     drops before the FSR request; the claim fails with a disconnect cause
     and the event ends attributed to the disconnect.
  7. Reopening opens a new session; reconciliation still finds the old device
     receipts for A/B/C but none for D, so D is marked 待核 (pending
     verification) with its last status word.
  8. A legacy listener using only the raw ``wait_on_event`` API waits on a
     fresh seq-#4 event and performs no read-clear at all.

Run::

    .venv/bin/python batch_rack_sample.py

The script prints the step trace, the audit ledger and the counter check
block, and exits non-zero if any invariant fails.  ``run_scenario`` is also
imported by ``pyvisa/testsuite/test_batchrack.py``.
"""

from __future__ import annotations

import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

# Allow running straight from a checkout without an installed package.
_ROOT = Path(__file__).resolve().parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from pyvisa import constants  # noqa: E402
from pyvisa.batchrack import (  # noqa: E402
    AuditLedger,
    BatchDisconnected,
    BatchRackDuty,
    BatchRackInstrument,
    BatchWatch,
    ClaimRecord,
    LedgerKind,
    LegacyRawListener,
    MemoryRackLibrary,
    NotificationEvent,
    Reconciliation,
    ReopenReport,
)


@dataclass
class ScenarioReport:
    """Everything the verification harness and tests can inspect."""

    driver: MemoryRackLibrary
    ledger: AuditLedger
    duty: Optional[BatchRackDuty] = None
    events: Dict[str, NotificationEvent] = field(default_factory=dict)
    watches: Dict[str, BatchWatch] = field(default_factory=dict)
    claims: Dict[str, ClaimRecord] = field(default_factory=dict)
    reconciliation: Optional[Reconciliation] = None
    reopen: Optional[ReopenReport] = None
    legacy_response: Any = None
    legacy_context_id: Optional[int] = None
    disconnected_session: Optional[int] = None
    disconnect_error: Optional[BatchDisconnected] = None
    a_reclaim: Any = None
    counters: Dict[str, int] = field(default_factory=dict)
    caller_report: Dict[str, Any] = field(default_factory=dict)
    passed_checks: List[str] = field(default_factory=list)


def _check(report: ScenarioReport, condition: bool, label: str) -> None:
    if not condition:
        raise AssertionError(f"CHECK FAILED: {label}")
    report.passed_checks.append(label)
    print(f"    ok  {label}")


def _step(title: str) -> None:
    print(f"\n=== {title} ===")


def run_scenario(verbose: bool = True) -> ScenarioReport:
    """Run the deterministic timeline and assert all task invariants."""
    report = ScenarioReport(
        driver=MemoryRackLibrary(f"memory-rack-sample-{uuid.uuid4().hex[:8]}"),
        ledger=AuditLedger(),
    )
    driver = report.driver
    ledger = report.ledger

    def log(message: str) -> None:
        if verbose:
            print(f"  {message}")

    # -- Step 0: real PyVISA session over the in-memory driver --------------
    _step("步骤 0 / Setup：内存驱动 + 真实 PyVISA ResourceManager 会话")
    duty = BatchRackDuty.open(driver, ledger=ledger)
    report.duty = duty
    instrument: BatchRackInstrument = duty.instrument
    old_session = duty.session_id
    log(f"driver={driver!r}")
    log(f"PyVISA resource={instrument!r} session={old_session}")
    _check(
        report,
        isinstance(instrument, BatchRackInstrument),
        "resource is a PyVISA BatchRackInstrument",
    )
    _check(report, instrument.session == old_session, "session handle established")

    # -- Step 1: A/B batch start commands traverse the PyVISA write channel -
    _step("步骤 1 / 两路作业 A、B：原仪表命令编号 + 驱动分配位")
    msg_a = instrument.start_batch_command(
        "A", "CMD-A-0001", bit=0, result_value=0x1201, batch_id="LIST-ALPHA"
    )
    msg_b = instrument.start_batch_command(
        "B", "CMD-B-0001", bit=1, result_value=0x5678, batch_id="LIST-BETA"
    )
    log(f"write -> {msg_a!r}")
    log(f"write -> {msg_b!r}")
    _check(
        report, msg_a.endswith("LIST-ALPHA"), "A start command issued over PyVISA write"
    )
    _check(
        report,
        driver.jobs["A"].command_no == "CMD-A-0001",
        "A correlated to original command CMD-A-0001",
    )
    _check(report, driver.jobs["B"].bit == 1, "B assigned driver bit position 1")

    watch_a = duty.watch("watch-A", "收件员-甲", {"批次清单-A": ["A"]})
    watch_b = duty.watch("watch-B", "收件员-乙", {"批次清单-B": ["B"]})
    report.watches["A"] = watch_a
    report.watches["B"] = watch_b
    log("收件员-甲 注册批次清单 [A]；收件员-乙 注册批次清单 [B]")

    # -- Step 2: first notification merges A/B bits (seq #1, word 0x03) -----
    _step("步骤 2 / 第一次状态通知：A/B 位合并（seq=1, 状态字 0x03）")
    record1 = driver.arrive(["A", "B"], session=duty.session_id)
    log(
        f"notification record: seq={record1.seq} word=0x{record1.status_word:02X} "
        f"correlations={[(c.bit, c.source_no, c.command_no) for c in record1.correlations]}"
    )
    _check(report, record1.seq == 1, "first notification has original sequence 1")
    _check(
        report,
        record1.status_word == 0x03,
        "merged register word is 0x03 (bits A=0,B=1)",
    )
    _check(report, driver.fsr == 0x03, "FSR holds the arrived group")

    # A plain read_stb peek is NOT a claim and must not clear the register.
    stb_word_1 = instrument.read_stb()
    log(f"read_stb() 普通看一眼 -> 0x{stb_word_1:02X}（非读清，不清位）")
    _check(report, driver.stb_peek_count == 1, "read_stb peek count == 1")
    _check(
        report, driver.fetch_count == 0, "a read_stb peek performs no register fetch"
    )
    _check(report, driver.fsr == 0x03, "read_stb leaves FSR bits untouched")

    event1 = duty.receive_event()
    report.events["seq1-AB"] = event1
    log(
        f"duty.receive_event() -> {event1}；底层 PyVISA event_type={event1.pyvisa_event.event_type}"
    )
    _check(report, event1.seq == 1, "received PyVISA event bound to seq 1")
    _check(
        report,
        event1.pyvisa_event.event_type == constants.EventType.service_request,
        "underlying object is a real PyVISA service_request Event",
    )

    # -- Step 3: A times out at the exact gate before result registration ---
    _step("步骤 3 / A 的等待在通知到达后、读清结果登记前超时")
    expired = watch_a.expire(
        "A-wait timeout: notification arrived but read-clear not registered"
    )
    log(f"watch-A state={watch_a.state.value} reason={watch_a.reason!r}")
    _check(
        report,
        expired and watch_a.state.value == "timed_out",
        "A wait deterministically timed out",
    )
    _check(report, watch_a.results == {}, "A has no delivered result at timeout point")
    _check(report, driver.fetch_count == 0, "timeout itself triggers no read-clear")

    # -- Step 4: the single read-clear; only still-waiting B is delivered ---
    _step("步骤 4 / 唯一实际读清（fetch #1）：回执只交给尚在等待的 B")
    claim1 = duty.claim_event(event1, claimant="duty-loop-AB")
    report.claims["CLM-1"] = claim1
    log(
        f"claim={claim1.claim_id} fetch_no={claim1.fetch_no} "
        f"outcomes={sorted(claim1.outcomes)} delivered={claim1.delivered_to}"
    )
    for source, result in claim1.outcomes.items():
        log(f"  receipt {result.report_line()}")
    _check(
        report,
        claim1.performed_fetch and claim1.fetch_no == 1,
        "epoch seq1 performs exactly fetch #1",
    )
    _check(
        report,
        driver.fetch_count == 1,
        "driver register fetch count == 1 after merged claim",
    )
    _check(report, driver.fsr == 0, "read-clear cleared the A/B bit group")
    _check(
        report,
        set(claim1.outcomes) == {"A", "B"},
        "read-clear decodes both merged jobs",
    )
    _check(
        report,
        claim1.outcomes["A"].status_word == 0x03
        and claim1.outcomes["A"].notification_seq == 1
        and claim1.outcomes["A"].command_no == "CMD-A-0001",
        "A receipt reports actual source A, command CMD-A-0001 and status word 0x03",
    )
    _check(
        report,
        claim1.delivered_to == {"watch-B": ["B"]},
        "fan-out delivers current result only to still-waiting B",
    )
    _check(
        report,
        watch_b.state.value == "delivered" and "B" in watch_b.results,
        "recipient B received its batch result",
    )
    _check(
        report,
        watch_b.results["B"].status_word == 0x03
        and watch_b.results["B"].command_no == "CMD-B-0001",
        "B result carries source B / CMD-B-0001 / status 0x03",
    )
    _check(
        report,
        watch_a.state.value == "timed_out" and watch_a.results == {},
        "timed-out A is not delivered now",
    )

    close1_count = duty.close_event(event1, cause="claim:CLM-001")
    log(f"event seq1 closed after claim -> close_count={close1_count}")
    _check(
        report,
        event1.close_count == 1,
        "seq1 event object closed once by the claim path",
    )

    # A re-claims its original batch from the cache: no new read-clear.
    stb_word_2 = instrument.read_stb()
    log(f"读清后 read_stb() -> 0x{stb_word_2:02X}（影子状态已随读清复位）")
    _check(report, driver.stb_peek_count == 2, "read_stb peek count == 2")
    a_reclaim = duty.claim_source("A", claimant="收件员-甲-重新领取原批")
    report.a_reclaim = a_reclaim
    log(f"A re-claim -> {a_reclaim.report_line()}")
    _check(report, a_reclaim.source_no == "A", "A re-claim returns source A")
    _check(
        report,
        a_reclaim.notification_seq == 1 and a_reclaim.claim_id == "CLM-001",
        "A re-claim is bound to the original seq/claim",
    )
    _check(
        report, a_reclaim.served_from_cache is True, "A re-claim is served from cache"
    )
    _check(
        report, driver.fetch_count == 1, "A re-claim performs no second register fetch"
    )

    # -- Step 5: C reuses A's bit; stale old event must not clear it --------
    _step("步骤 5 / 新批 C 复用旧 A 的位（seq=2, 0x01）；旧事件晚醒不得提前清 C")
    msg_c = instrument.start_batch_command(
        "C", "CMD-C-0002", bit=0, result_value=0x3301, batch_id="LIST-GAMMA"
    )
    log(f"write -> {msg_c!r}（bit 0 与旧 A 相同，但命令编号是新的）")
    watch_c = duty.watch("watch-C", "收件员-丙", {"批次清单-C": ["C"]})
    report.watches["C"] = watch_c

    record2 = driver.arrive(["C"], session=duty.session_id)
    log(
        f"notification record: seq={record2.seq} word=0x{record2.status_word:02X} "
        f"correlations={[(c.bit, c.source_no, c.command_no) for c in record2.correlations]}"
    )
    _check(
        report,
        record2.seq == 2,
        "C notification has its own original sequence 2 despite identical bit",
    )
    _check(
        report,
        record2.status_word == 0x01 and record2.correlations[0].bit == 0,
        "C register shows the same bit position as old A",
    )
    _check(
        report,
        record2.correlations[0].command_no == "CMD-C-0002",
        "same bit position correlates to the NEW command CMD-C-0002",
    )

    stb_word_3 = instrument.read_stb()
    log(f"C 到达后 read_stb() -> 0x{stb_word_3:02X}（仍为非破坏看一眼）")
    _check(report, driver.stb_peek_count == 3, "read_stb peek count == 3")
    _check(report, driver.fsr == 0x01, "C bit is pending in FSR before its claim")

    event2 = duty.receive_event()
    report.events["seq2-C"] = event2
    log(f"duty.receive_event() -> {event2}（C 的新事件对象，尚未读清）")

    # The late listener still holds the OLD seq-1 event object and wakes now.
    stale_claim = duty.claim_event(event1, claimant="legacy-monitor-holding-seq1")
    report.claims["stale-seq1"] = stale_claim
    log(
        f"晚醒监听者经旧事件 seq={event1.seq} 领取 -> cached_replay={stale_claim.cached_replay} "
        f"performed_fetch={stale_claim.performed_fetch} sources={sorted(stale_claim.outcomes)}"
    )
    _check(
        report,
        stale_claim.cached_replay and stale_claim.performed_fetch is False,
        "stale old-event claim is a cache replay with no fetch",
    )
    _check(
        report,
        driver.fetch_count == 1,
        "stale claim adds no register fetch (C not touched)",
    )
    _check(report, driver.fsr == 0x01, "late waker leaves C's bit 0x01 in the register")
    _check(
        report,
        set(stale_claim.outcomes) == {"A", "B"}
        and all(
            r.status_word == 0x03 and r.notification_seq == 1
            for r in stale_claim.outcomes.values()
        ),
        "stale claim only returns epoch-1 A/B receipts (status 0x03), never C's 0x01",
    )
    stale_close = duty.close_event(event1, cause="legacy-stale-listener-wake")
    log(f"旧事件对象被晚醒者关闭 -> 累计 close_count={stale_close}")
    _check(
        report,
        event1.close_count == 2,
        "old event object close count == 2 (claim path + late listener)",
    )
    _check(
        report,
        driver.contexts[event1.context_id].closed
        and driver.context_close_log[0]["seq"] == 1,
        "underlying seq-1 VISA context closed exactly once by the first close",
    )

    # C's proper new-number claim now performs fetch #2.
    claim2 = duty.claim_event(event2, claimant="duty-loop-C")
    report.claims["CLM-2"] = claim2
    log(f"C 正式领取 -> {claim2.claim_id} fetch_no={claim2.fetch_no}")
    log(f"  receipt {claim2.outcomes['C'].report_line()}")
    _check(
        report,
        claim2.performed_fetch and claim2.fetch_no == 2,
        "C claim performs fetch #2",
    )
    _check(report, driver.fetch_count == 2, "driver register fetch count == 2")
    _check(report, driver.fsr == 0, "C read-clear clears the register")
    result_c = claim2.outcomes["C"]
    _check(
        report,
        result_c.source_no == "C"
        and result_c.command_no == "CMD-C-0002"
        and result_c.notification_seq == 2
        and result_c.claim_id == "CLM-002"
        and result_c.status_word == 0x01,
        "C receipt belongs only to the actual new number seq=2 / CMD-C-0002 / CLM-002 / status 0x01",
    )
    _check(
        report,
        watch_c.state.value == "delivered" and watch_c.results["C"] is result_c,
        "C recipient receives the C receipt",
    )
    duty.close_event(event2, cause="claim:CLM-002")
    _check(report, event2.close_count == 1, "seq2 event object closed once")

    # -- Step 6: D gets the PyVISA event, then disconnect before FSR request -
    _step("步骤 6 / 作业 D 已领到 PyVISA 事件，发状态寄存器请求前连接断开")
    msg_d = instrument.start_batch_command(
        "D", "CMD-D-0003", bit=2, result_value=0x4402, batch_id="LIST-DELTA"
    )
    log(f"write -> {msg_d!r}")
    watch_d = duty.watch("watch-D", "收件员-丁", {"批次清单-D": ["D"]})
    report.watches["D"] = watch_d
    record3 = driver.arrive(["D"], session=duty.session_id)
    event_d = duty.receive_event()
    report.events["seq3-D"] = event_d
    log(
        f"D notification seq={record3.seq} word=0x{record3.status_word:02X}；收到事件 {event_d}"
    )
    _check(
        report,
        event_d.seq == 3 and event_d.pyvisa_event._context is not None,
        "D has acquired the real PyVISA event context",
    )
    _check(
        report, driver.fetch_count == 2, "no FSR request sent yet: fetch count still 2"
    )

    dropped_session = duty.drop_connection(reason="模拟仪表架连接断开")
    report.disconnected_session = dropped_session
    log(
        f"driver.drop_session(session={dropped_session}) -> session alive={driver.sessions[dropped_session].alive}"
    )
    _check(
        report,
        driver.sessions[dropped_session].alive is False,
        "session marked disconnected",
    )

    try:
        duty.claim_event(event_d, claimant="duty-loop-D")
    except BatchDisconnected as exc:
        report.disconnect_error = exc
        log(
            f"claim aborted -> BatchDisconnected: {exc.claim_id} on session {exc.session}"
        )
    _check(
        report,
        report.disconnect_error is not None,
        "claim raises BatchDisconnected after link loss",
    )
    _check(
        report,
        driver.fetch_count == 2,
        "failed disconnect claim performs no register fetch",
    )
    _check(
        report,
        driver.fsr == 0x04,
        "D's bit 0x04 remains in the device register after disconnect",
    )
    _check(
        report,
        watch_d.state.value == "waiting",
        "D watch remains unresolved (no false delivery)",
    )
    watch_d.cancel(
        "session disconnected before FSR request; handed to reopen reconciliation"
    )
    d_close = duty.close_event(event_d, cause=f"disconnect:session-{dropped_session}")
    _check(
        report,
        event_d.close_count == 1 and d_close == 1,
        "D event ended/closed with disconnect attribution",
    )

    # -- Step 7: reopen a new session; reconcile old device receipts --------
    _step("步骤 7 / 重开值守：区分仍可查旧设备回执 与 开启新会话；D 判待核")
    reopen = duty.reopen()
    report.reopen = reopen
    log(f"reopen -> old_session={reopen.old_session} new_session={reopen.new_session}")
    _check(
        report,
        reopen.new_session != reopen.old_session,
        "reopen opens a brand-new VISA session handle",
    )
    _check(
        report, duty.session_id == reopen.new_session, "duty bound to the new session"
    )
    _check(
        report, reopen.old_session not in driver.sessions, "old session closed/removed"
    )
    _check(
        report, driver.sessions[reopen.new_session].alive is True, "new session is live"
    )

    reconciliation = duty.reconcile(["A", "B", "C", "D"])
    report.reconciliation = reconciliation
    log(
        f"device receipt queries={reconciliation.receipt_query_count} "
        f"journal receipts={reconciliation.device_receipt_count}"
    )
    for adopted_item in reconciliation.adopted:
        log(
            f"  旧设备回执可查: {adopted_item.source_no} "
            f"status=0x{adopted_item.status_word:02X} "
            f"seq={adopted_item.notification_seq} claim={adopted_item.claim_id}"
        )
    for pending_item in reconciliation.pending:
        log(f"  {pending_item.report_line()}")
    _check(
        report,
        [i.source_no for i in reconciliation.adopted] == ["A", "B", "C"],
        "A/B/C old receipts still queryable on the device",
    )
    _check(
        report,
        reconciliation.receipt_query_count == 1,
        "reconciliation issues exactly one non-clearing receipt query",
    )
    _check(
        report,
        len(reconciliation.pending) == 1 and reconciliation.pending[0].source_no == "D",
        "only D has no old receipt -> pending verification",
    )
    pending_d = reconciliation.pending[0]
    _check(
        report,
        pending_d.status_word == 0x04
        and pending_d.notification_seq == 3
        and pending_d.command_no == "CMD-D-0003"
        and pending_d.new_session == reopen.new_session,
        "D 待核 carries actual source D, command, last status word 0x04 and seq 3 on the new session",
    )

    # -- Step 8: legacy raw listener still waits on the original event ------
    _step("步骤 8 / 旧监听程序：只用原生 wait_on_event 等原事件，不领取、不读清")
    msg_l = duty.instrument.start_batch_command(
        "L", "CMD-L-0004", bit=3, result_value=0x9901, batch_id="LIST-LEGACY"
    )
    log(f"write -> {msg_l!r}（新会话 {duty.session_id}）")
    driver.arrive(["L"], session=duty.session_id)
    legacy = LegacyRawListener(duty.instrument)
    legacy_response = legacy.wait_original_event(timeout_ms=5000)
    report.legacy_response = legacy_response
    report.legacy_context_id = legacy_response.event._context
    legacy_record = driver.contexts[report.legacy_context_id].record
    log(
        f"legacy raw WaitResponse timed_out={legacy_response.timed_out} "
        f"event_type={legacy_response.event.event_type} seq={legacy_record.seq}"
    )
    _check(
        report,
        legacy_response.timed_out is False,
        "legacy listener receives the original PyVISA event",
    )
    _check(
        report,
        legacy_record.seq == 4 and legacy_record.correlations[0].source_no == "L",
        "legacy event is seq #4 for job L",
    )
    LegacyRawListener.close_response(legacy_response)
    _check(
        report,
        driver.fetch_count == 2,
        "legacy wait performs no read-clear (fetch count stays 2)",
    )
    _check(report, driver.stb_peek_count == 3, "legacy path adds no read_stb peek")
    _check(
        report,
        driver.context_close_count == 4,
        "event context close count == 4 (seq1/2/3/4)",
    )
    _check(
        report,
        [entry["seq"] for entry in driver.context_close_log] == [1, 2, 3, 4],
        "closed event contexts are exactly notifications seq 1..4 in order",
    )

    # -- Final caller report + counter ledger -------------------------------
    report.caller_report = duty.caller_report()
    report.counters = {
        "register_fetch_count": driver.fetch_count,
        "stb_peek_count": driver.stb_peek_count,
        "receipt_query_count": driver.receipt_query_count,
        "receipt_journal_count": len(driver.receipt_journal),
        "event_context_close_count": driver.context_close_count,
        "notification_count": len(driver.notification_log),
        "fetch_log_count": len(driver.fetch_log),
        "ev1_close_calls": event1.close_count,
        "ev2_close_calls": event2.close_count,
        "evD_close_calls": event_d.close_count,
    }

    # Attribution checks over the audit ledger.
    read_clear_entries = ledger.of_kind(LedgerKind.READ_CLEAR)
    rc_causes = [e.cause for e in read_clear_entries]
    _check(
        report,
        rc_causes == ["claim:CLM-001", "claim:CLM-002"],
        f"each external read-clear attributed to its claim: {rc_causes}",
    )
    _check(
        report,
        [e.detail.get("fetch_no") for e in read_clear_entries] == [1, 2],
        "read-clear fetch numbers are 1 then 2",
    )
    end_causes = [e.cause for e in ledger.of_kind("event_end")]
    for expected in [
        "claim:CLM-001",
        "legacy-stale-listener-wake",
        "claim:CLM-002",
        f"disconnect:session-{dropped_session}",
    ]:
        _check(
            report, expected in end_causes, f"event ending traced to cause {expected!r}"
        )
    failed = ledger.of_kind("read_clear_failed")
    _check(
        report,
        len(failed) == 1 and failed[0].cause == "claim:CLM-003",
        "failed D read-clear attributed to claim CLM-003",
    )
    stale_hits = [
        e
        for e in ledger.of_kind("claim_cache_hit")
        if e.cause == "claim:legacy-monitor-holding-seq1"
    ]
    _check(
        report,
        len(stale_hits) == 1 and stale_hits[0].detail["replay_claim"] == "CLM-001",
        "stale claim audit replays CLM-001",
    )
    reclaim_hits = [
        e
        for e in ledger.of_kind("claim_cache_hit")
        if e.cause == "claim-source:收件员-甲-重新领取原批"
    ]
    _check(
        report,
        len(reclaim_hits) == 1 and reclaim_hits[0].detail["source"] == "A",
        "A source re-claim audited as cache hit",
    )
    _check(
        report,
        len(driver.fetch_log) == 2,
        "driver external fetch log contains only the two successful read-clears",
    )

    if verbose:
        _print_final_report(report)
    return report


def _print_final_report(report: ScenarioReport) -> None:
    print("\n=== 调用方实际作业来源号 / 状态字报告 ===")
    for item in report.caller_report["results"]:
        print(
            f"  RESULT source={item['source_no']:<2} command={item['command_no']:<12} "
            f"status={item['status_word']} seq={item['notification_seq']} "
            f"claim={item['claim_id']} fetch={item['fetch_no']} cached={item['served_from_cache']}"
        )
    for item in report.caller_report["pending_verification"]:
        print(
            f"  待核   source={item['source_no']:<2} command={item['command_no']:<12} "
            f"last_status={item['status_word']} seq={item['notification_seq']} "
            f"new_session={item['new_session']} reason={item['reason']}"
        )

    print("\n=== 计数器直接核对（expected -> actual） ===")
    expected = {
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
    for name, want in expected.items():
        got = report.counters[name]
        mark = "OK " if got == want else "BAD"
        print(f"  [{mark}] {name:<28} expected={want:<3} actual={got}")

    print("\n=== 审计轨迹（每次外部读清 / 事件结束的归因） ===")
    print(report.ledger.render())

    print(f"\n=== 检查通过 {len(report.passed_checks)} 项 ===")


def main() -> int:
    try:
        report = run_scenario(verbose=True)
    except AssertionError as exc:
        print(f"\nSAMPLE FAILED: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"\nSAMPLE ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise
    print("\nBATCH RACK SAMPLE: ALL CHECKS PASSED")
    print(
        f"counters: fetches={report.counters['register_fetch_count']} "
        f"stb_peeks={report.counters['stb_peek_count']} "
        f"receipt_queries={report.counters['receipt_query_count']} "
        f"event_context_closes={report.counters['event_context_close_count']} "
        f"ev1_close_calls={report.counters['ev1_close_calls']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
