from __future__ import print_function

import os
import sys

sys.path.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))

from pyfixmsg.fixmessage import FixMessage
from pyfixmsg.orderjournal import (
    CONFLICT_GAP_FILL_OVERLAP, CONFLICT_TERMINAL_STATE, OrderJournal,
    STATUS_CANCELED, STATUS_FILLED, STATUS_NEW, STATUS_PARTIALLY_FILLED,
    STATUS_PENDING,
)


def new_order(seqnum, cl_ord_id, extra=None):
    tags = {35: 'D', 34: seqnum, 11: cl_ord_id, 52: '20261210-09:30:00'}
    tags.update(extra or {})
    return FixMessage(tags)


def exec_report(seqnum, cl_ord_id, exec_id, exec_type, extra=None):
    tags = {35: '8', 34: seqnum, 11: cl_ord_id, 17: exec_id,
            150: exec_type, 52: '20261210-09:30:01'}
    tags.update(extra or {})
    return FixMessage(tags)


def gap_fill(seqnum, new_seq_no):
    return FixMessage({35: '4', 34: seqnum, 123: 'Y', 36: new_seq_no,
                       52: '20261210-09:30:02'})


def test_two_generations_independently_queryable():
    journal = OrderJournal()
    day_one = journal.open_session(sender='FIRM', target='EXCH',
                                   start_seqnum=1)
    journal.append(day_one, new_order(1, 'OLD-1'))

    # end of day: formal session reopens from a smaller sequence number
    day_two = journal.open_session(sender='FIRM', target='EXCH',
                                   start_seqnum=1)
    assert day_two.generation == 2
    assert day_two.start_seqnum == 1

    # new generation uses sequence number 2 for its own new order
    new_order_receipt = journal.append(day_two, new_order(1, 'NEW-1'))
    journal.append(day_two, new_order(2, 'NEW-2'))

    # the old generation's sequence number 2 partial fill arrives late
    late_fill = journal.append(
        day_one, exec_report(2, 'OLD-1', 'E-OLD-2', '1',
                             {32: 50, 31: '10.5', 14: 50}))

    # neither is treated as a retransmission of the other
    assert late_fill.applied
    assert late_fill.duplicate_of is None
    assert new_order_receipt.applied

    old_order = journal.order(day_one, 'OLD-1')
    assert old_order.status == STATUS_PARTIALLY_FILLED
    # the late fill's provenance is the old generation's real order chain
    assert old_order.session == day_one
    assert old_order.events[-1].receipt_id == late_fill.receipt_id
    assert old_order.events[-1].exec_id == 'E-OLD-2'

    assert journal.order(day_two, 'NEW-2').status == STATUS_NEW
    # generations do not leak into each other
    assert journal.order(day_one, 'NEW-2') is None
    assert journal.order(day_two, 'OLD-1') is None


def test_approved_retransmission_applied_once():
    journal = OrderJournal()
    session = journal.open_session(sender='FIRM', target='EXCH')
    journal.append(session, new_order(1, 'A'))
    first = journal.append(session, exec_report(2, 'A', 'E-1', '1',
                                                {32: 10, 14: 10}))
    resend = journal.append(session, exec_report(2, 'A', 'E-1', '1',
                                                 {43: 'Y',
                                                    122: '20261210-09:30:01',
                                                    32: 10, 14: 10}))

    # multiple physical arrivals are kept
    assert len(journal.receipts(session)) == 3
    assert resend.poss_dup
    assert resend.orig_sending_time == '20261210-09:30:01'
    # but the business event is applied only once
    assert not resend.applied
    assert resend.duplicate_of == first.receipt_id
    order = journal.order(session, 'A')
    assert len(order.events) == 2  # new order + one fill
    assert order.status == STATUS_PARTIALLY_FILLED


def test_same_seqnum_different_event_not_deduped():
    journal = OrderJournal()
    session = journal.open_session(sender='FIRM', target='EXCH')
    journal.append(session, new_order(1, 'A'))
    first = journal.append(session, exec_report(2, 'A', 'E-1', '1',
                                                {32: 10, 14: 10}))
    second = journal.append(session, exec_report(2, 'A', 'E-2', '1',
                                                 {32: 5, 14: 15}))
    # genuinely different events are never eliminated by same seqnum
    assert first.applied and second.applied
    order = journal.order(session, 'A')
    assert [event.exec_id for event in order.events[-2:]] == ['E-1', 'E-2']


def test_order_chain_events_and_states_by_original_reference():
    journal = OrderJournal()
    session = journal.open_session(sender='FIRM', target='EXCH')
    journal.append(session, new_order(1, 'C1'))
    journal.append(session, exec_report(2, 'C1', 'E-1', '1',
                                        {32: 40, 14: 40}))
    journal.append(session, exec_report(3, 'C1', 'E-2', '2',
                                        {32: 60, 14: 100}))
    # cancel ack for a second order, chained by OrigClOrdID(41)
    journal.append(session, new_order(4, 'K1'))
    journal.append(session, exec_report(5, 'K2', 'E-3', '4',
                                        {41: 'K1'}))

    filled = journal.order(session, 'C1')
    assert [event.status for event in filled.events] == [
        STATUS_NEW, STATUS_PARTIALLY_FILLED, STATUS_FILLED]
    assert filled.status == STATUS_FILLED

    canceled = journal.order(session, 'K1')
    # the cancel ack is reachable through the order's original reference
    assert canceled is journal.order(session, 'K2')
    assert canceled.status == STATUS_CANCELED
    assert canceled.cl_ord_ids == ['K1', 'K2']
    assert canceled.events[-1].orig_cl_ord_id == 'K1'


