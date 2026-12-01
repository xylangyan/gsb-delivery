"""GSB1109-PERSONAL-43851 迁仓筛选场景的本地不变量测试。

覆盖：CSV/JSON 四态约定、旧仓粗筛陷阱与第 4 行补位、精确口径两边同页、
stock Red Bird 语义差异定位、无损转写往返、历史 filter_by/分页兼容性。
"""

import csv
import json
from pathlib import Path

import pytest

from audit import (
    BLANK, CSV_HEADERS, MISSING, NEW_JSON_DIR, NEW_JSONL, NULL, OLD_CSV,
    OUT_DIR, PAGE_SIZE, TARGET_BIN, TARGET_REGION, LOC,
    LocationMissingOrEqual, StateAwareCSVRepo, StateAwareJSONLRepo,
    canonical_jsonl_objects, csv_records_to_jsonl, jsonl_records_to_csv,
    ids, paginate, precise_ordered, read_csv_raw, read_json_dir_raw,
    read_jsonl_raw,
)
from redbird.base import BaseResult
from redbird.oper import in_
from redbird.repos import CSVFileRepo, JSONDirectoryRepo, JSONLinesRepo

CORE_IDS = [f"DB-43851-{i:03d}" for i in range(1, 13)]
COARSE_CSV_IDS = ["DB-43851-001", "DB-43851-002", "DB-43851-003",
                  "DB-43851-004", "DB-43851-006", "DB-43851-009",
                  "DB-43851-011"]
PRECISE_CSV_IDS = ["DB-43851-001", "DB-43851-002", "DB-43851-004",
                   "DB-43851-006", "DB-43851-011"]
PRECISE_JSONL_IDS = PRECISE_CSV_IDS + ["DB-43851-013", "DB-43851-016"]


@pytest.fixture(scope="module")
def csv_raw():
    return read_csv_raw()


@pytest.fixture(scope="module")
def jsonl_raw():
    return read_jsonl_raw()


# ---- 1. 原件约定 -----------------------------------------------------------

def test_csv_physical_missing_vs_empty_string_representation():
    with open(OLD_CSV, encoding="utf-8", newline="") as file:
        rows = list(csv.reader(file))
    header, data = rows[0], rows[1:]
    assert header == CSV_HEADERS
    by_id = {row[1]: row for row in data}
    # 001/004/007/011 是旧行：location 末列物理缺字段 -> 短行（8 列）
    for tid in ("DB-43851-001", "DB-43851-004", "DB-43851-007", "DB-43851-011"):
        assert len(by_id[tid]) == len(CSV_HEADERS) - 1, tid
    # 003/008/009 是显式空白：9 列且末单元格为空串
    for tid in ("DB-43851-003", "DB-43851-008", "DB-43851-009"):
        assert len(by_id[tid]) == len(CSV_HEADERS)
        assert by_id[tid][-1] == ""


def test_jsonl_covers_four_states_under_same_business_keys(jsonl_raw):
    states = {r.transfer_id: r.state for r in jsonl_raw}
    assert states["DB-43851-001"] == MISSING
    assert states["DB-43851-004"] == MISSING
    assert states["DB-43851-003"] == BLANK
    assert states["DB-43851-009"] == BLANK
    assert states["DB-43851-013"] == NULL
    assert states["DB-43851-015"] == NULL
    assert states["DB-43851-002"] == LOC and jsonl_raw[1].location_value == TARGET_BIN
    # 所有记录使用同一组业务键（缺键的 location 除外，这正是要表达的状态）
    required = {"line_no", "transfer_id", "sku", "region", "from_wh",
                "to_wh", "qty", "operator"}
    for rec in jsonl_raw:
        assert required <= set(rec.raw_data)


def test_json_directory_mirror_parses(jsonl_raw):
    dir_raw = read_json_dir_raw()
    assert ids(dir_raw) == [r.transfer_id for r in jsonl_raw]
    assert {r.state for r in dir_raw} == {MISSING, BLANK, NULL, LOC}


# ---- 2. 旧仓粗筛与陷阱/补位 ------------------------------------------------

