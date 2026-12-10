"""Command line interface for the monthly reconciliation engine.

Examples
--------
python -m monthly_recon build --case scenario_62480 --out deliverables
python -m monthly_recon reopen --case scenario_62480 --version v2
python -m monthly_recon solutions --case scenario_62480 --handover HC-B-2026-08
python -m monthly_recon diff --case scenario_62480 --handover HC-B-2026-08 \
    --a HC-B-2026-08-S1 --b HC-B-2026-08-S2
python -m monthly_recon check --case scenario_62480
python -m monthly_recon sdmx-ingest --case scenario_62480
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .bundle import load_case
from .pipeline import build_deliverables, run_checks
from .render import markdown_table
from .sdmx_io import read_sdmx_csv_observations
from .solver import diff_schemes
from .table import audit_receipts, build_current_table, solve_all


def _print_json(payload: object) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def cmd_build(args: argparse.Namespace) -> int:
    manifest = build_deliverables(args.case, args.out)
    print(f"[ok] deliverables written under {Path(args.out) / manifest['case_id']}")
    print(
        f"[ok] table rows={manifest['summary']['table_rows']} "
        f"checks={manifest['summary']['checks_passed']}/{manifest['summary']['checks_total']} "
        f"conflicting_receipts={manifest['summary']['conflicting_receipt_count']}"
    )
    if not manifest["summary"]["all_checks_ok"]:
        print(
            "[warn] some consistency checks failed; see consistency_checks.json",
            file=sys.stderr,
        )
        return 2
    return 0


def cmd_reopen(args: argparse.Namespace) -> int:
    bundle = load_case(args.case)
    publication = bundle.publication(args.version)
    if publication is None:
        print(f"[error] unknown version {args.version}", file=sys.stderr)
        return 1
    package_dir = (
        Path(args.out) / bundle.meta["case_id"] / "versions" / publication["version"]
        if args.out
        else Path("deliverables")
        / bundle.meta["case_id"]
        / "versions"
        / publication["version"]
    )
    issued_path = package_dir / "as_issued.csv"
    if issued_path.exists():
        print(
            f"# {publication['version']} as issued ({publication.get('published_at')})"
        )
        print(issued_path.read_text(encoding="utf-8"))
        pinned = package_dir / "reopen_diff_pinned.csv"
        if pinned.exists():
            lines = pinned.read_text(encoding="utf-8").strip().splitlines()
            print(
                f"# pinned replay diff rows: {max(0, len(lines) - 1)} (empty means exact reopen)"
            )
        audit_diff = package_dir / "audit_diff.csv"
        if audit_diff.exists():
            lines = audit_diff.read_text(encoding="utf-8").strip().splitlines()
            print(f"# audit correction diff rows: {max(0, len(lines) - 1)}")
        return 0
    # Fallback: reconstruct on the fly from the bundle.
    from .versions import normalize_issued_rows, reconstruct_pinned

    raw = bundle.issued_table(publication)
    issued = normalize_issued_rows(publication, raw)
    rebuilt = reconstruct_pinned(bundle, publication, issued)
    print(
        markdown_table(
            ["dataset", "period", "region", "series", "value", "kind", "source"],
            [
                [
                    row["dataset_id"],
                    row["period"],
                    row["region"],
                    row["series"],
                    row["displayed_text"],
                    row["value_kind"],
                    f"{row['source_kind']}:{row['source_ref']}",
                ]
                for row in rebuilt
            ],
        )
    )
    return 0


def cmd_solutions(args: argparse.Namespace) -> int:
    bundle = load_case(args.case)
    results = solve_all(bundle)
    if args.handover:
        result = results[args.handover]
        _print_json(
            {
                "handover_id": result["handover_id"],
                "all_combos": result["all_combos"],
                "count_feasible_count": result["count_feasible_count"],
                "consistent_count": result["consistent_count"],
                "unique_winner_id": result["unique_winner_id"],
                "infeasible": result["infeasible"],
                "schemes": [
                    {
                        "scheme_id": scheme["scheme_id"],
                        "assignment": scheme["assignment"],
                        "region_loads": scheme["region_loads"],
                        "count_ok": scheme["count_ok"],
                        "consistent": scheme["consistent"],
                        "violations": scheme["violations"],
                        "receipts": [
                            {
                                "receipt_id": item["receipt_id"],
                                "ok": item["ok"],
                                "reasons": item["reasons"],
                            }
                            for item in scheme["receipt_evaluations"]
                        ],
                        "limits": [
                            {
                                "receipt_id": item["receipt_id"],
                                "ok": item["ok"],
                                "actual_default_cells": item["actual_default_cells"],
                            }
                            for item in scheme["limit_evaluations"]
                        ],
                    }
                    for scheme in result["schemes"]
                ],
            }
        )
        return 0
    _print_json(
        {
            hc_id: {
                "count_feasible": r["count_feasible_count"],
                "consistent": r["consistent_count"],
                "winner": r["unique_winner_id"],
                "infeasible": r["infeasible"],
            }
            for hc_id, r in results.items()
        }
    )
    return 0


def cmd_diff(args: argparse.Namespace) -> int:
    bundle = load_case(args.case)
    results = solve_all(bundle)
    result = results[args.handover]
    schemes = {scheme["scheme_id"]: scheme for scheme in result["schemes"]}
    if args.a not in schemes or args.b not in schemes:
        print(
            f"[error] scheme ids must be among: {', '.join(schemes)}", file=sys.stderr
        )
        return 1
    diff = diff_schemes(bundle, result, schemes[args.a], schemes[args.b])
    if args.format == "json":
        _print_json(diff)
        return 0
    print(
        markdown_table(
            [
                "occurrence",
                "doc",
                "series",
                "value",
                f"{args.a} region",
                f"{args.b} region",
            ],
            [
                [
                    item["occurrence_id"],
                    item["original_doc_id"],
                    item["series"],
                    item["value"],
                    f"{item['region_a']} {item['region_name_a']}",
                    f"{item['region_b']} {item['region_name_b']}",
                ]
                for item in diff["assignment_diffs"]
            ],
        )
    )
    print(
        markdown_table(
            ["cell", f"{args.a}", f"{args.b}", "value changed", "source changed"],
            [
                [
                    f"{item['period']}/{item['region']}/{item['series']}",
                    f"{item['a_value']} {item['a_source']}",
                    f"{item['b_value']} {item['b_source']}",
                    item["value_changed"],
                    item["source_changed"],
                ]
                for item in diff["cell_diffs"]
            ],
        )
    )
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    bundle = load_case(args.case)
    results = solve_all(bundle)
    table_rows = build_current_table(bundle, results)
    receipt_audit = audit_receipts(bundle, table_rows, results)
    checks = run_checks(bundle, results, table_rows, receipt_audit)
    print(
        markdown_table(
            ["check", "result", "detail"],
            [
                [check["check_id"], "PASS" if check["ok"] else "FAIL", check["detail"]]
                for check in checks["checks"]
            ],
        )
    )
    return 0 if checks["ok"] else 1


def cmd_sdmx_ingest(args: argparse.Namespace) -> int:
    bundle = load_case(args.case)
    observations = read_sdmx_csv_observations(bundle.raw_sdmx_csv)
    print(
        f"[ok] parsed {len(observations)} SDMX-CSV observations from {bundle.raw_sdmx_csv}"
    )
    print(
        markdown_table(
            ["occurrence", "dataset", "period", "region", "series", "value", "doc"],
            [
                [
                    item["occ_id"],
                    item["dataset_id"],
                    item["period"],
                    item["region"],
                    item["series"],
                    item["value"],
                    item["doc_id"],
                ]
                for item in observations
            ],
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="monthly_recon",
        description="Monthly SDMX provenance reconciliation and reopenable reports",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    build = sub.add_parser("build", help="Generate all deliverables")
    build.add_argument("--case", default="scenario_62480", help="Case bundle directory")
    build.add_argument("--out", default="deliverables", help="Output root directory")
    build.set_defaults(func=cmd_build)

    reopen = sub.add_parser("reopen", help="Reopen a published version package")
    reopen.add_argument("--case", default="scenario_62480")
    reopen.add_argument(
        "--version", required=True, help="v1/v2/v3/v4 or publication id"
    )
    reopen.add_argument("--out", default="deliverables")
    reopen.set_defaults(func=cmd_reopen)

    solutions = sub.add_parser(
        "solutions", help="Enumerate attribution schemes for a handover case"
    )
    solutions.add_argument("--case", default="scenario_62480")
    solutions.add_argument("--handover", default=None)
    solutions.set_defaults(func=cmd_solutions)

    diff = sub.add_parser("diff", help="Diff two attribution schemes")
    diff.add_argument("--case", default="scenario_62480")
    diff.add_argument("--handover", required=True)
    diff.add_argument("--a", required=True)
    diff.add_argument("--b", required=True)
    diff.add_argument("--format", choices=["table", "json"], default="table")
    diff.set_defaults(func=cmd_diff)

    check = sub.add_parser("check", help="Run deterministic consistency checks")
    check.add_argument("--case", default="scenario_62480")
    check.set_defaults(func=cmd_check)

    ingest = sub.add_parser(
        "sdmx-ingest", help="Parse the raw SDMX-CSV observation feed"
    )
    ingest.add_argument("--case", default="scenario_62480")
    ingest.set_defaults(func=cmd_sdmx_ingest)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
