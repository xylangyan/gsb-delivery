#!/usr/bin/env python3
"""Standalone acceptance probe for the GSB1109-PERSONAL-43901 scenario.

Runs the canonical Salesforce customer-tree reconciliation encoded in
``simple_salesforce/reconcile.py`` and asserts every rule from the task brief:

* two export trips with per-page version / interval / covered scopes;
* four-way confirmation: old binding, new binding, completed, pending;
* same business name across old/new domains and same-name/different-number
  re-attachment never merge identities;
* absence from one later page never marks both maintenance orders ended;
* late source arrivals at cutoffs never fabricate a day tree;
* a published historical day stays on its old binding after late pages;
* every warehouse relation reads back from its original source page.

Usage:
    .venv/bin/python scripts/acceptance_customer_tree.py
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from simple_salesforce.reconcile import (  # noqa: E402
    AFFECTED_ORDER_IDS,
    AFFECTED_SCOPES,
    CANONICAL_CUTOFF_ORDER_PAGE_LATE,
    CANONICAL_CUTOFF_PRE_BACKFILL,
    CANONICAL_DAY,
    CANONICAL_HISTORICAL_DAY,
    CustomerKey,
    RelationState,
    build_canonical_reconciler,
    canonical_pages,
    verify_relation_readback,
)

FAILURES = []


def check(label, condition, detail=""):
    status = "PASS" if condition else "FAIL"
    print(f"  {status} {label}" + (f" -- {detail}" if detail and not condition else ""))
    if not condition:
        FAILURES.append(label)


def report_for(cutoff=None):
    reconciler = build_canonical_reconciler()
    return reconciler, reconciler.reconcile_day(
        CANONICAL_DAY,
        receipt_cutoff=cutoff,
        affected_scopes=AFFECTED_SCOPES,
        review_order_ids=AFFECTED_ORDER_IDS,
    )


def main():
    print("=== 场景：Salesforce 客户树版本化核对（GSB1109-PERSONAL-43901）===")

    reconciler, final = report_for()

    print("\n[1] 四分类确认（核对日 2026-11-20，回补后，ORD-NEW-P3 仍未接收）")
    check("确已完结= MNT-2026-001",
          [c.order_id for c in final.completed] == ["MNT-2026-001"])
    check("完结证据来自旧原页 ORD-OLD-P1 / ORDER-CAT-OLD-v1",
          final.completed[0].provenance.page_id == "ORD-OLD-P1"
          and final.completed[0].provenance.version == "ORDER-CAT-OLD-v1"
          and final.completed[0].completed_date.isoformat() == "2026-11-16")
    new_moved = [b for b in final.new_bindings if b.order_id == "MNT-2026-002"]
    check("新绑定 MNT-2026-002 -> NEW::47（名同号不同对象）",
          len(new_moved) == 1 and new_moved[0].customer == CustomerKey("NEW", "47")
          and new_moved[0].business_name == "恒泰设备"
          and new_moved[0].provenance.page_id == "ORD-NEW-P2")
    old_moved = [b for b in final.old_bindings if b.order_id == "MNT-2026-002"]
    check("旧绑定 MNT-2026-002 -> OLD::12（转接历史保留）",
          len(old_moved) == 1 and old_moved[0].customer == CustomerKey("OLD", "12")
          and old_moved[0].provenance.page_id == "ORD-OLD-P1")
    pending = final.pending_backfill
    check("仍待补= MNT-2026-003，缺页 ORD-NEW-P3 / 范围 NEW::99",
          [p.order_id for p in pending] == ["MNT-2026-003"]
          and pending[0].missing_page_ids == ("ORD-NEW-P3",)
          and "NEW::99" in pending[0].uncovered_scopes)

    print("\n[2] 同名不同号 / 旧域新域客户 12 身份不合并")
    name_keys = {n.customer for n in final.tree.nodes} | {
        b.customer for b in final.old_bindings
    }
    check("OLD::12 与 NEW::12 是两个身份",
          CustomerKey("OLD", "12") in name_keys
          and CustomerKey("NEW", "12") in name_keys
          and CustomerKey("NEW", "47") in name_keys)
    collision = next(f for f in final.findings
                     if f.code == "same_business_name_distinct_identities")
    check("同名冲突被显式报告（三个恒泰设备身份）",
          all(token in collision.message for token in ("OLD::12", "NEW::12", "NEW::47")))
    new_12 = final.tree.node_for(CustomerKey("NEW", "12"))
    new_47 = final.tree.node_for(CustomerKey("NEW", "47"))
    check("NEW::12 与 NEW::47 的 Salesforce Id 不同",
          new_12.salesforce_id == "001B00000000012"
          and new_47.salesforce_id == "001B00000000047")

    print("\n[3] 后页缺席覆盖审计：不能把两条都记成结束")
    trap = {(a.order_id): a for a in final.coverage_audit
            if a.absent_from_page_id == "ORD-NEW-P1"}
    check("ORD-NEW-P1 对 MNT-2026-002 属范围外缺席",
          trap["MNT-2026-002"].in_scope is False
          and trap["MNT-2026-002"].last_scope == "OLD::12")
    check("MNT-2026-001 凭正面完结证据归类，而非缺席",
          order_class(final, "MNT-2026-001") is RelationState.COMPLETED)
    check("MNT-2026-002 未被误记为完结",
          order_class(final, "MNT-2026-002") is RelationState.NEW_BINDING)

    print("\n[4] 来源分别迟到时不拼出不存在的树")
    pre_reconciler, pre = report_for(CANONICAL_CUTOFF_PRE_BACKFILL)
    check("回补前 MNT-2026-001 仍可凭旧页完结证据确认",
          [c.order_id for c in pre.completed] == ["MNT-2026-001"])
    pre_moved = next(o for o in pre.order_results if o.order_id == "MNT-2026-002")
    check("回补前 MNT-2026-002 判待补且不进树",
          pre_moved.classification is RelationState.PENDING_BACKFILL
          and pre.tree.node_for(CustomerKey("NEW", "47")) is None
          and all(r.order_id != "MNT-2026-002" for r in pre.tree.relations()))
    check("回补前待补缺页含迟到的 ORD-NEW-P2",
          "ORD-NEW-P2" in pre_moved.pending.missing_page_ids)

    _mid_reconciler, mid = report_for(CANONICAL_CUTOFF_ORDER_PAGE_LATE)
    mid_moved = next(o for o in mid.order_results if o.order_id == "MNT-2026-002")
    check("新订单页到达、客户新页未到：MNT-002 仍按来源关联号确认 NEW::47",
          mid_moved.classification is RelationState.NEW_BINDING
          and mid_moved.active_relation.customer == CustomerKey("NEW", "47")
          and mid_moved.active_relation.directory_verified is False)

    print("\n[5] 历史日发布树不可被晚来新客户页改写")
    historical = build_canonical_reconciler(
        received_page_ids=["CUST-OLD-P1", "ORD-OLD-P1", "ORD-OLD-P2"]
    )
    publication = historical.publish_day(
        CANONICAL_HISTORICAL_DAY,
        receipt_cutoff="2026-11-18T08:00:00",
        note="office publication",
    )
    frozen = {(r.order_number, str(r.customer)) for r in publication.relations}
    check("2026-11-14 发布树为三条旧绑定",
          frozen == {("MNT-2026-001", "OLD::12"),
                    ("MNT-2026-002", "OLD::12"),
                    ("MNT-2026-003", "OLD::13")})
    from simple_salesforce.reconcile import CANONICAL_RECEIVED_AT

    for page in canonical_pages():
        if page.manifest.page_id in {"CUST-OLD-P1", "ORD-OLD-P1", "ORD-OLD-P2"}:
            continue
        at = CANONICAL_RECEIVED_AT.get(page.manifest.page_id)
        if at:
            historical.ingest_page(page, received_at=at)
    after = {(r.order_number, str(r.customer))
             for r in historical.tree_for_day(CANONICAL_HISTORICAL_DAY).relations()}
    check("晚来新客户页到达后，已发布历史树保持旧绑定", after == frozen)
    fresh_hist = historical.reconcile_day(CANONICAL_HISTORICAL_DAY)
    check("按业务时间重算 2026-11-14 仍是 OLD::12（新绑定 11-18 才生效）",
          next(o for o in fresh_hist.order_results if o.order_id == "MNT-2026-002")
          .active_relation.customer == CustomerKey("OLD", "12"))

    print("\n[6] 可入仓关系随原页版本与实际来源读回")
    reader = reconciler.source_reader()
    readbacks = [verify_relation_readback(r, reader) for r in final.tree.relations()]
    check("当日树全部关系读回校验通过", all(rb.ok for rb in readbacks))
    for relation in final.tree.relations():
        prov = relation.provenance
        check(f"{relation.order_number}  provenance 完整",
              bool(prov.page_id and prov.version and prov.interval["start"]
                   and prov.interval["end"] and prov.covered_scopes
                   and prov.source_record_id and prov.received_at
                   and prov.source_association_numbers["customer_number"]
                   == relation.customer.number)
              )

    print("\n[7] 日常单流 query_all_iter 适配存在且为懒迭代")
    from simple_salesforce.reconcile import iter_daily_stream_records

    class LazyClient:
        def __init__(self):
            self.calls = 0

        def query_all_iter(self, query, include_deleted=False, **kwargs):
            self.calls += 1
            yield {"Id": "evt-1", "OrderNumber": "DAILY-1"}

    client = LazyClient()
    stream = iter_daily_stream_records(client, "SELECT Id FROM AfterSalesOrder__c")
    check("query_all_iter 被调用且首条记录可取",
          client.calls == 0 and next(stream)["OrderNumber"] == "DAILY-1"
          and client.calls == 1)

    print("\n=== 验收结果 ===")
    if FAILURES:
        print(f"失败 {len(FAILURES)} 项：{FAILURES}")
        return 1
    print("全部验收通过：旧绑定/新绑定/确已完结/仍待补四类确认齐备，"
          "覆盖与来源关联号可溯源，迟到来源不拼造树，历史发布不被回挂。")
    return 0


def order_class(report, order_id):
    return next(o for o in report.order_results if o.order_id == order_id).classification


if __name__ == "__main__":
    raise SystemExit(main())