def test_stock_csv_coarse_filter_reproduces_customer_page():
    repo = CSVFileRepo(filename=OLD_CSV, fieldnames=CSV_HEADERS)
    result = repo.filter_by(region=TARGET_REGION, location=in_([None, TARGET_BIN]))
    assert isinstance(result, BaseResult)
    assert ids_from_items(result.all()) == COARSE_CSV_IDS
    # 既有分页方式：.limit(3) 与全量切片一致，客户原第 1 页含陷阱行 003
    assert ids_from_items(result.limit(PAGE_SIZE)) == ["DB-43851-001", "DB-43851-002",
                                                       "DB-43851-003"]
    assert ids_from_items(result.all()[:PAGE_SIZE]) == ids_from_items(result.limit(PAGE_SIZE))


def test_stock_csv_collapses_blank_and_missing_to_none():
    repo = CSVFileRepo(filename=OLD_CSV, fieldnames=CSV_HEADERS)
    items = {it["transfer_id"]: it for it in repo.filter_by().all()}
    assert items["DB-43851-001"]["location"] is None   # 物理缺列
    assert items["DB-43851-003"]["location"] is None   # 显式空串被归一
    none_hits = ids_from_items(repo.filter_by(region=TARGET_REGION, location=None).all())
    assert "DB-43851-003" in none_hits and "DB-43851-009" in none_hits


def test_old_header_config_parks_appended_column_in_restkey():
    repo = CSVFileRepo(filename=OLD_CSV, fieldnames=CSV_HEADERS[:-1])
    items = repo.filter_by().all()
    by_id = {it["transfer_id"]: it for it in items}
    assert by_id["DB-43851-002"][None] == ["B-07-03"]


# ---- 3. 精确口径：filter_by 不变的返回与分页 --------------------------------

def test_precise_csv_page_subtracts_trap_and_fills_fourth(csv_raw):
    repo = StateAwareCSVRepo(filename=OLD_CSV, fieldnames=CSV_HEADERS)
    result = repo.filter_by(region=TARGET_REGION,
                            location=LocationMissingOrEqual(TARGET_BIN))
    assert isinstance(result, BaseResult)
    all_ids = ids_from_items(result.all())
    page1 = ids_from_items(result.limit(PAGE_SIZE))
    assert all_ids == PRECISE_CSV_IDS
    assert page1 == ["DB-43851-001", "DB-43851-002", "DB-43851-004"]
    # 陷阱行被减掉；粗筛第 4 个命中 004 补同页
    assert "DB-43851-003" not in all_ids
    assert COARSE_CSV_IDS[3] == "DB-43851-004" and page1[2] == "DB-43851-004"
    assert result.count() == 5 and result.first()["transfer_id"] == "DB-43851-001"
    # 与独立原始参考实现一致
    assert ids(precise_ordered(csv_raw)) == PRECISE_CSV_IDS
    assert ids(paginate(precise_ordered(csv_raw), 2, PAGE_SIZE)) == ["DB-43851-006",
                                                                       "DB-43851-011"]


def test_precise_jsonl_page_matches_csv_on_shared_core(jsonl_raw):
    repo = StateAwareJSONLRepo(filename=NEW_JSONL)
    result = repo.filter_by(region=TARGET_REGION,
                            location=LocationMissingOrEqual(TARGET_BIN))
    all_ids = ids_from_items(result.all())
    page1 = ids_from_items(result.limit(PAGE_SIZE))
    assert all_ids == PRECISE_JSONL_IDS
    assert page1 == ["DB-43851-001", "DB-43851-002", "DB-43851-004"]
    assert ids(precise_ordered(jsonl_raw)) == PRECISE_JSONL_IDS
    assert ids(paginate(precise_ordered(jsonl_raw), 2, PAGE_SIZE)) == [
        "DB-43851-006", "DB-43851-011", "DB-43851-013"]


def test_same_coarse_expression_diverges_between_csv_and_faithful_jsonl():
    csv_repo = CSVFileRepo(filename=OLD_CSV, fieldnames=CSV_HEADERS)
    jsonl_repo = JSONLinesRepo(filename=NEW_JSONL)
    query = dict(region=TARGET_REGION, location=in_([None, TARGET_BIN]))
    csv_hits = ids_from_items(csv_repo.filter_by(**query).all())
    jsonl_hits = ids_from_items(jsonl_repo.filter_by(**query).all())
    assert csv_hits == COARSE_CSV_IDS
    # 忠实 JSONL 不把 "" 归一成 None：空白 003/009 不命中；新 null/新库位行命中
    assert jsonl_hits == ["DB-43851-001", "DB-43851-002", "DB-43851-004",
                          "DB-43851-006", "DB-43851-011", "DB-43851-013",
                          "DB-43851-016"]
    assert "DB-43851-003" not in jsonl_hits and "DB-43851-009" not in jsonl_hits


