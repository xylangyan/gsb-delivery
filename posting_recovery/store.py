from __future__ import annotations

import sqlite3
import uuid
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from .errors import RequestKeyAlreadyExists
from .models import (
    ORIGIN_RECOVERY,
    STATUS_COMMITTED,
    BatchHeaderRecord,
    BatchPostingRequest,
    DetailLine,
    RecoveryEvent,
    RecoveryStatistics,
    ReplicaObservation,
    SubmissionReceipt,
    utc_now,
)
from .schema import SQLITE_SCHEMA_STATEMENTS

RECEIPT_COLUMNS = (
    "request_key, batch_no, payload_digest, detail_count, total_quantity, "
    "fact_count, origin, status, created_at, committed_at"
)

SELECT_RECEIPT = f"SELECT {RECEIPT_COLUMNS} FROM posting_receipts WHERE request_key = ?"
SELECT_HEADER = (
    "SELECT request_key, batch_no, total_quantity, created_at "
    "FROM posting_batch_headers WHERE request_key = ?"
)
SELECT_DETAILS = (
    "SELECT request_key, line_no, item_code, quantity "
    "FROM posting_detail_lines WHERE request_key = ? ORDER BY line_no"
)
INSERT_RECEIPT = f"""
    INSERT INTO posting_receipts (
        {RECEIPT_COLUMNS}
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""
INSERT_HEADER = """
    INSERT INTO posting_batch_headers (
        request_key, batch_no, total_quantity, created_at
    ) VALUES (?, ?, ?, ?)
"""
INSERT_DETAIL = """
    INSERT INTO posting_detail_lines (
        request_key, line_no, item_code, quantity
    ) VALUES (?, ?, ?, ?)
"""
INSERT_RECOVERY_EVENT = """
    INSERT INTO recovery_events (
        event_id, request_key, actor, outcome, detail, created_at
    ) VALUES (?, ?, ?, ?, ?, ?)
