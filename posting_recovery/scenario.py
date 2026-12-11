from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from typing import Any

from .errors import CommitOutcomeUnknown
from .models import (
    PENDING_VERIFICATION,
    PRIMARY_CONFIRMED_COMMITTED,
)
from .simulation import (
    INDEPENDENT_KEY,
    NEW_SHARED_KEY,
    OLD_SHARED_KEY,
    P_KEY,
    Q_KEY,
    SHARED_BATCH_NO,
    IsolatedPostingLab,
)
from .service import PostingRecoveryService


@dataclass
class ScenarioReport:
    database_path: str
    client_interruptions: list[dict[str, str]]
    state_after_interruption: dict[str, dict[str, Any]]
    replica_observation: dict[str, Any]
    concurrent_recovery: list[dict[str, Any]]
    repeated_q_recovery: list[dict[str, Any]]
    repeated_key_queries: int
    shared_batch_postings: list[dict[str, Any]]
    verified_replica_observation: dict[str, Any]
    replica_after_catch_up: dict[str, Any]
    recovery_statistics: dict[str, Any]
    raw_database_counts: dict[str, int]


def _query_summary(service: PostingRecoveryService, key: str) -> dict[str, Any]:
    result = service.query_posting(key)
    receipt = result.receipt
    return {
        "request_key": key,
        "status": result.status,
        "fact_count": result.fact_count,
        "receipt_origin": receipt.origin if receipt else None,
        "receipt_committed_at": receipt.committed_at.isoformat() if receipt else None,
        "batch_no": receipt.batch_no if receipt else None,
    }


def _outcome_summary(outcome: Any) -> dict[str, Any]:
    return {
        "request_key": outcome.request_key,
        "outcome": outcome.outcome,
        "created": outcome.created,
        "fact_count": outcome.fact_count,
        "receipt_origin": outcome.receipt.origin,
        "receipt_committed_at": outcome.receipt.committed_at.isoformat(),
        "event_id": outcome.event.event_id,
        "actor": outcome.event.actor,
    }


def _raw_counts(database_path: str) -> dict[str, int]:
    connection = sqlite3.connect(database_path)
    try:
        counts = {
            "receipts": connection.execute(
                "SELECT COUNT(*) FROM posting_receipts"
            ).fetchone()[0],
            "p_receipts": connection.execute(
                "SELECT COUNT(*) FROM posting_receipts WHERE request_key = ?",
                (P_KEY,),
            ).fetchone()[0],
            "q_receipts": connection.execute(
                "SELECT COUNT(*) FROM posting_receipts WHERE request_key = ?",
                (Q_KEY,),
            ).fetchone()[0],
            "p_headers": connection.execute(
                "SELECT COUNT(*) FROM posting_batch_headers WHERE request_key = ?",
                (P_KEY,),
            ).fetchone()[0],
            "q_headers": connection.execute(
                "SELECT COUNT(*) FROM posting_batch_headers WHERE request_key = ?",
                (Q_KEY,),
            ).fetchone()[0],
            "p_details": connection.execute(
                "SELECT COUNT(*) FROM posting_detail_lines WHERE request_key = ?",
                (P_KEY,),
            ).fetchone()[0],
            "q_details": connection.execute(
                "SELECT COUNT(*) FROM posting_detail_lines WHERE request_key = ?",
                (Q_KEY,),
            ).fetchone()[0],
            "recovery_events": connection.execute(
                "SELECT COUNT(*) FROM recovery_events"
            ).fetchone()[0],
            "replica_observations": connection.execute(
                "SELECT COUNT(*) FROM replica_observations"
            ).fetchone()[0],
        }
        return {key: int(value) for key, value in counts.items()}
    finally:
        connection.close()


