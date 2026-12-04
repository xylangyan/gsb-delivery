import pytest

import msgspec
from examples.page_custody.page_custody import (
    BorrowedRaw,
    CollectorEntry,
    PageCustodian,
    PageReuseBlocked,
    Span,
    merge_spans,
    union_length,
)

# Page layout used across the scenario tests:
#   [0, 6)  = b"[1,22]"  the selected JSON fragment, whole subtree span
#   [3, 5)  = b"22"      the inner numeric value inside that subtree
#   [10,12) = b"22"      a disjoint field that happens to hold the same value
OUTER = Span(0, 6)
INNER = Span(3, 5)
OTHER = Span(10, 12)


def build_page() -> bytearray:
    page = bytearray(16)
    page[0:6] = b"[1,22]"
    page[10:12] = b"22"
    return page


# --------------------------------------------------------------------- spans


def test_merge_spans_nests_inner_inside_outer():
    assert merge_spans([INNER, OUTER]) == [OUTER]
    assert union_length([OUTER, INNER]) == 6


def test_merge_spans_keeps_disjoint_fields_separate():
    merged = merge_spans([OUTER, INNER, OTHER])
    assert merged == [OUTER, OTHER]
    assert union_length([OUTER, INNER, OTHER]) == 8


def test_merge_spans_touching_spans_join():
    assert merge_spans([Span(0, 3), Span(3, 5)]) == [Span(0, 5)]


def test_invalid_spans_are_rejected():
    with pytest.raises(ValueError):
        Span(-1, 2)
    with pytest.raises(ValueError):
        Span(3, 2)


# ------------------------------------------------------------- raw borrowing


def test_borrow_is_a_live_view_of_the_page():
    custodian = PageCustodian(build_page(), generation=0)
    custodian.issue(1, OUTER)
    borrowed = custodian.borrow(1)
    assert isinstance(borrowed, BorrowedRaw)
    assert bytes(borrowed.raw) == b"[1,22]"

    # A plain msgspec.Raw over the bytearray tracks page mutations: the
    # custodian must anchor via bytes() when bytes have to outlive the page.
    custodian.page[3] = ord("7")
    assert bytes(borrowed.raw) == b"[1,72]"

    custodian.return_borrow(1)
    assert custodian.outstanding_borrows() == ()


def test_borrow_cannot_be_taken_twice_or_after_confirmation():
    custodian = PageCustodian(build_page(), generation=0)
    custodian.issue(1, OUTER)
    custodian.borrow(1)
    with pytest.raises(ValueError):
        custodian.borrow(1)
    custodian.return_borrow(1)
    custodian.confirm(1, 0)
    with pytest.raises(ValueError):
        custodian.borrow(1)


def test_outstanding_borrow_blocks_handover():
    custodian = PageCustodian(build_page(), generation=0, copy_budget=64)
    custodian.issue(1, OUTER)
    custodian.borrow(1)
    with pytest.raises(RuntimeError):
        custodian.handover()


# --------------------------------------------------------- custody lower bound


def test_custody_plan_counts_merged_span_once():
    custodian = PageCustodian(build_page(), generation=0, copy_budget=6)
    custodian.issue(1, OUTER)
    custodian.issue(2, INNER)

    plan = custodian.custody_plan()
    assert plan.spans == (OUTER,)
    assert plan.copy_bytes == 6
    assert plan.fits
    assert plan.blocked == ()


def test_custody_plan_accepts_explicit_spans_and_raw_bytes():
    custodian = PageCustodian(build_page(), generation=0, copy_budget=4)
    plan = custodian.custody_plan(spans=[OUTER, INNER], raw_bytes=4)
    assert plan.spans == (OUTER,)
    assert plan.copy_bytes == 4
    assert plan.fits


def test_custody_plan_over_budget_reports_spans_and_blocking_requests():
    custodian = PageCustodian(build_page(), generation=0, copy_budget=6)
    custodian.issue(1, OUTER)
    custodian.issue(2, INNER)
    custodian.issue(3, OTHER)

    plan = custodian.custody_plan()
    assert plan.spans == (OUTER, OTHER)
    assert plan.copy_bytes == 8
    assert not plan.fits
    assert [ticket.ticket_no for ticket in plan.blocked] == [1, 2, 3]
    assert all(isinstance(ticket.span, Span) for ticket in plan.blocked)


