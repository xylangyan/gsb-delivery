"""Command line interface for the clock handover work-order engine."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from .case import CaseStore
from .demo import run_demo
from .fixtures import build_scenario
from .model import Countersign, load_orders, load_package, now_iso, write_json
from .planner import PlanNotReady, compute_local_closure, plan_package
from .report import (
    write_conflict_report,
    write_order_listing,
    write_traceability,
)
from .transfer import materialize
from .treeaccess import TreeAccess
from .verify import verify_product, write_verification_markdown


def _print_json(value: object) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _default_out_dir(package: Path) -> Path:
    return package / "cli-out"


def _cmd_demo(args: argparse.Namespace) -> int:
    evidence = run_demo(args.workdir)
    print(f"demo complete: {evidence['summary_path']}")
    print(json.dumps({
        "conflict": evidence["conflict_plan"]["status"],
        "main_verification_ok": evidence["main_simultaneous"]["verification_ok"],
        "collision_verification_ok": evidence["collision_resolved"]["verification_ok"],
        "locality_independent": evidence["locality"]["independent"],
    }, ensure_ascii=False, indent=2))
    return 0


def _cmd_gen_fixtures(args: argparse.Namespace) -> int:
    paths = build_scenario(args.dir, unrelated_nodes=args.unrelated)
    print(json.dumps({
        "root": str(paths.root),
        "package_main": str(paths.package_main),
        "package_solo_a": str(paths.package_solo_a),
        "package_solo_b": str(paths.package_solo_b),
        "package_collision": str(paths.package_collision),
    }, ensure_ascii=False, indent=2))
    return 0


def _cmd_list_orders(args: argparse.Namespace) -> int:
    package = load_package(args.package)
    orders = load_orders(package)
    if args.format == "json":
        from .orders import render_order_table
        print(render_order_table(orders, "json"))
        return 0
    if args.format == "csv":
        from .orders import render_order_table
        print(render_order_table(orders, "csv"), end="")
        return 0
    if args.out:
        written = write_order_listing(orders, args.out)
        print(json.dumps({key: str(value) for key, value in written.items()},
                         ensure_ascii=False, indent=2))
    else:
        from .orders import render_order_table
        print(render_order_table(orders, "markdown"), end="")
    return 0


def _write_plan_artifacts(package: Any, plan: dict, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    write_json(out_dir / "plan.json", plan)
    write_conflict_report(plan, out_dir)
    write_traceability(plan, out_dir)
    write_order_listing(load_orders(package), out_dir)


def _cmd_plan(args: argparse.Namespace) -> int:
    package = load_package(args.package)
    out_dir = Path(args.out_dir) if args.out_dir else _default_out_dir(package.root_dir)
    plan = plan_package(package)
    _write_plan_artifacts(package, plan, out_dir)
    print(json.dumps({
        "status": plan["status"],
        "out_dir": str(out_dir),
        "counts": plan["counts"],
        "conflicts": [c["conflict_id"] for c in plan["conflicts"]],
        "blockers": [b["kind"] for b in plan["blockers"]],
        "issues": len(plan["issues"]),
    }, ensure_ascii=False, indent=2))
    return 0


def _cmd_apply(args: argparse.Namespace) -> int:
    package = load_package(args.package)
    out_dir = Path(args.out_dir) if args.out_dir else _default_out_dir(package.root_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    plan = plan_package(package)
    if plan["status"] != "ready":
        _write_plan_artifacts(package, plan, out_dir)
        print(f"plan not ready: {plan['status']}; reports written to {out_dir}",
              file=sys.stderr)
        print(json.dumps({
            "status": plan["status"],
            "conflicts": [c["conflict_id"] for c in plan["conflicts"]],
            "blockers": plan["blockers"],
            "issues": plan["issues"],
        }, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2
    result = materialize(package, plan, out_dir)
    CaseStore(out_dir, case_id=package.case_id).register_produced(
        result["manifest_path"]
    )
    report = verify_product(package, out_dir)
    write_verification_markdown(report, out_dir)
    write_traceability(plan, out_dir)
    write_order_listing(load_orders(package), out_dir)
    print(json.dumps({
        "status": "ready",
        "dtb": str(result["dtb_path"]),
        "manifest": str(result["manifest_path"]),
        "verification_ok": report["ok"],
        "checks_failed": [c["id"] for c in report["checks"] if not c["passed"]],
    }, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 3


def _cmd_verify(args: argparse.Namespace) -> int:
    package = load_package(args.package)
    out_dir = Path(args.out_dir) if args.out_dir else _default_out_dir(package.root_dir)
    report = verify_product(package, out_dir)
    write_verification_markdown(report, out_dir)
    _print_json({"ok": report["ok"], "checks": report["checks"]})
    return 0 if report["ok"] else 1


def _cmd_sign(args: argparse.Namespace) -> int:
    out_dir = Path(args.out_dir)
    store = CaseStore(out_dir)
    product = store.sign(signer=args.signer)
    _print_json({"signed": product["product_id"], "seal": product["seal"]})
    return 0


def _cmd_reopen(args: argparse.Namespace) -> int:
    out_dir = Path(args.out_dir)
    store = CaseStore(out_dir)
    event = store.reopen(reason=args.reason, actor=args.actor)
    _print_json({"reopened": True, "event_seq": event["seq"], "reason": args.reason})
    return 0


def _cmd_countersign(args: argparse.Namespace) -> int:
    package = load_package(args.package)
    cs_dir = package.root_dir / "countersigns"
    cs_dir.mkdir(parents=True, exist_ok=True)
    existing = len(list(cs_dir.glob("CS-*.json")))
    cs_id = args.cs_id or f"CS-LOCAL-{existing + 1:02d}"
    countersign = Countersign(
        countersign_id=cs_id,
        ticket_id=args.ticket,
        scope_item_ids=list(args.item),
        add_allowed_phandles=list(args.add_allowed),
        signer=args.signer,
        signed_at=now_iso(),
        reason=args.reason,
    )
    cs_path = cs_dir / f"{cs_id}.json"
    write_json(cs_path, countersign.to_dict())
    reloaded = load_package(args.package)
    closure = compute_local_closure(reloaded, countersign)
    closure_dir = package.root_dir / "closures"
    closure_dir.mkdir(parents=True, exist_ok=True)
    closure_path = closure_dir / f"{cs_id}.closure.json"
    write_json(closure_path, closure)
    _print_json({
        "countersign_file": str(cs_path),
        "closure_file": str(closure_path),
        "affected_branches": closure["affected_valid_branch_ids"],
        "affected_items": closure["affected_item_ids"],
        "shared_expansion": closure["shared_clock_expansion_item_ids"],
        "access_child_inspections": closure["access"]["child_inspections"],
    })
    return 0


def _cmd_dts(args: argparse.Namespace) -> int:
    access = TreeAccess.from_dtb(args.dtb)
    dts = access.fdt.to_dts()
    if args.out:
        Path(args.out).write_text(dts, encoding="utf-8")
        print(f"wrote {args.out}")
    else:
        print(dts, end="")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="clock_handover",
        description="Ticket-governed DTB clock phandle handover work-order engine",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    demo = sub.add_parser("demo", help="run the full GSB1109-62384 scenario")
    demo.add_argument("--workdir", default="clock-handover-demo",
                     help="directory for fixtures and artifacts")
    demo.set_defaults(func=_cmd_demo)

    gen = sub.add_parser("gen-fixtures", help="generate the scenario DTB package")
    gen.add_argument("--dir", required=True)
    gen.add_argument("--unrelated", type=int, default=12)
    gen.set_defaults(func=_cmd_gen_fixtures)

    orders = sub.add_parser("list-orders", help="list itemized work-order references")
    orders.add_argument("--package", required=True)
    orders.add_argument("--format", choices=["markdown", "json", "csv"],
                       default="markdown")
    orders.add_argument("--out", help="directory to write md/json/csv listing")
    orders.set_defaults(func=_cmd_list_orders)

    plan = sub.add_parser("plan", help="compute transfer plan and conflict reports")
    plan.add_argument("--package", required=True)
    plan.add_argument("--out-dir")
    plan.set_defaults(func=_cmd_plan)

    apply = sub.add_parser("apply", help="materialize the receive DTB product")
    apply.add_argument("--package", required=True)
    apply.add_argument("--out-dir")
    apply.set_defaults(func=_cmd_apply)

    verify = sub.add_parser("verify", help="independently verify a produced product")
    verify.add_argument("--package", required=True)
    verify.add_argument("--out-dir")
    verify.set_defaults(func=_cmd_verify)

    sign = sub.add_parser("sign", help="seal the latest product in an output dir")
    sign.add_argument("--out-dir", required=True)
    sign.add_argument("--signer", default="clock-approval-board")
    sign.set_defaults(func=_cmd_sign)

    reopen = sub.add_parser("reopen", help="reopen a signed case")
    reopen.add_argument("--out-dir", required=True)
    reopen.add_argument("--reason", required=True)
    reopen.add_argument("--actor", default="reviewer")
    reopen.set_defaults(func=_cmd_reopen)

    cs = sub.add_parser("countersign", help="add a scoped local countersign")
    cs.add_argument("--package", required=True)
    cs.add_argument("--ticket", required=True)
    cs.add_argument("--item", action="append", default=[],
                    help="authorized item id (repeatable)")
    cs.add_argument("--add-allowed", type=int, action="append", default=[],
                    help="additional allowed phandle number (repeatable)")
    cs.add_argument("--cs-id")
    cs.add_argument("--signer", default="local-counter-signer")
    cs.add_argument("--reason", default="local countersign")
    cs.set_defaults(func=_cmd_countersign)

    dts = sub.add_parser("dts", help="dump a DTB to DTS text via pyfdt")
    dts.add_argument("dtb")
    dts.add_argument("--out")
    dts.set_defaults(func=_cmd_dts)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except PlanNotReady as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
