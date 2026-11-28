"""Tests for offline purchase-order sign-off checks."""

# ruff: noqa: PLR2004, S311

from __future__ import annotations

import itertools
import json
import random

import pytest

from pyzotero._signoff import (
    Answer,
    Attachment,
    BranchClause,
    CitationRecord,
    Export,
    PurchaseOrder,
    Receipt,
    Scope,
    SignOffCheck,
    SignOffInputError,
    check_sign_off,
    format_result,
    result_json,
)

S = Scope("server-1", "user", "42", "batch-7")
OLD = Scope("old-server", "group", "11", "old-batch-3")
TARGET = Scope("target-server", "user", "22", "target-batch-5")


def scope(scope_obj=S):
    return scope_obj.as_dict()


def citation(key, *, target=(), attachments=(), complete=False, scope_obj=S):
    """Build a citation record with the given evidence."""
    return CitationRecord.from_dict(
        {
            "key": key,
            "scope": scope(scope_obj),
            "target_tags": list(target),
            "attachments": list(attachments),
            "attachments_complete": complete,
        }
    )


def receipt(keys, hits, *, scope_obj=S, id=None):
    return Receipt.from_dict(
        {"keys": list(keys), "hits": hits, "scope": scope(scope_obj), "id": id}
    )


def order(**kwargs):
    payload = {"scope": scope()}
    payload.update(kwargs)
    return PurchaseOrder.from_dict(payload)


class TestFirstWorkedExample:
    """Three paired receipts determine P, Q, R and T exactly."""

    def check(self):
        check = SignOffCheck(
            order=order(
                required=["P", "Q", "R", "T"],
                checkable=["P", "Q", "R", "T"],
                quota=0,
            )
        )
        check.add_receipt(receipt(["P", "Q"], 1))
        check.add_receipt(receipt(["Q", "R"], 1))
        check.add_receipt(receipt(["P", "R", "T"], 1))
        check.add_citation(citation("P", complete=False))
        check.add_citation(citation("Q", target=["已编目"], complete=False))
        check.add_citation(citation("R", complete=False))
        check.add_citation(citation("T", target=["已编目"], complete=False))
        return check

    def test_old_hits_are_forced_to_q_and_t(self):
        result = self.check().resolve()
        assert result.statuses["P"]["old_hit"] == "false"
        assert result.statuses["Q"]["old_hit"] == "true"
        assert result.statuses["R"]["old_hit"] == "false"
        assert result.statuses["T"]["old_hit"] == "true"

    def test_signable_without_questions(self):
        result = self.check().resolve()
        assert result.verdict == "signable"
        assert result.next_key is None
        assert result.blockers == ()

    def test_single_citation_with_several_tagged_attachments_counts_once(self):
        check = SignOffCheck(order=order(required=["P"], checkable=["P"], quota=0))
        check.add_citation(
            citation(
                "P",
                complete=True,
                attachments=[
                    {"key": "a1", "tags": ["测绘"]},
                    {"key": "a2", "tags": ["测绘"]},
                ],
            )
        )
        check.add_receipt(receipt(["P"], 1))
        result = check.resolve()
        assert result.statuses["P"]["old_hit"] == "true"


class TestSecondWorkedExample:
    """A branch on S selects either A or B; two answers must be enough."""

    def fresh(self, quota=2):
        check = SignOffCheck(
            order=order(
                branches=[{"main": "S", "if_hit": "A", "if_miss": "B"}],
                checkable=["S", "A", "B"],
                quota=quota,
            )
        )
        for key in "SAB":
            check.add_citation(citation(key, complete=False))
        return check

    def test_first_question_is_the_main(self):
        result = self.fresh().resolve()
        assert result.verdict == "pending"
        assert result.next_key == "S"
        assert result.can_guarantee is True
        assert result.worst_case_questions == 2

    def test_hit_branch_asks_a_then_blocks_on_a_hit(self):
        check = self.fresh()
        after_s = check.answer("S", True)
        assert after_s.next_key == "A"
        after_a = check.answer("A", True)
        assert after_a.verdict == "blocked"
        assert after_a.blockers == ("A",)
        assert after_a.next_key is None

    def test_hit_branch_signs_on_a_miss(self):
        check = self.fresh()
        check.answer("S", True)
        result = check.answer("A", False)
        assert result.verdict == "signable"

    def test_miss_branch_asks_b(self):
        check = self.fresh()
        assert check.answer("S", False).next_key == "B"
        assert check.answer("B", True).verdict == "blocked"
        check2 = self.fresh()
        check2.answer("S", False)
        assert check2.answer("B", False).verdict == "signable"

    def test_quota_one_cannot_guarantee_and_says_so(self):
        result = self.fresh(quota=1).resolve()
        assert result.verdict == "pending"
        assert result.can_guarantee is False
        assert "No guaranteed plan fits" in result.notes[0]

    def test_closing_answers_name_a_one_question_route(self):
        check = SignOffCheck(
            order=order(
                branches=[{"main": "S", "if_hit": "A", "if_miss": "B"}],
                checkable=["S", "A", "B"],
                quota=1,
            )
        )
        for key in "SAB":
            check.add_citation(citation(key, complete=False))
        check.add_receipt(receipt(["S"], 1))
        result = check.resolve()
        assert result.next_key == "A"
        assert result.closing_answers == ("A",)

    def test_insufficient_quota_still_names_possible_blockers(self):
        check = self.fresh(quota=1)
        check.add_receipt(receipt(["S"], 1))
        result = check.resolve()
        assert result.verdict == "pending"
        assert result.possible_blockers == ("A",)

    def test_a_known_hit_branch_costs_one_question(self):
        check = self.fresh()
        check.add_receipt(receipt(["S"], 1))
        result = check.resolve()
        assert result.next_key == "A"
        assert result.worst_case_questions == 1

    def test_past_batch_answers_are_not_used_to_close(self):
        check = self.fresh()
        check.add_answer(Answer("S", True, TARGET))
        check.add_answer(Answer("A", False, TARGET))
        result = check.resolve()
        assert result.verdict == "pending"
        assert result.next_key == "S"
        assert len(result.ignored_evidence) == 2