def test_disjoint_sibling_with_same_value_is_not_the_inner_span():
    custodian = PageCustodian(build_page(), generation=0, copy_budget=6)
    custodian.issue(1, OUTER)
    custodian.issue(2, INNER)
    custodian.issue(3, OTHER)

    # Confirming the outer request leaves the inner 2 bytes plus the disjoint
    # sibling's 2 bytes: two distinct spans, never merged by equal values.
    assert custodian.confirm(1, 0) is not None
    plan = custodian.custody_plan()
    assert plan.spans == (INNER, OTHER)
    assert plan.copy_bytes == 4
    assert [ticket.ticket_no for ticket in plan.blocked] == []


# ------------------------------------------------------------------ handover


def test_handover_retains_only_the_six_byte_subtree():
    custodian = PageCustodian(build_page(), generation=0, copy_budget=6)
    custodian.issue(1, OUTER)
    custodian.issue(2, INNER)
    # Both requests are also briefly borrowed, then returned before handover.
    for ticket_no in (1, 2):
        custodian.borrow(ticket_no)
        custodian.return_borrow(ticket_no)

    handover = custodian.handover()
    assert handover.plan.copy_bytes == 6
    # Exactly one immutable range is kept; the inner value adds no copy.
    assert list(handover.anchors) == [OUTER]
    assert sum(len(raw) for raw in handover.anchors.values()) == 6

    # The inner ticket is sliced out of the retained subtree at its offsets.
    assert bytes(custodian.reopen(1)) == b"[1,22]"
    assert bytes(custodian.reopen(2)) == b"22"


def test_handover_blocked_keeps_the_page_owned_by_the_old_generation():
    custodian = PageCustodian(build_page(), generation=0, copy_budget=6)
    for ticket_no, span in ((1, OUTER), (2, INNER), (3, OTHER)):
        custodian.issue(ticket_no, span)
        custodian.borrow(ticket_no)
        custodian.return_borrow(ticket_no)

    with pytest.raises(PageReuseBlocked) as exc_info:
        custodian.handover()
    assert exc_info.value.plan.copy_bytes == 8
    # The page was not handed over, so the generation still accepts business.
    assert not custodian._reused
    with pytest.raises(RuntimeError):
        custodian.reuse(custodian.page, 1)


def test_page_rewrite_after_handover_preserves_pending_ticket():
    custodian = PageCustodian(build_page(), generation=0, copy_budget=6)
    custodian.issue(1, OUTER)
    custodian.issue(2, INNER)
    custodian.confirm(1, 0)

    handover = custodian.handover()
    # Only the two inner bytes remain as material that must be saved.
    assert handover.plan.copy_bytes == 2

    # Rewrite the 22 in the live page into 77, then roll to a new generation.
    custodian.page[3:5] = b"77"
    next_gen = custodian.reuse(custodian.page, 1)

    assert bytes(next_gen.reopen(2, generation=0)) == b"22"
    assert msgspec.json.decode(next_gen.reopen(2, generation=0)) == 22

    next_gen.issue(9, INNER)
    fresh = next_gen.borrow(9)
    assert bytes(fresh.raw) == b"77"
    assert msgspec.json.decode(fresh.raw) == 77
    next_gen.return_borrow(9)


def test_old_generation_tickets_reopen_at_original_offsets_after_reuse():
    page = build_page()
    custodian = PageCustodian(page, generation=0, copy_budget=8)
    custodian.issue(1, OUTER)
    custodian.issue(3, OTHER)
    custodian.handover()

    successor = custodian.reuse(page, 1)
    page[:] = b"\x00" * len(page)

    assert bytes(successor.reopen(1, generation=0)) == b"[1,22]"
    assert bytes(successor.reopen(3, generation=0)) == b"22"
    with pytest.raises(KeyError):
        successor.reopen(4, generation=0)


# ------------------------------------------------- generation scoped confirms


def test_early_confirmation_only_releases_its_own_request():
    custodian = PageCustodian(build_page(), generation=0)
    custodian.issue(1, OUTER)

    # An ack for a ticket that was never registered releases nothing.
    assert custodian.confirm(99, 0) is None
    assert [ticket.ticket_no for ticket in custodian.open_tickets()] == [1]

    assert custodian.confirm(1, 0) is not None
    assert custodian.open_tickets() == ()
    # A second, late ack for the same ticket has nothing left to release.
    assert custodian.confirm(1, 0) is None


