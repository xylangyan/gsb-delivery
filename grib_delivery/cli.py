"""Command line interface for grib_delivery."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from .example import DEFAULT_OUTPUT, run_all
from .model import DeliveryError
from .pipeline import run_delivery
from .verify import verify_manifest_file


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="grib_delivery",
        description=(
            "Split registered GRIB source groups into the minimum number of "
            "cfgrib-compatible volumes for the observation and handover stations."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    demo = sub.add_parser("demo", help="Build and solve the prescribed A/B/C/D example scenarios")
    demo.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="Output root directory")

    run = sub.add_parser("run", help="Run the full pipeline from a group registry JSON")
    run.add_argument("--registry", type=Path, required=True, help="Group registry JSON path")
    run.add_argument("--output", type=Path, required=True, help="Directory for volumes and reports")

    verify = sub.add_parser("verify", help="Re-verify a written delivery manifest")
    verify.add_argument("--manifest", type=Path, required=True, help="delivery_manifest.json path")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return _dispatch(args)
    except DeliveryError as exc:
        print(f"[拒绝出批] {exc}", file=sys.stderr)
        return 3


def _dispatch(args: argparse.Namespace) -> int:
    if args.command == "demo":
        outcomes = run_all(args.output)
        print("\n=== GSB1109 A/B/C/D demo results ===")
        all_ok = True
        for outcome in outcomes:
            status = "OK " if outcome.ok else "FAIL"
            all_ok &= outcome.ok
            print(
                f"[{status}] {outcome.tag:14s} volumes={outcome.result.plan.volume_count} "
                f"partition={outcome.result.plan.partition_group_ids()}"
            )
            for assertion in outcome.assertions:
                mark = "  PASS" if assertion["ok"] else "  FAIL"
                print(f"{mark} {assertion['name']}")
            if not outcome.result.passed:
                for report in outcome.result.verification["volume_reports"]:
                    for check in report["checks"]:
                        if not check["ok"]:
                            print(f"    ! {report['volume']} :: {check['station']}/{check['name']}: {check['detail']}")
        print(f"\nMaster report: {args.output / 'GSB1109_总报告.md'}")
        return 0 if all_ok else 1

    if args.command == "run":
        result = run_delivery(registry_path=args.registry, output_dir=args.output)
        print(
            f"batch={result.batch.registry.batch_id} "
            f"minimum_volumes={result.plan.volume_count} "
            f"partition={result.plan.partition_group_ids()}"
        )
        for volume, path in zip(result.plan.volumes, result.volume_paths):
            print(f"  册{volume.index}: groups={list(volume.group_ids)} -> {path.name} "
                  f"messages={len(volume.messages)}")
        print(f"manifest: {result.manifest_path}")
        print(f"report:   {result.report_path}")
        print(f"verification passed: {result.passed}")
        return 0 if result.passed else 2

    if args.command == "verify":
        report = verify_manifest_file(args.manifest)
        print(json.dumps({"passed": report["passed"],
                          "coverage": report["coverage"]["ok"],
                          "volumes": [r["passed"] for r in report["volume_reports"]]},
                         ensure_ascii=False, indent=2))
        return 0 if report["passed"] else 2

    parser.error(f"unknown command {args.command}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
