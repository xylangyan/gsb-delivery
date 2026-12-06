import datetime

import pytest

from scrapyd.config import Config
from scrapyd.export import ExporterError, FinishedJobExporter
from scrapyd.jobstorage import SqliteJobStorage
from scrapyd.sqlite import SqliteFinishedJobs
from tests import get_finished_job


def make_exporter(tmp_path):
    return FinishedJobExporter(str(tmp_path / "jobs.db"))


def end_time(hour):
    return datetime.datetime(2026, 12, 7, hour, 0, 0)


def row_ids(exporter):
    return {row["job"]: row["id"] for row in exporter.list_rows()}


def test_retention_uses_real_completion_time_with_insertion_tiebreak(tmp_path):
    exporter = make_exporter(tmp_path)
    exporter.jobs.add(get_finished_job(job="A", end_time=end_time(12)))
    exporter.jobs.add(get_finished_job(job="B", end_time=end_time(10)))
    exporter.jobs.add(get_finished_job(job="C", end_time=end_time(11)))

    ids = row_ids(exporter)
    # Occurrence numbers are insertion ids, independent of completion order.
    assert [ids["A"], ids["B"], ids["C"]] == [1, 2, 3]
    # Newest real completion wins; B finished earliest despite being inserted before C.
    assert exporter.retained_ids(keep=2) == [ids["A"], ids["C"]]
    assert [row["job"] for row in exporter.list_rows()] == ["A", "C", "B"]


def test_tied_end_times_rank_by_archival_order(tmp_path):
    exporter = make_exporter(tmp_path)
    exporter.jobs.add(get_finished_job(job="X", end_time=end_time(10)))
    exporter.jobs.add(get_finished_job(job="Y", end_time=end_time(10)))

    ids = row_ids(exporter)
    assert exporter.retained_ids(keep=1) == [ids["X"]]
    assert [row["job"] for row in exporter.list_rows()] == ["X", "Y"]


def test_claim_requires_an_existing_row_and_ticket_must_be_known(tmp_path):
    exporter = make_exporter(tmp_path)
    with pytest.raises(ExporterError):
        exporter.claim("exporter-1", 999)
    with pytest.raises(ExporterError):
        exporter.read_ticket("no-such-ticket")


def test_stale_acknowledgement_does_not_cover_corrected_version(tmp_path):
    exporter = make_exporter(tmp_path)
    exporter.jobs.add(get_finished_job(job="B", spider="s1", end_time=end_time(10)))
    exporter.jobs.add(get_finished_job(job="A", end_time=end_time(12)))
    ids = row_ids(exporter)

    ticket = exporter.claim("exporter-1", ids["B"])
    old_version = ticket["pinned_version"]
    exporter.acknowledge_ticket(ticket["ticket_id"])

    # The registered occurrence is corrected in place after the old confirmation was made.
    exporter.conn.execute(
        f"UPDATE {exporter.table} SET spider = 's2' WHERE id = ?",
        (ids["B"],),
    )
    exporter.conn.commit()

    candidate = next(c for c in exporter.cleanup_candidates(keep=1) if c["row_id"] == ids["B"])
    assert candidate["version"] != old_version
    assert candidate["reasons"] == ["unacknowledged current content"]
    assert not candidate["deletable"]

    # A receipt for the corrected current version is required before the row may be deleted.
    exporter.acknowledge("exporter-1", ids["B"], candidate["version"])
    assert exporter.preview_cleanup(keep=1) == [ids["B"]]


