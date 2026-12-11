# -*- coding: utf-8 -*-
"""Command line client for the shared-vocabulary publishing layer."""

import argparse
import json
import logging
import sys

from .errors import PublishError
from .publisher import publish_initial, publish_update


def build_parser():
    parser = argparse.ArgumentParser(
        prog="skosify-publish",
        description="Publish a shared SKOS vocabulary atomically.",
    )
    parser.add_argument("vocabulary", help="RDF file holding the shared vocabulary")
    parser.add_argument(
        "--ticket",
        default=None,
        help="RDF file holding ticket changes and approvals (default: empty)",
    )
    parser.add_argument(
        "--from-format", default=None, help="Input RDF format for the vocabulary"
    )
    parser.add_argument(
        "--ticket-format", default=None, help="Input RDF format for the ticket"
    )
    parser.add_argument(
        "--store", default="publication", help="Publication store directory"
    )
    parser.add_argument(
        "--initial",
        action="store_true",
        help="Start a new publication even if a current generation exists",
    )
    parser.add_argument(
        "--collection",
        action="append",
        default=None,
        help="Restrict publication to this collection URI (repeatable)",
    )
    parser.add_argument(
        "-q", "--quiet", action="store_true", help="Suppress log output"
    )
    return parser


def _write_result(value):
    json.dump(value, sys.stdout, ensure_ascii=False, sort_keys=True, indent=2)
    sys.stdout.write("\n")


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.quiet:
        logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    if args.ticket is None:
        from rdflib import Graph

        ticket = Graph()
        ticket_format = None
    else:
        ticket = args.ticket
        ticket_format = args.ticket_format

    publish = publish_initial if args.initial else publish_update
    try:
        outcome = publish(
            ticket, args.vocabulary, args.from_format, ticket_format,
            args.store, collections=args.collection,
        )
    except PublishError as error:
        _write_result(error.as_dict())
        return 2
    receipt = outcome.receipt()
    receipt["generation"] = outcome.image.generation
    receipt["affectedCollections"] = outcome.affected
    receipt["reusedCollections"] = outcome.unaffected or []
    receipt["readBack"] = _read_back(outcome)
    _write_result(receipt)
    return 0


def _read_back(outcome):
    """Run both read paths over every affected collection and reader mode."""
    from .reader import reader_view
    from .store import display_published

    graph = outcome.image.load_graph()
    checks = []
    for collection in outcome.affected:
        for mode in sorted({entry["reader"] for entry in outcome.post}):
            from_index = display_published(
                outcome.image, collection, mode, root=outcome.store.root
            )
            from_rdf = reader_view(graph, collection, mode)
            index_names = {
                concept: entry["value"] for concept, entry in from_index.items()
            }
            rdf_names = {
                concept: entry["value"] for concept, entry in from_rdf.items()
            }
            checks.append(
                {
                    "collection": collection,
                    "reader": mode,
                    "displayed": len(index_names),
                    "agree": index_names == rdf_names,
                }
            )
    return checks


if __name__ == "__main__":
    sys.exit(main())
