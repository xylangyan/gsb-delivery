#!/usr/bin/env python3
"""GSB1109 刊型月榜 —— 离线替身验收脚本（不依赖 pytest / 网络）。

用法::

    .venv/bin/python scripts/gsb1109_acceptance.py

流程严格按题面：

1. 用 Habanero 原生 ``WorksQuery`` 对象（``facet("type-name", k).limit(0)``）
   发给 ``httpx2.MockTransport`` 离线替身；替身只接受 ``rows=0`` 的分面探针，
   并记录实际零行、分面参数、分区过滤与回包合计。
2. 回放甲/乙两分区各十件的三个证据阶段：
   仅两份同版前一 → 补甲同版前二 → 再补乙同版前二。
3. 核每种类型的真实数量界、指定榜位的可能类型、两份造成不同结果的可行份额、
   最终签发的总榜（B 八件第一）。
4. 再回放同分区同版冲突前二：该版退复核、不得拼取；另一版本（2026-10）
   仍按自己的证据签发。

全程只读取分面聚合值与 total-results，不下载论文、不按件展开。
"""

from __future__ import annotations

import sys
from pathlib import Path

import httpx2

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from habanero import Crossref  # noqa: E402
from habanero.monthly_ranking import (  # noqa: E402
    FacetReceipt,
    FacetRequest,
    FacetRow,
    MonthlyRanking,
    PartitionSpec,
    RankingOrder,
    collect_receipts,
)

TYPES = ("A", "B", "C")
EDITION = "2026-11"
OCTOBER = "2026-10"
ISSN_JIA = "1109-5991"
ISSN_YI = "1109-5992"
FILTER_JIA = f"issn:{ISSN_JIA}"
FILTER_YI = f"issn:{ISSN_YI}"

FAILURES: list[str] = []
CHECKS = 0


