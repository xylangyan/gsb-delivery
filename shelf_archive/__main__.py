"""命令行入口:python -m shelf_archive {plan,build,verify}。"""

from __future__ import annotations

import argparse
import json
import os
import sys

from . import builder


def _extra_shelves(count):
    """生成 count 个独立货架键(与整数号 1 不冲突)的大批归档条目。"""
    return [(str(1000 + i), 100 + i, 200 + i) for i in range(count)]


def _requested_copies(items):
    copies = []
    for map_name, key, value in items or []:
        if map_name not in builder.MAPS:
            raise SystemExit(f"未知映射 {map_name!r},应为 quantity 或 weight")
        copies.append(builder.Permit(map_name, key, int(value)))
    return tuple(copies)


def _add_common_args(parser):
    parser.add_argument("--order", default="auto",
                        help="签单票号(S1/S2),默认 auto 按最低费用、平手按原票序选定")
    parser.add_argument("--extra-shelves", type=int, default=0, metavar="N",
                        help="追加 N 个独立货架键,演示大批归档单趟流式写出")
    parser.add_argument("--extra-copy", nargs=3, action="append",
                        metavar=("MAP", "KEY", "VALUE"), default=[],
                        help="请求额外补抄;无签准许可时拒绝发布并给出冲突键与来源")


def cmd_plan(args):
    shelves = _extra_shelves(args.extra_shelves)
    copies = _requested_copies(args.extra_copy)
    orders = builder.SIGNED_ORDERS if args.order == "auto" else [
        o for o in builder.SIGNED_ORDERS if o.ticket == args.order]
    if not orders:
        raise SystemExit(f"无此签单 {args.order!r}")
    out = []
    for order in orders:
        plan, blob, contract = builder.evaluate_order(order, copies, shelves)
        out.append({
            "ticket": order.ticket,
            "fee": order.fee,
            "conforms": contract["ok"],
            "problems": contract["problems"],
            "entries": {m: [{"key": e.key, "value": e.value, "source": e.source}
                            for e in plan.entries[m]] for m in builder.MAPS},
            "size_bytes": len(blob),
        })
    conforming = [c for c in out if c["conforms"]]
    chosen = min(conforming, key=lambda c: c["fee"])["ticket"] if conforming else None
    print(json.dumps({"candidates": out, "chosen": chosen,
                      "note": "仅规划,未写出任何文件"}, ensure_ascii=False, indent=2))
    return 0 if chosen else 4


def cmd_build(args):
    shelves = _extra_shelves(args.extra_shelves)
    copies = _requested_copies(args.extra_copy)
    try:
        report = builder.build(out_dir=args.out, order_ticket=args.order,
                               requested_copies=copies, extra_shelves=shelves)
    except builder.PermitError as exc:
        print(json.dumps({"error": str(exc), "conflicts": exc.conflicts},
                         ensure_ascii=False, indent=2), file=sys.stderr)
        return 3
    except builder.ContractError as exc:
        print(json.dumps({"error": str(exc), "detail": exc.detail},
                         ensure_ascii=False, indent=2), file=sys.stderr)
        return 4
    summary = {
        "artifact": report["artifact"],
        "signed_order": report["signed_order"],
        "write_log": {k: report["write_log"][k] for k in
                      ("total_bytes", "passes", "intermediate_rewrites",
                       "backpatch_bytes")},
        "segments": len(report["write_log"]["segments"]),
        "contract_ok": report["reopen_record"]["contract"]["ok"],
        "report_path": os.path.join(args.out, builder.REPORT_NAME),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def cmd_verify(args):
    path = args.path or os.path.join(builder.DEFAULT_OUT_DIR, builder.ARTIFACT_NAME)
    if not os.path.exists(path):
        print(json.dumps({"error": f"成品不存在: {path}"}, ensure_ascii=False),
              file=sys.stderr)
        return 4
    record = builder.reopen_verify(path)
    print(json.dumps(record, ensure_ascii=False, indent=2))
    return 0 if record["contract"]["ok"] else 1


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="shelf_archive",
        description="货架归档协议成品:签单规划、单趟流式写出、双读法核验")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name, func, help_text in (
            ("plan", cmd_plan, "只规划并核验候选签单,不写出任何文件"),
            ("build", cmd_build, "选定最低费用签单,流式写出并发布成品"),
            ("verify", cmd_verify, "重开成品,凭两种真实读法查回并核验")):
        sub_parser = sub.add_parser(name, help=help_text)
        sub_parser.set_defaults(func=func)
        if name in ("plan", "build"):
            _add_common_args(sub_parser)
        if name == "build":
            sub_parser.add_argument("--out", default=builder.DEFAULT_OUT_DIR,
                                    help="成品与报告输出目录(本地存档)")
        if name == "verify":
            sub_parser.add_argument("path", nargs="?", default=None,
                                    help="成品路径,默认本地存档成品")
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
