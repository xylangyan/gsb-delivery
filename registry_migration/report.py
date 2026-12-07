"""Render the machine-readable and human-readable migration reports.

Outputs written beside the two SQLite indexes:

* ``conflict_originals.json`` -- every conflict key with the original
  registration numbers and the verified file-number sides;
* ``cross_mode_shared.json`` -- correspondence edges between the WHATWG and
  RFC groups and a per-registration grouping-change map;
* ``key_ranges_<mode>.csv`` -- one row per read key with the original-number
  range that composes it;
* ``migration_report.md`` -- the full Chinese migration report.
"""

from __future__ import annotations

import csv
import json
import re
from pathlib import Path
from typing import Any

REPORT_FILENAME = "migration_report.md"
CONFLICTS_FILENAME = "conflict_originals.json"
SHARED_FILENAME = "cross_mode_shared.json"


def format_reg_range(reg_ids: list[str]) -> str:
    """Render the original-number range composing a key.

    Letter ids such as ``A``/``B``/``C`` are joined verbatim; zero-padded
    sequential ids such as ``R-000001`` compress into ``R-000001..R-000003``
    for runs of at least three consecutive numbers.
    """

    if not reg_ids:
        return ""

    def split_numeric(reg_id: str) -> tuple[str, str] | None:
        match = re.fullmatch(r"(.*?)(\d+)", reg_id)
        if match is None:
            return None
        return match.group(1), match.group(2)

    tokens: list[str] = []
    ids = list(reg_ids)
    index = 0
    while index < len(ids):
        current = split_numeric(ids[index])
        run = [ids[index]]
        next_index = index + 1
        if current is not None:
            prefix, digits = current
            width = len(digits)
            number = int(digits)
            while next_index < len(ids):
                following = split_numeric(ids[next_index])
                if following is None:
                    break
                next_prefix, next_digits = following
                expected = number + (next_index - index)
                if (
                    next_prefix == prefix
                    and len(next_digits) == width
                    and int(next_digits) == expected
                ):
                    run.append(ids[next_index])
                    next_index += 1
                else:
                    break
        if len(run) >= 3:
            tokens.append(f"{run[0]}..{run[-1]}")
        else:
            tokens.extend(run)
        index = next_index
    return "、".join(tokens)


def conflict_document(report: dict[str, Any]) -> dict[str, Any]:
    versions: list[dict[str, Any]] = []
    for version in report["versions"]:
        for mode_value, payload in version["modes"].items():
            conflicts = []
            for conflict in payload["conflicts"]:
                conflicts.append(
                    {
                        "key_text": conflict["key_text"],
                        "key_signature": conflict["key_signature"],
                        "distinct_file_nos": conflict["distinct_file_nos"],
                        "sides": conflict["sides"],
                        "conflict_original_reg_ids": conflict["conflict_reg_ids"],
                        "conflict_reg_range": format_reg_range(
                            conflict["conflict_reg_ids"]
                        ),
                    }
                )
            versions.append(
                {
                    "version_id": version["version_id"],
                    "label": version["label"],
                    "mode": mode_value,
                    "conflict_count": len(conflicts),
                    "conflicts": conflicts,
                }
            )
    primary = report.get("primary_conflict")
    return {
        "task_id": report["task_id"],
        "generated_at": report["generated_at"],
        "tool_version": report["tool_version"],
        "yarl_version": report["yarl_version"],
        "rule": (
            "同一读键下多个原登记证实为不同实际文件编号时列为冲突，不自动先占任一文件；"
            "冲突原号完整刊列，另一读法可独立交付已确定的键。"
        ),
        "primary_conflict_original_reg_ids": report.get(
            "primary_conflict_original_reg_ids", []
        ),
        "primary_conflict": primary,
        "versions": versions,
    }


def shared_document(report: dict[str, Any]) -> dict[str, Any]:
    return {
        "task_id": report["task_id"],
        "generated_at": report["generated_at"],
        "note": (
            "两份索引分别按 WHATWG 与 RFC 的 URL 对象实际相等分组；"
            "correspondence_edges 列出两组之间由哪些真正原登记共用相连。"
        ),
        "versions": [
            {
                "version_id": version["version_id"],
                "label": version["label"],
                "correspondence_edges": version["cross_mode_shared"][
                    "correspondence_edges"
                ],
                "reg_mapping": version["cross_mode_shared"]["reg_mapping"],
            }
            for version in report["versions"]
        ],
    }


