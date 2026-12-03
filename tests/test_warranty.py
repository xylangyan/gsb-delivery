"""Tests for the warranty archive view and field change orders.

These tests encode the 甲/乙 (two Product scopes) and A/B (two independent
warranty note nodes with identical text) narrative from the task:

* v1: 甲 reaches A directly and through ``itemref``; 甲 also owns independent B
  with the same text 「两年」; 乙 reaches external A only through ``itemref``.
* v2: one 甲 -> A reference is removed: archive node counts stay, 甲 path count
  drops by one, and ordinary extruct extraction returns one fewer 甲 value.
* v3: 乙's reference is repointed to B (same text/type/link): the occurrence
  and source switch A -> B despite equal values; 甲 stays usable.
* A cyclic pair of nested products reports only the involved edges while
  fields stay bound to their scope and stable source; a dangling reference
  is never papered over with an equal-value decoy node.
* Full-page verification and incremental apply-from-confirmed yield the same
  warranty fields; old versions remain recheckable with their original refs.
* The ordinary MicrodataExtractor return shape is unchanged.
"""

from __future__ import annotations

import json

import pytest

import extruct
from extruct.w3cmicrodata import MicrodataExtractor
from extruct.warranty import (
    CHANGE_KIND_LABELS_ZH,
    CYCLE_SCENARIO_HTML,
    MISSING_SOURCE_SCENARIO_HTML,
    SCENARIO_V1_HTML,
    SCENARIO_V2_HTML,
    SCENARIO_V3_HTML,
    ChangeKind,
    ChangeSet,
    WarrantyLedger,
    build_archive,
    compare_pages,
    diff_archives,
    run_cycle_demo,
    run_narrative_demo,
)
from extruct.warranty import (
    main as warranty_main,
)

BASE_URL = "https://supplier.example/shop/"
WARRANTY_LINK = "https://supplier.example/warranty/terms"

JIA = "card-jia"
YI = "card-yi"
NOTE_A = "note-warranty-a"
NOTE_B = "note-warranty-b"


# ---------------------------------------------------------------------------
# Ordinary extraction compatibility
# ---------------------------------------------------------------------------


def _ordinary_microdata_items(html):
    return MicrodataExtractor().extract(html, base_url=BASE_URL)


def _jia_warranty_values(html):
    for item in _ordinary_microdata_items(html):
        if item.get("properties", {}).get("name") == "甲商品":
            return item["properties"]["warranty"]
    raise AssertionError("甲商品 not found in ordinary extraction")


def _yi_warranty_value(html):
    for item in _ordinary_microdata_items(html):
        if item.get("properties", {}).get("name") == "乙商品":
            return item["properties"]["warranty"]
    raise AssertionError("乙商品 not found in ordinary extraction")


def test_ordinary_extraction_keeps_original_duplicate_values_and_counts():
    assert _jia_warranty_values(SCENARIO_V1_HTML) == ["两年", "两年", "两年"]
    assert len(_jia_warranty_values(SCENARIO_V2_HTML)) == 2
    assert len(_jia_warranty_values(SCENARIO_V3_HTML)) == 2

    # 乙's ordinary value never changes across the A -> B repoint because the
    # two independent nodes carry identical text.
    assert _yi_warranty_value(SCENARIO_V1_HTML) == "两年"
    assert _yi_warranty_value(SCENARIO_V2_HTML) == "两年"
    assert _yi_warranty_value(SCENARIO_V3_HTML) == "两年"


def test_extruct_facade_still_returns_microdata_without_changes():
    result = extruct.extract(
        SCENARIO_V1_HTML, base_url=BASE_URL, syntaxes=["microdata"]
    )
    assert "microdata" in result
    jia = next(
        item
        for item in result["microdata"]
        if item.get("properties", {}).get("name") == "甲商品"
    )
    assert len(jia["properties"]["warranty"]) == 3

    # The new API is exported from the package root as well.
    assert extruct.ArchiveView is not None
    assert extruct.ChangeReceipt is not None
    assert callable(extruct.build_archive)
    assert callable(extruct.diff_archives)


