"""Scenario tests for the slice-based re-review entry point.

These tests encode the delivery story of GSB1109-PERSONAL-62516: the external
cabinet receives only a named sub-slice plus a credential (real ancestor
names, attributes, fixed depth, cross-slice node ids and same-name child
counts, but no ancestor text).  Every narrative clause is mapped to an
assertion here, and the first scenario is cross-checked against a full
``validify.validate`` run on the original document.
"""

import json

import pytest
from lxml import etree

import validify
from validify import slice_review
from validify.slice_review import (
    SliceCredential,
    reopen_receipt,
    review_slice,
    review_slices,
    validate_slice,
)

LIB_NS = "urn:gsb:library"
OTHER_NS = "urn:gsb:other"
LIB_ITEM = "{{{}}}item".format(LIB_NS)
LIB_SHELF = "{{{}}}shelf".format(LIB_NS)
LIB_ROOM = "{{{}}}room".format(LIB_NS)
OTHER_ROOM = "{{{}}}room".format(OTHER_NS)

CHANGE_AT = "2026-12-01T00:00:00+00:00"
ROOM_HISTORY = [
    {"attribute_name": "status", "value": "closed", "valid_to": CHANGE_AT},
    {"attribute_name": "status", "value": "lending", "valid_from": CHANGE_AT},
]


def permissive_ruleset(max_occurence=None):
    return {
        "element_content_optional": True,
        "element_children_optional": True,
        "optional_attributes": ["id", "due", "closed_at", "status", "note"],
        "obligatory_attributes": [],
        "optional_subelements": [],
        "obligatory_subelements": [],
        "max_occurence": max_occurence,
        "text_character_content_allowed": True,
        "tail_character_content_allowed": True,
        "allowed_values": [],
        "allowed_patterns": [],
        "allowed_datatypes": [],
        "attribute_def": [],
        "rule_conditions": [],
    }


def status_conditional_ruleset(required_attribute, status_value, room_tag=LIB_ROOM,
                               depth=2, max_occurence=None):
    ruleset = permissive_ruleset(max_occurence=max_occurence)
    ruleset["obligatory_attributes"] = [required_attribute]
    ruleset["rule_conditions"] = [
        {
            "text_values": [],
            "attribute_def": [],
            "reference_elements": [
                {
                    "element_name": room_tag,
                    "attribute_def": [
                        {"attribute_name": "status", "allowed_values": [status_value]}
                    ],
                    "preceding_elements": depth,
                }
            ],
        }
    ]
    return ruleset


def library_item_rules(max_occurence=9):
    """Independent cardinality rule plus the two mutually exclusive room rules."""
    return {
        LIB_ITEM: [
            permissive_ruleset(max_occurence=max_occurence),
            status_conditional_ruleset("due", "lending"),
            status_conditional_ruleset("closed_at", "closed"),
        ]
    }


def item_xml(item_id, **attributes):
    attribute_text = " ".join('{}="{}"'.format(name, value)
                              for name, value in attributes.items())
    return ('<lib:item xmlns:lib="{}" id="{}" {} />'.format(
        LIB_NS, item_id, attribute_text)).replace("  />", " />")


def shelf_credential(shelf_id, item_id, room_id, room_attributes, item_count,
                     cut_at=None, round_id=None, room_tag=LIB_ROOM,
                     shelf_tag=LIB_SHELF):
    credential = {
        "node_id": item_id,
        "name": "item",
        "namespace": LIB_NS,
        "same_name_children": item_count,
        "ancestors": [
            {"node_id": shelf_id, "name": shelf_tag.split("}")[-1],
             "namespace": etree.QName(shelf_tag).namespace,
             "attributes": {"id": shelf_id},
             "same_name_children": item_count},
            {"node_id": room_id, "name": "room",
             "namespace": etree.QName(room_tag).namespace,
             "attributes": room_attributes},
        ],
    }
    if cut_at is not None:
        credential["cut_at"] = cut_at
    if round_id is not None:
        credential["round_id"] = round_id
    return credential