def write_key_range_csv(outdir: Path, report: dict[str, Any], mode_value: str) -> Path:
    path = outdir / f"key_ranges_{mode_value}.csv"
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "version_id",
                "version_label",
                "mode",
                "key_text",
                "key_signature",
                "status",
                "confirmed_file_no",
                "member_count",
                "reg_id_range",
                "reg_ids",
            ]
        )
        for version in report["versions"]:
            payload = version["modes"][mode_value]
            for group in payload["groups"]:
                writer.writerow(
                    [
                        version["version_id"],
                        version["label"],
                        mode_value,
                        group["key_text"],
                        group["signature"],
                        group["status"],
                        group["file_no"] or "",
                        group["member_count"],
                        format_reg_range(group["member_reg_ids"]),
                        "|".join(group["member_reg_ids"]),
                    ]
                )
    return path


def write_report_artifacts(
    outdir: str | Path, report: dict[str, Any]
) -> dict[str, Path]:
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    conflicts_path = outdir / CONFLICTS_FILENAME
    shared_path = outdir / SHARED_FILENAME
    report_path = outdir / REPORT_FILENAME
    conflicts_path.write_text(
        json.dumps(conflict_document(report), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    shared_path.write_text(
        json.dumps(shared_document(report), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    csv_paths = {
        mode: write_key_range_csv(outdir, report, mode) for mode in ("whatwg", "rfc")
    }
    report_path.write_text(render_report_markdown(report), encoding="utf-8")
    return {
        "report": report_path,
        "conflicts": conflicts_path,
        "shared": shared_path,
        "csv_whatwg": csv_paths["whatwg"],
        "csv_rfc": csv_paths["rfc"],
    }


# ---------------------------------------------------------------------------
# Markdown report
# ---------------------------------------------------------------------------


def _mode_title(mode_value: str) -> str:
    if mode_value == "whatwg":
        return "旧读取端 · yarl WHATWG（`URL(text)`）"
    return "新读取端 · yarl RFC 3986（`URL(text, mode='rfc')`）"


def _render_group_table(version: dict[str, Any], mode_value: str) -> list[str]:
    lines = [
        f"**{_mode_title(mode_value)}**",
        "",
        "| 读键（该端回读印刷形） | 状态 | 确认文件编号 | 成员原号范围 | 成员明细（原号 → 字样 / 文件编号） |",
        "| --- | --- | --- | --- | --- |",
    ]
    groups = version["modes"][mode_value]["groups"]
    if not groups:
        lines.append("| （无登记） | | | | |")
    for group in groups:
        status_label = "刊一项" if group["status"] == "clean" else "冲突挂起"
        file_no = group["file_no"] or "—（多方不同）"
        detail = "<br>".join(
            f"`{member['reg_id']}` → `{member['uri_text']}` / `{member['file_no']}`"
            for member in group["members"]
        )
        lines.append(
            f"| `{group['key_text']}` | {status_label} | `{file_no}` | "
            f"{format_reg_range(group['member_reg_ids'])}（{group['member_count']} 项） | {detail} |"
        )
    lines.append("")
    return lines


def _render_conflict_blocks(version: dict[str, Any], mode_value: str) -> list[str]:
    conflicts = version["modes"][mode_value]["conflicts"]
    if not conflicts:
        return []
    lines = [f"冲突明细（{_mode_title(mode_value)}）：", ""]
    for conflict in conflicts:
        lines.append(
            f"- 读键 `{conflict['key_text']}`：同一键下出现不同实物文件编号 "
            + "、".join(f"`{file_no}`" for file_no in conflict["distinct_file_nos"])
            + "。"
        )
        for side in conflict["sides"]:
            lines.append(
                f"  - 文件 `{side['file_no']}` 的签认原号："
                f"{format_reg_range(side['reg_ids'])}（{', '.join('`' + r + '`' for r in side['reg_ids'])}）"
            )
        lines.append(
            f"  - **冲突原号（整键）**：{format_reg_range(conflict['conflict_reg_ids'])}"
            f"（{', '.join('`' + r + '`' for r in conflict['conflict_reg_ids'])}）；"
            "按规则不先占任一文件，待实物/档案裁断，另一端可独立交付已确定的键。"
        )
    lines.append("")
    return lines


def render_report_markdown(report: dict[str, Any]) -> str:
    archive = report["archive"]
    lines: list[str] = []
    lines.append(f"# 离线文件登记迁移报告（{report['task_id']}）")
    lines.append("")
    lines.append(
        f"- 生成时间（UTC）：`{report['generated_at']}`　工具：`registry_migration` "
        f"v{report['tool_version']}　yarl：`{report['yarl_version']}`"
    )
    lines.append(
        f"- 档案来源：`{archive['source'] or '（由索引库重开）'}`；"
        f"SHA-256：`{archive['sha256'] or '—'}`；"
        f"登记行数：{archive['record_count']}；登记段数：{archive['segment_count']}"
    )
    lines.append(
        "- 读法：旧端用 yarl 默认 WHATWG 读法 `URL(字样)`；新端用 RFC 读法 "
        "`URL(字样, mode='rfc')`。键按各自 URL 对象的实际相等分组，"
        "持久化签名复刻 `URL.__eq__` 的比较分量。"
    )
    lines.append(
        "- 边界：只对提供的本地字样做 URL 解析与相等核对；不使用 `urljoin`、"
        "不做路径上盘探查、不打开 `file:` 指向的文件、不访问网络。"
    )
    lines.append(
        "- 同一性依据：每行自带的、已经实物核过的实际文件编号；"
        "文件名或查询片印刷结果相同不视为同一文件编号。"
    )
    lines.append("")

    for version_index, version in enumerate(report["versions"]):
        lines.append(f"## 版次 {version['version_id']} · {version['label']}")
        if version["note"]:
            lines.append(f"")
            lines.append(f"> 修订说明：{version['note']}")
        lines.append("")
        lines.append(
            f"当前有效登记数：{version['active_count']}；父版次：`{version['parent_version_id'] or '—'}`。"
        )
        lines.append("")
        for mode_value in ("whatwg", "rfc"):
            lines.extend(_render_group_table(version, mode_value))
            lines.extend(_render_conflict_blocks(version, mode_value))

        cross = version["cross_mode_shared"]
        lines.append("**两份组之间共用的真正原登记（跨端对应）**")
        lines.append("")
        if cross["correspondence_edges"]:
            lines.append("| WHATWG 读键 | RFC 读键 | 共用原登记 |")
            lines.append("| --- | --- | --- |")
            for edge in cross["correspondence_edges"]:
                lines.append(
                    f"| `{edge['whatwg_key_text']}` | `{edge['rfc_key_text']}` | "
                    f"{format_reg_range(edge['shared_reg_ids'])}"
                    f"（{', '.join('`' + r + '`' for r in edge['shared_reg_ids'])}） |"
                )
        else:
            lines.append("（无跨端共用成员的键对）")
        lines.append("")
        changed = [item for item in cross["reg_mapping"] if item["grouping_changed"]]
        stable = [item for item in cross["reg_mapping"] if not item["grouping_changed"]]
        lines.append(
            f"分组构成随换端改变的原登记：{len(changed)} 个；"
            f"两端同组的原登记：{len(stable)} 个。"
        )
        for item in cross["reg_mapping"]:
            flag = "合并/拆开变化" if item["grouping_changed"] else "两端同组"
            lines.append(
                f"- `{item['reg_id']}`：WHATWG 键 `{item['whatwg_key_text']}` "
                f"成员 {format_reg_range(item['whatwg_group_members'])}；"
                f"RFC 键 `{item['rfc_key_text']}` 成员 "
                f"{format_reg_range(item['rfc_group_members'])} —— {flag}。"
            )
        lines.append("")

    lines.append("## 小单结论（A / B / C）")
    lines.append("")
    lines.append(
        "小单字样：A=`file:/daily/a`，B=`file:///daily/a`，"
        "C 沿用 B 的字样 `file:///daily/a`；实物编号 A→`DOC-0001`、"
        "B→`DOC-0002`、C→`DOC-0002`（A、B 确认为两个文件，B、C 确认为同一文件）。"
    )
    lines.append("")
    lines.append(
        "- **WHATWG 旧端**：`file:/daily/a` 与 `file:///daily/a` 经 WHATWG 读法都回读为 "
        "`file:///daily/a`，URL 对象相等、同属一读键；键下 A 证实 `DOC-0001`、"
        "B/C 证实 `DOC-0002`，构成冲突，只刊冲突、不先占。冲突原号为 `A、B、C`"
        "（持异见签认：A 对 B/C）。"
    )
    lines.append(
        "- **RFC 新端**：两种字样保持为不同键——A 独立成键 `file:/daily/a`（刊一项，"
        "原号 A）；B/C 同在 `file:///daily/a` 键且同指 `DOC-0002`，只刊一个入口，"
        "成员 B、C 均可逐个回查（C 不另立入口）。"
    )
    lines.append(
        "- **撤掉 A 的签认（版次 v2）**：修订只点名删除 A；WHATWG 冲突键失去异见方，"
        "仅剩 B/C 且同指 `DOC-0002`，于是 WHATWG 也只交 B/C 这一份刊项；"
        "RFC 的 A 键随删除消失，B/C 入口保持不变。v1 旧版仍完整保存在两份索引的 "
        "`versions`/`registrations`/`entries`/`conflicts` 表与 `snapshots/` 冻结库中，"
        "可按当时读法重新打开复查。"
    )
    lines.append("")
    lines.append("## 交付物与复查方式")
    lines.append("")
    lines.append(
        "- 两份原生可重开索引：`deliverables/whatwg_index.sqlite`（WHATWG）、"
        "`deliverables/rfc_index.sqlite`（RFC），SQLite 格式，可用 `sqlite3` 或任意 SQLite 驱动打开。"
    )
    lines.append(
        "- 冲突原号：`deliverables/conflict_originals.json`；"
        "跨组共用原登记：`deliverables/cross_mode_shared.json`。"
    )
    lines.append(
        "- 按原号组成的读键范围：`deliverables/key_ranges_whatwg.csv`、"
        "`deliverables/key_ranges_rfc.csv`。"
    )
    lines.append(
        "- 逐版冻结快照：`deliverables/snapshots/{whatwg,rfc}_v1.sqlite` 与 "
        "`..._v2.sqlite`。"
    )
    lines.append("")
    lines.append("```bash")
    lines.append("# 全量重建：小单档案 + 撤 A 修订一次成型（本报告对应 deliverables）")
    lines.append(".venv/bin/python -m registry_migration build \\")
    lines.append("  --archive data/small_sheet.jsonl \\")
    lines.append("  --revision data/revision_withdraw_a.json \\")
    lines.append("  --outdir deliverables")
    lines.append("")
    lines.append("# 增量撤单流程：先不带修订建 v1 索引，再把单笔撤单追加为 v2；")
    lines.append("# 段缓存使与 A 所在段无关的登记段直接复用，不重跑。")
    lines.append(".venv/bin/python -m registry_migration build \\")
    lines.append("  --archive data/small_sheet.jsonl --outdir deliverables_v1")
    lines.append(".venv/bin/python -m registry_migration apply-revision \\")
    lines.append("  --outdir deliverables_v1 --revision data/revision_withdraw_a.json")
    lines.append("")
    lines.append("# 重开两份索引并按 yarl URL 相等复核全部键与成员")
    lines.append(".venv/bin/python -m registry_migration verify --outdir deliverables")
    lines.append("")
    lines.append("# 查询某键 / 跨端共用 / 重新生成报告")
    lines.append(
        ".venv/bin/python -m registry_migration query-key --outdir deliverables "
        "--mode whatwg --key-text file:///daily/a --version v1"
    )
    lines.append(
        ".venv/bin/python -m registry_migration shared --outdir deliverables --version v1"
    )
    lines.append(".venv/bin/python -m registry_migration report --outdir deliverables")
    lines.append("```")
    lines.append("")
    lines.append("SQL 复查示例：")
    lines.append("")
    lines.append("```sql")
    lines.append("-- WHATWG v1 每个读键的状态与成员原号")
    lines.append("SELECT k.key_text, e.status, e.file_no, e.member_reg_ids_json")
    lines.append("FROM entries e JOIN keys k USING(key_signature)")
    lines.append("WHERE e.version_id = 'v1' ORDER BY k.key_text;")
    lines.append("")
    lines.append("-- 冲突原号")
    lines.append("SELECT version_id, key_text, conflict_reg_ids_json, sides_json")
    lines.append("FROM conflicts ORDER BY version_id, conflict_id;")
    lines.append("```")
    lines.append("")
    return "\n".join(lines)