# ---------------------------------------------------------------------------
# v1 archive view: exactly-once occurrences plus all simple paths
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def archives():
    return {
        "v1": build_archive(SCENARIO_V1_HTML, version="v1", base_url=BASE_URL),
        "v2": build_archive(SCENARIO_V2_HTML, version="v2", base_url=BASE_URL),
        "v3": build_archive(SCENARIO_V3_HTML, version="v3", base_url=BASE_URL),
    }


def test_v1_scopes_and_stable_nodes(archives):
    v1 = archives["v1"]
    assert set(v1.scopes) == {JIA, YI}
    assert "https://schema.org/Product" in v1.scopes[JIA].itemtype
    assert v1.nodes[NOTE_A].is_scope is False
    assert v1.nodes[NOTE_B].is_scope is False
    assert v1.nodes[NOTE_A].properties == ("warranty",)
    assert v1.nodes[NOTE_A].text == "两年"
    assert v1.nodes[NOTE_A].link == WARRANTY_LINK
    assert v1.nodes[NOTE_B].link == WARRANTY_LINK


def test_v1_jia_counts_each_node_once_but_keeps_both_paths(archives):
    v1 = archives["v1"]
    jia_warranty = v1.occurrences[JIA]["warranty"]
    assert set(jia_warranty) == {NOTE_A, NOTE_B}

    occurrence_a = jia_warranty[NOTE_A]
    assert occurrence_a.scope_id == JIA
    assert occurrence_a.property == "warranty"
    assert occurrence_a.path_count == 2

    path_ids = {tuple(path) for path in occurrence_a.path_edge_id_lists()}
    assert path_ids == {
        (f"property|{JIA}->{NOTE_A}@warranty",),
        (f"itemref|{JIA}->{NOTE_A}",),
    }

    occurrence_b = jia_warranty[NOTE_B]
    assert occurrence_b.path_count == 1
    assert occurrence_b.path_edge_id_lists() == [[f"property|{JIA}->{NOTE_B}@warranty"]]

    assert v1.scope_node_count(JIA, "warranty") == 2
    assert v1.scope_path_count(JIA, "warranty") == 3


def test_v1_yi_reaches_external_a_only_through_itemref(archives):
    v1 = archives["v1"]
    yi_warranty = v1.occurrences[YI]["warranty"]
    assert set(yi_warranty) == {NOTE_A}
    occurrence_a = yi_warranty[NOTE_A]
    assert occurrence_a.path_count == 1
    assert occurrence_a.path_edge_id_lists() == [[f"itemref|{YI}->{NOTE_A}"]]
    assert v1.scope_node_count(YI, "warranty") == 1
    assert v1.original_refs(YI) == [NOTE_A]


def test_edge_records_are_finite_and_auditable(archives):
    v1 = archives["v1"]
    edge_ids = v1.edge_id_set()
    # Every path edge id can be looked up in the finite edge table.
    for scope_props in v1.occurrences.values():
        for node_occurrences in scope_props.values():
            for occurrence in node_occurrences.values():
                for path in occurrence.paths:
                    for edge in path:
                        assert edge.edge_id in edge_ids
                        assert edge.to_dict()["edge_id"] == edge.edge_id
    payload = json.loads(v1.to_json())
    assert payload["version"] == "v1"
    assert len(payload["edges"]) == len(v1.edges)


# ---------------------------------------------------------------------------
# v2: one reference removed -> path-only invalidation
# ---------------------------------------------------------------------------


def test_v2_node_counts_unchanged_but_jia_path_count_drops(archives):
    v1, v2 = archives["v1"], archives["v2"]
    assert (
        v2.scope_node_count(JIA, "warranty")
        == v1.scope_node_count(JIA, "warranty")
        == 2
    )
    assert (
        v2.scope_node_count(YI, "warranty") == v1.scope_node_count(YI, "warranty") == 1
    )
    assert v1.scope_path_count(JIA, "warranty") == 3
    assert v2.scope_path_count(JIA, "warranty") == 2

    occurrence_a_v2 = v2.occurrences[JIA]["warranty"][NOTE_A]
    assert occurrence_a_v2.path_count == 1
    assert occurrence_a_v2.path_edge_id_lists() == [
        [f"property|{JIA}->{NOTE_A}@warranty"]
    ]
    # 乙's external path to A is untouched.
    assert v2.occurrences[YI]["warranty"][NOTE_A].path_count == 1
    assert v2.original_refs(JIA) == []


