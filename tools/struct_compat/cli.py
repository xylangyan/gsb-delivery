"""Command line interface for the array-Struct compatibility checker.

Commands
--------
check
    Check a module-level ``SITES`` sequence of ``Site`` objects and print one
    line per site.  Compatible sites print their shortest whole-value witness;
    incompatible sites print the failing subtypes and real read-back diffs.
baseline
    Run the same check and write newline-delimited baseline records.
verify
    Re-probe the live types, diff every fresh read-back against a stored
    baseline, and print the terminal differences.  The old verdict is never
    reused on its own: one flipped default invalidates the affected entries.

``--fixture`` / ``--fixture-count`` select the built-in 1000-site matrix.

Exit status is 0 only when every site is compatible and within the memory
budget, 1 on incompatibility, and 2 on usage/runtime errors.
"""

from __future__ import annotations

import argparse
import sys
import traceback

from . import baseline as _baseline
from .budget import DEFAULT_LIMIT_MIB, RssBudget
from .checker import render, run, summarize_results


def _load_sites(args):
    if args.fixture:
        from ..fixtures import iter_sites

        sites = iter_sites(args.fixture_count)
        if getattr(args, "flip_default", False):
            from ..fixtures import flip_default

            sites = (
                flip_default(site)
                if site.name == "site2"
                else site
                for site in sites
            )
        return sites, None
    if not args.sites:
        raise SystemExit("provide --sites MODULE or --fixture")
    import importlib

    module = importlib.import_module(args.sites)
    try:
        sites = module.SITES
    except AttributeError as exc:
        raise SystemExit(f"{args.sites!r} does not define SITES") from exc
    return iter(sites), module


def _emit_results(results, *, max_failures: int, quiet: bool):
    bad = [r for r in results if not r.compatible]
    if quiet:
        for result in bad:
            for failure in result.failures:
                print(f"{result.site}\t{failure.summary()}")
    else:
        for result in results:
            print(render(result, max_failures=max_failures))
    print(summarize_results(results), file=sys.stderr)
    return 0 if not bad else 1


def cmd_check(args):
    sites, _ = _load_sites(args)
    budget = RssBudget(args.memory_limit)
    budget.start_run()
    try:
        results, _ = run(sites, budget=budget)
    except MemoryError as exc:
        print(f"memory limit exceeded: {exc}", file=sys.stderr)
        return 2
    status = _emit_results(results, max_failures=args.max_failures, quiet=args.quiet)
    print(f"resident growth: {budget.growth_mib:.1f} MiB", file=sys.stderr)
    return status


def cmd_baseline(args):
    sites, _ = _load_sites(args)
    if not args.out:
        raise SystemExit("baseline requires --out PATH")
    budget = RssBudget(args.memory_limit)
    budget.start_run()
    try:
        results, _ = run(sites, budget=budget, evidence_path=args.out)
    except MemoryError as exc:
        print(f"memory limit exceeded: {exc}", file=sys.stderr)
        return 2
    status = _emit_results(results, max_failures=args.max_failures, quiet=args.quiet)
    print(f"wrote baseline: {args.out} ({len(results)} sites)", file=sys.stderr)
    print(f"resident growth: {budget.growth_mib:.1f} MiB", file=sys.stderr)
    return status


def cmd_verify(args):
    sites, _ = _load_sites(args)
    from pathlib import Path

    if not Path(args.baseline).exists():
        print(f"baseline not found: {args.baseline}", file=sys.stderr)
        return 2
    stored = _baseline.iter_records(args.baseline)
    budget = RssBudget(args.memory_limit)
    budget.start_run()
    try:
        results, _ = run(
            sites,
            budget=budget,
            baseline=stored,
            evidence_path=args.out,
        )
    except MemoryError as exc:
        print(f"memory limit exceeded: {exc}", file=sys.stderr)
        return 2
    status = _emit_results(results, max_failures=args.max_failures, quiet=args.quiet)
    print(f"resident growth: {budget.growth_mib:.1f} MiB", file=sys.stderr)
    return status


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools.struct_compat",
        description="Check array-like tagged Struct unions across releases.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p):
        p.add_argument("--sites", metavar="MODULE", help="module exposing SITES")
        p.add_argument(
            "--fixture",
            action="store_true",
            help="use the built-in 1000-site fixture matrix",
        )
        p.add_argument(
            "--fixture-count",
            type=int,
            default=1000,
            help="number of fixture sites (default 1000)",
        )
        p.add_argument(
            "--memory-limit",
            type=float,
            default=DEFAULT_LIMIT_MIB,
            help=f"resident growth limit in MiB (default {DEFAULT_LIMIT_MIB:.0f})",
        )
        p.add_argument("--max-failures", type=int, default=6)
        p.add_argument(
            "--quiet",
            action="store_true",
            help="one tab-separated line per failure",
        )
        p.add_argument(
            "--flip-default",
            action="store_true",
            help="fixture only: flip one trailing default in a release mutation",
        )

    check = sub.add_parser("check", help="check live sites and print witnesses/diffs")
    common(check)
    check.set_defaults(func=cmd_check)

    base = sub.add_parser("baseline", help="write a release baseline")
    common(base)
    base.add_argument("--out", required=True, metavar="PATH")
    base.set_defaults(func=cmd_baseline)

    verify = sub.add_parser("verify", help="re-probe and diff against a baseline")
    common(verify)
    verify.add_argument("--baseline", required=True, metavar="PATH")
    verify.add_argument("--out", metavar="PATH", help="write fresh baseline records")
    verify.set_defaults(func=cmd_verify)
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except SystemExit:
        raise
    except Exception:
        traceback.print_exc()
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
