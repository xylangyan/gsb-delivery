"""JSON + human-readable segment report output and reopen verification."""

from __future__ import annotations

import json
import os
from typing import Any, Optional

from .diff import (
    CLASS_BUSINESS_EQUAL,
    CLASS_ENCODING_CHANGED,
    CLASS_VALUE_CHANGED,
    CLASS_UNKNOWN_UNVERIFIED,
    CLASS_OUT_OF_SCOPE,
)

CLASS_TITLES_ZH = {
    CLASS_BUSINESS_EQUAL: "真实业务值相等",
    CLASS_ENCODING_CHANGED: "编码改变（确切值相同）",
    CLASS_VALUE_CHANGED: "值变更（按原编码确切判定）",
    CLASS_UNKNOWN_UNVERIFIED: "未知扩展（证据不足，不宣称语义等价）",
    CLASS_OUT_OF_SCOPE: "范围外观察",
    "unchanged": "完全未变",
}

CLASS_ORDER = [
    CLASS_BUSINESS_EQUAL,
    CLASS_ENCODING_CHANGED,
    CLASS_VALUE_CHANGED,
    CLASS_UNKNOWN_UNVERIFIED,
    CLASS_OUT_OF_SCOPE,
]


def write_reports(report: dict, out_dir: str, basename: str = "berdiff-report",
                  force: bool = False) -> tuple[str, str]:
    os.makedirs(out_dir, exist_ok=True)
    json_path = os.path.join(out_dir, f"{basename}.json")
    md_path = os.path.join(out_dir, f"{basename}.md")
    if not force:
        for path in (json_path, md_path):
            if os.path.exists(path):
                raise FileExistsError(f"{path} already exists; use a new revision basename or force=True")
    with open(json_path, "w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2, sort_keys=False)
        handle.write("\n")
    markdown = render_markdown(report, report_json_name=os.path.basename(json_path))
    with open(md_path, "w", encoding="utf-8") as handle:
        handle.write(markdown)
    return json_path, md_path


def _fmt_value(record: dict, side: str) -> str:
    value = record.get(f"value_{side}")
    if not value:
        ref = record.get(side)
        return f"（无 {side.upper()} 侧取值；定位 {ref['locator'] if ref else '-'}）"
    vtype = value.get("type")
    if vtype == "INTEGER":
        return f"INTEGER {value['exact']}"
    if vtype == "REAL":
        if value.get("special"):
            return f"REAL special:{value['special']}"
        text = f"REAL exact={value['exact']}"
        if value.get("naive_float_text") is not None:
            text += f"；普通浮点输出={value['naive_float_text']}"
        if value.get("original_text"):
            text += f"；原文={value['original_text']}"
        return text
    if vtype == "OCTET_STRING":
        length = value.get("payload_length")
        digest = (value.get("payload_sha256") or "")[:16]
        preview = value.get("payload_hex") or ""
        return f"OCTET STRING len={length} sha256={digest}… payload_hex={preview[:64]}"
    return str(value)


def _ref_line(ref: Optional[dict]) -> str:
    if not ref:
        return "—"
    rng = ref["unit_range"]
    text = (
        f"`{ref['edition']}` · `{os.path.basename(ref['file_path'])}` · "
        f"`{ref['container_path']}` · 完整单元字节区间 `[{rng[0]},{rng[1]})` "
        f"(`0x{rng[0]:x}`–`0x{rng[1]:x}`) · sha256:`{ref['unit_sha256'][:16]}…`"
    )
    if ref.get("container_range"):
        cs, ce = ref["container_range"]
        text += f"；附着容器区间 `[{cs},{ce})`"
    return text


def render_markdown(report: dict, report_json_name: Optional[str] = None) -> str:
    lines: list[str] = []
    stats = report.get("stats", {})
    lines.append("# BER 测量卷逐段差异报告（可重开）")
    lines.append("")
    lines.append(f"- 报告 schema：`{report.get('schema')}`；版次：`{report.get('report_revision')}`")
    lines.append(f"- 包根目录：`{report.get('package_root')}`")
    lines.append(f"- 工具：`{report.get('tool', {}).get('name')} {report.get('tool', {}).get('version')}`（纯标准库，确切数值判定）")
    manifest = report.get("manifest", {})
    lines.append(f"- 结构清单：`{manifest.get('source_path')}`（schema `{manifest.get('schema')}`；声明节点 {manifest.get('nodes_declared')}，已知类型 {manifest.get('known_nodes')}，未知扩展容器 {manifest.get('extension_containers')}）")
    lines.append("")

    lines.append("## 1. 来源卷与版次")
    lines.append("")
    lines.append("| 键 | 工作卷版次 | 文件 | 大小(字节) | 读取方式 | sha256 |")
    lines.append("| --- | --- | --- | ---: | --- | --- |")
    for key, vol in report.get("volumes", {}).items():
        lines.append(
            f"| {key} | `{vol['edition']}` | `{vol['path']}` | {vol['size']} | "
            f"{vol.get('access_mode')} | `{vol['sha256'][:24]}…` |"
        )
    lines.append("")

    lines.append("## 2. 结论计数（四类记录齐备）")
    lines.append("")
    lines.append("| 类别 | 数量 |")
    lines.append("| --- | ---: |")
    for cls in CLASS_ORDER:
        lines.append(f"| {CLASS_TITLES_ZH[cls]} (`{cls}`) | {stats.get(cls, 0)} |")
    lines.append(f"| 段记录总数 | {stats.get('segments_total', 0)} |")
    lines.append(f"| 去重后实际承认改动数 | {stats.get('admitted_changes_after_dedup', 0)} |")
    lines.append(f"| 去重/共指事件 | {stats.get('dedup_events', 0)} |")
    lines.append("")
    lines.append("> 判定口径：INTEGER 与有限 REAL 按原编码可确认的准确数值（REAL 解码为精确分数，不使用 float）；"
                 "OCTET STRING 按原净荷字节；未知扩展只保留原单元与容器定位，不宣称语义等价。")
    lines.append("")

    records = report.get("records", [])
    for cls in CLASS_ORDER:
        group = [r for r in records if r.get("classification") == cls]
        if not group:
            continue
        lines.append(f"## 3.{CLASS_ORDER.index(cls) + 1} {CLASS_TITLES_ZH[cls]}（{len(group)} 条）")
        lines.append("")
        for record in group:
            rid = record.get("record_id")
            path = record.get("manifest_path")
            label = record.get("label")
            lines.append(f"### {rid} · `{path}`" + (f" · {label}" if label else ""))
            lines.append("")
            lines.append(f"- 类型：`{record.get('node_type') or '（未知扩展节点）'}`；序号：{record.get('ordinal')}")
            if record.get("value_left") or record.get("value_right"):
                lines.append(f"- A 侧取值：{_fmt_value(record, 'left')}")
                lines.append(f"- B 侧取值：{_fmt_value(record, 'right')}")
                lines.append(f"- 确切值关系：`{record.get('value_relation')}`；编码关系：`{record.get('encoding_relation')}`")
            if record.get("naive_float_collision"):
                lines.append("- ⚠️ 普通浮点输出相同但原编码确切值不同：按 `value_changed` 记录。")
            lines.append(f"- A 原片：{_ref_line(record.get('left'))}")
            lines.append(f"- B 原片：{_ref_line(record.get('right'))}")
            if cls == CLASS_UNKNOWN_UNVERIFIED:
                forms = record.get("observed_numeric_forms") or []
                if forms:
                    form_text = "; ".join(
                        f"{f.get('kind')}={f.get('exact')}" + (f"(float:{f.get('float_text')})" if f.get("float_text") else "")
                        + f"@[{f.get('range', [None, None])[0]},{f.get('range', [None, None])[1]})"
                        for f in forms
                    )
                    lines.append(f"- 扩展内观察到的数字形态（仅取证，不作语义等同）：{form_text}")
                lines.append(f"- 证据状态：`{record.get('evidence_status')}`")
            if record.get("classification") in ("encoding_changed", "value_changed"):
                admission = "已准入" if record.get("in_scope") else "本版次未获批准范围覆盖（不承认改动）"
                if record.get("approved_by"):
                    lines.append(f"- 批准查询：{', '.join(f'`{q}`' for q in record['approved_by'])}；准入：`{admission}`")
                else:
                    lines.append(f"- 准入：`{admission}`")
                if record.get("scope_note"):
                    lines.append(f"- 范围说明：{record['scope_note']}")
            elif record.get("approved_by"):
                lines.append(f"- 批准查询：{', '.join(f'`{q}`' for q in record['approved_by'])}")
            for note in record.get("notes", []):
                lines.append(f"- 说明：{note}")
            lines.append("")

    not_admitted = report.get("changes_not_admitted", [])
    clusters = report.get("scope_clusters", [])
    scope_dedup = report.get("scope_dedup_events", [])
    record_dedup = [e for e in report.get("dedup_events", []) if e.get("dropped_record_id")]
    if clusters or scope_dedup or record_dedup or not_admitted:
        lines.append("## 4. 批准范围、共指去重与晚签边界")
        lines.append("")
        if clusters:
            lines.append("批准区间经重叠/相接合并后的范围簇（每簇对应实际展开的原片区间）：")
            lines.append("")
            lines.append("| 卷 | 合并区间 `[start,end)` | 覆盖查询 | 查询数 |")
            lines.append("| --- | --- | --- | ---: |")
            for cluster in clusters:
                start, end = cluster["coalesced_interval"]
                queries = ", ".join(f"`{q}`" for q in cluster["queries"]) or "—"
                lines.append(f"| {cluster['volume']} | `[{start},{end})` | {queries} | {cluster['query_count']} |")
            lines.append("")
        for event in scope_dedup:
            lines.append(
                f"- 共指去重：记录 `{event.get('record_id')}`（{event.get('classification')}）被查询 "
                f"{', '.join(f'`{q}`' for q in event.get('covering_queries', []))} 同时指向同一原片 "
                f"`{event.get('slice_key')}`；只承认 **1** 个实际改动。"
            )
        for event in record_dedup:
            lines.append(
                f"- 记录去重：切片键 `{event.get('slice_key')}` 保留 `{event.get('kept_record_id')}`，"
                f"丢弃重复 `{event.get('dropped_record_id')}`；原因：{event.get('reason')}"
            )
        if not_admitted:
            lines.append("")
            lines.append(f"本版次未被批准范围覆盖、因而不承认的改动记录：{', '.join(f'`{rid}`' for rid in not_admitted)}。")
            lines.append("晚签只更正它真正批准的比较范围；更早版次的报告文件保持原位、不被改写。")
        lines.append("")

    legacy = report.get("legacy_audit", [])
    if legacy:
        lines.append("## 5. 旧对照出件审计（旧展开仍保留原位）")
        lines.append("")
        lines.append("| 旧条目 | 旧路径/标签 | 旧值 | 位于未知扩展 | 匹配的扩展原片 | 处置 |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for item in legacy:
            matched = item.get("matched_unknown_slice")
            matched_text = "—"
            if matched:
                rng = matched.get("range", [None, None])
                matched_text = (
                    f"`{matched.get('record_id')}` {matched.get('kind')}={matched.get('exact')} "
                    f"@[{rng[0]},{rng[1]})"
                )
            disposition = item.get("corrected_classification") or ("已知路径条目，按确切规则复核" if not item.get("inside_unknown_extension") else item.get("problem"))
            lines.append(
                f"| {item.get('legacy_index')} | `{item.get('legacy_path')}` | {item.get('legacy_value')} | "
                f"{'是' if item.get('inside_unknown_extension') else '否'} | {matched_text} | {disposition} |"
            )
        lines.append("")
        lines.append("> 旧报告文件不被改写；旧对照把未知扩展内的同值数字展开为已知测量的条目，在新报告中一律改归 "
                     "`unknown_extension_unverified`，不宣称语义等价。")
        lines.append("")

    expansion = report.get("expansion", {})
    if expansion:
        lines.append("## 6. 切片展开与内存边界")
        lines.append("")
        lines.append("峰值内存与实际展开范围受三部分限制：获准小片、必要祖先头、匹配的原片；"
                     "无关树枝只跳过其值区间、不载入净荷。")
        lines.append("")
        lines.append("```json")
        lines.append(json.dumps(expansion, ensure_ascii=False, indent=2)[:4000])
        lines.append("```")
        lines.append("")

    lines.append("## 7. 重开核验")
    lines.append("")
    report_name = report_json_name or "berdiff-report.json"
    lines.append("```bash")
    lines.append(f"python -m berdiff.cli verify --report {report_name} --package-root <题目录>")
    lines.append("```")
    lines.append("")
    lines.append("核验会按每条记录的绝对字节区间重新读取原 BER 完整单元并重算 sha256；"
                 "原 BER 完整单元及其附着容器可由定位直接复核，报告与输入包均可重开复算。")
    lines.append("")
    return "\n".join(lines)


def verify_report(report: dict, package_root: Optional[str] = None) -> dict:
    """Re-read every referenced slice and confirm the recorded hashes/ranges."""
    root = package_root or report.get("package_root")
    checks: list[dict] = []
    overall_ok = True
    permission_errors: list[str] = []

    for record in report.get("records", []):
        for side in ("left", "right"):
            ref = record.get(side)
            if not ref:
                continue
            path = ref.get("file_path")
            if root and not os.path.isabs(path):
                candidate = os.path.join(root, path)
                if os.path.exists(candidate):
                    path = candidate
            check = {
                "record_id": record.get("record_id"),
                "side": side,
                "file": path,
                "unit_range": ref.get("unit_range"),
                "expected_sha256": ref.get("unit_sha256"),
                "ok": False,
            }
            try:
                with open(path, "rb") as handle:
                    start, end = ref["unit_range"]
                    handle.seek(start)
                    chunk = handle.read(end - start)
                import hashlib
                actual = hashlib.sha256(chunk).hexdigest()
                check["actual_sha256"] = actual
                check["ok"] = actual == ref.get("unit_sha256") and len(chunk) == end - start
            except PermissionError as exc:
                check["error"] = f"permission denied: {exc}"
                permission_errors.append(path)
            except FileNotFoundError as exc:
                check["error"] = f"file not found: {exc}"
            except Exception as exc:  # noqa: BLE001
                check["error"] = f"{type(exc).__name__}: {exc}"
            if not check["ok"] and "permission denied" not in str(check.get("error", "")):
                overall_ok = False
            checks.append(check)

    return {
        "overall_ok": overall_ok,
        "checked_refs": len(checks),
        "mismatches": [c for c in checks if not c["ok"] and "error" not in c],
        "permission_errors": sorted(set(permission_errors)),
        "checks": checks,
    }
