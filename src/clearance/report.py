"""Generate the countable sample reports under reports/.

Three runs are emitted so that old signed manifests and new borrowing
records remain independently verifiable:

* ``baseline``  - the work order as received, including the one-quota
  catalog card and the unauthorized generic zho card.
* ``reissued``  - after one supplementary approval card is issued.
* ``revoked``   - after one lending quota is revoked.

Each run persists both desk manifests, per-book original attributes,
the card actually used, the undeliverable list, the batch solution
count and equal-cost witnesses.  Every manifest is re-verified through
exact pycountry field lookups only.
"""

from __future__ import annotations

import json
import os

from clearance.audit import verify_manifest_pair
from clearance.engine import (
    FIELD_BIBLIOGRAPHIC,
    Card,
    NEW_DESK,
    OLD_DESK,
)
from clearance.scenario import (
    REQUESTER_JIA,
    REQUESTER_YI,
    build_work_order,
    card_snapshot,
    solution_as_dict,
)

REPORT_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
    "reports",
)


def quota_snapshot(order) -> dict[str, int]:
    return {card.card_id: card.quota for card in order.cards}


def write_json(name: str, payload: dict) -> str:
    path = os.path.join(REPORT_DIR, name)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
    return path


def run_baseline():
    order = build_work_order()
    solution = order.solve(run_label="baseline")
    payload = solution_as_dict(solution)
    payload["card_snapshot"] = card_snapshot(order)
    payload["macro_edges"] = {
        key: sorted(values) for key, values in order.macro_edges.items()
    }
    errors = verify_manifest_pair(
        solution.manifests,
        quota_snapshot(order),
        macro_edges=order.macro_edges,
    )
    payload["verification_errors"] = errors
    return order, solution, payload


def run_reissued():
    order = build_work_order()
    order.issue_card(
        Card(
            card_id="C_GER_SUPPLEMENT",
            card_field=FIELD_BIBLIOGRAPHIC,
            card_value="ger",
            quota=1,
            macro_allowed=False,
            eligible_requesters=frozenset({REQUESTER_JIA, REQUESTER_YI}),
            origin="supplementary_issuance",
            note="Supplementary catalog card issued after the baseline run",
        )
    )
    solution = order.solve(run_label="reissued")
    payload = solution_as_dict(solution)
    payload["card_snapshot"] = card_snapshot(order)
    payload["macro_edges"] = {
        key: sorted(values) for key, values in order.macro_edges.items()
    }
    payload["verification_errors"] = verify_manifest_pair(
        solution.manifests,
        quota_snapshot(order),
        macro_edges=order.macro_edges,
    )
    return order, solution, payload


def run_revoked():
    order = build_work_order()
    order.revoke_quota("C_ZHO_AUTHORIZED")
    solution = order.solve(run_label="revoked")
    payload = solution_as_dict(solution)
    payload["card_snapshot"] = card_snapshot(order)
    payload["macro_edges"] = {
        key: sorted(values) for key, values in order.macro_edges.items()
    }
    payload["verification_errors"] = verify_manifest_pair(
        solution.manifests,
        quota_snapshot(order),
        macro_edges=order.macro_edges,
    )
    return order, solution, payload


def render_markdown(run_payloads: dict[str, dict]) -> str:
    lines: list[str] = []
    lines.append("# 双清册借阅批准报告 (Two-manifest loan clearance report)\n")
    lines.append(
        "识别口径: 仅使用 pycountry 精确字段 get()，"
        "禁止 lookup() 宽松匹配。\n"
    )
    for label, payload in run_payloads.items():
        lines.append(f"## 运行: {label}\n")
        lines.append(
            f"- 交付书数: {payload['delivered_count']} / 3; "
            f"宏语言替代: {payload['macro_substitution_count']}; "
            f"可行整批解: {payload['feasible_batch_solutions']}; "
            f"同成本见证数: {len(payload['equal_cost_witnesses'])}"
        )
        lines.append(f"- 无效卡(精确字段不成立): {payload['invalid_cards']}")
        lines.append("- 同成本见证(交付书 -> 批准卡):")
        for witness in payload["equal_cost_witnesses"]:
            rendered = ", ".join(
                f"{book_id}->{card_id}"
                for book_id, card_id in sorted(witness.items())
            )
            lines.append(f"  - {rendered}")
        lines.append(f"- 复核错误: {payload['verification_errors'] or '无'}\n")
        for desk in (OLD_DESK, NEW_DESK):
            entries = payload["manifests"][desk.desk_id]
            lines.append(f"### {desk.label} (`{desk.desk_id}`)\n")
            lines.append(
                "| book | requester | 书记录 | scope | 卡解析记录 | 原数据属性 | "
                "批准卡 | 宏替代 | 保留原语种 |"
            )
            lines.append("|---|---|---|---|---|---|---|---|---|")
            for entry in entries:
                lines.append(
                    "| {book_id} | {requester} | {record_alpha_3} "
                    "({record_name}) | {record_scope} | "
                    "{card_record_alpha_3} | "
                    "{original_field}={original_value} | {card_id} "
                    "({card_field}={card_value}) | {macro} | "
                    "{preserved} |".format(
                        macro="是" if entry["macro_substitute"] else "否",
                        preserved=entry["preserved_language"],
                        **entry,
                    )
                )
            lines.append("")
        lines.append("### 不能交付的书\n")
        if not payload["undeliverable"]:
            lines.append("- 无\n")
        for item in payload["undeliverable"]:
            lines.append(
                f"- {item['book_id']}: 候选卡 {item['candidate_cards']}; "
                f"原因 {'; '.join(item['reasons'])}"
            )
        lines.append("\n### 卡快照\n")
        for card_id, snapshot in payload["card_snapshot"].items():
            lines.append(f"- `{card_id}`: {snapshot}")
        lines.append("")
    return "\n".join(lines)


def main() -> None:
    os.makedirs(REPORT_DIR, exist_ok=True)
    baseline_order, baseline_solution, baseline_payload = run_baseline()
    _, _, reissued_payload = run_reissued()
    _, _, revoked_payload = run_revoked()

    # The baseline manifest pair must still verify against the *old*
    # quota snapshot after later administrative actions, while the new
    # records verify against their own snapshots.
    baseline_quotas = {
        card_id: snapshot["quota"]
        for card_id, snapshot in baseline_payload["card_snapshot"].items()
    }
    stale_errors = verify_manifest_pair(
        baseline_solution.manifests,
        baseline_quotas,
        macro_edges=baseline_order.macro_edges,
    )

    payloads = {
        "baseline": baseline_payload,
        "reissued": reissued_payload,
        "revoked": revoked_payload,
    }
    for label, payload in payloads.items():
        write_json(f"{label}.json", payload)

    cross_check = {
        "old_signed_manifests_still_verify_against_old_snapshot": (
            not stale_errors
        ),
        "old_manifest_verification_errors": stale_errors,
        "new_borrowing_records_verify_against_own_snapshots": all(
            not payload["verification_errors"] for payload in payloads.values()
        ),
        "audit_trail": {
            "reissued": ["issue_card C_GER_SUPPLEMENT"],
            "revoked": ["revoke_quota C_ZHO_AUTHORIZED remaining=0"],
        },
    }
    write_json("cross_run_verification.json", cross_check)
    with open(
        os.path.join(REPORT_DIR, "clearance_report.md"),
        "w",
        encoding="utf-8",
    ) as handle:
        handle.write(render_markdown(payloads))
    print(json.dumps(cross_check, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
