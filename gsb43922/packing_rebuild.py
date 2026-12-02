"""GSB1109-PERSONAL-43922: XML 装箱单平表重组与原读法验收核对。

本模块不修改 xmltodict 的任何默认行为。它把场景拆成三条可复现的路径：

1. ``read_packing_xml`` —— “旧读者”参考实现：只按 XML 文档顺序遍历，
   note 就近修饰同一父节点内前一个 item，数量单位取最近祖先的 ``unit`` 声明，
   取消标记（``status="cancelled"``）保留在有序事件流中。
2. ``xmltodict_default_view`` / ``flatten_xmltodict`` —— “新版导入口”：
   直接使用 ``xmltodict.parse`` 默认处理，再按标签名归组拍平。同名标签保持
   列表顺序，但 item/note 之间的交错相对位置在字典里被按标签归组而丢失。
3. ``flatten_ordered`` + ``rebuild_box_xml`` —— 入仓平表（带保存的原位置
   ``src_pos`` 与祖先快照）到验收箱单的重组层：按 ``src_pos`` 恢复全兄弟顺序，
   重建出的 XML 再交给旧读者验收。

另含：按名称排序的朴素重组（反例）、同名子组单位混淆（反例）、
只补 note 锚点的最小补充实验、以及可重建性字段评估器。
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import xml.etree.ElementTree as ET

_WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
if str(_WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(_WORKSPACE_ROOT))

import xmltodict  # noqa: E402  # 仓库内的单文件库，保持默认用法

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"

CORRECTION_RE = re.compile(
    r"(?:改为|更正为|改成|调整为|变更为|核定为)\s*([0-9]+(?:\.[0-9]+)?)"
)

DECISIVE_FIELDS: dict[str, str] = {
    "box_no": "箱位/箱号：平表行与校验清单对齐的校验域主键。",
    "src_pos": "同一父节点内“全部元素兄弟”的 1-based 序号：唯一能固定 item/note 交错相对位置的真实字段；xmltodict 默认字典按标签归组，恰好不保存它。",
    "tag_seq": "同一父节点内同标签兄弟序号（即 xmltodict 列表下标+1）：保留两个同编号 item 之间的先后。",
    "node_tag": "节点标签名：区分 item 与 note；同名子组还须靠祖先链区分归属。",
    "path": "从根到本行的定位路径（含同标签序号与属性谓词）：从保存的原位置找回实际原单项目。",
    "ancestors": "祖先元素及属性快照：恢复 box/group 上的量纲声明 unit，避免同名子组跨箱串单位。",
    "attrs.code": "包装物编号：识别两个同编号 item 的身份，位置归属不同行。",
    "attrs.qty": "item 声明数量（原始数字）。",
    "attrs.status": "取消标记：取消事件必须留在有序流中，不能在裁剪时连同 note 锚点一起消失。",
    "text": "note 原文：改数量/取消更正说明的实际文本，相对位置由 src_pos 固定。",
}


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def parse_number(value: Any) -> Any:
    """把 XML 属性里的数字字符串规整为 int/float；非数字原样返回。"""
    if value is None:
        return None
    text = str(value).strip()
    try:
        number = float(text)
        return int(number) if number.is_integer() else number
    except ValueError:
        return text


def numbers_equal(left: Any, right: Any) -> bool:
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return float(left) == float(right)
    return left == right


def load_json_artifact(name: str) -> Any:
    return json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))


def load_fixture_xml(filename: str) -> str:
    return (FIXTURE_DIR / filename).read_text(encoding="utf-8")


def fixture_xml_files() -> list[str]:
    return sorted(path.name for path in FIXTURE_DIR.glob("*.xml"))


# ---------------------------------------------------------------------------
# 旧读者：原顺序 + 祖先量纲声明 + note 就近修饰
# ---------------------------------------------------------------------------

@dataclass
class LineReading:
    line_id: str | None
    code: str | None
    raw_qty: Any
    booked_qty: Any
    unit: str | None
    status: str
    item_seq: int
    src_pos: int
    note_pos: int | None = None
    note_text: str | None = None
    correction: Any = None


@dataclass
class NoteReading:
    src_pos: int
    text: str
    correction: Any
    anchor_item_seq: int | None


@dataclass
class BoxReading:
    box_no: str | None
    tag: str
    attrs: dict[str, str]
    unit: str | None
    lines: list[LineReading] = field(default_factory=list)
    notes: list[NoteReading] = field(default_factory=list)
    source_file: str | None = None

    def cancelled_codes(self) -> list[str]:
        return [line.code for line in self.lines if line.status == "cancelled"]

    def active_total(self) -> Any:
        total = 0
        for line in self.lines:
            if line.status == "active" and isinstance(line.booked_qty, (int, float)):
                total += line.booked_qty
        return parse_number(total)

    def active_line_count(self) -> int:
        return sum(1 for line in self.lines if line.status == "active")

    def summary(self) -> dict[str, Any]:
        return {
            "box_no": self.box_no,
            "unit": self.unit,
            "source_file": self.source_file,
            "lines": [
                {
                    "lineId": line.line_id,
                    "code": line.code,
                    "raw_qty": line.raw_qty,
                    "booked_qty": line.booked_qty,
                    "unit": line.unit,
                    "status": line.status,
                    "item_seq": line.item_seq,
                    "src_pos": line.src_pos,
                    "note_src_pos": line.note_pos,
                    "correction": line.correction,
                }
                for line in self.lines
            ],
            "notes": [
                {
                    "src_pos": note.src_pos,
                    "anchor_item_seq": note.anchor_item_seq,
                    "correction": note.correction,
                    "text": note.text,
                }
                for note in self.notes
            ],
            "cancelled_codes": self.cancelled_codes(),
            "active_line_count": self.active_line_count(),
            "active_booked_total": self.active_total(),
        }


def _ancestor_unit(element: ET.Element, parent_map: dict[ET.Element, ET.Element]):
    current: ET.Element | None = element
    while current is not None:
        unit = current.get("unit")
        if unit is not None:
            return unit, current.tag
        current = parent_map.get(current)
    return None, None


def _read_container(
    container: ET.Element,
    parent_map: dict[ET.Element, ET.Element],
    box_unit: str | None,
    lines: list[LineReading],
    notes: list[NoteReading],
) -> None:
    last_line: LineReading | None = None
    item_seq = 0
    for src_pos, child in enumerate(list(container), start=1):
        if child.tag == "item":
            item_seq += 1
            attrs = dict(child.attrib)
            cancelled = (
                attrs.get("status") == "cancelled"
                or attrs.get("cancel") in ("1", "true", "yes")
            )
            raw_qty = parse_number(attrs.get("qty"))
            unit, _ = _ancestor_unit(child, parent_map)
            line = LineReading(
                line_id=attrs.get("lineId"),
                code=attrs.get("code"),
                raw_qty=raw_qty,
                booked_qty=raw_qty,
                unit=unit or box_unit,
                status="cancelled" if cancelled else "active",
                item_seq=item_seq,
                src_pos=src_pos,
            )
            lines.append(line)
            last_line = line
        elif child.tag == "note":
            text = "".join(child.itertext()).strip()
            match = CORRECTION_RE.search(text)
            correction = parse_number(match.group(1)) if match else None
            notes.append(
                NoteReading(
                    src_pos=src_pos,
                    text=text,
                    correction=correction,
                    anchor_item_seq=last_line.item_seq if last_line is not None else None,
                )
            )
            if last_line is not None:
                # 位置锚定始终成立：note 就在前一个 item 之后；
                # 只有文本里带明确改量动词时才改写数量。
                last_line.note_pos = src_pos
                last_line.note_text = text
                if correction is not None:
                    last_line.correction = correction
                    last_line.booked_qty = correction


def read_packing_xml(xml_text: str, source_file: str | None = None) -> list[BoxReading]:
    """用旧读法读取一段 XML（整文档或单个 box 片段均可）。"""
    root = ET.fromstring(xml_text)
    parent_map = {
        child: parent for parent in root.iter() for child in list(parent)
    }
    box_elements = [root] if root.tag == "box" else list(root.iter("box"))
    readings: list[BoxReading] = []
    for box in box_elements:
        box_unit, _ = _ancestor_unit(box, parent_map)
        reading = BoxReading(
            box_no=box.get("boxNo"),
            tag=box.tag,
            attrs=dict(box.attrib),
            unit=box_unit,
            source_file=source_file,
        )
        containers = [box] + [group for group in box.iter("group")]
        for container in containers:
            _read_container(
                container, parent_map, box_unit, reading.lines, reading.notes
            )
        readings.append(reading)
    return readings


def read_fixture_boxes(filename: str) -> list[BoxReading]:
    return read_packing_xml(load_fixture_xml(filename), source_file=filename)


# ---------------------------------------------------------------------------
# 校验清单核对
# ---------------------------------------------------------------------------

@dataclass
class VerifyResult:
    box_no: str | None
    ok: bool
    mismatches: list[str]
    reading: BoxReading


def verify_against_checklist(
    reading: BoxReading, checklist: dict[str, Any]
) -> VerifyResult:
    mismatches: list[str] = []

    expected_unit = checklist.get("unit")
    if expected_unit is not None and reading.unit != expected_unit:
        mismatches.append(
            f"量纲声明不一致: 旧读者读到 unit={reading.unit!r}, 清单要求 {expected_unit!r}"
        )

    expected_counts = checklist.get("element_counts")
    if expected_counts:
        actual_counts = {
            "item": len(reading.lines),
            "note": len(reading.notes),
        }
        for tag, expected_count in expected_counts.items():
            if actual_counts.get(tag, 0) != expected_count:
                mismatches.append(
                    f"元素计数 {tag}: 实际 {actual_counts.get(tag, 0)}, 清单 {expected_count}"
                )

    expected_codes = checklist.get("codes_in_tag_order")
    if expected_codes is not None:
        actual_codes = [line.code for line in reading.lines]
        if actual_codes != expected_codes:
            mismatches.append(
                f"编号顺序不一致: 实际 {actual_codes}, 清单 {expected_codes}"
            )

    expected_raw_sum = checklist.get("raw_qty_sum")
    if expected_raw_sum is not None:
        raw_sum = sum(
            line.raw_qty for line in reading.lines if isinstance(line.raw_qty, (int, float))
        )
        if not numbers_equal(parse_number(raw_sum), expected_raw_sum):
            mismatches.append(
                f"原始数量合计不一致: 实际 {parse_number(raw_sum)}, 清单 {expected_raw_sum}"
            )

    expected_cancelled = checklist.get("cancelled_codes")
    if expected_cancelled is not None and reading.cancelled_codes() != expected_cancelled:
        mismatches.append(
            f"取消记录不一致: 实际 {reading.cancelled_codes()}, 清单 {expected_cancelled}"
        )

    acceptance = checklist.get("expected_acceptance")
    if acceptance:
        expected_lines = acceptance.get("booked_lines", [])
        if len(expected_lines) != len(reading.lines):
            mismatches.append(
                f"验收行数不一致: 实际 {len(reading.lines)}, 清单 {len(expected_lines)}"
            )
        for index, (expected_line, actual_line) in enumerate(
            zip(expected_lines, reading.lines), start=1
        ):
            label = f"第{index}行({expected_line.get('code')})"
            for key, attr in (
                ("code", "code"),
                ("unit", "unit"),
                ("status", "status"),
                ("lineId", "line_id"),
            ):
                if key in expected_line and expected_line[key] != getattr(actual_line, attr):
                    mismatches.append(
                        f"{label} 字段 {key}: 实际 {getattr(actual_line, attr)!r}, "
                        f"清单 {expected_line[key]!r}"
                    )
            for key, attr in (("raw_qty", "raw_qty"), ("booked_qty", "booked_qty")):
                if key in expected_line and not numbers_equal(
                    expected_line[key], getattr(actual_line, attr)
                ):
                    mismatches.append(
                        f"{label} {key}: 实际 {getattr(actual_line, attr)!r}, "
                        f"清单 {expected_line[key]!r}"
                    )
            if "note_src_pos" in expected_line:
                expected_pos = expected_line["note_src_pos"]
                actual_pos = actual_line.note_pos
                if (expected_pos or None) != (actual_pos or None):
                    mismatches.append(
                        f"{label} note 锚点位置: 实际 note_src_pos={actual_pos}, "
                        f"清单 {expected_pos}"
                    )
        expected_total = acceptance.get("active_booked_total")
        if expected_total is not None and not numbers_equal(
            expected_total, reading.active_total()
        ):
            mismatches.append(
                f"有效入账合计不一致: 实际 {reading.active_total()}, 清单 {expected_total}"
            )
        expected_active_count = acceptance.get("active_line_count")
        if (
            expected_active_count is not None
            and reading.active_line_count() != expected_active_count
        ):
            mismatches.append(
                f"有效行数不一致: 实际 {reading.active_line_count()}, "
                f"清单 {expected_active_count}"
            )

    return VerifyResult(reading.box_no, not mismatches, mismatches, reading)


# ---------------------------------------------------------------------------
# 新版导入口：xmltodict 默认解析 + 按标签归组的平表
# ---------------------------------------------------------------------------

def xmltodict_default_view(xml_text: str) -> dict[str, Any]:
    """普通 XML 转字典：刻意使用 xmltodict 默认处理，不调整任何默认项。"""
    return xmltodict.parse(xml_text)


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def flatten_xmltodict(doc: dict[str, Any], source_file: str = "") -> list[dict[str, Any]]:
    """把 xmltodict 字典拍平成“新导入口”平表。

    行按标签名归组（item 列表、note 各自成列），只保留同标签内的 tag_seq；
    跨标签的交错位置（note 夹在两个 item 之间）在这一层不可恢复。
    """
    root_key = next(iter(doc))
    root = doc[root_key]
    rows: list[dict[str, Any]] = []
    for box in _as_list(root.get("box")):
        box_no = box.get("@boxNo")
        for group in _as_list(box.get("group")):
            for tag in ("item", "note"):
                entries = _as_list(group.get(tag))
                for tag_seq, entry in enumerate(entries, start=1):
                    if isinstance(entry, dict):
                        attrs = {
                            key[1:]: value
                            for key, value in entry.items()
                            if key.startswith("@")
                        }
                        text = entry.get("#text")
                    else:
                        attrs = {}
                        text = entry
                    rows.append(
                        {
                            "source_file": source_file,
                            "box_no": box_no,
                            "node_tag": tag,
                            "tag_seq": tag_seq,
                            "src_pos": None,
                            "attrs": attrs,
                            "text": text,
                        }
                    )
    return rows


def tag_only_evidence(filename_a: str, filename_b: str) -> dict[str, Any]:
    """构造 B5 两种排法“现有行 + xmltodict 条目”的公共证据。"""
    xml_a = load_fixture_xml(filename_a)
    xml_b = load_fixture_xml(filename_b)
    dict_a = xmltodict_default_view(xml_a)
    dict_b = xmltodict_default_view(xml_b)
    # 公共证据里两行表同属箱位 B5，来源文件名是排法分歧本身，不作为行内容差异。
    rows_a = flatten_xmltodict(dict_a, "B5-common-evidence")
    rows_b = flatten_xmltodict(dict_b, "B5-common-evidence")
    return {
        "dict_identical": dict_a == dict_b,
        "rows_identical": rows_a == rows_b,
        "dict_a": dict_a,
        "dict_b": dict_b,
        "rows": rows_a,
    }


# ---------------------------------------------------------------------------
# 入仓平表（带保存的原位置）与有序重组
# ---------------------------------------------------------------------------

def _element_snapshot(element: ET.Element) -> dict[str, Any]:
    return {"tag": element.tag, "attrs": dict(element.attrib)}


def _path_predicate(attrs: dict[str, str]) -> str:
    for key in ("boxNo", "name", "code", "lineId"):
        if key in attrs:
            return f"[@{key}='{attrs[key]}']"
    if attrs:
        key, value = next(iter(attrs.items()))
        return f"[@{key}='{value}']"
    return ""


def _xpath(ancestors: list[dict[str, Any]], tag: str, tag_seq: int) -> str:
    parts = [""]
    for snapshot in ancestors:
        parts.append(snapshot["tag"] + _path_predicate(snapshot["attrs"]))
    parts.append(f"{tag}[{tag_seq}]")
    return "/".join(parts)


def flatten_ordered(xml_text: str, source_file: str = "") -> list[dict[str, Any]]:
    """模拟入仓时的平表化：对 item/note 逐行记录保存的原位置。

    与 xmltodict 字典视图不同，这里用顺序遍历记录每个叶子在“同一父节点全部
    元素兄弟”中的 ``src_pos``、同标签序号 ``tag_seq``、定位路径与祖先属性快照。
    """
    root = ET.fromstring(xml_text)
    rows: list[dict[str, Any]] = []
    same_tag_counters: dict[int, dict[str, int]] = {}

    def walk(element: ET.Element, ancestors: list[dict[str, Any]]) -> None:
        # ancestors 是 element 的全部祖先快照（根节点调用时为空）。
        counters = same_tag_counters.setdefault(id(element), {})
        for src_pos, child in enumerate(list(element), start=1):
            child_snapshot = _element_snapshot(child)
            if child.tag in ("item", "note"):
                tag_seq = counters.get(child.tag, 0) + 1
                counters[child.tag] = tag_seq
                chain = ancestors + [_element_snapshot(element)]
                box_snapshot = next(
                    (snapshot for snapshot in reversed(chain) if snapshot["tag"] == "box"),
                    None,
                )
                rows.append(
                    {
                        "source_file": source_file,
                        "box_no": box_snapshot["attrs"].get("boxNo") if box_snapshot else None,
                        "node_tag": child.tag,
                        "src_pos": src_pos,
                        "tag_seq": tag_seq,
                        "attrs": dict(child.attrib),
                        "text": (
                            "".join(child.itertext()).strip() or None
                            if child.tag == "note"
                            else None
                        ),
                        "path": _xpath(chain, child.tag, tag_seq),
                        "ancestors": chain,
                    }
                )
            walk(child, ancestors + [_element_snapshot(element)])

    walk(root, [])
    return rows


def _coerce_attrs(attrs: dict[str, Any]) -> dict[str, str]:
    return {str(key): str(value) for key, value in (attrs or {}).items()}


def rebuild_box_xml(rows: list[dict[str, Any]], box_no: str) -> str:
    """只凭平表行与保存的 src_pos 重组单个箱位的 ``<box>`` XML 片段。"""
    box_rows = [row for row in rows if row.get("box_no") == box_no]
    if not box_rows:
        raise KeyError(f"平表中找不到箱位 {box_no!r} 的行")
    chain = box_rows[0]["ancestors"]
    box_index = next(
        index for index, snapshot in enumerate(chain) if snapshot["tag"] == "box"
    )
    box_snapshot = chain[box_index]
    box_element = ET.Element(box_snapshot["tag"], _coerce_attrs(box_snapshot["attrs"]))
    parent = box_element
    for snapshot in chain[box_index + 1 :]:
        parent = ET.SubElement(
            parent, snapshot["tag"], _coerce_attrs(snapshot["attrs"])
        )
    for row in sorted(box_rows, key=lambda item: (item["src_pos"], item["tag_seq"])):
        leaf = ET.SubElement(
            parent, row["node_tag"], _coerce_attrs(row.get("attrs"))
        )
        if row.get("text"):
            leaf.text = row["text"]
    return ET.tostring(box_element, encoding="unicode")


def rebuild_all_boxes(rows: list[dict[str, Any]]) -> dict[str, str]:
    box_numbers = []
    for row in rows:
        if row.get("box_no") and row["box_no"] not in box_numbers:
            box_numbers.append(row["box_no"])
    return {box_no: rebuild_box_xml(rows, box_no) for box_no in box_numbers}


# ---------------------------------------------------------------------------
# 反例：按名称排序/按标签归组的朴素重组，以及跨同名子组的单位混淆
# ---------------------------------------------------------------------------

def naive_name_sorted_rebuild(
    rows: list[dict[str, Any]],
    box_no: str,
    drop_cancelled: bool = False,
) -> str:
    """模拟另一读端：忽略 src_pos，按标签名排序后把同类行归组输出。

    ``drop_cancelled=True`` 对应“业务输出只保留选定业务（有效 item）”的裁剪；
    若在重组前裁剪，取消的首项消失，note 会漂到剩余第二项之后。
    """
    selected = [row for row in rows if row.get("box_no") == box_no]
    if drop_cancelled:
        selected = [
            row
            for row in selected
            if not (
                row["node_tag"] == "item"
                and row["attrs"].get("status") == "cancelled"
            )
        ]
    if not selected:
        raise KeyError(f"箱位 {box_no!r} 裁剪后无行")
    chain = selected[0]["ancestors"]
    box_snapshot = next(snapshot for snapshot in chain if snapshot["tag"] == "box")
    box_element = ET.Element(box_snapshot["tag"], _coerce_attrs(box_snapshot["attrs"]))
    group_snapshot = next(
        (snapshot for snapshot in chain if snapshot["tag"] == "group"),
        {"tag": "group", "attrs": {}},
    )
    group_element = ET.SubElement(
        box_element, "group", _coerce_attrs(group_snapshot["attrs"])
    )
    for tag in sorted({row["node_tag"] for row in selected}):
        tag_rows = sorted(
            (row for row in selected if row["node_tag"] == tag),
            key=lambda row: row["tag_seq"],
        )
        for row in tag_rows:
            leaf = ET.SubElement(
                group_element, tag, _coerce_attrs(row.get("attrs"))
            )
            if row.get("text"):
                leaf.text = row["text"]
    return ET.tostring(box_element, encoding="unicode")


def conflate_same_named_groups(rows: list[dict[str, Any]]) -> str:
    """拼单反例：只按子组标签名/名称合并 B3、B4 的同名 group。

    合并成一个箱位后只保留最后见到的祖先单位（B4 的“盒”），B3 的旧祖先
    声明“件”丢失，旧读者沿祖先链解析量纲时会把 B3 的数量按新单位读入。
    """
    merged = ET.Element("packingList", {"version": "merged-by-name"})
    last_unit = None
    item_rows = [
        row
        for row in sorted(rows, key=lambda item: (item["box_no"] or "", item["tag_seq"]))
        if row["node_tag"] == "item" and row["box_no"] in ("B3", "B4")
    ]
    for row in item_rows:
        box_snapshot = next(
            snapshot
            for snapshot in reversed(row["ancestors"])
            if snapshot["tag"] == "box"
        )
        last_unit = box_snapshot["attrs"].get("unit", last_unit)
    merged_box = ET.SubElement(merged, "box", {"boxNo": "MERGED-B3B4", "unit": last_unit or ""})
    merged_group = ET.SubElement(merged_box, "group", {"name": "包装物"})
    for row in item_rows:
        ET.SubElement(merged_group, "item", _coerce_attrs(row["attrs"]))
    return ET.tostring(merged, encoding="unicode")


# ---------------------------------------------------------------------------
# 最小补充实验：只给夹注 note 一个锚点
# ---------------------------------------------------------------------------

def arrange_note_with_anchor(
    item_rows: list[dict[str, Any]],
    note_row: dict[str, Any],
    anchor_after_tag_seq: int,
) -> list[dict[str, Any]]:
    """把 note 插到 tag_seq == anchor_after_tag_seq 的 item 之后。

    anchor_after_tag_seq=0 表示放在第一个 item 之前；等于 item 总数表示放在
    所有 item 之后。item 之间的相对顺序本就由 tag_seq（xmltodict 列表序）保存，
    所以唯一需要现场补的验收相关信息就是 note 的这个锚点（等价于补 src_pos）。
    """
    ordered: list[dict[str, Any]] = []
    position = 0
    for item in sorted(item_rows, key=lambda row: row["tag_seq"]):
        position += 1
        ordered.append({**item, "src_pos": position})
        if item["tag_seq"] == anchor_after_tag_seq:
            position += 1
            ordered.append({**note_row, "src_pos": position})
    if anchor_after_tag_seq >= len(item_rows):
        position += 1
        ordered.append({**note_row, "src_pos": position})
    return ordered


def read_ordered_leaves(ordered_rows: list[dict[str, Any]], box_no: str) -> BoxReading:
    xml_text = rebuild_box_xml(ordered_rows, box_no)
    return read_packing_xml(xml_text, source_file="anchor-experiment")[0]


# ---------------------------------------------------------------------------
# 可重建性评估：从真实字段判断能否组成原读法可验收的箱单
# ---------------------------------------------------------------------------

def assess_box(
    rows: list[dict[str, Any]], checklist: dict[str, Any]
) -> dict[str, Any]:
    box_no = checklist["boxNo"]
    box_rows = [row for row in rows if row.get("box_no") == box_no]
    findings: dict[str, Any] = {"box_no": box_no, "checks": [], "ok": True}

    def record(name: str, passed: bool, detail: str) -> None:
        findings["checks"].append({"field": name, "passed": passed, "detail": detail})
        if not passed:
            findings["ok"] = False

    required = ["box_no", "node_tag", "src_pos", "tag_seq", "attrs", "ancestors"]
    missing = [
        field
        for field in required
        if any(row.get(field) is None for row in box_rows)
        or not box_rows
    ]
    record(
        "required_fields",
        not missing,
        f"必备字段齐全: {required}" if not missing else f"缺少/为空字段: {missing}",
    )

    parent_groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for row in box_rows:
        parent_key = tuple(
            (snapshot["tag"], json.dumps(snapshot["attrs"], sort_keys=True, ensure_ascii=False))
            for snapshot in row.get("ancestors", [])
        )
        parent_groups.setdefault(parent_key, []).append(row)

    position_ok = True
    position_detail = []
    for parent_key, siblings in parent_groups.items():
        positions = [row["src_pos"] for row in siblings]
        if any(position is None for position in positions):
            position_ok = False
            position_detail.append(
                f"父节点{parent_key[-1][0] if parent_key else '?'}: src_pos 缺失，无法恢复交错顺序"
            )
            continue
        unique = len(set(positions)) == len(positions)
        contiguous = sorted(positions) == list(range(1, len(positions) + 1))
        if not (unique and contiguous):
            position_ok = False
        position_detail.append(
            f"父节点{parent_key[-1][0] if parent_key else '?'}: src_pos={sorted(positions)}"
        )
    record(
        "src_pos_order",
        position_ok,
        "; ".join(position_detail)
        if position_detail
        else "无行可检查",
    )

    expected_unit = checklist.get("unit")
    unit_present = False
    for row in box_rows:
        for snapshot in row.get("ancestors", []):
            if snapshot["attrs"].get("unit") == expected_unit:
                unit_present = True
    record(
        "ancestor_unit_declaration",
        unit_present,
        f"祖先快照中存在 unit={expected_unit!r}"
        if unit_present
        else f"祖先快照找不到清单单位 {expected_unit!r}（同名子组串单位风险）",
    )

    item_rows = sorted(
        (row for row in box_rows if row["node_tag"] == "item"),
        key=lambda row: row["tag_seq"],
    )
    codes = [row["attrs"].get("code") for row in item_rows]
    record(
        "codes_tag_order",
        codes == checklist.get("codes_in_tag_order"),
        f"同标签顺序编号 {codes} vs 清单 {checklist.get('codes_in_tag_order')}",
    )

    raw_sum = sum(
        parse_number(row["attrs"].get("qty")) or 0
        for row in item_rows
        if isinstance(parse_number(row["attrs"].get("qty")), (int, float))
    )
    record(
        "raw_qty_sum",
        numbers_equal(parse_number(raw_sum), checklist.get("raw_qty_sum")),
        f"原始数量合计 {parse_number(raw_sum)} vs 清单 {checklist.get('raw_qty_sum')}",
    )

    if findings["ok"]:
        rebuilt_xml = rebuild_box_xml(rows, box_no)
        rebuilt_reading = read_packing_xml(rebuilt_xml, source_file="rebuilt")[0]
        verification = verify_against_checklist(rebuilt_reading, checklist)
        record(
            "old_reader_acceptance",
            verification.ok,
            "重组 XML 经旧读者验收与清单一致"
            if verification.ok
            else "旧读者验收失败: " + "；".join(verification.mismatches),
        )
        findings["rebuilt_reading"] = rebuilt_reading.summary()
    return findings


def assess_table(
    rows: list[dict[str, Any]], checklists: dict[str, Any]
) -> dict[str, Any]:
    box_reports = []
    for box_no, checklist in checklists["boxes"].items():
        if checklist.get("order_independent_only"):
            continue
        box_reports.append(assess_box(rows, checklist))
    return {
        "decisive_fields": DECISIVE_FIELDS,
        "boxes": box_reports,
        "all_reconstructable": all(report["ok"] for report in box_reports),
    }
