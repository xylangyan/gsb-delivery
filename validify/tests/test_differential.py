"""Tests for the offline differential validation entry point.

These tests drive the tiny catalog sample in ``validify/diff_catalog`` through
the exact scenario described in GSB1109-PERSONAL-60171:

* Jia branch starts with a single catalog item A; adding same-type B makes the
  real max-occurrence rule raise excess hints on BOTH A (old sibling) and B.
* Reordering A/B and switching the message language keeps the same stable
  hint identity (only line / positional XPath / display text change).
* Moving B into the empty Yi branch withdraws both excess hints while the
  persistent Jia attribute error remains.
* Original content edits (attribute value + title text) are detected and the
  affected hint is revoked.
* A same-local-name element moved from another namespace is identified by its
  real complete Clark element name.
* Incremental domain-scoped re-evaluation agrees with full ``validate`` on the
  small sample.
"""

import json
import subprocess
import sys

import pytest
from lxml import etree

import validify
from validify.differential import (
    validate_diff,
    build_node_index,
    detect_changes,
    finding_key,
    positional_xpath,
    render_diff_report,
    load_rules_from_path,
)
from validify.diff_catalog import (
    SAMPLE_DIR,
    VERSION_FILES,
    build_catalog_rules,
    CATALOG_NAMESPACE,
    LEGACY_NAMESPACE,
    CATALOG_ITEM_TAG,
    LEGACY_CATALOG_ITEM_TAG,
    BRANCH_TAG,
    ITEM_A_REGISTRATION,
    ITEM_B_REGISTRATION,
    ITEM_NS_MOVE_REGISTRATION,
    BRANCH_JIA_REGISTRATION,
    BRANCH_YI_REGISTRATION,
    RULE_ID_MAX_ONE_ITEM_PER_BRANCH,
    RULE_ID_BRANCH_STATUS_ENUM,
)
from validify.diff_catalog.demo import run_demo


RULES = build_catalog_rules()
REPO_ROOT = SAMPLE_DIR.parents[1]


def line_of(path, registration):
    """Return the source line of the element carrying ``registration``."""

    tree = etree.parse(str(path))
    for element in tree.iter():
        if element.get("reg-no") == registration:
            return element.sourceline
    raise AssertionError("registration {0} not found in {1}".format(registration, path))


def run_transition(old_key, new_key, old_lang="de", new_lang="de", mode="full"):
    return validate_diff(
        VERSION_FILES[old_key], VERSION_FILES[new_key], RULES,
        old_lang=old_lang, new_lang=new_lang, mode=mode,
    )


def signatures(report, bucket):
    return sorted(
        (entry["rule_id"], entry["message_id"], entry["registration"], entry["constraint_name"])
        for entry in report[bucket]
    )


def test_full_validate_is_the_real_oracle_for_v0():
    """The ordinary full entry produces exactly the persistent Jia attribute error."""

    results = validify.validate(
        input_file=str(VERSION_FILES["v0"]), validation_rules=RULES,
        message_lang="de", log_to_console=False, registration_attribute="reg-no",
    )
    assert len(results) == 1
    finding = results[0]
    assert finding["message_id"] == "0012"
    assert finding["rule_id"] == RULE_ID_BRANCH_STATUS_ENUM
    assert finding["node_registration"] == BRANCH_JIA_REGISTRATION
    assert finding["attribute_name"] == "catalog-status"
    assert finding["element_name"] == BRANCH_TAG
    assert finding["element_sourceline"] == line_of(VERSION_FILES["v0"], BRANCH_JIA_REGISTRATION)

    # Without the new optional parameter the classic entry behaves as before.
    classic = validify.validate(
        input_file=str(VERSION_FILES["v0"]), validation_rules=RULES,
        message_lang="de", log_to_console=False,
    )
    assert len(classic) == 1
    assert "node_registration" not in classic[0]


