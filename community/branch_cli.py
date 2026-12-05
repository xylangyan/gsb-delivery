# -*- coding: utf-8 -*-
"""Command line entry point for branch-wise layer publications.

Examples
--------
Publish the first small-graph release (upper group 0 plus bottom groups 2, 3):

    python -m community.branch_cli publish \\
        --archive archive/small \\
        --spec L1#0 --spec L0#2 --spec L0#3 \\
        --out out/small/release-01-mixed

Trace a finished self-loop back to its original entries:

    python -m community.branch_cli trace \\
        --release out/small/release-01-mixed \\
        --edge OE004

Cross-check a whole-level selection against partition_at_level + induced_graph:

    python -m community.branch_cli crosscheck --archive archive/small --levels 0,1
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import networkx as nx

from .branch_publish import (
    Archive,
    BranchPublishError,
    IncompleteSelection,
    SelectionConflict,
    UnknownItemError,
    build_view,
    canonical_pair,
    crosscheck_level,
    load_release_provenance,
    write_release,
)


def _print_json(payload: Any, stream=None) -> None:
    if stream is None:
        stream = sys.stdout
    json.dump(payload, stream, ensure_ascii=False, indent=2, default=str)
    stream.write("\n")


def cmd_publish(args: argparse.Namespace) -> int:
    archive = Archive.load(args.archive)
    try:
        view = build_view(archive, args.spec, release_name=args.name)
        paths = write_release(view, args.out, name=args.name)
    except SelectionConflict as exc:
        print(str(exc), file=sys.stderr)
        _print_json({"ok": False, "error": "SelectionConflict", "reports": exc.reports}, sys.stderr)
        return 2
    except (IncompleteSelection, UnknownItemError, BranchPublishError) as exc:
        print("签发失败：{0}".format(exc), file=sys.stderr)
        return 2

    payload = {
        "ok": True,
        "out_dir": str(Path(args.out).resolve()),
        "release_name": args.name or Path(args.out).name,
        "specs": view.request_specs,
        "output_items": [item.key for item in view.items],
        "graph_nodes": view.graph.number_of_nodes(),
        "graph_edges": view.graph.number_of_edges(),
        "weight_totals": view.weight_totals(),
        "provenance_audit": view.provenance_audit(),
        "artifacts": {name: str(path) for name, path in paths.items()},
    }
    _print_json(payload)
    return 0


def cmd_crosscheck(args: argparse.Namespace) -> int:
    archive = Archive.load(args.archive)
    levels = [int(token) for token in args.levels.split(",") if token.strip()]
    reports = [crosscheck_level(archive, level) for level in levels]
    if args.report:
        Path(args.report).write_text(
            json.dumps({"reports": reports}, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
    _print_json({"ok": all(r["matches_partition_at_level_and_induced_graph"] for r in reports),
                 "reports": reports})
    return 0 if all(r["matches_partition_at_level_and_induced_graph"] for r in reports) else 1


def cmd_trace(args: argparse.Namespace) -> int:
    rows = load_release_provenance(args.release)
    matched: List[Dict[str, Any]] = []
    for row in rows:
        if args.edge and row["output_edge_id"] != args.edge:
            continue
        if args.pair:
            left, right = [part.strip() for part in args.pair.split(",", 1)]
            if canonical_pair(row["item_a"], row["item_b"]) != canonical_pair(left, right):
                continue
        matched.append(row)

    if not matched:
        print("未在 {0} 的 edge_provenance.csv 中找到匹配成品边".format(args.release), file=sys.stderr)
        return 3

    archive = None
    if args.archive:
        archive = Archive.load(args.archive)

    results = []
    for row in matched:
        entries = json.loads(row["source_entries_json"])
        if archive is not None:
            for entry in entries:
                original = archive.edge_by_id.get(entry["edge_id"])
                if original is not None:
                    entry["archive_record"] = original.to_dict()
        raw_weight = row["weight"]
        try:
            published_weight = int(raw_weight)
            if str(published_weight) != str(raw_weight):
                published_weight = float(raw_weight)
        except (TypeError, ValueError):
            published_weight = raw_weight
        results.append(
            {
                "output_edge_id": row["output_edge_id"],
                "item_a": row["item_a"],
                "item_b": row["item_b"],
                "is_self_loop": row["is_self_loop"] == "true",
                "published_weight": published_weight,
                "source_edge_ids": row["source_edge_ids"].split(";") if row["source_edge_ids"] else [],
                "original_entries": entries,
            }
        )
    _print_json({"release": args.release, "traces": results})
    return 0


def cmd_conflict_check(args: argparse.Namespace) -> int:
    archive = Archive.load(args.archive)
    try:
        items = archive.resolve_selection(args.spec)
    except SelectionConflict as exc:
        _print_json({"conflict": True, "reports": exc.reports})
        return 2
    except (IncompleteSelection, UnknownItemError, BranchPublishError) as exc:
        _print_json({"conflict": False, "invalid": True, "error": str(exc)})
        return 2
    _print_json(
        {
            "conflict": False,
            "valid": True,
            "items": [item.to_dict() for item in items],
        }
    )
    return 0


def cmd_browse(args: argparse.Namespace) -> int:
    graph = nx.read_graphml(args.graphml)
    print("GraphML 已用普通 NetworkX 打开：{0}".format(args.graphml))
    print("nodes={0} edges={1} weight_sum={2}".format(
        graph.number_of_nodes(), graph.number_of_edges(),
        graph.size(weight="weight"),
    ))
    for node, data in graph.nodes(data=True):
        print("  node {0}: kind={1} level={2} group={3} members=[{4}]".format(
            node, data.get("kind"), data.get("level"), data.get("group"), data.get("members")
        ))
    for u, v, data in graph.edges(data=True):
        print("  edge {0} {1} -- {2} weight={3} sources={4}".format(
            data.get("output_edge_id"), u, v, data.get("weight"), data.get("source_edge_ids")
        ))
    try:
        import community as community_louvain

        partition = community_louvain.best_partition(graph, weight="weight", random_state=0)
        modularity = community_louvain.modularity(partition, graph, weight="weight")
        print("community 库可浏览：best_partition={0} modularity={1:.6f}".format(partition, modularity))
    except Exception as exc:  # pragma: no cover - browsing diagnostic
        print("community 库浏览失败：{0}: {1}".format(type(exc).__name__, exc), file=sys.stderr)
        return 4
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m community.branch_cli",
        description="按分支取层的出刊：选择层组/原设备，生成成品图、设备出项表与原边溯源。",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    publish = sub.add_parser("publish", help="按签发选择出刊并写出 GraphML/CSV/清单")
    publish.add_argument("--archive", required=True, help="档案目录（含 edges.jsonl 与 levels.json）")
    publish.add_argument("--spec", action="append", default=[], required=True,
                         help="签发项，可重复；如 L1#0、L0#2、DEV:A")
    publish.add_argument("--out", required=True, help="出刊产物目录")
    publish.add_argument("--name", default=None, help="出刊名称（默认取目录名）")
    publish.set_defaults(func=cmd_publish)

    cross = sub.add_parser("crosscheck", help="整层选择与 partition_at_level+induced_graph 对拍")
    cross.add_argument("--archive", required=True)
    cross.add_argument("--levels", default="0", help="逗号分隔的层号，如 0,1")
    cross.add_argument("--report", default=None, help="可选：把对拍报告写入 JSON 文件")
    cross.set_defaults(func=cmd_crosscheck)

    trace = sub.add_parser("trace", help="从成品边/自环回查原边入口")
    trace.add_argument("--release", required=True, help="出刊目录（含 edge_provenance.csv）")
    trace.add_argument("--edge", default=None, help="成品边号，如 OE004")
    trace.add_argument("--pair", default=None, help="成品端点对，如 'L1#0,L1#0'（自环两端相同）")
    trace.add_argument("--archive", default=None, help="可选档案目录，用于附档案原记录")
    trace.set_defaults(func=cmd_trace)

    conflict = sub.add_parser("conflict-check", help="检查签发选择是否有同路重叠冲突")
    conflict.add_argument("--archive", required=True)
    conflict.add_argument("--spec", action="append", default=[], required=True)
    conflict.set_defaults(func=cmd_conflict_check)

    browse = sub.add_parser("browse", help="用 NetworkX 与 community 库浏览已交付 GraphML")
    browse.add_argument("graphml", help="published_graph.graphml 路径")
    browse.set_defaults(func=cmd_browse)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
