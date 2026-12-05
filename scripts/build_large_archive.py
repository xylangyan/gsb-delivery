#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Materialize the *large duty* archive fixture.

This script only simulates the historical archive creation: it builds a
hierarchical weighted graph and runs Louvain once with a fixed seed, then
saves the original pairing entries (``edges.jsonl``) and the saved layer
dictionaries (``levels.json``) under ``archive/large/``.

The publication/duty path (``community.branch_publish`` and
``scripts/large_branch_duty.py``) only reads the saved dictionaries and never
calls ``generate_dendrogram``.  Re-running this script regenerates the same
archive because the Louvain random state is fixed.
"""
from __future__ import annotations

import json
import random
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import networkx as nx  # noqa: E402

import community as community_louvain  # noqa: E402

SEED = 20261206
BLOCK_SIZE = 64  # original devices per planted bottom block
BLOCKS_PER_SUPER = 4
SUPER_COUNT = 4
BLOCK_COUNT = SUPER_COUNT * BLOCKS_PER_SUPER  # 16 bottom blocks
DEVICE_COUNT = BLOCK_COUNT * BLOCK_SIZE  # 1024 devices

P_WITHIN_BLOCK = 0.12
P_WITHIN_SUPER = 0.02
P_BETWEEN_SUPER = 0.002


def build_graph(seed: int = SEED) -> nx.Graph:
    sizes = [BLOCK_SIZE] * BLOCK_COUNT
    probability = [[0.0] * BLOCK_COUNT for _ in range(BLOCK_COUNT)]
    for block in range(BLOCK_COUNT):
        super_group = block // BLOCKS_PER_SUPER
        for other in range(BLOCK_COUNT):
            if other == block:
                probability[block][other] = P_WITHIN_BLOCK
            elif other // BLOCKS_PER_SUPER == super_group:
                probability[block][other] = P_WITHIN_SUPER
            else:
                probability[block][other] = P_BETWEEN_SUPER

    graph = nx.stochastic_block_model(
        sizes, probability, seed=seed, directed=False, selfloops=False, sparse=True
    )
    graph.name = "large-hierarchical-duty"

    weight_rng = random.Random(seed + 1)
    for u, v in list(graph.edges()):
        graph[u][v]["weight"] = weight_rng.randint(1, 9)

    # A deterministic set of preserved original self-loops with real weights.
    loop_nodes = [node for node in graph.nodes() if node % 17 == 0]
    for node in loop_nodes:
        if graph.get_edge_data(node, node) is None:
            graph.add_edge(node, node, weight=weight_rng.randint(2, 15))
    return graph


def build_archive(archive_dir: Path | None = None) -> Path:
    archive_dir = archive_dir or (REPO_ROOT / "archive" / "large")
    archive_dir.mkdir(parents=True, exist_ok=True)

    graph = build_graph()
    dendrogram = community_louvain.generate_dendrogram(
        graph, weight="weight", random_state=SEED
    )

    edges_path = archive_dir / "edges.jsonl"
    with edges_path.open("w", encoding="utf-8") as handle:
        for index, (u, v, data) in enumerate(graph.edges(data=True), start=1):
            record = {
                "edge_id": "E{0:04d}".format(index),
                "u": int(u),
                "v": int(v),
                "weight": data.get("weight", 1),
            }
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    levels_payload = {
        "format": "gsb-branch-dendrogram-v1",
        "description": "大图值班档案：固定种子下当时 Louvain 得到的各层分组，仅作出刊证据，出刊时不重新训练。",
        "louvain_random_state": SEED,
        "dendrogram": [
            [[key, value] for key, value in level.items()] for level in dendrogram
        ],
    }
    (archive_dir / "levels.json").write_text(
        json.dumps(levels_payload, ensure_ascii=False), encoding="utf-8"
    )

    top_level = len(dendrogram) - 1
    top_groups = sorted(set(dendrogram[top_level].values())) if top_level > 0 else sorted(
        set(dendrogram[0].values())
    )
    meta = {
        "seed": SEED,
        "graph_name": graph.name,
        "device_count": graph.number_of_nodes(),
        "original_entry_count": graph.number_of_edges(),
        "self_loop_entry_count": sum(1 for u, v in graph.edges() if u == v),
        "block_size": BLOCK_SIZE,
        "block_count_planted": BLOCK_COUNT,
        "super_count_planted": SUPER_COUNT,
        "probabilities": {
            "within_block": P_WITHIN_BLOCK,
            "within_super": P_WITHIN_SUPER,
            "between_super": P_BETWEEN_SUPER,
        },
        "saved_level_count": len(dendrogram),
        "level0_group_count": len(set(dendrogram[0].values())),
        "top_level": top_level,
        "top_group_count": len(top_groups),
        "top_groups": top_groups,
    }
    (archive_dir / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print("大图档案已写入 {0}".format(archive_dir))
    print(json.dumps(meta, ensure_ascii=False, indent=2))
    return archive_dir


def main() -> int:
    build_archive()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