def test_v0_to_v1_add_b_flags_old_a_too():
    """Adding same-type B under Jia raises 0007 on every sibling, including old A."""

    v1_full = validify.validate(
        input_file=str(VERSION_FILES["v1"]), validation_rules=RULES,
        message_lang="de", log_to_console=False, registration_attribute="reg-no",
    )
    excess = [f for f in v1_full if f["message_id"] == "0007"]
    assert sorted(f["node_registration"] for f in excess) == [
        ITEM_A_REGISTRATION, ITEM_B_REGISTRATION]
    assert all(f["rule_id"] == RULE_ID_MAX_ONE_ITEM_PER_BRANCH for f in excess)
    assert all(f["element_name"] == CATALOG_ITEM_TAG for f in excess)

    report = run_transition("v0", "v1")
    assert report["summary"]["previous_count"] == 1
    assert report["summary"]["current_count"] == 3
    assert signatures(report, "added") == sorted([
        (RULE_ID_MAX_ONE_ITEM_PER_BRANCH, "0007", ITEM_A_REGISTRATION, None),
        (RULE_ID_MAX_ONE_ITEM_PER_BRANCH, "0007", ITEM_B_REGISTRATION, None),
    ])
    assert signatures(report, "revoked") == []
    assert signatures(report, "persisted") == [
        (RULE_ID_BRANCH_STATUS_ENUM, "0012", BRANCH_JIA_REGISTRATION, "catalog-status"),
    ]

    added_by_reg = {entry["registration"]: entry for entry in report["added"]}
    assert added_by_reg[ITEM_A_REGISTRATION]["location"]["sourceline"] == \
        line_of(VERSION_FILES["v1"], ITEM_A_REGISTRATION)
    assert added_by_reg[ITEM_B_REGISTRATION]["location"]["sourceline"] == \
        line_of(VERSION_FILES["v1"], ITEM_B_REGISTRATION)
    assert added_by_reg[ITEM_A_REGISTRATION]["location"]["xpath_positional"].endswith("catalogItem[1]")
    assert added_by_reg[ITEM_B_REGISTRATION]["location"]["xpath_positional"].endswith("catalogItem[2]")


def test_v1_to_v2_reorder_and_language_switch_are_not_new():
    """Swap A/B and switch de->en: identity persists; only line/XPath/text change."""

    report = run_transition("v1", "v2", old_lang="de", new_lang="en")
    assert report["summary"]["added_count"] == 0
    assert report["summary"]["revoked_count"] == 0
    assert report["summary"]["persisted_count"] == 3

    persisted_by_reg = {entry["registration"]: entry for entry in report["persisted"]}

    entry_a = persisted_by_reg[ITEM_A_REGISTRATION]
    assert entry_a["message_id"] == "0007"
    assert entry_a["position_changed"] is True
    assert entry_a["message_text_changed"] is True
    assert entry_a["old"]["location"]["sourceline"] == line_of(VERSION_FILES["v1"], ITEM_A_REGISTRATION)
    assert entry_a["new"]["location"]["sourceline"] == line_of(VERSION_FILES["v2"], ITEM_A_REGISTRATION)
    assert entry_a["old"]["location"]["xpath_positional"].endswith("catalogItem[1]")
    assert entry_a["new"]["location"]["xpath_positional"].endswith("catalogItem[2]")
    assert "mal vorhanden" in entry_a["old"]["finding"]["message_text"]
    assert "occurs 2 times" in entry_a["new"]["finding"]["message_text"]

    entry_b = persisted_by_reg[ITEM_B_REGISTRATION]
    assert entry_b["old"]["location"]["xpath_positional"].endswith("catalogItem[2]")
    assert entry_b["new"]["location"]["xpath_positional"].endswith("catalogItem[1]")
    assert entry_b["position_changed"] is True

    # The persistent attribute error only changes display language, not position.
    entry_status = persisted_by_reg[BRANCH_JIA_REGISTRATION]
    assert entry_status["message_id"] == "0012"
    assert entry_status["position_changed"] is False
    assert entry_status["message_text_changed"] is True
    assert "zulässigen Werten" in entry_status["old"]["finding"]["message_text"]
    assert "required value" in entry_status["new"]["finding"]["message_text"]


