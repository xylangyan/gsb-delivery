"""Tests for the snapshot and incremental delivery ledger."""

# ruff: noqa: S106

from __future__ import annotations

import json

import pytest

from graphql.delivery import DeliveryLedger


@pytest.fixture
def ledger(tmp_path):
    ledger = DeliveryLedger(str(tmp_path / "delivery.sqlite3"))
    yield ledger
    ledger.close()


def seed_old_items(ledger: DeliveryLedger) -> None:
    for item_id in ("old/A1", "old/A2", "old/A3", "old/A5"):
        ledger.present_item(item_id)


def item_states(ledger: DeliveryLedger) -> dict[str, tuple]:
    return {
        row["item_id"]: (
            row["canonical_id"],
            row["location"],
            row["status"],
            row["reason"],
            row["manifest_id"],
            row["generation"],
        )
        for row in ledger.connection.execute(
            "SELECT * FROM items ORDER BY item_id"
        ).fetchall()
    }


def test_complete_inventory_retires_missing_items(ledger):
    seed_old_items(ledger)
    ledger.present_item("current/A1")

    ledger.start_manifest("full", "old/", 41)
    ledger.observe_page("full", 1, ["current/A1"], next_page_token="page-2")
    ledger.observe_page("full", 2, ["old/A3"], is_last=True)

    completion = ledger.complete_manifest("full")

    assert completion
    assert set(completion.retired) == {"old/A1", "old/A2", "old/A5"}
    states = item_states(ledger)
    assert states["old/A1"][2:] == ("retired", "absent", "full", 1)
    assert states["old/A2"][2:] == ("retired", "absent", "full", 1)
    assert states["old/A5"][2:] == ("retired", "absent", "full", 1)
    assert states["old/A3"][2:] == ("active", None, None, 1)
    assert states["current/A1"][2:] == ("active", None, None, 1)
    assert ledger.manifest_status("full")["can_complete"] is True


def test_coverage_is_scoped_to_the_manifest_prefix(ledger):
    seed_old_items(ledger)
    ledger.present_item("current/A1")
    ledger.present_item("current/A9")

    ledger.start_manifest("full", "old/", 41)
    ledger.observe_page("full", 1, ["current/A1"], next_page_token="page-2")
    ledger.observe_page("full", 2, ["old/A3"], is_last=True)
    assert ledger.complete_manifest("full")

    # A withdrawal outside the covered prefix still applies.
    result = ledger.apply_notification("7", 7, "withdraw", "current/A9", "current/")
    assert result["disposition"] == "effective"
    states = item_states(ledger)
    assert states["current/A9"][2] == "retired"
    assert states["current/A9"][3] == "withdrawal"


def test_covered_old_replay_and_new_add(ledger):
    seed_old_items(ledger)
    ledger.present_item("current/A1")
    ledger.declare_identity("old/A1", "current/A1")

    ledger.apply_notification("A2", 40, "withdraw", "old/A2", "old/")
    ledger.start_manifest("full", "old/", 41)
    ledger.observe_page("full", 1, ["current/A1"], next_page_token="page-2")
    ledger.observe_page("full", 2, ["old/A3"], is_last=True)
    assert ledger.complete_manifest("full")

    covered = ledger.apply_notification("41", 41, "withdraw", "old/A3", "old/")
    assert covered["disposition"] == "covered_by_full_manifest"
    assert not covered["effective"]

    added = ledger.apply_notification("42", 42, "add", "A4", "current/")
    assert added["disposition"] == "effective"
    states = item_states(ledger)
    assert states["old/A3"][2] == "active"
    assert states["A4"][2:] == ("active", None, None, 1)


def test_explicit_withdrawal_applies_immediately(ledger):
    seed_old_items(ledger)
    ledger.start_manifest("cached", "old/", None)
    ledger.observe_page("cached", 1, ["current/A1"], next_page_token="page-2")

    result = ledger.apply_notification("A2", 40, "withdraw", "old/A2", "old/")
    assert result["disposition"] == "effective"
    states = item_states(ledger)
    assert states["old/A2"][2:] == ("retired", "withdrawal", None, 2)
    # The incomplete manifest must not retire anything.
    assert states["old/A1"][2] == "active"
    assert states["old/A3"][2] == "active"


