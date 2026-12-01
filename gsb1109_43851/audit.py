"""GSB1109-PERSONAL-43851 调拨名单迁仓核验核心。

场景
----
调拨名单老仓是 CSV（``CSVFileRepo``），新仓是一行一条 JSON 的 JSON Lines
（``JSONLinesRepo``，Red Bird 的 ``TemplateRepo`` 子类）。同一组业务键下，
库位 ``location`` 有三种彼此不同的"空"语义 + 普通库位：

==================  ==================================  ==================================
业务状态            CSV（旧仓，旧表头后补 ``location``）  JSONL（新仓，一条一条）
==================  ==================================  ==================================
``MISSING`` 没上传  物理缺列：数据行字段数 < 表头数，     缺键：对象里没有 ``location``
                    ``location`` 位置没有字段（行尾无逗号）
``BLANK``  库位空白 显式空串：``location`` 位置是空字段   空串：``"location": ""``
                    （行尾有逗号，单元格为 ``""``）
``NULL``   清楚 null 旧 CSV 原生无法表达；互换转写时用     显式 null：``"location": null``
                    保留标记 ``{{null}}``
``LOC``    普通库位  非空字符串，如 ``B-07-03``           非空字符串
==================  ==================================  ==================================

本次核对的常用筛选（业务口径 ``location_filter_v1``）::

    region == "华东"
    AND ( location 属于「缺值」  OR  location == "B-07-03" )

其中「缺值」严格约定为 ``MISSING``（没上传）与 ``NULL``（清楚填了 null）；
``BLANK``（空白空串）是已上传的确定业务状态，不计入「缺值」，也不等于目标库位。
"""

from __future__ import annotations

import csv
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

# 让本模块在 ``python gsb1109_43851/run_verification.py`` 之类的直接调用下
# 也能导入工作区里的 redbird。
WORKSPACE = Path(__file__).resolve().parent.parent
if str(WORKSPACE) not in sys.path:
    sys.path.insert(0, str(WORKSPACE))

from redbird.oper import Operation  # noqa: E402
from redbird.repos import CSVFileRepo, JSONLinesRepo  # noqa: E402

QUESTION_ID = "GSB1109-PERSONAL-43851"
HERE = Path(__file__).resolve().parent
DATA_DIR = HERE / "data"
OUT_DIR = HERE / "out"
OLD_CSV = DATA_DIR / "transfer_old.csv"
NEW_JSONL = DATA_DIR / "transfer_new.jsonl"
NEW_JSON_DIR = DATA_DIR / "transfer_new_dir"

# ---- 业务键与表头约定 -------------------------------------------------------

LINE_NO = "line_no"
TRANSFER_ID = "transfer_id"
REGION = "region"
LOCATION = "location"

#: 旧仓原有表头（8 列），迁仓时后补 ``location`` 列。
OLD_HEADERS: List[str] = [
    "line_no", "transfer_id", "sku", "region",
    "from_wh", "to_wh", "qty", "operator",
]
#: CSV 仓实际表头 = 旧表头 + 后补列。
CSV_HEADERS: List[str] = OLD_HEADERS + [LOCATION]
#: JSONL / JSON 记录使用的同一组业务键。
BUSINESS_KEYS: List[str] = CSV_HEADERS

INT_FIELDS = ("line_no", "qty")

# ---- 库位四态约定 -----------------------------------------------------------

MISSING = "missing_upload"   # 库位没上传：CSV 物理缺列 / JSON 缺键
BLANK = "blank_empty"        # 库位空白：显式空串 ""
NULL = "explicit_null"       # 清楚填了 null：JSON null
LOC = "normal_location"      # 普通库位字符串

STATE_LABELS = {
    MISSING: "没上传(物理缺列/缺键)",
    BLANK: "空白(空串)",
    NULL: "清楚填了null",
    LOC: "普通库位",
}

#: CSV 互换转写中表达 JSON 显式 null 的保留单元格标记（普通库位编码不会冲突）。
NULL_MARKER = "{{null}}"

# ---- 本次核对的筛选参数 -----------------------------------------------------

TARGET_REGION = "华东"
TARGET_BIN = "B-07-03"
PAGE_SIZE = 3

