"""Acceptance tests for the GSB1109-PERSONAL-63327 revision ledger.

These tests encode every invariant in the story:

* SQL NULL (A) and the MySQL zero date (B's original ``0000-00-00``) stay
  distinct and the zero-date anomaly survives in history;
* B's later, higher-revision correction to the 6th projects to exactly one
  item on the 6th together with C on the 7th, while A stays explicit
  source-NULL pending;
* resume position is reconciled with actually obtained receipts, so a partial
  read (B correction only, next page not fetched) is restart-safe: B is not
  duplicated and the same-day sibling row is not skipped;
* two revisions sharing one displayed date remain auditable and the confirmed
  edition is resolvable after reopen.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from pymysql import converters as pymysql_converters

from revision_ledger import (
    ZERO_DATE,
    DateProvenance,
    LedgerStore,
    ReconciliationEngine,
    ScriptedSource,
    legacy_cleanse,
    legacy_forward_cursor_skips_earlier_correction,
    parse_source_date,
    run_canonical_scenario,
)
from revision_ledger.model import Page, SourceRevision
from revision_ledger.scenario import DAY_6, DAY_7, story_pages

REPO_ROOT = Path(__file__).resolve().parents[2]


def revision(key, revision, date_value, *, seq=0, **kwargs):
    return SourceRevision(
        key=key, revision=revision, date_value=date_value, seq=seq, **kwargs
    )


class TestDateProvenance:
    def test_sql_null_and_mysql_zero_date_are_distinct_states(self):
        null_date = parse_source_date(None)
        zero_date = parse_source_date(ZERO_DATE)

        assert null_date.kind is DateProvenance.SQL_NULL
        assert null_date.raw is None
        assert null_date.day is None
        assert null_date.is_null

        assert zero_date.kind is DateProvenance.MYSQL_ZERO_DATE
        assert zero_date.raw == ZERO_DATE
        assert zero_date.day is None
        assert zero_date.is_zero_date

        assert null_date.kind != zero_date.kind
        assert parse_source_date(ZERO_DATE).raw is not None

    @pytest.mark.parametrize(
        "value",
        [ZERO_DATE.encode("ascii"), b"0000-00-00 00:00:00", "0000-00-00 00:00:00"],
    )
    def test_zero_date_variants_keep_raw_anomaly(self, value):
        classified = parse_source_date(value)
        assert classified.kind is DateProvenance.MYSQL_ZERO_DATE
        assert classified.day is None

    def test_valid_dates_and_illegal_values_are_handled_without_rewrite(self):
        valid = parse_source_date("2026-12-06")
        assert valid.kind is DateProvenance.VALID_DATE
        assert valid.day == DAY_6
        assert valid.raw == "2026-12-06"

        illegal = parse_source_date("2007-02-31")
        assert illegal.kind is DateProvenance.UNPARSED
        assert illegal.raw == "2007-02-31"
        assert illegal.day is None

    def test_pymysql_converter_semantics_match_the_classification(self):
        # PyMySQL returns the zero date as the raw string (it is an illegal
        # calendar date and convert_date falls back to the original text).
        assert pymysql_converters.convert_date(ZERO_DATE) == ZERO_DATE
        assert pymysql_converters.convert_date(ZERO_DATE.encode()) == ZERO_DATE

        # A SQL NULL column value reaches the row decoder as Python None.
        assert parse_source_date(None).kind is DateProvenance.SQL_NULL
        assert (
            parse_source_date(pymysql_converters.convert_date(ZERO_DATE)).kind
            is DateProvenance.MYSQL_ZERO_DATE
        )


class TestLegacyMaxBusinessDayCursor:
    def test_old_cleanse_conflates_null_and_zero_and_picks_max_day(self):
        rows = [
            revision("A", 1, None, seq=1),
            revision("B", 1, ZERO_DATE, seq=2),
            revision("C", 1, DAY_7, seq=3),
        ]
        result = legacy_cleanse(rows)

        assert result.unknown_keys == ["A", "B"]
        assert result.unknown_raw == {"A": None, "B": ZERO_DATE}
        assert result.resume_business_day == DAY_7
        assert result.by_day == {DAY_7: ["C"]}

    def test_max_day_cursor_skips_the_earlier_correction(self):
        initial = [
            revision("A", 1, None),
            revision("B", 1, ZERO_DATE),
            revision("C", 1, DAY_7),
        ]
        correction = revision("B", 2, DAY_6)

        assert legacy_forward_cursor_skips_earlier_correction(initial, correction)

        baseline = legacy_cleanse(initial)
        cursor_day = baseline.resume_business_day
        correction_day = parse_source_date(correction.date_value).day
        assert correction_day <= cursor_day


class TestAbcCoreProjection:
    def test_correction_projects_one_item_on_day_six_and_c_on_day_seven(self):
        store = LedgerStore(":memory:")
        source = ScriptedSource(story_pages(), scope="originals")
        engine = ReconciliationEngine(store, source, scope="originals")

        first = engine.run(max_pages=1)
        assert first.newly_applied == ["A@1", "B@1", "C@1"]

        partial = engine.run(max_pages=1)
        assert partial.newly_applied == ["B@2"]

        resumed = engine.resume()
        assert [receipt["page_token"] for receipt in resumed.receipts] == [
            "page-sibling",
            "page-final",
        ]

        ledger = engine.official_ledger(keys=["A", "B", "C"])
        assert [item["key"] for item in ledger["by_day"][DAY_6]] == ["B"]
        assert ledger["by_day"][DAY_6][0]["revision"] == 2
        assert [item["key"] for item in ledger["by_day"][DAY_7]] == ["C"]
        assert [item["key"] for item in ledger["source_null_pending"]] == ["A"]
        assert ledger["zero_date_anomalies"] == []
        store.close()

    def test_b_zero_date_survives_in_append_only_history_and_old_report(self):
        store = LedgerStore(":memory:")
        engine = ReconciliationEngine(
            store, ScriptedSource(story_pages(), scope="originals"), scope="originals"
        )
        engine.run(max_pages=1)
        old_report = engine.old_report()
        engine.run(max_pages=1)
        engine.resume()

        b_history = engine.history("B")
        assert [row["revision"] for row in b_history] == [1, 2]
        assert b_history[0]["date_kind"] == "mysql_zero_date"
        assert b_history[0]["date_raw"] == ZERO_DATE
        assert b_history[0]["raw_date"] == ZERO_DATE
        assert b_history[1]["business_day"] == DAY_6

        old_b = old_report["records"]["B"]
        assert old_b[0]["date_raw"] == ZERO_DATE
        assert all(row["date_kind"] != "sql_null" for row in old_b)
        store.close()


class TestRestartAndReceiptCheckpoint:
    def test_partial_read_reopen_is_idempotent_and_keeps_same_day_sibling(
        self, tmp_path: Path
    ):
        db_path = tmp_path / "story.sqlite"

        # Session 1: the original page only.
        store_one = LedgerStore(db_path)
        engine_one = ReconciliationEngine(
            store_one,
            ScriptedSource(story_pages(), scope="originals"),
            scope="originals",
        )
        engine_one.run(max_pages=1)
        engine_one.close()

        # Session 2: the correction read pulls only B's revision page.
        store_two = LedgerStore(db_path)
        engine_two = ReconciliationEngine(
            store_two,
            ScriptedSource(story_pages(), scope="originals"),
            scope="originals",
        )
        partial = engine_two.run(max_pages=1)
        assert partial.newly_applied == ["B@2"]
        assert partial.final_position.next_token == "page-sibling"
        assert store_two.events_for_identity("originals", "B@2")
        engine_two.close()

        # Session 3: a brand-new process/engine reopens the durable ledger.
        store_three = LedgerStore(db_path)
        source_three = ScriptedSource(story_pages(), scope="originals")
        engine_three = ReconciliationEngine(
            store_three, source_three, scope="originals"
        )
        resumed = engine_three.resume()

        assert source_three.fetch_log == ["page-sibling", "page-final"]
        assert resumed.pages_fetched == 2
        ledger = engine_three.official_ledger()
        assert [item["key"] for item in ledger["by_day"][DAY_6]] == ["B", "E"]
        assert len(store_three.events_for_identity("originals", "B@2")) == 1
        assert len(store_three.list_versions("originals", "B")) == 2

        # Session 4: reopening an exhausted stream performs no reads/writes.
        source_four = ScriptedSource(story_pages(), scope="originals")
        engine_four = ReconciliationEngine(store_three, source_four, scope="originals")
        replay = engine_four.resume()
        assert replay.pages_fetched == 0
        assert source_four.fetch_log == []
        assert store_three.event_count("originals") == 6
        engine_four.close()

    def test_checkpoint_is_rebuilt_from_latest_receipt_when_checkpoint_lost(
        self, tmp_path: Path
    ):
        db_path = tmp_path / "story.sqlite"
        store = LedgerStore(db_path)
        engine = ReconciliationEngine(
            store, ScriptedSource(story_pages(), scope="originals"), scope="originals"
        )
        # Two pages from a fresh start: the initial A/B/C page and the
        # B-correction page.  The next page (same-day sibling E) was not read.
        engine.run(max_pages=2)
        assert engine.reconcile_position().next_token == "page-sibling"
        engine.close()

        # Simulate a lost/corrupt checkpoint while receipts remain durable.
        repair_store = LedgerStore(db_path)
        repair_store.clear_checkpoint("originals")
        repair_store.close()

        reopen_store = LedgerStore(db_path)
        source = ScriptedSource(story_pages(), scope="originals")
        reopen_engine = ReconciliationEngine(reopen_store, source, scope="originals")
        position = reopen_engine.reconcile_position()
        assert position.source == "receipt_reconciled"
        assert position.next_token == "page-sibling"

        run = reopen_engine.resume()
        assert source.fetch_log == ["page-sibling", "page-final"]
        assert run.newly_applied == ["E@1", "F@1"]
        reopen_engine.close()

    def test_replaying_the_same_page_twice_applies_nothing_new(self):
        store = LedgerStore(":memory:")
        engine = ReconciliationEngine(store, ScriptedSource([]), scope="originals")
        page = Page(
            page_no=1,
            token="only",
            rows=(revision("B", 2, DAY_6),),
            next_token=None,
            has_next=False,
        )
        first = engine.ingest_page(page)
        second = engine.ingest_page(page)

        assert first.newly_applied == ["B@2"]
        assert second.newly_applied == []
        assert second.already_present == ["B@2"]
        assert len(store.list_versions("originals", "B")) == 1
        assert len(store.events_for_identity("originals", "B@2")) == 1
        store.close()


class TestSameDayTwinRevisions:
    def test_confirmed_edition_is_resolvable_after_reopen(self, tmp_path: Path):
        db_path = tmp_path / "twins.sqlite"
        rows = [
            revision("D", 1, DAY_6, seq=1),
            revision(
                "D",
                2,
                DAY_6,
                seq=2,
                confirmation_id="CONF-D-R2",
                confirmed_by="reviewer",
            ),
        ]
        store = LedgerStore(db_path)
        engine = ReconciliationEngine(
            store, ScriptedSource([rows], scope="twins", page_size=2), scope="twins"
        )
        engine.run()
        store.confirm_version(
            scope="twins",
            record_key="D",
            revision=2,
            confirmation_id="CONF-D-R2",
            confirmed_by="reviewer",
            confirmed_at="2026-12-12T10:00:00+08:00",
        )
        assert engine.confirmed_version("D")["revision"] == 2
        assert [row["revision"] for row in engine.versions_on_day(DAY_6)] == [1, 2]
        engine.close()

        audit_store = LedgerStore(db_path)
        audit = ReconciliationEngine(audit_store, ScriptedSource([]), scope="twins")
        confirmed = audit.confirmed_version("D")
        assert confirmed["revision"] == 2
        assert confirmed["confirmation_id"] == "CONF-D-R2"
        assert len(audit.versions_on_day(DAY_6)) == 2
        audit.close()


class TestCanonicalScenarioAndCli:
    def test_run_canonical_scenario_reports_all_checks_passing(self, tmp_path: Path):
        report = run_canonical_scenario(tmp_path)
        assert report["ok"] is True
        assert report["task_id"] == "GSB1109-PERSONAL-63327"
        assert all(report["checks"].values()), report["checks"]
        assert (tmp_path / "report.json").exists()
        assert (tmp_path / "old-report.json").exists()
        assert (tmp_path / "story-ledger.sqlite").exists()
        assert (tmp_path / "same-day-twins.sqlite").exists()

        written = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
        assert written["ok"] is True
        assert written["summary"]["twins_confirmed_revision"] == 2

    def test_cli_scenario_command_exits_zero_and_writes_report(self, tmp_path: Path):
        workdir = tmp_path / "cli-run"
        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "revision_ledger",
                "scenario",
                "--workdir",
                str(workdir),
                "--quiet",
            ],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
        assert "ok=True" in result.stdout
        report_path = workdir / "report.json"
        assert report_path.exists()
        report = json.loads(report_path.read_text(encoding="utf-8"))
        assert report["ok"] is True
        assert all(report["checks"].values())
