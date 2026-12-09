#!/usr/bin/env python
"""Compare two community releases and print the reconciliation report.

Usage::

    python -m community.lineage_cli previous.json current.json

Both inputs are JSON documents with a ``partition`` mapping and optional
``evidence``, ``edges`` and ``anchors``.  Output is JSON on stdout and a
summary on stderr.
"""
import argparse
import json
import sys

from .lineage import Anchor, CommunityLineage, Period


def _load_period(document, name):
    evidence = document.get("evidence")
    edges = document.get("edges")
    if isinstance(edges, dict):
        edges = [((key,) if isinstance(key, str) else tuple(key), weight)
                 for key, weight in edges.items()]
    elif isinstance(edges, list):
        edges = [tuple(entry) for entry in edges]
    partition = document["partition"]
    if isinstance(partition, dict):
        partition = {_maybe_int(node): _maybe_int(label)
                     for node, label in partition.items()}
    return Period(partition,
                  name=document.get("name", name),
                  evidence={_maybe_int(node): state
                            for node, state in (evidence or {}).items()},
                  edges=edges,
                  native_score=document.get("native_score"),
                  dendrogram=document.get("dendrogram"))


def _maybe_int(value):
    if isinstance(value, str) and value.lstrip("-").isdigit():
        return int(value)
    return value


def _load_anchors(document):
    anchors = []
    for entry in document.get("anchors", []):
        anchors.append(Anchor(
            old_labels=entry.get("old_labels", entry.get("old")),
            new_community=entry.get("new_community", entry.get("new")),
            members=entry.get("members", ()),
            signed_by=entry.get("signed_by"),
            signature=entry.get("signature"),
            verified=entry.get("verified", True),
            note=entry.get("note"),
        ))
    return anchors


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Reconcile two consecutive community releases")
    parser.add_argument("previous", help="previous period JSON file")
    parser.add_argument("current", help="current period JSON file")
    parser.add_argument("--anchors", help="separate signed anchors JSON file")
    parser.add_argument("--share-min", type=float, default=0.25,
                        help="minimum relative overlap for a material "
                             "relation")
    parser.add_argument("--recheck", action="store_true",
                        help="include membership, weights and scores")
    args = parser.parse_args(argv)

    with open(args.previous) as handle:
        previous_doc = json.load(handle)
    with open(args.current) as handle:
        current_doc = json.load(handle)
    anchor_doc = previous_doc if "anchors" in previous_doc else {}
    if args.anchors:
        with open(args.anchors) as handle:
            anchor_doc = json.load(handle)

    previous = _load_period(previous_doc, "previous")
    current = _load_period(current_doc, "current")
    lineage = CommunityLineage(previous, current,
                               anchors=_load_anchors(anchor_doc),
                               share_min=args.share_min)

    report = lineage.summary()
    if args.recheck:
        report["recheck"] = {
            "previous": lineage.recheck("previous", include_weights=True),
            "current": lineage.recheck("current", include_weights=True),
        }
    json.dump(report, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")

    print("continuations: %d, splits: %d, merges: %d, new: %d, dissolved: %d"
          % (len(report["continuations"]), len(report["splits"]),
             len(report["merges"]), len(report["new_communities"]),
             len(report["dissolved_communities"])), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