class TestTargetCondition:
    def test_attachment_tag_does_not_satisfy_target_condition(self):
        check = SignOffCheck(order=order(required=["X"], checkable=["X"]))
        check.add_citation(
            citation(
                "X",
                complete=True,
                attachments=[{"key": "a", "tags": ["已编目"]}],
            )
        )
        result = check.resolve()
        assert result.statuses["X"]["target_selected"] == "false"

    def test_citation_tag_selects_without_attachments(self):
        check = SignOffCheck(order=order(required=["X"], checkable=["X"]))
        check.add_citation(citation("X", target=["已编目"]))
        result = check.resolve()
        assert result.statuses["X"]["target_selected"] == "true"

    def test_old_hit_scanned_only_from_attachments(self):
        check = SignOffCheck(order=order(required=["X"], checkable=["X"]))
        check.add_citation(citation("X", target=[], complete=False))
        assert check.resolve().statuses["X"]["old_hit"] == "unknown"

    def test_incomplete_attachment_list_with_a_tag_is_a_hit(self):
        check = SignOffCheck(order=order(required=["X"], checkable=["X"]))
        check.add_citation(
            citation(
                "X",
                complete=False,
                attachments=[{"key": "a", "tags": ["测绘"]}],
            )
        )
        assert check.resolve().statuses["X"]["old_hit"] == "true"


class TestConflicts:
    def test_answers_hit_and_miss_conflict(self):
        check = SignOffCheck(order=order(required=["P"], checkable=["P"]))
        check.add_answer(Answer("P", True, S))
        check.add_answer(Answer("P", False, S))
        result = check.resolve()
        assert result.verdict == "pending"
        assert any(c.kind == "answer" for c in result.conflicts)

    def test_conflict_names_both_materials(self):
        check = SignOffCheck(order=order(required=["P"], checkable=["P"]))
        check.add_export(
            Export.from_dict(
                {
                    "scope": scope(),
                    "id": "first",
                    "citations": [
                        {
                            "key": "P",
                            "target_tags": [],
                            "attachments": [{"key": "a", "tags": ["测绘"]}],
                            "attachments_complete": True,
                        }
                    ],
                }
            )
        )
        check.add_export(
            Export.from_dict(
                {
                    "scope": scope(),
                    "id": "second",
                    "citations": [
                        {
                            "key": "P",
                            "target_tags": ["已编目"],
                            "attachments": [{"key": "a", "tags": ["测绘"]}],
                            "attachments_complete": True,
                        }
                    ],
                }
            )
        )
        conflict = check.resolve().conflicts[0]
        assert conflict.kind == "export"
        assert conflict.materials == ("export first", "export second")

    def test_receipts_that_cannot_all_hold_are_listed(self):
        check = SignOffCheck(order=order(required=["P", "Q"], checkable=["P"]))
        check.add_receipt(receipt(["P", "Q"], 0, id="r1"))
        check.add_receipt(receipt(["P", "Q"], 2, id="r2"))
        result = check.resolve()
        assert result.verdict == "pending"
        conflict = result.conflicts[0]
        assert set(conflict.materials) == {"receipt r1", "receipt r2"}

    def test_conflict_keeps_order_pending_even_with_a_plan(self):
        check = SignOffCheck(order=order(required=["X"], checkable=["X"], quota=1))
        check.add_citation(citation("X", complete=False))
        check.add_receipt(receipt(["X"], 0, id="a"))
        check.add_receipt(receipt(["X"], 1, id="b"))
        result = check.resolve()
        assert result.verdict == "pending"
        assert result.next_key is None


