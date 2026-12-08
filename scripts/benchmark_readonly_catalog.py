import argparse
import json
import pathlib
import resource
import sys
import time

WORKSPACE = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WORKSPACE))

from drain3.drain import Drain, LogCluster  # noqa: E402
from drain3.readonly_catalog import serialize_drain_state  # noqa: E402


def generate(root: pathlib.Path) -> None:
    input_dir = root / "input"
    input_dir.mkdir(parents=True, exist_ok=True)
    cluster_count = 50000
    licensed_count = 1000
    shift_size = 250

    source = Drain(depth=4, sim_th=0.4, max_children=100, param_str="<*>")
    for cluster_id in range(1, cluster_count + 1):
        group = cluster_id % 50
        first_token = f"zone{chr(97 + group % 26)}{chr(97 + (group // 26) % 26)}"
        tokens = [
            first_token,
            f"node{cluster_id % 500}",
            f"event{cluster_id % 2000}",
            f"code{cluster_id % 100}",
        ]
        cluster = LogCluster(tokens, cluster_id)
        cluster.size = 1000 + cluster_id % 500
        source.id_to_cluster[cluster_id] = cluster
        source.add_seq_to_prefix_tree(source.root_node, cluster)
    source.clusters_counter = cluster_count

    state_path = input_dir / "source.bin"
    state_path.write_bytes(serialize_drain_state(source, compress=True))

    reviews = []
    for cluster_id in range(1, licensed_count + 1):
        shift_index = (cluster_id - 1) // shift_size
        cluster = source.id_to_cluster[cluster_id]
        reviews.append(
            {
                "row_id": f"r{cluster_id:04d}",
                "message": cluster.get_template(),
                "strategy": "fallback",
                "ticket_id": f"shift-{shift_index}",
                "expected_cluster_id": cluster_id,
                "revision": 1,
            }
        )
    reviews_path = input_dir / "reviews.jsonl"
    reviews_path.write_text(
        "".join(json.dumps(review, ensure_ascii=False) + "\n" for review in reviews),
        encoding="utf-8",
    )

    tickets = []
    station_names = ["甲班", "乙班", "丙班", "丁班"]
    for shift_index in range(4):
        start = shift_index * shift_size + 1
        end = (shift_index + 1) * shift_size
        tickets.append(
            {
                "ticket_id": f"shift-{shift_index}",
                "station": station_names[shift_index],
                "signer": f"signer-{shift_index + 1}",
                "cluster_ids": list(range(start, end + 1)),
                "signature": f"benchmark-signature-{shift_index}",
            }
        )
    (input_dir / "tickets.json").write_text(
        json.dumps(tickets, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "generated": str(root),
                "source_state_bytes": state_path.stat().st_size,
                "reviews": len(reviews),
                "tickets": len(tickets),
            },
            ensure_ascii=False,
        )
    )


def query(
    root: pathlib.Path, catalog: str, reviews_path: pathlib.Path, strategy: str
) -> None:
    from drain3 import TemplateMiner
    from drain3.file_persistence import FilePersistence
    from drain3.template_miner_config import TemplateMinerConfig

    config = TemplateMinerConfig()
    miner = TemplateMiner(persistence_handler=FilePersistence(catalog), config=config)
    reviews = [
        json.loads(line)
        for line in reviews_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    messages = [review["message"] for review in reviews]

    started = time.perf_counter()
    matched_ids = []
    for message in messages:
        cluster = miner.match(message, strategy)
        matched_ids.append(cluster.cluster_id if cluster is not None else None)
    elapsed = time.perf_counter() - started
    max_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    expected = [review.get("expected_cluster_id") for review in reviews]
    correct = sum(
        actual == wanted
        for actual, wanted in zip(matched_ids, expected)
        if wanted is not None
    )
    print(
        json.dumps(
            {
                "catalog": catalog,
                "strategy": strategy,
                "query_count": len(messages),
                "elapsed_seconds": elapsed,
                "max_rss_bytes": max_rss,
                "correct_expected": correct,
                "cluster_count": len(miner.drain.clusters),
            },
            ensure_ascii=False,
        )
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    generate_parser = subparsers.add_parser("generate")
    generate_parser.add_argument("--root", default=str(WORKSPACE / ".drc-bench"))
    query_parser = subparsers.add_parser("query")
    query_parser.add_argument("--root", default=str(WORKSPACE / ".drc-bench"))
    query_parser.add_argument("--catalog", required=True)
    query_parser.add_argument("--reviews", required=True)
    query_parser.add_argument("--strategy", default="fallback")
    args = parser.parse_args()
    root = pathlib.Path(args.root)
    if args.command == "generate":
        generate(root)
    else:
        query(root, args.catalog, pathlib.Path(args.reviews), args.strategy)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
