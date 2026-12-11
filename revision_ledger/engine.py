"""Reconciliation engine: receipt-backed, restart-safe revision ingestion.

The engine replaces the old cleaning rule that merged SQL NULL and MySQL zero
dates into one "unknown" bucket and resumed from the maximum business day.
That rule silently skipped a late correction dated earlier than the current
maximum day (B corrected from a zero date to the 6th while C already sat on the
7th).

Here the continuation position is reconciled with the receipts actually
obtained from the source:

* every fetched page becomes a :class:`ReadReceipt`;
* page rows are applied with ``(scope, key, revision)`` and an idempotency
  event key, so replaying a page after a reopen never duplicates a revision;
* the checkpoint advances to the receipt's ``next_token`` in the same
  transaction as the page application;
* if the checkpoint is missing or disagrees with the latest receipt, the
  resume token is rebuilt from that receipt, so a page containing only B's
  correction that was read without fetching the next page still continues at
  the right place and the same-day sibling row is not skipped.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .dates import DateProvenance, parse_source_date
from .model import (
    OfficialItem,
    Page,
    ReadReceipt,
    ResumePosition,
    SourceRevision,
)
from .source import SourceReader
from .store import LedgerStore


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class PageIngestResult:
    receipt: ReadReceipt
    newly_applied: list[str] = field(default_factory=list)
    already_present: list[str] = field(default_factory=list)
    checkpoint_token: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt": self.receipt.to_dict(),
            "newly_applied": self.newly_applied,
            "already_present": self.already_present,
            "checkpoint_token": self.checkpoint_token,
        }


@dataclass
class RunReport:
    scope: str
    pages_fetched: int = 0
    pages_ingested: int = 0
    newly_applied: list[str] = field(default_factory=list)
    already_present: list[str] = field(default_factory=list)
    receipts: list[dict[str, Any]] = field(default_factory=list)
    final_position: ResumePosition | None = None
    stopped_early: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "pages_fetched": self.pages_fetched,
            "pages_ingested": self.pages_ingested,
            "newly_applied": self.newly_applied,
            "already_present": self.already_present,
            "receipts": self.receipts,
            "final_position": (
                self.final_position.to_dict() if self.final_position else None
            ),
            "stopped_early": self.stopped_early,
        }


class ReconciliationEngine:
    """Ingest source pages into a :class:`LedgerStore`."""

    def __init__(
        self,
        store: LedgerStore,
        source: SourceReader,
        *,
        scope: str = "originals",
        clock: Any = utc_now_iso,
    ) -> None:
        self.store = store
        self.source = source
        self.scope = scope
        self._clock = clock

    @classmethod
    def open(
        cls,
        path: str,
        source: SourceReader,
        *,
        scope: str = "originals",
    ) -> "ReconciliationEngine":
        return cls(LedgerStore(path), source, scope=scope)

    def close(self) -> None:
        self.store.close()

    # ------------------------------------------------------------- checkpoint

    def reconcile_position(self) -> ResumePosition:
        """Return the token to fetch next, cross-checked against receipts.

        The stored checkpoint is trusted only when it matches the latest
        durable receipt.  Otherwise the latest receipt is the authority for
        what was actually obtained, and its ``next_token`` is the resume
        point.
        """
        checkpoint = self.store.get_checkpoint(self.scope)
        latest = self.store.latest_receipt(self.scope)

        if checkpoint is not None and latest is not None:
            if checkpoint["receipt_id"] == latest["receipt_id"]:
                return ResumePosition(
                    scope=self.scope,
                    next_token=checkpoint["next_token"],
                    receipt_id=checkpoint["receipt_id"],
                    page_token=checkpoint["page_token"],
                    source="checkpoint",
                )

        if latest is not None:
            return ResumePosition(
                scope=self.scope,
                next_token=latest["next_token"],
                receipt_id=latest["receipt_id"],
                page_token=latest["page_token"],
                source="receipt_reconciled",
            )

        if checkpoint is not None and checkpoint["next_token"]:
            return ResumePosition(
                scope=self.scope,
                next_token=checkpoint["next_token"],
                receipt_id=checkpoint["receipt_id"],
                page_token=checkpoint["page_token"],
                source="checkpoint",
            )

        return ResumePosition(
            scope=self.scope,
            next_token=None,
            receipt_id=None,
            page_token=None,
            source="fresh",
        )

    # --------------------------------------------------------------- ingestion

    def ingest_page(
        self,
        page: Page,
        *,
        received_at: str | None = None,
        receipt_id: str | None = None,
        note: str | None = None,
    ) -> PageIngestResult:
        """Apply one fetched page idempotently and persist its receipt."""
        timestamp = received_at or self._clock()
        receipt = ReadReceipt.for_page(
            page,
            scope=self.scope,
            received_at=timestamp,
            receipt_id=receipt_id,
            note=note,
        )

        newly_applied: list[str] = []
        already_present: list[str] = []
        with self.store.transaction() as conn:
            for revision in page.rows:
                inserted = self.store.apply_revision(
                    revision,
                    scope=self.scope,
                    receipt_id=receipt.receipt_id,
                    received_at=timestamp,
                    conn=conn,
                )
                if inserted:
                    newly_applied.append(revision.identity)
                else:
                    already_present.append(revision.identity)

            self.store.record_receipt(receipt, conn=conn)
            self.store.save_checkpoint(
                scope=self.scope,
                next_token=page.next_token,
                page_token=page.token,
                position=page.position + len(page.rows),
                receipt_id=receipt.receipt_id,
                updated_at=timestamp,
                note=note,
                conn=conn,
            )
        return PageIngestResult(
            receipt=receipt,
            newly_applied=newly_applied,
            already_present=already_present,
            checkpoint_token=page.next_token,
        )

    def run(
        self,
        *,
        max_pages: int | None = None,
        start_token: str | None = None,
        stop_after_token: str | None = None,
    ) -> RunReport:
        """Fetch and ingest pages until the source is exhausted.

        ``max_pages`` bounds the number of pages pulled in this session; this
        reproduces a read that obtained one page (e.g. B's correction) but
        never fetched the next page.  ``start_token`` overrides the receipt
        reconciled position (mainly for tests).
        """
        report = RunReport(scope=self.scope)
        position = (
            ResumePosition(
                scope=self.scope,
                next_token=start_token,
                receipt_id=None,
                page_token=None,
                source="caller",
            )
            if start_token is not None
            else self.reconcile_position()
        )
        token = position.next_token

        if start_token is None and token is None and position.source != "fresh":
            latest = self.store.latest_receipt(self.scope)
            if latest is not None and not latest["has_next"]:
                report.final_position = position
                return report

        while True:
            if max_pages is not None and report.pages_fetched >= max_pages:
                report.stopped_early = True
                break
            page = self.source.fetch_page(token)
            report.pages_fetched += 1
            result = self.ingest_page(page)
            report.pages_ingested += 1
            report.newly_applied.extend(result.newly_applied)
            report.already_present.extend(result.already_present)
            report.receipts.append(result.receipt.to_dict())

            if stop_after_token is not None and page.token == stop_after_token:
                report.stopped_early = True
                break
            if not page.has_next or page.next_token is None:
                break
            token = page.next_token

        report.final_position = self.reconcile_position()
        return report

    def resume(self, *, max_pages: int | None = None) -> RunReport:
        """Reopen entry point: reconcile from receipts and continue."""
        return self.run(max_pages=max_pages)

    # -------------------------------------------------------------- projection

    def official_ledger(self, *, keys: list[str] | None = None) -> dict[str, Any]:
        """Project the current confirmed/latest state into day buckets.

        For each record key the newest source revision (by monotonic
        ``revision``) is authoritative.  Its classified date decides the
        bucket: valid dates land on their business day; SQL NULL stays in an
        explicit ``source_null_pending`` list; a current zero date is reported
        as a ``zero_date_anomaly`` rather than being hidden or rewritten.
        """
        selected_keys = keys or self.store.all_keys(self.scope)
        by_day: dict[str, list[OfficialItem]] = {}
        null_pending: list[OfficialItem] = []
        zero_anomalies: list[OfficialItem] = []
        unparsed: list[OfficialItem] = []

        for key in selected_keys:
            current = self.store.latest_version(self.scope, key)
            if current is None:
                continue
            confirmation = self.store.confirmation_for(
                self.scope, key, current["revision"]
            )
            item = OfficialItem(
                key=key,
                revision=current["revision"],
                day=current["business_day"],
                provenance=current["date_kind"],
                raw_date=current["raw_date"],
                confirmed=confirmation is not None
                or current["confirmation_id"] is not None,
                confirmation_id=(
                    confirmation["confirmation_id"]
                    if confirmation
                    else current["confirmation_id"]
                ),
                payload=current["payload"],
            )
            kind = DateProvenance(current["date_kind"])
            if kind is DateProvenance.VALID_DATE:
                by_day.setdefault(current["business_day"], []).append(item)
            elif kind is DateProvenance.SQL_NULL:
                null_pending.append(item)
            elif kind is DateProvenance.MYSQL_ZERO_DATE:
                zero_anomalies.append(item)
            else:
                unparsed.append(item)

        for day_items in by_day.values():
            day_items.sort(key=lambda item: (item.key, item.revision))
        return {
            "scope": self.scope,
            "by_day": {
                day: [item.to_dict() for item in items]
                for day, items in sorted(by_day.items())
            },
            "source_null_pending": [item.to_dict() for item in null_pending],
            "zero_date_anomalies": [item.to_dict() for item in zero_anomalies],
            "unparsed": [item.to_dict() for item in unparsed],
        }

    def history(self, key: str) -> list[dict[str, Any]]:
        """Append-only version history for one original, raw dates intact."""
        return self.store.list_versions(self.scope, key)

    def confirmed_version(self, key: str) -> dict[str, Any] | None:
        """Return the version explicitly marked confirmed for ``key``."""
        return self.store.confirmed_version(self.scope, key)

    def versions_on_day(self, day: str) -> list[dict[str, Any]]:
        """All revisions that displayed ``day``, including same-day twins."""
        return self.store.list_day_versions(self.scope, day)

    def old_report(self, *, as_of_revision: int | None = None) -> dict[str, Any]:
        """Render the historical report view.

        The old report must still show B's original MySQL zero date.  With
        ``as_of_revision`` the view is restricted to revisions at or below the
        given revision per key (a point-in-time report); otherwise every stored
        version is included.  Raw anomaly values are never rewritten.
        """
        records: dict[str, list[dict[str, Any]]] = {}
        for key in self.store.all_keys(self.scope):
            versions = self.store.list_versions(self.scope, key)
            if as_of_revision is not None:
                versions = [v for v in versions if v["revision"] <= as_of_revision]
            records[key] = versions
        return {
            "report": "old-source-report",
            "scope": self.scope,
            "as_of_revision": as_of_revision,
            "records": records,
        }


@dataclass
class LegacyCleanseResult:
    """The output of the superseded cleaning strategy."""

    unknown_keys: list[str]
    unknown_raw: dict[str, Any]
    resume_business_day: str | None
    by_day: dict[str, list[str]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "unknown_keys": self.unknown_keys,
            "unknown_raw": self.unknown_raw,
            "resume_business_day": self.resume_business_day,
            "by_day": self.by_day,
        }


def legacy_cleanse(rows: list[SourceRevision]) -> LegacyCleanseResult:
    """Reproduce the old cleaning rule for the before/after comparison.

    SQL NULL and MySQL zero dates were both dumped into ``未知`` and the
    continuation point was the maximum valid business day.  Because that
    cursor only moves forward by day, a later correction dated on an earlier
    day (B -> the 6th while C is on the 7th) is never revisited.
    """
    unknown_keys: list[str] = []
    unknown_raw: dict[str, Any] = {}
    by_day: dict[str, list[str]] = {}
    valid_days: list[str] = []

    for row in rows:
        source_date = parse_source_date(row.date_value)
        if source_date.kind in (
            DateProvenance.SQL_NULL,
            DateProvenance.MYSQL_ZERO_DATE,
        ):
            unknown_keys.append(row.key)
            unknown_raw[row.key] = row.date_value
        elif source_date.kind is DateProvenance.VALID_DATE:
            day = source_date.business_day
            valid_days.append(day)
            by_day.setdefault(day, []).append(row.key)

    resume_day = max(valid_days) if valid_days else None
    return LegacyCleanseResult(
        unknown_keys=sorted(set(unknown_keys)),
        unknown_raw=unknown_raw,
        resume_business_day=resume_day,
        by_day={day: sorted(keys) for day, keys in sorted(by_day.items())},
    )


def legacy_forward_cursor_skips_earlier_correction(
    initial: list[SourceRevision],
    correction: SourceRevision,
) -> bool:
    """Return True when the old max-day cursor would drop the correction.

    The legacy incremental reader only admits rows whose business day is past
    the cursor derived from the initial batch.
    """
    baseline = legacy_cleanse(initial)
    cursor = baseline.resume_business_day
    if cursor is None:
        return False
    correction_day = parse_source_date(correction.date_value).business_day
    if correction_day is None:
        return True
    return correction_day <= cursor