def run_standard_scenario() -> ScenarioReport:
    lab = IsolatedPostingLab()
    try:
        lab.seed_existing_batches()
        service = lab.service
        requests = lab.requests

        client_interruptions: list[dict[str, str]] = []
        for sample_name in ("P", "Q"):
            try:
                service.submit(requests[sample_name], actor=f"original-{sample_name}")
            except CommitOutcomeUnknown as exc:
                client_interruptions.append(
                    {
                        "sample": sample_name,
                        "request_key": exc.request_key,
                        "client_error": type(exc).__name__,
                        "cause": type(exc.cause).__name__ if exc.cause else "unknown",
                        "message": str(exc),
                    }
                )

        state_after_interruption = {
            P_KEY: _query_summary(service, P_KEY),
            Q_KEY: _query_summary(service, Q_KEY),
        }

        assert lab.replica is not None
        replica_state = lab.replica.observe(P_KEY)
        observation = service.observe_replica(
            replica_id=replica_state.replica_id,
            request_key=P_KEY,
            observed_fact_count=replica_state.fact_count,
            lagging=True,
            observed_summary=(
                f"lagging snapshot observed {replica_state.fact_count} facts "
                f"for {P_KEY}; this is not authoritative"
            ),
        )
        replica_observation_before = {
            "observation_id": observation.observation_id,
            "replica_id": observation.replica_id,
            "observed_fact_count": observation.observed_fact_count,
            "verification_status": observation.verification_status,
            "pending_verification": observation.pending_verification,
        }

        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = [
                executor.submit(service.recover, P_KEY, requests["P"], "recovery-P"),
                executor.submit(service.recover, Q_KEY, requests["Q"], "recovery-Q-1"),
                executor.submit(service.recover, Q_KEY, requests["Q"], "recovery-Q-2"),
                executor.submit(
                    service.submit, requests["independent"], "independent-posting"
                ),
            ]
            concurrent_outcomes = [future.result() for future in futures[:3]]
            independent_receipt = futures[3].result()

        repeated_q_recovery = []
        for attempt in range(5):
            outcome = service.recover(
                Q_KEY, requests["Q"], actor=f"repeat-Q-{attempt + 1}"
            )
            repeated_q_recovery.append(_outcome_summary(outcome))

        repeated_key_queries = 20
        for _ in range(repeated_key_queries):
            service.query_posting(P_KEY)
            service.query_posting(Q_KEY)

        shared_results = service.query_by_batch_no(SHARED_BATCH_NO)
        shared_batch_postings = [
            {
                "request_key": result.request_key,
                "batch_no": result.receipt.batch_no if result.receipt else None,
                "total_quantity": result.receipt.total_quantity
                if result.receipt
                else None,
                "fact_count": result.fact_count,
                "receipt_origin": result.receipt.origin if result.receipt else None,
            }
            for result in shared_results
        ]

        verified = service.verify_replica_observation(observation.observation_id)
        lab.replica.catch_up()
        replica_after = lab.replica.observe(P_KEY)

        report = ScenarioReport(
            database_path=str(lab.db_path),
            client_interruptions=client_interruptions,
            state_after_interruption=state_after_interruption,
            replica_observation=replica_observation_before,
            concurrent_recovery=[
                _outcome_summary(outcome) for outcome in concurrent_outcomes
            ],
            repeated_q_recovery=repeated_q_recovery,
            repeated_key_queries=repeated_key_queries,
            shared_batch_postings=shared_batch_postings,
            verified_replica_observation={
                "observation_id": verified.observation_id,
                "observed_fact_count_retained": verified.observed_fact_count,
                "verification_status": verified.verification_status,
                "primary_fact_count": verified.primary_fact_count,
                "verified_at": verified.verified_at.isoformat()
                if verified.verified_at
                else None,
                "detail": verified.verification_detail,
            },
            replica_after_catch_up={
                "replica_id": replica_after.replica_id,
                "request_key": replica_after.request_key,
                "fact_count": replica_after.fact_count,
                "complete": replica_after.complete,
            },
            recovery_statistics=service.recovery_statistics().as_dict(),
            raw_database_counts=_raw_counts(str(lab.db_path)),
        )
        assert independent_receipt.request_key == INDEPENDENT_KEY
        assert [item["request_key"] for item in shared_batch_postings] == [
            OLD_SHARED_KEY,
            NEW_SHARED_KEY,
        ]
        assert verified.verification_status == PRIMARY_CONFIRMED_COMMITTED
        assert observation.verification_status == PENDING_VERIFICATION
        return report
    finally:
        lab.cleanup(remove_directory=True)


def main() -> None:
    report = run_standard_scenario()
    print(json.dumps(asdict(report), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