def test_gaps_delivered_separately():
    journal = OrderJournal()
    session = journal.open_session(sender='FIRM', target='EXCH',
                                   start_seqnum=1)
    journal.append(session, new_order(1, 'A'))
    journal.append(session, new_order(2, 'B'))
    # actual gap fill attests [3, 5) only
    journal.append(session, gap_fill(3, 5))
    journal.append(session, new_order(5, 'C'))
    journal.append(session, new_order(6, 'D'))
    # sequence number 7 is simply missing, nothing confirms it
    journal.append(session, new_order(8, 'E'))

    report = journal.gaps(session)
    assert report.confirmed == [(3, 5)]
    assert report.unconfirmed == [(7, 8)]


def test_late_message_in_confirmed_gap_flags_evidence_conflict():
    journal = OrderJournal()
    session = journal.open_session(sender='FIRM', target='EXCH')
    journal.append(session, new_order(1, 'A'))
    journal.append(session, gap_fill(2, 5))
    journal.append(session, new_order(5, 'B'))

    # a late fill lands inside the confirmed gap-fill range
    late = journal.append(session, exec_report(3, 'A', 'E-LATE', '1',
                                               {32: 10, 14: 10}))
    assert late.evidence_conflict
    conflicts = journal.conflicts(session)
    assert len(conflicts) == 1
    assert conflicts[0].kind == CONFLICT_GAP_FILL_OVERLAP
    assert conflicts[0].receipt_ids == (late.receipt_id,)
    # the event is still recorded against the real order chain
    assert journal.order(session, 'A').status == STATUS_PARTIALLY_FILLED


def test_gap_fill_contradicting_archived_message_flags_conflict():
    journal = OrderJournal()
    session = journal.open_session(sender='FIRM', target='EXCH')
    journal.append(session, new_order(1, 'A'))
    early = journal.append(session, exec_report(3, 'A', 'E-1', '1',
                                                {32: 10, 14: 10}))
    journal.append(session, gap_fill(2, 5))
    assert early.evidence_conflict
    conflicts = journal.conflicts(session)
    assert [record.kind for record in conflicts] == [CONFLICT_GAP_FILL_OVERLAP]
    assert early.receipt_id in conflicts[0].receipt_ids


def test_conflicting_terminal_states_pending_with_own_evidence():
    journal = OrderJournal()
    session = journal.open_session(sender='FIRM', target='EXCH')
    journal.append(session, new_order(1, 'A'))
    filled = journal.append(session, exec_report(2, 'A', 'E-1', '2',
                                                 {32: 100, 14: 100}))
    canceled = journal.append(session, exec_report(3, 'A', 'E-2', '4'))

    order = journal.order(session, 'A')
    assert order.status == STATUS_PENDING
    # each conflicting final state keeps its own evidence
    assert [event.receipt_id for event in order.terminal_events] == [
        filled.receipt_id, canceled.receipt_id]
    assert [event.status for event in order.terminal_events] == [
        STATUS_FILLED, STATUS_CANCELED]
    conflicts = journal.conflicts(session)
    assert [record.kind for record in conflicts] == [CONFLICT_TERMINAL_STATE]
    assert set(conflicts[0].receipt_ids) == {filled.receipt_id,
                                             canceled.receipt_id}


def test_late_signon_and_duplicate_append_keep_old_receipts():
    journal = OrderJournal()
    day_one = journal.open_session(sender='FIRM', target='EXCH')
    journal.append(day_one, new_order(1, 'A'))
    original = journal.append(day_one, exec_report(2, 'A', 'E-1', '2',
                                                   {32: 100, 14: 100}))

    # late sign-on: the formal session reopens as a new generation
    day_two = journal.open_session(sender='FIRM', target='EXCH')
    # duplicate append to the old generation afterwards
    duplicate = journal.append(day_one, exec_report(2, 'A', 'E-1', '2',
                                                    {43: 'Y',
                                                       32: 100, 14: 100}))

    # existing receipts keep their origin
    assert original.session == day_one
    assert duplicate.session == day_one
    assert not duplicate.applied
    assert duplicate.duplicate_of == original.receipt_id
    # the old generation stays readable and unchanged in substance
    order = journal.order(day_one, 'A')
    assert order.status == STATUS_FILLED
    assert len(order.events) == 2
    assert len(journal.receipts(day_one)) == 3
    assert journal.receipts(day_two) == []


def test_session_lookup_by_comp_ids():
    journal = OrderJournal()
    first = journal.open_session(sender='FIRM', target='EXCH')
    second = journal.open_session(sender='FIRM', target='EXCH')
    assert journal.session('FIRM', 'EXCH') == second
    assert journal.session('FIRM', 'EXCH', generation=1) == first
    assert journal.session('FIRM', 'EXCH', generation=3) is None
    assert journal.session('NOPE', 'EXCH') is None
    assert journal.sessions == [first, second]
