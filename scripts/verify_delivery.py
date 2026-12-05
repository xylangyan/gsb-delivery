#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""One-command acceptance check for the branch-publish delivery.

Verifies, against the checked-in archive and the generated artifacts:

1. the two small releases reproduce every weight from the task statement;
2. every original device maps to exactly one level-qualified output item;
3. every original entry is aggregated exactly once with traceable sources;
4. conflicting parent/child selections are reported (never duplicated);
5. whole-level selections match ``partition_at_level`` + ``induced_graph``;
6. the large single-branch expansion is incremental, selective and exact;
7. the delivered GraphML files open with plain NetworkX and the community lib.

Exit code is 0 only when every check passes.
"""
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import networkx as nx  # noqa: E402

import community as co  # noqa: E402
from community.branch_publish import (  # noqa: E402
    Archive,
    BranchPublication,
    SelectionConflict,
    build_view,
    crosscheck_level,
)

CHECKS = []


def check(name: str, condition: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(condition), detail))
    print(("[PASS] " if condition else "[FAIL] ") + name + ((" — " + detail) if detail else ""))


def load_csv(path: Path):
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def main() -> int:
    small = Archive.load(REPO_ROOT / "archive" / "small", name="small")

    r1_specs = ["L1#0", "L0#2", "L0#3"]
    r2_specs = ["L0#0", "L0#1", "L0#2", "L0#3"]
    v1 = build_view(small, r1_specs)
    v2 = build_view(small, r2_specs)

    expected_r1 = {
        ("L1#0", "L1#0"): 9,
        ("L0#2", "L1#0"): 5,
        ("L0#3", "L1#0"): 1,
        ("L0#2", "L0#3"): 7,
    }
    expected_r2 = {
        ("L0#0", "L0#0"): 5,
        ("L0#0", "L0#1"): 4,
        ("L0#1", "L0#2"): 5,
        ("L0#2", "L0#3"): 7,
        ("L0#0", "L0#3"): 1,
    }
    check("发布一四个权重（9/5/1/7）", all(
        v1.find_pair(a, b) and v1.find_pair(a, b).weight == w for (a, b), w in expected_r1.items()))
    check("发布二五个权重（自环5、新连4等）", all(
        v2.find_pair(a, b) and v2.find_pair(a, b).weight == w for (a, b), w in expected_r2.items()))

    owners1 = {row["device"]: row["output_item"] for row in v1.device_rows()}
    check("小图每个原设备落在一个实际出项（发布一）", owners1 == {
        "A": "L1#0", "B": "L1#0", "C": "L1#0", "D": "L0#2", "E": "L0#3"}, str(owners1))
    check("跨层组号 0 是不同出项 L1#0 != L0#0",
          v1.item_by_key and "L1#0" in v1.item_by_key and "L0#0" in v2.item_by_key
          and "L1#0" != "L0#0")

    audit1 = v1.provenance_audit()
    check("每条原边按原入口贡献一次（发布一溯源全覆盖）",
          audit1["each_original_edge_exactly_once"], json.dumps(audit1))
    check("权重守恒 22=22（自环照数）", v1.weight_totals()["published_weight_total"] == 22)
    loop = v1.find_pair("L1#0", "L1#0")
    check("发布一上层0自环回查 E01+E02+E03=9", loop.source_edge_ids == ["E01", "E02", "E03"])

    conflict_seen = []
    for specs in (["L1#0", "L0#0"], ["L1#0", "DEV:A"], ["L0#0", "L0#0"]):
        try:
            build_view(small, specs)
        except SelectionConflict as exc:
            conflict_seen.append(exc.reports[0]["overlap_devices"])
    check("同路祖先/下属/设备/重复选择均报冲突", len(conflict_seen) == 3, str(conflict_seen))

    for level in (0, 1):
        report = crosscheck_level(small, level)
        check("整层 {0} 与 partition_at_level+induced_graph 对拍一致".format(level),
              report["matches_partition_at_level_and_induced_graph"],
              json.dumps(report["differences"], ensure_ascii=False))

    pub = BranchPublication(small, r1_specs)
    _, expansion = pub.expand_one("L1#0")
    check("小图增量展开只读分支相关 5/6 条原边",
          expansion["original_entries_read_for_branch"] == 5
          and expansion["touching_edge_ids"] == ["E01", "E02", "E03", "E04", "E06"])
    full = build_view(small, r2_specs)
    check("小图增量展开与全量重建逐条一致",
          {(p, a.weight, tuple(a.source_edge_ids)) for p, a in pub.snapshot().pairs.items()}
          == {(p, a.weight, tuple(a.source_edge_ids)) for p, a in full.pairs.items()})

    # Shipped artifacts on disk.
    release_dirs = [
        REPO_ROOT / "out/small/release-01-mixed-upper0-bottom23",
        REPO_ROOT / "out/small/release-02-bottom-expand-upper0",
        REPO_ROOT / "out/large/release-top-level",
        REPO_ROOT / "out/large/release-expand-L1-3",
    ]
    for rel in release_dirs:
        if not rel.is_dir():
            check("交付产物目录存在：{0}".format(rel.relative_to(REPO_ROOT)), False, "请先运行 scripts 下的驱动")
            continue
        devices = load_csv(rel / "device_to_item.csv")
        edges = load_csv(rel / "edge_provenance.csv")
        graph = nx.read_graphml(str(rel / "published_graph.graphml"))
        device_ids = [row["device"] for row in devices]
        source_refs = [eid for row in edges for eid in row["source_edge_ids"].split(";") if eid]
        archive = small if "small" in str(rel) else Archive.load(REPO_ROOT / "archive/large")
        expected_ids = [e.edge_id for e in archive.edges]
        check("[{0}] 设备表每个原设备一行且唯一".format(rel.name),
              len(device_ids) == len(archive.devices) == len(set(device_ids)),
              "{0} rows / {1} archive devices".format(len(device_ids), len(archive.devices)))
        check("[{0}] 溯源表使每条原边恰好出现一次".format(rel.name),
              sorted(source_refs) == sorted(expected_ids))
        output_items = {row["output_item"] for row in devices}
        check("[{0}] GraphML 与溯源边数一致且可被 NetworkX 打开".format(rel.name),
              graph.number_of_edges() == len(edges)
              and graph.number_of_nodes() == len(output_items))
        part = co.best_partition(graph, weight="weight", random_state=0)
        check("[{0}] 成品图可被 community 库浏览".format(rel.name), set(part) == set(graph.nodes()))

    duty_report_path = REPO_ROOT / "out/large/duty-report.json"
    if duty_report_path.is_file():
        duty = json.loads(duty_report_path.read_text(encoding="utf-8"))
        verification = duty["verification"]
        check("大图值班：增量=全量、溯源一次、权重守恒",
              verification["incremental_matches_full_rebuild"]
              and verification["provenance_each_original_edge_once"]
              and verification["weight_conserved"])
        check("大图值班：只展开一支且未读无关原边",
              duty["incremental_expansion"]["original_entries_read_for_branch"]
              < duty["incremental_expansion"]["total_original_entries"]
              and verification["archive_grouping_rerun"] is False,
              "read {0}/{1}".format(
                  duty["incremental_expansion"]["original_entries_read_for_branch"],
                  duty["incremental_expansion"]["total_original_entries"]))

    failed = [name for name, ok, _ in CHECKS if not ok]
    print("\n{0} 项检查，{1} 项通过，{2} 项失败".format(len(CHECKS), len(CHECKS) - len(failed), len(failed)))
    if failed:
        print("失败项：" + "; ".join(failed))
        return 1
    print("交付验收全部通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