def _scenario_across_reopen(tmp_path):
    # A, B, C finish at 12, 10, 11 and are archived in that order. N = 2.
    exporter = make_exporter(tmp_path)
    exporter.jobs.add(get_finished_job(job="A", end_time=end_time(12)))
    exporter.jobs.add(get_finished_job(job="B", end_time=end_time(10)))
    exporter.jobs.add(get_finished_job(job="C", end_time=end_time(11)))
    ids = row_ids(exporter)
    assert exporter.retained_ids(keep=2) == [ids["A"], ids["C"]]

    # Before any receipt, B is a cleanup candidate but not deletable.
    candidate_b = next(c for c in exporter.cleanup_candidates(keep=2) if c["row_id"] == ids["B"])
    assert not candidate_b["deletable"]
    assert candidate_b["reasons"] == ["unacknowledged current content"]

    # The exporter takes a ticket (pinned occurrence + content version), reads and confirms B.
    ticket_b = exporter.claim("exporter-1", ids["B"])
    assert ticket_b["pinned"]["job"] == "B"
    assert ticket_b["pinned_version"] == ticket_b["current_version"]
    exporter.acknowledge_ticket(ticket_b["ticket_id"])

    # After B is confirmed, the preview shows B as cleanable.
    assert exporter.preview_cleanup(keep=2) == [ids["B"]]
    cleanup_ticket = exporter.plan_cleanup(keep=2)
    assert cleanup_ticket["planned"] == [ids["B"]]
    assert cleanup_ticket["held_back"] == []

    # Another exporter takes a reconciliation ticket on B before anything is deleted.
    ticket_b2 = exporter.claim("exporter-2", ids["B"])
    assert exporter.open_ticket_ids(ids["B"]) == [ticket_b2["ticket_id"]]

    # A late job D arrives with the same termination time as B (a later version, distinct content).
    exporter.jobs.add(get_finished_job(job="D", end_time=end_time(10)))
    ids = row_ids(exporter)
    rows_b_and_d = exporter.read_ticket(ticket_b2["ticket_id"])["related"]
    assert [(row["job"], row["id"]) for row in rows_b_and_d] == [("B", ids["B"]), ("D", ids["D"])]
    version_b = next(row["version"] for row in rows_b_and_d if row["job"] == "B")
    version_d = next(row["version"] for row in rows_b_and_d if row["job"] == "D")
    assert version_b != version_d

    # The open ticket and the missing D receipt now block the whole preview.
    assert exporter.preview_cleanup(keep=2) == []

    # Close and reopen the database: claimed-but-unfinished tickets and the cleanup ticket persist.
    exporter.reopen()
    resumed = exporter.read_ticket(ticket_b2["ticket_id"])
    assert resumed["pinned"]["job"] == "B"
    assert resumed["pinned_version"] == version_b
    assert not resumed["closed"]

    # Across the reopen, exporter-1 hands over an old B confirmation again: it only evidences the old content.
    exporter.acknowledge("exporter-1", ids["B"], version_b)
    candidate_b = next(c for c in exporter.cleanup_candidates(keep=2) if c["row_id"] == ids["B"])
    assert candidate_b["reasons"] == ["open read ticket"]
    return exporter, ids, cleanup_ticket, ticket_b2, version_b, version_d


def test_cleanup_ticket_revalidates_at_commit_and_replays_stable(tmp_path):
    exporter, ids, cleanup_ticket, _ticket_b2, _version_b, _version_d = _scenario_across_reopen(tmp_path)

    # Committing the preview ticket re-validates at commit time: B is protected by the other exporter's ticket,
    # D was never part of this ticket. Nothing is deleted.
    result = exporter.commit_cleanup(cleanup_ticket["cleanup_id"])
    assert result["deleted"] == []
    assert result["held_back"] == [{"row_id": ids["B"], "reasons": ["open read ticket"]}]
    assert result["retained"] == [ids["A"], ids["C"]]
    assert sorted(row["job"] for row in exporter.list_rows()) == ["A", "B", "C", "D"]

    # Replaying the same cleanup ticket gives the same stable result.
    replayed = exporter.commit_cleanup(cleanup_ticket["cleanup_id"])
    assert replayed["replayed"] is True
    assert replayed["deleted"] == []
    assert replayed["already_deleted"] == []


