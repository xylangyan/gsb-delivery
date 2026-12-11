from __future__ import annotations

import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

from .errors import CommitTransportError
from .models import BatchPostingRequest, DetailLine
from .service import PostingRecoveryService
from .store import SqlitePostingStore

FAULT_ACK_LOST_AFTER_COMMIT = "ACK_LOST_AFTER_COMMIT"
FAULT_NOT_COMMITTED = "NOT_COMMITTED"

OLD_SHARED_KEY = "sample-old-shared-batch"
P_KEY = "sample-P-commit-ack-lost"
Q_KEY = "sample-Q-not-committed"
NEW_SHARED_KEY = "sample-new-same-display-batch"
INDEPENDENT_KEY = "sample-R-independent-batch"
SHARED_BATCH_NO = "BATCH-DISPLAY-SAME-001"


class SimulatedCommitAckLost(CommitTransportError):
    pass


class SimulatedCommitDisconnectBeforeCommit(CommitTransportError):
    pass


@dataclass(frozen=True)
class CommitFault:
    mode: str


def standard_requests() -> dict[str, BatchPostingRequest]:
    return {
        "old_shared": BatchPostingRequest(
            request_key=OLD_SHARED_KEY,
            batch_no=SHARED_BATCH_NO,
            details=(
                DetailLine(1, "SKU-OLD-A", 4),
                DetailLine(2, "SKU-OLD-B", 6),
            ),
            batch_quantity=10,
        ),
        "P": BatchPostingRequest(
            request_key=P_KEY,
            batch_no="BATCH-P-COMMITTED",
            details=(
                DetailLine(1, "SKU-P-A", 2),
                DetailLine(2, "SKU-P-B", 3),
            ),
            batch_quantity=5,
        ),
        "Q": BatchPostingRequest(
            request_key=Q_KEY,
            batch_no="BATCH-Q-UNCOMMITTED",
            details=(
                DetailLine(1, "SKU-Q-A", 1),
                DetailLine(2, "SKU-Q-B", 2),
            ),
            batch_quantity=3,
        ),
        "new_shared": BatchPostingRequest(
            request_key=NEW_SHARED_KEY,
            batch_no=SHARED_BATCH_NO,
            details=(
                DetailLine(1, "SKU-NEW-A", 2),
                DetailLine(2, "SKU-NEW-B", 5),
            ),
            batch_quantity=7,
        ),
        "independent": BatchPostingRequest(
            request_key=INDEPENDENT_KEY,
            batch_no="BATCH-R-INDEPENDENT",
            details=(
                DetailLine(1, "SKU-R-A", 1),
                DetailLine(2, "SKU-R-B", 1),
            ),
            batch_quantity=2,
        ),
    }


class FaultInjectingSqliteStore(SqlitePostingStore):
    def __init__(
        self,
        path: str | Path = ":memory:",
        faults: Optional[Mapping[str, CommitFault]] = None,
        clock: Optional[Any] = None,
    ):
        super().__init__(path=path, clock=clock)
        self.faults = dict(faults or {})

    def _commit_posting(self, gateway: Any, request_key: str) -> None:
        fault = self.faults.pop(request_key, None)
        if fault is None:
            gateway.commit()
            return
        if fault.mode == FAULT_ACK_LOST_AFTER_COMMIT:
            gateway.commit()
            raise SimulatedCommitAckLost(
                "simulated client connection lost after durable COMMIT "
                "and before the OK response was read",
                ConnectionResetError(54, "Simulated connection reset by peer"),
            )
        if fault.mode == FAULT_NOT_COMMITTED:
            gateway.rollback()
            raise SimulatedCommitDisconnectBeforeCommit(
                "simulated client connection lost before COMMIT was accepted",
                ConnectionResetError(54, "Simulated connection reset by peer"),
            )
        raise ValueError(f"Unknown commit fault mode: {fault.mode}")


@dataclass(frozen=True)
class ReplicaState:
    replica_id: str
    request_key: str
    fact_count: int
    complete: bool


class LaggingReplica:
    """A long-lived read snapshot that can remain behind the primary."""

    def __init__(
        self,
        store: SqlitePostingStore,
        replica_id: str = "lagging-replica-reader-1",
    ):
        self.store = store
        self.replica_id = replica_id
        self.gateway = store.connect()
        self.gateway.execute("BEGIN")
        self.gateway.fetch_one("SELECT COUNT(*) AS fact_probe FROM posting_receipts")

    def observe(self, request_key: str) -> ReplicaState:
        snapshot = self.store.read_snapshot_on_gateway(self.gateway, request_key)
        if snapshot is None:
            return ReplicaState(self.replica_id, request_key, 0, False)
        try:
            snapshot.validate_complete()
            complete = True
        except ValueError:
            complete = False
        return ReplicaState(
            replica_id=self.replica_id,
            request_key=request_key,
            fact_count=snapshot.fact_count,
            complete=complete,
        )

    def catch_up(self) -> None:
        self.gateway.rollback()
        self.gateway.execute("BEGIN")
        self.gateway.fetch_one("SELECT COUNT(*) AS fact_probe FROM posting_receipts")

    def close(self) -> None:
        self.gateway.close()


class IsolatedPostingLab:
    """A file-backed SQLite lab with real connections and injected commit faults."""

    def __init__(
        self,
        directory: Optional[str | Path] = None,
        faults: Optional[Mapping[str, CommitFault]] = None,
    ):
        self.directory = (
            Path(directory)
            if directory is not None
            else Path(tempfile.mkdtemp(prefix="posting-recovery-lab-"))
        )
        self.directory.mkdir(parents=True, exist_ok=True)
        self.db_path = self.directory / "posting_recovery.db"
        default_faults = {
            P_KEY: CommitFault(FAULT_ACK_LOST_AFTER_COMMIT),
            Q_KEY: CommitFault(FAULT_NOT_COMMITTED),
        }
        self.store = FaultInjectingSqliteStore(
            self.db_path,
            faults=default_faults if faults is None else faults,
        )
        self.store.initialize()
        self.service = PostingRecoveryService(self.store)
        self.requests = standard_requests()
        self.replica: Optional[LaggingReplica] = None

    def seed_existing_batches(self) -> None:
        self.service.submit(self.requests["old_shared"], actor="seed")
        self.service.submit(self.requests["new_shared"], actor="seed")
        self.replica = LaggingReplica(self.store)

    def close_replica(self) -> None:
        if self.replica is not None:
            self.replica.close()
            self.replica = None

    def cleanup(self, remove_directory: bool = False) -> None:
        self.close_replica()
        if remove_directory:
            shutil.rmtree(self.directory, ignore_errors=True)
