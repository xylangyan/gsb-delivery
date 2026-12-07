"""GSB1109-PERSONAL-60167 交付工具链自检。

全部测试在 tmp_path 内生成夹具与产物，不依赖网络、ROOT C++ 或仓库 tests/ 数据。
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import numpy as np
import pytest
import uproot

TASK_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TASK_DIR))

import make_fixtures  # noqa: E402
import verify as verify_mod  # noqa: E402  (gsb60167/verify.py 独立校验入口)
from warehouse import pipeline  # noqa: E402
from warehouse.model import PathCycleConflict  # noqa: E402
from warehouse.planner import select_shipment  # noqa: E402
from warehouse.tables import load_tickets  # noqa: E402


def _materialize_task(tmp_path: Path) -> Path:
    inputs = tmp_path / "inputs"
    make_fixtures.build_fixtures(inputs)
    shutil.copy(TASK_DIR / "inputs" / "approval_table.csv", inputs / "approval_table.csv")
    shutil.copy(TASK_DIR / "inputs" / "tickets.json", inputs / "tickets.json")
    return tmp_path


def _marker(query_obj) -> int:
    return int(round(float(np.asarray(query_obj.values(), dtype=float)[0])))


def test_fixtures_match_spec(tmp_path):
    inputs = tmp_path / "inputs"
    make_fixtures.build_fixtures(inputs)

    with uproot.open(str(inputs / "source1.root")) as s1:
        assert s1.key("station/h;1").fCycle == 1
        assert s1.key("station/h;2").fCycle == 2
        assert s1.key("station/h;3").fCycle == 3
        assert _marker(s1["station/h;1"]) == 11
        assert _marker(s1["station/h;2"]) == 22
        assert _marker(s1["station/h;3"]) == 33
        assert _marker(s1["station/h"]) == 33  # 不带周期 -> 最高版 ;3

    with uproot.open(str(inputs / "source2.root")) as s2:
        assert s2.key("station/h;1").fCycle == 1
        assert _marker(s2["station/h;1"]) == 44
        with pytest.raises(uproot.KeyInFileError):
            s2["station/h;2"]


def test_planner_picks_minimum_reassignment_with_multiple_paths():
    tickets = load_tickets(TASK_DIR / "inputs" / "tickets.json")
    selected, options = select_shipment(tickets)

    feasible = [o for o in options if o.feasible]
    assert len(options) == 4  # T3 的原坐标 + 3 个签明替代路径
    assert len(feasible) == 3  # 三个替代路径方案都可行
    assert selected.reassign_count == 1
    assert selected.option_id == "plan-02"  # 原坐标方案碰撞不可行，首个可行即优先级 A

    by_ticket = {p.ticket_id: p for p in selected.placements}
    assert by_ticket["T-60167-01"].query_cycle == "station/h;1"
    assert by_ticket["T-60167-01"].reassigned is False
    assert by_ticket["T-60167-02"].query_cycle == "station/h;3"
    assert by_ticket["T-60167-02"].query_bare == "station/h"
    assert by_ticket["T-60167-02"].reassigned is False
    t3 = by_ticket["T-60167-03"]
    assert t3.reassigned is True
    assert t3.target_path == "station_s2/h"
    assert t3.target_cycle == 1
    assert t3.choice_label == "allowed:RTE-60167-A"

    # 零改派方案（T3 坚持原串）必须因坐标碰撞不可行
    original_option = next(o for o in options if o.option_id == "plan-01")
    assert not original_option.feasible
    assert any("路径与周期冲突" in reason for reason in original_option.infeasible_reasons)


def test_strict_refusal_reports_equal_size_path_cycle_conflict(tmp_path):
    task_root = _materialize_task(tmp_path)
    dist = tmp_path / "dist"
    report = pipeline.run_strict_conflict(task_root, dist)

    conflict = report["conflict"]
    assert conflict["error"] == "PathCycleConflict"
    assert conflict["coordinate"]["query"] == "station/h;1"
    claimant_tickets = {c["ticket_id"] for c in conflict["claimants"]}
    assert claimant_tickets == {"T-60167-01", "T-60167-03"}

    c1 = next(c for c in conflict["claimants"] if c["ticket_id"] == "T-60167-01")
    c3 = next(c for c in conflict["claimants"] if c["ticket_id"] == "T-60167-03")
    # 同构夹具：两侧解压正文等长，但 sha256 不同
    assert c1["body_bytes"] == c3["body_bytes"] > 0
    assert c1["body_sha256"] != c3["body_sha256"]
    assert "正文大小相同" in report["printed_message"] or "大小相同" in report["size_independence_note"]

    # 严格模式不产出合库，只留冲突证据
    assert not (dist / "merged_instrument_library.root").exists()
    assert (dist / "strict_conflict_report.json").exists()
    assert (dist / "strict_conflict_output.txt").exists()

    # 直接调用规划器同样抛结构化异常
    tickets = load_tickets(task_root / "inputs" / "tickets.json")
    with pytest.raises(PathCycleConflict) as excinfo:
        select_shipment(tickets, refuse_reassignment={"T-60167-03"})
    assert excinfo.value.coordinate[1:] == ("station/h", 1)


def test_end_to_end_shipment_and_independent_verification(tmp_path):
    task_root = _materialize_task(tmp_path)
    dist = tmp_path / "dist"

    manifest = pipeline.run_shipment(task_root, dist)
    library = dist / "merged_instrument_library.root"
    archive = dist / "approved_bodies.tar.gz"
    checklist = dist / "checklist.csv"
    assert library.exists() and archive.exists() and checklist.exists()

    # 独立校验引擎（全新进程逻辑入口，同包但重新打开所有产物）
    report = verify_mod.run_verification(task_root, dist)
    failed = [c for c in report["checks"] if not c["passed"]]
    assert report["overall_passed"] is True, json.dumps(failed, ensure_ascii=False, indent=2)

    # 用最直接的 Uproot 调用复核题面三条票与未授权坐标
    with uproot.open(str(library)) as lib:
        assert _marker(lib["station/h;1"]) == 11
        assert _marker(lib["station/h;3"]) == 33
        assert _marker(lib["station/h"]) == 33
        assert _marker(lib["station_s2/h;1"]) == 44
        with pytest.raises(uproot.KeyInFileError):
            lib["station/h;2"]

    # 核对清单三行且坐标真实
    import csv

    with open(checklist, encoding="utf-8", newline="") as handle:
        rows = {row["ticket_id"]: row for row in csv.DictReader(handle)}
    assert set(rows) == {"T-60167-01", "T-60167-02", "T-60167-03"}
    assert rows["T-60167-01"]["target_path"] == "station/h"
    assert rows["T-60167-01"]["target_cycle"] == "1"
    assert rows["T-60167-02"]["target_cycle"] == "3"
    assert rows["T-60167-02"]["bare_resolves_to_cycle"] == "3"
    assert rows["T-60167-03"]["target_path"] == "station_s2/h"
    assert rows["T-60167-03"]["reassigned"] == "yes"

    # 清单 JSON 记录了多方案与最少改派结论
    options = manifest["plan_selection"]["options"]
    assert manifest["plan_selection"]["minimum_reassignment_tickets"] == 1
    assert sum(1 for o in options if o["feasible"]) == 3


def test_archive_contains_verbatim_bodies_and_embedded_library(tmp_path):
    task_root = _materialize_task(tmp_path)
    dist = tmp_path / "dist"
    pipeline.run_shipment(task_root, dist)

    import tarfile

    archive = dist / "approved_bodies.tar.gz"
    with tarfile.open(str(archive), "r:gz") as tar:
        names = tar.getnames()
        assert "bodies/APP-001.body" in names
        assert "bodies/APP-001.payload" in names
        assert "bodies/APP-002.body" in names
        assert "bodies/APP-003.body" in names
        assert "library/merged_instrument_library.root" in names
        assert "checklist.csv" in names and "manifest.json" in names

        embedded = tar.extractfile("library/merged_instrument_library.root").read()
    embedded_path = tmp_path / "embedded.root"
    embedded_path.write_bytes(embedded)
    with uproot.open(str(embedded_path)) as lib:
        assert _marker(lib["station/h;1"]) == 11
        assert _marker(lib["station/h"]) == 33
        assert _marker(lib["station_s2/h;1"]) == 44
        with pytest.raises(uproot.KeyInFileError):
            lib["station/h;2"]
