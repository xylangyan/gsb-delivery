"""Behavioral tests for atomic posting recovery."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from posting_recovery.errors import (
    CommitOutcomeUnknown,
    CommitTransportError,
    IncompletePostingError,
    MissingRecoveryRequestError,
    ReceiptKeyConflictError,
)
from posting_recovery.models import (
    PRIMARY_CONFIRMED_COMMITTED,
    RECOVERY_EXISTING_COMMITTED,
    BatchPostingRequest,
    DetailLine,
)
from posting_recovery.mysql_store import MySQLGateway, MySQLPostingStore
from posting_recovery.scenario import run_standard_scenario
from posting_recovery.simulation import (
    INDEPENDENT_KEY,
    NEW_SHARED_KEY,
    OLD_SHARED_KEY,
    P_KEY,
    Q_KEY,
    SHARED_BATCH_NO,
    IsolatedPostingLab,
)
from posting_recovery.service import PostingRecoveryService
from posting_recovery.store import SqlitePostingStore

REPO_ROOT = Path(__file__).resolve().parents[1]


def make_request(
    key: str = "key-1",
    batch_no: str = "BATCH-1",
    quantity: int = 3,
) -> BatchPostingRequest:
    return BatchPostingRequest(
        request_key=key,
        batch_no=batch_no,
        details=(
            DetailLine(1, "SKU-A", 1),
            DetailLine(2, "SKU-B", 2),
        ),
        batch_quantity=quantity,
    )


def raw_fact_count(database_path: Path, request_key: str) -> int:
    connection = sqlite3.connect(database_path)
    try:
        header_count = connection.execute(
            "SELECT COUNT(*) FROM posting_batch_headers WHERE request_key = ?",
            (request_key,),
        ).fetchone()[0]
        detail_count = connection.execute(
            "SELECT COUNT(*) FROM posting_detail_lines WHERE request_key = ?",
            (request_key,),
        ).fetchone()[0]
        return int(header_count + detail_count)
    finally:
        connection.close()


def test_request_identity_uses_key_not_display_batch_number() -> None:
    first = make_request("request-key-1", "SAME-BATCH", quantity=10)
    second = make_request("request-key-2", "SAME-BATCH", quantity=7)

    assert first.payload_digest != second.payload_digest
    assert first.fact_count == 3
    assert second.fact_count == 3


def test_absent_key_returns_zero_facts_and_complete_key_returns_three(
    tmp_path: Path,
) -> None:
    store = SqlitePostingStore(tmp_path / "posting.db")
    store.initialize()
    service = PostingRecoveryService(store)
    request = make_request(P_KEY)

    absent = service.query_posting(P_KEY)
    assert absent.status == "ABSENT"
    assert absent.fact_count == 0
    assert absent.receipt is None

    receipt = service.submit(request)
    assert receipt.status == "COMMITTED"

    complete = service.query_posting(P_KEY)
    assert complete.status == "COMPLETE"
    assert complete.fact_count == 3
    assert [fact.fact_type for fact in complete.facts] == [
        "BATCH_HEADER",
        "DETAIL_LINE",
        "DETAIL_LINE",
    ]
    assert raw_fact_count(tmp_path / "posting.db", P_KEY) == 3


def test_formal_query_rejects_partial_aggregate(tmp_path: Path) -> None:
    store = SqlitePostingStore(tmp_path / "partial.db")
    store.initialize()
    service = PostingRecoveryService(store)
    timestamp = "2026-12-12T00:00:00+00:00"

    raw = sqlite3.connect(tmp_path / "partial.db")
    try:
        raw.execute(
            """
            INSERT INTO posting_receipts (
                request_key, batch_no, payload_digest, detail_count,
                total_quantity, fact_count, origin, status,
                created_at, committed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "partial-key",
                "PARTIAL",
                "digest",
                2,
                3,
                3,
                "INITIAL",
                "COMMITTED",
                timestamp,
                timestamp,
            ),
        )
        raw.commit()
    finally:
        raw.close()

    with pytest.raises(IncompletePostingError, match="partial-key"):
        service.query_posting("partial-key")