def test_manifest_replay_is_idempotent(ledger):
    seed_old_items(ledger)
    ledger.start_manifest("m", "old/", 41)
    ledger.observe_page("m", 1, ["old/A3"], is_last=True)
    assert ledger.complete_manifest("m")

    journal_count = ledger.connection.execute(
        "SELECT COUNT(*) FROM journal"
    ).fetchone()[0]
    replay = ledger.complete_manifest("m")
    again = ledger.start_manifest("m", "old/", 41)
    page = ledger.observe_page("m", 1, ["old/A3"], is_last=True)

    assert replay
    assert not again
    assert not page
    assert (
        ledger.connection.execute("SELECT COUNT(*) FROM journal").fetchone()[0]
        == journal_count
    )


def test_migration_counts_once_under_repeated_declarations(ledger):
    seed_old_items(ledger)
    ledger.present_item("current/A1")

    assert ledger.declare_identity("old/A1", "current/A1")
    assert not ledger.declare_identity("old/A1", "current/A1")

    states = item_states(ledger)
    assert states["old/A1"][0] == "current/A1"
    assert states["old/A1"][2:] == ("retired", "migrated", None, 2)
    assert states["current/A1"][2:] == ("active", None, None, 1)
    assert ledger.connection.execute("SELECT COUNT(*) FROM aliases").fetchone()[0] == 1


def test_missing_page_and_missing_last_page_block_completion(ledger):
    seed_old_items(ledger)
    ledger.present_item("current/A1")

    ledger.start_manifest("m", "old/")
    ledger.observe_page("m", 1, ["current/A1"], next_page_token="p2")
    ledger.observe_page("m", 3, ["old/A3"], is_last=True)
    ledger.start_manifest("n", "old/")
    ledger.observe_page("n", 1, ["current/A1"], is_last=True)

    blocked = ledger.complete_manifest("m")
    undeclared = ledger.complete_manifest("n")

    assert not blocked
    assert blocked.reason == "coverage_not_declared"
    assert not undeclared
    assert undeclared.reason == "coverage_not_declared"
    assert all(state[2] == "active" for state in item_states(ledger).values())


def test_partial_manifest_cannot_become_complete(ledger):
    seed_old_items(ledger)
    ledger.start_manifest("m", "old/", 41)
    ledger.observe_page("m", 1, ["old/A3"], next_page_token="p2")

    completion = ledger.complete_manifest("m")

    assert not completion
    assert completion.reason == "manifest_last_page_not_observed"
    assert ledger.manifest_status("m")["can_complete"] is False


def test_cached_first_page_never_completes(ledger):
    seed_old_items(ledger)
    ledger.start_manifest("cached", "old/", None)
    ledger.observe_page("cached", 1, ["current/A1"], next_page_token="page-2")

    completion = ledger.complete_manifest("cached")

    assert not completion
    assert completion.reason == "coverage_not_declared"
    assert all(state[2] == "active" for state in item_states(ledger).values())


def test_wipeout_of_a_whole_prefix(ledger):
    seed_old_items(ledger)
    ledger.start_manifest("m", "old/", 41)
    ledger.observe_page("m", 1, [], next_page_token="p2")
    ledger.observe_page("m", 2, [], is_last=True)

    completion = ledger.complete_manifest("m")

    assert completion
    assert set(completion.retired) == {"old/A1", "old/A2", "old/A3", "old/A5"}
    assert all(
        state[2:] == ("retired", "absent", "m", 1)
        for state in item_states(ledger).values()
    )