def test_v2_to_v3_move_b_to_empty_yi_revokes_both_excess():
    """Moving B to empty Yi removes both excess hints; Jia attribute error stays."""

    v3_results = validify.validate(
        input_file=str(VERSION_FILES["v3"]), validation_rules=RULES,
        message_lang="en", log_to_console=False, registration_attribute="reg-no",
    )
    assert len(v3_results) == 1
    assert v3_results[0]["message_id"] == "0012"
    assert v3_results[0]["node_registration"] == BRANCH_JIA_REGISTRATION

    new_index = build_node_index(etree.parse(str(VERSION_FILES["v3"])), "reg-no")
    assert new_index["nodes"][ITEM_A_REGISTRATION]["domain_key"] == "reg:" + BRANCH_JIA_REGISTRATION
    assert new_index["nodes"][ITEM_B_REGISTRATION]["domain_key"] == "reg:" + BRANCH_YI_REGISTRATION

    report = run_transition("v2", "v3", old_lang="en", new_lang="en")
    assert signatures(report, "added") == []
    assert signatures(report, "revoked") == sorted([
        (RULE_ID_MAX_ONE_ITEM_PER_BRANCH, "0007", ITEM_A_REGISTRATION, None),
        (RULE_ID_MAX_ONE_ITEM_PER_BRANCH, "0007", ITEM_B_REGISTRATION, None),
    ])
    assert signatures(report, "persisted") == [
        (RULE_ID_BRANCH_STATUS_ENUM, "0012", BRANCH_JIA_REGISTRATION, "catalog-status"),
    ]
    assert [f["message_id"] for f in report["current_findings"]] == ["0012"]

    revoked_by_reg = {entry["registration"]: entry for entry in report["revoked"]}
    assert revoked_by_reg[ITEM_B_REGISTRATION]["location"]["sourceline"] == \
        line_of(VERSION_FILES["v2"], ITEM_B_REGISTRATION)


def test_v3_to_v4_content_change_revokes_attribute_error():
    """Original content edits are detected and the corrected attribute hint disappears."""

    v4_results = validify.validate(
        input_file=str(VERSION_FILES["v4_content"]), validation_rules=RULES,
        message_lang="de", log_to_console=False, registration_attribute="reg-no",
    )
    assert v4_results == []

    report = run_transition("v3", "v4_content", old_lang="en", new_lang="de")
    assert report["summary"]["current_count"] == 0
    assert signatures(report, "revoked") == [
        (RULE_ID_BRANCH_STATUS_ENUM, "0012", BRANCH_JIA_REGISTRATION, "catalog-status"),
    ]

    change_index = {change["registration"]: change for change in report["changes"]
                    if "registration" in change}
    assert "attributes_changed" in change_index[BRANCH_JIA_REGISTRATION]["aspects"]
    assert "content_changed" in change_index[ITEM_A_REGISTRATION]["aspects"]
    domain_sequence_changes = [
        change for change in report["changes"]
        if change["change"] == "domain_child_order_or_membership_changed"
    ]
    assert domain_sequence_changes == []  # membership/order unchanged, only content edited