def check(label: str, condition: bool, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    mark = "PASS" if condition else "FAIL"
    print(f"  [{mark}] {label}" + (f" —— {detail}" if detail and not condition else ""))
    if not condition:
        FAILURES.append(f"{label} {detail}")


def envelope(total: int, rows: list[tuple[str, int]]) -> dict:
    return {
        "status": "ok",
        "message-type": "work-list",
        "message": {
            "items": [],
            "total-results": total,
            "facets": {
                "type-name": {
                    "name": "type-name",
                    "values": [{"value": t, "count": c} for t, c in rows],
                }
            },
        },
    }


def offline_cr(script: dict[tuple[str, str], dict]):
    calls: list[dict] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        params = dict(request.url.params)
        calls.append({"path": request.url.path, "params": params})
        if params.get("rows") != "0":
            raise AssertionError(f"替身只接受 rows=0，实际 rows={params.get('rows')!r}")
        key = (params.get("filter"), params.get("facet"))
        if key not in script:
            raise AssertionError(f"替身收到未脚本化请求 {key}")
        return httpx2.Response(200, json=script[key])

    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    return Crossref(client=client, retries=0), calls


def order() -> RankingOrder:
    return RankingOrder(
        catalog_id="GSB1109-FROZEN-CATALOG-59937",
        edition=EDITION,
        types=TYPES,
        partitions=(
            PartitionSpec("甲", 1, filters={"issn": ISSN_JIA}),
            PartitionSpec("乙", 1, filters={"issn": ISSN_YI}),
        ),
    )


def receipt(
    pid: str,
    limit: int,
    rows: list[tuple[str, int]],
    total: int,
    edition: str = EDITION,
    rid: str = "",
) -> FacetReceipt:
    return FacetReceipt(
        partition=pid,
        edition=edition,
        limit=limit,
        rows=tuple(FacetRow(t, c) for t, c in rows),
        total=total,
        receipt_id=rid,
    )


def print_report(title: str, report) -> None:
    print(f"\n=== {title} ===")
    print(f"  状态: {report.status}  枚举完整: {report.enumeration_complete}")
    print(
        "  真实数量界: "
        + ", ".join(f"{t}={b[0]}..{b[1]}" for t, b in report.bounds.items())
    )
    for rank in sorted(report.rank_possibilities):
        print(f"  榜位 {rank} 可能类型: {list(report.rank_possibilities[rank])}")
    if report.issued_ranking:
        print(f"  签发总榜: {' > '.join(report.issued_ranking)}")
    for witness in report.witnesses:
        print(
            f"  可行份额见证: 合计 {witness.totals} 榜单 {' > '.join(witness.ranking)}"
        )
        print(f"    分区份额: {witness.partitions}")
    for conflict in report.conflicts:
        print(f"  复核冲突[{conflict.kind}] {conflict.partition}: {conflict.message}")


def main() -> int:
    print("GSB1109 刊型月榜离线验收（Habanero 原生查询对象 + 离线替身）")

    # ---- 1) 原生查询发给离线替身，核验零行/分面参数/证据/合计 -------------
    script = {
        (FILTER_JIA, "type-name:1"): envelope(10, [("A", 6)]),
        (FILTER_YI, "type-name:1"): envelope(10, [("C", 6)]),
        (FILTER_JIA, "type-name:2"): envelope(10, [("B", 4), ("A", 6)]),  # 乱序上线
        (FILTER_YI, "type-name:2"): envelope(10, [("B", 4), ("C", 6)]),
    }
    cr, calls = offline_cr(script)
    ord_ = order()
    collected = collect_receipts(
        cr,
        ord_,
        [
            FacetRequest("甲", 1, receipt_id="jia-top1"),
            FacetRequest("乙", 1, receipt_id="yi-top1"),
            FacetRequest("甲", 2, receipt_id="jia-top2"),
            FacetRequest("乙", 2, receipt_id="yi-top2"),
        ],
    )

    print("\n--- 线协议核验 ---")
    check("发出 4 个聚合查询", len(calls) == 4, f"calls={len(calls)}")
    check("全部路径为 /works", all(c["path"] == "/works" for c in calls))
    check(
        "全部实际零行 rows=0",
        all(c["params"].get("rows") == "0" for c in calls),
        str([c["params"].get("rows") for c in calls]),
    )
    expected_keys = {
        (FILTER_JIA, "type-name:1"),
        (FILTER_YI, "type-name:1"),
        (FILTER_JIA, "type-name:2"),
        (FILTER_YI, "type-name:2"),
    }
    seen_keys = {(c["params"].get("filter"), c["params"].get("facet")) for c in calls}
    check("分面参数与分区过滤正确", seen_keys == expected_keys, str(seen_keys))
    by_id = {c.receipt.receipt_id: c.receipt for c in collected}
    check(
        "甲前二乱序回包被规范化为 A6>B4",
        by_id["jia-top2"].rows == (FacetRow("A", 6), FacetRow("B", 4)),
        str(by_id["jia-top2"].rows),
    )
    check(
        "各回条 total-results=10 且分区证据归属正确",
        all(c.receipt.total == 10 for c in collected)
        and {c.receipt.partition for c in collected} == {"甲", "乙"},
    )
    check(
        "回包 items 恒为空（不下载论文）",
        all(c.response["message"]["items"] == [] for c in collected),
    )

    # ---- 2) 三阶段对账 ---------------------------------------------------
    ledger = MonthlyRanking(ord_)
    ledger.add(by_id["jia-top1"])
    ledger.add(by_id["yi-top1"])
    stage0 = ledger.assess()
    print_report("阶段一：仅甲 A6 前一、乙 C6 前一（各 10 件）", stage0)
    check("阶段一状态 undetermined", stage0.status == "undetermined")
    check(
        "阶段一界 A6..10 B0..8 C6..10",
        stage0.bounds == {"A": (6, 10), "B": (0, 8), "C": (6, 10)},
        str(stage0.bounds),
    )
    check(
        "阶段一榜首可为 A/B/C",
        stage0.query_rank(1).possible_types == ("A", "B", "C"),
        str(stage0.query_rank(1).possible_types),
    )
    w0 = {w.ranking[0]: w for w in stage0.witnesses}
    check(
        "阶段一两份见证为 A10 与 B8 不同结果",
        set(w0) >= {"A", "B"}
        and w0["A"].totals == {"A": 10, "B": 4, "C": 6}
        and w0["B"].totals == {"A": 6, "B": 8, "C": 6},
        str([(w.totals, w.ranking) for w in stage0.witnesses]),
    )

    ledger.add(by_id["jia-top2"])
    stage1 = ledger.assess()
    print_report("阶段二：补甲同版前二 A6/B4（甲确定，乙仍仅前一）", stage1)
    check("阶段二状态 undetermined", stage1.status == "undetermined")
    check(
        "阶段二界 A6..10 B4..8 C6..6",
        stage1.bounds == {"A": (6, 10), "B": (4, 8), "C": (6, 6)},
        str(stage1.bounds),
    )
    check(
        "阶段二榜首仅 A/B",
        stage1.query_rank(1).possible_types == ("A", "B"),
        str(stage1.query_rank(1).possible_types),
    )
    w1 = {w.ranking[0]: w for w in stage1.witnesses}
    check(
        "阶段二见证份额即题面两份额（乙余 4 归 A 或归 B）",
        w1["A"].partitions["乙"] == {"A": 4, "B": 0, "C": 6}
        and w1["B"].partitions["乙"] == {"A": 0, "B": 4, "C": 6},
        str([w.partitions for w in stage1.witnesses]),
    )

    ledger.add(by_id["yi-top2"])
    stage2 = ledger.assess()
    print_report("阶段三：再补乙同版前二 C6/B4 → 确认 B8", stage2)
    check(
        "阶段三签发",
        stage2.status == "issued" and stage2.issued_ranking == ("B", "A", "C"),
        str(stage2.issued_ranking),
    )
    check(
        "阶段三合计 A6 B8 C6",
        stage2.bounds == {"A": (6, 6), "B": (8, 8), "C": (6, 6)},
        str(stage2.bounds),
    )
    check(
        "榜位 1/2/3 分别为 B/A/C",
        (
            stage2.query_rank(1).possible_types,
            stage2.query_rank(2).possible_types,
            stage2.query_rank(3).possible_types,
        )
        == (("B",), ("A",), ("C",)),
    )

    # ---- 3) 冲突记录 → 该版退复核；另一版独立 ----------------------------
    conflict_script = {
        (FILTER_JIA, "type-name:1"): envelope(10, [("A", 6)]),
        (FILTER_YI, "type-name:1"): envelope(10, [("C", 6)]),
        (FILTER_JIA, "type-name:2"): envelope(10, [("B", 3), ("A", 7)]),
    }
    cr2, calls2 = offline_cr(conflict_script)
    conflict_collected = collect_receipts(
        cr2,
        ord_,
        [
            FacetRequest("甲", 1, receipt_id="jia-top1"),
            FacetRequest("乙", 1, receipt_id="yi-top1"),
            FacetRequest("甲", 2, receipt_id="jia-conflict"),
        ],
    )
    cledger = MonthlyRanking(ord_)
    cledger.add_many([c.receipt for c in conflict_collected])
    cledger.add(receipt("甲", 2, [("A", 5), ("B", 3)], 8, OCTOBER, "oct-jia"))
    cledger.add(receipt("乙", 2, [("C", 5), ("B", 3)], 8, OCTOBER, "oct-yi"))

    nov = cledger.assess(EDITION)
    print_report("冲突版（2026-11，甲同版前二 A7/B3 与前一 A6 冲突）", nov)
    check("冲突版退复核 status=review", nov.status == "review", nov.status)
    check(
        "冲突种类含 count_mismatch",
        any(c.kind == "count_mismatch" for c in nov.conflicts),
    )
    check("复核版不签发、不出份额", nov.issued_ranking is None and nov.shares == [])
    check(
        "冲突查询仍只有 3 个 rows=0 探针",
        len(calls2) == 3 and all(c["params"]["rows"] == "0" for c in calls2),
    )

    oct_rep = cledger.assess(OCTOBER)
    print_report("另一版本（2026-10，独立证据）", oct_rep)
    check(
        "另一版正常签发 B>A>C（A/C 各 5 按给定顺序 A 先）",
        oct_rep.status == "issued" and oct_rep.issued_ranking == ("B", "A", "C"),
        str(oct_rep.issued_ranking),
    )

    print(f"\n共 {CHECKS} 项核验，失败 {len(FAILURES)} 项。")
    if FAILURES:
        print("验收未通过：")
        for item in FAILURES:
            print(" -", item)
        return 1
    print("GSB1109 离线验收全部通过 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
