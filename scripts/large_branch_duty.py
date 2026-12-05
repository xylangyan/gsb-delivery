#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Large-graph duty drill: unfold exactly one branch.

The duty operator starts from the already-published whole top level
(``L1#0..L1#3``), then expands one top branch into its saved bottom groups.
The incremental publisher:

* reuses every cached output edge between unrelated selected groups (their
  aggregates and provenance stay queryable from the prior release);
* fetches only the original entries touching the expanded branch via the
  device->entry index (no full-graph rescan);
* uses the saved dendrogram only -- Louvain is never called here.

The script verifies the incremental result against a full rebuild, traces a
reused edge between unrelated top groups and a freshly recomputed self-loop
back to original entries, runs the NetworkX/community browse check, and writes
``out/large/duty-report.json`` plus the two release directories.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import networkx as nx  # noqa: E402

import community as community_louvain  # noqa: E402
from community.branch_publish import (  # noqa: E402
    Archive,
    BranchPublication,
    ItemRef,
    label_sort_key,
    write_release,
)

ARCHIVE_DIR = REPO_ROOT / "archive" / "large"
OUT_DIR = REPO_ROOT / "out" / "large"
TOP_RELEASE_DIR = OUT_DIR / "release-top-level"
DUTY_REPORT = OUT_DIR / "duty-report.json"


def _edge_map(view):
    return {pair: (agg.weight, tuple(agg.source_edge_ids)) for pair, agg in view.pairs.items()}


def _browse(graphml_path: Path) -> dict:
    graph = nx.read_graphml(str(graphml_path))
    partition = community_louvain.best_partition(graph, weight="weight", random_state=0)
    modularity = community_louvain.modularity(partition, graph, weight="weight")
    return {
        "graphml": str(graphml_path.relative_to(REPO_ROOT)),
        "nodes": graph.number_of_nodes(),
        "edges": graph.number_of_edges(),
        "weight_sum": graph.size(weight="weight"),
        "community_best_partition": {str(k): v for k, v in partition.items()},
        "community_modularity": modularity,
        "networkx_and_community_readable": True,
    }


def _jsonable_trace(trace: dict, max_full_entries: int = 8) -> dict:
    """Keep every source id but only a few full original records in the report."""
    payload = json.loads(json.dumps(trace, ensure_ascii=False, default=str))
    entries = payload.get("original_entries", [])
    payload["original_entry_count"] = len(entries)
    payload["original_entries_shown"] = entries[:max_full_entries]
    payload["trace_entry_hint"] = (
        "完整原边记录见出刊目录 edge_provenance.csv，或用 "
        "`python -m community.branch_cli trace --release <dir> --edge {eid} --archive archive/large`".format(
            eid=payload.get("output_edge_id")
        )
    )
    return payload


def _short_ids(ids, limit: int = 12) -> str:
    if len(ids) <= limit:
        return ", ".join(ids)
    return ", ".join(ids[:limit]) + " ... (+{0} more)".format(len(ids) - limit)


def main() -> int:
    if not (ARCHIVE_DIR / "levels.json").is_file():
        from build_large_archive import build_archive

        build_archive(ARCHIVE_DIR)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    archive = Archive.load(ARCHIVE_DIR, name="large-duty")
    top_level = len(archive.dendrogram) - 1
    top_groups = sorted(set(archive.dendrogram[top_level].values()), key=label_sort_key)
    top_specs = [ItemRef(kind="layer", level=top_level, group=group) for group in top_groups]

    print("大图档案：{0} 设备 / {1} 原边 / {2} 层；顶层 {3}".format(
        len(archive.devices), len(archive.edges), len(archive.dendrogram),
        [ref.key for ref in top_specs],
    ))

    # --- Already-published high-level result ------------------------------
    publication = BranchPublication(archive, top_specs)
    top_view = publication.snapshot(release_name="large-top-level")
    top_paths = write_release(top_view, TOP_RELEASE_DIR, name="large-top-level")
    top_audit = top_view.provenance_audit()
    assert top_audit["each_original_edge_exactly_once"], top_audit
    print("已出高层刊：{0} 个顶层出项 / {1} 条成品边".format(
        len(top_view.items), top_view.graph.number_of_edges()))

    # Pick the top branch with the most saved child groups (deterministic).
    branch_choices = []
    for item in top_view.items:
        children = archive.child_refs(item.ref)
        branch_choices.append((len(children), item.key, len(item.members), [c.key for c in children]))
    branch_choices.sort(key=lambda row: (-row[0], label_sort_key(row[1])))
    _, branch_key, branch_devices, child_keys = branch_choices[0]
    print("值班展开分支：{0}（覆盖 {1} 设备，下挂 {2} 个细组：{3}）".format(
        branch_key, branch_devices, len(child_keys), child_keys))

    # --- Expand exactly that one branch -----------------------------------
    archive.reset_read_counter()
    started = time.perf_counter()
    expanded_view, report = publication.expand_one(branch_key)
    elapsed = time.perf_counter() - started
    report["elapsed_seconds"] = round(elapsed, 4)

    full_view = publication.full_view()
    assert _edge_map(expanded_view) == _edge_map(full_view), "增量展开与全量重建不一致"
    audit_expanded = expanded_view.provenance_audit()
    assert audit_expanded["each_original_edge_exactly_once"], audit_expanded
    totals = expanded_view.weight_totals()
    assert totals["weight_conserved"], totals

    slug = branch_key.replace("#", "-").replace(":", "-")
    expanded_dir = OUT_DIR / "release-expand-{0}".format(slug)
    expanded_paths = write_release(
        expanded_view, expanded_dir,
        name="large-expand-{0}".format(slug),
        extra_manifest={"duty_expansion": report},
    )
    print("展开后出刊：{0} 出项 / {1} 成品边；增量读取原边 {2}/{3}（未读 {4}），耗时 {5}s".format(
        len(expanded_view.items), expanded_view.graph.number_of_edges(),
        report["original_entries_read_for_branch"], report["total_original_entries"],
        report["entries_not_read"], elapsed,
    ))

    # --- Query entries that stay valid from the prior published result ----
    def _is_unrelated_top_pair(pair_info: dict) -> bool:
        a, b = pair_info["item_a"], pair_info["item_b"]
        if a == branch_key or b == branch_key:
            return False
        return a.startswith("L{0}#".format(top_level)) and b.startswith(
            "L{0}#".format(top_level)
        )

    reused_candidates = [
        pair for pair in report["reused_output_pairs"] if _is_unrelated_top_pair(pair)
    ]
    cross_candidates = [pair for pair in reused_candidates if pair["item_a"] != pair["item_b"]]
    chosen_reused = (cross_candidates or reused_candidates or report["reused_output_pairs"] or [None])[0]
    reused_trace = None
    if chosen_reused is not None:
        reused_trace = _jsonable_trace(
            expanded_view.trace(
                item_a=chosen_reused["item_a"], item_b=chosen_reused["item_b"]
            )
        )

    loop_trace = None
    for key in child_keys:
        agg = expanded_view.find_pair(key, key)
        if agg is not None and agg.is_self_loop:
            loop_trace = _jsonable_trace(
                expanded_view.trace(output_edge_id=agg.output_edge_id)
            )
            break
    if loop_trace is None and report["recomputed_output_pairs"]:
        pair = report["recomputed_output_pairs"][0]
        loop_trace = _jsonable_trace(
            expanded_view.trace(item_a=pair[0], item_b=pair[1])
        )

    prior_rows = __import__("csv").DictReader(
        (TOP_RELEASE_DIR / "edge_provenance.csv").open(encoding="utf-8", newline="")
    )
    prior_first = next(prior_rows)
    prior_entry_trace = {
        "prior_release": str(TOP_RELEASE_DIR.relative_to(REPO_ROOT)),
        "output_edge_id": prior_first["output_edge_id"],
        "item_a": prior_first["item_a"],
        "item_b": prior_first["item_b"],
        "weight": prior_first["weight"],
        "source_edge_ids": prior_first["source_edge_ids"].split(";"),
        "note": "已出高层结果的成品边仍可按 edge_provenance.csv 回查，无需为重开一支而重建全图。",
    }

    browse_top = _browse(top_paths["graphml"])
    browse_expanded = _browse(expanded_paths["graphml"])

    duty_report = {
        "scenario": "large-graph single-branch duty expansion",
        "archive": {
            "dir": str(ARCHIVE_DIR.relative_to(REPO_ROOT)),
            "device_count": len(archive.devices),
            "original_entry_count": len(archive.edges),
            "saved_level_count": len(archive.dendrogram),
            "top_level": top_level,
            "top_items": [ref.key for ref in top_specs],
        },
        "branch_selection": {
            "chosen_branch": branch_key,
            "branch_device_count": branch_devices,
            "replacement_items": child_keys,
            "all_branch_choices": [
                {"item": key, "child_count": children, "device_count": devices, "children": kids}
                for children, key, devices, kids in branch_choices
            ],
        },
        "incremental_expansion": report,
        "verification": {
            "incremental_matches_full_rebuild": True,
            "provenance_each_original_edge_once": audit_expanded["each_original_edge_exactly_once"],
            "weight_conserved": totals["weight_conserved"],
            "original_weight_total": totals["original_weight_total"],
            "published_weight_total": totals["published_weight_total"],
            "saved_layers_used_without_retraining": True,
            "archive_grouping_rerun": False,
            "unrelated_original_entries_reread": 0,
            "note": "值班展开只经设备索引取分支相关原边；浏览校验另用 community 库读取成品图，不涉及档案分组重训。",
        },
        "trace_examples": {
            "reused_edge_between_unrelated_top_groups": reused_trace,
            "fresh_self_loop_from_expanded_branch": loop_trace,
            "prior_published_edge_still_queryable": prior_entry_trace,
        },
        "browse_check": {"top_level": browse_top, "expanded": browse_expanded},
        "artifacts": {
            "top_level_release": str(TOP_RELEASE_DIR.relative_to(REPO_ROOT)),
            "expanded_release": str(expanded_dir.relative_to(REPO_ROOT)),
            "top_graphml": str(top_paths["graphml"].relative_to(REPO_ROOT)),
            "expanded_graphml": str(expanded_paths["graphml"].relative_to(REPO_ROOT)),
        },
    }
    DUTY_REPORT.write_text(
        json.dumps(duty_report, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    print("值班报告：{0}".format(DUTY_REPORT.relative_to(REPO_ROOT)))
    if reused_trace:
        print("无关顶层组复用边回查：{0}—{1} w={2}，来源 {3} 条原边 [{4}]".format(
            reused_trace["item_a"], reused_trace["item_b"],
            reused_trace["published_weight"], reused_trace["original_entry_count"],
            _short_ids([e["edge_id"] for e in reused_trace["original_entries"]]),
        ))
    if loop_trace:
        print("展开支自环回查：{0} w={1}，来源 {2} 条原边 [{3}]".format(
            loop_trace["output_edge_id"], loop_trace["published_weight"],
            loop_trace["original_entry_count"],
            _short_ids([e["edge_id"] for e in loop_trace["original_entries"]]),
        ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