def test_namespace_move_uses_real_complete_element_name():
    """Same local name from another namespace must be matched/reported as full Clark name."""

    before_tree = etree.parse(str(VERSION_FILES["ns_before"]))
    after_tree = etree.parse(str(VERSION_FILES["ns_after"]))
    before_index = build_node_index(before_tree, "reg-no")
    after_index = build_node_index(after_tree, "reg-no")
    changes, affected = detect_changes(before_index, after_index)

    move_change = next(c for c in changes if c.get("registration") == ITEM_NS_MOVE_REGISTRATION)
    assert move_change["namespace_move"] is True
    assert move_change["old_element_name"] == LEGACY_CATALOG_ITEM_TAG
    assert move_change["new_element_name"] == CATALOG_ITEM_TAG
    assert move_change["old_location"]["namespace"] == LEGACY_NAMESPACE
    assert move_change["new_location"]["namespace"] == CATALOG_NAMESPACE
    assert move_change["old_location"]["element_local_name"] == "catalogItem"
    assert move_change["new_location"]["element_local_name"] == "catalogItem"
    assert "reg:" + BRANCH_JIA_REGISTRATION in affected

    # The real engine only counts the library-namespace type under Jia: before the
    # move the foreign same-local-name child is an unexpected subelement (0005)
    # carrying the foreign complete name; after migration it joins the max rule.
    before_results = validify.validate(
        input_file=str(VERSION_FILES["ns_before"]), validation_rules=RULES,
        message_lang="de", log_to_console=False, registration_attribute="reg-no",
    )
    assert [f["message_id"] for f in before_results] == ["0005"]
    assert before_results[0]["subelement_name"] == LEGACY_CATALOG_ITEM_TAG

    after_results = validify.validate(
        input_file=str(VERSION_FILES["ns_after"]), validation_rules=RULES,
        message_lang="de", log_to_console=False, registration_attribute="reg-no",
    )
    assert sorted(f["node_registration"] for f in after_results if f["message_id"] == "0007") == [
        ITEM_A_REGISTRATION, ITEM_NS_MOVE_REGISTRATION]
    assert all(f["element_name"] == CATALOG_ITEM_TAG for f in after_results)

    report = run_transition("ns_before", "ns_after")
    added = signatures(report, "added")
    assert (RULE_ID_MAX_ONE_ITEM_PER_BRANCH, "0007", ITEM_NS_MOVE_REGISTRATION, None) in added
    assert (RULE_ID_MAX_ONE_ITEM_PER_BRANCH, "0007", ITEM_A_REGISTRATION, None) in added
    assert signatures(report, "revoked") == [
        (RULE_ID_BRANCH_STATUS_ENUM, "0005", BRANCH_JIA_REGISTRATION, LEGACY_CATALOG_ITEM_TAG),
    ]
    ns_added = next(e for e in report["added"] if e["registration"] == ITEM_NS_MOVE_REGISTRATION)
    assert ns_added["element_name"] == CATALOG_ITEM_TAG
    assert "{" + CATALOG_NAMESPACE + "}" in ns_added["element_name"]


def test_stable_key_ignores_line_xpath_and_text_but_not_full_name():
    """Identity key is invariant to position/display and sensitive to full name."""

    base = {
        "rule_id": "R1", "message_id": "0007",
        "element_name": CATALOG_ITEM_TAG, "node_registration": ITEM_A_REGISTRATION,
        "attribute_name": None,
    }
    relocated = dict(base, element_sourceline=99,
                    message_text="completely different localized text",
                    xpath_positional="/x[2]/catalogItem[9]")
    assert finding_key(base) == finding_key(relocated)

    foreign = dict(base, element_name=LEGACY_CATALOG_ITEM_TAG)
    assert finding_key(base) != finding_key(foreign)

    # Local-name-only positional paths can collide across namespaces; the full
    # Clark name and registration keep the nodes distinct.
    ns_root = etree.fromstring(
        '<root xmlns="https://lib.example/ns" xmlns:old="https://foreign.example/ns">'
        '<branch reg-no="B1">'
        '<catalogItem reg-no="A"/>'
        '<old:catalogItem reg-no="C"/>'
        "</branch></root>"
    )
    tree = etree.ElementTree(ns_root)
    records = {r["registration"]: r for r in build_node_index(tree, "reg-no")["elements"]
               if r["registration"] in ("A", "C")}
    assert positional_xpath(ns_root.find(".//{https://lib.example/ns}catalogItem")) == \
        positional_xpath(ns_root.find(".//{https://foreign.example/ns}catalogItem"))
    assert records["A"]["tag"] == "{https://lib.example/ns}catalogItem"
    assert records["C"]["tag"] == "{https://foreign.example/ns}catalogItem"
    assert records["A"]["tag"] != records["C"]["tag"]


