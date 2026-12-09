"""Acceptance tests for the GSB1109-PERSONAL-62407 approval-work order contract.

These tests double as the executable acceptance matrix for the scenario:
boolean ``false`` vs number ``0`` vs missing field, frozen approval
tickets, whole-batch conflict detection, independent scope, request
idempotency, attempt journaling and receipt recovery, and budget-scoped
status-only corrections.
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, List

import pytest

from pysondb import (
    ApprovalBudgetError,
    ApprovalWorkflow,
    BatchConflictError,
    JsonDatabase,
    ReceiptUnavailableError,
    RequestIdConflictError,
    TypeCondition,
    json_deep_equal,
    json_type_name,
)
import pysondb.approvals as approvals_module


BOOL_FALSE_ROW = {"id": 1, "name": "bool-false", "flag": False, "state": "new"}
NUMBER_ZERO_ROW = {"id": 2, "name": "number-zero", "flag": 0, "state": "new"}
MISSING_FIELD_ROW = {"id": 3, "name": "no-flag", "state": "new"}


def seed_database(path: str, rows: List[Dict[str, Any]] | None = None) -> str:
    rows = (
        rows
        if rows is not None
        else [BOOL_FALSE_ROW, NUMBER_ZERO_ROW, MISSING_FIELD_ROW]
    )
    with open(path, "w", encoding="utf-8") as handle:
        json.dump({"data": rows}, handle, indent=3, ensure_ascii=False)
    return path


def read_json(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def sha256_file(path: str) -> str:
    import hashlib

    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


@pytest.fixture()
def db_path(tmp_path):
    return seed_database(str(tmp_path / "orders.json"))


@pytest.fixture()
def workflow(db_path):
    return ApprovalWorkflow(db_path)


# ---------------------------------------------------------------------------
# A. Type-strict condition correction (false / 0 / missing)
# ---------------------------------------------------------------------------


class TestTypeStrictMatching:
    def test_json_type_tags_distinguish_boolean_and_number(self):
        assert json_type_name(False) == "boolean"
        assert json_type_name(0) == "number"
        assert json_type_name(0.0) == "number"
        assert json_type_name(None) == "null"
        assert json_type_name("false") == "string"

    def test_deep_equality_is_type_strict(self):
        assert json_deep_equal(False, False)
        assert json_deep_equal(0, 0)
        assert not json_deep_equal(False, 0)
        assert not json_deep_equal(0, False)
        assert not json_deep_equal(False, "false")
        assert json_deep_equal({"a": [False]}, {"a": [False]})
        assert not json_deep_equal({"a": [False]}, {"a": [0]})

    def test_get_by_query_false_matches_only_boolean_false(self, db_path):
        db = JsonDatabase(db_path)
        matches = db.getByQuery({"flag": False})
        assert [row["id"] for row in matches] == [1]
        assert matches[0]["flag"] is False

    def test_get_by_query_zero_matches_only_number_zero(self, db_path):
        db = JsonDatabase(db_path)
        matches = db.getByQuery({"flag": 0})
        assert [row["id"] for row in matches] == [2]
        assert type(matches[0]["flag"]) is int

    def test_missing_field_never_matches(self, db_path):
        db = JsonDatabase(db_path)
        assert db.getByQuery({"flag": False}) == [BOOL_FALSE_ROW]
        assert db.getByQuery({"flag": True}) == []

    def test_update_by_query_is_type_strict(self, db_path):
        db = JsonDatabase(db_path)
        db.updateByQuery({"flag": False}, {"state": "bool-updated"})
        rows = {row["id"]: row for row in db.getAll()}
        assert rows[1]["state"] == "bool-updated"
        assert rows[2]["state"] == "new"
        assert rows[3]["state"] == "new"
        assert rows[1]["flag"] is False


# ---------------------------------------------------------------------------
# B. Freeze ticket contents
# ---------------------------------------------------------------------------


class TestFreezeTicket:
    def test_ticket_carries_request_condition_identities_and_old_values(self, workflow):
        ticket = workflow.freeze(
            "REQ-FREEZE-1",
            query={"flag": False},
            changes={"state": "approved"},
        )
        assert ticket.request_id == "REQ-FREEZE-1"
        assert isinstance(ticket.condition, TypeCondition)
        assert ticket.condition.to_dict()["clauses"][0]["type"] == "boolean"
        assert ticket.condition.query == {"flag": False}
        assert ticket.frozen_ids == [1]
        assert ticket.old_values == {"1": {"state": "new"}}
        assert ticket.status == "awaiting_approval"
        assert ticket.content_hash

    def test_freeze_is_a_read_only_listing(self, db_path, workflow):
        before = sha256_file(db_path)
        workflow.freeze("REQ-RO", query={"flag": False}, changes={"state": "x"})
        assert sha256_file(db_path) == before
        assert [row["id"] for row in read_json(db_path)["data"]] == [1, 2, 3]

    def test_freeze_rejects_empty_changes(self, workflow):
        with pytest.raises(ValueError):
            workflow.freeze("REQ-EMPTY", query={"flag": False}, changes={})

    def test_generated_request_id_is_stable_on_the_ticket(self, workflow):
        ticket = workflow.freeze(query={"flag": False}, changes={"state": "x"})
        assert ticket.request_id.startswith("REQ-")
        assert workflow.get_ticket(ticket.request_id).request_id == ticket.request_id

    def test_freeze_accepts_positional_request_query_changes(self, workflow):
        ticket = workflow.freeze("REQ-POSITIONAL", {"flag": False}, {"state": "x"})
        assert ticket.request_id == "REQ-POSITIONAL"
        assert ticket.frozen_ids == [1]
        assert ticket.changes == {"state": "x"}


# ---------------------------------------------------------------------------
# C. Happy path atomic publication + formal receipt
# ---------------------------------------------------------------------------


class TestPublishHappyPath:
    def test_approve_commits_batch_and_returns_formal_receipt(self, db_path, workflow):
        receipt = workflow.submit(
            "REQ-OK-1", query={"flag": False}, changes={"state": "approved"}
        )
        assert receipt.request_id == "REQ-OK-1"
        assert receipt.receipt_id.startswith("RCP-")
        assert receipt.applied_ids == [1]
        assert receipt.frozen_ids == [1]
        assert receipt.changes == {"state": "approved"}
        assert receipt.condition["clauses"][0]["type"] == "boolean"
        assert receipt.committed_at

        rows = {row["id"]: row for row in JsonDatabase(db_path).getAll()}
        assert rows[1]["state"] == "approved"
        assert rows[2]["state"] == "new"
        assert rows[3]["state"] == "new"

        ticket = workflow.get_ticket("REQ-OK-1")
        assert ticket.status == "committed"
        assert ticket.receipt is not None
        assert workflow.get_receipt("REQ-OK-1").receipt_id == receipt.receipt_id

    def test_batch_updates_every_frozen_identity(self, tmp_path):
        path = seed_database(
            str(tmp_path / "multi.json"),
            [
                {"id": 1, "flag": False, "state": "new"},
                {"id": 2, "flag": False, "state": "new"},
                {"id": 3, "flag": 0, "state": "new"},
            ],
        )
        wf = ApprovalWorkflow(path)
        receipt = wf.submit(
            "REQ-MULTI", query={"flag": False}, changes={"state": "batch"}
        )
        assert sorted(receipt.applied_ids) == [1, 2]
        rows = {row["id"]: row for row in JsonDatabase(path).getAll()}
        assert rows[1]["state"] == "batch"
        assert rows[2]["state"] == "batch"
        assert rows[3]["state"] == "new"


# ---------------------------------------------------------------------------
# D. The narrated two-handle conflict story
# ---------------------------------------------------------------------------


class TestNarratedConflictStory:
    def test_stale_list_against_changed_condition_is_full_batch_conflict(self, db_path):
        workflow_a = ApprovalWorkflow(db_path)
        ticket_a = workflow_a.freeze(
            "WO-A-001", query={"flag": False}, changes={"state": "approved-a"}
        )
        # The corrected listing contains only the boolean-false original.
        assert ticket_a.frozen_ids == [1]

        # The second operation handle edits the previously-unlisted row
        # (the object without the field), making it satisfy the condition.
        handle_b = JsonDatabase(db_path)
        handle_b.updateById(3, {"flag": False})

        report = workflow_a.check_conflicts("WO-A-001")
        assert report.ok is False
        assert report.kinds() == ["membership_entered"]
        assert report.records() == [3]

        with pytest.raises(BatchConflictError) as exc_info:
            workflow_a.approve("WO-A-001")
        error_report = exc_info.value.report
        assert error_report.kinds() == ["membership_entered"]
        assert error_report.conflicts[0].record_id == 3

        # No half publication: A's required field was never written.
        rows = {row["id"]: row for row in JsonDatabase(db_path).getAll()}
        assert rows[1]["state"] == "new"
        assert rows[1]["flag"] is False
        assert rows[2]["state"] == "new"
        assert rows[3]["flag"] is False
        assert rows[3]["state"] == "new"

        ticket = workflow_a.get_ticket("WO-A-001")
        assert ticket.status == "conflict"
        assert ticket.receipt is None
        assert len(ticket.attempts) == 1
        assert ticket.attempts[0].outcome == "conflict"
        assert ticket.attempts[0].conflict_count == 1

    def test_record_leaving_condition_set_conflicts(self, db_path, workflow):
        workflow.freeze("WO-LEAVE", query={"flag": False}, changes={"state": "ok"})
        JsonDatabase(db_path).updateById(1, {"flag": True})
        report = workflow.check_conflicts("WO-LEAVE")
        assert "membership_left" in report.kinds()
        with pytest.raises(BatchConflictError):
            workflow.approve("WO-LEAVE")
        assert JsonDatabase(db_path).getById(1)["state"] == "new"

    def test_deleted_frozen_identity_conflicts(self, db_path, workflow):
        workflow.freeze("WO-DELETE", query={"flag": False}, changes={"state": "ok"})
        JsonDatabase(db_path).deleteById(1)
        report = workflow.check_conflicts("WO-DELETE")
        kinds = report.kinds()
        assert "record_missing" in kinds
        assert "membership_left" in kinds
        with pytest.raises(BatchConflictError):
            workflow.approve("WO-DELETE")

    def test_drift_of_required_field_conflicts(self, db_path, workflow):
        workflow.freeze(
            "WO-FIELD", query={"flag": False}, changes={"state": "approved"}
        )
        JsonDatabase(db_path).updateById(1, {"state": "changed-by-handle-b"})
        report = workflow.check_conflicts("WO-FIELD")
        assert "field_changed" in report.kinds()
        item = next(item for item in report.conflicts if item.kind == "field_changed")
        assert item.field == "state"
        assert item.expected == "new"
        assert item.actual == "changed-by-handle-b"
        with pytest.raises(BatchConflictError):
            workflow.approve("WO-FIELD")
        # The drifting write from handle B stands; the batch did not overwrite.
        assert JsonDatabase(db_path).getById(1)["state"] == "changed-by-handle-b"


# ---------------------------------------------------------------------------
# E. Scoped conflicts: unrelated fields / independent scopes proceed
# ---------------------------------------------------------------------------


class TestScopeIsolation:
    def test_unrelated_field_change_on_frozen_record_is_allowed(self, tmp_path):
        path = seed_database(
            str(tmp_path / "unrelated.json"),
            [
                {"id": 1, "flag": False, "state": "new", "note": "orig"},
                {"id": 2, "flag": 0, "state": "new", "note": "orig"},
                {"id": 3, "state": "new", "note": "orig"},
            ],
        )
        workflow = ApprovalWorkflow(path)
        workflow.freeze(
            "WO-UNRELATED", query={"flag": False}, changes={"state": "approved"}
        )
        # Handle B touches a field the batch does not require and is not the
        # condition field.
        JsonDatabase(path).updateById(1, {"note": "edited elsewhere"})
        receipt = workflow.approve("WO-UNRELATED")
        assert receipt.applied_ids == [1]
        row = JsonDatabase(path).getById(1)
        assert row["state"] == "approved"
        assert row["note"] == "edited elsewhere"

    def test_independent_work_orders_in_different_scopes_both_commit(self, tmp_path):
        path = seed_database(
            str(tmp_path / "scopes.json"),
            [
                {"id": 1, "flag": False, "group": "a", "state": "new"},
                {"id": 2, "flag": 0, "group": "b", "state": "new"},
            ],
        )
        wf_a = ApprovalWorkflow(path)
        wf_b = ApprovalWorkflow(path)
        wf_a.submit("WO-SCOPE-A", query={"group": "a"}, changes={"state": "A-done"})
        wf_b.submit("WO-SCOPE-B", query={"group": "b"}, changes={"state": "B-done"})
        rows = {row["id"]: row for row in JsonDatabase(path).getAll()}
        assert rows[1]["state"] == "A-done"
        assert rows[2]["state"] == "B-done"

    def test_cross_handle_same_target_field_optimistic_conflict(self, db_path):
        wf_a = ApprovalWorkflow(db_path)
        wf_b = ApprovalWorkflow(db_path)
        wf_a.freeze("WO-CROSS-A", query={"flag": False}, changes={"state": "A-value"})
        wf_b.freeze("WO-CROSS-B", query={"flag": False}, changes={"state": "B-value"})
        wf_a.approve("WO-CROSS-A")
        with pytest.raises(BatchConflictError) as exc:
            wf_b.approve("WO-CROSS-B")
        assert "field_changed" in exc.value.report.kinds()
        assert JsonDatabase(db_path).getById(1)["state"] == "A-value"


# ---------------------------------------------------------------------------
# F. Atomicity and stable reads
# ---------------------------------------------------------------------------


class TestAtomicityAndStableReads:
    def test_rejected_batch_leaves_valid_complete_database(self, db_path, workflow):
        workflow.freeze("WO-ATOMIC", query={"flag": False}, changes={"state": "x"})
        JsonDatabase(db_path).updateById(3, {"flag": False})
        with pytest.raises(BatchConflictError):
            workflow.approve("WO-ATOMIC")
        data = read_json(db_path)
        assert len(data["data"]) == 3
        assert all("id" in row for row in data["data"])
        leftovers = [
            name
            for name in os.listdir(os.path.dirname(db_path))
            if name.startswith(".pysondb-tmp-")
        ]
        assert leftovers == []

    def test_successful_commit_leaves_no_temp_files(self, db_path, workflow):
        workflow.submit("WO-TMP", query={"flag": False}, changes={"state": "x"})
        leftovers = [
            name
            for name in os.listdir(os.path.dirname(db_path))
            if name.startswith(".pysondb-tmp-")
        ]
        assert leftovers == []

    def test_read_ports_see_complete_stable_versions(self, db_path, workflow):
        ticket = workflow.freeze(
            "WO-READ", query={"flag": False}, changes={"state": "approved"}
        )
        assert len(workflow.read_all()) == 3
        assert [row["id"] for row in workflow.read_by_query({"flag": False})] == [1]
        assert ticket.status == "awaiting_approval"
        workflow.approve("WO-READ")
        assert len(workflow.read_all()) == 3
        assert workflow.read_by_query({"state": "approved"})[0]["id"] == 1


# ---------------------------------------------------------------------------
# G. Stable request numbers: idempotency and same-number/different-content
# ---------------------------------------------------------------------------


class TestRequestRegistry:
    def test_same_request_same_content_has_one_effective_receipt(self, db_path):
        wf_a = ApprovalWorkflow(db_path)
        receipt_a = wf_a.submit(
            "REQ-IDEM", query={"flag": False}, changes={"state": "approved"}
        )

        # A fresh handle represents the client retrying after a delayed receipt.
        wf_b = ApprovalWorkflow(db_path)
        ticket_again = wf_b.freeze(
            "REQ-IDEM", query={"flag": False}, changes={"state": "approved"}
        )
        assert ticket_again.status == "committed"
        receipt_b = wf_b.approve("REQ-IDEM")
        assert receipt_b.receipt_id == receipt_a.receipt_id
        assert wf_b.get_receipt("REQ-IDEM").receipt_id == receipt_a.receipt_id

        state = read_json(db_path + ".approvals.json")
        assert list(state["requests"].keys()) == ["REQ-IDEM"]
        assert len(wf_a.get_ticket("REQ-IDEM").attempts) == 1

    def test_same_request_number_different_content_is_real_conflict(self, workflow):
        workflow.freeze("REQ-DUP", query={"flag": False}, changes={"state": "first"})
        with pytest.raises(RequestIdConflictError):
            workflow.freeze(
                "REQ-DUP", query={"flag": False}, changes={"state": "second"}
            )
        # The original ticket and its content remain the only version.
        ticket = workflow.get_ticket("REQ-DUP")
        assert ticket.changes == {"state": "first"}

    def test_submit_duplicate_with_different_content_conflicts(self, workflow):
        workflow.submit("REQ-DUP2", query={"flag": False}, changes={"state": "first"})
        with pytest.raises(RequestIdConflictError):
            workflow.submit(
                "REQ-DUP2", query={"flag": False}, changes={"state": "second"}
            )


# ---------------------------------------------------------------------------
# H. Interruption, attempt journal and receipt recovery
# ---------------------------------------------------------------------------


class TestInterruptionAndRecovery:
    def test_failed_attempt_keeps_old_data_and_records_attempt(
        self, db_path, monkeypatch
    ):
        workflow = ApprovalWorkflow(db_path)
        workflow.freeze("WO-FAIL", query={"flag": False}, changes={"state": "approved"})

        real_dump = approvals_module.atomic_json_dump

        def failing_db_dump(path, payload, **kwargs):
            if os.path.abspath(path) == os.path.abspath(db_path):
                raise OSError("injected write failure")
            return real_dump(path, payload, **kwargs)

        monkeypatch.setattr(approvals_module, "atomic_json_dump", failing_db_dump)
        with pytest.raises(OSError, match="injected write failure"):
            workflow.approve("WO-FAIL")
        monkeypatch.undo()

        # Old accounts are intact.
        assert JsonDatabase(db_path).getById(1)["state"] == "new"
        ticket = workflow.get_ticket("WO-FAIL")
        assert ticket.status == "failed"
        assert ticket.receipt is None
        last = ticket.attempts[-1]
        assert last.outcome == "error"
        assert last.error_type == "OSError"

        # A later retry with the same request/content succeeds and issues
        # the formal receipt.
        receipt = workflow.approve("WO-FAIL")
        assert receipt.applied_ids == [1]
        assert JsonDatabase(db_path).getById(1)["state"] == "approved"
        assert len(workflow.get_ticket("WO-FAIL").attempts) == 2

    def test_committed_batch_recovers_to_formal_receipt_after_lost_reply(self, db_path):
        from pysondb.approvals import AttemptRecord, now_iso

        workflow = ApprovalWorkflow(db_path)
        workflow.freeze(
            "WO-RECOVER", query={"flag": False}, changes={"state": "approved"}
        )

        # Emulate the interruption window: the atomic database commit has
        # landed (the batch's new values are present), but the process died
        # before the formal receipt was persisted.
        JsonDatabase(db_path).updateById(1, {"state": "approved"})
        interrupted = workflow.get_ticket("WO-RECOVER")
        interrupted.status = "approved"
        interrupted.receipt = None
        interrupted.attempts.append(
            AttemptRecord(seq=1, started_at=now_iso(), outcome="started")
        )
        workflow._store_ticket(interrupted)
        assert workflow.get_ticket("WO-RECOVER").receipt is None

        recovered = workflow.recover_receipt("WO-RECOVER")
        assert recovered.request_id == "WO-RECOVER"
        assert recovered.applied_ids == [1]
        assert workflow.get_ticket("WO-RECOVER").is_committed
        assert workflow.get_receipt("WO-RECOVER").receipt_id == recovered.receipt_id
        # Recovery is idempotent.
        assert workflow.recover_receipt("WO-RECOVER").receipt_id == recovered.receipt_id

    def test_post_commit_state_persist_failure_still_returns_receipt(
        self, db_path, monkeypatch
    ):
        workflow = ApprovalWorkflow(db_path)
        workflow.freeze(
            "WO-RECOVER2", query={"flag": False}, changes={"state": "approved"}
        )
        original_store = ApprovalWorkflow._store_ticket

        def fail_committed_store(self, ticket):
            if ticket.status == "committed":
                raise OSError("state disk unavailable")
            return original_store(self, ticket)

        monkeypatch.setattr(ApprovalWorkflow, "_store_ticket", fail_committed_store)
        receipt = workflow.approve("WO-RECOVER2")
        assert receipt.applied_ids == [1]
        assert JsonDatabase(db_path).getById(1)["state"] == "approved"
        monkeypatch.undo()
        # The registry never recorded the receipt, but recovery reconstructs it.
        assert workflow.get_ticket("WO-RECOVER2").receipt is None
        recovered = workflow.recover_receipt("WO-RECOVER2")
        assert recovered.request_id == "WO-RECOVER2"

    def test_recover_without_commit_raises_receipt_unavailable(self, workflow):
        workflow.freeze(
            "WO-NOTHING", query={"flag": False}, changes={"state": "approved"}
        )
        with pytest.raises(ReceiptUnavailableError):
            workflow.recover_receipt("WO-NOTHING")

    def test_recover_all_returns_committed_receipts(self, db_path):
        wf = ApprovalWorkflow(db_path)
        wf.submit("WO-R1", query={"flag": False}, changes={"state": "a"})
        wf.freeze("WO-R2", query={"flag": False}, changes={"state": "b"})
        receipts = wf.recover_all()
        assert {receipt.request_id for receipt in receipts} == {"WO-R1"}


# ---------------------------------------------------------------------------
# I. Budget-scoped status-only corrections and locality
# ---------------------------------------------------------------------------


class TestStatusCorrections:
    def test_status_correction_only_touches_sidecar_state(self, db_path, workflow):
        workflow.freeze(
            "WO-STATUS", query={"flag": False}, changes={"state": "approved"}
        )
        db_hash_before = sha256_file(db_path)
        db_rows_before = json.dumps(
            read_json(db_path)["data"], sort_keys=True, ensure_ascii=False
        )

        updated = workflow.update_status(
            "WO-STATUS", "cancelled", note="budget correction"
        )
        assert updated.status == "cancelled"
        assert updated.events[-1].type == "status_corrected"

        assert sha256_file(db_path) == db_hash_before
        assert (
            json.dumps(read_json(db_path)["data"], sort_keys=True, ensure_ascii=False)
            == db_rows_before
        )
        sidecar = read_json(db_path + ".approvals.json")
        assert sidecar["requests"]["WO-STATUS"]["status"] == "cancelled"

    def test_batch_status_correction_respects_budget(self, workflow):
        for index in range(3):
            workflow.freeze(
                "WO-BUDGET-{0}".format(index),
                query={"flag": False},
                changes={"state": "s{0}".format(index)},
            )
        with pytest.raises(ApprovalBudgetError):
            workflow.update_statuses(
                {"WO-BUDGET-0": "cancelled", "WO-BUDGET-1": "cancelled"},
                budget=1,
            )
        updated = workflow.update_statuses(
            {
                "WO-BUDGET-0": "cancelled",
                "WO-BUDGET-1": "cancelled",
                "WO-BUDGET-2": "cancelled",
            },
            budget=3,
            note="small correction batch",
        )
        assert len(updated) == 3
        assert all(ticket.status == "cancelled" for ticket in updated)
        assert all(
            workflow.get_ticket(rid).status == "cancelled"
            for rid in ["WO-BUDGET-0", "WO-BUDGET-1", "WO-BUDGET-2"]
        )

    def test_unknown_status_rejected(self, workflow):
        workflow.freeze("WO-BAD-STATUS", query={"flag": False}, changes={"state": "x"})
        with pytest.raises(ValueError):
            workflow.update_status("WO-BAD-STATUS", "not-a-status")

    def test_status_correction_after_commit_keeps_same_receipt(self, db_path, workflow):
        receipt = workflow.submit(
            "WO-COMMITTED-STATUS", {"flag": False}, {"state": "ok"}
        )
        workflow.update_status(
            "WO-COMMITTED-STATUS", "cancelled", note="later administrative correction"
        )
        assert (
            workflow.recover_receipt("WO-COMMITTED-STATUS").receipt_id
            == receipt.receipt_id
        )
        assert workflow.approve("WO-COMMITTED-STATUS").receipt_id == receipt.receipt_id
        report = workflow.check_conflicts("WO-COMMITTED-STATUS")
        assert report.ok and report.committed

    def test_budget_blocks_oversized_freeze(self, tmp_path):
        path = seed_database(str(tmp_path / "budget.json"))
        wf = ApprovalWorkflow(path)
        with pytest.raises(ApprovalBudgetError):
            wf.freeze("WO-BIG", query={"flag": False}, changes={"state": "x"}, budget=0)


# ---------------------------------------------------------------------------
# J. Absent target fields, result-style entry point, alias surface
# ---------------------------------------------------------------------------


class TestAbsentTargetFieldsAndOutcome:
    def test_batch_can_add_field_that_was_absent_at_freeze(self, db_path, workflow):
        # Row 1 (the boolean-false original) has no "grade" field.
        workflow.freeze("WO-ADD-FIELD", query={"flag": False}, changes={"grade": "A"})
        outcome = workflow.try_approve("WO-ADD-FIELD")
        assert outcome.ok and outcome.status == "committed"
        row = JsonDatabase(db_path).getById(1)
        assert row["grade"] == "A"

    def test_appearance_of_frozen_target_field_is_conflict(self, db_path, workflow):
        workflow.freeze(
            "WO-FIELD-APPEAR", query={"flag": False}, changes={"grade": "A"}
        )
        # Handle B fills the very field the batch intends to set (a raw
        # storage-level edit, since PysonDB's updateById schema guard is
        # keyed off the first record's keys).
        current = read_json(db_path)
        current["data"][0]["grade"] = "B"
        with open(db_path, "w", encoding="utf-8") as handle:
            json.dump(current, handle, indent=3, ensure_ascii=False)
        outcome = workflow.try_approve("WO-FIELD-APPEAR")
        assert outcome.status == "conflict"
        assert outcome.report is not None
        assert "field_changed" in outcome.report.kinds()
        item = next(item for item in outcome.report.conflicts if item.field == "grade")
        assert item.record_id == 1
        assert JsonDatabase(db_path).getById(1)["grade"] == "B"

    def test_try_approve_committed_twice_returns_same_receipt(self, workflow):
        workflow.freeze("WO-TRY", query={"flag": False}, changes={"state": "ok"})
        first = workflow.try_approve("WO-TRY")
        second = workflow.try_approve("WO-TRY")
        assert first.ok
        assert second.ok
        assert first.receipt.receipt_id == second.receipt.receipt_id
        assert first.to_dict()["receipt"]["request_id"] == "WO-TRY"

    def test_workflow_alias_module_and_outcome_export(self):
        import pysondb.workflow as workflow_alias
        from pysondb import ApprovalOutcome

        assert workflow_alias.ApprovalWorkflow is ApprovalWorkflow
        assert ApprovalOutcome(request_id="x", status="committed").ok is False


# ---------------------------------------------------------------------------
# K. Persistence, handles and public surface
# ---------------------------------------------------------------------------


class TestPersistenceAndSurface:
    def test_state_survives_new_handle(self, db_path):
        wf_a = ApprovalWorkflow(db_path)
        wf_a.submit("WO-PERSIST", query={"flag": False}, changes={"state": "ok"})
        wf_b = ApprovalWorkflow(db_path)
        ticket = wf_b.get_ticket("WO-PERSIST")
        assert ticket.status == "committed"
        assert ticket.receipt is not None
        assert wf_b.list_tickets(status="committed")[0].request_id == "WO-PERSIST"

    def test_alias_modules_and_package_exports(self):
        import pysondb
        import pysondb.approval as approval_alias
        import pysondb.workorder as workorder_alias

        assert pysondb.ApprovalWorkflow is ApprovalWorkflow
        assert pysondb.BatchConflictError is BatchConflictError
        assert workorder_alias.WorkOrderHandle is ApprovalWorkflow
        assert approval_alias.ApprovalManager is ApprovalWorkflow

    def test_grant_approval_records_decision(self, workflow):
        workflow.freeze("WO-GRANT", query={"flag": False}, changes={"state": "ok"})
        ticket = workflow.grant_approval("WO-GRANT", approver="reviewer-1")
        assert ticket.status == "approved"
        assert ticket.events[-1].type == "approval_granted"
        receipt = workflow.approve("WO-GRANT")
        assert receipt.request_id == "WO-GRANT"