class TestUnrelatedReceipts:
    def test_hundreds_of_groups_are_audited_without_opening_items(self):
        check = SignOffCheck(order=order(required=["X"], checkable=["X"]))
        check.add_citation(citation("X", complete=False))
        for index in range(400):
            check.add_receipt(receipt([f"U{index}a", f"U{index}b"], index % 2))
        result = check.resolve()
        assert result.verdict == "pending"
        assert result.conflicts == ()

    def test_a_contradiction_among_unrelated_groups_is_reported(self):
        check = SignOffCheck(order=order(required=["X"], checkable=["X"]))
        check.add_citation(citation("X", complete=False))
        check.add_receipt(receipt(["Ua", "Ub"], 0, id="ok"))
        check.add_receipt(receipt(["Ua", "Ub"], 2, id="bad"))
        result = check.resolve()
        assert result.verdict == "pending"
        assert len(result.conflicts) == 1
        assert result.conflicts[0].keys == ("Ua", "Ub")

    def test_unrelated_receipts_do_not_establish_a_hit(self):
        check = SignOffCheck(order=order(required=["X"], checkable=["X"]))
        check.add_receipt(receipt(["X", "Y"], 1))
        assert "Y" not in check.resolve().statuses


class TestScopes:
    def test_old_and_target_scopes_are_separate(self):
        order_obj = PurchaseOrder.from_dict(
            {
                "required": ["P"],
                "checkable": ["P"],
                "quota": 0,
                "old_scope": scope(OLD),
                "target_scope": scope(TARGET),
            }
        )
        check = SignOffCheck(order=order_obj)
        check.add_export(
            Export.from_dict(
                {
                    "scope": scope(OLD),
                    "role": "old",
                    "citations": [
                        {
                            "key": "P",
                            "attachments": [{"key": "a", "tags": ["测绘"]}],
                            "attachments_complete": True,
                        }
                    ],
                }
            )
        )
        check.add_export(
            Export.from_dict(
                {
                    "scope": scope(TARGET),
                    "role": "target",
                    "citations": [{"key": "P", "target_tags": []}],
                }
            )
        )
        result = check.resolve()
        assert result.verdict == "blocked"
        assert result.blockers == ("P",)

    def test_export_role_cannot_bypass_its_scope(self):
        order_obj = PurchaseOrder.from_dict(
            {
                "required": ["P"],
                "checkable": ["P"],
                "old_scope": scope(OLD),
                "target_scope": scope(TARGET),
            }
        )
        check = SignOffCheck(order=order_obj)
        wrong = Scope(TARGET.server, TARGET.library_type, TARGET.library_id, "other")
        check.add_export(
            Export.from_dict(
                {
                    "scope": scope(wrong),
                    "role": "target",
                    "citations": [{"key": "P", "target_tags": ["已编目"]}],
                }
            )
        )
        assert check.resolve().statuses["P"]["target_selected"] == "unknown"

    def test_receipt_from_another_library_is_ignored(self):
        check = SignOffCheck(order=order(required=["P"], checkable=["P"]))
        check.add_receipt(receipt(["P"], 1, scope_obj=Scope("x", "user", "9", "7")))
        result = check.resolve()
        assert result.statuses["P"]["old_hit"] == "unknown"
        assert len(result.ignored_evidence) == 1

    def test_target_library_answer_cannot_close_an_old_search_hit(self):
        order_obj = PurchaseOrder.from_dict(
            {
                "required": ["P"],
                "checkable": ["P"],
                "quota": 1,
                "old_scope": scope(OLD),
                "target_scope": scope(TARGET),
            }
        )
        check = SignOffCheck(order=order_obj)
        check.add_export(
            Export.from_dict(
                {
                    "scope": scope(TARGET),
                    "role": "target",
                    "citations": [{"key": "P", "target_tags": []}],
                }
            )
        )
        check.add_answer(Answer("P", True, TARGET))
        result = check.resolve()
        assert result.verdict == "pending"
        assert result.next_key == "P"
        assert len(result.ignored_evidence) == 1

    def test_unrelated_receipt_contradicts_a_known_old_hit(self):
        check = SignOffCheck(order=order(required=["P"], checkable=["P"]))
        check.add_citation(
            citation(
                "U",
                complete=True,
                attachments=[{"key": "u1", "tags": ["测绘"]}],
            )
        )
        check.add_receipt(receipt(["U"], 0, id="bad-receipt"))
        result = check.resolve()
        assert result.verdict == "pending"
        assert result.conflicts[0].keys == ("U",)

    def test_conflicting_exports_are_reported(self):
        check = SignOffCheck(order=order(required=["P"], checkable=["P"]))
        check.add_citation(
            citation(
                "P",
                complete=True,
                attachments=[{"key": "a", "tags": ["测绘"]}],
            )
        )
        check.add_citation(citation("P", complete=True, attachments=[]))
        result = check.resolve()
        assert result.verdict == "pending"
        assert any(c.kind == "export" for c in result.conflicts)