@pytest.mark.parametrize("old_key,new_key,old_lang,new_lang", [
    ("v0", "v1", "de", "de"),
    ("v1", "v2", "de", "en"),
    ("v2", "v3", "en", "en"),
    ("v3", "v4_content", "en", "de"),
    ("ns_before", "ns_after", "de", "de"),
])
def test_incremental_domain_scope_matches_full_validate(old_key, new_key, old_lang, new_lang):
    """Large-ingestion path: only affected parent domains are reassessed, same diff."""

    full = run_transition(old_key, new_key, old_lang, new_lang, mode="full")
    incremental = run_transition(old_key, new_key, old_lang, new_lang, mode="incremental")

    assert signatures(full, "added") == signatures(incremental, "added")
    assert signatures(full, "revoked") == signatures(incremental, "revoked")
    assert signatures(full, "persisted") == signatures(incremental, "persisted")
    assert sorted(finding_key(f) for f in full["current_findings"]) == \
        sorted(finding_key(f) for f in incremental["current_findings"])

    scope = incremental["scope"]
    assert scope["mode"] == "incremental"
    assert 0 < scope["reassessed_element_count"] < scope["total_element_count"]
    assert scope["affected_domain_keys"]
    assert "reg:" + BRANCH_JIA_REGISTRATION in scope["affected_domain_keys"] or \
        "reg:" + BRANCH_YI_REGISTRATION in scope["affected_domain_keys"]


def test_diff_accepts_elementtree_and_baseline_findings():
    """The entry accepts parsed trees and a stored baseline result list."""

    old_tree = etree.parse(str(VERSION_FILES["v0"]))
    new_tree = etree.parse(str(VERSION_FILES["v1"]))
    baseline = validify.validate(
        input_elementtree=old_tree, validation_rules=RULES, message_lang="de",
        log_to_console=False, registration_attribute="reg-no",
    )
    report = validate_diff(
        old_tree, new_tree, RULES, old_lang="de", new_lang="de",
        mode="incremental", baseline_findings=baseline,
    )
    assert report["summary"]["added_count"] == 2
    assert report["summary"]["revoked_count"] == 0


def test_invalid_mode_rejected():
    with pytest.raises(ValueError):
        validate_diff(VERSION_FILES["v0"], VERSION_FILES["v1"], RULES, mode="other")


def test_render_report_and_rules_loader():
    report = run_transition("v1", "v2", old_lang="de", new_lang="en")
    text = render_diff_report(report, title="unit")
    assert "离线差量校验报告" in text
    assert ITEM_A_REGISTRATION in text
    assert "catalogItem[2]" in text

    loaded_rules = load_rules_from_path(str(SAMPLE_DIR / "catalog_rules.py"))
    assert CATALOG_ITEM_TAG in loaded_rules
    assert loaded_rules[CATALOG_ITEM_TAG][0]["max_occurence"] == 1
    assert loaded_rules[CATALOG_ITEM_TAG][0]["rule_id"] == RULE_ID_MAX_ONE_ITEM_PER_BRANCH


def test_cli_json_entry_points_to_same_scenario():
    process = subprocess.run(
        [sys.executable, "-m", "validify.differential",
         "--old", str(VERSION_FILES["v1"]),
         "--new", str(VERSION_FILES["v2"]),
         "--old-lang", "de", "--new-lang", "en", "--json"],
        cwd=str(REPO_ROOT), capture_output=True, text=True,
    )
    assert process.returncode == 0, process.stderr
    payload = json.loads(process.stdout)
    assert payload["summary"]["added_count"] == 0
    assert payload["summary"]["revoked_count"] == 0
    assert payload["summary"]["persisted_count"] == 3


def test_demo_self_checks_pass():
    """The packaged scenario demo's built-in acceptance checklist must be green."""

    assert run_demo(write_json=False) == 0