def test_v1_to_v2_receipt_is_exactly_path_invalidation(archives):
    receipt = diff_archives(archives["v1"], archives["v2"], "v1", "v2")
    assert receipt.summary()["counts"] == {ChangeKind.PATH_INVALIDATED.value: 1}

    invalidations = receipt.path_invalidations
    assert len(invalidations) == 1
    entry = invalidations[0]
    assert entry.kind == ChangeKind.PATH_INVALIDATED.value
    assert CHANGE_KIND_LABELS_ZH[entry.kind] == "仅路径失效"
    assert entry.scope_id == JIA
    assert entry.property == "warranty"
    assert entry.node_id == NOTE_A
    assert entry.path_count_old == 2
    assert entry.path_count_new == 1
    assert [edge.edge_id for edge in entry.edges] == [f"itemref|{JIA}->{NOTE_A}"]

    assert receipt.value_changes == []
    assert receipt.node_removals == []
    assert receipt.source_changes == []
    assert receipt.cycles == []
    json.loads(receipt.to_json())


# ---------------------------------------------------------------------------
# v3: 乙 repoints A -> B, identical text/type/link -> source switch
# ---------------------------------------------------------------------------


def test_v3_yi_switches_occurrence_and_source_to_b(archives):
    v2, v3 = archives["v2"], archives["v3"]
    assert set(v3.occurrences[YI]["warranty"]) == {NOTE_B}
    occurrence_b = v3.occurrences[YI]["warranty"][NOTE_B]
    assert occurrence_b.text == "两年"
    assert occurrence_b.value == "两年"
    assert occurrence_b.link == WARRANTY_LINK
    assert occurrence_b.path_edge_id_lists() == [[f"itemref|{YI}->{NOTE_B}"]]
    assert v3.original_refs(YI) == [NOTE_B]

    receipt = diff_archives(v2, v3, "v2", "v3")
    source_changes = receipt.source_changes
    assert len(source_changes) == 1
    change = source_changes[0]
    assert change.scope_id == YI
    assert change.property == "warranty"
    assert change.old_node_id == NOTE_A
    assert change.new_node_id == NOTE_B
    assert change.old_text == change.new_text == "两年"
    assert change.link == WARRANTY_LINK
    assert change.detail["same_value"] is True
    assert CHANGE_KIND_LABELS_ZH[ChangeKind.SOURCE_CHANGED.value] == "来源换发"

    # Identical displayed value must not be reported as a value change.
    assert receipt.value_changes == []
    yi_entries = receipt.for_scope(YI)
    assert {entry.kind for entry in yi_entries} >= {
        ChangeKind.SOURCE_CHANGED.value,
        ChangeKind.PATH_INVALIDATED.value,
        ChangeKind.OCCURRENCE_ADDED.value,
    }
    lost = [
        edge.edge_id for entry in receipt.path_invalidations for edge in entry.edges
    ]
    assert f"itemref|{YI}->{NOTE_A}" in lost


def test_v3_jia_and_downstream_values_remain_usable(archives):
    v3 = archives["v3"]
    jia_fields = v3.warranty_fields()[JIA]["warranty"]
    assert [item["node_id"] for item in jia_fields] == [NOTE_A, NOTE_B]
    assert all(item["text"] == "两年" for item in jia_fields)
    assert all(item["link"] == WARRANTY_LINK for item in jia_fields)
    yi_fields = v3.warranty_fields()[YI]["warranty"]
    assert [item["node_id"] for item in yi_fields] == [NOTE_B]

    demo = run_narrative_demo()
    assert demo["ordinary_extraction_jia_warranty_value_counts"] == {
        "v1": 3,
        "v2": 2,
        "v3": 2,
    }
    assert demo["v3_yi_source_change"]["old_node_id"] == NOTE_A
    assert demo["v3_yi_source_change"]["new_node_id"] == NOTE_B
    assert demo["v3_yi_source_change"]["same_value"] is True