def test_recover_absent_key_requires_original_payload(tmp_path: Path) -> None:
    store = SqlitePostingStore(tmp_path / "missing.db")
    store.initialize()
    service = PostingRecoveryService(store)

    with pytest.raises(MissingRecoveryRequestError, match="missing-key"):
        service.recover("missing-key")

    assert service.query_posting("missing-key").fact_count == 0


def test_conflicting_payload_for_existing_key_is_rejected(tmp_path: Path) -> None:
    store = SqlitePostingStore(tmp_path / "conflict.db")
    store.initialize()
    service = PostingRecoveryService(store)
    request = make_request("conflict-key", "BATCH")
    service.submit(request)

    changed = replace(request, batch_quantity=99)
    with pytest.raises(ReceiptKeyConflictError):
        service.recover("conflict-key", changed)

    assert service.query_posting("conflict-key").receipt.total_quantity == 3


def test_concurrent_recovery_of_one_key_creates_exactly_one_posting(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "race.db"
    store = SqlitePostingStore(database_path)
    store.initialize()
    service = PostingRecoveryService(store)
    request = make_request(Q_KEY, "Q-BATCH")
    barrier = threading.Barrier(8)

    def recover_once() -> object:
        barrier.wait(timeout=10)
        return service.recover(Q_KEY, request, actor="concurrent")

    with ThreadPoolExecutor(max_workers=8) as executor:
        outcomes = list(executor.map(lambda _: recover_once(), range(8)))

    assert sum(outcome.created for outcome in outcomes) == 1
    assert len({outcome.receipt.request_key for outcome in outcomes}) == 1
    assert len({outcome.receipt.committed_at for outcome in outcomes}) == 1
    assert raw_fact_count(database_path, Q_KEY) == 3

    raw = sqlite3.connect(database_path)
    try:
        assert (
            raw.execute(
                "SELECT COUNT(*) FROM posting_receipts WHERE request_key = ?",
                (Q_KEY,),
            ).fetchone()[0]
            == 1
        )
        assert (
            raw.execute(
                "SELECT COUNT(*) FROM posting_detail_lines WHERE request_key = ?",
                (Q_KEY,),
            ).fetchone()[0]
            == 2
        )
    finally:
        raw.close()

    statistics = service.recovery_statistics()
    assert statistics.effective_submissions == 1
    assert statistics.recovery_receipt_count == 1


def test_standard_p_q_duplicate_batch_replica_and_concurrent_recovery(
    tmp_path: Path,
) -> None:
    lab = IsolatedPostingLab(tmp_path / "lab")
    try:
        lab.seed_existing_batches()
        service = lab.service
        requests = lab.requests

        interruptions: dict[str, CommitOutcomeUnknown] = {}
        for sample_name in ("P", "Q"):
            with pytest.raises(CommitOutcomeUnknown) as exc_info:
                service.submit(requests[sample_name], actor=f"original-{sample_name}")
            interruptions[sample_name] = exc_info.value

        assert interruptions["P"].request_key == P_KEY
        assert interruptions["Q"].request_key == Q_KEY

        p_after_loss = service.query_posting(P_KEY)
        q_after_loss = service.query_posting(Q_KEY)
        assert p_after_loss.status == "COMPLETE"
        assert p_after_loss.fact_count == 3
        assert p_after_loss.receipt.origin == "INITIAL"
        p_original_receipt = lab.store.read_snapshot(P_KEY).receipt
        assert p_original_receipt.committed_at == p_after_loss.receipt.committed_at

        assert q_after_loss.status == "ABSENT"
        assert q_after_loss.fact_count == 0
        assert raw_fact_count(lab.db_path, P_KEY) == 3
        assert raw_fact_count(lab.db_path, Q_KEY) == 0

        assert lab.replica is not None
        replica_state = lab.replica.observe(P_KEY)
        assert replica_state.fact_count == 0
        observation = service.observe_replica(
            replica_id=replica_state.replica_id,
            request_key=P_KEY,
            observed_fact_count=replica_state.fact_count,
            lagging=True,
            observed_summary="lagging snapshot must not decide primary state",
        )
        assert observation.verification_status == "PENDING_VERIFICATION"
        assert observation.observed_fact_count == 0

        barrier = threading.Barrier(4)

        def recover_p() -> object:
            barrier.wait(timeout=10)
            return service.recover(P_KEY, requests["P"], actor="recovery-P")

        def recover_q_one() -> object:
            barrier.wait(timeout=10)
            return service.recover(Q_KEY, requests["Q"], actor="recovery-Q-1")

        def recover_q_two() -> object:
            barrier.wait(timeout=10)
            return service.recover(Q_KEY, requests["Q"], actor="recovery-Q-2")

        def submit_independent() -> object:
            barrier.wait(timeout=10)
            return service.submit(requests["independent"], actor="independent-posting")

        with ThreadPoolExecutor(max_workers=6) as executor:
            future_p = executor.submit(recover_p)
            future_q_one = executor.submit(recover_q_one)
            future_q_two = executor.submit(recover_q_two)
            future_r = executor.submit(submit_independent)
            p_outcome = future_p.result(timeout=30)
            q_outcomes = [
                future_q_one.result(timeout=30),
                future_q_two.result(timeout=30),
            ]
            independent_receipt = future_r.result(timeout=30)

        assert independent_receipt.request_key == INDEPENDENT_KEY
        q_created = [outcome for outcome in q_outcomes if outcome.created]
        assert len(q_created) == 1
        assert all(
            outcome.receipt.request_key == Q_KEY
            and outcome.receipt.origin == "RECOVERY"
            for outcome in q_outcomes
        )
        assert len({outcome.receipt.committed_at for outcome in q_outcomes}) == 1
        assert (
            p_outcome.created is False
            and p_outcome.outcome == RECOVERY_EXISTING_COMMITTED
            and p_outcome.receipt.origin == "INITIAL"
            and p_outcome.receipt.committed_at == p_original_receipt.committed_at
        )

        for key in (P_KEY, Q_KEY, OLD_SHARED_KEY, NEW_SHARED_KEY, INDEPENDENT_KEY):
            assert raw_fact_count(lab.db_path, key) == 3

        raw = sqlite3.connect(lab.db_path)
        try:
            assert (
                raw.execute(
                    "SELECT COUNT(*) FROM posting_receipts WHERE request_key = ?",
                    (P_KEY,),
                ).fetchone()[0]
                == 1
            )
            assert (
                raw.execute(
                    "SELECT COUNT(*) FROM posting_receipts WHERE request_key = ?",
                    (Q_KEY,),
                ).fetchone()[0]
                == 1
            )
        finally:
            raw.close()

        statistics = service.recovery_statistics()
        assert statistics.effective_submissions == 1
        assert statistics.recovery_receipt_count == 1
        recovery_calls_before_repeats = statistics.recovery_calls

        for _ in range(10):
            service.query_posting(P_KEY)
            service.query_posting(Q_KEY)
        assert (
            service.recovery_statistics().recovery_calls
            == recovery_calls_before_repeats
        )

        repeated = [
            service.recover(Q_KEY, requests["Q"], actor=f"repeat-{attempt}")
            for attempt in range(5)
        ]
        assert all(not outcome.created for outcome in repeated)
        assert all(
            outcome.outcome == RECOVERY_EXISTING_COMMITTED for outcome in repeated
        )
        final_statistics = service.recovery_statistics()
        assert final_statistics.effective_submissions == 1
        assert final_statistics.recovery_calls == recovery_calls_before_repeats + 5

        shared = service.query_by_batch_no(SHARED_BATCH_NO)
        assert [result.request_key for result in shared] == [
            OLD_SHARED_KEY,
            NEW_SHARED_KEY,
        ]
        old_result = service.query_posting(OLD_SHARED_KEY)
        new_result = service.query_posting(NEW_SHARED_KEY)
        assert old_result.receipt.total_quantity == 10
        assert new_result.receipt.total_quantity == 7
        assert [fact.data["quantity"] for fact in old_result.facts[1:]] == [4, 6]
        assert [fact.data["quantity"] for fact in new_result.facts[1:]] == [2, 5]

        new_recovery = service.recover(NEW_SHARED_KEY, requests["new_shared"])
        assert new_recovery.created is False
        assert new_recovery.receipt.request_key == NEW_SHARED_KEY
        assert new_recovery.receipt.batch_no == SHARED_BATCH_NO

        verified = service.verify_replica_observation(observation.observation_id)
        assert verified.verification_status == PRIMARY_CONFIRMED_COMMITTED
        assert verified.primary_fact_count == 3
        retained = service.get_replica_observation(observation.observation_id)
        assert retained.observed_fact_count == 0
        assert retained.verification_status == PRIMARY_CONFIRMED_COMMITTED

        lab.replica.catch_up()
        caught_up = lab.replica.observe(P_KEY)
        assert caught_up.fact_count == 3
        assert caught_up.complete is True
    finally:
        lab.cleanup()


def test_replica_absence_can_be_verified_as_primary_absence(tmp_path: Path) -> None:
    store = SqlitePostingStore(tmp_path / "replica-absent.db")
    store.initialize()
    service = PostingRecoveryService(store)

    observation = service.observe_replica(
        "replica-2",
        "never-committed-key",
        0,
        lagging=True,
    )
    verified = service.verify_replica_observation(observation.observation_id)

    assert verified.verification_status == "PRIMARY_CONFIRMED_ABSENT"
    assert verified.primary_fact_count == 0
    assert service.list_replica_observations("never-committed-key")[
        0
    ].observation_id == (observation.observation_id)


def test_standard_scenario_report_has_required_final_account() -> None:
    report = run_standard_scenario()

    assert len(report.client_interruptions) == 2
    assert report.state_after_interruption[P_KEY]["fact_count"] == 3
    assert report.state_after_interruption[Q_KEY]["fact_count"] == 0
    assert report.replica_observation["observed_fact_count"] == 0
    assert report.replica_observation["pending_verification"] is True
    assert report.verified_replica_observation["observed_fact_count_retained"] == 0
    assert report.verified_replica_observation["primary_fact_count"] == 3
    assert report.recovery_statistics["effective_submissions"] == 1
    assert report.raw_database_counts["p_receipts"] == 1
    assert report.raw_database_counts["q_receipts"] == 1
    assert report.raw_database_counts["p_details"] == 2
    assert report.raw_database_counts["q_details"] == 2
    assert [item["request_key"] for item in report.shared_batch_postings] == [
        OLD_SHARED_KEY,
        NEW_SHARED_KEY,
    ]


def test_standard_scenario_cli_prints_json_report() -> None:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    process = subprocess.run(
        [sys.executable, "-m", "posting_recovery.scenario"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert process.returncode == 0, process.stderr
    report = json.loads(process.stdout)
    assert report["recovery_statistics"]["effective_submissions"] == 1
    assert report["raw_database_counts"]["p_receipts"] == 1
    assert report["raw_database_counts"]["q_receipts"] == 1


def test_mysql_adapter_exposes_schema_and_dsn_mapping() -> None:
    store = MySQLPostingStore.from_dsn(
        "mysql://app:secret@mysql.example.com:3307/ledger?charset=utf8mb4"
    )

    assert store.connect_kwargs["host"] == "mysql.example.com"
    assert store.connect_kwargs["port"] == 3307
    assert store.connect_kwargs["user"] == "app"
    assert store.connect_kwargs["password"] == "secret"
    assert store.connect_kwargs["database"] == "ledger"
    assert store.connect_kwargs["charset"] == "utf8mb4"
    assert any(
        "CREATE TABLE IF NOT EXISTS posting_receipts" in statement
        for statement in store.schema_statements
    )
    assert any(
        "CREATE TABLE IF NOT EXISTS replica_observations" in statement
        for statement in store.schema_statements
    )


class FakeMySQLCursor:
    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple[object, ...]]] = []

    def execute(self, sql: str, params: tuple[object, ...] = ()) -> "FakeMySQLCursor":
        self.executed.append((sql, params))
        return self

    def fetchone(self) -> None:
        return None

    def fetchall(self) -> list[dict[str, object]]:
        return []

    def close(self) -> None:
        pass


class FakeMySQLConnection:
    def __init__(self, cursor: FakeMySQLCursor) -> None:
        self.cursor_object = cursor
        self.commit_count = 0
        self.closed = False

    def cursor(self, cursorclass: object = None) -> FakeMySQLCursor:
        return self.cursor_object

    def commit(self) -> None:
        self.commit_count += 1

    def rollback(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


class FailingCommitMySQLConnection(FakeMySQLConnection):
    def commit(self) -> None:
        import pymysql

        raise pymysql.err.OperationalError(2006, "MySQL server has gone away")


def test_mysql_gateway_translates_placeholders_and_utc_datetimes() -> None:
    cursor = FakeMySQLCursor()
    connection = FakeMySQLConnection(cursor)
    gateway = MySQLGateway(connection)
    aware_timestamp = datetime(2026, 12, 12, 1, 2, 3, tzinfo=timezone.utc)

    gateway.execute(
        "SELECT request_key FROM posting_receipts WHERE request_key = ?",
        ("key-1", aware_timestamp),
    )

    sql, params = cursor.executed[-1]
    assert sql == ("SELECT request_key FROM posting_receipts WHERE request_key = %s")
    assert params[0] == "key-1"
    assert params[1] == datetime(2026, 12, 12, 1, 2, 3)
    assert connection.commit_count == 0
    gateway.commit()
    assert connection.commit_count == 1


def test_mysql_commit_transport_error_is_normalized() -> None:
    store = MySQLPostingStore()
    gateway = MySQLGateway(FailingCommitMySQLConnection(FakeMySQLCursor()))

    with pytest.raises(CommitTransportError, match="COMMIT acknowledgement"):
        store._commit_posting(gateway, "key-1")


MYSQL_DSN = os.environ.get("POSTING_RECOVERY_MYSQL_DSN")


@pytest.mark.skipif(
    not MYSQL_DSN,
    reason="Set POSTING_RECOVERY_MYSQL_DSN to run the real MySQL round-trip test",
)
def test_mysql_live_recovery_roundtrip() -> None:
    assert MYSQL_DSN is not None
    store = MySQLPostingStore.from_dsn(MYSQL_DSN)
    store.initialize()
    service = PostingRecoveryService(store)
    request_key = f"test-posting-recovery-{uuid.uuid4().hex}"
    request = make_request(request_key, "MYSQL-RECOVERY-BATCH")

    try:
        first = service.recover(request_key, request, actor="mysql-test")
        assert first.created is True
        assert first.fact_count == 3

        second = service.recover(request_key, request, actor="mysql-test-repeat")
        assert second.created is False
        assert second.receipt.request_key == request_key

        result = service.query_posting(request_key)
        assert result.status == "COMPLETE"
        assert result.fact_count == 3
    finally:
        gateway = store.connect()
        try:
            for table in (
                "posting_detail_lines",
                "posting_batch_headers",
                "recovery_events",
                "replica_observations",
                "posting_receipts",
            ):
                gateway.execute(
                    f"DELETE FROM {table} WHERE request_key = ?",
                    (request_key,),
                )
            gateway.commit()
        finally:
            gateway.close()