class TestInputs:
    def test_raw_mapping_entry_point(self):
        result = check_sign_off(
            {
                "order": {
                    "required": ["P"],
                    "checkable": ["P"],
                    "quota": 0,
                    "scope": scope(),
                },
                "exports": [
                    {
                        "scope": scope(),
                        "citations": [
                            {
                                "key": "P",
                                "target_tags": ["已编目"],
                                "attachments": [],
                                "attachments_complete": False,
                            }
                        ],
                    }
                ],
            }
        )
        assert result.verdict == "signable"

    def test_missing_order_is_an_input_error(self):
        with pytest.raises(SignOffInputError):
            SignOffCheck.from_dict({"receipts": []})

    def test_bad_receipt_count_is_an_input_error(self):
        with pytest.raises(SignOffInputError):
            Receipt.from_dict({"keys": ["P"], "hits": 2, "scope": scope()})

    def test_json_helpers(self):
        result = check_sign_off(
            {
                "order": {
                    "required": ["P"],
                    "checkable": ["P"],
                    "quota": 0,
                    "scope": scope(),
                },
                "exports": [
                    {
                        "scope": scope(),
                        "citations": [{"key": "P", "target_tags": ["已编目"]}],
                    }
                ],
            }
        )
        assert json.loads(result_json(result))["verdict"] == "signable"
        assert "Verdict: signable" in format_result(result)

    def test_dataclass_constructors(self):
        check = SignOffCheck(
            order=PurchaseOrder(
                required=("P",),
                checkable=("P",),
                quota=0,
                scope=S,
            )
        )
        check.add_citation(
            CitationRecord(
                key="P",
                scope=S,
                target_tags=("已编目",),
                attachments=(Attachment("a", ("测绘",)),),
                attachments_complete=True,
            )
        )
        result = check.resolve()
        assert result.verdict == "signable"


class TestSolverProperties:
    """Random small orders, compared with exhaustive enumeration."""

    @staticmethod
    def _completions(keys, receipts):
        for values in itertools.product((False, True), repeat=len(keys)):
            assignment = dict(zip(keys, values, strict=True))
            if all(
                sum(1 for key in keyset if assignment[key]) == hits
                for keyset, hits in receipts
            ):
                yield assignment

    @classmethod
    def _verdict(cls, keys, required, branches, receipts, target, exported):
        completions = list(cls._completions(keys, receipts))
        if not completions:
            # Contradictory receipts leave the order pending for a human.
            return "pending"
        no_block = block = False
        for assignment in completions:
            for combo in itertools.product((False, True), repeat=len(branches)):
                if any(
                    assignment[branch["main"]] != value
                    for branch, value in zip(branches, combo, strict=True)
                ):
                    continue
                needed = list(required)
                for branch, value in zip(branches, combo, strict=True):
                    needed.append(branch["if_hit"] if value else branch["if_miss"])
                case_no_block = True
                case_block = False
                for key in needed:
                    if not assignment[key]:
                        continue
                    if exported[key]:
                        if not target[key]:
                            case_no_block = False
                            case_block = True
                    else:
                        case_block = True
                no_block |= case_no_block
                block |= case_block
        if not no_block:
            return "blocked"
        if not block:
            return "signable"
        return "pending"

    def test_random_orders_match_exhaustive_search(self):
        random.seed(20261127)
        for _ in range(300):
            keys = [f"K{i}" for i in range(4)]
            required = random.sample(keys, random.randint(0, 2))
            branches = (
                [{"main": "K0", "if_hit": "K1", "if_miss": "K2"}]
                if random.random() < 0.6
                else []
            )
            receipts = [
                (keyset, random.randint(0, len(keyset)))
                for keyset in (
                    random.sample(keys, random.randint(1, 3))
                    for _ in range(random.randint(0, 2))
                )
            ]
            exported = {key: random.random() < 0.6 for key in keys}
            target = {key: random.random() < 0.5 for key in keys}
            expected = self._verdict(
                keys, required, branches, receipts, target, exported
            )
            check = SignOffCheck(
                order=PurchaseOrder(
                    required=tuple(required),
                    branches=tuple(
                        BranchClause(b["main"], b["if_hit"], b["if_miss"])
                        for b in branches
                    ),
                    checkable=tuple(keys),
                    scope=S,
                )
            )
            for key in keys:
                if exported[key]:
                    check.add_citation(
                        citation(key, target=("已编目",) if target[key] else ())
                    )
            for keyset, hits in receipts:
                check.add_receipt(receipt(keyset, hits))
            assert check.resolve().verdict == expected