def test_compare_pages_convenience_matches_diff_archives():
    receipt = compare_pages(SCENARIO_V2_HTML, SCENARIO_V3_HTML, base_url=BASE_URL)
    assert len(receipt.source_changes) == 1
    assert receipt.source_changes[0].new_node_id == NOTE_B


# ---------------------------------------------------------------------------
# Value change vs node withdrawal vs path invalidation triad
# ---------------------------------------------------------------------------

EDIT_OLD_HTML = """
<html><body>
<div itemscope itemtype="https://schema.org/Product" id="card-edit">
  <h1 itemprop="name">编辑商品</h1>
  <span itemprop="warranty" id="note-main">两年</span>
  <span itemprop="warranty" id="note-retiring">终身保修</span>
</div>
</body></html>
"""

EDIT_NEW_HTML = """
<html><body>
<div itemscope itemtype="https://schema.org/Product" id="card-edit">
  <h1 itemprop="name">编辑商品</h1>
  <span itemprop="warranty" id="note-main">三年</span>
  <span itemprop="warranty" id="note-new">全新五年保修</span>
</div>
</body></html>
"""


def test_receipt_distinguishes_value_change_node_removal_and_addition():
    old = build_archive(EDIT_OLD_HTML, version="old")
    new = build_archive(EDIT_NEW_HTML, version="new")
    receipt = diff_archives(old, new, "old", "new")

    value_changes = receipt.value_changes
    assert len(value_changes) == 1
    change = value_changes[0]
    assert change.scope_id == "card-edit"
    assert change.node_id == "note-main"
    assert change.old_text == "两年"
    assert change.new_text == "三年"
    assert CHANGE_KIND_LABELS_ZH["value_changed"] == "值变更"

    removed_field = [
        entry
        for entry in receipt.node_removals
        if entry.scope_id == "card-edit"
        and entry.property == "warranty"
        and entry.node_id == "note-retiring"
    ]
    assert len(removed_field) == 1
    assert removed_field[0].detail["stable_node_withdrawn"] is True
    assert CHANGE_KIND_LABELS_ZH["node_removed"] == "节点撤离"

    added_nodes = {entry.node_id for entry in receipt.node_additions}
    assert "note-new" in added_nodes

    summary = receipt.summary()
    assert summary["counts"]["value_changed"] == 1
    assert summary["counts"]["node_removed"] >= 2  # page event + card field event
    assert summary["counts"]["node_added"] >= 1
    json.loads(receipt.to_json())


def test_path_only_change_without_removal_keeps_occurrence_value():
    html_with_dual = SCENARIO_V1_HTML
    html_single = SCENARIO_V2_HTML
    receipt = compare_pages(html_with_dual, html_single, base_url=BASE_URL)
    assert receipt.value_changes == []
    assert [entry.kind for entry in receipt.path_invalidations] == ["path_invalidated"]
    # The occurrence itself is still archived with its original value.
    v2 = build_archive(html_single, base_url=BASE_URL)
    assert v2.occurrences[JIA]["warranty"][NOTE_A].text == "两年"


# ---------------------------------------------------------------------------
# Supplier stable ids across versions (data-stable-id precedence)
# ---------------------------------------------------------------------------


