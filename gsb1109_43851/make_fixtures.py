"""生成 GSB1109-PERSONAL-43851 核验用名单原件。

运行：``.venv/bin/python gsb1109_43851/make_fixtures.py``

产出（均可重复生成，内容固定）：
- ``data/transfer_old.csv``：旧仓 CSV。表头 = 旧 8 列 + 后补列 ``location``；
  MISSING 行写成物理短行（无 location 字段），BLANK 行写成显式空串。
- ``data/transfer_new.jsonl``：新仓 JSON Lines，一行一条 JSON，同一组业务键，
  覆盖缺键 / null / 空串 / 普通库位四态（含 4 条新系统记录）。
- ``data/transfer_new_dir/DB-43851-0xx.json``：同一新名单的一记录一文件镜像，
  供 Red Bird 自带 ``JSONDirectoryRepo`` 做旁证。
"""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from audit import (  # noqa: E402
    BLANK, CSV_HEADERS, DATA_DIR, LOC, MISSING, NULL,
    NEW_JSONL, NEW_JSON_DIR, OLD_CSV,
)

# 核心 12 行：CSV 与 JSONL 共享同一 transfer_id 与业务事实，
# location 状态按迁移约定一一映射。
#   line 3 (DB-...-003) 是陷阱行：华东 + 空白空串，旧仓粗筛因 ""->None
#   会拿到它，精确口径应减掉；
#   line 4 (DB-...-004) 是粗筛第 4 个命中，精确页第 3 位由它补入。
CORE_ROWS = [
    # line, transfer_id, sku, region, from_wh, to_wh, qty, operator, state, location
    (1, "DB-43851-001", "SKU-1001", "华东", "JX-WH01", "SH-WH01", 12, "林晓", MISSING, None),
    (2, "DB-43851-002", "SKU-1002", "华东", "JX-WH01", "SH-WH01", 8, "林晓", LOC, "B-07-03"),
    (3, "DB-43851-003", "SKU-1003", "华东", "JX-WH01", "SH-WH02", 20, "周敏", BLANK, ""),
    (4, "DB-43851-004", "SKU-1004", "华东", "JX-WH01", "HZ-WH01", 6, "周敏", MISSING, None),
    (5, "DB-43851-005", "SKU-1005", "华东", "JX-WH01", "SH-WH01", 15, "陈立", LOC, "A-01-02"),
    (6, "DB-43851-006", "SKU-1006", "华东", "JX-WH01", "SH-WH01", 9, "陈立", LOC, "B-07-03"),
    (7, "DB-43851-007", "SKU-1007", "华南", "JX-WH01", "GZ-WH01", 4, "黄琪", MISSING, None),
    (8, "DB-43851-008", "SKU-1008", "华南", "JX-WH01", "GZ-WH02", 11, "黄琪", BLANK, ""),
    (9, "DB-43851-009", "SKU-1009", "华东", "JX-WH01", "SH-WH02", 3, "周敏", BLANK, ""),
    (10, "DB-43851-010", "SKU-1010", "华北", "JX-WH01", "TJ-WH01", 7, "赵磊", LOC, "B-07-03"),
    (11, "DB-43851-011", "SKU-1011", "华东", "JX-WH01", "SH-WH01", 14, "林晓", MISSING, None),
    (12, "DB-43851-012", "SKU-1012", "华东", "JX-WH01", "SH-WH03", 5, "陈立", LOC, "B-09-11"),
]

# 新仓独有记录：显式 null 是 JSON 新系统才有的状态，另有新目标库位行。
NEW_ONLY_ROWS = [
    (13, "DB-43851-013", "SKU-1013", "华东", "JX-WH01", "SH-WH01", 2, "林晓", NULL, None),
    (14, "DB-43851-014", "SKU-1014", "华东", "JX-WH01", "SH-WH02", 18, "周敏", LOC, "C-02-05"),
    (15, "DB-43851-015", "SKU-1015", "华南", "JX-WH01", "GZ-WH01", 6, "黄琪", NULL, None),
    (16, "DB-43851-016", "SKU-1016", "华东", "JX-WH01", "SH-WH01", 10, "陈立", LOC, "B-07-03"),
]

ALL_JSON_ROWS = CORE_ROWS + NEW_ONLY_ROWS


def row_to_dict(row, include_location_encoding: bool = True) -> dict:
    line_no, tid, sku, region, from_wh, to_wh, qty, operator, state, location = row
    obj = {
        "line_no": line_no,
        "transfer_id": tid,
        "sku": sku,
        "region": region,
        "from_wh": from_wh,
        "to_wh": to_wh,
        "qty": qty,
        "operator": operator,
    }
    if include_location_encoding:
        if state == MISSING:
            pass  # JSON 缺键
        elif state == NULL:
            obj["location"] = None
        elif state == BLANK:
            obj["location"] = ""
        else:
            obj["location"] = location
    return obj


def write_csv() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(OLD_CSV, "w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(CSV_HEADERS)
        for row in CORE_ROWS:
            line_no, tid, sku, region, from_wh, to_wh, qty, operator, state, location = row
            prefix = [line_no, tid, sku, region, from_wh, to_wh, qty, operator]
            if state == MISSING:
                # 物理缺列：location 是后补的末列，整行只写旧 8 列 -> 短行。
                writer.writerow(prefix)
            elif state == BLANK:
                writer.writerow(prefix + [""])
            else:
                writer.writerow(prefix + [location])


def write_jsonl() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(NEW_JSONL, "w", encoding="utf-8", newline="\n") as file:
        for row in ALL_JSON_ROWS:
            file.write(json.dumps(row_to_dict(row), ensure_ascii=False) + "\n")


def write_json_dir() -> None:
    NEW_JSON_DIR.mkdir(parents=True, exist_ok=True)
    for row in ALL_JSON_ROWS:
        tid = row[1]
        path = NEW_JSON_DIR / f"{tid}.json"
        path.write_text(
            json.dumps(row_to_dict(row), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )


def main() -> None:
    write_csv()
    write_jsonl()
    write_json_dir()
    print(f"wrote {OLD_CSV.relative_to(HERE.parent)} ({len(CORE_ROWS)} rows)")
    print(f"wrote {NEW_JSONL.relative_to(HERE.parent)} ({len(ALL_JSON_ROWS)} rows)")
    print(f"wrote {NEW_JSON_DIR.relative_to(HERE.parent)} ({len(ALL_JSON_ROWS)} JSON files)")


if __name__ == "__main__":
    main()
