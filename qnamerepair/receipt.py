"""Receipt and human-readable audit report rendering."""

from __future__ import annotations

import difflib
import json
from pathlib import Path
from typing import Any

from .model import PARTIAL, PUBLISHED, UNPUBLISHABLE
from .planner import PlanOutcome
from .runtime import Materialized

STATUS_LABEL = {
    PUBLISHED: "可发布（已达全部展开名要求，改动最少）",
    PARTIAL: "部分回执（存在无合法前缀的卡，不得冒充完整成品）",
    UNPUBLISHABLE: "不可发布（授权不足或约束冲突，附失真诊断）",
}


def _diff_text(before: str, after: str, name: str) -> str:
    return "".join(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=f"a/{name}",
            tofile=f"b/{name}",
        )
    )


def write_diff_ledger(materialized: Materialized, out_dir: Path) -> list[str]:
    diffs: list[str] = []
    for artifact_id, patched in materialized.artifact_patched.items():
        original = materialized.artifact_original[artifact_id]
        if patched != original:
            diff = _diff_text(original, patched, f"artifact:{artifact_id}")
            path = out_dir / f"diff_{artifact_id}.diff"
            path.write_text(diff, encoding="utf-8")
            diffs.append(str(path.name))
    for doc_id, final_text in materialized.doc_final.items():
        original = materialized.doc_original[doc_id]
        if final_text != original:
            diff = _diff_text(original, final_text, f"document:{doc_id}")
            path = out_dir / f"diff_{doc_id}.diff"
            path.write_text(diff, encoding="utf-8")
            diffs.append(str(path.name))
    combined = out_dir / "changes.diff"
    combined_parts: list[str] = []
    for artifact_id, patched in materialized.artifact_patched.items():
        original = materialized.artifact_original[artifact_id]
        if patched != original:
            combined_parts.append(
                _diff_text(original, patched, f"artifact:{artifact_id}")
            )
    for doc_id, final_text in materialized.doc_final.items():
        original = materialized.doc_original[doc_id]
        if final_text != original:
            combined_parts.append(
                _diff_text(original, final_text, f"document:{doc_id}")
            )
    combined.write_text("\n".join(combined_parts), encoding="utf-8")
    return diffs