def test_supplier_stable_numbers_match_nodes_across_id_changes():
    v1_html = """
    <html><body>
    <div itemscope itemtype="https://schema.org/Product" data-stable-id="P-JIA" id="card-old"
         itemref="note-old-a">
      <span itemprop="warranty" data-stable-id="W-A" id="note-old-a">两年</span>
    </div>
    </body></html>
    """
    v2_html = """
    <html><body>
    <div itemscope itemtype="https://schema.org/Product" data-stable-id="P-JIA" id="card-new"
         itemref="note-new-a">
      <span itemprop="warranty" data-stable-id="W-A" id="note-new-a">三年</span>
    </div>
    </body></html>
    """
    v1 = build_archive(v1_html, version="v1")
    v2 = build_archive(v2_html, version="v2")
    assert "P-JIA" in v1.scopes and "P-JIA" in v2.scopes
    assert "W-A" in v1.occurrences["P-JIA"]["warranty"]
    assert "W-A" in v2.occurrences["P-JIA"]["warranty"]

    receipt = diff_archives(v1, v2, "v1", "v2")
    assert len(receipt.value_changes) == 1
    assert receipt.value_changes[0].node_id == "W-A"
    assert receipt.node_removals == []
    assert receipt.node_additions == []


# ---------------------------------------------------------------------------
# Wrapper itemref target with descendant property node
# ---------------------------------------------------------------------------


def test_itemref_to_wrapper_preserves_two_edge_path():
    html = """
    <html><body>
    <div itemscope itemtype="https://schema.org/Product" id="card-wrap" itemref="ref-box">
      <h1 itemprop="name">包装引用卡</h1>
    </div>
    <div id="ref-box">
      <p><span itemprop="warranty" id="note-inside"> wrapper 保修 </span></p>
    </div>
    </body></html>
    """
    archive = build_archive(html)
    occurrence = archive.occurrences["card-wrap"]["warranty"]["note-inside"]
    assert occurrence.text == "wrapper 保修"
    assert occurrence.path_count == 1
    assert occurrence.path_edge_id_lists()[0] == [
        "itemref|card-wrap->ref-box",
        "property|ref-box->note-inside@warranty",
    ]


# ---------------------------------------------------------------------------
# Cycles between nested products
# ---------------------------------------------------------------------------


def test_cycle_reports_only_involved_edges_and_keeps_scope_fields():
    archive = build_archive(CYCLE_SCENARIO_HTML, version="cycle")
    assert archive.cycles, "expected the reference cycle to be detected"

    cycle_edge_ids = archive.cycle_edge_ids()
    assert "itemref|prod-c1->prod-c2" in cycle_edge_ids
    assert "itemref|prod-c2->prod-c1" in cycle_edge_ids
    # Leaf warranty links must never be reported as cycle edges.
    assert "property|prod-c1->note-c1-w@warranty" not in cycle_edge_ids
    assert "property|prod-c1->note-decoy@warranty" not in cycle_edge_ids
    assert "property|prod-c2->note-c2-w@warranty" not in cycle_edge_ids

    # Each cycle report carries only its participating edge records.
    for cycle in archive.cycles:
        assert cycle.edges
        assert all(edge.edge_id in cycle_edge_ids for edge in cycle.edges)
        json.dumps(cycle.to_dict())

    c1_warranty = archive.occurrences["prod-c1"]["warranty"]
    c2_warranty = archive.occurrences["prod-c2"]["warranty"]
    assert set(c1_warranty) == {"note-c1-w", "note-decoy"}
    assert "note-c2-w" in c2_warranty
    direct_c2 = c2_warranty["note-c2-w"]
    assert direct_c2.path_edge_id_lists() == [["property|prod-c2->note-c2-w@warranty"]]
    assert c1_warranty["note-c1-w"].text == "循环保修甲"
    assert c2_warranty["note-c2-w"].text == "循环保修乙"

    demo = run_cycle_demo()
    assert demo["cycle_count"] >= 1
    assert any("prod-c2->prod-c1" in edge_id for edge_id in demo["cycle_edge_ids"])
    json.loads(archive.to_json())


def test_cycle_does_not_send_path_enumeration_into_infinite_loop():
    # Building twice must terminate and stay deterministic.
    first = build_archive(CYCLE_SCENARIO_HTML)
    second = build_archive(CYCLE_SCENARIO_HTML)
    assert first.field_snapshot() == second.field_snapshot()
    assert first.cycle_edge_ids() == second.cycle_edge_ids()