#: 精确口径下算作「缺值」的状态。
MISSING_STATES: Tuple[str, ...] = (MISSING, NULL)


# ---- 原始记录（绕过 stock repo 的值归一化，保留四态） -----------------------

@dataclass
class RawRecord:
    """一条名单原件在原始格式下的解析结果。"""

    order: int                          # 在源文件数据行中的物理序号（0 起）
    line_no: int
    transfer_id: str
    region: str
    state: str
    location_value: Any                 # LOC 时为库位字符串；BLANK 为 ""；MISSING/NULL 为 None
    source: str                         # "csv" / "jsonl" / "json-dir"
    raw_data: Dict[str, Any] = field(default_factory=dict)

    @property
    def location_present(self) -> bool:
        return self.state == LOC or self.state == BLANK

    def canonical(self) -> Dict[str, Any]:
        """归一化后的业务记录（库位用状态+原值描述，便于跨格式比对）。"""
        loc_sig: Any
        if self.state == LOC:
            loc_sig = self.location_value
        elif self.state == BLANK:
            loc_sig = ""
        else:
            loc_sig = None
        return {
            LINE_NO: self.line_no,
            TRANSFER_ID: self.transfer_id,
            "sku": self.raw_data.get("sku"),
            REGION: self.region,
            "from_wh": self.raw_data.get("from_wh"),
            "to_wh": self.raw_data.get("to_wh"),
            "qty": int(self.raw_data["qty"]) if self.raw_data.get("qty") not in (None, "") else None,
            "operator": self.raw_data.get("operator"),
            LOCATION: {"state": self.state, "value": loc_sig},
        }


def read_csv_raw(path: Path = OLD_CSV, headers: Sequence[str] = CSV_HEADERS) -> List[RawRecord]:
    """按物理字段解析 CSV，区分「短行物理缺列」与「显式空串」。"""
    records: List[RawRecord] = []
    with open(path, "r", encoding="utf-8", newline="") as file:
        reader = csv.reader(file)
        header = next(reader)
        if list(header) != list(headers):
            raise ValueError(
                f"CSV 表头与约定不符：\n  实际={header}\n  约定={list(headers)}"
            )
        loc_idx = list(headers).index(LOCATION)
        for order, row in enumerate(reader):
            data = {h: (row[i] if i < len(row) else None) for i, h in enumerate(headers)}
            if loc_idx >= len(row):
                # 物理缺列：整行在 location 位置没有字段（短行）。
                state, loc_value = MISSING, None
            else:
                cell = row[loc_idx]
                if cell == "":
                    state, loc_value = BLANK, ""
                elif cell == NULL_MARKER:
                    state, loc_value = NULL, None
                else:
                    state, loc_value = LOC, cell
            records.append(RawRecord(
                order=order,
                line_no=int(data[LINE_NO]),
                transfer_id=data[TRANSFER_ID],
                region=data[REGION],
                state=state,
                location_value=loc_value,
                source="csv",
                raw_data=data,
            ))
    return records


def read_jsonl_raw(path: Path = NEW_JSONL) -> List[RawRecord]:
    """逐行解析 JSONL，保留缺键 / null / 空串 / 普通库位四种状态。"""
    records: List[RawRecord] = []
    with open(path, "r", encoding="utf-8") as file:
        order = 0
        for line in file:
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            if LOCATION not in obj:
                state, loc_value = MISSING, None
            elif obj[LOCATION] is None:
                state, loc_value = NULL, None
            elif obj[LOCATION] == "":
                state, loc_value = BLANK, ""
            else:
                state, loc_value = LOC, obj[LOCATION]
            records.append(RawRecord(
                order=order,
                line_no=int(obj[LINE_NO]),
                transfer_id=obj[TRANSFER_ID],
                region=obj[REGION],
                state=state,
                location_value=loc_value,
                source="jsonl",
                raw_data=obj,
            ))
            order += 1
    return records