def build_receipt(
    job: Any,
    outcome: PlanOutcome,
    written_outputs: dict[str, str],
    reference_results: list[dict[str, Any]],
) -> dict[str, Any]:
    materialized = outcome.materialized
    evaluation = outcome.evaluation
    receipt: dict[str, Any] = {
        "job_id": job.job_id,
        "title": job.title,
        "order_id": outcome.order_id,
        "order_title": job.orders
        and next(
            (order.title for order in job.orders if order.id == outcome.order_id),
            outcome.order_id,
        ),
        "kind": job.orders
        and next(
            (order.kind for order in job.orders if order.id == outcome.order_id),
            "shared_qname",
        ),
        "status": outcome.status,
        "complete": outcome.status == PUBLISHED,
        "minimal_changes": outcome.status == PUBLISHED,
        "change_count": materialized.change_count if materialized else 0,
        "expected_change_count": next(
            (
                order.expected_changes
                for order in job.orders
                if order.id == outcome.order_id
            ),
            None,
        ),
        "expected_status": next(
            (
                order.expected_status
                for order in job.orders
                if order.id == outcome.order_id
            ),
            None,
        ),
        "search": {
            "search_space_size": outcome.search_space_size,
            "candidates_evaluated": outcome.candidates_evaluated,
            "optimal_cost": outcome.optimal_cost,
            "winning_signature": outcome.signature,
        },
        "changes": [change.as_dict() for change in materialized.changes]
        if materialized
        else [],
        "shared_artifacts": [],
        "ports": {},
        "distortions": evaluation.distortion_rows()
        if evaluation
        else outcome.diagnosis.get("distortions", []),
        "diagnosis": outcome.diagnosis,
        "unresolved_cards": outcome.unresolved_cards,
        "viable_prefixes": outcome.viable_prefixes,
        "reference_ports": reference_results,
        "outputs": written_outputs,
        "reader": {
            "engine": "lxml",
            "note": "Expanded names are read back by parsing the produced XML with lxml and resolving QName tokens against the element in-scope namespace map.",
        },
        "input_card_identity_ok": materialized.input_card_identity_ok
        if materialized
        else None,
        "identity_notes": materialized.identity_notes if materialized else [],
        "note": outcome.note,
    }

    if materialized is not None and evaluation is not None:
        for doc in job.documents:
            receipt["ports"][doc.id] = {
                "file": written_outputs.get(
                    f"doc:{doc.id}", doc.output_name or f"{doc.id}.xml"
                ),
                "role": doc.role,
                "resolutions": [
                    res.as_dict() for res in evaluation.resolutions.get(doc.id, [])
                ],
                "labels": evaluation.labels.get(doc.id, []),
                "all_ok": all(res.ok for res in evaluation.resolutions.get(doc.id, []))
                and all(
                    label["ok"] and label["text_matches"]
                    for label in evaluation.labels.get(doc.id, [])
                ),
            }
        for artifact in job.artifacts:
            patched = materialized.artifact_patched.get(artifact.id, "")
            receipt["shared_artifacts"].append(
                {
                    "id": artifact.id,
                    "output": written_outputs.get(
                        f"artifact:{artifact.id}",
                        artifact.output_name or f"{artifact.id}.xml",
                    ),
                    "sha256": __import__(
                        "qnamerepair.xmlsource", fromlist=["sha256_text"]
                    ).sha256_text(patched),
                    "byte_length": len(patched.encode("utf-8")),
                    "used_by_documents": [
                        doc.id for doc in job.documents if artifact.id in doc.embeds
                    ],
                    "edit_locations_counted_once": sum(
                        1
                        for change in materialized.changes
                        if change.scope_type == "artifact"
                        and change.scope_id == artifact.id
                    ),
                }
            )
    return receipt


