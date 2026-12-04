# Copyright (C) 2026 Breezy Developers
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.

"""Local line-root lookup for an approved version graph.

The input is a JSON object::

    {
      "versions": {"base": ["a", "b"], "final": ["a", "b"]},
      "edges": [["base", "final"]],
      "target": "final",
      "source": "base"
    }

The command only reads the supplied graph.  It never rewrites history and
it does not change the ordinary ``python -m patiencediff`` diff command.
"""

import argparse
import json
import sys
from typing import List, Optional, Sequence

from .provenance import (
    OriginRecord,
    ProvenanceError,
    ProvenanceGraph,
    RouteFragment,
    Ticket,
)


def _parse_lines(values: Sequence[str]) -> List[int]:
    return [int(value) for value in values]


def _load_graph(
    document: dict,
) -> ProvenanceGraph:
    versions = document.get("versions")
    if not isinstance(versions, dict):
        raise ValueError("input needs a 'versions' object")
    edges = document.get("edges", [])
    if not isinstance(edges, list):
        raise ValueError("'edges' must be a list of [old, new] pairs")
    return ProvenanceGraph(versions, [tuple(edge) for edge in edges])


def _fragment(
    document: dict, arguments: argparse.Namespace
) -> Optional[RouteFragment]:
    receipt = document.get("receipt") or {}
    versions = receipt.get("versions", [])
    edges = receipt.get("edges", [])
    origins = receipt.get("origins", [])
    if arguments.versions:
        versions = list(arguments.versions)
    if arguments.edges:
        edges = [edge.split(">", 1) for edge in arguments.edges]
    if not versions and not edges and not origins:
        return None
    return RouteFragment(
        versions=tuple(versions),
        edges=tuple(tuple(edge) for edge in edges),
        origins=tuple(
            OriginRecord(item["version"], int(item["index"]))
            for item in origins
        ),
    )


def _tickets(document: dict, arguments: argparse.Namespace) -> List[Ticket]:
    tickets = []
    receipt = document.get("tickets") or []
    for item in receipt:
        tickets.append(
            Ticket(
                int(item["line"]) - 1,
                OriginRecord(item["version"], int(item["index"])),
            )
        )
    for raw in arguments.ticket:
        line_text, origin_text = raw.split("=", 1)
        version, index_text = origin_text.rsplit(":", 1)
        tickets.append(
            Ticket(
                int(line_text) - 1,
                OriginRecord(version, int(index_text)),
            )
        )
    return tickets


def _query_lines(document: dict, arguments: argparse.Namespace) -> List[int]:
    values = document.get("lines") or []
    lines = [int(value) - 1 for value in values]
    if arguments.line:
        lines.extend(line - 1 for line in _parse_lines(arguments.line))
    return lines


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser."""
    parser = argparse.ArgumentParser(
        prog="patiencediff-roots",
        description="Look up possible root occurrences for target lines.",
    )
    parser.add_argument(
        "graph",
        help="JSON graph file, or '-' to read standard input",
    )
    parser.add_argument(
        "--target",
        help="target version id (defaults to the graph document)",
    )
    parser.add_argument(
        "--source",
        help="one feasible source version id",
    )
    parser.add_argument(
        "--sources",
        nargs="+",
        help="several feasible source version ids",
    )
    parser.add_argument(
        "--line",
        action="append",
        default=[],
        help="target line number, one based; repeat as needed",
    )
    parser.add_argument(
        "--range",
        nargs=2,
        metavar=("START", "END"),
        help="one-based inclusive line range",
    )
    parser.add_argument(
        "--ticket",
        action="append",
        default=[],
        metavar="LINE=ORIGIN:INDEX",
        help="pin a target line to one zero-based origin occurrence",
    )
    parser.add_argument(
        "--version",
        dest="versions",
        action="append",
        default=[],
        help="retained receipt version id; repeat as needed",
    )
    parser.add_argument(
        "--edge",
        dest="edges",
        action="append",
        default=[],
        help="retained receipt edge OLD>NEW; repeat as needed",
    )
    parser.add_argument(
        "--pretty",
        action="store_true",
        help="indent JSON output",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Run one root lookup and print JSON."""
    parser = build_parser()
    arguments = parser.parse_args(argv)
    try:
        if arguments.graph == "-":
            document = json.load(sys.stdin)
        else:
            with open(arguments.graph) as handle:
                document = json.load(handle)
        graph = _load_graph(document)
        target = arguments.target or document.get("target")
        if not target:
            parser.error("no target version; pass --target")
        source = arguments.source
        if not arguments.sources:
            source = source or document.get("source")
        lines = _query_lines(document, arguments)
        start = end = None
        if arguments.range:
            start = int(arguments.range[0]) - 1
            end = int(arguments.range[1])
        fragment = _fragment(document, arguments)
        tickets = _tickets(document, arguments)

        if start is not None:
            result = graph.range_account(
                target,
                start,
                end,
                source=source,
                sources=arguments.sources,
                fragment=fragment,
            )
            payload = result.to_dict()
        else:
            if not lines and not tickets:
                parser.error("pass --line, --range, or --ticket")
            query = graph.query(
                target,
                lines,
                source=source,
                sources=arguments.sources,
                fragment=fragment,
                tickets=tickets,
            )
            payload = query.to_dict()
        json.dump(
            payload,
            sys.stdout,
            ensure_ascii=False,
            indent=2 if arguments.pretty else None,
            sort_keys=True,
        )
        sys.stdout.write("\n")
        return 0
    except (OSError, ValueError, ProvenanceError) as error:
        print(f"patiencediff-roots: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