def test_cleanup_ticket_replay_after_reconciliation_deletes_only_planned_rows(tmp_path):
    exporter, ids, cleanup_ticket, ticket_b2, _version_b, version_d = _scenario_across_reopen(tmp_path)

    # Exporter-2 reconciles the correction under its own credentials: claims and confirms D, then releases B.
    ticket_d = exporter.claim("exporter-2", ids["D"])
    assert ticket_d["pinned_version"] == version_d
    exporter.acknowledge_ticket(ticket_d["ticket_id"])
    exporter.release(ticket_b2["ticket_id"])

    # Replaying the original cleanup ticket now deletes B; D is eligible but was not on this ticket.
    result = exporter.commit_cleanup(cleanup_ticket["cleanup_id"])
    assert result["deleted"] == [ids["B"]]
    assert result["already_deleted"] == []
    assert result["eligible_not_planned"] == [ids["D"]]
    assert sorted(row["job"] for row in exporter.list_rows()) == ["A", "C", "D"]

    # Replaying again must not resurrect or delete anything: B is reported as already deleted.
    replayed = exporter.commit_cleanup(cleanup_ticket["cleanup_id"])
    assert replayed["deleted"] == []
    assert replayed["already_deleted"] == [ids["B"]]
    assert sorted(row["job"] for row in exporter.list_rows()) == ["A", "C", "D"]

    # A fresh cleanup ticket plans D under the new ordering and deletes it; the retained set is A and C.
    next_ticket = exporter.plan_cleanup(keep=2)
    assert next_ticket["planned"] == [ids["D"]]
    result = exporter.commit_cleanup(next_ticket["cleanup_id"])
    assert result["deleted"] == [ids["D"]]
    assert [row["job"] for row in exporter.list_rows()] == ["A", "C"]

    # The on-disk database is independently readable with the original storage class.
    other = SqliteFinishedJobs(str(tmp_path / "jobs.db"), "finished_jobs")
    assert sorted(job for _project, _spider, job, _start, _end in other) == ["A", "C"]
    other.conn.close()
    exporter.close()


def test_exporter_wraps_existing_storage_while_legacy_clear_stays_available(tmp_path):
    config = Config(values={"dbs_dir": str(tmp_path), "finished_to_keep": "1"})
    storage = SqliteJobStorage(config)
    storage.add(get_finished_job(job="B", end_time=end_time(10)))
    storage.add(get_finished_job(job="A", end_time=end_time(12)))

    exporter = FinishedJobExporter.from_storage(storage)
    ids = row_ids(exporter)
    assert exporter.retained_ids(keep=1) == [ids["A"]]

    # The original entry point and its legacy retention rule are untouched.
    storage.jobs.clear(finished_to_keep=1)
    assert [row["job"] for row in exporter.list_rows()] == ["A"]
    exporter.close()


def test_concurrent_exporters_hold_independent_tickets(tmp_path):
    exporter = make_exporter(tmp_path)
    exporter.jobs.add(get_finished_job(job="B", end_time=end_time(10)))
    exporter.jobs.add(get_finished_job(job="A", end_time=end_time(12)))
    ids = row_ids(exporter)

    first = exporter.claim("exporter-1", ids["B"])
    second = exporter.claim("exporter-2", ids["B"])
    assert first["ticket_id"] != second["ticket_id"]
    # Re-claiming with the same credentials returns the existing open ticket.
    again = exporter.claim("exporter-1", ids["B"])
    assert again["ticket_id"] == first["ticket_id"]
    assert sorted(exporter.open_ticket_ids(ids["B"])) == sorted([first["ticket_id"], second["ticket_id"]])

    exporter.acknowledge_ticket(first["ticket_id"])
    assert exporter.open_ticket_ids(ids["B"]) == [second["ticket_id"]]
    candidate = next(c for c in exporter.cleanup_candidates(keep=1) if c["row_id"] == ids["B"])
    assert candidate["reasons"] == ["open read ticket"]
