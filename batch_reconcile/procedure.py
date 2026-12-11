"""Thin adapter from PyMySQL cursors to :class:`ReconciliationEngine`."""

from __future__ import annotations

from typing import Callable

from pymysql import cursors

from .engine import ReconciliationEngine
from .model import BatchResult
from .store import ReconciliationStore


def call_reconcile(
    connection,
    procedure: str,
    arguments: tuple = (),
    *,
    batch_key: str,
    display_batch_no: str,
    store: ReconciliationStore | None = None,
    on_row: Callable | None = None,
) -> BatchResult:
    """Stream a ``CALL procedure(...)`` through staging and control validation.

    Uses an unbuffered cursor so detail rows are persisted as they arrive.  The
    cursor advances to the control result set with ``nextset()``; PyMySQL now
    drains the remainder of a partially read first result set first.  If the
    second result set is missing (for example the connection dropped), the
    batch is left open with its detail rows still queryable.
    """
    if store is None:
        raise ValueError("an explicit store is required for durable reconciliation")
    if store.is_confirmed(batch_key):
        return store.existing_result(
            batch_key,
            message="batch already confirmed; receipt not reissued",
            status="duplicate_skipped",
        )

    cursor = connection.cursor(cursors.SSCursor)
    try:
        cursor.callproc(procedure, arguments)
        engine = ReconciliationEngine(store)
        display = display_batch_no

        def detail_iterator():
            while True:
                row = cursor.fetchone()
                if row is None:
                    return
                yield row

        try:
            engine.start_batch(
                batch_key,
                display,
                detail_iterator(),
                details_complete=True,
                on_row=on_row,
            )
        except Exception as exc:  # detail stream broke before its terminator
            return store.existing_result(
                batch_key,
                message=(
                    "detail result stream was interrupted: "
                    f"{type(exc).__name__}: {exc}; staged rows remain queryable"
                ),
                status="detail_interrupted",
            )
        try:
            has_control = cursor.nextset()
        except Exception as exc:  # connection loss while advancing
            return store.mark_control_interrupted(
                batch_key, f"control result unavailable: {type(exc).__name__}: {exc}"
            )
        if not has_control:
            return store.mark_control_interrupted(
                batch_key,
                "procedure returned no control result set; details were fully read",
            )

        def control_rows():
            while True:
                row = cursor.fetchone()
                if row is None:
                    return
                yield row

        try:
            controls = list(control_rows())
        except Exception as exc:  # connection loss while reading controls
            return store.mark_control_interrupted(
                batch_key, f"control result unavailable: {type(exc).__name__}: {exc}"
            )
        if not controls:
            return store.mark_control_interrupted(
                batch_key, "control result set was empty"
            )
        result = None
        for control in controls:
            result = store.record_control(
                batch_key, control, display_batch_no=display, complete=True
            )
        return result
    finally:
        try:
            cursor.close()
        except Exception:
            pass