SCENARIO1_XML = """<lib:library xmlns:lib="{lib}">
  <lib:room id="room-1" status="lending">
    <lib:shelf id="shelf-1">
      <lib:item id="item-1" due="2026-01-01" />
      <lib:item id="item-2" due="2026-01-02" />
      <lib:item id="item-3" />
      <lib:item id="item-4" due="2026-01-04" />
      <lib:item id="item-5" due="2026-01-05" />
      <lib:item id="item-6" due="2026-01-06" />
      <lib:item id="item-7" due="2026-01-07" />
      <lib:item id="item-8" due="2026-01-08" />
      <lib:item id="item-9" due="2026-01-09" />
      <lib:item id="item-10" due="2026-01-10" />
    </lib:shelf>
  </lib:room>
</lib:library>""".format(lib=LIB_NS)


def finding_ids(receipt_or_findings):
    findings = receipt_or_findings["findings"] if isinstance(receipt_or_findings, dict) \
        else receipt_or_findings
    return [finding["message_id"] for finding in findings]


class TestScenarioOneThirdItem:
    """Shelf with ten items; only the third slice is delivered, missing due."""

    def test_slice_reports_exactly_missing_due_and_over_limit(self):
        root = etree.fromstring(SCENARIO1_XML.encode("utf-8"))
        item_three = root.xpath('//lib:item[@id="item-3"]',
                                namespaces={"lib": LIB_NS})[0]
        credential = shelf_credential(
            "shelf-1", "item-3", "room-1", {"id": "room-1", "status": "lending"}, 10)

        receipt = review_slice(item_three, credential, library_item_rules(),
                                message_lang="en", log_to_console=False)

        assert receipt["status"] == "confirmed_violations"
        assert receipt["pending_checks"] == []
        ids = finding_ids(receipt)
        assert sorted(ids) == ["0004", "0007"]

        missing_due = next(f for f in receipt["findings"]
                           if f["message_id"] == "0004")
        over_limit = next(f for f in receipt["findings"]
                          if f["message_id"] == "0007")
        assert missing_due["attribute_name"] == "due"
        assert missing_due["node_id"] == "item-3"
        assert over_limit["occurrence_count"] == 10
        assert over_limit["max_occurence"] == 9
        assert over_limit["node_id"] == "item-3"
        assert receipt["element_path"] == "/room/shelf/item"
        assert all(f["node_id"] == "item-3" for f in receipt["findings"])

    def test_findings_match_full_validify_run_for_that_node(self):
        full_root = etree.fromstring(SCENARIO1_XML.encode("utf-8"))
        full_results = validify.validate(
            input_elementtree=etree.ElementTree(full_root),
            validation_rules=library_item_rules(),
            message_lang="en", log_to_console=False)

        assert len(full_results) == 11
        assert sum(1 for result in full_results if result["message_id"] == "0007") == 10
        assert sum(1 for result in full_results if result["message_id"] == "0004") == 1

        slice_root = etree.fromstring(SCENARIO1_XML.encode("utf-8"))
        item_three = slice_root.xpath('//lib:item[@id="item-3"]',
                                      namespaces={"lib": LIB_NS})[0]
        credential = shelf_credential(
            "shelf-1", "item-3", "room-1", {"status": "lending"}, 10)
        receipt = review_slice(item_three, credential, library_item_rules(),
                               message_lang="en", log_to_console=False)

        full_item_three = [result for result in full_results
                           if result["element_sourceline"] == item_three.sourceline]
        assert sorted((r["message_id"], r["message_text"]) for r in full_item_three) == sorted(
            (f["message_id"], f["message_text"]) for f in receipt["findings"])
        assert sorted(f["message_id"] for f in receipt["findings"]) == ["0004", "0007"]

    def test_validate_slice_returns_findings_list(self):
        credential = shelf_credential(
            "shelf-1", "item-3", "room-1", {"status": "lending"}, 10)
        findings = validate_slice(item_xml("item-3"), credential,
                                  library_item_rules(), message_lang="en",
                                  log_to_console=False)
        assert isinstance(findings, list)
        assert sorted(f["message_id"] for f in findings) == ["0004", "0007"]

    def test_short_by_one_level_makes_condition_false(self):
        credential = shelf_credential(
            "shelf-1", "item-3", "room-1", {"status": "lending"}, 10)
        credential["ancestors"] = credential["ancestors"][:1]

        receipt = review_slice(item_xml("item-3"), credential, library_item_rules(),
                               message_lang="en", log_to_console=False)

        assert receipt["pending_checks"] == []
        assert finding_ids(receipt) == ["0007"]
        skip_reasons = {trace["reason"] for trace in receipt["condition_trace"]
                        if trace["outcome"] == "skip"}
        assert "LEVEL_MISSING" in skip_reasons

    def test_wrong_ancestor_short_name_other_namespace_is_mismatch(self):
        rules = {
            LIB_ITEM: [
                permissive_ruleset(max_occurence=9),
                status_conditional_ruleset("due", "lending", room_tag=LIB_ROOM),
            ]
        }
        credential = shelf_credential(
            "shelf-1", "item-3", "room-other", {"status": "lending"}, 10,
            room_tag=OTHER_ROOM)
        receipt = review_slice(item_xml("item-3"), credential, rules,
                               message_lang="en", log_to_console=False)
        assert finding_ids(receipt) == ["0007"]
        assert any(trace["reason"] == "TAG_MISMATCH" for trace in receipt["condition_trace"])

    def test_explicit_sparse_level_certificate_resolves_fixed_depth(self):
        credential = {
            "node_id": "item-3",
            "name": "item",
            "namespace": LIB_NS,
            "same_name_children": 10,
            "ancestors": [
                {"node_id": "room-1", "name": "room", "namespace": LIB_NS,
                 "level": 2, "attributes": {"status": "lending"}},
            ],
        }
        receipt = review_slice(item_xml("item-3"), credential, library_item_rules(),
                               message_lang="en", log_to_console=False)
        assert sorted(finding_ids(receipt)) == ["0004", "0007"]

        credential_missing_level = {
            "node_id": "item-3",
            "same_name_children": 10,
            "ancestors": [
                {"node_id": "shelf-1", "name": "shelf", "namespace": LIB_NS, "level": 1},
            ],
        }
        receipt_short = review_slice(item_xml("item-3"), credential_missing_level,
                                     library_item_rules(), message_lang="en",
                                     log_to_console=False)
        assert finding_ids(receipt_short) == ["0007"]
        assert any(trace["reason"] == "LEVEL_MISSING"
                   for trace in receipt_short["condition_trace"])

    def test_existing_level_without_attribute_evidence_is_pending(self):
        credential = shelf_credential(
            "shelf-1", "item-3", "room-1", {"id": "room-1"}, 10)
        receipt = review_slice(item_xml("item-3"), credential, library_item_rules(),
                               message_lang="en", log_to_console=False)

        assert receipt["status"] == "pending_review"
        assert finding_ids(receipt) == ["0007"]
        reasons = {pending["reason"] for pending in receipt["pending_checks"]}
        assert reasons == {"ATTRIBUTE_UNEVIDENCED"}
        assert len(receipt["pending_checks"]) == 2
        coordinates = {(p["reference"]["level"], p["reference"]["node_id"],
                        p["reference"]["attribute_name"]) for p in receipt["pending_checks"]}
        assert coordinates == {(2, "room-1", "status")}

    @pytest.mark.parametrize("room_attributes", [
        {"status": None},
        {"status": ["lending", "closed"]},
        {},
    ])
    def test_attribute_evidence_markers_all_pending(self, room_attributes):
        credential = shelf_credential(
            "shelf-1", "item-3", "room-1", room_attributes, 10)
        if room_attributes == {}:
            credential["ancestors"][1]["unverified_attributes"] = ["status"]
        receipt = review_slice(item_xml("item-3"), credential, library_item_rules(),
                               message_lang="en", log_to_console=False)
        assert receipt["status"] == "pending_review"
        assert not any(f["message_id"] == "0004" for f in receipt["findings"])
        assert any(p["reference"]["attribute_name"] == "status"
                   for p in receipt["pending_checks"])

    def test_credential_class_and_package_exports(self):
        credential = SliceCredential.create(
            node_id="item-3", name="item", namespace=LIB_NS,
            same_name_children=10,
            ancestors=[{"node_id": "shelf-1", "name": "shelf", "namespace": LIB_NS},
                       {"node_id": "room-1", "name": "room", "namespace": LIB_NS,
                        "attributes": {"status": "lending"}}])
        receipt = review_slice(item_xml("item-3"), credential, library_item_rules(),
                              message_lang="en", log_to_console=False)
        assert sorted(finding_ids(receipt)) == ["0004", "0007"]
        assert hasattr(validify, "review_slice")
        assert hasattr(validify, "validate_slice")
        assert hasattr(validify, "reopen_receipt")
        import validify.slice_validation as alias_module
        assert alias_module.review_slice is slice_review.review_slice