def test_json_directory_stock_coarse_over_matches_blanks():
    repo = JSONDirectoryRepo(path=NEW_JSON_DIR, id_field="transfer_id")
    hits = {it["transfer_id"] for it in
            repo.filter_by(region=TARGET_REGION, location=in_([None, TARGET_BIN])).all()}
    assert {"DB-43851-003", "DB-43851-009"} <= hits  # 空串被归一
    assert "DB-43851-015" not in hits                # 华南地区限制仍生效


# ---- 4. 顺序稳定与兼容性 ----------------------------------------------------

def test_order_stable_across_repeated_pagination():
    csv_repo = StateAwareCSVRepo(filename=OLD_CSV, fieldnames=CSV_HEADERS)
    q = dict(region=TARGET_REGION, location=LocationMissingOrEqual(TARGET_BIN))
    first = ids_from_items(csv_repo.filter_by(**q).all())
    second = ids_from_items(csv_repo.filter_by(**q).all())
    assert first == second == PRECISE_CSV_IDS

    jsonl_repo = JSONLinesRepo(filename=NEW_JSONL)
    page_a = ids_from_items(jsonl_repo.filter_by(region=TARGET_REGION).all())
    page_b = ids_from_items(jsonl_repo.filter_by(region=TARGET_REGION).all())
    assert page_a == page_b  # JSONL 行序确定


def test_legacy_filter_by_api_surface_on_jsonl(tmp_path):
    path = tmp_path / "legacy.jsonl"
    repo = JSONLinesRepo(filename=path)
    repo.add({"transfer_id": "X1", "region": "华东", "location": "B-07-03"})
    repo.add({"transfer_id": "X2", "region": "华南", "location": ""})

    result = repo.filter_by(region="华东")
    assert isinstance(result, BaseResult)
    assert result.first()["transfer_id"] == "X1"
    assert result.count() == 1
    assert ids_from_items(result.limit(1)) == ["X1"]
    assert ids_from_items(result.all()[0:1]) == ["X1"]

    repo.filter_by(transfer_id="X2").update(location="A-02-09")
    assert repo.filter_by(transfer_id="X2").first()["location"] == "A-02-09"
    repo.filter_by(transfer_id="X2").delete()
    assert ids_from_items(repo.filter_by().all()) == ["X1"]
    # 原文件是合法 JSONL，一行一条
    lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 1 and json.loads(lines[0])["transfer_id"] == "X1"


# ---- 5. 无损转写 -----------------------------------------------------------

def test_jsonl_csv_jsonl_roundtrip_preserves_four_states(jsonl_raw, tmp_path):
    csv_path = tmp_path / "rt.csv"
    jsonl_records_to_csv(jsonl_raw, csv_path)
    reparsed = read_csv_raw(csv_path)
    back_objects = canonical_jsonl_objects(reparsed)
    original = [json.loads(line) for line in NEW_JSONL.read_text(encoding="utf-8").splitlines()
                if line.strip()]
    assert back_objects == original
    states = {r.transfer_id: r.state for r in reparsed}
    assert states["DB-43851-013"] == NULL  # {{null}} 标记可逆


def test_csv_jsonl_transcription_recovers_missing_keys(csv_raw, tmp_path):
    out = tmp_path / "old_as_new.jsonl"
    csv_records_to_jsonl(csv_raw, out)
    objects = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines() if line.strip()]
    by_id = {o["transfer_id"]: o for o in objects}
    for tid in ("DB-43851-001", "DB-43851-004", "DB-43851-007", "DB-43851-011"):
        assert "location" not in by_id[tid]
    assert by_id["DB-43851-003"]["location"] == ""
    assert by_id["DB-43851-002"]["location"] == TARGET_BIN
    assert by_id["DB-43851-001"]["qty"] == 12 and isinstance(by_id["DB-43851-001"]["qty"], int)


def ids_from_items(items):
    return [item["transfer_id"] for item in items]