def render_markdown(receipt: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append(f"# 回查回执 · {receipt['order_id']}")
    lines.append("")
    lines.append(f"- 工单标题：{receipt.get('order_title', '')}")
    lines.append(
        f"- 结论状态：**{STATUS_LABEL.get(receipt['status'], receipt['status'])}**"
    )
    lines.append(
        f"- 授权改动处数：**{receipt['change_count']}**"
        + (
            f"（工单预期最少 {receipt['expected_change_count']} 处）"
            if receipt.get("expected_change_count") is not None
            else ""
        )
    )
    lines.append(
        f"- 搜索空间 / 实际候选：{receipt['search']['search_space_size']} / {receipt['search']['candidates_evaluated']}，最优代价 {receipt['search']['optimal_cost']}"
    )
    if receipt.get("note"):
        lines.append(f"- 说明：{receipt['note']}")
    lines.append("")

    lines.append("## 实际变更（每处可核）")
    if receipt["changes"]:
        lines.append("")
        lines.append("| # | 范围 | 位置 | 改动 | 前 | 后 | 坐标 |")
        lines.append("|---|---|---|---|---|---|---|")
        for change in receipt["changes"]:
            coord = (
                f"L{change.get('line')}:{change.get('column')}"
                if change.get("line")
                else ""
            )
            before = (change.get("before") or "").replace("|", "\\|")
            after = (change.get("after") or "").replace("|", "\\|")
            location = change["location"].replace("|", "\\|")
            lines.append(
                f"| {change['seq']} | {change['scope_type']}:{change['scope_id']} | {location} | "
                f"{change['kind']} | `{before}` | `{after}` | {coord} |"
            )
    else:
        lines.append("无授权改动。")
    lines.append("")

    lines.append("## 两个/多个实际读口的展开名")
    for doc_id, port in receipt.get("ports", {}).items():
        lines.append(f"### 读口 `{doc_id}`（{port['role']}，文件 `{port['file']}`）")
        lines.append("")
        lines.append("| 代码/标签 | 词位 | 书写形式 | 展开名 | 期望展开名 | 结果 |")
        lines.append("|---|---|---|---|---|---|")
        for res in port["resolutions"]:
            actual = res["expanded_uri"] or ""
            actual_name = f"{{{actual}}}{res['local']}" if actual else res["local"]
            expected = res["expected_uri"] or ""
            expected_name = (
                f"{{{expected}}}{res['expected_local']}"
                if expected
                else res["expected_local"]
            )
            mark = "✅" if res["ok"] else "❌ 失真"
            lines.append(
                f"| {res['target_id']} | #{res['token_index']} | `{res['lexical']}` | "
                f"`{actual_name}` | `{expected_name}` | {mark} |"
            )
        for label in port["labels"]:
            actual_name = (
                f"{{{label['expanded_uri']}}}{label['local']}"
                if label["expanded_uri"]
                else label["local"]
            )
            expected_name = (
                f"{{{label['expected_uri']}}}{label['expected_local']}"
                if label["expected_uri"]
                else label["expected_local"]
            )
            mark = "✅" if label["ok"] and label["text_matches"] else "❌ 失真"
            lines.append(
                f"| 标签 {label['id']} | element | `<{label['local']}>` | "
                f"`{actual_name}` | `{expected_name}` | {mark} |"
            )
        lines.append("")

    if receipt.get("shared_artifacts"):
        lines.append("## 共用卡片字节")
        for artifact in receipt["shared_artifacts"]:
            lines.append(
                f"- `{artifact['id']}` → `{artifact['output']}`，sha256 `{artifact['sha256'][:16]}…`，"
                f"{artifact['byte_length']} 字节，被 {', '.join(artifact['used_by_documents'])} 共用；"
                f"卡内改动 {artifact['edit_locations_counted_once']} 处只计一次。"
            )
        lines.append("")

    if receipt.get("reference_ports"):
        lines.append("## 早先分开交付的原册（仍各可查）")
        for ref in receipt["reference_ports"]:
            mark = "✅" if ref["ok"] else "❌"
            lines.append(
                f"- `{ref['document']}` `{ref['locator']}[{ref['token_index']}]` "
                f"`{ref['lexical']}` → `{ref['expanded_name']}`（来源 {ref.get('source', '')}）{mark}"
            )
        lines.append("")

    distortions = receipt.get("distortions", [])
    if distortions:
        lines.append("## 失真诊断（不可发布原因）")
        for row in distortions:
            lines.append(
                f"- [{row['kind']}] `{row['target_id']}` @ `{row['document']}` {row['locator']}："
                f"期望 `{row['expected_expanded']}`，实际读到 `{row['actual_expanded']}`。"
            )
        gaps = receipt.get("diagnosis", {}).get("blocking_gaps", [])
        for gap in gaps:
            lines.append(f"- 授权缺口 `{gap['issue']}`：{gap['detail']}")
        for conflict in receipt.get("diagnosis", {}).get("structural_conflicts", []):
            lines.append(f"- 结构冲突：{conflict['reason']}")
        for card in receipt.get("unresolved_cards", []):
            lines.append(
                f"- 无合法前缀卡 `{card['card']}`（批准表 {card['approved']}）：{card['reason']}"
            )
        lines.append("")

    lines.append("## 产物清单")
    for key, path in receipt.get("outputs", {}).items():
        lines.append(f"- `{key}` → `{path}`")
    lines.append("")
    return "\n".join(lines)


def write_receipt_files(receipt: dict[str, Any], out_dir: Path) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    receipt_path = out_dir / "receipt.json"
    receipt_path.write_text(
        json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    report_path = out_dir / "report.md"
    report_path.write_text(render_markdown(receipt), encoding="utf-8")
    return receipt_path, report_path