class TestAmbiguousSharedRoomBatch:
    """Two same-room slices cut together; room is only known as lending or closed."""

    def _requests(self, room_attributes, room_id="room-mix", cut_at="2026-12-10T08:00:00Z",
                   round_id="batch-mix", counts=(10, 10)):
        slice_due_missing = item_xml("item-a", closed_at="2026-01-02")
        slice_closed_missing = item_xml("item-b", due="2026-01-01")
        credential_a = shelf_credential("shelf-mix", "item-a", room_id,
                                        room_attributes, counts[0], cut_at, round_id)
        credential_b = shelf_credential("shelf-mix", "item-b", room_id,
                                         room_attributes, counts[1], cut_at, round_id)
        return [(slice_due_missing, credential_a), (slice_closed_missing, credential_b)]

    def test_batch_does_not_guess_which_slice_has_the_defect(self):
        requests = self._requests({"status": ["lending", "closed"]})
        batch = review_slices(requests, library_item_rules(), message_lang="en",
                              log_to_console=False, batch_id="mix-batch")

        assert batch["status"] == "pending_review"
        assert batch["summary"]["confirmed_findings"] == 2
        assert batch["summary"]["pending_checks"] == 4
        assert sorted(f["message_id"] for f in batch["findings"]) == ["0007", "0007"]
        assert not any(f["message_id"] == "0004" for f in batch["findings"])

        group = batch["batch"]["groups"][0]
        assert group["slice_ids"] == ["item-a", "item-b"]
        assert group["candidate_values"] == ["lending", "closed"]
        assert group["ambiguous_culprit"] is True
        assert len(group["worlds"]) == 2

        lending_world = next(w for w in group["worlds"] if w["assignment"]["status"] == "lending")
        closed_world = next(w for w in group["worlds"] if w["assignment"]["status"] == "closed")
        assert lending_world["missing_attribute_classes"] == ["due"]
        assert lending_world["culprit_slice_ids"] == ["item-a"]
        assert closed_world["missing_attribute_classes"] == ["closed_at"]
        assert closed_world["culprit_slice_ids"] == ["item-b"]

        assert len(batch["batch"]["ambiguities"]) == 1
        ambiguity = batch["batch"]["ambiguities"][0]
        assert ambiguity["kind"] == "EXCLUSIVE_CONDITIONAL_DEFECT"
        assert ambiguity["world_culprits"] == [["item-a"], ["item-b"]]

    def test_unevidenced_room_attribute_derives_candidates_from_rules(self):
        requests = self._requests({"id": "room-mix"})
        for _, credential in requests:
            credential["ancestors"][1]["unverified_attributes"] = ["status"]
        batch = review_slices(requests, library_item_rules(), message_lang="en",
                              log_to_console=False)

        assert batch["status"] == "pending_review"
        group = batch["batch"]["groups"][0]
        assert group["evidence_state"] == "unevidenced"
        assert group["candidate_values"] == ["lending", "closed"]
        assert {world["assignment"]["status"] for world in group["worlds"]} == {
            "lending", "closed"}
        assert batch["summary"]["confirmed_findings"] == 2
        assert not any(f["message_id"] == "0004" for f in batch["findings"])

    def test_different_rooms_give_clean_reviewable_explanation(self):
        slice_due_missing = item_xml("item-a", closed_at="2026-01-02")
        slice_closed_missing = item_xml("item-b", due="2026-01-01")
        credential_a = shelf_credential(
            "shelf-a", "item-a", "room-closed", {"status": "closed"}, 3)
        credential_b = shelf_credential(
            "shelf-b", "item-b", "room-lending", {"status": "lending"}, 3)

        batch = review_slices(
            [(slice_due_missing, credential_a), (slice_closed_missing, credential_b)],
            library_item_rules(), message_lang="en", log_to_console=False)

        assert batch["status"] == "valid"
        assert batch["findings"] == []
        assert batch["pending_checks"] == []
        assert batch["batch"]["groups"] == []
        assert [receipt["status"] for receipt in batch["slices"]] == ["valid", "valid"]