"""
INSERT_REPLICA_OBSERVATION = """
    INSERT INTO replica_observations (
        observation_id, replica_id, request_key, observed_fact_count,
        saw_posting, lagging, observed_summary, observed_at,
        verification_status, verified_at, primary_fact_count,
        verification_detail
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""
UPDATE_REPLICA_OBSERVATION = """
    UPDATE replica_observations
    SET verification_status = ?, verified_at = ?,
        primary_fact_count = ?, verification_detail = ?
    WHERE observation_id = ?
"""


class ConnectionGateway:
    """Minimal connection interface implemented by database adapters."""

    def execute(self, sql: str, params: Sequence[Any] = ()) -> Any:
        raise NotImplementedError

    def fetch_one(
        self, sql: str, params: Sequence[Any] = ()
    ) -> Optional[Mapping[str, Any]]:
        raise NotImplementedError

    def fetch_all(
        self, sql: str, params: Sequence[Any] = ()
    ) -> Sequence[Mapping[str, Any]]:
        raise NotImplementedError

    def commit(self) -> None:
        raise NotImplementedError

    def rollback(self) -> None:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError


class SqliteGateway(ConnectionGateway):
    def __init__(self, connection: sqlite3.Connection):
        self.connection = connection

    @staticmethod
    def _normalize_parameter(value: Any) -> Any:
        if isinstance(value, datetime):
            return value.isoformat()
        return value

    def execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        normalized = tuple(self._normalize_parameter(value) for value in params)
        return self.connection.execute(sql, normalized)

    def fetch_one(
        self, sql: str, params: Sequence[Any] = ()
    ) -> Optional[dict[str, Any]]:
        row = self.execute(sql, params).fetchone()
        return dict(row) if row is not None else None

    def fetch_all(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        return [dict(row) for row in self.execute(sql, params).fetchall()]

    def commit(self) -> None:
        self.connection.commit()

    def rollback(self) -> None:
        self.connection.rollback()

    def close(self) -> None:
        self.connection.close()


class BasePostingStore:
    schema_statements: Sequence[str] = ()
    begin_write_sql = "BEGIN"
    duplicate_error_types: tuple[type[BaseException], ...] = (sqlite3.IntegrityError,)

    def __init__(self, clock: Optional[Any] = None):
        self._clock = clock or utc_now

    def now(self) -> datetime:
        value = self._clock()
        if isinstance(value, datetime):
            return value
        return utc_now()

    def initialize(self) -> None:
        gateway = self.connect()
        try:
            for statement in self.schema_statements:
                gateway.execute(statement)
        finally:
            gateway.close()

    def connect(self) -> ConnectionGateway:
        raise NotImplementedError

    def _load_snapshot(
        self, gateway: ConnectionGateway, request_key: str
    ) -> Optional[Any]:
        receipt_row = gateway.fetch_one(SELECT_RECEIPT, (request_key,))
        if receipt_row is None:
            return None
        header_row = gateway.fetch_one(SELECT_HEADER, (request_key,))
        if header_row is None:
            from .models import PostingSnapshot

            return PostingSnapshot(
                receipt=SubmissionReceipt.from_row(receipt_row),
                header=BatchHeaderRecord(
                    request_key=request_key,
                    batch_no=receipt_row["batch_no"],
                    total_quantity=int(receipt_row["total_quantity"]),
                    created_at=SubmissionReceipt.from_row(receipt_row).created_at,
                ),
                details=(),
            )
        detail_rows = gateway.fetch_all(SELECT_DETAILS, (request_key,))
        details = tuple(
            DetailLine(
                line_no=int(row["line_no"]),
                item_code=row["item_code"],
                quantity=int(row["quantity"]),
            )
            for row in detail_rows
        )
        from .models import PostingSnapshot

        return PostingSnapshot(
            receipt=SubmissionReceipt.from_row(receipt_row),
            header=BatchHeaderRecord.from_row(header_row),
            details=details,
        )

    def read_snapshot(self, request_key: str) -> Optional[Any]:
        gateway = self.connect()
        try:
            gateway.execute("BEGIN")
            return self._load_snapshot(gateway, request_key)
        finally:
            with suppress(Exception):
                gateway.rollback()
            gateway.close()

    def read_snapshot_on_gateway(
        self, gateway: ConnectionGateway, request_key: str
    ) -> Optional[Any]:
        return self._load_snapshot(gateway, request_key)

    def _commit_posting(self, gateway: ConnectionGateway, request_key: str) -> None:
        gateway.commit()

    def save_posting(
        self,
        request: BatchPostingRequest,
        origin: str,
    ) -> SubmissionReceipt:
        gateway = self.connect()
        try:
            gateway.execute(self.begin_write_sql)
            existing = gateway.fetch_one(
                "SELECT request_key FROM posting_receipts WHERE request_key = ?",
                (request.request_key,),
            )
            if existing is not None:
                raise RequestKeyAlreadyExists(request.request_key)

            committed_at = self.now()
            receipt = SubmissionReceipt(
                request_key=request.request_key,
                batch_no=request.batch_no,
                payload_digest=request.payload_digest,
                detail_count=request.detail_count,
                total_quantity=request.batch_quantity,
                fact_count=request.fact_count,
                origin=origin,
                status=STATUS_COMMITTED,
                created_at=committed_at,
                committed_at=committed_at,
            )
            gateway.execute(
                INSERT_RECEIPT,
                (
                    receipt.request_key,
                    receipt.batch_no,
                    receipt.payload_digest,
                    receipt.detail_count,
                    receipt.total_quantity,
                    receipt.fact_count,
                    receipt.origin,
                    receipt.status,
                    receipt.created_at,
                    receipt.committed_at,
                ),
            )
            gateway.execute(
                INSERT_HEADER,
                (
                    request.request_key,
                    request.batch_no,
                    request.batch_quantity,
                    committed_at,
                ),
            )
            for detail in request.details:
                gateway.execute(
                    INSERT_DETAIL,
                    (
                        request.request_key,
                        detail.line_no,
                        detail.item_code,
                        detail.quantity,
                    ),
                )
            self._commit_posting(gateway, request.request_key)
            return receipt
        except RequestKeyAlreadyExists:
            with suppress(Exception):
                gateway.rollback()
            raise
        except Exception as exc:
            with suppress(Exception):
                gateway.rollback()
            if isinstance(exc, self.duplicate_error_types):
                raise RequestKeyAlreadyExists(request.request_key) from exc
            raise
        finally:
            gateway.close()

    def record_recovery_event(
        self,
        request_key: str,
        outcome: str,
        actor: str = "on-call",
        detail: Optional[str] = None,
    ) -> RecoveryEvent:
        event_id = uuid.uuid4().hex
        created_at = self.now()
        gateway = self.connect()
        try:
            gateway.execute(
                INSERT_RECOVERY_EVENT,
                (
                    event_id,
                    request_key,
                    actor,
                    outcome,
                    detail,
                    created_at,
                ),
            )
            gateway.commit()
        finally:
            gateway.close()
        return RecoveryEvent(
            event_id=event_id,
            request_key=request_key,
            actor=actor,
            outcome=outcome,
            detail=detail,
            created_at=created_at,
        )

    def recovery_statistics(self) -> RecoveryStatistics:
        gateway = self.connect()
        try:
            rows = gateway.fetch_all(
                "SELECT outcome, COUNT(*) AS event_count FROM recovery_events "
                "GROUP BY outcome"
            )
            outcome_counts = {row["outcome"]: int(row["event_count"]) for row in rows}
            receipt_row = gateway.fetch_one(
                "SELECT COUNT(*) AS receipt_count FROM posting_receipts "
                "WHERE origin = ?",
                (ORIGIN_RECOVERY,),
            )
        finally:
            gateway.close()
        return RecoveryStatistics(
            recovery_calls=sum(outcome_counts.values()),
            effective_submissions=outcome_counts.get("SUBMITTED", 0),
            existing_receipt_returns=outcome_counts.get("EXISTING_COMMITTED", 0),
            race_existing_returns=outcome_counts.get("RACE_EXISTING", 0),
            recovery_receipt_count=int(receipt_row["receipt_count"])
            if receipt_row
            else 0,
            outcomes=outcome_counts,
        )

    def record_replica_observation(
        self,
        replica_id: str,
        request_key: str,
        observed_fact_count: int,
        lagging: bool = True,
        observed_summary: Optional[str] = None,
    ) -> ReplicaObservation:
        observation_id = uuid.uuid4().hex
        observed_at = self.now()
        gateway = self.connect()
        try:
            gateway.execute(
                INSERT_REPLICA_OBSERVATION,
                (
                    observation_id,
                    replica_id,
                    request_key,
                    observed_fact_count,
                    1 if observed_fact_count > 0 else 0,
                    1 if lagging else 0,
                    observed_summary,
                    observed_at,
                    "PENDING_VERIFICATION",
                    None,
                    None,
                    None,
                ),
            )
            gateway.commit()
        finally:
            gateway.close()
        return self.get_replica_observation(observation_id)

    def get_replica_observation(self, observation_id: str) -> ReplicaObservation:
        gateway = self.connect()
        try:
            row = gateway.fetch_one(
                "SELECT * FROM replica_observations WHERE observation_id = ?",
                (observation_id,),
            )
        finally:
            gateway.close()
        if row is None:
            raise KeyError(observation_id)
        return ReplicaObservation.from_row(row)

    def list_replica_observations(
        self, request_key: Optional[str] = None
    ) -> list[ReplicaObservation]:
        gateway = self.connect()
        try:
            if request_key is None:
                rows = gateway.fetch_all(
                    "SELECT * FROM replica_observations ORDER BY observed_at, observation_id"
                )
            else:
                rows = gateway.fetch_all(
                    "SELECT * FROM replica_observations WHERE request_key = ? "
                    "ORDER BY observed_at, observation_id",
                    (request_key,),
                )
        finally:
            gateway.close()
        return [ReplicaObservation.from_row(row) for row in rows]

    def verify_replica_observation(self, observation_id: str) -> ReplicaObservation:
        observation = self.get_replica_observation(observation_id)
        snapshot = self.read_snapshot(observation.request_key)
        verified_at = self.now()
        if snapshot is None:
            status = "PRIMARY_CONFIRMED_ABSENT"
            primary_fact_count = 0
            detail = "authoritative primary has no committed aggregate"
        else:
            try:
                snapshot.validate_complete()
            except ValueError as exc:
                status = "REPLICA_INCONSISTENT"
                primary_fact_count = snapshot.fact_count
                detail = str(exc)
            else:
                status = "PRIMARY_CONFIRMED_COMMITTED"
                primary_fact_count = snapshot.fact_count
                detail = (
                    f"primary returns {primary_fact_count} complete facts "
                    f"for key {observation.request_key}"
                )
        gateway = self.connect()
        try:
            gateway.execute(
                UPDATE_REPLICA_OBSERVATION,
                (
                    status,
                    verified_at,
                    primary_fact_count,
                    detail,
                    observation_id,
                ),
            )
            gateway.commit()
        finally:
            gateway.close()
        return self.get_replica_observation(observation_id)

    def list_snapshots_by_batch_no(self, batch_no: str) -> list[Any]:
        gateway = self.connect()
        try:
            gateway.execute("BEGIN")
            rows = gateway.fetch_all(
                "SELECT request_key FROM posting_receipts WHERE batch_no = ? "
                "ORDER BY committed_at, request_key",
                (batch_no,),
            )
            return [self._load_snapshot(gateway, row["request_key"]) for row in rows]
        finally:
            with suppress(Exception):
                gateway.rollback()
            gateway.close()


class SqlitePostingStore(BasePostingStore):
    schema_statements = SQLITE_SCHEMA_STATEMENTS
    begin_write_sql = "BEGIN IMMEDIATE"

    def __init__(self, path: str | Path = ":memory:", clock: Optional[Any] = None):
        super().__init__(clock=clock)
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)

    def connect(self) -> SqliteGateway:
        connection = sqlite3.connect(
            self.path,
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("PRAGMA foreign_keys = ON")
        return SqliteGateway(connection)

    def initialize(self) -> None:
        super().initialize()
        if self.path != ":memory:":
            gateway = self.connect()
            try:
                gateway.execute("PRAGMA journal_mode = WAL")
            finally:
                gateway.close()