def read_json_dir_raw(path: Path = NEW_JSON_DIR) -> List[RawRecord]:
    """解析 Red Bird 自带 ``JSONDirectoryRepo`` 使用的一记录一文件目录。

    目录遍历顺序由操作系统决定，这里按 ``line_no`` 排序后返回，
    以便和 JSONL 的原始行序做集合级比对；原始 glob 顺序另在报告中留证。
    """
    records: List[RawRecord] = []
    for json_file in sorted(path.glob("*.json")):
        obj = json.loads(json_file.read_text(encoding="utf-8"))
        if LOCATION not in obj:
            state, loc_value = MISSING, None
        elif obj[LOCATION] is None:
            state, loc_value = NULL, None
        elif obj[LOCATION] == "":
            state, loc_value = BLANK, ""
        else:
            state, loc_value = LOC, obj[LOCATION]
        records.append(RawRecord(
            order=int(obj[LINE_NO]) - 1,
            line_no=int(obj[LINE_NO]),
            transfer_id=obj[TRANSFER_ID],
            region=obj[REGION],
            state=state,
            location_value=loc_value,
            source="json-dir",
            raw_data=obj,
        ))
    return sorted(records, key=lambda r: r.line_no)


# ---- 精确业务筛选与稳定分页 --------------------------------------------------

def location_rule_matches(state: str, value: Any,
                          bin_code: str = TARGET_BIN,
                          missing_states: Sequence[str] = MISSING_STATES) -> bool:
    """「缺值或等于某库位」的精确口径（状态感知，可下推到本核验层）。"""
    if state in missing_states:
        return True
    return state == LOC and value == bin_code


def precise_matches(record: RawRecord,
                    region: str = TARGET_REGION,
                    bin_code: str = TARGET_BIN) -> bool:
    return record.region == region and location_rule_matches(
        record.state, record.location_value, bin_code
    )


def precise_ordered(records: Sequence[RawRecord],
                    region: str = TARGET_REGION,
                    bin_code: str = TARGET_BIN) -> List[RawRecord]:
    """按原件物理顺序（CSV 行序 / JSONL 行序）返回精确命中行。"""
    return [r for r in records if precise_matches(r, region, bin_code)]


def paginate(rows: Sequence[RawRecord], page_no: int, page_size: int = PAGE_SIZE) -> List[RawRecord]:
    """1 基页码的稳定切片分页（与 ``result.all()[offset:offset+size]`` 同义）。"""
    start = (page_no - 1) * page_size
    return list(rows[start:start + page_size])


def ids(records: Sequence[RawRecord]) -> List[str]:
    return [r.transfer_id for r in records]


# ---- 可经现有 filter_by 表达的精确查询 Operation -----------------------------

class LocationMissingOrEqual(Operation):
    """Red Bird 查询操作：库位处于约定「缺值」状态，或等于目标库位。

    注意：stock ``QueryMatcher`` 只会把转换后 item 的 ``location`` 值传给
    ``evaluate``，而 CSV 仓的 ``data_to_item`` 已把空串归一成 ``None``、
    缺键也被 ``QueryMatcher.get_value`` 归一成 ``None``，因此四态无法仅靠
    本 Operation 在 stock 仓上区分。下面的 ``StateAware*Repo`` 覆盖
    ``query_items``，在原始 ``RawRecord`` 上调用 :meth:`matches_raw`，
    但返回给调用方的仍是标准 item、``filter_by`` 返回的仍是标准
    ``TemplateResult``，``.all()/.limit()/.first()/.count()`` 用法不变。
    """

    def __init__(self, bin_code: str = TARGET_BIN,
                 missing_states: Sequence[str] = MISSING_STATES):
        super().__init__(bin_code)
        self.bin_code = bin_code
        self.missing_states = tuple(missing_states)

    def evaluate(self, value: Any) -> bool:
        # 供普通 Operation 通路使用的退化判断（只看转换后的值）。
        return value == self.bin_code

    def matches_raw(self, record: RawRecord) -> bool:
        return location_rule_matches(
            record.state, record.location_value, self.bin_code, self.missing_states
        )


