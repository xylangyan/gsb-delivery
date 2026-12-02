# -*- coding: utf-8 -*-
"""Command line client for source-aware incremental hierarchy inference."""

import argparse
import json
import logging
import sys

from .provenance import (
    HIERARCHY_PREDICATES,
    HierarchyLedger,
    _canonical_edge,
    load_snapshot,
)
from .rdftools import read_rdf


def _load_relations(filename, infmt=None):
    rdf = read_rdf([filename], infmt)
    relations = []
    for subject, predicate, obj in sorted(rdf):
        if predicate in HIERARCHY_PREDICATES:
            relations.append(_canonical_edge(subject, predicate, obj))
    return relations


def _parse_edge(value):
    if '>' in value:
        child, parent = value.split('>', 1)
        return child.strip(), parent.strip()
    if ',' in value:
        child, parent = value.split(',', 1)
        return child.strip(), parent.strip()
    raise ValueError("edge must be CHILD>PARENT or CHILD,PARENT: %s" % value)


def _emit(data, destination):
    text = json.dumps(data, indent=2, sort_keys=True) + "\n"
    if destination == '-':
        sys.stdout.write(text)
    else:
        with open(destination, 'w', encoding='utf-8') as fp:
            fp.write(text)


def build_parser():
    parser = argparse.ArgumentParser(
        description="Source-aware incremental SKOS hierarchy inference.")
    parser.add_argument(
        '-c', '--catalogue', help='Snapshot JSON to resume; otherwise a new '
        'merged catalogue is created.')
    parser.add_argument(
        '-s', '--source', help='Source identifier for relations being applied.')
    parser.add_argument(
        '-a', '--add', metavar='FILE', action='append', default=[],
        help='RDF input whose hierarchy relations are asserted by --source.')
    parser.add_argument(
        '-w', '--withdraw', metavar='EDGE', action='append', default=[],
        help='Withdraw CHILD>PARENT for --source.')
    parser.add_argument(
        '-o', '--output', default='-',
        help='Output snapshot JSON (default stdout).')
    parser.add_argument(
        '-t', '--changes', metavar='FILE',
        help='Also write only the change records to FILE.')
    parser.add_argument(
        '--conflict-policy', default='quarantine',
        choices=('quarantine', 'reject', 'keep'),
        help='How to treat a source relation that creates a hierarchy cycle.')
    parser.add_argument(
        '--recorded-at', help='Timestamp for this withdrawal batch, in '
        'ISO 8601 form, e.g. 2026-12-03T00:00:00Z.')
    parser.add_argument(
        '-f', '--from-format', help='Input RDF format.')
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format='%(levelname)s: %(message)s')

    if args.catalogue:
        ledger = load_snapshot(args.catalogue)
    else:
        ledger = HierarchyLedger('merged')
    ledger.conflict_policy = args.conflict_policy

    source = args.source or 'unspecified'
    changes = []
    for filename in args.add:
        relations = _load_relations(filename, args.from_format)
        for child, parent in relations:
            changes.extend(ledger.add(
                child, parent, source=source,
                recorded_at=args.recorded_at))
    for value in args.withdraw:
        child, parent = _parse_edge(value)
        changes.extend(ledger.withdraw(
            child, parent, source=source,
            recorded_at=args.recorded_at))

    _emit(ledger.snapshot(), args.output)
    if args.changes:
        _emit(changes, args.changes)
    return 0


if __name__ == '__main__':
    sys.exit(main())
