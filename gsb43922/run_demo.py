"""GSB1109-PERSONAL-43922 端到端核对脚本。

对“可明确复现的记录”分别跑：
  * 旧读者（packing_rebuild.read_packing_xml，原顺序 + 祖先量纲 + note 就近）；
  * 新版导入口（xmltodict.parse 默认处理 + 按标签归组平表）；
  * 仅凭手中 flat_rows.json（含保存的 src_pos）重组后再交旧读者验收；
  * B5 两种完全不同排法的公共证据与分歧读数，以及最小锚点补充；
  * B2 取消行在朴素裁剪/按名重组下的漂移反例；
  * B3/B4 同名子组跨箱单位混淆反例。

运行：.venv/bin/python gsb43922/run_demo.py
退出码 0 表示全部核对通过；同时把报告写入 gsb43922/report.txt。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import packing_rebuild as pr

REPORT_PATH = pr.FIXTURE_DIR.parent / "report.txt"
B5_A_FILE = "B5_pair_a_item_note_item.xml"
B5_B_FILE = "B5_pair_b_item_item_note.xml"


@dataclass
class Check:
    name: str
    ok: bool
    detail: str


class Report:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.checks: list[Check] = []

    def section(self, title: str) -> None:
        line = "\n" + "=" * 78 + f"\n{title}\n" + "=" * 78
        self.lines.append(line)
        print(line)

    def check(self, name: str, ok: bool, detail: str) -> bool:
        self.checks.append(Check(name, ok, detail))
        mark = "PASS" if ok else "FAIL"
        line = f"[{mark}] {name}\n       {detail}"
        self.lines.append(line)
        print(line)
        return ok

    def text(self, text: str) -> None:
        self.lines.append(text)
        print(text)

    def write(self) -> None:
        header = (
            "GSB1109-PERSONAL-43922 装箱单平表重组核对报告\n"
            f"xmltodict 默认版本: {pr.xmltodict.__file__}\n"
        )
        REPORT_PATH.write_text(header + "\n".join(self.lines) + "\n", encoding="utf-8")


def line_brief(reading: pr.BoxReading) -> list[str]:
    return [
        f"  - {line.line_id} code={line.code} raw={line.raw_qty} "
        f"booked={line.booked_qty} unit={line.unit} status={line.status} "
        f"item_seq={line.item_seq} src_pos={line.src_pos} note_src_pos={line.note_pos}"
        for line in reading.lines
    ]


def main() -> int:
    report = Report()
    checks_data = pr.load_json_artifact("checklists.json")
    flat_rows = json.loads((pr.FIXTURE_DIR / "flat_rows.json").read_text(encoding="utf-8"))

    report.section("0. 输入与两条读路径")
    report.text(
        "旧读者=文档顺序遍历(ET)，note 就近修饰同一父节点前一个 item，"
        "单位取最近祖先 unit；新导入口=xmltodict.parse 默认参数，不调整默认处理。"
    )
    report.check(
        "xmltodict 使用仓库单文件且为默认 parse",
        pr.xmltodict.parse.__module__ == "xmltodict",
        f"xmltodict 来自 {pr.xmltodict.__file__}",
    )
    report.check(
        "平表 artifact 已生成且含 src_pos",
        all(row.get("src_pos") is not None for row in flat_rows),
        f"flat_rows.json 共 {len(flat_rows)} 行，全部带保存的原位置 src_pos",
    )

    report.section("1. B1-B4：原文件旧读者 vs 平表重组旧读者 vs 清单验收")
    all_core_ok = True
    for box_no in ("B1", "B2", "B3", "B4"):
        checklist = checks_data["boxes"][box_no]
        source_file = checklist["source_file"]

        original_readings = pr.read_fixture_boxes(source_file)
        original = next(item for item in original_readings if item.box_no == box_no)

        rebuilt_xml = pr.rebuild_box_xml(flat_rows, box_no)
        rebuilt = pr.read_packing_xml(rebuilt_xml, source_file="rebuilt-from-flat")[0]
        verification = pr.verify_against_checklist(rebuilt, checklist)

        orig_summary = original.summary()
        rebuilt_summary = rebuilt.summary()
        orig_summary.pop("source_file")
        rebuilt_summary.pop("source_file")
        equal_reading = orig_summary == rebuilt_summary

        orig_dict = pr.xmltodict_default_view(pr.load_fixture_xml(source_file))
        orig_box_dict = next(
            box
            for box in pr._as_list(orig_dict["packingList"]["box"])
            if box.get("@boxNo") == box_no
        )
        rebuilt_dict = pr.xmltodict_default_view(rebuilt_xml)["box"]
        dict_roundtrip = orig_box_dict == rebuilt_dict

        report.text(f"\n箱位 {box_no}（{source_file}）旧读者读出：")
        for brief in line_brief(original):
            report.text(brief)
        report.text(f"  有效合计={original.active_total()}，取消={original.cancelled_codes()}")

        ok = verification.ok and equal_reading and dict_roundtrip
        all_core_ok &= ok
        report.check(
            f"{box_no} 重组后通过清单验收",
            verification.ok,
            "；".join(verification.mismatches) if verification.mismatches else "全部字段/逐行/合计一致",
        )
        report.check(
            f"{box_no} 重组旧读者结果与原文件旧读者完全一致",
            equal_reading,
            "summary(不含来源标签) 相等" if equal_reading else "存在实质差异",
        )
        report.check(
            f"{box_no} 重组 XML 经 xmltodict 默认解析与原箱字典一致",
            dict_roundtrip,
            "xmltodict dict 往返相等" if dict_roundtrip else "xmltodict 字典不一致",
        )

        tag_rows = pr.flatten_xmltodict(
            pr.xmltodict_default_view(pr.load_fixture_xml(source_file)),
            source_file,
        )
        missing_pos = [row["node_tag"] + str(row["tag_seq"]) for row in tag_rows if row["src_pos"] is None]
        report.check(
            f"{box_no} 新导入口平表不含跨标签位置（预期丢失）",
            len(missing_pos) == len(tag_rows),
            f"xmltodict 归组平表 {len(tag_rows)} 行均无 src_pos；键按标签名归组，交错位置不可见",
        )

    report.section("2. 可重建性字段评估器（仅凭 flat_rows + checklists）")
    assessment = pr.assess_table(flat_rows, checks_data)
    for box_report in assessment["boxes"]:
        detail = "；".join(
            f"{check['field']}:{'OK' if check['passed'] else 'FAIL'}"
            for check in box_report["checks"]
        )
        report.check(
            f"评估 {box_report['box_no']} 可重组为原读法可验收箱单",
            box_report["ok"],
            detail,
        )
    report.check(
        "评估总览 all_reconstructable=True",
        assessment["all_reconstructable"],
        "B1-B4 的必备真实字段齐全且重组验收通过",
    )

    report.section("3. B2 取消批：裁剪可以省略业务外信息，但 note 不得漂移")
    b2_checklist = checks_data["boxes"]["B2"]
    safe_xml = pr.rebuild_box_xml(flat_rows, "B2")
    safe_reading = pr.read_packing_xml(safe_xml, "safe-ordered")[0]
    safe_verify = pr.verify_against_checklist(safe_reading, b2_checklist)
    report.text("安全做法：先按 src_pos 重建完整有序流（保留 status=cancelled 的 P-200 事件），再做业务裁剪。")
    report.check("B2 有序重建保留取消事件且 note 锚在原位", safe_verify.ok,
                 "；".join(safe_verify.mismatches) or "P-200 cancelled 保留，note src_pos=2 锚在首项之后")

    unsafe_xml = pr.naive_name_sorted_rebuild(flat_rows, "B2", drop_cancelled=True)
    unsafe_reading = pr.read_packing_xml(unsafe_xml, "naive-drop")[0]
    unsafe_verify = pr.verify_against_checklist(unsafe_reading, b2_checklist)
    report.text("\n危险做法：先按选定业务裁剪掉 cancelled 首项，再按标签名排序归组重建：")
    report.text(unsafe_xml)
    report.text("朴素重建旧读者读出：")
    for brief in line_brief(unsafe_reading):
        report.text(brief)
    report.check(
        "B2 朴素裁剪+按名重组必然不通过清单（反例成立）",
        (not unsafe_verify.ok)
        and unsafe_reading.cancelled_codes() == []
        and any("取消记录不一致" in msg for msg in unsafe_verify.mismatches),
        "暴露问题: " + "；".join(unsafe_verify.mismatches),
    )
    drifted_note = unsafe_reading.notes[0] if unsafe_reading.notes else None
    report.check(
        "B2 note 已从取消首项漂移到剩余第二项",
        drifted_note is not None and drifted_note.anchor_item_seq == 1
        and unsafe_reading.lines[0].code == "P-201",
        f"note 锚定 item_seq={drifted_note.anchor_item_seq if drifted_note else None}，"
        f"现存唯一 item={unsafe_reading.lines[0].code if unsafe_reading.lines else None}；"
        "取消看起来从未发生",
    )

    report.section("4. B3/B4：同名 group 标签，不同祖先量纲声明")
    merged_xml = pr.conflate_same_named_groups(flat_rows)
    merged_reading = pr.read_packing_xml(merged_xml, "merged-by-name")[0]
    report.text("按名称合并同名子组后的拼单 XML：")
    report.text(merged_xml)
    report.text("合并读法读出：")
    for brief in line_brief(merged_reading):
        report.text(brief)
    b3_lines_wrong_unit = [
        line for line in merged_reading.lines if line.code in ("U-301", "U-302") and line.unit != "件"
    ]
    report.check(
        "同名子组按名合并导致 B3 旧单位“件”被新单位“盒”覆盖",
        len(b3_lines_wrong_unit) == 2 and merged_reading.unit == "盒",
        f"合并箱 unit={merged_reading.unit}；U-301/U-302 被读成 unit="
        f"{[line.unit for line in merged_reading.lines if line.code in ('U-301','U-302')]}",
    )
    b3_rebuilt = pr.read_packing_xml(pr.rebuild_box_xml(flat_rows, "B3"))[0]
    b4_rebuilt = pr.read_packing_xml(pr.rebuild_box_xml(flat_rows, "B4"))[0]
    report.check(
        "按箱位+祖先链分别重组时 B3=件/B4=盒 各自正确",
        b3_rebuilt.unit == "件" and b4_rebuilt.unit == "盒"
        and pr.verify_against_checklist(b3_rebuilt, checks_data["boxes"]["B3"]).ok
        and pr.verify_against_checklist(b4_rebuilt, checks_data["boxes"]["B4"]).ok,
        f"B3 total={b3_rebuilt.active_total()} 件；B4 total={b4_rebuilt.active_total()} 盒",
    )

    report.section("5. B5：两种完全不同排法满足同一批行与校验，却读出不同验收结果")
    evidence = pr.tag_only_evidence(B5_A_FILE, B5_B_FILE)
    report.check(
        "排法 A/B 的 xmltodict 默认字典完全相同",
        evidence["dict_identical"],
        "item-note-item 与 item-item-note 经默认 xmltodict.parse 得到同一字典",
    )
    report.check(
        "排法 A/B 的按标签归组平表行完全相同（无跨标签位置）",
        evidence["rows_identical"],
        f"公共证据 {len(evidence['rows'])} 行：两条 DUP item + 一条 note，tag_seq 各自编号",
    )
    b5_checklist = checks_data["boxes"]["B5"]
    reading_a = pr.read_fixture_boxes(B5_A_FILE)[0]
    reading_b = pr.read_fixture_boxes(B5_B_FILE)[0]
    shared_stats_a = pr.verify_against_checklist(reading_a, b5_checklist)
    shared_stats_b = pr.verify_against_checklist(reading_b, b5_checklist)
    report.check(
        "两种排法都满足 B5 现有顺序无关校验（计数/编号/原始合计/单位）",
        shared_stats_a.ok and shared_stats_b.ok,
        f"A mismatches={shared_stats_a.mismatches}；B mismatches={shared_stats_b.mismatches}",
    )
    report.text("排法 A（item -> note -> item，note 夹在中间）旧读者读出：")
    for brief in line_brief(reading_a):
        report.text(brief)
    report.text(f"  => A 验收合计 {reading_a.active_total()}（第一项 DUP 10 被改为 8）")
    report.text("排法 B（item -> item -> note，note 在尾部）旧读者读出：")
    for brief in line_brief(reading_b):
        report.text(brief)
    report.text(f"  => B 验收合计 {reading_b.active_total()}（第二项 DUP 5 被改为 8）")
    report.check(
        "A/B 实际读出不同验收结果（13 vs 18；被改的同编号行不同）",
        reading_a.active_total() == 13
        and reading_b.active_total() == 18
        and reading_a.lines[0].booked_qty == 8
        and reading_b.lines[1].booked_qty == 8,
        "A: [8,5]/合计13，note 锚 item_seq=1；B: [10,8]/合计18，note 锚 item_seq=2",
    )

    report.section("6. 现场最小补充：只补 note 的锚点（等价补 src_pos）")
    rows_a_file = [row for row in flat_rows if row["source_file"] == B5_A_FILE]
    item_rows = [row for row in rows_a_file if row["node_tag"] == "item"]
    note_row = next(row for row in rows_a_file if row["node_tag"] == "note")
    anchor1 = pr.arrange_note_with_anchor(item_rows, note_row, anchor_after_tag_seq=1)
    anchor2 = pr.arrange_note_with_anchor(item_rows, note_row, anchor_after_tag_seq=2)
    reading_anchor1 = pr.read_ordered_leaves(anchor1, "B5")
    reading_anchor2 = pr.read_ordered_leaves(anchor2, "B5")
    report.check(
        "只补一个锚点整数 anchor=1（note 跟在 tag_seq=1 的 item 后）即复现排法 A",
        reading_anchor1.active_total() == 13
        and reading_anchor1.lines[0].booked_qty == 8
        and reading_anchor1.lines[1].booked_qty == 5,
        "无需重录编号/数量/文本，唯一新增信息是 note 的相对位置",
    )
    report.check(
        "同一公共行表补 anchor=2（note 落在全部 item 之后）即复现排法 B",
        reading_anchor2.active_total() == 18
        and reading_anchor2.lines[0].booked_qty == 10
        and reading_anchor2.lines[1].booked_qty == 8,
        "锚点取值真正改变旧读者验收：13 vs 18",
    )
    full_pos_a = pr.read_packing_xml(
        pr.rebuild_box_xml(rows_a_file, "B5"), source_file=B5_A_FILE
    )[0]
    rows_b_file = [row for row in flat_rows if row["source_file"] == B5_B_FILE]
    full_pos_b = pr.read_packing_xml(
        pr.rebuild_box_xml(rows_b_file, "B5"), source_file=B5_B_FILE
    )[0]
    summary_a = reading_a.summary()
    summary_b = reading_b.summary()
    check_a = full_pos_a.summary() == summary_a
    check_b = full_pos_b.summary() == summary_b
    report.check(
        "保存的完整 src_pos 使两种真实排法各自唯一重组",
        check_a and check_b,
        "完整原位置字段下重组结果与原文件旧读者读数逐字段一致"
        if check_a and check_b
        else f"A一致={check_a} B一致={check_b}",
    )

    report.section("7. 结论字段清单")
    for field_name, description in pr.DECISIVE_FIELDS.items():
        report.text(f"  - {field_name}: {description}")

    failed = [check for check in report.checks if not check.ok]
    report.section(f"核对汇总：{len(report.checks) - len(failed)}/{len(report.checks)} 通过")
    if failed:
        for check in failed:
            report.text(f"FAILED: {check.name} -- {check.detail}")
    report.write()
    print(f"\n报告已写入 {REPORT_PATH}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
