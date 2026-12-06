"""Pytest entry for the cold-backup archive scenario.

The executable specification lives in ``verify_cold_archive.py``; this module
runs the whole staged scenario against pytest's ``tmp_path`` local object
storage double and fails on any unsatisfied check.
"""

from pathlib import Path

import pytest

from verify_cold_archive import EXPECTED_ORDER, build_fixtures, run_all_checks


def test_full_cold_archive_scenario(tmp_path: Path) -> None:
    report = run_all_checks(tmp_path)
    failed = [check for check in report.checks if not check.ok]
    assert not failed, "\n".join(f"{check.name}: {check.detail}" for check in failed)
    # The scenario is deliberately broad: planning gates, happy release, two
    # idempotent recoveries per fault mode and the mutation block.
    assert len(report.checks) >= 80
    assert report.outcomes["release"].status == "published"
    assert report.outcomes["release"].member_order == EXPECTED_ORDER
    assert report.outcomes["mutation"].status == "failed_verification"
    assert all(
        rec.status == "adopted_committed"
        for rec in report.recoveries["recover-lost"]
    )
    assert all(
        rec.status == "adopted_committed"
        for rec in report.recoveries["recover-late"]
    )
    assert report.recoveries["mutation"][0].status == "blocked"


def test_fixture_planning_cost_selection() -> None:
    from cold_archive.planner import Planner

    fixtures = build_fixtures()
    planner = Planner(fixtures.authority, fixtures.pool)
    accepted, rejected = planner.plan(fixtures.volume, fixtures.requests)
    by_name = {member.name: member for member in accepted}

    assert [member.name for member in accepted] == EXPECTED_ORDER
    assert by_name["AB"].proof_ids == ["proof-v2-[0,2)-review"]
    assert by_name["DEF"].proof_ids == ["proof-v2-[3,6)-tail-cheap"]
    assert by_name["TAIL-REF"].via_reference == "DEF"
    assert {rejection.name: rejection.code for rejection in rejected} == {
        "OLD-PROOF": "VERSION_MISMATCH",
        "SPLICE-ABCD": "OVERHANG",
        "SPLICE-DEF": "OVERLAPPING_SLICE",
        "UNION-OVERLAP": "OVERLAPPING_SLICES",
    }


if __name__ == "__main__":  # pragma: no cover
    pytest.main([__file__, "-v"])
