"""Runs the end-to-end inbound batch-release sample scenarios under pytest.

These are the same deterministic acceptance checks that
``python run_batch_acceptance.py`` executes; each scenario builds its own real
temp workspace with A/B/C locks, the A symlink alias and the release pointer.
"""

from __future__ import annotations

from pathlib import Path

from samples.batch_release.scenarios import (
    run_scenario_1,
    run_scenario_2,
    run_scenario_3,
)


def test_scenario_1_basic_ab_alias_fork_and_timeout(tmp_path: Path) -> None:
    report = run_scenario_1(tmp_path / "accept")
    assert report.ok, report.failure_text()


def test_scenario_2_overlapping_abc_publish_fork_and_work_order(tmp_path: Path) -> None:
    report = run_scenario_2(tmp_path / "accept")
    assert report.ok, report.failure_text()


def test_scenario_3_failures_preserve_pointer_and_idempotent_orders(tmp_path: Path) -> None:
    report = run_scenario_3(tmp_path / "accept")
    assert report.ok, report.failure_text()
