"""Canonical GSB1109-PERSONAL-63327 scenario.

Runs the full story as executable acceptance checks:

* A is SQL NULL and stays an explicit source-null pending item;
* B is first observed as the MySQL zero date ``0000-00-00`` and later revised
  (larger source revision) to the 6th; its original anomaly remains in the old
  report/history and is never rewritten to SQL NULL;
* C is the 7th; after B's valid correction the named originals project to one
  item on the 6th (B) and one on the 7th (C);
* a read that only obtains B's correction and never fetches the next page is
  resumed from the receipt-backed position: reopening does not duplicate B and
  still ingests the same-day sibling row on the next page;
* two revisions sharing one displayed date remain auditable, and a reader can
  resolve which revision was confirmed.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

from .dates import ZERO_DATE, DateProvenance, parse_source_date
from .engine import (
    ReconciliationEngine,
    legacy_cleanse,
    legacy_forward_cursor_skips_earlier_correction,
)
from .model import Page, SourceRevision
from .source import ScriptedSource
from .store import LedgerStore

TASK_ID = "GSB1109-PERSONAL-63327"
FIXED_TIMESTAMP = "2026-12-12T10:00:00+08:00"

DAY_6 = "2026-12-06"
DAY_7 = "2026-12-07"
DAY_8 = "2026-12-08"


def _clock() -> str:
    return FIXED_TIMESTAMP


def initial_originals() -> list[SourceRevision]:
    """The three original records as first fetched by the old cleaning run."""
    return [
        SourceRevision(
            key="A",
            revision=1,
            date_value=None,
            seq=1,
            payload={"title": "原件 A", "source_column": "biz_date"},
            note="A 的日期在源库中是 SQL NULL",
        ),
        SourceRevision(
            key="B",
            revision=1,
            date_value=ZERO_DATE,
            seq=2,
            payload={"title": "原件 B", "source_column": "biz_date"},
            note="B 的日期是 MySQL 零日期 0000-00-00",
        ),
        SourceRevision(
            key="C",
            revision=1,
            date_value=DAY_7,
            seq=3,
            payload={"title": "原件 C"},
            note="C 的业务日是 7 日",
        ),
    ]


def b_correction() -> SourceRevision:
    return SourceRevision(
        key="B",
        revision=2,
        date_value=DAY_6,
        seq=10,
        payload={
            "title": "原件 B",
            "corrected_from": ZERO_DATE,
            "legal_day": DAY_6,
            "source_revision_token": "SRC-B-REV-0002",
        },
        revision_token="SRC-B-REV-0002",
        note="B 的源修订号变大，合法日期更正为 6 日；正式账曾漏这笔",
    )


def story_pages() -> list[Page]:
    """The unified source page plan spanning the whole story.

    Session 1 ingests only ``page-initial`` (A/B/C as first fetched).  The
    later correction read in session 2 pulls only ``page-b-correction`` and
    never fetches ``page-sibling``; reopening resumes at the receipt-backed
    ``page-sibling`` so the same-day row E is not skipped.
    """
    return [
        Page(
            page_no=1,
            token="page-initial",
            rows=tuple(initial_originals()),
            next_token="page-b-correction",
            has_next=True,
            complete=True,
            position=0,
        ),
        Page(
            page_no=2,
            token="page-b-correction",
            rows=(b_correction(),),
            next_token="page-sibling",
            has_next=True,
            complete=True,
            position=3,
        ),
        Page(
            page_no=3,
            token="page-sibling",
            rows=(
                SourceRevision(
                    key="E",
                    revision=1,
                    date_value=DAY_6,
                    seq=11,
                    payload={"title": "同日另一行 E"},
                    note="与 B 更正同日（6 日），位于未拉取的下一页",
                ),
            ),
            next_token="page-final",
            has_next=True,
            complete=True,
            position=4,
        ),
        Page(
            page_no=4,
            token="page-final",
            rows=(
                SourceRevision(
                    key="F",
                    revision=1,
                    date_value=DAY_8,
                    seq=12,
                    payload={"title": "后续行 F"},
                    note="分页流末尾的 8 日行",
                ),
            ),
            next_token=None,
            has_next=False,
            complete=True,
            position=5,
        ),
    ]


def twin_revision_rows() -> list[SourceRevision]:
    return [
        SourceRevision(
            key="D",
            revision=1,
            date_value=DAY_6,
            seq=20,
            payload={"title": "同日双版 D 的第一版", "quantity": 1},
            note="第一次修订；外观日期同样显示为 6 日",
        ),
        SourceRevision(
            key="D",
            revision=2,
            date_value=DAY_6,
            seq=21,
            payload={"title": "同日双版 D 的第二版", "quantity": 2},
            confirmation_id="CONF-D-R2",
            confirmed_by="对账复核员",
            note="第二次不同修订；外观日期仍是 6 日；本版已确认",
        ),
    ]


def _write_json(path: Path, data: Any) -> None:
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )


def run_canonical_scenario(workdir: str | Path | None = None) -> dict[str, Any]:
    """Execute the scenario and return the machine-checkable report."""
    own_workdir = workdir is None
    workdir_path = (
        Path(workdir)
        if workdir is not None
        else Path(tempfile.mkdtemp(prefix="gsb1109-63327-"))
    )
    workdir_path.mkdir(parents=True, exist_ok=True)

    checks: dict[str, bool] = {}
    detail: dict[str, Any] = {}

    # ------------------------------------------------- Case 1: A/B/C story
    story_db = workdir_path / "story-ledger.sqlite"
    if story_db.exists():
        story_db.unlink()

    initial_rows = initial_originals()
    store = LedgerStore(story_db)
    engine = ReconciliationEngine(
        store,
        ScriptedSource(story_pages(), scope="originals"),
        scope="originals",
        clock=_clock,
    )
    initial_run = engine.run(max_pages=1)
    detail["initial_run"] = initial_run.to_dict()

    old_report_before_correction = engine.old_report()
    old_report_path = workdir_path / "old-report.json"
    _write_json(old_report_path, old_report_before_correction)

    legacy = legacy_cleanse(initial_rows)
    legacy_skips_b = legacy_forward_cursor_skips_earlier_correction(
        initial_rows, b_correction()
    )
    detail["legacy_cleanse"] = legacy.to_dict()
    detail["legacy_skips_b_correction"] = legacy_skips_b

    engine.close()

    # ---------------- Session 2: one read obtains only B's correction page
    source_session_2 = ScriptedSource(story_pages(), scope="originals")
    engine_session_2 = ReconciliationEngine.open(
        str(story_db), source_session_2, scope="originals"
    )
    partial_run = engine_session_2.run(max_pages=1)
    detail["partial_run"] = partial_run.to_dict()
    partial_position = engine_session_2.reconcile_position().to_dict()
    detail["position_after_partial"] = partial_position
    engine_session_2.close()

    checks["partial_read_obtained_only_b_correction"] = (
        partial_run.pages_fetched == 1
        and partial_run.newly_applied == ["B@2"]
        and partial_run.final_position is not None
        and partial_run.final_position.next_token == "page-sibling"
    )

    # ---------------- Session 3: reopen and resume from receipts
    source_session_3 = ScriptedSource(story_pages(), scope="originals")
    store_session_3 = LedgerStore(story_db)
    engine_session_3 = ReconciliationEngine(
        store_session_3, source_session_3, scope="originals", clock=_clock
    )
    resumed_run = engine_session_3.resume()
    detail["resumed_run"] = resumed_run.to_dict()
    detail["session3_fetch_log"] = list(source_session_3.fetch_log)

    full_ledger = engine_session_3.official_ledger()
    abc_ledger = engine_session_3.official_ledger(keys=["A", "B", "C"])
    b_history = engine_session_3.history("B")
    a_versions = engine_session_3.history("A")
    detail["full_ledger"] = full_ledger
    detail["abc_core_ledger"] = abc_ledger
    detail["b_history"] = b_history
    detail["a_history"] = a_versions

    b_events = store_session_3.events_for_identity("originals", "B@2")
    b_version_rows = store_session_3.list_versions("originals", "B")
    e_version = store_session_3.latest_version("originals", "E")

    checks["abc_day6_has_only_b"] = (
        [item["key"] for item in abc_ledger["by_day"].get(DAY_6, [])] == ["B"]
        and abc_ledger["by_day"][DAY_6][0]["revision"] == 2
        and abc_ledger["by_day"][DAY_6][0]["raw_date"] == DAY_6
    )
    checks["abc_day7_has_c"] = [
        item["key"] for item in abc_ledger["by_day"].get(DAY_7, [])
    ] == ["C"]
    checks["a_remains_explicit_sql_null_pending"] = (
        len(abc_ledger["source_null_pending"]) == 1
        and abc_ledger["source_null_pending"][0]["key"] == "A"
        and abc_ledger["source_null_pending"][0]["provenance"]
        == DateProvenance.SQL_NULL.value
        and abc_ledger["source_null_pending"][0]["raw_date"] is None
        and len(abc_ledger["zero_date_anomalies"]) == 0
    )
    checks["b_original_zero_preserved_in_history"] = (
        len(b_version_rows) == 2
        and b_version_rows[0]["revision"] == 1
        and b_version_rows[0]["date_kind"] == "mysql_zero_date"
        and b_version_rows[0]["date_raw"] == ZERO_DATE
        and b_version_rows[0]["raw_date"] == ZERO_DATE
        and b_version_rows[1]["revision"] == 2
        and b_version_rows[1]["business_day"] == DAY_6
    )
    checks["old_report_file_still_shows_b_zero"] = (
        old_report_path.exists()
        and ZERO_DATE in old_report_path.read_text(encoding="utf-8")
        and old_report_before_correction["records"]["B"][0]["date_raw"] == ZERO_DATE
    )
    checks["zero_date_never_rewritten_to_sql_null"] = (
        parse_source_date(ZERO_DATE).kind.value == "mysql_zero_date"
        and parse_source_date(None).kind.value == "sql_null"
        and b_version_rows[0]["date_kind"] != "sql_null"
    )
    checks["reopen_did_not_duplicate_b_correction"] = (
        len(b_events) == 1 and len(b_version_rows) == 2
    )
    checks["same_day_sibling_row_not_skipped"] = (
        e_version is not None
        and e_version["business_day"] == DAY_6
        and "E" in [item["key"] for item in full_ledger["by_day"].get(DAY_6, [])]
        and "page-sibling" in source_session_3.fetch_log
    )
    checks["resume_position_came_from_receipt"] = (
        resumed_run.final_position is not None
        and resumed_run.final_position.source == "checkpoint"
        and resumed_run.pages_fetched == 2
    )
    checks["legacy_max_business_day_strategy_was_wrong"] = (
        legacy.to_dict()["unknown_keys"] == ["A", "B"]
        and legacy.resume_business_day == DAY_7
        and legacy_skips_b is True
    )

    event_count_before_replay = store_session_3.event_count("originals")

    # ---------------- Session 4: reopen on an exhausted stream replays nothing
    source_session_4 = ScriptedSource(story_pages(), scope="originals")
    engine_session_4 = ReconciliationEngine(
        store_session_3, source_session_4, scope="originals", clock=_clock
    )
    replay_empty = engine_session_4.resume()
    detail["exhausted_reopen"] = replay_empty.to_dict()

    # Forced replay of the already-applied correction page proves idempotency.
    forced_replay = engine_session_4.run(start_token="page-b-correction", max_pages=1)
    detail["forced_page_replay"] = forced_replay.to_dict()
    event_count_after_replay = store_session_3.event_count("originals")

    checks["exhausted_reopen_fetches_nothing"] = (
        replay_empty.pages_fetched == 0 and replay_empty.newly_applied == []
    )
    checks["forced_page_replay_is_idempotent"] = (
        forced_replay.newly_applied == []
        and forced_replay.already_present == ["B@2"]
        and event_count_after_replay == event_count_before_replay
        and len(store_session_3.events_for_identity("originals", "B@2")) == 1
    )

    # A brand-new reader reopening the file can still audit B's full history.
    audit_store = LedgerStore(story_db)
    audit_engine = ReconciliationEngine(
        audit_store, ScriptedSource([]), scope="originals", clock=_clock
    )
    detail["reopened_audit_b_identities"] = [
        (row["revision"], row["date_kind"], row["date_raw"])
        for row in audit_engine.history("B")
    ]
    audit_engine.close()

    engine_session_4.close()

    # ------------------------------------------------- Case 2: same-day twins
    twins_db = workdir_path / "same-day-twins.sqlite"
    if twins_db.exists():
        twins_db.unlink()
    twins_source = ScriptedSource([twin_revision_rows()], scope="twins", page_size=2)
    twins_store = LedgerStore(twins_db)
    twins_engine = ReconciliationEngine(
        twins_store, twins_source, scope="twins", clock=_clock
    )
    twins_run = twins_engine.run()
    twins_store.confirm_version(
        scope="twins",
        record_key="D",
        revision=2,
        confirmation_id="CONF-D-R2",
        confirmed_by="对账复核员",
        confirmed_at=FIXED_TIMESTAMP,
        note="外观日期相同的两版中，确认第二版",
    )
    twins_ledger = twins_engine.official_ledger()
    confirmed_d = twins_engine.confirmed_version("D")
    day6_versions = twins_engine.versions_on_day(DAY_6)
    detail["twins_run"] = twins_run.to_dict()
    detail["twins_ledger"] = twins_ledger
    detail["twins_confirmed"] = confirmed_d
    detail["twins_day6_versions"] = day6_versions
    twins_engine.close()

    # Reopen the twins store with a fresh reader and resolve the confirmed edition.
    twins_audit_store = LedgerStore(twins_db)
    twins_audit = ReconciliationEngine(
        twins_audit_store, ScriptedSource([]), scope="twins", clock=_clock
    )
    reopened_confirmed = twins_audit.confirmed_version("D")
    reopened_day6 = twins_audit.versions_on_day(DAY_6)
    twins_audit.close()

    checks["same_day_two_revisions_both_queryable"] = (
        len(day6_versions) == 2
        and [row["revision"] for row in day6_versions] == [1, 2]
        and all(row["business_day"] == DAY_6 for row in day6_versions)
    )
    checks["confirmed_version_resolves_to_revision_2"] = (
        confirmed_d is not None
        and confirmed_d["revision"] == 2
        and confirmed_d["confirmation_id"] == "CONF-D-R2"
        and reopened_confirmed is not None
        and reopened_confirmed["revision"] == 2
        and len(reopened_day6) == 2
    )

    all_ok = all(checks.values())
    report: dict[str, Any] = {
        "task_id": TASK_ID,
        "generated_at": FIXED_TIMESTAMP,
        "ok": all_ok,
        "checks": checks,
        "artifacts": {
            "workdir": str(workdir_path),
            "story_db": str(story_db),
            "twins_db": str(twins_db),
            "old_report": str(old_report_path),
        },
        "summary": {
            "abc_core_by_day": abc_ledger["by_day"],
            "abc_core_null_pending": abc_ledger["source_null_pending"],
            "full_ledger_by_day": full_ledger["by_day"],
            "b_history": [
                {
                    "revision": row["revision"],
                    "date_kind": row["date_kind"],
                    "date_raw": row["date_raw"],
                    "business_day": row["business_day"],
                }
                for row in b_history
            ],
            "twins_confirmed_revision": (
                reopened_confirmed["revision"] if reopened_confirmed else None
            ),
        },
        "detail": detail,
    }
    report_path = workdir_path / "report.json"
    _write_json(report_path, report)
    if own_workdir:
        report["artifacts"]["workdir"] = str(workdir_path)
    return report