class _StateAwareQueryMixin:
    """让 ``filter_by`` 的查询在原始四态记录上求值，输出标准 Red Bird item。"""

    def iter_raw_records(self) -> Iterator[RawRecord]:  # pragma: no cover - 抽象
        raise NotImplementedError

    @staticmethod
    def _item_value(repo, item: Any, key: str) -> Any:
        try:
            return repo.get_field_value(item, key)
        except KeyError:
            return None

    def _query_matches(self, query: Dict[str, Any], raw: RawRecord, item: Any) -> bool:
        for key, val in query.items():
            if isinstance(val, LocationMissingOrEqual):
                if not val.matches_raw(raw):
                    return False
            elif isinstance(val, Operation):
                if not val.evaluate(self._item_value(self, item, key)):
                    return False
            else:
                if self._item_value(self, item, key) != val:
                    return False
        return True

    def query_items(self, query: dict) -> Iterator[Any]:
        for raw in self.iter_raw_records():
            item = self.data_to_item(raw.raw_data)
            if self._query_matches(query, raw, item):
                yield item


class StateAwareCSVRepo(_StateAwareQueryMixin, CSVFileRepo):
    """CSV 仓的状态感知读法：筛选按原件四态，返回值仍走 CSVFileRepo 转换。"""

    def iter_raw_records(self) -> Iterator[RawRecord]:
        yield from read_csv_raw(self.filename, self.get_headers())


class StateAwareJSONLRepo(_StateAwareQueryMixin, JSONLinesRepo):
    """JSONL 仓的状态感知读法：筛选按原件四态，返回值仍走 JSONLinesRepo 转换。"""

    def iter_raw_records(self) -> Iterator[RawRecord]:
        yield from read_jsonl_raw(self.filename)


# ---- 无损转写（CSV <-> JSONL，四态可逆） ------------------------------------

def csv_records_to_jsonl(records: Sequence[RawRecord], out_path: Path) -> Path:
    """把 CSV 原件记录转写为 JSONL：物理缺列->缺键，空串->""，标记->null。"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8", newline="\n") as file:
        for rec in records:
            obj: Dict[str, Any] = {}
            for key in BUSINESS_KEYS:
                if key == LOCATION:
                    if rec.state == MISSING:
                        continue  # 缺键
                    if rec.state == NULL:
                        obj[key] = None
                    else:
                        obj[key] = rec.location_value  # BLANK -> ""; LOC -> 编码
                elif key in INT_FIELDS:
                    obj[key] = int(rec.raw_data[key])
                else:
                    obj[key] = rec.raw_data.get(key)
            file.write(json.dumps(obj, ensure_ascii=False) + "\n")
    return out_path


def jsonl_records_to_csv(records: Sequence[RawRecord], out_path: Path,
                         headers: Sequence[str] = CSV_HEADERS) -> Path:
    """把 JSONL 原件记录转写为 CSV 约定表示（含 null 的保留标记）。

    MISSING 且 ``location`` 是最后一列时写成短行（物理缺列）；
    BLANK 写空字段；NULL 写 ``{{null}}`` 保留标记；LOC 写库位字符串。
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    loc_idx = list(headers).index(LOCATION)
    with open(out_path, "w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(list(headers))
        for rec in records:
            row: List[Any] = []
            for i, key in enumerate(headers):
                if key == LOCATION:
                    if rec.state == MISSING and loc_idx == len(headers) - 1:
                        # 物理缺列：直接省略末尾字段，产出短行。
                        break
                    if rec.state == MISSING:
                        row.append(None)  # csv 写空字段；非末列场景
                    elif rec.state == NULL:
                        row.append(NULL_MARKER)
                    else:
                        row.append(rec.location_value)
                elif key in INT_FIELDS:
                    row.append(rec.raw_data.get(key))
                else:
                    row.append(rec.raw_data.get(key, ""))
            writer.writerow(row)
    return out_path


def canonical_jsonl_objects(records: Sequence[RawRecord]) -> List[Dict[str, Any]]:
    """把 RawRecord 还原成与原始 JSONL 同构的 dict（类型归一后）。"""
    out: List[Dict[str, Any]] = []
    for rec in records:
        obj: Dict[str, Any] = {}
        for key in BUSINESS_KEYS:
            if key == LOCATION:
                if rec.state == MISSING:
                    continue
                if rec.state == NULL:
                    obj[key] = None
                else:
                    obj[key] = rec.location_value
            elif key in INT_FIELDS:
                obj[key] = int(rec.raw_data[key])
            else:
                obj[key] = rec.raw_data.get(key)
        out.append(obj)
    return out


def file_sha256(path: Path) -> str:
    import hashlib
    return hashlib.sha256(path.read_bytes()).hexdigest()