def test_stale_confirmation_cannot_release_reused_ticket_number():
    page = build_page()
    custodian = PageCustodian(page, generation=0, copy_budget=64)
    custodian.issue(5, OUTER)
    custodian.confirm(5, generation=0)
    custodian.handover()
    successor = custodian.reuse(page, 1)

    # Ticket number 5 is reused by a brand-new request on generation 1.
    successor.issue(5, INNER)
    # The late, duplicate ack of the closed generation-0 request releases
    # nothing...
    assert successor.confirm(5, generation=0) is None
    # ...and must not end the new generation-1 request sharing the number.
    open_tickets = successor.open_tickets()
    assert len(open_tickets) == 1
    assert open_tickets[0].ticket_no == 5
    assert open_tickets[0].generation == 1

    assert successor.confirm(5, generation=1) is not None
    assert successor.open_tickets() == ()


def test_all_three_actions_are_journaled_on_the_original_generation():
    custodian = PageCustodian(build_page(), generation=7, copy_budget=64)
    ticket = custodian.issue(4, OUTER)
    assert ticket.generation == 7
    handover = custodian.handover()
    assert handover.generation == 7
    successor = custodian.reuse(custodian.page, 8)
    assert successor.generation == 8
    # The old ledger entry remains attributable to generation 7.
    assert bytes(successor.reopen(4, generation=7)) == b"[1,22]"

    # A request confirmed before handover is released, so it has no anchor.
    custodian2 = PageCustodian(build_page(), generation=7, copy_budget=64)
    custodian2.issue(6, OUTER)
    custodian2.confirm(6, 7)
    custodian2.handover()
    successor2 = custodian2.reuse(custodian2.page, 8)
    with pytest.raises(KeyError):
        successor2.reopen(6, generation=7)


# ----------------------------------------------------------- collector entry


class Packet(msgspec.Struct):
    fragment: msgspec.Raw
    other: int


def test_collector_entry_decode_and_raw_roundtrip():
    message = b'{"fragment":[1,22],"other":22}'
    entry = CollectorEntry(page_size=64)
    custodian = entry.load(message)
    packet = entry.decode(type=Packet)

    # Native Raw read, re-encode and one-shot decode agree.
    assert bytes(packet.fragment) == b"[1,22]"
    assert msgspec.json.encode(packet) == message
    assert msgspec.json.decode(message, type=Packet).other == 22

    custodian.issue(1, Span(12, 18))
    assert bytes(custodian.borrow(1).raw) == b"[1,22]"
    custodian.return_borrow(1)


def test_collector_entry_pins_tickets_across_generations():
    entry = CollectorEntry(page_size=16, copy_budget=6)
    custodian = entry.load(b"[1,22]")
    custodian.issue(1, OUTER)
    custodian.issue(2, INNER)
    entry.handover()

    successor = entry.next_generation()
    assert bytes(successor.reopen(1, generation=0)) == b"[1,22]"
    assert bytes(successor.reopen(2, generation=0)) == b"22"


def test_plain_oneshot_decode_without_custodian_is_unchanged():
    message = b'{"a":[1,22],"b":22}'
    decoded = msgspec.json.decode(message)
    assert decoded == {"a": [1, 22], "b": 22}
    assert msgspec.json.encode(decoded) == message


def test_collector_load_chains_ledgers_across_generations():
    entry = CollectorEntry(page_size=16, copy_budget=8)
    first = entry.load(b"[1,22]")
    first.issue(1, OUTER)
    # The second load performs the handover and rollover automatically.
    second = entry.load(b"[3,44]")

    assert second.generation == 1
    assert bytes(second.reopen(1, generation=0)) == b"[1,22]"


def test_collector_load_blocks_when_budget_is_exceeded():
    entry = CollectorEntry(page_size=16, copy_budget=6)
    custodian = entry.load(b"[1,22]")
    custodian.issue(1, OUTER)
    custodian.issue(2, INNER)
    custodian.issue(3, OTHER)

    with pytest.raises(PageReuseBlocked):
        entry.load(b"[3,44]")
    # The page was not overwritten, so the original message is still live.
    assert bytes(custodian.borrow(1).raw) == b"[1,22]"


# ------------------------------------------------------------------- anchors


def test_anchor_takes_an_independent_immutable_copy():
    custodian = PageCustodian(build_page(), generation=0)
    custodian.issue(1, OUTER)
    anchored = custodian.anchor(1)

    custodian.page[0:6] = b"[9,99]"
    # The anchored Raw keeps the original bytes despite the page rewrite.
    assert bytes(anchored) == b"[1,22]"
    assert bytes(custodian.reopen(1)) == b"[1,22]"


def test_reopen_on_live_page_reads_without_copying():
    custodian = PageCustodian(build_page(), generation=0)
    custodian.issue(1, INNER)
    assert bytes(custodian.reopen(1)) == b"22"
    # Nothing was anchored while the page stayed live.
    assert custodian._anchors == {}