class TestRoundsAndReopen:
    """Old closed round vs new lending round with time credentials."""

    def test_old_closed_round_reports_only_late_closed_at_missing(self):
        early = item_xml("old-early", due="d-1", closed_at="2026-11-20")
        late = item_xml("old-late", due="d-2")
        early_cred = shelf_credential(
            "shelf-old", "old-early", "room-hist", {"status": "closed"}, 2,
            cut_at="2026-11-20T10:00:00Z", round_id="old-round")
        late_cred = shelf_credential(
            "shelf-old", "old-late", "room-hist", {"status": "closed"}, 2,
            cut_at="2026-11-21T10:00:00Z", round_id="old-round")

        old_batch = review_slices(
            [(early, early_cred), (late, late_cred)], library_item_rules(),
            message_lang="en", log_to_console=False, batch_id="old-round-batch")

        assert old_batch["status"] == "confirmed_violations"
        assert old_batch["summary"]["confirmed_findings"] == 1
        finding = old_batch["findings"][0]
        assert finding["message_id"] == "0004"
        assert finding["attribute_name"] == "closed_at"
        assert finding["node_id"] == "old-late"

        reopened = reopen_receipt(old_batch)
        assert reopened["receipt_id"] != old_batch["receipt_id"]
        assert reopened["reopened_from"] == old_batch["receipt_id"]
        assert reopened["reopen_count"] == 1
        assert [f["message_id"] for f in reopened["findings"]] == ["0004"]
        assert reopened["findings"][0]["node_id"] == "old-late"

    def test_new_lending_round_with_time_credentials_reports_only_due(self):
        due_missing = item_xml("new-due-missing", closed_at="2026-12-02")
        closed_missing = item_xml("new-closed-missing", due="2026-12-02")

        def new_credential(node_id, cut_at):
            credential = shelf_credential(
                "shelf-new", node_id, "room-hist", {}, 2,
                cut_at=cut_at, round_id="new-round")
            credential["ancestors"][1]["attribute_history"] = ROOM_HISTORY
            return credential

        batch = review_slices(
            [(due_missing, new_credential("new-due-missing", "2026-12-05T09:00:00Z")),
             (closed_missing, new_credential("new-closed-missing", "2026-12-06T09:00:00Z"))],
            library_item_rules(), message_lang="en", log_to_console=False,
            batch_id="new-round-batch")

        assert batch["status"] == "confirmed_violations"
        assert batch["pending_checks"] == []
        assert [f["attribute_name"] for f in batch["findings"]
                if f["message_id"] == "0004"] == ["due"]
        assert batch["findings"][0]["node_id"] == "new-due-missing"

    def test_pending_receipt_reopens_with_concrete_evidence(self):
        credential = shelf_credential(
            "shelf-1", "item-3", "room-1", {"id": "room-1"}, 10)
        pending_receipt = review_slice(item_xml("item-3"), credential,
                                        library_item_rules(), message_lang="en",
                                        log_to_console=False)
        assert pending_receipt["status"] == "pending_review"

        reopened = reopen_receipt(
            pending_receipt,
            credential_updates={"ancestors": [
                {"node_id": "room-1", "attributes": {"status": "lending"}}]})

        assert reopened["reopened_from"] == pending_receipt["receipt_id"]
        assert reopened["status"] == "confirmed_violations"
        assert reopened["pending_checks"] == []
        assert sorted(f["message_id"] for f in reopened["findings"]) == ["0004", "0007"]
        assert next(f for f in reopened["findings"] if f["message_id"] == "0004")[
            "attribute_name"] == "due"
        json.dumps(reopened)


