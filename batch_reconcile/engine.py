"""Streaming reconciliation of a stored procedure's detail and control sets."""

from __future__ import annotations

from typing import Callable, Iterable

from .model import (
    BatchResult,
    ControlResult,
    DetailRow,
    Summary,
    parse_control_row,
    parse_detail_row,
)
from .store import BatchKeyMismatch, ReconciliationStore

RowCallback = Callable[[DetailRow, Summary], None]


class ProcedureShapeError(Exception):
    """The procedure produced fewer or more result sets than required."""


class ReconciliationEngine:
    """Drives detail staging, control validation and receipt issuance.

    The caller supplies iterators for the procedure's first result set
    (details) and second result set (control).  The engine persists each row
    as it arrives, so staging is queryable before the producer is finished.
    """

    def __init__(self, store: ReconciliationStore):
        self.store = store

    def start_batch(
        self,
        batch_key: str,
        display_batch_no: str,
        details: Iterable,
        *,
        details_complete: bool = True,
        on_row: RowCallback | None = None,
    ) -> Summary:
        return self.store.ingest_details(
            batch_key,
            display_batch_no,
            (parse_detail_row(row) for row in details),
            complete=details_complete,
            on_row=on_row,
        )

    def apply_control(
        self,
        batch_key: str,
        control,
        *,
        display_batch_no: str | None = None,
        complete: bool = True,
    ) -> BatchResult:
        parsed = (
            control
            if isinstance(control, ControlResult)
            else parse_control_row(control, expected_batch_key=batch_key)
        )
        return self.store.record_control(
            batch_key,
            parsed,
            display_batch_no=display_batch_no,
            complete=complete,
        )

    def reconcile(
        self,
        batch_key: str,
        display_batch_no: str,
        details: Iterable,
        controls: Iterable,
        *,
        on_row: RowCallback | None = None,
    ) -> BatchResult:
        details = iter(details)
        self.start_batch(
            batch_key,
            display_batch_no,
            details,
            details_complete=True,
            on_row=on_row,
        )
        control_rows = []
        try:
            for row in controls:
                control_rows.append(row)
        except Exception as exc:
            return self.store.mark_control_interrupted(
                batch_key,
                f"control result set was interrupted: {type(exc).__name__}: {exc}",
            )
        if not control_rows:
            return self.store.mark_control_interrupted(
                batch_key,
                "stored procedure returned no control result set; "
                "details were fully read",
            )
        result = None
        for row in control_rows:
            result = self.apply_control(
                batch_key, row, display_batch_no=display_batch_no
            )
        if result is None:
            return self.store.mark_control_interrupted(
                batch_key, "control result set was empty"
            )
        return result

    def reconcile_sets(
        self,
        batch_key: str,
        display_batch_no: str,
        detail_rows: Iterable,
        control_rows: Iterable,
        *,
        on_row: RowCallback | None = None,
    ) -> BatchResult:
        """Reconcile when both result sets are already materialized.

        This is a convenience path for tests and small batches; the streaming
        path is :meth:`reconcile`.
        """
        controls = list(control_rows)
        if not controls:
            self.start_batch(
                batch_key,
                display_batch_no,
                detail_rows,
                details_complete=True,
                on_row=on_row,
            )
            return self.store.mark_control_interrupted(
                batch_key,
                "stored procedure returned no control result set; "
                "details were fully read",
            )
        result = self.reconcile(
            batch_key, display_batch_no, detail_rows, controls, on_row=on_row
        )
        if len(controls) > 1:
            for extra in controls[1:]:
                self.apply_control(batch_key, extra, display_batch_no=display_batch_no)
            result = self.store.finalize(batch_key)
        return result

    def resume(
        self,
        batch_key: str,
        display_batch_no: str,
        details: Iterable | None = None,
        controls: Iterable | None = None,
        *,
        details_complete: bool | None = None,
        on_row: RowCallback | None = None,
    ) -> BatchResult:
        """Continue a batch after an interruption.

        A confirmed batch is returned as ``duplicate_skipped`` and no receipt
        is reissued.  An unconfirmed batch accepts replayed rows idempotently,
        then applies whichever result set was previously missing.
        """
        if self.store.is_confirmed(batch_key):
            return self.store._duplicate_result(batch_key)
        state = self.store.get_batch(batch_key)
        if state["display_batch_no"] != display_batch_no:
            raise BatchKeyMismatch(
                f"batch {batch_key!r} uses display number "
                f"{state['display_batch_no']!r}, not {display_batch_no!r}"
            )
        if details is not None:
            self.start_batch(
                batch_key,
                display_batch_no,
                details,
                details_complete=(
                    True if details_complete is None else bool(details_complete)
                ),
                on_row=on_row,
            )
            if details_complete is None or details_complete:
                stored = self.store.get_batch(batch_key)
                if stored["control_complete"]:
                    return self.store.finalize(batch_key)
        elif details_complete is not None:
            self.store._update_batch(batch_key, details_complete=int(details_complete))
        if controls is not None:
            try:
                control_rows = list(controls)
            except Exception as exc:
                return self.store.mark_control_interrupted(
                    batch_key,
                    "reopened control result set was interrupted: "
                    f"{type(exc).__name__}: {exc}",
                )
            if not control_rows:
                if not self.store.get_batch(batch_key)["details_complete"]:
                    return self.store.mark_control_interrupted(
                        batch_key,
                        "reopened connection returned no control result set",
                    )
                return self.store.finalize(batch_key)
            result = None
            for control in control_rows:
                result = self.apply_control(
                    batch_key, control, display_batch_no=display_batch_no
                )
            return result
        return self.store.finalize(batch_key)
