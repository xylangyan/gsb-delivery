"""Command line entry point for the shared-PGN redaction optimizer.

Examples
--------
Solve an explicit instance:

    python -m replay_redact.cli solve \
        --pgn task_inputs/original.pgn \
        --approvals task_inputs/approvals.json \
        --ticket task_inputs/ticket_coach_full.json \
        --ticket task_inputs/ticket_replay_destr.json \
        --outdir deliverable

Auto-discover a directory holding the PGN, approvals and tickets:

    python -m replay_redact.cli solve --indir task_inputs --outdir deliverable

Re-verify an already produced shared PGN against the slips:

    python -m replay_redact.cli verify \
        --pgn deliverable/shared.pgn \
        --approvals task_inputs/approvals.json \
        --ticket task_inputs/ticket_coach_full.json \
        --ticket task_inputs/ticket_replay_destr.json \
        --outdir deliverable
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .engine import (
    build_shared_pgn,
    load_instance,
    load_instance_from_dir,
    solve,
    solve_per_ticket,
    verify_deliverable,
    write_json,
)


def _write_report(outdir: Path, instance, solution, verification, per_ticket) -> None:
    outdir.mkdir(parents=True, exist_ok=True)
    manifest = solution.to_manifest() if solution.feasible else []
    write_json(outdir / "changed_positions.json", manifest)
    write_json(outdir / "verification.json", verification)
    write_json(
        outdir / "per_ticket_standalone.json",
        {
            ticket_id: {
                "feasible": sol.feasible,
                "total_fee": sol.total_fee,
                "choices": {
                    str(ordinal): {
                        "action_id": action.get("id"),
                        "action": action.get("action", "replace"),
                        "replacement": action.get("replacement"),
                        "fee": action.get("fee"),
                    }
                    for ordinal, action in sol.choices.items()
                },
                "failure_report": sol.failure_report,
            }
            for ticket_id, sol in per_ticket.items()
        },
    )

    lines = ["# Shared PGN redaction result", ""]
    if solution.feasible:
        lines.append(f"- Joint optimum found: total registration fee = {solution.total_fee}")
        lines.append(f"- Assignments explored (leaf evaluations): {solution.explored}")
        lines.append("- Tie-break: approval-sheet order (variables and actions enumerated in slip order)")
        lines.append("")
        lines.append("## Actually modified annotations (original positions)")
        lines.append("")
        lines.append("| 原发生号 | approval | action | fee | original whole annotation | source span | replacement |")
        lines.append("|---:|---|---|---:|---|---|---|")
        for change in manifest:
            original = change["original_token"].replace("|", "\\|")
            replacement = (change["replacement_token"] or "<deleted>").replace("|", "\\|")
            move = change.get("move") or {}
            move_ref = f"{move.get('fullmove')}{move.get('color')} {move.get('san')} path={move.get('rav_path')}"
            lines.append(
                f"| {change['ordinal']} | {change['approval_id']} | {change['action']} "
                f"({change.get('action_id')}) | {change['fee']} | `{original}` "
                f"| {change['source_start']}:{change['source_end']} | `{replacement}` |"
            )
            lines.append(f"| | | | | _enclosing real move: {move_ref}_ | | |")
        lines.append("")
        lines.append("## Verification with pgn-read")
        lines.append("")
        lines.append(
            f"- Fresh native re-read of `shared.pgn`: parse error = {verification['parse_error']!r}"
        )
        lines.append(f"- Move/RAV/termination token sequence preserved: {verification['structure_preserved']}")
        lines.append(f"- Signed tag pairs preserved: {verification['tags_preserved']}")
        lines.append(f"- All ticket checks passed: {verification['all_checks_passed']}")
        failed = [check for check in verification["checks"] if not check["ok"]]
        if failed:
            lines.append("")
            lines.append("### Failed checks")
            for check in failed:
                lines.append(f"- [{check['ticket_id']}] {check['check_id']}: {check['detail']}")
    else:
        lines.append("**No joint solution satisfies all sign-offs.**")
        lines.append("")
        lines.append(f"- Assignments explored: {solution.explored}")
        lines.append("")
        lines.append("## Irreconcilable signed positions (common failure points)")
        for item in solution.failure_report:
            lines.append(
                f"- [{item['ticket_id']}] {item['check_id']} ({item['kind']}): {item['detail']}"
            )
        lines.append("")
        lines.append("## Sign-offs still achievable alone")
        for ticket_id, sol in per_ticket.items():
            lines.append(
                f"- Ticket `{ticket_id}` alone: feasible={sol.feasible}, "
                f"best fee={sol.total_fee}"
            )
    (outdir / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _cmd_solve(args: argparse.Namespace) -> int:
    if args.indir:
        instance = load_instance_from_dir(args.indir)
    else:
        if not args.pgn or not args.approvals or not args.ticket:
            print("solve requires --indir or --pgn/--approvals/--ticket", file=sys.stderr)
            return 2
        instance = load_instance(args.pgn, args.approvals, args.ticket)

    print(f"Loaded PGN with {len(instance.occurrences)} brace annotations and "
          f"{len(instance.tickets)} tickets: "
          f"{[t['ticket_id'] for t in instance.tickets]}")
    for occ in instance.occurrences:
        move = occ.get("move") or {}
        print(f"  occurrence {occ['ordinal']:>3}: {occ['token']!r} "
              f"span {occ['source_start']}:{occ['source_end']} "
              f"near {move.get('fullmove')}{move.get('color')} {move.get('san')} "
              f"path={move.get('rav_path')}")

    solution = solve(instance)
    per_ticket = solve_per_ticket(instance)
    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    if solution.feasible:
        shared_path = build_shared_pgn(instance, solution, outdir / "shared.pgn")
        verification = verify_deliverable(shared_path, instance, solution)
        write_json(outdir / "verification.json", verification)
        write_json(outdir / "replay_map.json", verification["replay_map"])
        write_json(outdir / "exports.json", verification["renders"])
        _write_report(outdir, instance, solution, verification, per_ticket)
        print(f"OPTIMUM fee={solution.total_fee} (explored {solution.explored})")
        print(f"Wrote {shared_path}")
        print(f"Verification all_passed={verification['all_checks_passed']} "
              f"structure_preserved={verification['structure_preserved']}")
        return 0 if verification["all_checks_passed"] else 1
    else:
        verification = {"all_checks_passed": False, "checks": [], "parse_error": None,
                        "structure_preserved": False, "tags_preserved": {}}
        write_json(outdir / "verification.json", verification)
        _write_report(outdir, instance, solution, verification, per_ticket)
        print("NO JOINT SOLUTION; see report.md and per_ticket_standalone.json")
        return 3


def _cmd_verify(args: argparse.Namespace) -> int:
    # The original source PGN is the instance reference; --delivered is the
    # produced shared PGN to re-read and check against the slips.
    instance = load_instance(args.source_pgn or args.pgn, args.approvals, args.ticket)
    delivered = args.delivered or args.pgn
    verification = verify_deliverable(delivered, instance)
    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    write_json(outdir / "verification.json", verification)
    write_json(outdir / "replay_map.json", verification["replay_map"])
    print(json.dumps({
        "all_checks_passed": verification["all_checks_passed"],
        "structure_preserved": verification["structure_preserved"],
        "tags_preserved": verification["tags_preserved"],
        "failed": [c for c in verification["checks"] if not c["ok"]],
    }, ensure_ascii=False, indent=2))
    return 0 if verification["all_checks_passed"] else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="replay_redact.cli")
    sub = parser.add_subparsers(dest="command", required=True)

    solve_p = sub.add_parser("solve", help="solve the minimum-cost joint assignment")
    solve_p.add_argument("--indir")
    solve_p.add_argument("--pgn")
    solve_p.add_argument("--approvals")
    solve_p.add_argument("--ticket", action="append", default=[])
    solve_p.add_argument("--outdir", default="deliverable")
    solve_p.set_defaults(func=_cmd_solve)

    verify_p = sub.add_parser("verify", help="re-verify a delivered shared PGN")
    verify_p.add_argument("--pgn", help="original source PGN (instance reference)")
    verify_p.add_argument("--source-pgn")
    verify_p.add_argument("--delivered")
    verify_p.add_argument("--approvals", required=True)
    verify_p.add_argument("--ticket", action="append", default=[], required=True)
    verify_p.add_argument("--outdir", default="verify_out")
    verify_p.set_defaults(func=_cmd_verify)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