class TestBeforeAndAfterStatusChange:
    """Same room id, cuts straddling the real change: both defect classes report."""

    def test_early_closed_slice_and_late_lending_slice_both_reported(self):
        early = item_xml("early-closed-missing", due="2026-11-10")
        late = item_xml("late-due-missing", closed_at="2026-12-05")

        def timed_credential(node_id, cut_at):
            credential = shelf_credential(
                "shelf-change", node_id, "room-change", {}, 2,
                cut_at=cut_at, round_id="change-group")
            credential["ancestors"][1]["attribute_history"] = ROOM_HISTORY
            return credential

        batch = review_slices(
            [(early, timed_credential("early-closed-missing", "2026-11-15T09:00:00Z")),
             (late, timed_credential("late-due-missing", "2026-12-05T09:00:00Z"))],
            library_item_rules(), message_lang="en", log_to_console=False)

        assert batch["status"] == "confirmed_violations"
        assert batch["pending_checks"] == []
        assert batch["batch"]["groups"] == []
        by_slice = {}
        for finding in batch["findings"]:
            if finding["message_id"] == "0004":
                by_slice[finding["node_id"]] = finding["attribute_name"]
        assert by_slice == {"early-closed-missing": "closed_at",
                            "late-due-missing": "due"}

        early_receipt = batch["slices"][0]
        late_receipt = batch["slices"][1]
        resolved_early = [t for t in early_receipt["condition_trace"]
                          if t.get("attribute_name") == "status" and t["outcome"] == "satisfied"]
        resolved_late = [t for t in late_receipt["condition_trace"]
                         if t.get("attribute_name") == "status" and t["outcome"] == "satisfied"]
        assert resolved_early[0]["value"] == "closed"
        assert resolved_late[0]["value"] == "lending"

    def test_history_without_cut_time_stays_pending(self):
        credential = shelf_credential(
            "shelf-change", "item-x", "room-change", {}, 2)
        credential["ancestors"][1]["attribute_history"] = ROOM_HISTORY
        receipt = review_slice(item_xml("item-x"), credential, library_item_rules(),
                               message_lang="en", log_to_console=False)
        assert receipt["status"] == "pending_review"
        assert any(p["reason"] in {"ATTRIBUTE_UNEVIDENCED", "ATTRIBUTE_AMBIGUOUS"}
                   for p in receipt["pending_checks"])