# ---------------------------------------------------------------------------
# Missing source must not be substituted by an equal-value node
# ---------------------------------------------------------------------------


def test_dangling_itemref_is_reported_as_missing_source():
    archive = build_archive(MISSING_SOURCE_SCENARIO_HTML)
    assert len(archive.unresolved_refs) == 1
    unresolved = archive.unresolved_refs[0]
    assert unresolved.scope_id == "card-ref"
    assert unresolved.ref == "note-ghost"
    assert unresolved.edge.resolved is False

    snapshot = archive.field_snapshot()
    assert "card-ref" not in snapshot
    assert snapshot["card-decoy"]["warranty"][0]["node_id"] == "note-decoy"
    assert snapshot["card-decoy"]["warranty"][0]["text"] == "两年"


MISSING_TRANSITION_OLD = """
<html><body>
<div itemscope itemtype="https://schema.org/Product" id="card-ref" itemref="note-source">
  <h1 itemprop="name">外置引用卡</h1>
</div>
<div itemscope itemtype="https://schema.org/Product" id="card-decoy">
  <h1 itemprop="name">独立说明卡</h1>
  <span itemprop="warranty" id="note-decoy">两年</span>
</div>
<span itemprop="warranty" id="note-source">两年</span>
</body></html>
"""

MISSING_TRANSITION_NEW = """
<html><body>
<div itemscope itemtype="https://schema.org/Product" id="card-ref" itemref="note-source">
  <h1 itemprop="name">外置引用卡</h1>
</div>
<div itemscope itemtype="https://schema.org/Product" id="card-decoy">
  <h1 itemprop="name">独立说明卡</h1>
  <span itemprop="warranty" id="note-decoy">两年</span>
</div>
</body></html>
"""


def test_missing_source_after_edit_is_not_replaced_by_equal_value_decoy():
    old = build_archive(MISSING_TRANSITION_OLD, version="old")
    new = build_archive(MISSING_TRANSITION_NEW, version="new")
    receipt = diff_archives(old, new, "old", "new")

    assert receipt.source_changes == []
    ref_entries = receipt.for_scope("card-ref")
    kinds = {entry.kind for entry in ref_entries}
    assert ChangeKind.NODE_REMOVED.value in kinds
    assert ChangeKind.SOURCE_MISSING.value in kinds

    missing = receipt.missing_sources
    assert any(entry.ref == "note-source" for entry in missing)

    # The decoy remains the sole field of its own card and is never attached
    # to card-ref merely because its text matches.
    new_fields = new.warranty_fields()
    assert "card-ref" not in new_fields
    assert [item["node_id"] for item in new_fields["card-decoy"]["warranty"]] == [
        "note-decoy"
    ]


# ---------------------------------------------------------------------------
# Two ingestion modes parity + version history recheck
# ---------------------------------------------------------------------------


def _full_ledger():
    ledger = WarrantyLedger(base_url=BASE_URL)
    ledger.ingest_page("v1", SCENARIO_V1_HTML)
    ledger.ingest_page("v2", SCENARIO_V2_HTML)
    ledger.ingest_page("v3", SCENARIO_V3_HTML)
    return ledger


def _incremental_ledger():
    ledger = WarrantyLedger(base_url=BASE_URL)
    ledger.ingest_page("v1", SCENARIO_V1_HTML)
    ledger.apply_change_set("v2", ChangeSet.remove_itemref(JIA, NOTE_A, version="v2"))
    ledger.apply_change_set(
        "v3", ChangeSet.repoint_itemref(YI, NOTE_A, NOTE_B, version="v3")
    )
    return ledger


def test_full_read_and_incremental_apply_produce_same_warranty_fields():
    full = _full_ledger()
    incremental = _incremental_ledger()
    assert full.versions() == incremental.versions() == ["v1", "v2", "v3"]
    for version in ("v2", "v3"):
        assert full.warranty_fields(version) == incremental.warranty_fields(version)
        assert full.archive(version).scope_path_count(
            JIA, "warranty"
        ) == incremental.archive(version).scope_path_count(JIA, "warranty")
        assert full.archive(version).scope_node_count(
            YI, "warranty"
        ) == incremental.archive(version).scope_node_count(YI, "warranty")