def test_reappearing_item_is_restored(ledger):
    seed_old_items(ledger)
    # A legacy complete snapshot that predates stored pages and coverage.
    ledger.start_manifest("stale", "old/", None, coverage_declared=True)
    ledger.connection.execute(
        "UPDATE manifests SET state = 'complete', last_page = 1 WHERE"
        " manifest_id = 'stale'"
    )

    ledger.start_manifest("fresh", "old/", 42)
    ledger.observe_page("fresh", 1, ["old/A3"], is_last=True)
    completion = ledger.complete_manifest("fresh")

    assert completion
    assert set(completion.retired) == {"old/A1", "old/A2", "old/A5"}
    states = item_states(ledger)
    assert states["old/A3"][2:] == ("active", None, None, 2)
    assert states["old/A3"][5] == 2


def test_crash_after_read_redelivers_once(ledger):
    ledger.present_item("old/A5")
    feed = [
        {
            "notification_id": "41",
            "sequence": 41,
            "kind": "withdraw",
            "item_id": "old/A5",
            "source_dir": "old/",
        },
        {
            "notification_id": "42",
            "sequence": 42,
            "kind": "add",
            "item_id": "A4",
            "source_dir": "current/",
        },
    ]
    ledger.consume_notifications(feed)
    # Simulate a crash after the read but before the checkpoint was acknowledged.
    ledger.set_cursor("catalog", 0)
    again = ledger.consume_notifications(feed)

    assert [result["replayed"] for result in again] == [True, True]
    assert ledger.cursor("catalog") == 42
    states = item_states(ledger)
    assert states["old/A5"][2:] == ("retired", "withdrawal", None, 2)
    assert states["A4"][2:] == ("active", None, None, 1)
    intake_count = ledger.connection.execute(
        "SELECT COUNT(*) FROM intake_ledger"
    ).fetchone()[0]
    assert intake_count == 2


def test_operator_view_reports_own_provenance(ledger):
    seed_old_items(ledger)
    ledger.present_item("current/A1")
    ledger.declare_identity("old/A1", "current/A1")
    ledger.apply_notification("A2", 40, "withdraw", "old/A2", "old/")
    ledger.start_manifest("full", "old/", 41)
    ledger.observe_page("full", 1, ["current/A1"], next_page_token="page-2")
    ledger.observe_page("full", 2, ["old/A3"], is_last=True)
    assert ledger.complete_manifest("full")
    ledger.apply_notification("42", 42, "add", "A4", "current/")

    status = ledger.status()
    json.dumps(status)
    provenance = status["provenance"]
    assert "current/A1" in provenance["snapshot"]
    assert "old/A3" in provenance["snapshot"]
    assert "old/A5" in provenance["snapshot"]
    assert "A4" in provenance["incremental"]
    assert "old/A2" in provenance["incremental"]
    assert status["segments"]["old/"]["snapshot"] == ["old/A3", "old/A5"]
    assert status["segments"]["current/"]["incremental"] == ["A4"]


def test_status_is_json_serialisable(ledger):
    seed_old_items(ledger)
    ledger.present_item("current/A1")
    ledger.start_manifest("full", "old/", 41)
    ledger.observe_page("full", 1, ["current/A1"], next_page_token="page-2")
    ledger.observe_page("full", 2, ["old/A3"], is_last=True)
    ledger.complete_manifest("full")

    status = ledger.status()
    encoded = json.dumps(status)
    assert json.loads(encoded)["counts"]["items"] == 5
    assert status["segments"]["old/"]["snapshot"] == [
        "old/A1",
        "old/A2",
        "old/A3",
        "old/A5",
    ]


def test_lookup_by_region_order_and_status(ledger):
    seed_old_items(ledger)
    ledger.apply_notification("7", 7, "withdraw", "old/A2", "old/")

    rows = ledger.query("old/", "old/A2", "retired")

    assert rows == [{"location": "old/", "item_id": "old/A2", "status": "retired"}]
    assert list(rows[0]) == ["location", "item_id", "status"]
    # A normal read without filters still exposes the same three columns.
    assert list(ledger.query()[0]) == ["location", "item_id", "status"]
    # A failed source switch can re-read the same tuple from the old feed.
    assert ledger.reread("old/", "old/A2", "retired") == rows


