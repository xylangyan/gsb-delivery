"""Qualification service for the quality control backend.

The service keeps the two device qualifications (:data:`INSPECTED` and
:data:`SPOT_SAMPLE`) fully independent: each one has its own responses,
confirmations and lifecycle, and every operation is additionally partitioned
by an effective scope so that a revocation in one scope never touches another
scope.

Business run numbers make every submission and confirmation idempotent.  When
an old response is redelivered, the stored result is returned unchanged
instead of being applied a second time.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from .models import (
    DEFAULT_SCOPE,
    ConfirmationReceipt,
    QualificationChange,
    QualificationKind,
    QualificationRecord,
    QualificationStatus,
    RunResponse,
    SamplingDelivery,
)

__all__ = ["QualificationService", "SamplingReceipt"]


@dataclass(frozen=True)
class SamplingReceipt:
    """Result of a sampling submission, preserving the delivery order.

    ``positions`` keeps every position of the real delivery receipt,
    including ``null`` positions whose required details failed, while
    ``responses`` holds one snapshot per named device.
    """

    run_id: str
    scope: str
    positions: tuple[SamplingDelivery, ...]
    responses: tuple[RunResponse, ...]


class QualificationService:
    """In-memory asynchronous backend for device qualifications."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._records: dict[
            tuple[str, str], dict[QualificationKind, QualificationRecord]
        ] = {}
        self._sampling_runs: dict[tuple[str, str], SamplingReceipt] = {}
        self._inspection_runs: dict[tuple[str, str], tuple[RunResponse, ...]] = {}
        self._confirmations: dict[
            tuple[str, str, QualificationKind], ConfirmationReceipt
        ] = {}

    async def submit_inspected(
        self, run_id: str, device_ids: list[str], *, scope: str = DEFAULT_SCOPE
    ) -> tuple[RunResponse, ...]:
        """Submit a real delivery receipt for the inspected qualification."""
        async with self._lock:
            key = (run_id, scope)
            if key in self._inspection_runs:
                return self._inspection_runs[key]
            responses = tuple(
                self._apply_response(
                    device_id,
                    QualificationKind.INSPECTED,
                    scope,
                    run_id,
                    False,
                )
                for device_id in device_ids
            )
            self._inspection_runs[key] = responses
            return responses

    async def submit_sampling(
        self,
        run_id: str,
        deliveries: list[SamplingDelivery],
        *,
        scope: str = DEFAULT_SCOPE,
    ) -> SamplingReceipt:
        """Submit a real sampling receipt, preserving its positions.

        A position with failed required details keeps the device's sampling
        permission and marks it as pending supplement instead of revoking it.
        """
        async with self._lock:
            key = (run_id, scope)
            if key in self._sampling_runs:
                return self._sampling_runs[key]
            positions = tuple(deliveries)
            responses = tuple(
                self._apply_response(
                    delivery.device_id,
                    QualificationKind.SPOT_SAMPLE,
                    scope,
                    run_id,
                    not delivery.details_complete,
                )
                for delivery in positions
                if delivery.device_id is not None
            )
            receipt = SamplingReceipt(run_id, scope, positions, responses)
            self._sampling_runs[key] = receipt
            return receipt

    async def confirm(
        self,
        run_id: str,
        *,
        scope: str = DEFAULT_SCOPE,
        inspected: list[str] | None = None,
        sampling: list[str] | None = None,
    ) -> ConfirmationReceipt:
        """Confirm the qualifications requested in a confirmation condition.

        Only the qualification kinds that are actually present in the
        condition are touched; the other kind keeps its current state.  An
        empty sampling list revokes the sampling qualifications of the scope.
        Redelivering a confirmation returns the original receipt.
        """
        async with self._lock:
            requests: list[tuple[QualificationKind, list[str]]] = []
            if inspected is not None:
                requests.append((QualificationKind.INSPECTED, inspected))
            if sampling is not None:
                requests.append((QualificationKind.SPOT_SAMPLE, sampling))

            changes: list[QualificationChange] = []
            changed_kinds: list[QualificationKind] = []
            for kind, device_ids in requests:
                confirmation_key = (run_id, scope, kind)
                if confirmation_key in self._confirmations:
                    receipt = self._confirmations[confirmation_key]
                    changes.extend(receipt.changes)
                    changed_kinds.append(kind)
                    continue
                if kind is QualificationKind.INSPECTED:
                    kind_changes = self._confirm_inspected(run_id, scope, device_ids)
                else:
                    kind_changes = self._confirm_sampling(run_id, scope, device_ids)
                receipt = ConfirmationReceipt(
                    run_id, scope, (kind,), tuple(kind_changes)
                )
                self._confirmations[confirmation_key] = receipt
                changes.extend(kind_changes)
                changed_kinds.append(kind)

            return ConfirmationReceipt(
                run_id, scope, tuple(changed_kinds), tuple(changes)
            )

    async def get_device(
        self, device_id: str, *, scope: str = DEFAULT_SCOPE
    ) -> dict[QualificationKind, QualificationRecord] | None:
        """Return the latest qualifications of a device in a scope."""
        async with self._lock:
            records = self._records.get((device_id, scope))
            return dict(records) if records is not None else None

    async def get_run_responses(
        self, run_id: str, kind: QualificationKind, *, scope: str = DEFAULT_SCOPE
    ) -> tuple[RunResponse, ...] | SamplingReceipt | None:
        """Look up the real response stored for a business run."""
        async with self._lock:
            if kind is QualificationKind.INSPECTED:
                return self._inspection_runs.get((run_id, scope))
            return self._sampling_runs.get((run_id, scope))

    async def get_confirmation(
        self,
        run_id: str,
        kind: QualificationKind,
        *,
        scope: str = DEFAULT_SCOPE,
    ) -> ConfirmationReceipt | None:
        """Look up the confirmed version stored for a business run."""
        async with self._lock:
            return self._confirmations.get((run_id, scope, kind))

    def _apply_response(
        self,
        device_id: str,
        kind: QualificationKind,
        scope: str,
        run_id: str,
        pending_supplement: bool,
    ) -> RunResponse:
        records = self._records.setdefault((device_id, scope), {})
        record = records.get(kind)
        status = (
            QualificationStatus.PENDING_SUPPLEMENT
            if pending_supplement
            else QualificationStatus.GRANTED
        )
        if record is None:
            record = QualificationRecord(
                device_id=device_id,
                kind=kind,
                scope=scope,
                status=status,
                run_id=run_id,
                response_version=1,
                pending_supplement=pending_supplement,
            )
            records[kind] = record
        else:
            record.response_version += 1
            record.run_id = run_id
            record.status = status
            record.pending_supplement = pending_supplement
        return RunResponse(
            run_id=record.run_id,
            scope=scope,
            kind=kind,
            device_id=device_id,
            response_version=record.response_version,
            status=record.status,
            pending_supplement=record.pending_supplement,
        )

    def _confirm_inspected(
        self, run_id: str, scope: str, device_ids: list[str]
    ) -> list[QualificationChange]:
        changes = []
        for device_id in device_ids:
            record = self._records.get((device_id, scope), {}).get(
                QualificationKind.INSPECTED
            )
            if record is None:
                continue
            record.confirmed_version = record.response_version
            changes.append(self._change_from_record(run_id, record))
        return changes

    def _confirm_sampling(
        self, run_id: str, scope: str, device_ids: list[str]
    ) -> list[QualificationChange]:
        confirmed = set(device_ids)
        changes: list[QualificationChange] = []
        for (device_id, record_scope), qualifications in list(self._records.items()):
            if record_scope != scope:
                continue
            record = qualifications.get(QualificationKind.SPOT_SAMPLE)
            if record is None:
                continue
            if device_id in confirmed:
                record.confirmed_version = record.response_version
                changes.append(self._change_from_record(run_id, record))
            else:
                del qualifications[QualificationKind.SPOT_SAMPLE]
                changes.append(
                    QualificationChange(
                        device_id=device_id,
                        kind=QualificationKind.SPOT_SAMPLE,
                        scope=scope,
                        status=QualificationStatus.REVOKED,
                        run_id=run_id,
                        response_version=record.response_version,
                        confirmed_version=record.response_version,
                    )
                )
        return changes

    @staticmethod
    def _change_from_record(
        run_id: str, record: QualificationRecord
    ) -> QualificationChange:
        return QualificationChange(
            device_id=record.device_id,
            kind=record.kind,
            scope=record.scope,
            status=record.status,
            run_id=run_id,
            response_version=record.response_version,
            confirmed_version=record.confirmed_version,
        )
