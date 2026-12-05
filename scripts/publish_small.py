#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Reproduce the two small-graph releases from the saved archive.

This script is the checked-in, reproducible driver for the narrative in the
task:

* Release 01 selects upper level group 0 (``L1#0``) together with bottom
  groups 2 and 3 (``L0#2``, ``L0#3``).  Expected finished weights:
  ``L1#0`` self-loop 9; ``L1#0-L0#2`` 5; ``L1#0-L0#3`` 1; ``L0#2-L0#3`` 7.
* Release 02 expands ``L1#0`` in place into bottom groups ``L0#0`` and
  ``L0#1`` (incremental branch expansion, only the five entries touching
  A/B/C are read; the D-E entry is reused).  Expected: ``L0#0`` self-loop 5
  (A-A=2 + A-B=3), new ``L0#0-L0#1`` connection 4 (B-C).

It also writes the conflict report, the whole-level cross-check report and
the NetworkX/community browse check under ``out/small/``.  It never runs
Louvain: grouping evidence is loaded from ``archive/small/levels.json``.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import networkx as nx  # noqa: E402

import community as community_louvain  # noqa: E402
from community.branch_publish import (  # noqa: E402
    Archive,
    BranchPublication,
    SelectionConflict,
    build_view,
    crosscheck_level,
    write_release,
)

ARCHIVE_DIR = REPO_ROOT / "archive" / "small"
OUT_DIR = REPO_ROOT / "out" / "small"

RELEASE_01_SPECS = ["L1#0", "L0#2", "L0#3"]
RELEASE_02_SPECS = ["L0#0", "L0#1", "L0#2", "L0#3"]

EXPECTED_R1 = {
    ("L1#0", "L1#0"): 9,
    ("L0#2", "L1#0"): 5,
    ("L0#3", "L1#0"): 1,
    ("L0#2", "L0#3"): 7,
}
EXPECTED_R2 = {
    ("L0#0", "L0#0"): 5,
    ("L0#0", "L0#1"): 4,
    ("L0#1", "L0#2"): 5,
    ("L0#2", "L0#3"): 7,
    ("L0#0", "L0#3"): 1,
}


def _edge_weight_map(view) -> dict:
    return {pair: agg.weight for pair, agg in view.pairs.items()}


def _assert_expected(view, expected: dict, label: str) -> None:
    actual = {pair: agg.weight for pair, agg in view.pairs.items()}
    for (a, b), wanted in expected.items():
        agg = view.find_pair(a, b)
        if agg is None:
            raise AssertionError("{0}: 缺少成品边 {1}—{2}；实际 {3}".format(label, a, b, actual))
        if agg.weight != wanted:
            raise AssertionError(
                "{0}: {1}—{2} 权重应为 {3}，实际 {4}（来源 {5}）".format(
                    label, a, b, wanted, agg.weight, agg.source_edge_ids
                )
            )
    extra = set(actual) - {tuple(sorted(pair)) for pair in expected}
    if extra:
        raise AssertionError("{0}: 出现未预期成品边 {1}".format(label, extra))
    print("[OK] {0} 全部 {1} 条成品边权重与题面一致".format(label, len(expected)))


def _browse_check(graphml_path: Path) -> dict:
    graph = nx.read_graphml(str(graphml_path))
    partition = community_louvain.best_partition(graph, weight="weight", random_state=0)
    modularity = community_louvain.modularity(partition, graph, weight="weight")
    node_link = json.loads(
        (graphml_path.parent / "published_graph.json").read_text(encoding="utf-8")
    )
    roundtrip = nx.node_link_graph(node_link)
    return {
        "graphml": str(graphml_path.relative_to(REPO_ROOT)),
        "networkx_read_graphml_ok": True,
        "node_link_json_roundtrip_ok": roundtrip.number_of_edges() == graph.number_of_edges(),
        "nodes": graph.number_of_nodes(),
        "edges": graph.number_of_edges(),
        "weight_sum": graph.size(weight="weight"),
        "community_louvain_best_partition": {str(k): v for k, v in partition.items()},
        "community_louvain_modularity": modularity,
        "community_louvain_readable": True,
    }


def _conflict_cases(archive: Archive) -> list:
    cases = [
        {"name": "上层0 与其下属底层0 同选", "specs": ["L1#0", "L0#0"]},
        {"name": "上层0 与其下属底层1 同选", "specs": ["L1#0", "L0#1"]},
        {"name": "上层0 与原设备 A 同选", "specs": ["L1#0", "DEV:A"]},
        {"name": "同一底层组重复点名", "specs": ["L0#0", "L0#0"]},
        {"name": "跨支混合（合法，第一张发布）", "specs": RELEASE_01_SPECS, "expect": "valid"},
        {"name": "整上层（合法对拍选择）", "specs": ["L1#0", "L1#1"], "expect": "valid"},
    ]
    report = []
    for case in cases:
        entry = {"name": case["name"], "specs": case["specs"]}
        try:
            items = archive.resolve_selection(case["specs"])
            entry["status"] = "valid"
            entry["items"] = [item.key for item in items]
            if case.get("expect") == "conflict":
                raise AssertionError("预期冲突但签发通过：{0}".format(case["name"]))
        except SelectionConflict as exc:
            entry["status"] = "conflict_reported"
            entry["conflict_reports"] = exc.reports
        report.append(entry)
    return report


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    archive = Archive.load(ARCHIVE_DIR, name="small")
    print("档案载入：{0} 条原边，{1} 个原设备，{2} 层".format(
        len(archive.edges), len(archive.devices), len(archive.dendrogram)))

    # --- Release 01: mixed-level cut -------------------------------------
    view1 = build_view(archive, RELEASE_01_SPECS, release_name="release-01-mixed")
    _assert_expected(view1, EXPECTED_R1, "发布一")
    device_map_1 = view1.device_rows(release="release-01-mixed")
    assert [row["device"] for row in device_map_1] == ["A", "B", "C", "D", "E"]
    owners = {row["device"]: row["output_item"] for row in device_map_1}
    assert owners == {"A": "L1#0", "B": "L1#0", "C": "L1#0", "D": "L0#2", "E": "L0#3"}, owners
    audit1 = view1.provenance_audit()
    assert audit1["each_original_edge_exactly_once"], audit1
    totals1 = view1.weight_totals()
    assert totals1["weight_conserved"] and totals1["published_weight_total"] == 22, totals1
    paths1 = write_release(
        view1, OUT_DIR / "release-01-mixed-upper0-bottom23",
        name="release-01-mixed-upper0-bottom23",
        extra_manifest={"narrative": "第一张发布：选上层0与底层2、3；上层0自环9，往底层2=5，往底层3=1，底层2-3=7。"},
    )
    print("发布一产物：{0}".format(paths1["graphml"].relative_to(REPO_ROOT)))

    # --- Release 02: expand L1#0 in place (incremental) ------------------
    publication = BranchPublication(archive, RELEASE_01_SPECS)
    view2, expansion_report = publication.expand_one("L1#0")
    _assert_expected(view2, EXPECTED_R2, "发布二")
    assert expansion_report["original_entries_read_for_branch"] == 5
    assert expansion_report["touching_edge_ids"] == ["E01", "E02", "E03", "E04", "E06"]
    reused_pairs = [(p["item_a"], p["item_b"]) for p in expansion_report["reused_output_pairs"]]
    assert ("L0#2", "L0#3") in [tuple(sorted(p)) for p in reused_pairs], reused_pairs

    full_view2 = build_view(archive, RELEASE_02_SPECS, release_name="release-02-bottom")
    assert _edge_weight_map(view2) == _edge_weight_map(full_view2)
    incremental_sources = {pair: tuple(agg.source_edge_ids) for pair, agg in view2.pairs.items()}
    full_sources = {pair: tuple(agg.source_edge_ids) for pair, agg in full_view2.pairs.items()}
    assert incremental_sources == full_sources, "增量展开与全量重建的溯源不一致"

    device_map_2 = view2.device_rows(release="release-02-bottom")
    owners2 = {row["device"]: row["output_item"] for row in device_map_2}
    assert owners2 == {
        "A": "L0#0", "B": "L0#0", "C": "L0#1", "D": "L0#2", "E": "L0#3"
    }, owners2
    audit2 = view2.provenance_audit()
    assert audit2["each_original_edge_exactly_once"], audit2
    paths2 = write_release(
        view2, OUT_DIR / "release-02-bottom-expand-upper0",
        name="release-02-bottom-expand-upper0",
        extra_manifest={
            "narrative": "再展开上层0，换成底层0、1：底层0自环5（A-A=2+A-B=3），底层0-1新见4（B-C）。",
            "incremental_expansion": expansion_report,
        },
    )
    (OUT_DIR / "expansion-report.json").write_text(
        json.dumps(expansion_report, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    print("发布二产物：{0}".format(paths2["graphml"].relative_to(REPO_ROOT)))
    print("增量展开只读分支相关 {0}/6 条原边，复用 {1} 条无关成品边".format(
        expansion_report["original_entries_read_for_branch"],
        len(expansion_report["reused_output_pairs"]),
    ))

    # --- Conflict report ---------------------------------------------------
    conflict_report = _conflict_cases(archive)
    (OUT_DIR / "conflict-report.json").write_text(
        json.dumps({"cases": conflict_report}, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    conflict_cases = [c for c in conflict_report if c["status"] == "conflict_reported"]
    assert len(conflict_cases) == 4, conflict_report
    print("[OK] 冲突报告记录 {0} 个同路重叠用例（含重复点名与原设备重叠）".format(len(conflict_cases)))

    # --- Whole-level cross-check ------------------------------------------
    crosscheck_reports = [crosscheck_level(archive, level) for level in (0, 1)]
    for report in crosscheck_reports:
        assert report["matches_partition_at_level_and_induced_graph"], report
    (OUT_DIR / "crosscheck-report.json").write_text(
        json.dumps({"reports": crosscheck_reports}, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    print("[OK] 整层 0/1 选择与 partition_at_level + induced_graph 完全对拍")

    # --- Browse check with plain NetworkX + community library --------------
    browse = [_browse_check(paths1["graphml"]), _browse_check(paths2["graphml"])]
    (OUT_DIR / "browse-check.json").write_text(
        json.dumps({"releases": browse}, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    assert all(item["networkx_read_graphml_ok"] and item["community_louvain_readable"] for item in browse)
    print("[OK] 两张 GraphML 均可用普通 NetworkX 读取并被 community 库浏览")

    summary = {
        "release_01_dir": str(paths1["graphml"].parent.relative_to(REPO_ROOT)),
        "release_02_dir": str(paths2["graphml"].parent.relative_to(REPO_ROOT)),
        "release_01_weights": {f"{a}|{b}": w for (a, b), w in EXPECTED_R1.items()},
        "release_02_weights": {f"{a}|{b}": w for (a, b), w in EXPECTED_R2.items()},
        "weight_conserved_total": totals1["published_weight_total"],
        "conflict_cases_reported": len(conflict_cases),
        "crosscheck_levels_match": [r["level"] for r in crosscheck_reports],
        "browse_checks": browse,
    }
    (OUT_DIR / "publish-summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print("\n小图出刊全部完成，报告目录：out/small/")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
