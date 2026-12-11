"""Ordered receipt ledger, in-flight intervals and bounded admission.

The ledger is the single source of truth for the "real in-flight peak":
every admitted processing episode emits one ``start`` receipt and exactly
one terminal ``end`` receipt.  The peak is recomputed by sweeping the
start/end sequence coordinates of the recorded intervals, independent of
the live counter high-water mark.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from .model import (
    ZONE_LABELS,
    EpisodeOutcome,
    Receipt,
    ReceiptKind,
)


class OverCapacityError(RuntimeError):
    """Raised if the in-flight counter ever exceeds the configured bound."""


class ReceiptLedger:
    """Append-only receipt stream plus open/closed episode intervals."""

    def __init__(self, max_pending: int = 2) -> None:
        self.max_pending = max_pending
        self._seq = 0
        self._start_ns = time.perf_counter_ns()
        self.receipts: list[Receipt] = []
        self.intervals: list[dict[str, Any]] = []
        self.current_in_flight = 0
        self.observed_peak = 0
        self._open: dict[str, dict[str, Any]] = {}

    @property
    def current_seq(self) -> int:
        return self._seq

    def _emit(self, kind: ReceiptKind | str, **fields: Any) -> Receipt:
        self._seq += 1
        now_ns = time.perf_counter_ns()
        kind_value = kind.value if isinstance(kind, ReceiptKind) else kind
        subscription_id = fields.get("subscription_id")
        if fields.get("zone") is None and subscription_id is not None:
            fields["zone"] = ZONE_LABELS.get(subscription_id)
        fields.setdefault("monotonic_ns", now_ns)
        fields.setdefault("elapsed_s", (now_ns - self._start_ns) / 1_000_000_000)
        receipt = Receipt(seq=self._seq, kind=kind_value, **fields)
        self.receipts.append(receipt)
        return receipt

    def record_subscription_open(
        self, subscription_id: str, generation: int
    ) -> Receipt:
        return self._emit(
            ReceiptKind.SUBSCRIPTION_OPEN,
            subscription_id=subscription_id,
            generation=generation,
            note="GraphQL inspection subscription opened",
        )

    def record_subscription_close(
        self, subscription_id: str, generation: int, *, reason: str
    ) -> Receipt:
        return self._emit(
            ReceiptKind.SUBSCRIPTION_CLOSE,
            subscription_id=subscription_id,
            generation=generation,
            reason=reason,
            note="GraphQL inspection subscription stream ended",
        )

    def open_episode(
        self,
        *,
        event_id: str,
        subscription_id: str,
        episode: int,
        phase: str = "details",
        generation: int | None = None,
    ) -> Receipt:
        """Open a real in-flight episode after admission was granted."""
        if self.current_in_flight >= self.max_pending:
            raise OverCapacityError(
                f"refusing to open {event_id}#{episode}: "
                f"{self.current_in_flight} already in flight "
                f"(limit {self.max_pending})"
            )
        self.current_in_flight += 1
        self.observed_peak = max(self.observed_peak, self.current_in_flight)
        key = f"{event_id}#{episode}"
        receipt = self._emit(
            ReceiptKind.START,
            event_id=event_id,
            subscription_id=subscription_id,
            episode=episode,
            phase=phase,
            generation=generation,
            in_flight=self.current_in_flight,
            note="episode admitted; start receipt",
        )
        self._open[key] = {
            "event_id": event_id,
            "subscription_id": subscription_id,
            "episode": episode,
            "generation": generation,
            "start_seq": receipt.seq,
        }
        return receipt

    def close_episode(self, key: str, outcome: EpisodeOutcome | str) -> Receipt | None:
        """Close an episode and record its start/end interval."""
        opened = self._open.pop(key, None)
        if opened is None:
            return None
        outcome_value = (
            outcome.value if isinstance(outcome, EpisodeOutcome) else outcome
        )
        self.current_in_flight -= 1
        receipt = self._emit(
            ReceiptKind.END,
            event_id=opened["event_id"],
            subscription_id=opened["subscription_id"],
            episode=opened["episode"],
            generation=opened["generation"],
            outcome=outcome_value,
            in_flight=self.current_in_flight,
            note=f"episode terminal outcome: {outcome_value}",
        )
        self.intervals.append(
            {
                "event_id": opened["event_id"],
                "subscription_id": opened["subscription_id"],
                "zone": ZONE_LABELS.get(opened["subscription_id"]),
                "episode": opened["episode"],
                "generation": opened["generation"],
                "start_seq": opened["start_seq"],
                "end_seq": receipt.seq,
                "outcome": outcome_value,
                "sequence_span": receipt.seq - opened["start_seq"],
            }
        )
        return receipt

    def record_dedup(
        self, subscription_id: str, event_id: str, *, note: str
    ) -> Receipt:
        return self._emit(
            ReceiptKind.DEDUP,
            subscription_id=subscription_id,
            event_id=event_id,
            note=note,
        )

    def record_reread(self, subscription_id: str, event_id: str) -> Receipt:
        return self._emit(
            ReceiptKind.REREAD,
            subscription_id=subscription_id,
            event_id=event_id,
            note="confirmed record served from archive; upstream not rerun",
        )

    def record_cancellation(
        self,
        *,
        subscription_id: str,
        reason: str,
        affected: list[str],
        generation: int,
        note: str | None = None,
    ) -> Receipt:
        return self._emit(
            ReceiptKind.CANCELLATION,
            subscription_id=subscription_id,
            reason=reason,
            generation=generation,
            affected=list(affected),
            note=note or f"cancellation receipt scoped to {subscription_id}",
        )

    def is_open(self, key: str) -> bool:
        return key in self._open

    def open_keys_for_subscription(self, subscription_id: str) -> list[str]:
        return [
            key
            for key, opened in self._open.items()
            if opened["subscription_id"] == subscription_id
        ]

    def has_interrupted_history(self, event_id: str) -> bool:
        return any(
            interval["event_id"] == event_id
            and interval["outcome"] == EpisodeOutcome.INTERRUPTED.value
            for interval in self.intervals
        )

    @staticmethod
    def peak_from_intervals(intervals: list[dict[str, Any]]) -> int:
        """Compute the true peak concurrency from start/end coordinates."""
        timeline = ReceiptLedger.peak_timeline(intervals)
        return max((point["active_after"] for point in timeline), default=0)

    @staticmethod
    def peak_timeline(intervals: list[dict[str, Any]]) -> list[dict[str, int]]:
        """Return the ordered sweep points with the active count after each."""
        points: list[tuple[int, int, str, str | None, int]] = []
        for interval in intervals:
            episode = int(interval.get("episode", 0))
            points.append(
                (
                    int(interval["start_seq"]),
                    1,
                    "start",
                    interval.get("event_id"),
                    episode,
                )
            )
            points.append(
                (
                    int(interval["end_seq"]),
                    -1,
                    "end",
                    interval.get("event_id"),
                    episode,
                )
            )
        points.sort(key=lambda point: point[0])
        active = 0
        timeline: list[dict[str, int]] = []
        for sequence, delta, kind, event_id, episode in points:
            active += delta
            timeline.append(
                {
                    "seq": sequence,
                    "transition": kind,
                    "event_id": event_id or "",
                    "episode": episode,
                    "delta": delta,
                    "active_after": active,
                }
            )
        return timeline

    def receipt_peak(self) -> int:
        return max(self.observed_peak, self.peak_from_intervals(self.intervals))


class AdmissionGate:
    """Global bounded admission shared by every subscription.

    Waiting episodes are counted separately from admitted (in-flight)
    episodes, so heavy load can grow the queue without ever growing the
    real in-flight count past ``limit``.
    """

    def __init__(self, limit: int = 2) -> None:
        self.limit = limit
        self.active = 0
        self.peak_active = 0
        self.waiting = 0
        self.peak_waiting = 0
        self._condition = asyncio.Condition()

    async def acquire(self) -> None:
        async with self._condition:
            self.waiting += 1
            self.peak_waiting = max(self.peak_waiting, self.waiting)
            try:
                while self.active >= self.limit:
                    await self._condition.wait()
            except BaseException:
                self.waiting -= 1
                raise
            self.waiting -= 1
            self.active += 1
            self.peak_active = max(self.peak_active, self.active)

    async def release(self) -> None:
        async with self._condition:
            self.active -= 1
            self._condition.notify_all()

    @asynccontextmanager
    async def admit(self) -> AsyncIterator[None]:
        await self.acquire()
        try:
            yield
        finally:
            await self.release()