def test_snapshot_only_retires_the_items_in_its_own_prefix(ledger):
    seed_old_items(ledger)
    ledger.present_item("current/B1", "current/")

    ledger.start_manifest("old-only", "old/", 41)
    ledger.observe_page("old-only", 1, [], is_last=True)
    assert ledger.complete_manifest("old-only")

    states = item_states(ledger)
    assert states["current/B1"][2] == "active"
    assert states["old/A1"][2] == "retired"


def test_add_inside_a_covered_prefix_is_incremental(ledger):
    seed_old_items(ledger)
    ledger.start_manifest("full", "old/", 41)
    ledger.observe_page("full", 1, ["old/A3"], is_last=True)
    assert ledger.complete_manifest("full")

    ledger.apply_notification("42", 42, "add", "old/A9", "old/")

    provenance = ledger.provenance()
    assert "old/A3" in provenance["snapshot"]
    assert "old/A9" in provenance["incremental"]
    assert "old/A9" not in provenance["snapshot"]
    # Items the snapshot retired as absent stay attributed to it.
    assert "old/A1" in provenance["snapshot"]


def test_snapshot_without_a_watermark_retires_nothing(ledger):
    seed_old_items(ledger)
    ledger.start_manifest("legacy", "old/", None, coverage_declared=True)
    ledger.observe_page("legacy", 1, ["old/A3"], is_last=True)

    completion = ledger.complete_manifest("legacy")

    assert completion
    assert completion.retired == ()
    states = item_states(ledger)
    assert states["old/A1"][2] == "active"
    assert states["old/A2"][2] == "active"
    assert states["old/A3"][2] == "active"
    assert states["old/A5"][2] == "active"


def test_snapshot_without_a_trailing_page_is_not_complete(ledger):
    seed_old_items(ledger)
    ledger.start_manifest("m", "old/", 41)
    ledger.observe_page("m", 1, ["old/A3"], is_last=True, next_page_token="p2")

    completion = ledger.complete_manifest("m")

    assert not completion
    assert completion.reason == "manifest_has_pending_page_token"


def test_conflicting_replay_is_rejected(ledger):
    ledger.present_item("old/A5")
    ledger.apply_notification("41", 41, "withdraw", "old/A5", "old/")

    with pytest.raises(ValueError, match="different content"):
        ledger.apply_notification("41", 41, "add", "old/A5", "old/")
    # The first decision stands.
    assert item_states(ledger)["old/A5"][2] == "retired"


def test_page_cannot_be_added_after_completion(ledger):
    seed_old_items(ledger)
    ledger.start_manifest("m", "old/", 41)
    ledger.observe_page("m", 1, ["old/A3"], is_last=True)
    assert ledger.complete_manifest("m")

    with pytest.raises(ValueError, match="already complete"):
        ledger.observe_page("m", 2, ["old/A1"], is_last=True)


def test_restart_does_not_duplicate_confirmations(tmp_path):
    path = str(tmp_path / "delivery.sqlite3")
    with DeliveryLedger(path) as ledger:
        seed_old_items(ledger)
        ledger.start_manifest("m", "old/", 41)
        ledger.observe_page("m", 1, ["old/A3"], is_last=True)
        assert ledger.complete_manifest("m")

    with DeliveryLedger(path) as ledger:
        again = ledger.complete_manifest("m")
        assert again
        assert again.retired == ()
        assert (
            ledger.connection.execute(
                "SELECT COUNT(*) FROM journal WHERE event = 'manifest_complete'"
            ).fetchone()[0]
            == 1
        )


def test_snapshot_row_with_an_omitted_confirmation_column_keeps_prior_state(ledger):
    ledger.present_item("old/A1", "old/")
    ledger.start_manifest("snap", "old/", 41)

    ledger.observe_page(
        "snap",
        1,
        is_last=True,
        rows=[
            {"item_id": "old/A1", "confirmation": None},
            {"item_id": "old/A2", "confirmation": "confirmed"},
            {"item_id": "old/A9", "confirmation": None},
        ],
    )
    assert ledger.complete_manifest("snap")

    states = item_states(ledger)
    # The omitted column must not clear A1, even though it was absent from
    # the rest of the observed snapshot.
    assert states["old/A1"][2] == "active"
    assert states["old/A2"][2] == "active"
    # A brand new item with an omitted column is simply not observed.
    assert "old/A9" not in states


