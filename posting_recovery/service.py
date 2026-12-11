from __future__ import annotations

from typing import Optional, Sequence

from .errors import (
    CommitOutcomeUnknown,
    CommitTransportError,
    IncompletePostingError,
    MissingRecoveryRequestError,
    ReceiptKeyConflictError,
    RequestKeyAlreadyExists,
)
from .models import (
    ABSENT,
    COMPLETE,
    ORIGIN_INITIAL,
    RECOVERY_EXISTING_COMMITTED,
    RECOVERY_RACE_EXISTING,
    RECOVERY_SUBMITTED,
    BatchPostingRequest,
    PostingQueryResult,
    PostingSnapshot,
    RecoveryOutcome,
    RecoveryStatistics,
    ReplicaObservation,
    SubmissionReceipt,
)
from .store import BasePostingStore


class PostingRecoveryService:
    """Submit and reconcile atomic batch postings.

    The service never treats a lagging replica as authoritative.  Every
    recovery decision reads the primary store through a fresh connection.
    """

    def __init__(self, store: BasePostingStore):
        self.store = store

    def submit(
        self,
        request: BatchPostingRequest,
        actor: str = "client",
    ) -> SubmissionReceipt:
        """Submit one complete posting.

        A transport failure around COMMIT is converted to
        :class:`CommitOutcomeUnknown`.  The caller must call :meth:`recover` with
        the same request key rather than assuming the transaction rolled back.
        """
        try:
            return self.store.save_posting(request, ORIGIN_INITIAL)
        except RequestKeyAlreadyExists:
            result = self.query_posting(request.request_key)
            if result.complete and result.receipt is not None:
                if not request.matches_receipt_digest(result.receipt.payload_digest):
                    raise ReceiptKeyConflictError(
                        request.request_key,
                        result.receipt.payload_digest,
                        request.payload_digest,
                    )
                return result.receipt
            raise
        except CommitTransportError as exc:
            raise CommitOutcomeUnknown(request.request_key, exc) from exc

    def query_posting(self, request_key: str) -> PostingQueryResult:
        """Return 0 facts for an absent key or all facts for a complete key.

        A committed aggregate with missing rows raises
        :class:`IncompletePostingError` instead of returning a partial view.
        """
        snapshot = self.store.read_snapshot(request_key)
        if snapshot is None:
            return PostingQueryResult(
                request_key=request_key,
                status=ABSENT,
                receipt=None,
                facts=(),
            )
        return self._query_from_snapshot(snapshot)

    def query_facts(self, request_key: str) -> tuple:
        return self.query_posting(request_key).facts

    def get_receipt(self, request_key: str) -> Optional[SubmissionReceipt]:
        result = self.query_posting(request_key)
        return result.receipt

    def query_by_batch_no(self, batch_no: str) -> tuple[PostingQueryResult, ...]:
        snapshots = self.store.list_snapshots_by_batch_no(batch_no)
        return tuple(self._query_from_snapshot(snapshot) for snapshot in snapshots)

    def recover(
        self,
        request_key: str,
        request: Optional[BatchPostingRequest] = None,
        actor: str = "on-call",
    ) -> RecoveryOutcome:
        """Reconcile one key and safely continue a missing posting.

        Existing verified keys only return their existing receipt.  A missing
        key is submitted once; concurrent losers re-read the winner's receipt.
        """
        current = self.query_posting(request_key)
        if current.complete and current.receipt is not None:
            if request is not None and not request.matches_receipt_digest(
                current.receipt.payload_digest
            ):
                raise ReceiptKeyConflictError(
                    request_key,
                    current.receipt.payload_digest,
                    request.payload_digest,
                )
            event = self.store.record_recovery_event(
                request_key,
                RECOVERY_EXISTING_COMMITTED,
                actor=actor,
                detail="primary returned the original complete receipt",
            )
            return RecoveryOutcome(
                request_key=request_key,
                receipt=current.receipt,
                created=False,
                outcome=RECOVERY_EXISTING_COMMITTED,
                event=event,
                facts=current.facts,
            )

        if request is None:
            raise MissingRecoveryRequestError(request_key)
        if request.request_key != request_key:
            raise ValueError(
                f"request key {request.request_key!r} does not match "
                f"recovery key {request_key!r}"
            )

        try:
            receipt = self.store.save_posting(request, "RECOVERY")
        except RequestKeyAlreadyExists:
            current = self.query_posting(request_key)
            if current.complete and current.receipt is not None:
                if not request.matches_receipt_digest(current.receipt.payload_digest):
                    raise ReceiptKeyConflictError(
                        request_key,
                        current.receipt.payload_digest,
                        request.payload_digest,
                    )
                event = self.store.record_recovery_event(
                    request_key,
                    RECOVERY_RACE_EXISTING,
                    actor=actor,
                    detail="concurrent recovery committed first",
                )
                return RecoveryOutcome(
                    request_key=request_key,
                    receipt=current.receipt,
                    created=False,
                    outcome=RECOVERY_RACE_EXISTING,
                    event=event,
                    facts=current.facts,
                )
            raise IncompletePostingError(
                request_key,
                current.fact_count,
                request.fact_count,
            )

        event = self.store.record_recovery_event(
            request_key,
            RECOVERY_SUBMITTED,
            actor=actor,
            detail="recovery inserted one complete posting",
        )
        current = self.query_posting(request_key)
        if not current.complete or current.receipt is None:
            raise IncompletePostingError(
                request_key,
                current.fact_count,
                request.fact_count,
            )
        return RecoveryOutcome(
            request_key=request_key,
            receipt=receipt,
            created=True,
            outcome=RECOVERY_SUBMITTED,
            event=event,
            facts=current.facts,
        )

    def recovery_statistics(self) -> RecoveryStatistics:
        return self.store.recovery_statistics()

    def observe_replica(
        self,
        replica_id: str,
        request_key: str,
        observed_fact_count: int,
        lagging: bool = True,
        observed_summary: Optional[str] = None,
    ) -> ReplicaObservation:
        return self.store.record_replica_observation(
            replica_id=replica_id,
            request_key=request_key,
            observed_fact_count=observed_fact_count,
            lagging=lagging,
            observed_summary=observed_summary,
        )

    def verify_replica_observation(self, observation_id: str) -> ReplicaObservation:
        return self.store.verify_replica_observation(observation_id)

    def get_replica_observation(self, observation_id: str) -> ReplicaObservation:
        return self.store.get_replica_observation(observation_id)

    def list_replica_observations(
        self, request_key: Optional[str] = None
    ) -> Sequence[ReplicaObservation]:
        return self.store.list_replica_observations(request_key)

    @staticmethod
    def _query_from_snapshot(snapshot: PostingSnapshot) -> PostingQueryResult:
        try:
            snapshot.validate_complete()
            facts = snapshot.facts()
        except ValueError as exc:
            raise IncompletePostingError(
                snapshot.request_key,
                snapshot.fact_count,
                snapshot.receipt.fact_count,
            ) from exc
        return PostingQueryResult(
            request_key=snapshot.request_key,
            status=COMPLETE,
            receipt=snapshot.receipt,
            facts=facts,
        )
