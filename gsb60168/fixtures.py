"""Author the synthetic work-order dataset for GSB1109-PERSONAL-60168.

The narrative of the task is instantiated as four work orders:

* ``WO-60168-01`` / ``WO-60168-02`` are the two twin scenarios.  Each slip
  carries a scan number whose id contains an ``N`` (``SCAN-N7-4412``), two
  standalone ``N`` tokens in the synthetic address label
  (``N MAIN ST & MAIN N ST UNIT 5B``) and the homographic street name
  ``MAIN`` once before and once after the intersection.  In ``01`` the
  intersection line sits in the lower half of the slip; in ``02`` the same
  address line sits in the upper half with a long footer below it.
* ``WO-60168-03`` is the merge case: deleting the authorized hyphen range
  joins the two retained byte segments ``OAK`` and ``LAND`` into the new
  word ``OAKLAND``; both original segments are kept as separate sources.
* ``WO-60168-04`` is the UTF-8 half-character guard: an authorized byte
  range cuts the first byte of the three-byte CJK character ``加``.

Running ``python -m gsb60168.fixtures`` (re)writes
``gsb60168/data/work_orders.json`` and ``gsb60168/data/raw/*.bin``.  The
adjudicator only reads those frozen artifacts; it never mutates raw bytes.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
DATA_DIR = PACKAGE_DIR / "data"
RAW_DIR = DATA_DIR / "raw"
MANIFEST_PATH = DATA_DIR / "work_orders.json"

TWIN_ADDRESS_LINE = "N MAIN ST & MAIN N ST UNIT 5B"
SCAN_LINE = "SCAN-N7-4412"


class Slip:
    """Assemble a multi-line UTF-8 slip and resolve byte-offset spans."""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def add(self, line: str) -> "Slip":
        self.lines.append(line)
        return self

    @property
    def text(self) -> str:
        return "\n".join(self.lines) + "\n"

    @property
    def raw_bytes(self) -> bytes:
        return self.text.encode("utf-8")

    def line_byte_start(self, line_index: int) -> int:
        return sum(len((line + "\n").encode("utf-8")) for line in self.lines[:line_index])

    def span_in_line(
        self, line_index: int, needle: str, occurrence: int = 0
    ) -> list[int]:
        """Return ``[start, end)`` UTF-8 byte offsets of ``needle`` in a line."""
        line = self.lines[line_index]
        position = -1
        for _ in range(occurrence + 1):
            position = line.index(needle, position + 1)
        start = self.line_byte_start(line_index) + len(line[:position].encode("utf-8"))
        end = start + len(needle.encode("utf-8"))
        return [start, end]

    def span_of_char_in_line(self, line_index: int, char_position: int) -> list[int]:
        line = self.lines[line_index]
        start = self.line_byte_start(line_index) + len(
            line[:char_position].encode("utf-8")
        )
        end = start + len(line[char_position].encode("utf-8"))
        return [start, end]

    def span_within_needle(
        self,
        line_index: int,
        needle: str,
        char_offset_in_needle: int,
        occurrence: int = 0,
    ) -> list[int]:
        """Byte span of one character inside the ``occurrence`` match of ``needle``."""
        line = self.lines[line_index]
        position = -1
        for _ in range(occurrence + 1):
            position = line.index(needle, position + 1)
        char_position = position + char_offset_in_needle
        return self.span_of_char_in_line(line_index, char_position)

    def byte_span(self, needle: bytes, occurrence: int = 0) -> list[int]:
        raw = self.raw_bytes
        position = -1
        for _ in range(occurrence + 1):
            position = raw.index(needle, position + 1)
        return [position, position + len(needle)]

    def sha256(self) -> str:
        return hashlib.sha256(self.raw_bytes).hexdigest()


def _twin_order(
    order_id: str,
    title: str,
    scenario: str,
    fee: int,
    layout: str,
) -> dict:
    """Build one twin N / homographic-MAIN work order."""
    slip = Slip()
    if layout == "lower":
        # Benign header lines above the scan line; the scan line directly
        # precedes the address line so the CRF keeps the pre-directional N.
        slip.add("GSB1109 SCAN SHEET 60168")
        slip.add("BATCH 116 DATE 2026-12-08")
        slip.add("OPERATOR GUO CHECKED FORM")
        scan_line_index = 3
        address_line_index = 4
        slip.add(SCAN_LINE)
        slip.add(TWIN_ADDRESS_LINE)
    else:
        # Address immediately under the scan line, with a long footer that
        # pushes the intersection line into the upper half of the slip.
        scan_line_index = 0
        address_line_index = 1
        slip.add(SCAN_LINE)
        slip.add(TWIN_ADDRESS_LINE)
        slip.add("GSB1109 SCAN SHEET 60168")
        slip.add("BATCH 116 DATE 2026-12-08")
        slip.add("OPERATOR GUO CHECKED FORM")
        slip.add("RECEIVED 2026-12-08 STAMP 60168")
        slip.add("KEEP THIS SLIP FOR RECORDS")

    scan_n = slip.span_in_line(scan_line_index, "N", occurrence=1)
    n1 = slip.span_of_char_in_line(address_line_index, 0)
    main_first = slip.span_in_line(address_line_index, "MAIN", occurrence=0)
    st_first = slip.span_in_line(address_line_index, "ST", occurrence=0)
    amp = slip.span_in_line(address_line_index, "&")
    main_second = slip.span_in_line(address_line_index, "MAIN", occurrence=1)
    n2 = slip.span_within_needle(
        address_line_index, "MAIN N ST", char_offset_in_needle=5
    )
    st_second = slip.span_in_line(address_line_index, "ST", occurrence=1)
    unit = slip.span_in_line(address_line_index, "UNIT")
    five_b = slip.span_in_line(address_line_index, "5B")

    prefix = order_id[-2:]
    grants = [
        {
            "grant_id": f"G{prefix}-SCAN-N",
            "span": scan_n,
            "fee": fee,
            "purpose": "删除扫描号 SCAN-N7-4412 中连字符后的独立 N（扫描号自带的 N）",
            "primary": True,
        },
        {
            "grant_id": f"G{prefix}-DIRN",
            "span": n1,
            "fee": 40,
            "purpose": "候选分歧区间：地址行首的 N，既可能是第一条街的方向词，也可能按普通校对单删除",
            "primary": False,
        },
    ]

    claims = [
        {
            "claim_id": f"D{prefix}-PRE-N",
            "role": "direction",
            "expected_label": "StreetNamePreDirectional",
            "semantic_label": "StreetNamePreDirectional",
            "value": "N",
            "source_spans": [n1],
            "note": "经人确认：第一条街的方向词 N 必须来自地址行首原区间",
        },
        {
            "claim_id": f"D{prefix}-FIRST-MAIN",
            "role": "first_street",
            "expected_label": "StreetName",
            "semantic_label": "StreetName",
            "value": "MAIN",
            "source_spans": [main_first],
            "note": "交叉口之前的第一条同形街名 MAIN",
        },
        {
            "claim_id": f"D{prefix}-FIRST-ST",
            "role": "first_street_type",
            "expected_label": "StreetNamePostType",
            "semantic_label": "StreetNamePostType",
            "value": "ST",
            "source_spans": [st_first],
        },
        {
            "claim_id": f"D{prefix}-SEP",
            "role": "intersection_separator",
            "expected_label": "IntersectionSeparator",
            "semantic_label": "IntersectionSeparator",
            "value": "&",
            "source_spans": [amp],
        },
        {
            "claim_id": f"D{prefix}-SECOND-MAIN",
            "role": "post_intersection_field",
            "expected_label": "StreetName",
            "semantic_label": "SecondStreetName",
            "value": "MAIN",
            "source_spans": [main_second],
            "note": "交叉口之后的同形街名 MAIN；其原区间必须位于纸条下半",
        },
        {
            "claim_id": f"D{prefix}-SECOND-TRAIL-N",
            "role": "second_street_trailing_n",
            "expected_label": "StreetName",
            "semantic_label": "SecondStreetName",
            "value": "N",
            "source_spans": [n2],
            "note": "第二条街上的尾部 N，parse 中与第二个 MAIN 同属 SecondStreetName",
        },
        {
            "claim_id": f"D{prefix}-SECOND-ST",
            "role": "second_street_type",
            "expected_label": "StreetNamePostType",
            "semantic_label": "SecondStreetNamePostType",
            "value": "ST",
            "source_spans": [st_second],
        },
        {
            "claim_id": f"D{prefix}-UNIT",
            "role": "occupancy_type",
            "expected_label": "OccupancyType",
            "semantic_label": "OccupancyType",
            "value": "UNIT",
            "source_spans": [unit],
        },
        {
            "claim_id": f"D{prefix}-5B",
            "role": "occupancy_id",
            "expected_label": "OccupancyIdentifier",
            "semantic_label": "OccupancyIdentifier",
            "value": "5B",
            "source_spans": [five_b],
        },
    ]

    candidates = [
        {
            "candidate_id": f"C{prefix}-KEEP-DIR",
            "label": "保留行首 N 作为第一条街方向词；只删除扫描号里的 N",
            "decision": "keep_direction_n",
            "applies_grants": [f"G{prefix}-SCAN-N"],
        },
        {
            "candidate_id": f"C{prefix}-DEL-STRAY",
            "label": "按普通校对单删除行首 N（扫描号 N 与地址 N 同删）",
            "decision": "delete_direction_n",
            "applies_grants": [f"G{prefix}-SCAN-N", f"G{prefix}-DIRN"],
        },
    ]

    raw_file = RAW_DIR / f"{order_id}.bin"
    return {
        "order_id": order_id,
        "title": title,
        "scenario": scenario,
        "fee": fee,
        "fee_unit": "fen",
        "raw_text": slip.text,
        "raw_bytes_file": str(raw_file.relative_to(DATA_DIR)),
        "raw_sha256": slip.sha256(),
        "layout": {
            "kind": layout,
            "physical_line_count": len(slip.lines),
            "scan_line_index": scan_line_index,
            "address_line_index": address_line_index,
            "address_line": TWIN_ADDRESS_LINE,
        },
        "grants": grants,
        "claims": claims,
        "candidates": candidates,
        "confirmation_rules": [
            "direction_from_first_street",
            "post_intersection_field_lower_half",
        ],
    }, slip.raw_bytes


def _merge_order() -> tuple[dict, bytes]:
    """WO-03: deleting the hyphen merges OAK + LAND into OAKLAND."""
    slip = Slip().add("OAK-LAND AVE")
    oak = slip.span_in_line(0, "OAK")
    hyphen = slip.span_in_line(0, "-")
    land = slip.span_in_line(0, "LAND")
    ave = slip.span_in_line(0, "AVE")

    order = {
        "order_id": "WO-60168-03",
        "title": "删除分隔符后两段拼成新词 OAKLAND",
        "scenario": "merge_into_new_word",
        "fee": 150,
        "fee_unit": "fen",
        "raw_text": slip.text,
        "raw_bytes_file": "raw/WO-60168-03.bin",
        "raw_sha256": slip.sha256(),
        "layout": {
            "kind": "single_line",
            "physical_line_count": 1,
            "address_line_index": 0,
            "address_line": "OAK-LAND AVE",
        },
        "grants": [
            {
                "grant_id": "G03-MERGE",
                "span": hyphen,
                "fee": 150,
                "purpose": "删除 OAK 与 LAND 之间的连字符原区间，使两边拼成新词 OAKLAND",
                "primary": True,
            }
        ],
        "claims": [
            {
                "claim_id": "D03-OAKLAND",
                "role": "merged_word",
                "expected_label": "StreetName",
                "semantic_label": "StreetName",
                "value": "OAKLAND",
                "source_spans": [oak, land],
                "note": "确认真实字段 OAKLAND 必须由 OAK 与 LAND 两段原字节拼成，两段来源分别保留",
            },
            {
                "claim_id": "D03-AVE",
                "role": "street_type",
                "expected_label": "StreetNamePostType",
                "semantic_label": "StreetNamePostType",
                "value": "AVE",
                "source_spans": [ave],
            },
        ],
        "candidates": [
            {
                "candidate_id": "C03-MERGE",
                "label": "删除连字符，分段保留 OAK/LAND 原字节并入账 OAKLAND",
                "decision": "merge_segments",
                "applies_grants": ["G03-MERGE"],
            }
        ],
        "confirmation_rules": [],
    }
    return order, slip.raw_bytes


def _half_char_order() -> tuple[dict, bytes]:
    """WO-04: an authorized range cuts inside a 3-byte CJK character."""
    text = "GSB1109-60168-04 授权区间边界测试 加急件\n"
    raw = text.encode("utf-8")
    jia_start = raw.index("加".encode("utf-8"))
    jia_bytes = "加".encode("utf-8")
    cut_span = [jia_start, jia_start + 1]

    order = {
        "order_id": "WO-60168-04",
        "title": "授权区间切进 UTF-8 半字符的边界告警",
        "scenario": "half_utf8_character_boundary",
        "fee": 80,
        "fee_unit": "fen",
        "raw_text": text,
        "raw_bytes_file": "raw/WO-60168-04.bin",
        "raw_sha256": hashlib.sha256(raw).hexdigest(),
        "layout": {"kind": "single_line", "physical_line_count": 1},
        "grants": [
            {
                "grant_id": "G04-CUT",
                "span": cut_span,
                "fee": 80,
                "purpose": (
                    "授权删除区间 [加 的首字节, 加 的第二字节)，端点落在 UTF-8 "
                    "三字节字符内部，必须指出原偏移并拒绝执行"
                ),
                "primary": True,
                "target_character": "加",
                "target_character_byte_span": [jia_start, jia_start + len(jia_bytes)],
                "target_character_hex": jia_bytes.hex(" ").upper(),
            }
        ],
        "claims": [],
        "candidates": [
            {
                "candidate_id": "C04-CUT",
                "label": "按 G04-CUT 删除（预期被半字符边界守卫拦截）",
                "decision": "apply_cut",
                "applies_grants": ["G04-CUT"],
            }
        ],
        "confirmation_rules": [],
    }
    return order, raw


def build_manifest() -> dict:
    order_01, raw_01 = _twin_order(
        "WO-60168-01",
        "双 N 合成贴标 · 交叉口字段在纸条下半（待确认场景 A）",
        "twin_lower_half_confirmed",
        fee=200,
        layout="lower",
    )
    order_02, raw_02 = _twin_order(
        "WO-60168-02",
        "双 N 合成贴标 · 同显示异来源 · 交叉口字段在纸条上半（场景 B）",
        "twin_upper_half_not_confirmed",
        fee=200,
        layout="upper",
    )
    order_03, raw_03 = _merge_order()
    order_04, raw_04 = _half_char_order()

    RAW_DIR.mkdir(parents=True, exist_ok=True)
    for order_id, raw in (
        ("WO-60168-01", raw_01),
        ("WO-60168-02", raw_02),
        ("WO-60168-03", raw_03),
        ("WO-60168-04", raw_04),
    ):
        (RAW_DIR / f"{order_id}.bin").write_bytes(raw)

    manifest = {
        "task": "GSB1109-PERSONAL-60168",
        "description": (
            "合成扫描贴标工单：UTF-8 原字节 + 允许删除的原字节区间 + 费用 + "
            "经人确认字段字样及其必须来自的原区间；候选名单有限。"
        ),
        "encoding": "utf-8",
        "offset_unit": "byte",
        "note": "所有区间均为 UTF-8 字节半开区间 [start, end)，偏移从 0 开始。",
        "fee_swap_experiment": {
            "pair": ["G01-SCAN-N", "G03-MERGE"],
            "description": (
                "交换两笔获准删除（WO-60168-01 扫描号 N 删除与 WO-60168-03 "
                "连字符删除）的费用，验证裁定只依赖来源证据而非费用。"
            ),
        },
        "fee_swap_experiments": [
            {
                "id": "SWAP-TWINS",
                "pair": ["G01-SCAN-N", "G02-SCAN-N"],
                "label": "同显示双场景的两笔扫描号删除互换（原费均为 200 分）",
                "nbsp_outputs": ["C01-KEEP-DIR", "C02-KEEP-DIR"],
            },
            {
                "id": "SWAP-CROSS",
                "pair": ["G01-SCAN-N", "G03-MERGE"],
                "label": "确认候选的扫描号删除与拼词删除互换费用（200↔150 分）",
                "nbsp_outputs": ["C01-KEEP-DIR", "C03-MERGE"],
            },
        ],
        "orders": [order_01, order_02, order_03, order_04],
    }
    MANIFEST_PATH.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return manifest


def main() -> None:
    manifest = build_manifest()
    print(f"wrote {MANIFEST_PATH}")
    for order in manifest["orders"]:
        raw_path = DATA_DIR / order["raw_bytes_file"]
        print(
            f"  {order['order_id']}  bytes={raw_path.stat().st_size:3d}  "
            f"grants={len(order['grants'])}  claims={len(order['claims'])}  "
            f"candidates={len(order['candidates'])}  sha={order['raw_sha256'][:12]}"
        )


if __name__ == "__main__":
    main()
