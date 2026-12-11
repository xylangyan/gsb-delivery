"""Coordinator driving the two GraphQL inspection subscriptions.

The coordinator keeps a single global admission gate (at most two
in-flight episodes) shared by the north and south subscriptions.  Each
subscription runs its own consumer task, so a blocked north detail call
never prevents the south events from being confirmed through the spare
slot.  Recovery is idempotent: confirmed replays are skipped, persisted
headers are not requested again and only missing details are filled.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from .archive import IdempotentArchive
from .gateway import ScriptedInspectionGateway, SubscriptionChannel
from .ledger import AdmissionGate, ReceiptLedger
from .model import (
    MAX_PENDING_EVENTS,
    Confirmation,
    ConfirmationStatus,
    ConnectionLost,
    EpisodeOutcome,
)


@dataclass
class SubscriptionRuntime:
    """Mutable runtime state for one subscription generation."""

    subscription_id: str
    channel: SubscriptionChannel
    generation: int
    task: asyncio.Task[None] | None = None
    status: str = "created"
    cancellation_emitted: bool = False
    cancel_reason: str = "operator_cancelled"
    interrupted_events: list[str] = field(default_factory=list)


class PatrolCoordinator:
    """Runs and reconciles the north/south inspection subscriptions."""

    def __init__(
        self,
        archive: IdempotentArchive,
        gateway: ScriptedInspectionGateway,
        *,
        max_pending: int = MAX_PENDING_EVENTS,
    ) -> None:
        self.archive = archive
        self.gateway = gateway
        self.max_pending = max_pending
        self.gate = AdmissionGate(max_pending)
        self.ledger = ReceiptLedger(max_pending)
        self.confirmations: list[Confirmation] = []
        self.runtimes: dict[str, SubscriptionRuntime] = {}
        self.reread_results: list[dict[str, Any]] = []
        self._attempts: dict[str, int] = {}
        self._generations: dict[str, int] = {}

    def start_subscription(
        self,
        subscription_id: str,
        channel: SubscriptionChannel | None = None,
    ) -> asyncio.Task[None]:
        """Start (or restart) a subscription consumer task."""
        if channel is None:
            channel = self.gateway.current_channel(subscription_id)
        if channel is None:
            raise ValueError(f"no channel available for {subscription_id}")
        generation = self._generations.get(subscription_id, 0) + 1
        self._generations[subscription_id] = generation
        runtime = SubscriptionRuntime(
            subscription_id=subscription_id,
            channel=channel,
            generation=generation,
        )
        task = asyncio.create_task(
            self._consume(runtime),
            name=f"inspection-patrol-{subscription_id}-generation-{generation}",
        )
        runtime.task = task
        self.runtimes[subscription_id] = runtime
        self.ledger.record_subscription_open(subscription_id, generation)
        return task

    async def cancel_subscription(
        self, subscription_id: str, *, reason: str = "operator_cancelled"
    ) -> None:
        """Cancel exactly one subscription and await its scoped receipt."""
        runtime = self.runtimes.get(subscription_id)
        if runtime is None or runtime.task is None or runtime.task.done():
            return
        runtime.cancel_reason = reason
        runtime.task.cancel()
        try:
            await runtime.task
        except asyncio.CancelledError:
            pass

    async def shutdown(self) -> None:
        """Cancel every live subscription at scenario teardown."""
        tasks = [
            runtime.task
            for runtime in self.runtimes.values()
            if runtime.task is not None and not runtime.task.done()
        ]
        for runtime in self.runtimes.values():
            if runtime.task is not None and not runtime.task.done():
                runtime.cancel_reason = "shutdown"
                runtime.task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def reread_confirmed(self, event_id: str) -> Any:
        """Read an already confirmed event from the archive without rerunning."""
        record = self.archive.reread(event_id)
        if record is None:
            raise KeyError(f"event {event_id} has no confirmed archive record")
        confirmation = Confirmation(
            event_id=event_id,
            subscription_id=record.subscription_id,
            status=ConfirmationStatus.REREAD.value,
            persisted=True,
            episode=self._attempts.get(event_id, 0),
            seq=self.ledger.current_seq,
            rows=len(record.rows),
            note=(
                "direct archive reread after an unrelated reconnect; "
                "upstream header/detail requests were not repeated"
            ),
        )
        self.confirmations.append(confirmation)
        self.ledger.record_reread(record.subscription_id, event_id)
        self.reread_results.append(
            {
                "event_id": event_id,
                "subscription_id": record.subscription_id,
                "zone": record.subscription_id,
                "rows": len(record.rows),
                "confirmation_status": record.confirmation_status,
            }
        )
        return record

    def _next_attempt(self, event_id: str) -> int:
        attempt = self._attempts.get(event_id, 0) + 1
        self._attempts[event_id] = attempt
        return attempt

    def _emit_cancellation(
        self, runtime: SubscriptionRuntime, *, reason: str, note: str | None = None
    ) -> None:
        if runtime.cancellation_emitted:
            return
        runtime.cancellation_emitted = True
        affected = list(dict.fromkeys(runtime.interrupted_events))
        self.ledger.record_cancellation(
            subscription_id=runtime.subscription_id,
            reason=reason,
            affected=affected,
            generation=runtime.generation,
            note=note,
        )

    async def _consume(self, runtime: SubscriptionRuntime) -> None:
        subscription_id = runtime.subscription_id
        try:
            async for envelope in runtime.channel:
                await self._handle_envelope(runtime, envelope)
        except ConnectionLost as exc:
            runtime.status = "lost"
            self._emit_cancellation(runtime, reason="connection_lost", note=str(exc))
            return
        except asyncio.CancelledError:
            runtime.status = "cancelled"
            self._emit_cancellation(runtime, reason=runtime.cancel_reason)
            raise
        except Exception as exc:  # pragma: no cover - defensive boundary
            runtime.status = "failed"
            self._emit_cancellation(
                runtime,
                reason=f"error:{type(exc).__name__}",
                note=str(exc),
            )
            raise
        else:
            runtime.status = "completed"
            self.ledger.record_subscription_close(
                subscription_id, runtime.generation, reason="stream_end"
            )

    async def _handle_envelope(
        self, runtime: SubscriptionRuntime, envelope: Any
    ) -> None:
        event_id = envelope.event_id
        subscription_id = runtime.subscription_id

        # Recovery replay of an already confirmed event (N0): acknowledge the
        # replay audit-wise but never open an episode or write the record again.
        if self.archive.is_confirmed(event_id):
            self.confirmations.append(
                Confirmation(
                    event_id=event_id,
                    subscription_id=subscription_id,
                    status=ConfirmationStatus.DUPLICATE_REPLAY.value,
                    persisted=False,
                    episode=self._attempts.get(event_id, 0),
                    seq=self.ledger.current_seq,
                    note=(
                        "upstream replayed an already confirmed event; "
                        "idempotent skip, archive record stays unique"
                    ),
                )
            )
            self.ledger.record_dedup(
                subscription_id,
                event_id,
                note="already confirmed before reconnect; replay deduplicated",
            )
            return

        attempt = self._next_attempt(event_id)
        episode_key = f"{event_id}#{attempt}"

        # Admission happens before the start receipt: queued episodes are not
        # counted as in-flight, so load can grow the queue but not the peak.
        async with self.gate.admit():
            start_receipt = self.ledger.open_episode(
                event_id=event_id,
                subscription_id=subscription_id,
                episode=attempt,
                generation=runtime.generation,
            )
            try:
                header = await self._ensure_header(event_id)
                rows = await self.gateway.fetch_details(event_id)

                recovered = self.ledger.has_interrupted_history(event_id)
                status = (
                    ConfirmationStatus.CONFIRMED_RECOVERED.value
                    if recovered
                    else ConfirmationStatus.STORED.value
                )
                _record, created = self.archive.store_confirmed(
                    event_id=event_id,
                    subscription_id=subscription_id,
                    header=header,
                    rows=rows,
                    confirmed_seq=start_receipt.seq,
                    confirmation_status=status,
                )
                self.confirmations.append(
                    Confirmation(
                        event_id=event_id,
                        subscription_id=subscription_id,
                        status=status,
                        persisted=created,
                        episode=attempt,
                        seq=self.ledger.current_seq,
                        rows=len(rows),
                        note=(
                            "recovery filled only the missing detail rows; "
                            "persisted header was reused"
                            if recovered
                            else "fresh event confirmed and persisted once"
                        ),
                    )
                )
                self.ledger.close_episode(episode_key, EpisodeOutcome.CONFIRMED)
            except asyncio.CancelledError:
                runtime.interrupted_events.append(event_id)
                self.ledger.close_episode(episode_key, EpisodeOutcome.CANCELLED)
                raise
            except ConnectionLost:
                runtime.interrupted_events.append(event_id)
                self.ledger.close_episode(episode_key, EpisodeOutcome.INTERRUPTED)
                raise
            except Exception:
                self.ledger.close_episode(episode_key, EpisodeOutcome.FAILED)
                raise

    async def _ensure_header(self, event_id: str) -> Any:
        if self.archive.has_header(event_id):
            # N1's header was already filed before the outage: reuse it and
            # do not issue another header request during recovery.
            return self.archive.get_header(event_id)
        header = await self.gateway.fetch_header(event_id)
        self.archive.save_header(header, source="upstream")
        return header
