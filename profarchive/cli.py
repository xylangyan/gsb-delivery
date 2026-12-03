"""Command line interface for the correction-aware profile archive."""

import argparse
import json
import sys

import gprof2dot

from .archive import Archive
from .ingest import parse_native, supported_formats
from .model import Correction, RawProfile, build_gprof2dot_profile, run_gprof2dot_pipeline


def _print_json(obj):
    json.dump(obj, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")


def _load_raw_input(path):
    with open(path, "r", encoding="utf-8") as fp:
        return RawProfile.load(fp)


def cmd_ingest(args):
    archive = Archive(args.archive)
    if args.native_format:
        raw = parse_native(args.input, args.native_format)
    else:
        raw = _load_raw_input(args.input)
    snapshot_id = archive.add_snapshot(raw, label=args.label)
    _print_json({"snapshot": snapshot_id, "total": raw.total,
                 "functions": len(raw.function_ids()), "edges": len(raw.edge_counts)})


def cmd_correction(args):
    archive = Archive(args.archive)
    payload = json.load(open(args.file, "r", encoding="utf-8"))
    correction = Correction(
        self_time={item["id"]: item["self_time"] for item in payload.get("self_time", [])},
        edges={
            (item["caller"], item["callee"]): item["calls"]
            for item in payload.get("edges", [])
        },
        note=payload.get("note", ""),
    )
    correction_id = archive.add_correction(correction, label=args.label)
    _print_json({"correction": correction_id})


def cmd_commit(args):
    archive = Archive(args.archive)
    correction_ids = [item.strip() for item in args.corrections.split(",") if item.strip()]
    version = archive.commit_version(args.snapshot, correction_ids, label=args.label)
    _print_json({"version": version})


def cmd_versions(args):
    archive = Archive.open(args.archive)
    _print_json({"versions": archive.list_versions()})


def _open_view(args):
    return Archive.open(args.archive).view(args.version)


def _query_function(view, fid):
    computed = view.computed
    if fid not in computed.raw.function_ids():
        raise KeyError("unknown function: %r" % fid)
    return {
        "id": fid,
        "self_time": computed.function_self_time(fid),
        "self_ratio": computed.function_self_ratio(fid),
        "total_ratio": computed.function_total_ratio(fid),
        "in_cycle": computed.function_in_cycle(fid),
    }


def _query_edge(view, caller, callee):
    computed = view.computed
    count = computed.edge_count(caller, callee)
    result = {
        "caller": caller,
        "callee": callee,
        "calls": count,
        "exists": count > 0,
    }
    if count:
        result["call_ratio"] = computed.edge_call_ratio(caller, callee)
        result["edge_ratio"] = computed.edge_ratio(caller, callee)
        result["component_edge_ratio"] = computed.component_edge_ratio(caller, callee)
    return result


def _parse_edge(spec):
    parts = [item.strip() for item in spec.split("->")]
    if len(parts) != 2 or not all(parts):
        raise ValueError("edge must be given as CALLER->CALLEE, got %r" % spec)
    return parts


def cmd_query(args):
    view = _open_view(args)
    result = {"version": view.version, "total": view.raw.total}
    if args.cycles:
        # Graph-wide cycle introspection; a single-function query does not
        # need it and stays scoped to the function's component.
        result["cycles"] = view.computed.cycles()
    if args.function:
        result["functions"] = [_query_function(view, fid) for fid in args.function]
    if args.edge:
        result["edges"] = [
            _query_edge(view, *_parse_edge(spec)) for spec in args.edge
        ]
    if args.node_threshold is not None or args.edge_threshold is not None:
        node_thres = args.node_threshold if args.node_threshold is not None else 0.0
        edge_thres = args.edge_threshold if args.edge_threshold is not None else 0.0
        pruned = view.pruned_view(node_thres, edge_thres)
        result["pruned"] = {
            "node_threshold": node_thres,
            "edge_threshold": edge_thres,
            "nodes": pruned.nodes,
            "entry_nodes": pruned.entry_nodes(),
            "edges": [{"caller": a, "callee": b} for a, b in pruned.edges],
        }
    _print_json(result)


def cmd_diff(args):
    archive = Archive.open(args.archive)
    diff = archive.view(args.old_version).diff(archive.view(args.new_version))
    _print_json(diff.to_dict())


def cmd_graph(args):
    view = _open_view(args)
    profile = run_gprof2dot_pipeline(build_gprof2dot_profile(view.raw))
    if args.node_threshold is not None or args.edge_threshold is not None:
        node_thres = args.node_threshold if args.node_threshold is not None else 0.5
        edge_thres = args.edge_threshold if args.edge_threshold is not None else 0.1
        profile.prune(node_thres, edge_thres, None, False)
    writer = gprof2dot.DotWriter(sys.stdout)
    writer.graph(profile, gprof2dot.themes["color"])


def cmd_components(args):
    view = _open_view(args)
    computed = view.computed
    payload = []
    for component in computed.components():
        members = sorted(component)
        computed.recompute_components(component)
        payload.append({
            "members": members,
            "self_time": sum(computed.raw.self_time.get(node, 0) for node in members),
            "functions": [
                {
                    "id": fid,
                    "total_ratio_full": computed.function_total_ratio(fid),
                    "total_ratio_component": computed.component_function_total_ratio(fid),
                }
                for fid in members
            ],
        })
    _print_json({"version": view.version, "total": view.raw.total, "components": payload})


def cmd_check(args):
    """Cross-check component and full builds against the native gprof2dot run."""

    view = _open_view(args)
    computed = view.computed
    failures = []

    native_profile = run_gprof2dot_pipeline(build_gprof2dot_profile(view.raw))
    for fid in sorted(computed.raw.function_ids()):
        full_value = computed.function_total_ratio(fid)
        component_value = computed.component_function_total_ratio(fid)
        native_function = next(f for f in native_profile.functions.values() if f.name == fid)
        native_value = native_function[gprof2dot.TOTAL_TIME_RATIO]
        if abs(full_value - native_value) > 1e-12:
            failures.append({"id": fid, "full": full_value, "native": native_value})
        if abs(component_value - native_value) > 1e-12:
            failures.append({"id": fid, "component": component_value, "native": native_value})
    for pair in sorted(computed.raw.edge_counts):
        full_value = computed.edge_ratio(*pair)
        component_value = computed.component_edge_ratio(*pair)
        caller_fn = next(f for f in native_profile.functions.values() if f.name == pair[0])
        callee = next(f for f in native_profile.functions.values() if f.name == pair[1])
        native_value = caller_fn.calls[callee.id][gprof2dot.TOTAL_TIME_RATIO]
        if abs(full_value - native_value) > 1e-12 or abs(component_value - native_value) > 1e-12:
            failures.append({"edge": pair, "full": full_value,
                             "component": component_value, "native": native_value})

    _print_json({
        "version": view.version,
        "checked_functions": len(computed.raw.function_ids()),
        "checked_edges": len(computed.raw.edge_counts),
        "failures": failures,
        "ok": not failures,
    })
    if failures:
        sys.exit(1)


def build_parser():
    parser = argparse.ArgumentParser(prog="profarchive", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    ingest = sub.add_parser("ingest", help="archive a raw or native profile snapshot")
    ingest.add_argument("archive")
    ingest.add_argument("input")
    ingest.add_argument("--native-format", choices=supported_formats(),
                        help="parse a native gprof2dot input instead of a raw JSON file")
    ingest.add_argument("--label", default="")
    ingest.set_defaults(func=cmd_ingest)

    correction = sub.add_parser("correction", help="store a correction sheet")
    correction.add_argument("archive")
    correction.add_argument("file")
    correction.add_argument("--label", default="")
    correction.set_defaults(func=cmd_correction)

    commit = sub.add_parser("commit", help="freeze a snapshot plus corrections as a version")
    commit.add_argument("archive")
    commit.add_argument("--snapshot", required=True)
    commit.add_argument("--corrections", default="", help="comma separated correction ids")
    commit.add_argument("--label", default="")
    commit.set_defaults(func=cmd_commit)

    versions = sub.add_parser("versions", help="list signed versions")
    versions.add_argument("archive")
    versions.set_defaults(func=cmd_versions)

    query = sub.add_parser("query", help="query functions, arrows and pruning of a version")
    query.add_argument("archive")
    query.add_argument("version", type=int)
    query.add_argument("--function", action="append", help="function id, repeatable")
    query.add_argument("--edge", action="append", help="arrow as CALLER->CALLEE, repeatable")
    query.add_argument("--node-threshold", type=float, dest="node_threshold")
    query.add_argument("--edge-threshold", type=float, dest="edge_threshold")
    query.add_argument("--cycles", action="store_true",
                        help="include graph-wide cycle listing (full rebuild)")
    query.set_defaults(func=cmd_query)

    diff = sub.add_parser("diff", help="raw counts and ratio changes between two versions")
    diff.add_argument("archive")
    diff.add_argument("old_version", type=int)
    diff.add_argument("new_version", type=int)
    diff.set_defaults(func=cmd_diff)

    graph = sub.add_parser("graph", help="emit a gprof2dot DOT graph for a version")
    graph.add_argument("archive")
    graph.add_argument("version", type=int)
    graph.add_argument("--node-threshold", type=float, dest="node_threshold")
    graph.add_argument("--edge-threshold", type=float, dest="edge_threshold")
    graph.set_defaults(func=cmd_graph)

    components = sub.add_parser("components", help="show component-scoped recomputation")
    components.add_argument("archive")
    components.add_argument("version", type=int)
    components.set_defaults(func=cmd_components)

    check = sub.add_parser("check", help="cross-check full and component builds with gprof2dot")
    check.add_argument("archive")
    check.add_argument("version", type=int)
    check.set_defaults(func=cmd_check)

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.func(args)
    except (KeyError, ValueError, FileNotFoundError) as exc:
        sys.stderr.write("error: %s\n" % exc)
        sys.exit(2)


if __name__ == "__main__":
    main()