class TestPlainLocalNameRules:
    """The conventional no-namespace rule shape must work through the same entry."""

    def test_plain_names_scenario_one(self):
        rules = {
            "item": [
                permissive_ruleset(max_occurence=9),
                status_conditional_ruleset("due", "lending", room_tag="room"),
                status_conditional_ruleset("closed_at", "closed", room_tag="room"),
            ]
        }
        plain_slice = '<item id="item-3" />'
        credential = {
            "node_id": "item-3",
            "same_name_children": 10,
            "ancestors": [
                {"node_id": "shelf-1", "name": "shelf", "same_name_children": 10},
                {"node_id": "room-1", "name": "room", "attributes": {"status": "lending"}},
            ],
        }
        receipt = review_slice(plain_slice, json.dumps(credential), rules,
                               message_lang="en", log_to_console=False)
        assert sorted(finding_ids(receipt)) == ["0004", "0007"]
        assert receipt["element_path"] == "/room/shelf/item"

    def test_plain_name_vs_namespaced_credential_stays_separated(self):
        rules = {
            "item": [status_conditional_ruleset("due", "lending", room_tag="room")],
        }
        credential = {
            "node_id": "item-3",
            "ancestors": [
                {"node_id": "shelf-1", "name": "shelf"},
                {"node_id": "room-1", "name": "room", "namespace": LIB_NS,
                 "attributes": {"status": "lending"}},
            ],
        }
        receipt = review_slice('<item id="item-3" />', credential, rules,
                               message_lang="en", log_to_console=False)
        assert receipt["status"] == "valid"
        assert any(trace["reason"] == "TAG_MISMATCH"
                   for trace in receipt["condition_trace"])


class TestLegacyWholeRollUntouched:
    """The old validate entry keeps its existing receipts and test expectations."""

    def test_legacy_max_occurrence_receipt_unchanged(self):
        result = validify.validate(
            "validify/tests/test_rule_max_occurence.xml",
            validation_rules=validify.compile_test_rules(),
            log_to_console=False)
        assert len(result) == 3
        assert [entry["message_id"] for entry in result] == ["0007", "0007", "0007"]

    def test_legacy_obligatory_attributes_receipt_unchanged(self):
        result = validify.validate(
            "validify/tests/test_rule_obligatory_attributes.xml",
            validation_rules=validify.compile_test_rules(),
            log_to_console=False)
        assert len(result) == 1
        assert result[0]["message_id"] == "0004"

    def test_slice_receipt_is_json_serializable(self):
        credential = shelf_credential(
            "shelf-1", "item-3", "room-1", {"status": "lending"}, 10)
        receipt = review_slice(item_xml("item-3"), credential, library_item_rules(),
                               message_lang="en", log_to_console=False)
        encoded = json.dumps(receipt)
        assert "item-3" in encoded
        reopened = json.loads(encoded)
        assert reopened["receipt_id"] == receipt["receipt_id"]
