"""Isolation: warehouses, per-ticket filter snapshots and page drafts."""

import pytest

from redbird.acceptance import BatchClosedError, StaleChangeError
from redbird.oper import greater_than


def test_two_warehouses_keep_independent_rows(
    two_warehouses, batch_factory, spec_factory
):
    jia = two_warehouses["jia"]
    yi = two_warehouses["yi"]
    batch = batch_factory(two_warehouses)

    spec = spec_factory(
        "t-jia", scope="jia", filter={"code": "INS-1"},
        changes={"sampled": True},
    )
    batch.open_ticket(spec)
    batch.seal_ticket("t-jia")
    receipt = batch.commit()

    assert receipt.status == "committed"
    assert jia.head_data("r1")["sampled"] is True
    # The other warehouse, even with identical source content, is untouched.
    assert "sampled" not in yi.head_data("r1")
    assert yi.head_version("r1") == 1
    assert jia.history("r1")[1].origin == "batch:batch-1/ticket:t-jia"


def test_page_draft_edits_and_samples_never_reach_ledger(
    two_warehouses, batch_factory, spec_factory
):
    jia = two_warehouses["jia"]
    batch = batch_factory(two_warehouses)
    draft = batch.open_ticket(
        spec_factory(
            "t1", scope="jia", filter={"code": "INS-1"},
            changes={"a_status": "pass"},
        )
    )

    draft.add_sample({"probe": "sample"})
    draft.set_edit("r1", "preview_note", "only in draft")
    draft.rows()["r1"]["a_status"] = "pass"

    # Ledger stays at the original row while the ticket is still open.
    assert jia.head_version("r1") == 1
    assert jia.head_data("r1")["a_status"] == "pending"
    assert "preview_note" not in jia.head_data("r1")

    batch.seal_ticket("t1")
    batch.commit()
    # Only the approved change landed; preview/sample fields never did.
    head = jia.head_data("r1")
    assert head["a_status"] == "pass"
    assert "preview_note" not in head
    assert "probe" not in head


def test_drafts_of_two_tickets_are_mutually_isolated(
    two_warehouses, batch_factory, spec_factory
):
    batch = batch_factory(two_warehouses)
    draft_a = batch.open_ticket(
        spec_factory("ta", scope="jia", filter={"code": "INS-1"})
    )
    draft_b = batch.open_ticket(
        spec_factory("tb", scope="yi", filter={"code": "INS-1"})
    )
    draft_a.set_edit("r1", "owner", "A")
    assert "owner" not in draft_b.rows()["r1"]


def test_filter_members_are_fixed_at_opening(
    case_warehouse, batch_factory, spec_factory
):
    wh = case_warehouse
    batch = batch_factory({"wh": wh})

    # Filter matches both rows while their limit is 2; capture at opening.
    draft = batch.open_ticket(
        spec_factory("tb", scope="wh", filter={"b_limit": 2})
    )
    members = list(draft.rows())
    assert "B" in members and "A" in members

    # External change after opening no longer matches the old filter.
    # The membership stays fixed, but the moved head makes sealing reject
    # the captured ticket as stale rather than silently re-filtering.
    wh.write_version("A", {"code": "case-1", "a_status": "pending", "b_limit": 9}, 1)
    with pytest.raises(StaleChangeError):
        batch.seal_ticket("tb")
    receipt = batch.commit()
    assert receipt.get("tb").status == "blocked"
    captured = {m.row_id for m in receipt.get("tb").members}
    assert captured == {"A", "B"}


def test_filter_matching_no_rows_is_blocked(
    case_warehouse, batch_factory, spec_factory
):
    batch = batch_factory({"wh": case_warehouse})
    batch.open_ticket(
        spec_factory("empty", scope="wh", filter={"b_limit": 100})
    )
    receipt = batch.commit()
    assert receipt.status == "blocked"
    assert receipt.get("empty").status == "blocked"
    assert "no rows" in receipt.get("empty").block_reasons[0]
    # Original ledger fully preserved.
    assert case_warehouse.head_version("A") == 1
    assert case_warehouse.head_version("B") == 1


def test_unsealed_ticket_blocks_commit_and_keeps_ledger(
    case_warehouse, batch_factory, spec_factory
):
    batch = batch_factory({"wh": case_warehouse})
    batch.open_ticket(
        spec_factory(
            "open-one", scope="wh", filter={"code": "case-1"},
            changes={"a_status": "pass"},
        )
    )
    receipt = batch.commit()
    assert receipt.status == "blocked"
    assert any("never sealed" in reason for reason in receipt.block_reasons)
    assert case_warehouse.head_data("A")["a_status"] == "pending"


def test_closed_batch_rejects_further_mutations(
    case_warehouse, batch_factory, spec_factory
):
    from redbird.acceptance import BatchClosedError

    batch = batch_factory({"wh": case_warehouse})
    batch.open_ticket(
        spec_factory("t1", scope="wh", filter={"code": "case-1"})
    )
    batch.seal_ticket("t1")
    batch.commit()

    with pytest.raises(BatchClosedError):
        batch.open_ticket(
            spec_factory("t2", scope="wh", filter={"code": "case-1"})
        )
    with pytest.raises(BatchClosedError):
        batch.seal_ticket("t1")


def test_opening_condition_evaluated_on_captured_snapshot(
    case_warehouse, batch_factory, spec_factory
):
    import pytest

    from redbird.acceptance import Condition, StaleChangeError

    wh = case_warehouse
    batch = batch_factory({"wh": wh})
    # Opening-only condition on B limit > 1.
    spec = spec_factory(
        "tb",
        scope="wh",
        filter={"code": "case-1"},
        targets=["B"],
        changes={"b_limit": 1},
        conditions=[
            Condition(field="b_limit", operation=greater_than(1), row_id="B")
        ],
    )
    batch.open_ticket(spec)
    # B changes in the real ledger after opening; the opening condition is
    # fixed, but the moved head makes sealing reject the ticket as stale.
    wh.write_version(
        "B", {"code": "case-1", "a_status": "pass", "b_limit": 1}, 1
    )
    with pytest.raises(StaleChangeError):
        batch.seal_ticket("tb")
    receipt = batch.commit()
    assert receipt.get("tb").status == "blocked"
    assert "stale" in receipt.get("tb").block_reasons[0]
    # Original values preserved.
    assert wh.head_data("B")["b_limit"] == 1
    assert wh.head_version("B") == 2
