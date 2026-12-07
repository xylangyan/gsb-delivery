"""Tests for the range-registered long archive, isolation, demo and CLI entry."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from reconcile.archive import LongArchive, load_case_file
from reconcile.demo import DemoRunner
from reconcile.engine import solve
from reconcile.scenario import (
    ALPHA_SHIFT,
    ARCHIVE_DIR,
    BETA_SHIFT,
    GAMMA_SHIFT,
    OTHER_KEY,
    TASK_KEY,
)

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def archive() -> LongArchive:
    if not (ARCHIVE_DIR / "index.json").exists():
        pytest.skip("generated long-archive fixtures missing; run scripts/build_fixtures.py")
    return LongArchive.load(ARCHIVE_DIR)


def test_index_registers_three_independent_scopes(archive):
    scopes = archive.scopes()
    assert (TASK_KEY, ALPHA_SHIFT) in scopes
    assert (TASK_KEY, GAMMA_SHIFT) in scopes
    assert (OTHER_KEY, BETA_SHIFT) in scopes
    assert len(scopes) >= 3


def test_registered_ranges_point_at_exact_records(archive):
    spec = archive.scope_spec(TASK_KEY, ALPHA_SHIFT)
    for range_obj in spec["receipt_ranges"]:
        record = archive.read_range_record(range_obj)
        assert record["rid"] == range_obj["rid"]
        assert record["business_key"] == TASK_KEY
    for range_obj in spec["point_ranges"]:
        record = archive.read_range_record(range_obj)
        assert record["device"] == range_obj["device"]
        assert record["pid"] == range_obj["pid"]


def test_alpha_receipts_read_from_real_bson_stream_ms_only(archive):
    bundle = archive.load_bundle(TASK_KEY, ALPHA_SHIFT, from_bson_receipts=True)
    assert [r.bson_ms for r in bundle.ordered_receipts] == [0, 1, 1, 2]
    assert all(r.source.startswith("bson:") for r in bundle.receipts)
    # The BSON file itself was written by the vendored bson codec and decodes.
    data = (ARCHIVE_DIR / "old_receipts.bson").read_bytes()
    from reconcile.timebase import iter_bson_stream
    docs = list(iter_bson_stream(data))
    assert len(docs) == 4
    assert [doc["receipt_no"] for _off, _len, doc in docs] == ["R1", "R2", "R3", "R4"]


def test_range_jsonl_receipts_match_bson_ms(archive):
    jsonl_bundle = archive.load_bundle(TASK_KEY, ALPHA_SHIFT, from_bson_receipts=False)
    bson_bundle = archive.load_bundle(TASK_KEY, ALPHA_SHIFT, from_bson_receipts=True)
    assert [r.bson_ms for r in jsonl_bundle.ordered_receipts] == \
           [r.bson_ms for r in bson_bundle.ordered_receipts]


def test_unrelated_devices_and_shifts_do_not_change_alpha(archive):
    alpha = archive.load_bundle(TASK_KEY, ALPHA_SHIFT)
    result = solve(alpha, [])
    assert len(result.worlds) == 4
    for world in result.worlds:
        assert set(world.calibration) == {"jia", "yi"}
        assert all(not ref.startswith("bing/") for ref in world.assignment.values())

    gamma = archive.load_bundle(TASK_KEY, GAMMA_SHIFT)
    gamma_result = solve(gamma, [])
    assert len(gamma_result.worlds) == 2
    assert all(set(w.calibration) == {"ding"} for w in gamma_result.worlds)

    beta = archive.load_bundle(OTHER_KEY, BETA_SHIFT)
    beta_result = solve(beta, [])
    assert len(beta_result.worlds) == 2
    assert all(set(w.calibration) == {"bing"} for w in beta_result.worlds)


def test_standalone_case_files_load():
    case = load_case_file(ROOT / "data" / "cases" / "small_shift.json")
    assert case.business_key == TASK_KEY
    assert len(case.receipts) == 4 and len(case.devices) == 2
    single = load_case_file(ROOT / "data" / "cases" / "single_device.json")
    assert len(single.receipts) == 2 and single.devices[0].did == "ding"


def test_demo_runner_all_checks_pass_and_writes_reports(tmp_path):
    runner = DemoRunner(root=ROOT, out_dir=tmp_path)
    outcome = runner.run()
    summary = outcome["checks"]
    assert summary["failed"] == [], json.dumps(summary["failed"], ensure_ascii=False)
    assert summary["passed"] == summary["total_checks"]
    assert (tmp_path / "gsb1109-62277-demo.txt").exists()
    payload = json.loads((tmp_path / "gsb1109-62277-result.json").read_text(encoding="utf-8"))
    stage_ids = [stage["stage"] for stage in payload["stages"]]
    assert "4" in stage_ids  # T1+T2 unique stage
    statements = list((tmp_path / "statements").glob("*.txt"))
    assert any("alpha-final" in p.name for p in statements)
    assert sum("gamma" in p.name for p in statements) == 2


def test_cli_demo_entry_subprocess():
    proc = subprocess.run(
        [sys.executable, "-m", "reconcile", "demo", "--print-report"],
        cwd=ROOT, capture_output=True, text=True, timeout=180,
    )
    assert proc.returncode == 0, proc.stderr
    assert "全部断言通过" in proc.stdout
    assert "第二收件=甲501、第三收件=乙1499" in proc.stdout or \
           "第2件 R2" in proc.stdout


def test_cli_run_with_evidence_writes_json(tmp_path):
    out_json = tmp_path / "result.json"
    proc = subprocess.run(
        [sys.executable, "-m", "reconcile", "run",
         "--case", str(ROOT / "data" / "cases" / "small_shift.json"),
         "--evidence", str(ROOT / "data" / "evidence" / "t1_t2.json"),
         "--gap", "R2:R3", "--json-out", str(out_json)],
        cwd=ROOT, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert payload["summary"]["feasible_world_count"] == 1
    assert payload["summary"]["determined_assignment"] == {
        "R1": "yi/p499", "R2": "jia/p501", "R3": "yi/p1499", "R4": "jia/p1501"}


def test_shell_wrapper_entry():
    wrapper = ROOT / "scripts" / "reconcile"
    assert wrapper.stat().st_mode & 0o111
    proc = subprocess.run([str(wrapper), "archive-list"], cwd=ROOT,
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    assert "alpha-four-receipts" in proc.stdout
