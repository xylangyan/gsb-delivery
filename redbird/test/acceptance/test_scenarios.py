"""End-to-end acceptance scenarios from the specification."""

import pytest

from redbird.acceptance import (
    AcceptanceBatch,
    Condition,
    StaleChangeError,
    TicketSpec,
    verify_receipt,
)
from redbird.oper import equal, greater_than

from redbird.test.acceptance.conftest import make_ledger


FILTER_CASE = {"code": "case-1"}


def _ab_case_ledger():
    return make_ledger(
        "wh",
        {
            "A": {"code": "case-1", "row": "A", "a_status": "pending", "b_limit": 2},
            "B": {"code": "case-1", "row": "B", "a_status": "pass", "b_limit": 2},
        },
    )


def test_ab_two_tickets_with_opening_conditions_commit():
    """T_A needs B limit > 1; T_B needs A still pending. Both opening-only."""
    wh = _ab_case_ledger()
    batch = AcceptanceBatch("ab-ok", {"wh": wh})

    t_a = TicketSpec(
        ticket_id="T_A",
        scope="wh",
        filter=FILTER_CASE,
        targets=["A"],
        changes={"a_status": "pass"},
        conditions=[
            Condition(
                field="b_limit",
                operation=greater_than(1),
                row_id="B",
                label="B limit above 1",
            )
        ],
    )
    t_b = TicketSpec(
        ticket_id="T_B",
        scope="wh",
        filter=FILTER_CASE,
        targets=["B"],
        changes={"b_limit": 1},
        conditions=[
            Condition(
                field="a_status",
                operation=equal("pending"),
                row_id="A",
                label="A still pending",
            )
        ],
    )

    batch.open_ticket(t_a)
    batch.open_ticket(t_b)
    batch.seal_ticket("T_A")
    batch.seal_ticket("T_B")
    receipt = batch.commit()

    assert receipt.status == "committed"
    assert wh.head_data("A")["a_status"] == "pass"
    assert wh.head_data("B")["b_limit"] == 1
    # Each row gained exactly one new version from its own ticket.
    assert [r.origin for r in wh.history("A")] == [
        "initial", "batch:ab-ok/ticket:T_A",
    ]
    assert [r.origin for r in wh.history("B")] == [
        "initial", "batch:ab-ok/ticket:T_B",
    ]
    # Receipt names members and per-row effective state.
    ra = receipt.get("T_A")
    member_a = next(m for m in ra.members if m.row_id == "A")
    member_b = next(m for m in ra.members if m.row_id == "B")
    assert member_a.effective is True
    assert member_b.effective is False  # evidence row, not changed by T_A
    assert ra.hold_until_seal is False
    assert ra.marked_at_open is True


def test_hold_broken_midway_blocks_and_keeps_original_ledger():
    """T_A requires B limit > 1 until batch seal; T_B lowers it to 1."""
    wh = _ab_case_ledger()
    batch = AcceptanceBatch("ab-hold", {"wh": wh})

    t_a = TicketSpec(
        ticket_id="T_A",
        scope="wh",
        filter=FILTER_CASE,
        targets=["A"],
        changes={"a_status": "pass"},
        conditions=[
            Condition(
                field="b_limit",
                operation=greater_than(1),
                hold_until_seal=True,
                row_id="B",
                label="B limit stays above 1",
            )
        ],
    )
    t_b = TicketSpec(
        ticket_id="T_B",
        scope="wh",
        filter=FILTER_CASE,
        targets=["B"],
        changes={"b_limit": 1},
        conditions=[
            Condition(
                field="a_status",
                operation=equal("pending"),
                row_id="A",
            )
        ],
    )

    batch.open_ticket(t_a)
    batch.open_ticket(t_b)
    batch.seal_ticket("T_A")
    # At T_B's sealing the hold on B is still true in the real ledger.
    batch.seal_ticket("T_B")

    receipt = batch.commit()
    assert receipt.status == "blocked"
    assert any("B limit stays above 1" in r for r in receipt.block_reasons)
    # Original account is fully preserved.
    assert wh.head_version("A") == 1
    assert wh.head_version("B") == 1
    assert wh.head_data("A")["a_status"] == "pending"
    assert wh.head_data("B")["b_limit"] == 2


def test_three_tickets_temporary_change_restored_still_blocks():
    """Final values equal the initial case, but the hold lapsed mid-batch."""
    wh = _ab_case_ledger()
    batch = AcceptanceBatch("three", {"wh": wh})

    t_a = TicketSpec(
        ticket_id="T_A",
        scope="wh",
        filter=FILTER_CASE,
        targets=["A"],
        changes={"a_status": "pass"},
        conditions=[
            Condition(
                field="b_limit",
                operation=greater_than(1),
                hold_until_seal=True,
                row_id="B",
            )
        ],
    )
    t_down = TicketSpec(
        ticket_id="T_B_down", scope="wh", filter=FILTER_CASE,
        targets=["B"], changes={"b_limit": 1},
    )
    t_restore = TicketSpec(
        ticket_id="T_B_restore", scope="wh", filter=FILTER_CASE,
        targets=["B"], changes={"b_limit": 2},
    )

    batch.open_ticket(t_a)
    batch.open_ticket(t_down)
    batch.open_ticket(t_restore)
    batch.seal_ticket("T_A")
    batch.seal_ticket("T_B_down")
    batch.seal_ticket("T_B_restore")

    receipt = batch.commit()
    assert receipt.status == "blocked"
    # The lapse is recorded even though B's final projected value is back to 2.
    assert any("broken" in r and "T_A" in r for r in receipt.block_reasons)
    assert wh.head_data("B")["b_limit"] == 2
    assert wh.head_version("B") == 1


