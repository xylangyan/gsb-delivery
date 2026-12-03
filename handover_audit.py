#!/usr/bin/env python3
"""接班录波卷 CRC 核账与完整重放（GSB1109-PERSONAL-59936）。

只对已存原数据核账：不补写任何数据，不修改校验字段。
CRC 计算一律使用工作区冻结的 crccheck.Crc8I4321（CRC-8/I-432-1 = CRC-8/ITU：
width=8, poly=0x07, init=0x00, 不反射, xorout=0x55），不另写 CRC 算法。

三种旧固件手续（同一登记版本必须全程只用同一组）：
  A internal  : 接手读者以前段“完成后的内部原始状态”为初态
                （等价于同一对象连续 process 源片再 process 接手片）。
  B reset_pub : 新对象把前段“已发布的显示校验值 final”交给 reset 作初态。
  C fresh     : 直接起新对象，使用类默认初态 0x00。

日志点只读 value()/final()；crccheck 的这两个读取都不修改内部状态，
因此同一物理段完成后的状态可被两位读者共享，且重复查同一段只算一次（缓存）。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    sys.stdout.reconfigure(encoding="utf-8")
except AttributeError:
    pass

from crccheck.crc import Crc8I4321, ALLCRCCLASSES  # noqa: E402

CRC_CLASS = Crc8I4321
HEX = lambda value: "%02X" % (value & 0xFF)


class Segment:
    """一份物理原数据片（字节完整、只读）。"""

    def __init__(self, segment_id, scroll, data, description):
        self.segment_id = segment_id
        self.scroll = scroll
        self.data = bytes(data)
        self.description = description

    def __len__(self):
        return len(self.data)


class SegmentRun:
    """一段在给定进入状态下的实际重放结果（状态来自冻结类）。"""

    def __init__(self, segment, enter_state, reader):
        self.segment = segment
        self.enter_state = enter_state
        self.reader = reader

    @property
    def raw_end(self):
        return self.reader.value()

    def read(self, field):
        if field == "value":
            return self.reader.value()
        if field == "final":
            return self.reader.final()
        raise ValueError(field)


class SegmentCache:
    """按 (段, 进入内部状态) 缓存段末状态；大卷分块 process，不整卷读入。"""

    def __init__(self, chunk_size=65536):
        self.chunk_size = chunk_size
        self._cache = {}
        self.hits = 0
        self.misses = 0

    def run(self, segment, enter_state):
        key = (segment.segment_id, enter_state)
        if key in self._cache:
            self.hits += 1
            return self._cache[key]
        self.misses += 1
        reader = CRC_CLASS(initvalue=enter_state)
        data = segment.data
        for offset in range(0, len(data), self.chunk_size):
            reader.process(data[offset:offset + self.chunk_size])
        result = SegmentRun(segment, enter_state, reader)
        self._cache[key] = result
        return result


PROCEDURES = {
    "A_internal": {
        "label": "A 内部状态继续（承领前段完成后的原始内部状态）",
        "enter_from": lambda predecessor_run: predecessor_run.reader.value(),
    },
    "B_reset_published": {
        "label": "B 把前段已发布 final 校验值交给 reset",
        "enter_from": lambda predecessor_run: predecessor_run.reader.final(),
    },
    "C_fresh": {
        "label": "C 直接起新对象（类默认初态）",
        "enter_from": lambda predecessor_run: CRC_CLASS.initvalue(),
    },
}


# ---------------------------------------------------------------------------
# 本批清单 / 小账中已存的原数据与签收（唯一证据源，全部来自任务清单）
# ---------------------------------------------------------------------------
SEGMENTS = {
    "J1-SRC": Segment("J1-SRC", "J1", b"\x01", "第一卷源片：字节 01"),
    "J1-HO": Segment("J1-HO", "J1", b"\x00", "第一卷接手片：字节 00"),
    "J2-SRC": Segment("J2-SRC", "J2", b"\x00", "第二短卷源片：全 00"),
    "J2-HO": Segment("J2-HO", "J2", b"\x00", "第二短卷接手片：全 00"),
}

# 源片完成时的已知读数（接班记录保留的发布校验和 + 清单给出的中间值）
SOURCE_READINGS = {
    "J1-SRC": {"value": 0x07, "final": 0x52},
    "J2-SRC": {"value": 0x00, "final": 0x55},
}

# 办接班位置：清单确认的采集链顺序、指定日志字段与已签收回条
POSITIONS = [
    {
        "position_id": "W1",
        "title": "第一卷·01→00 接班点",
        "scroll": "J1",
        "predecessor_id": "J1-SRC",
        "handover_id": "J1-HO",
        "chain_order": ("J1-SRC", "J1-HO"),
        "log_field": "final",
        "receipt": 0x40,
        "receipt_note": "第一卷接手回条 40",
    },
    {
        "position_id": "W2",
        "title": "第二短卷·00→00 接班点",
        "scroll": "J2",
        "predecessor_id": "J2-SRC",
        "handover_id": "J2-HO",
        "chain_order": ("J2-SRC", "J2-HO"),
        "log_field": "final",
        "receipt": 0x55,
        "receipt_note": "第二卷回条 55",
    },
]

# 后到回条：与 W1 第一卷片字节、接法都相同，却报 EC
LATE_RECEIPT = {
    "arrival_id": "L-EC",
    "position_id": "W1",
    "same_as": "W1",
    "claimed": 0xEC,
    "note": "同登记版本后来交来的 EC 回条，片字节与接法同第一卷 W1",
}


def bit_trace(class_obj, data, init_state):
    """按冻结类 CrcBase.process 的同一逐位循环给出完整位级重放，并与库状态对账。"""
    width = class_obj._width
    poly = class_obj._poly
    highbit = 1 << (width - 1)
    mask = (1 << width) - 1
    register = init_state
    steps = []
    for byte_index, byte in enumerate(data):
        register ^= (byte << (width - 8))
        for bit_index in range(8):
            before = register & mask
            if register & highbit:
                register = ((register << 1) ^ poly) & mask
                branch = "x^poly"
            else:
                register = (register << 1) & mask
                branch = "shift"
            steps.append((byte_index, bit_index, byte, before, branch, register))
    return steps, register


def replay_position(cache, position, procedure_id, predecessor_id=None):
    """重放一个接班位置在指定手续下的完整链路，返回结构化结果。"""
    predecessor_id = predecessor_id or position["predecessor_id"]
    predecessor_segment = SEGMENTS[predecessor_id]
    handover_segment = SEGMENTS[position["handover_id"]]

    predecessor_run = cache.run(predecessor_segment, CRC_CLASS.initvalue())
    procedure = PROCEDURES[procedure_id]
    enter_state = procedure["enter_from"](predecessor_run)
    handover_run = cache.run(handover_segment, enter_state)

    return {
        "position": position,
        "procedure_id": procedure_id,
        "predecessor_id": predecessor_id,
        "predecessor_run": predecessor_run,
        "enter_state": enter_state,
        "handover_run": handover_run,
        "readings": {
            "value": handover_run.read("value"),
            "final": handover_run.read("final"),
        },
        "predecessor_readings": {
            "value": predecessor_run.read("value"),
            "final": predecessor_run.read("final"),
        },
    }


def render_chain_replay(cache, position, procedure_id):
    """生成两套（两卷）被采纳手续下的完整重放文本。"""
    result = replay_position(cache, position, procedure_id)
    pred_run = result["predecessor_run"]
    hand_run = result["handover_run"]
    pred_seg = pred_run.segment
    hand_seg = hand_run.segment
    lines = []
    lines.append("  链路 %s：%s（源/前段 %s=%s） -> （接班 %s=%s） @%s" % (
        position["position_id"], position["title"],
        pred_seg.segment_id, pred_seg.data.hex(),
        hand_seg.segment_id, hand_seg.data.hex(),
        PROCEDURES[procedure_id]["label"].split(" ", 1)[0]))
    lines.append("    前段 %s 从类默认初态 %s 起 process(%s)：" % (
        pred_seg.segment_id, HEX(CRC_CLASS.initvalue()), pred_seg.data.hex()))
    lines.append("      段末内部原始状态 value() = %s；发布显示值 final() = %s" % (
        HEX(pred_run.raw_end), HEX(pred_run.read("final"))))
    known = SOURCE_READINGS.get(pred_seg.segment_id)
    if known:
        ok = (pred_run.read("value") == known["value"]
              and pred_run.read("final") == known["final"])
        lines.append("      与清单已知读数 value=%s final=%s 对账：%s" % (
            HEX(known["value"]), HEX(known["final"]), "一致" if ok else "不一致"))
    lines.append("    交接动作：%s => 接手读者进入内部状态 %s" % (
        PROCEDURES[procedure_id]["label"], HEX(result["enter_state"])))
    lines.append("    接手片 %s process(%s) 后：" % (
        hand_seg.segment_id, hand_seg.data.hex()))
    lines.append("      段末内部原始状态 value() = %s" % HEX(hand_run.raw_end))
    lines.append("      日志读数 final() = %s （该点日志字段固定 %s，签收 %s）" % (
        HEX(result["readings"]["final"]), position["log_field"], HEX(position["receipt"])))
    matched = result["readings"][position["log_field"]] == position["receipt"]
    lines.append("      回条对账：重放 %s vs 签收 %s -> %s" % (
        HEX(result["readings"][position["log_field"]]), HEX(position["receipt"]),
        "命中" if matched else "不命中"))

    steps, mirrored_end = bit_trace(CRC_CLASS, hand_seg.data, result["enter_state"])
    library_end = hand_run.raw_end
    lines.append("    位级重放（接手片逐位移位，镜像冻结类循环并与库状态对账）：")
    for byte_index, bit_index, byte, before, branch, after in steps:
        lines.append("      byte[%d]=%s bit%d: reg=%s -> %s -> reg=%s (%s)" % (
            byte_index, HEX(byte), bit_index, HEX(before),
            "(reg<<1)^poly" if branch == "x^poly" else "reg<<1", HEX(after), branch))
    lines.append("      位级镜像段末=%s 与 crccheck 实际 _value=%s 对账：%s" % (
        HEX(mirrored_end), HEX(library_end),
        "一致" if mirrored_end == library_end else "不一致"))

    # 只读不改状态：再读两次，状态必须保持
    before = hand_run.reader._value
    hand_run.read("final")
    hand_run.read("value")
    after = hand_run.reader._value
    lines.append("    只读检查：连续 value()/final() 后内部状态 %s -> %s（%s）" % (
        HEX(before), HEX(after), "未改变" if before == after else "被改变"))
    return "\n".join(lines), result


def scale_and_cache_demo():
    """大卷/重复片区的分块流式 + 段缓存复用演示（不全文扫描猜票）。"""
    cache = SegmentCache(chunk_size=4096)
    big_repeat = (b"\x00" * 200000) + (b"\x01\x02\x03\x04" * 50000)
    big_segment = Segment("BIG-REPEAT", "J-BIG", big_repeat, "含大量重复内容的长原片区")
    run1 = cache.run(big_segment, CRC_CLASS.initvalue())
    run2 = cache.run(big_segment, CRC_CLASS.initvalue())  # 同一候选日志再次查同一段
    expected = CRC_CLASS.calc(big_repeat)
    assert run1.read("final") == expected
    assert run1.raw_end == run2.raw_end
    assert cache.hits == 1 and cache.misses == 1
    # 分块结果与单段 calc 照旧用法一致
    single = CRC_CLASS.calc(b"\x01")
    assert single == 0x52
    return (
        "  长片 %d 字节（200000 个 00 + 50000 组重复块 01020304）分块 process：\n"
        "    分块重放 final=%s，单段 Crc8I4321.calc(同片)=%s，对账一致；\n"
        "    同段同状态第二次查询命中缓存（hits=%d misses=%d），未重复承领/扫描。"
        % (len(big_repeat), HEX(run1.read("final")), HEX(expected), cache.hits, cache.misses)
    )


def main():
    report = []
    out = report.append

    out("=" * 78)
    out("车间录波卷接班 CRC 核账报告  GSB1109-PERSONAL-59936")
    out("证据范围：已转本地的现存原数据片 + 接班记录发布校验和 + 已确认片段顺序")
    out("=" * 78)

    out("\n[1] 冻结 CRC 版本设置（清单指定，工作区 crccheck 实际类）")
    out("  类名: %s（别名 %s）" % (CRC_CLASS.__name__, ",".join(CRC_CLASS._names)))
    out("  width=%d poly=0x%02X init=0x%02X reflect_input=%s reflect_output=%s xor_output=0x%02X"
        % (CRC_CLASS._width, CRC_CLASS._poly, CRC_CLASS._initvalue,
           CRC_CLASS._reflect_input, CRC_CLASS._reflect_output, CRC_CLASS._xor_output))
    out("  标准校验串 123456789 -> check_result=0x%02X（库表值）；residue=0x%02X"
        % (CRC_CLASS._check_result, CRC_CLASS._residue))
    c8_matches = []
    for cls in ALLCRCCLASSES:
        if cls._width == 8 and cls.calc(b"\x01") == 0x52:
            c8_matches.append(cls.__name__)
    out("  全冻结库 113 个 CRC 类中，calc(字节01)==52 的 8 位类唯一为: %s" % ", ".join(c8_matches))

    out("\n[2] 源片发布读数对账（链起点，类默认初态）")
    cache = SegmentCache()
    for seg_id, known in SOURCE_READINGS.items():
        seg = SEGMENTS[seg_id]
        run = cache.run(seg, CRC_CLASS.initvalue())
        ok_value = run.read("value") == known["value"]
        ok_final = run.read("final") == known["final"]
        out("  %s %s: 重放 value=%s final=%s | 清单 value=%s final=%s | %s" % (
            seg_id, seg.data.hex(), HEX(run.read("value")), HEX(run.read("final")),
            HEX(known["value"]), HEX(known["final"]),
            "全部一致" if ok_value and ok_final else "对账失败"))
        assert ok_value and ok_final

    out("\n[3] 每个接班位置 × 三种固件手续 × 两种日志字段的可行值全表")
    out("  （W1/W2 清单指定日志字段均为 final；表中同时列出 value 域以备解释）")
    global_supported = {pid: [] for pid in PROCEDURES}
    for position in POSITIONS:
        out("\n  位置 %s %s（签收 %s=%s，字段 %s）" % (
            position["position_id"], position["title"],
            position["receipt_note"], HEX(position["receipt"]), position["log_field"]))
        out("  %-24s %-18s %-8s %-8s %-8s %-8s %s" % (
            "前段候选", "手续", "进入态", "段末raw", "读value", "读final", "签收对账"))
        for predecessor_id in (position["predecessor_id"],):
            for proc_id in PROCEDURES:
                result = replay_position(cache, position, proc_id, predecessor_id)
                readings = result["readings"]
                hit = "命中 %s" % HEX(position["receipt"]) if readings[position["log_field"]] == position["receipt"] else "不命中"
                out("  %-24s %-18s %-8s %-8s %-8s %-8s %s" % (
                    predecessor_id + "(" + SEGMENTS[predecessor_id].data.hex() + ")",
                    proc_id, HEX(result["enter_state"]), HEX(result["handover_run"].raw_end),
                    HEX(readings["value"]), HEX(readings["final"]), hit))
                if readings[position["log_field"]] == position["receipt"]:
                    global_supported[proc_id].append(position["position_id"])
        # 跨原卷候选（允许但必须符合清单采集链与共享版本）的反证枚举
        cross_id = "J2-SRC" if position["position_id"] == "W1" else "J1-SRC"
        for proc_id in PROCEDURES:
            result = replay_position(cache, position, proc_id, cross_id)
            out("  [跨卷候选 %s] %-8s -> final=%s（符合链? 否：清单链为 %s；仅作反证）" % (
                cross_id, proc_id, HEX(result["readings"]["final"]),
                "→".join(position["chain_order"])))

    out("\n[4] 联合签收约束 -> 唯一支持的登记版本设置")
    out("  同一登记版本的所有换班/读数必须使用同一组手续；日志字段由清单固定为 final。")
    for proc_id, supported_positions in global_supported.items():
        verdict = "全局支持（W1+W2 同时命中）" if set(supported_positions) == {"W1", "W2"} else \
                  ("仅局部命中: %s" % ",".join(supported_positions) if supported_positions else "被联合签收排除")
        out("  %-22s: W1=%s W2=%s -> %s" % (
            PROCEDURES[proc_id]["label"].split(" ", 1)[0],
            HEX(replay_position(cache, POSITIONS[0], proc_id)["readings"]["final"]),
            HEX(replay_position(cache, POSITIONS[1], proc_id)["readings"]["final"]),
            verdict))
    chosen = "A_internal"
    assert set(global_supported[chosen]) == {"W1", "W2"}
    assert not global_supported["B_reset_published"]
    assert global_supported["C_fresh"] == ["W2"]  # C 只在全 0 的 W2 退化命中

    out("\n  >> 判定：现有签收（第一卷 40 + 第二卷 55）唯一共同支持的版本设置为")
    out("     CRC=%s（%s）；手续=%s；指定日志点字段=final。" % (
        CRC_CLASS.__name__, "/".join(CRC_CLASS._names), PROCEDURES[chosen]["label"]))
    out("     关键判别：C 新对象在 W1 得 55≠40；B reset(发布值) 在 W1 得 EC≠40、")
    out("     在 W2 得 F9≠55；唯有 A 沿前段完成后的同一内部状态继续，两卷同时命中。")
    out("     W2 的 00→00 链中前段末态 0x00 恰等于类默认初态，故 W2 单条回条 55")
    out("     本身不能区分 A 与 C（仅缺证明的局部等价）；W1=40 联合证据把版本钉死为 A，")
    out("     按共享版本规则 W2 也必须按 A 解释（重放同样得 55）。")

    out("\n[5] 两套完整重放（被采纳版本 A，两卷各一套，含位级轨迹与只读对账）")
    for position in POSITIONS:
        text, _ = render_chain_replay(cache, position, chosen)
        out(text)
        out("")

    out("[6] 物理段状态共享：同一完成态供两位只读读者")
    shared_pred = cache.run(SEGMENTS["J1-SRC"], CRC_CLASS.initvalue())
    reader_one = CRC_CLASS(initvalue=shared_pred.raw_end)
    reader_one.process(SEGMENTS["J1-HO"].data)
    reader_two = CRC_CLASS(initvalue=shared_pred.raw_end)
    reader_two.process(SEGMENTS["J1-HO"].data)
    out("  物理段 J1-SRC(01) 完成态=%s 经缓存只算一次，派生两位只读读者重放 J1-HO(00)："
        % HEX(shared_pred.raw_end))
    out("  读者甲 final=%s value=%s；读者乙 final=%s value=%s；两边同一状态、同一读数。" % (
        HEX(reader_one.final()), HEX(reader_one.value()),
        HEX(reader_two.final()), HEX(reader_two.value())))
    out("  两位读者各自只读 final/value 均不回写共享段状态（缓存末态保持 %s）。"
        % HEX(shared_pred.raw_end))
    assert reader_one.final() == reader_two.final() == 0x40

    out("\n[7] 后到 EC 回条核账：相斥工位报告")
    late_position = POSITIONS[0]
    late_replay = replay_position(cache, late_position, chosen)
    expected_late = late_replay["readings"]["final"]
    b_replay = replay_position(cache, late_position, "B_reset_published")
    out("  后到回条 %s 报 %s，指向原位置 %s（%s）。" % (
        LATE_RECEIPT["arrival_id"], HEX(LATE_RECEIPT["claimed"]),
        LATE_RECEIPT["position_id"], LATE_RECEIPT["note"]))
    out("  在本批已签收的唯一版本 A+final 下，同字节(01→00)、同接法的确定性重放值 = %s。"
        % HEX(expected_late))
    out("  所报 EC 恰好等于被联合签收排除的手续 B（reset(前段发布 final=52)）的预测值 %s。"
        % HEX(b_replay["readings"]["final"]))
    contradiction = LATE_RECEIPT["claimed"] != expected_late
    out("  分类：%s" % (
        "真正确定的错误读数 / 相斥工位——EC 与本批签收无共同解释，报相关原位置 W1"
        if contradiction else "可解释"))
    out("  处置规则：同一登记版本手续唯一，不得为后到 EC 单独改挂 B 或任何其他固件选项；")
    out("  不补写数据、不改校验字段，仅将 L-EC 登记为 W1 工位的相斥回条待查。")
    assert contradiction and expected_late == 0x40 and LATE_RECEIPT["claimed"] == 0xEC

    out("\n[8] 长卷/重复片区与缓存策略自检")
    out(scale_and_cache_demo())
    out("  短卷已按冻结类实际状态与读数补齐全部证据；未对任何原片做全文扫描猜票。")

    out("\n[9] 结论清单")
    out("  - 支持的 CRC 版本设置（唯一）：Crc8I4321（CRC-8/I-432-1/ITU, poly=07, init=00,")
    out("    无反射, xorout=55）+ 手续 A 内部状态继续 + 日志点读 final。")
    out("  - 每个指定日志点可行值（候选域 -> 采纳值）：")
    out("      J1-SRC 发布点 : final 候选仅 52（=签收/发布）；内部 value=07（清单已知）")
    out("      W1 接手点    : final 候选 {A:40 命中, B:EC, C:55}；value 域 {A:15,B:B9,C:00}；采纳 40")
    out("      J2-SRC 发布点: final=55；value=00")
    out("      W2 接手点    : final 候选 {A:55 命中, C:55 退化命中, B:F9}；value 域 {A:00,C:00,B:AC}；采纳 55")
    out("      L-EC 后到点  : 采纳版本确定性值 40；所报 EC 判为相斥错误读数（报 W1）")
    out("  - 仅缺证明的记录：W2 单条 55 无法区分 A/C（零态退化），由 W1=40 联合证据与")
    out("    共享版本同一手续规则裁决为 A；B 手续在两卷均被否证（W1=EC、W2=F9）。")
    out("  - 相斥工位：W1（第一卷 01→00 接班原位置）的后到 EC 回条，无共同解释，原样上报。")
    out("\n所有锚点断言通过，核账完成。")

    text = "\n".join(report)
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
