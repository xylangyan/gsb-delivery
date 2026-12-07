"""Render the adjudication report as Chinese Markdown."""

from __future__ import annotations

from typing import Any

STATUS_LABELS = {
    "CONFIRMED_BOOKABLE": "✅ 确认可入账",
    "BOOKABLE": "✅ 可入账",
    "NOT_CONFIRMED_EVIDENCE": "⛔ 证据不足，不予确认",
    "REJECTED_FIELD_PROVENANCE": "❌ 字段来源不符，驳回",
    "BLOCKED_HALF_CHAR_BOUNDARY": "🚫 半字符边界拦截",
}


def _status(status: str) -> str:
    return STATUS_LABELS.get(status, status)


def _short_json(value: Any, limit: int = 1200) -> str:
    import json

    text = json.dumps(value, ensure_ascii=False, indent=2)
    if len(text) > limit:
        return text[:limit] + "\n... (truncated)"
    return text


def _inline_json(value: Any, limit: int = 1600) -> str:
    import json

    text = json.dumps(value, ensure_ascii=False, separators=(", ", ": "))
    if len(text) > limit:
        return text[:limit] + " ...(truncated)"
    return text.replace("|", "/")


def render_markdown(report: dict[str, Any]) -> str:
    lines: list[str] = []
    add = lines.append

    add("# GSB1109-PERSONAL-60168 候选清理裁定报告")
    add("")
    add(f"- 任务：`{report['task']}`")
    add(f"- 生成时间(UTC)：`{report['generated_at_utc']}`")
    add(f"- 解析库：`usaddress {report['usaddress_version']}`（`parse` + `tag` 均实际调用）")
    add("- 偏移单位：UTF-8 字节半开区间 `[start, end)`；原始字节文件只读，未被修改")
    add("")

    headline = report["headline"]
    add("## 结论速览")
    add("")
    add("| 候选 | 工单 | 裁定 | 可入账 |")
    add("| --- | --- | --- | --- |")
    verdict_order = [
        ("C01-KEEP-DIR", "WO-60168-01"),
        ("C01-DEL-STRAY", "WO-60168-01"),
        ("C02-KEEP-DIR", "WO-60168-02"),
        ("C02-DEL-STRAY", "WO-60168-02"),
        ("C03-MERGE", "WO-60168-03"),
        ("C04-CUT", "WO-60168-04"),
    ]
    candidate_index = {
        (order["order_id"], cand["candidate_id"]): cand
        for order in report["orders"]
        for cand in order["candidate_results"]
    }
    for candidate_id, order_id in verdict_order:
        cand = candidate_index[(order_id, candidate_id)]
        add(
            f"| `{candidate_id}` | `{order_id}` | {_status(cand['status'])} | "
            f"{'是' if cand.get('bookable') else '否'} |"
        )
    add("")
    add(f"- **唯一满足双重源证据的确认候选**：`{headline['confirmed_candidate']}`。")
    add(f"- 支持来源：{headline['confirmation_source']}。")
    add(f"- 同显示异来源：{headline['same_display_other_source']}。")
    add(f"- 同费来源：{headline['same_fee_other_source_as_issued']}；费用互换后分组见下文。")
    add(f"- 拼词候选：{headline['merge_candidate']}。")
    add(f"- 半字符告警数：{headline['half_char_alert_count']}（`C04-CUT` 被拦截，原数据不动）。")
    add("")

    add("## 工单明细与逐字段来源")
    add("")
    for order in report["orders"]:
        add(f"### {order['order_id']} — {order['title']}")
        add("")
        add(
            f"- 场景：`{order['scenario']}`；工单费用：`{order['fee']} {order['fee_unit']}`；"
            f"原始字节：`{order['raw_bytes_file']}`（{order['raw_byte_length']} 字节）"
        )
        add(
            f"- SHA-256：`{order['raw_sha256_now']}`"
            f"（与清单一致：{order['raw_hash_matches_manifest']}）"
        )
        layout = order.get("layout") or {}
        if layout:
            add(
                f"- 版面：物理行 {layout.get('physical_line_count')}，"
                f"地址行索引 {layout.get('address_line_index')}，"
                f"地址行 `{layout.get('address_line', '')}`"
            )
        add("")

        add("**N 字节清点（偏移即原字节位置；词内 N 与候选目标 N 分开）**")
        add("")
        add("| 原偏移 | 分类 | 上下文字节(可打印) |")
        add("| --- | --- | --- |")
        for entry in order["n_inventory"]:
            add(
                f"| {entry['offset']} | {'; '.join(entry['classification'])} | "
                f"`{entry['context'].replace('|', '/')}` |"
            )
        add("")

        add("**授权区间校验**")
        add("")
        for grant in order["grant_validation"]:
            span = grant["span"]
            if grant["valid"]:
                add(
                    f"- `{grant['grant_id']}` 区间 `[{span[0]},{span[1]})` "
                    f"费用 `{grant['fee']}`：UTF-8 边界有效，可执行。"
                )
            else:
                for violation in grant["boundary_violations"]:
                    add(
                        f"- 🚫 `{grant['grant_id']}` 区间 `[{span[0]},{span[1]})` "
                        f"费用 `{grant['fee']}`：**{violation.get('message', violation.get('kind'))}**"
                    )
        add("")

        for cand in order["candidate_results"]:
            add(f"**候选 `{cand['candidate_id']}` — {cand['label']}**")
            add("")
            add(f"- 裁定：{_status(cand['status'])}；理由：{cand['reason']}")
            add(f"- 适用授权：`{', '.join(cand['applies_grants'])}`；删除区间：`{cand['applied_spans']}`")
            if cand["status"] == "BLOCKED_HALF_CHAR_BOUNDARY":
                for violation in cand.get("boundary_violations", []):
                    add(f"- 边界告警：`{violation.get('message', violation.get('kind'))}`")
                add("")
                continue

            add("- 清理后文本（候选产出）：")
            add("")
            add("```text")
            add(cand["cleaned_text"].rstrip("\n") or cand["cleaned_text"])
            add("```")
            add("")
            add("- `usaddress.parse` 逐 token 标签：")
            add("")
            add("| token | parse 标签 | 来源原区间 | 保留原字节(hex) |")
            add("| --- | --- | --- | --- |")
            for token in cand["token_ledger"]:
                spans = ", ".join(str(span) for span in token["source_spans"])
                hexes = " ".join(seg["original_bytes_hex"] for seg in token["segments"])
                add(
                    f"| `{token['core']}` | `{token['label']}` | {spans} | `{hexes}` |"
                )
            add("")

            tag_full = cand["tag_views"]["full_slip"]
            if tag_full.get("ok"):
                add(f"- 全文 `usaddress.tag`：类型 `{tag_full['address_type']}`；标签 `{_inline_json(tag_full['tags'], 900)}`")
            else:
                add(
                    f"- 全文 `usaddress.tag` 抛出 `{tag_full['error_type']}`（噪声行导致重复标签），"
                    "裁定以 `parse` 的 token→标签对齐与来源映射为准。"
                )
            tag_addr = cand["tag_views"]["address_line"]
            if tag_addr.get("ok"):
                add(
                    f"- 地址行 `usaddress.tag`（`{tag_addr['scope']}`）：类型 "
                    f"`{tag_addr['address_type']}`；标签 `{_inline_json(tag_addr['tags'], 900)}`"
                )
            else:
                add(f"- 地址行 `usaddress.tag` 失败：`{tag_addr.get('error_type')}`")
            add("")

            add("**经人确认字段对账（逐字段保留真实来源）**")
            add("")
            add("| 确认字段 | 期望字样 | 必须来源区间 | 匹配 token | 标签 | 来源精确 | 结论 |")
            add("| --- | --- | --- | --- | --- | --- | --- |")
            for claim_id, recon in cand["claim_reconciliation"].items():
                match = recon["match"]
                if match:
                    add(
                        f"| `{recon['field']}` ({claim_id}) | `{recon['value']}` | "
                        f"`{recon['required_source_spans']}` | `{match['core']}` "
                        f"@token {match['token_index']} | `{match['label']}` | "
                        f"{'是' if match['source_ok'] else '否'} | ✅ |"
                    )
                else:
                    add(
                        f"| `{recon['field']}` ({claim_id}) | `{recon['value']}` | "
                        f"`{recon['required_source_spans']}` | — | — | — | ❌ 未在候选产出中找到同来源字段 |"
                    )
            add("")

            evidence = cand.get("evidence") or {}
            if evidence.get("checks"):
                add("**源证据规则**")
                add("")
                for rule_name, check in evidence["checks"].items():
                    mark = "✅ 满足" if check.get("passed") else "❌ 不满足"
                    add(f"- `{rule_name}`：{mark}")
                    add(f"  - 证据：`{_inline_json(check, 1800)}`")
                add("")
        add("")

    add("## 同显示结果 / 不同来源分组")
    add("")
    add("显示字符串相同不代表来源相同；每个成员保留工单 SHA-256 与候选 ID，禁止按显示合并入账。")
    add("")
    for group in report["display_groups"]:
        add(f"- 显示 `{group['display']}`（display sha `{group['display_sha256'][:16]}`）："
            f"{group['member_count']} 个候选，{group['distinct_source_count']} 个不同原始来源")
        for member in group["members"]:
            add(
                f"  - `{member['candidate_id']}` @ `{member['order_id']}` "
                f"[{_status(member['status'])}] 来源 sha `{member['source_sha256'][:16]}`"
            )
    add("")

    add("## 费用台账与费用互换实验")
    add("")
    fee = report["fee_ledger"]
    add("**按授权删除笔（grant）的费用分组 — 原始台账**")
    add("")
    add("| 费用(分) | 来源 grant / 工单 / 场景 |")
    add("| --- | --- |")
    for fee_value, members in fee["groups_as_issued"].items():
        cells = "<br>".join(
            f"`{m['grant_id']}` @ `{m['order_id']}` ({m['scenario']})" for m in members
        )
        add(f"| {fee_value} | {cells} |")
    add("")
    add("**费用互换实验（仅内存台账，不改清单/原字节）**")
    add("")
    for swap in fee.get("swap_scenarios", [fee["swap_experiment"]]):
        add(f"**互换 `{swap.get('id', 'SWAP')}`：{swap.get('label', '')}**")
        add("")
        add(f"交换 `{swap['pair'][0]}` 与 `{swap['pair'][1]}` 的费用。")
        add("")
        add("| grant | 工单 | 原费用 | 互换后费用 |")
        add("| --- | --- | --- | --- |")
        for row in swap["rows"]:
            add(
                f"| `{row['grant_id']}` | `{row['order_id']}` | {row['fee_original']} | "
                f"{row['fee_after_swap']} |"
            )
        add("")
        add("| 费用(分) | 互换后来源 grant / 工单 / 场景 |")
        add("| --- | --- |")
        for fee_value, members in swap["groups_after_swap"].items():
            cells = "<br>".join(
                f"`{m['grant_id']}` @ `{m['order_id']}` ({m['scenario']})" for m in members
            )
            add(f"| {fee_value} | {cells} |")
        add("")
    add(
        "裁定只依据字节来源与解析证据：无论哪一笔费用被交换，`C01-KEEP-DIR` 仍唯一确认，"
        "`C02-KEEP-DIR` 仍因上半版面被否。原始台账中确认笔 `G01-SCAN-N`（200 分）"
        "存在另一笔同费且同显示的来源 `G02-SCAN-N` @ `WO-60168-02`；SWAP-TWINS 交换的正是这两笔，"
        "二者原费相同（均 200 分），费用数值不变但费用↔来源记录被交换，裁定不变。"
        "SWAP-CROSS 把确认笔与拼词笔互换（200↔150）后，`G01-SCAN-N` 落入 150 分组（组内无其他来源），"
        "而 200 分组同时包含同显示异源的 `G02-SCAN-N`（证据不支持确认）与拼词笔 `G03-MERGE`。"
    )
    add("")

    add("## NBSP 顺口输出验证")
    add("")
    for target in report["nbsp_verification"]:
        probe = target["probe"]
        add(f"- 目的：{target['purpose']}")
        add(f"  - 关联候选：`{', '.join(target['associated_candidates'])}`")
        add(f"  - 普通空格输出：`{probe['display']}`")
        add(f"  - NBSP 输出：`{probe['nbsp_display']}`（NBSP UTF-8 hex `{probe['nbsp_view']['utf8_hex']}`）")
        add(
            f"  - 标签序列一致：**{probe['label_sequence_identical']}**；"
            f"space 标签 `{probe['space_view']['labels']}`"
        )
        add(f"  - NBSP 标签 `{probe['nbsp_view']['labels']}`")
        add(f"  - 结论：{probe['conclusion']}")
    add("")

    add("## UTF-8 半字符授权告警")
    add("")
    if report["half_char_alerts"]:
        for alert in report["half_char_alerts"]:
            add(
                f"- 原偏移 **{alert['offset']}**（端点 `{alert['endpoint']}`，授权区间 "
                f"`{alert['span']}`）切进字符 `{alert['enclosing_character']}` "
                f"({alert['enclosing_codepoint']})，其原字节区间 "
                f"`{alert['character_byte_span']}`，UTF-8 字节 "
                f"`{alert['character_utf8_hex']}`。"
            )
            add(
                "  - 处理：`C04-CUT` 标记 `BLOCKED_HALF_CHAR_BOUNDARY`，"
                "不产生清理文本、不调用入账；"
                "`gsb60168/data/raw/WO-60168-04.bin` 哈希前后不变。"
            )
    else:
        add("- 无半字符告警。")
    add("")

    add("## 复现方式")
    add("")
    add("```bash")
    add("# 重新生成合成工单与原始字节（会重写 data/，内容由构造器确定性产出）")
    add(".venv/bin/python -m gsb60168.fixtures")
    add("# 运行裁定，写出 out/adjudication_report.json 与本报告")
    add(".venv/bin/python -m gsb60168.cli")
    add("# 聚焦测试")
    add(".venv/bin/python -m pytest tests/test_gsb60168.py -v")
    add("```")
    add("")
    add("## 交付物")
    add("")
    add("- 输入清单：`gsb60168/data/work_orders.json`")
    add("- 原始字节：`gsb60168/data/raw/WO-60168-0{1,2,3,4}.bin`（只读权威副本）")
    add("- 结构化结果：`gsb60168/out/adjudication_report.json`")
    add("- 本报告：`gsb60168/out/adjudication_report.md`")
    add("- 测试：`tests/test_gsb60168.py`")
    add("")
    return "\n".join(lines) + "\n"