def test_late_old_ticket_cannot_overwrite_restored_new_version():
    """Another ticket corrected a row then restored its display value.

    The late ticket captured the old version and must be rejected even
    though the head displays the same value again.
    """
    wh = make_ledger(
        "wh", {"A": {"code": "case-1", "a_status": "pending", "b_limit": 2}},
    )
    batch = AcceptanceBatch("stale", {"wh": wh})
    batch.open_ticket(
        TicketSpec(
            ticket_id="T_old", scope="wh", filter={"code": "case-1"},
            targets=["A"], changes={"a_status": "pass"},
        )
    )

    # Another unit of work corrects A and later restores the display value.
    wh.write_version(
        "A", {"code": "case-1", "a_status": "pass", "b_limit": 2}, 1,
        origin="other:correction",
    )
    wh.restore_version("A", version=1, origin="other:restoration")
    assert wh.head_version("A") == 3
    assert wh.head_data("A")["a_status"] == "pending"  # same display as v1

    with pytest.raises(StaleChangeError):
        batch.seal_ticket("T_old")

    receipt = batch.commit()
    assert receipt.status == "blocked"
    # No version was ever written by the late ticket.
    origins = [r.origin for r in wh.history("A")]
    assert "batch:stale/ticket:T_old" not in origins
    verification = verify_receipt(receipt, {"wh": wh})
    outcome = verification.ticket_verifications[0].outcome
    assert outcome == "stale_rejected"


def test_receipt_reconstruction_distinguishes_three_outcomes():
    # A successful batch produces an applied ticket.
    wh = _ab_case_ledger()
    ok_batch = AcceptanceBatch("ok", {"wh": wh})
    ok_batch.open_ticket(
        TicketSpec(
            ticket_id="T_done", scope="wh", filter=FILTER_CASE,
            targets=["A"], changes={"a_status": "pass"},
            conditions=[
                Condition(
                    field="b_limit", operation=greater_than(1), row_id="B",
                )
            ],
        )
    )
    ok_batch.seal_ticket("T_done")
    ok_receipt = ok_batch.commit()
    ok_verification = ok_batch.verify()
    assert ok_verification.consistent is True
    assert ok_verification.ticket_verifications[0].outcome == "applied"

    # A later batch holds one valid ticket (B only) and one ticket on A
    # whose captured version is superseded by an external correction.
    later = AcceptanceBatch("later", {"wh": wh})
    later.open_ticket(
        TicketSpec(
            ticket_id="T_valid", scope="wh", filter={"row": "B"},
            targets=["B"], changes={"b_limit": 1},
            conditions=[
                Condition(
                    field="b_limit", operation=equal(2), row_id="B",
                )
            ],
        )
    )
    later.open_ticket(
        TicketSpec(
            ticket_id="T_late", scope="wh", filter={"row": "A"},
            targets=["A"], changes={"a_status": "pending"},
        )
    )
    # External correction moves A after T_late captured it.
    wh.write_version(
        "A", {"code": "case-1", "a_status": "pass", "b_limit": 2},
        wh.head_version("A"), origin="external:fix",
    )
    with pytest.raises(StaleChangeError):
        later.seal_ticket("T_late")
    later.seal_ticket("T_valid")
    later_receipt = later.commit()

    assert later_receipt.status == "blocked"
    verification = later.verify()
    outcomes = {v.ticket_id: v.outcome for v in verification.ticket_verifications}
    assert outcomes["T_valid"] == "blocked"
    assert outcomes["T_late"] == "stale_rejected"
    # B was never written because the batch as a whole could not commit.
    assert wh.head_data("B")["b_limit"] == 2
    # Applied outcome remains provable from the first batch's versions.
    assert ok_verification.ticket_verifications[0].outcome == "applied"


def test_forged_receipt_is_detected_as_inconsistent():
    wh = _ab_case_ledger()
    batch = AcceptanceBatch("forge", {"wh": wh})
    batch.open_ticket(
        TicketSpec(
            ticket_id="T_blocked", scope="wh", filter=FILTER_CASE,
            targets=["A"], changes={"a_status": "pass"},
            conditions=[
                Condition(
                    field="a_status", operation=equal("pass"), row_id="A",
                )
            ],
        )
    )
    receipt = batch.commit()
    assert receipt.status == "blocked"

    # Forge a claim that the blocked ticket actually took effect.
    forged = receipt.to_dict()
    forged["ticket_receipts"][0]["effective"] = True
    from redbird.acceptance import BatchReceipt

    verification = verify_receipt(BatchReceipt(**forged), {"wh": wh})
    assert verification.consistent is False
    assert verification.ticket_verifications[0].reasons


def test_journal_references_on_receipt_point_to_real_records():
    wh = _ab_case_ledger()
    batch = AcceptanceBatch("journal", {"wh": wh})
    batch.open_ticket(
        TicketSpec(
            ticket_id="T_A", scope="wh", filter=FILTER_CASE,
            targets=["A"], changes={"a_status": "pass"},
        )
    )
    batch.seal_ticket("T_A")
    receipt = batch.commit()

    seqs = receipt.journal_seqs["T_A"]
    journal = {entry.seq: entry for entry in wh.journal()}
    assert all(seq in journal for seq in seqs)
    assert any(journal[seq].kind == "read" for seq in seqs)
    assert any(journal[seq].kind == "write" for seq in seqs)
    write_entry = next(journal[seq] for seq in seqs if journal[seq].kind == "write")
    assert write_entry.data["a_status"] == "pass"
    assert write_entry.version == 2
