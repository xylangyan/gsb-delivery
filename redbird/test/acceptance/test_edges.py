"""Edge cases: chained writes, satisfied holds and cross-warehouse reopen."""

import pytest

from redbird.acceptance import (
    AcceptanceBatch,
    Condition,
    TicketSpec,
)
from redbird.oper import equal, greater_than

from redbird.test.acceptance.conftest import make_ledger


def _case_ledger():
    return make_ledger(
        "wh",
        {
            "A": {"code": "case-1", "row": "A", "a_status": "pending", "b_limit": 2},
            "B": {"code": "case-1", "row": "B", "a_status": "pass", "b_limit": 2},
        },
    )


def test_chained_tickets_on_same_row_merge_fields_in_seal_order():
    wh = _case_ledger()
    batch = AcceptanceBatch("chain", {"wh": wh})
    batch.open_ticket(
        TicketSpec(
            ticket_id="T1", scope="wh", filter={"row": "A"},
            targets=["A"], changes={"a_status": "pass"},
        )
    )
    batch.open_ticket(
        TicketSpec(
            ticket_id="T2", scope="wh", filter={"row": "A"},
            targets=["A"], changes={"note": "reviewed"},
        )
    )
    batch.seal_ticket("T1")
    batch.seal_ticket("T2")
    receipt = batch.commit()

    assert receipt.status == "committed"
    head = wh.head_data("A")
    assert head["a_status"] == "pass"
    assert head["note"] == "reviewed"
    assert [r.origin for r in wh.history("A")] == [
        "initial",
        "batch:chain/ticket:T1",
        "batch:chain/ticket:T2",
    ]
    verification = batch.verify()
    assert all(v.outcome == "applied" for v in verification.ticket_verifications)


def test_hold_satisfied_throughout_commits():
    wh = _case_ledger()
    batch = AcceptanceBatch("hold-ok", {"wh": wh})
    batch.open_ticket(
        TicketSpec(
            ticket_id="T_A", scope="wh", filter={"code": "case-1"},
            targets=["A"], changes={"a_status": "pass"},
            conditions=[
                Condition(
                    field="b_limit", operation=greater_than(1),
                    hold_until_seal=True, row_id="B",
                )
            ],
        )
    )
    # B is read as evidence but never modified.
    batch.open_ticket(
        TicketSpec(
            ticket_id="T_mark", scope="wh", filter={"row": "B"},
            changes={"marked": True}, targets=["B"],
        )
    )
    batch.seal_ticket("T_A")
    batch.seal_ticket("T_mark")
    receipt = batch.commit()
    assert receipt.status == "committed"
    hold_receipt = receipt.get("T_A")
    assert hold_receipt.hold_until_seal is True
    assert hold_receipt.marked_at_open is True
    assert wh.head_data("B")["b_limit"] == 2


def test_failed_opening_condition_blocks_with_reason():
    wh = _case_ledger()
    wh.write_version(
        "B", {"code": "case-1", "row": "B", "a_status": "pass", "b_limit": 1}, 1
    )
    batch = AcceptanceBatch("open-fail", {"wh": wh})
    batch.open_ticket(
        TicketSpec(
            ticket_id="T_A", scope="wh", filter={"code": "case-1"},
            targets=["A"], changes={"a_status": "pass"},
            conditions=[
                Condition(
                    field="b_limit", operation=greater_than(1), row_id="B",
                    label="B limit above 1",
                )
            ],
        )
    )
    batch.seal_ticket("T_A")
    receipt = batch.commit()
    assert receipt.status == "blocked"
    assert "B limit above 1" in receipt.get("T_A").block_reasons[0]
    assert wh.head_version("A") == 1