def test_incremental_receipts_match_full_diff_classification():
    full = _full_ledger()
    incremental = _incremental_ledger()
    v2_full = full.receipt("v2")
    v2_inc = incremental.receipt("v2")
    assert [entry.kind for entry in v2_full.entries] == [
        entry.kind for entry in v2_inc.entries
    ]
    assert v2_inc.summary()["counts"] == {"path_invalidated": 1}

    v3_full = full.receipt("v3")
    v3_inc = incremental.receipt("v3")
    assert {entry.kind for entry in v3_full.entries} == {
        entry.kind for entry in v3_inc.entries
    }
    assert v3_inc.source_changes[0].old_node_id == NOTE_A
    assert v3_inc.source_changes[0].new_node_id == NOTE_B


def test_old_versions_can_be_rechecked_with_original_references():
    ledger = _full_ledger()
    rechecked_v1 = ledger.recheck("v1")
    assert rechecked_v1.original_refs(JIA) == [NOTE_A]
    assert rechecked_v1.original_refs(YI) == [NOTE_A]
    assert rechecked_v1.scope_path_count(JIA, "warranty") == 3

    rechecked_v2 = ledger.recheck("v2")
    assert rechecked_v2.original_refs(JIA) == []
    assert rechecked_v2.original_refs(YI) == [NOTE_A]

    # The confirmed current snapshot is untouched by rechecking old versions.
    assert ledger.original_itemrefs("v3", YI) == [NOTE_B]
    assert ledger.archive("v1").scope_path_count(JIA, "warranty") == 3

    with pytest.raises(ValueError):
        _incremental_ledger().recheck("v2")


def test_demo_report_carries_the_narrative_checks():
    report = run_narrative_demo()
    assert report["parity_full_vs_incremental"] is True
    assert report["archive"]["v2"]["jia_path_count"] == 2
    assert report["archive"]["v1"]["jia_path_count"] == 3
    assert report["history_recheck_v1_jia_itemrefs"] == [NOTE_A]
    assert report["v2_path_invalidated_edge_ids"] == [f"itemref|{JIA}->{NOTE_A}"]


# ---------------------------------------------------------------------------
# CLI and package surface
# ---------------------------------------------------------------------------


def test_cli_scenario_command(capsys):
    exit_code = warranty_main(["scenario"])
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["narrative"]["parity_full_vs_incremental"] is True
    assert payload["narrative"]["archive"]["v3"]["yi_source_node"] == NOTE_B


def test_cli_diff_command_with_files(tmp_path, capsys):
    old_file = tmp_path / "v1.html"
    new_file = tmp_path / "v2.html"
    old_file.write_text(SCENARIO_V1_HTML, encoding="utf-8")
    new_file.write_text(SCENARIO_V2_HTML, encoding="utf-8")
    exit_code = warranty_main(
        ["diff", str(old_file), str(new_file), "--base-url", BASE_URL]
    )
    assert exit_code == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["summary"]["counts"]["path_invalidated"] == 1


def test_alias_modules_and_package_exports():
    import extruct.archive as archive_module
    import extruct.change_order as change_order_module
    import extruct.warranty_archive as warranty_archive_module
    from extruct.warranty import (
        ArchiveView,
        ChangeOrder,
        ChangeReceipt,
        FieldChangeOrder,
        WarrantyArchive,
    )
    from extruct.warranty import (
        WarrantyLedger as LedgerA,
    )

    assert archive_module.ArchiveView is ArchiveView
    assert change_order_module.ChangeReceipt is ChangeReceipt
    assert warranty_archive_module.ArchiveView is ArchiveView
    assert WarrantyArchive is ArchiveView
    assert FieldChangeOrder is extruct.ChangeReceipt
    assert ChangeOrder is extruct.ChangeReceipt
    assert LedgerA is WarrantyLedger
    assert callable(archive_module.build_archive)
    assert callable(change_order_module.compare_pages)