def test_duplicate_issue_and_post_handover_issue_are_rejected():
    custodian = PageCustodian(build_page(), generation=0, copy_budget=64)
    custodian.issue(1, OUTER)
    with pytest.raises(ValueError):
        custodian.issue(1, INNER)
    custodian.handover()
    with pytest.raises(RuntimeError):
        custodian.issue(2, OTHER)


def test_anchors_are_isolated_between_generations_at_same_offsets():
    page = build_page()
    custodian = PageCustodian(page, generation=0, copy_budget=64)
    custodian.issue(1, INNER)
    custodian.handover()

    page[3:5] = b"77"
    successor = custodian.reuse(page, 1)
    successor.issue(2, INNER)
    successor.handover()

    assert bytes(successor.reopen(1, generation=0)) == b"22"
    assert bytes(successor.reopen(2, generation=1)) == b"77"


def test_earlier_generation_tickets_stay_out_of_new_budget():
    page = build_page()
    custodian = PageCustodian(page, generation=0, copy_budget=2)
    # Generation 0 keeps a two-byte ticket open across the rollover.
    custodian.issue(1, INNER)
    custodian.handover()
    successor = custodian.reuse(page, 1)

    # The new generation's budget is assessed on its own tickets only.
    successor.issue(2, OUTER)
    plan = successor.custody_plan()
    assert plan.copy_bytes == 6
    assert not plan.fits
    assert [ticket.ticket_no for ticket in plan.blocked] == [2]
    assert [ticket.ticket_no for ticket in successor.open_tickets()] == [2]

    # A smaller new-generation request fits, while the old ticket stays readable.
    successor.confirm(2, 1)
    successor.issue(3, INNER)
    assert successor.custody_plan().fits
    successor.handover()
    assert bytes(successor.reopen(1, generation=0)) == b"22"
    assert bytes(successor.reopen(3, generation=1)) == b"22"


def test_handover_with_no_open_requests_copies_nothing():
    custodian = PageCustodian(build_page(), generation=0, copy_budget=6)
    custodian.issue(1, OUTER)
    custodian.confirm(1, 0)
    handover = custodian.handover()
    assert handover.plan.copy_bytes == 0
    assert handover.anchors == {}


def test_explicit_inner_anchor_is_collapsed_into_merged_subtree():
    custodian = PageCustodian(build_page(), generation=0, copy_budget=6)
    custodian.issue(1, OUTER)
    custodian.issue(2, INNER)
    custodian.anchor(2)  # eager two-byte copy before handover

    handover = custodian.handover()
    # Custody holds only the six-byte subtree, never a separate inner copy.
    assert list(handover.anchors) == [OUTER]
    assert sum(len(raw) for raw in handover.anchors.values()) == 6
    assert bytes(custodian.reopen(2)) == b"22"


def test_confirmation_releases_anchors_no_open_ticket_still_needs():
    custodian = PageCustodian(build_page(), generation=0, copy_budget=6)
    custodian.issue(1, OUTER)
    custodian.issue(2, INNER)
    custodian.handover()

    # Confirming the outer ticket keeps the subtree because the inner ticket
    # is still open and reads out of it.
    custodian.confirm(1, 0)
    assert bytes(custodian.reopen(2, generation=0)) == b"22"

    # The last open ticket going away releases every retained byte.
    custodian.confirm(2, 0)
    assert not [key for key in custodian._anchors if key[0] == 0]


def test_confirming_an_anchored_ticket_before_handover_drops_its_copy():
    custodian = PageCustodian(build_page(), generation=0, copy_budget=6)
    custodian.issue(1, OUTER)
    custodian.anchor(1)
    custodian.confirm(1, 0)

    assert not [key for key in custodian._anchors if key[0] == 0]
    with pytest.raises(KeyError):
        custodian.reopen(1)
    custodian.handover()
    with pytest.raises(KeyError):
        custodian.reopen(1, generation=0)


def test_reuse_requires_a_strictly_newer_generation():
    custodian = PageCustodian(build_page(), generation=0, copy_budget=64)
    custodian.handover()
    with pytest.raises(ValueError):
        custodian.reuse(custodian.page, 0)


def test_borrow_after_handover_is_rejected():
    custodian = PageCustodian(build_page(), generation=0, copy_budget=64)
    custodian.issue(1, OUTER)
    custodian.handover()
    with pytest.raises(RuntimeError):
        custodian.borrow(1)