def test_explicit_withdrawal_from_a_new_snapshot_revokes_the_old_confirmation(ledger):
    ledger.present_item("old/A1", "old/")
    ledger.start_manifest("snap", "old/", 41)
    ledger.observe_page(
        "snap",
        1,
        is_last=True,
        rows=[{"item_id": "old/A1", "confirmation": "withdrawn"}],
    )
    assert ledger.complete_manifest("snap")

    states = item_states(ledger)
    assert states["old/A1"][2:] == ("retired", "withdrawal", None, 2)


def test_a_late_old_notice_does_not_revoke_a_newer_confirmation(ledger):
    ledger.start_manifest("v1", "old/", 41)
    ledger.observe_page("v1", 1, ["old/A1"], is_last=True)
    assert ledger.complete_manifest("v1")

    # A late notification about the covered item is absorbed by the snapshot.
    result = ledger.apply_notification("late-1", 40, "withdraw", "old/A1", "old/")
    assert result["disposition"] == "covered_by_full_manifest"
    assert item_states(ledger)["old/A1"][2] == "active"

    # A new full snapshot can still explicitly revoke it.
    ledger.start_manifest("v2", "old/", 42)
    ledger.observe_page(
        "v2",
        1,
        is_last=True,
        rows=[{"item_id": "old/A1", "confirmation": "withdrawn"}],
    )
    assert ledger.complete_manifest("v2")
    assert item_states(ledger)["old/A1"][2:] == ("retired", "withdrawal", None, 2)


def test_query_by_region_order_and_confirmation_status(ledger):
    ledger.present_item("A/1001", "A/")
    ledger.present_item("B/2001", "B/")
    ledger.apply_notification("9", 9, "withdraw", "B/2001", "B/")

    assert ledger.query("A/", "A/1001", "active") == [
        {"location": "A/", "item_id": "A/1001", "status": "active"}
    ]
    assert ledger.query("B/", "B/2001", "retired") == [
        {"location": "B/", "item_id": "B/2001", "status": "retired"}
    ]
    assert list(ledger.query()[0]) == ["location", "item_id", "status"]


def test_a_snapshot_of_a_new_region_leaves_other_regions_alone(ledger):
    ledger.present_item("A/1001", "A/")
    ledger.present_item("B/2001", "B/")
    ledger.start_manifest("A-snap", "A/", 41)
    ledger.observe_page("A-snap", 1, ["A/1001"], is_last=True)
    assert ledger.complete_manifest("A-snap")

    states = item_states(ledger)
    assert states["A/1001"][2] == "active"
    # Region B still receives its own old feed and is not touched.
    assert states["B/2001"][2] == "active"
    assert (
        ledger.apply_notification("b-1", 42, "withdraw", "B/2001", "B/")["disposition"]
        == "effective"
    )
    assert item_states(ledger)["B/2001"][2] == "retired"


def test_restart_keeps_distinct_regions_and_cursors(tmp_path):
    path = str(tmp_path / "delivery.sqlite3")
    with DeliveryLedger(path) as ledger:
        ledger.present_item("A/1001", "A/")
        ledger.present_item("B/2001", "B/")
        ledger.consume_notifications(
            [
                {
                    "notification_id": "b-1",
                    "sequence": 42,
                    "kind": "withdraw",
                    "item_id": "B/2001",
                    "source_dir": "B/",
                }
            ],
            source="B-feed",
        )

    with DeliveryLedger(path) as ledger:
        assert ledger.cursor("B-feed") == 42
        assert ledger.query("B/", "B/2001", "retired")
        # Re-reading the published daily report is idempotent.
        again = ledger.consume_notifications(
            [
                {
                    "notification_id": "b-1",
                    "sequence": 42,
                    "kind": "withdraw",
                    "item_id": "B/2001",
                    "source_dir": "B/",
                }
            ],
            source="B-feed",
        )
        assert again[0]["replayed"] is True
        assert item_states(ledger)["B/2001"][2] == "retired"