def test_cross_warehouse_reopen_confirms_three_outcomes():
    jia = make_ledger(
        "jia", {"r1": {"code": "INS-1", "a_status": "pending", "b_limit": 2}},
    )
    yi = make_ledger(
        "yi", {"r1": {"code": "INS-1", "a_status": "pending", "b_limit": 2}},
    )
    ledgers = {"jia": jia, "yi": yi}

    # First batch: jia ticket is stale-rejected, yi ticket blocked with it.
    first = AcceptanceBatch("first", ledgers)
    first.open_ticket(
        TicketSpec(
            ticket_id="J", scope="jia", filter={"code": "INS-1"},
            changes={"a_status": "pass"},
        )
    )
    first.open_ticket(
        TicketSpec(
            ticket_id="Y", scope="yi", filter={"code": "INS-1"},
            changes={"a_status": "pass"},
        )
    )
    jia.write_version(
        "r1", {"code": "INS-1", "a_status": "pass", "b_limit": 2}, 1,
        origin="external:jia-fix",
    )
    with pytest.raises(Exception):
        first.seal_ticket("J")
    first.seal_ticket("Y")
    first_receipt = first.commit()
    assert first_receipt.status == "blocked"

    first_verify = first.verify()
    first_outcomes = {
        v.ticket_id: v.outcome for v in first_verify.ticket_verifications
    }
    assert first_outcomes == {"J": "stale_rejected", "Y": "blocked"}
    # Both original warehouses are still at their pre-batch state.
    assert yi.head_version("r1") == 1
    assert jia.head_version("r1") == 2  # only the external fix moved jia

    # Reopen with corrected specs: both warehouses now commit.
    second = AcceptanceBatch("second", ledgers)
    second.open_ticket(
        TicketSpec(
            ticket_id="J2", scope="jia", filter={"code": "INS-1"},
            changes={"b_limit": 5},
            conditions=[
                Condition(field="a_status", operation=equal("pass")),
            ],
        )
    )
    second.open_ticket(
        TicketSpec(
            ticket_id="Y2", scope="yi", filter={"code": "INS-1"},
            changes={"a_status": "pass"},
        )
    )
    second.seal_ticket("J2")
    second.seal_ticket("Y2")
    second_receipt = second.commit()
    assert second_receipt.status == "committed"

    second_verify = second.verify()
    assert second_verify.consistent is True
    by_scope = {v.scope: v.outcome for v in second_verify.ticket_verifications}
    assert by_scope == {"jia": "applied", "yi": "applied"}
    assert jia.head_data("r1")["b_limit"] == 5
    assert yi.head_data("r1")["a_status"] == "pass"
    # The stale first-batch ticket still has no origin in either history.
    assert all(
        "batch:first" not in row.origin
        for row in jia.history("r1") + yi.history("r1")
    )


def test_external_write_between_seal_and_commit_blocks_at_commit():
    wh = _case_ledger()
    batch = AcceptanceBatch("late-move", {"wh": wh})
    batch.open_ticket(
        TicketSpec(
            ticket_id="T1", scope="wh", filter={"row": "A"},
            targets=["A"], changes={"a_status": "pass"},
        )
    )
    batch.seal_ticket("T1")
    # The head moves after sealing but before commit.
    wh.write_version(
        "A", {"code": "case-1", "row": "A", "a_status": "pass", "b_limit": 2},
        wh.head_version("A"), origin="external:post-seal",
    )
    receipt = batch.commit()
    assert receipt.status == "blocked"
    assert receipt.get("T1").status == "blocked"
    assert "stale base" in receipt.get("T1").block_reasons[0]
    # Only the external version exists; the ticket never wrote anything.
    assert [r.origin for r in wh.history("A")] == [
        "initial", "external:post-seal",
    ]


def test_condition_on_uncaptured_row_blocks_at_opening():
    wh = _case_ledger()
    batch = AcceptanceBatch("no-evidence", {"wh": wh})
    # The filter only captures A, but the condition relies on B.
    batch.open_ticket(
        TicketSpec(
            ticket_id="T_A", scope="wh", filter={"row": "A"},
            targets=["A"], changes={"a_status": "pass"},
            conditions=[
                Condition(
                    field="b_limit", operation=greater_than(1), row_id="B",
                )
            ],
        )
    )
    batch.seal_ticket("T_A")
    receipt = batch.commit()
    assert receipt.status == "blocked"
    reason = receipt.get("T_A").block_reasons[0]
    assert "not captured by the filter" in reason and "B" in reason
    assert wh.head_version("A") == 1


def test_receipt_to_dict_is_serializable_snapshot():
    wh = _case_ledger()
    batch = AcceptanceBatch("dict", {"wh": wh})
    batch.open_ticket(
        TicketSpec(
            ticket_id="T1", scope="wh", filter={"row": "A"},
            changes={"a_status": "pass"},
        )
    )
    batch.seal_ticket("T1")
    receipt = batch.commit()
    data = receipt.to_dict()
    assert data["status"] == "committed"
    assert data["ticket_receipts"][0]["members"][0]["data"]["a_status"] == "pass"
    # Mutating the dict copy does not touch the receipt or ledger.
    data["ticket_receipts"][0]["members"][0]["data"]["a_status"] = "x"
    assert batch.receipt.ticket_receipts[0].members[0].data["a_status"] == "pass"
