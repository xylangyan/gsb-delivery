"""Data contracts shared by the reconciliation engine and its stores."""

from __future__ import annotations

from dataclasses import dataclass, field
from collections.abc import Mapping


@dataclass(frozen=True)
class DetailRow:
    """One independently addressable row from the procedure's first result set."""

    line_no: int
    amount: int
    row_key: str | None = None

    def __post_init__(self):
        if self.line_no < 0:
            raise ValueError("line_no must not be negative")
        if not isinstance(self.amount, int) or isinstance(self.amount, bool):
            raise ValueError("amount must be an integer")


@dataclass(frozen=True)
class ControlResult:
    """The second result set.

    ``batch_key`` is the authority for which batch this control belongs to.
    ``display_batch_no`` is only a human-facing label and may be shared by
    unrelated batches.  ``complete`` must be true only when the producer says
    the control result set itself is complete.
    """

    batch_key: str
    control_total: int
    display_batch_no: str | None = None
    detail_count: int | None = None
    complete: bool = True

    def __post_init__(self):
        if not self.batch_key:
            raise ValueError("batch_key is required")
        if not isinstance(self.control_total, int) or isinstance(
            self.control_total, bool
        ):
            raise ValueError("control_total must be an integer")
        if self.detail_count is not None and (
            not isinstance(self.detail_count, int)
            or isinstance(self.detail_count, bool)
        ):
            raise ValueError("detail_count must be an integer or None")


@dataclass(frozen=True)
class Summary:
    row_count: int = 0
    total: int = 0
    row_hash: str = ""
    complete: bool = False


@dataclass(frozen=True)
class Receipt:
    batch_key: str
    display_batch_no: str
    receipt_no: str
    control_total: int
    detail_total: int
    row_count: int
    row_hash: str
    issued_at: str


@dataclass(frozen=True)
class BatchResult:
    batch_key: str
    display_batch_no: str
    status: str
    ok: bool
    detail_total: int
    row_count: int
    control_total: int | None = None
    delta: int | None = None
    receipt_no: str | None = None
    message: str = ""
    error: str | None = None
    details_complete: bool = False
    control_complete: bool = False
    staging_row_count: int = 0
    staging_total: int = 0

    @property
    def confirmed(self) -> bool:
        return self.status == "confirmed"

    @property
    def skipped(self) -> bool:
        return self.status == "duplicate_skipped"

    def as_dict(self) -> dict:
        return {
            "batch_key": self.batch_key,
            "display_batch_no": self.display_batch_no,
            "status": self.status,
            "ok": self.ok,
            "confirmed": self.confirmed,
            "skipped": self.skipped,
            "detail_total": self.detail_total,
            "row_count": self.row_count,
            "control_total": self.control_total,
            "delta": self.delta,
            "receipt_no": self.receipt_no,
            "message": self.message,
            "error": self.error,
            "details_complete": self.details_complete,
            "control_complete": self.control_complete,
            "staging_row_count": self.staging_row_count,
            "staging_total": self.staging_total,
        }


@dataclass(frozen=True)
class Verification:
    batch_key: str
    ok: bool
    status: str
    checks: Mapping[str, bool] = field(default_factory=dict)
    receipt_no: str | None = None
    staging: Summary = Summary()
    final: Summary = Summary()
    control_total: int | None = None
    notes: tuple[str, ...] = ()

    def as_dict(self) -> dict:
        return {
            "batch_key": self.batch_key,
            "ok": self.ok,
            "status": self.status,
            "checks": dict(self.checks),
            "receipt_no": self.receipt_no,
            "staging": {
                "row_count": self.staging.row_count,
                "total": self.staging.total,
                "row_hash": self.staging.row_hash,
                "complete": self.staging.complete,
            },
            "final": {
                "row_count": self.final.row_count,
                "total": self.final.total,
                "row_hash": self.final.row_hash,
                "complete": self.final.complete,
            },
            "control_total": self.control_total,
            "notes": list(self.notes),
        }


def parse_detail_row(row) -> DetailRow:
    """Parse the documented first-result-set shape.

    Mappings may use ``line_no``, ``amount`` and optional ``row_key``.  Tuples
    are ``(line_no, row_key, amount)``.  A two-tuple ``(line_no, amount)`` is
    also accepted for procedures that do not expose a stable row key.
    """
    if isinstance(row, Mapping):
        return DetailRow(
            line_no=int(row["line_no"]),
            amount=int(row["amount"]),
            row_key=None if row.get("row_key") is None else str(row["row_key"]),
        )
    if len(row) == 2:
        return DetailRow(line_no=int(row[0]), amount=int(row[1]))
    if len(row) >= 3:
        row_key = None if row[1] is None else str(row[1])
        return DetailRow(line_no=int(row[0]), amount=int(row[2]), row_key=row_key)
    raise ValueError(f"cannot parse detail row: {row!r}")


def parse_control_row(row, expected_batch_key: str | None = None) -> ControlResult:
    """Parse the documented second-result-set shape.

    Mappings use ``batch_key``, ``control_total`` and optional
    ``display_batch_no``, ``detail_count`` and ``complete``.  When the control
    omits ``batch_key`` (common for a procedure called for one known batch),
    pass ``expected_batch_key`` to bind it explicitly.  Tuples are
    ``(batch_key, display_batch_no, control_total, detail_count, complete)``;
    shorter forms are accepted with the trailing fields omitted.
    """
    if isinstance(row, Mapping):
        batch_key = row.get("batch_key")
        if batch_key is None:
            batch_key = expected_batch_key
        if batch_key is None:
            raise ValueError("control row has no batch_key")
        result = ControlResult(
            batch_key=str(batch_key),
            control_total=int(row["control_total"]),
            display_batch_no=(
                None
                if row.get("display_batch_no") is None
                else str(row["display_batch_no"])
            ),
            detail_count=(
                None if row.get("detail_count") is None else int(row["detail_count"])
            ),
            complete=bool(row.get("complete", row.get("is_complete", True))),
        )
    else:
        values = list(row)
        if len(values) < 2:
            raise ValueError(f"cannot parse control row: {row!r}")
        batch_key = str(values[0])
        if len(values) == 2:
            result = ControlResult(batch_key=batch_key, control_total=int(values[1]))
        else:
            display = None if values[1] is None else str(values[1])
            total = int(values[2])
            count = None if len(values) < 4 or values[3] is None else int(values[3])
            complete = True if len(values) < 5 else bool(values[4])
            result = ControlResult(
                batch_key=batch_key,
                control_total=total,
                display_batch_no=display,
                detail_count=count,
                complete=complete,
            )
    if expected_batch_key is not None and result.batch_key != expected_batch_key:
        return ControlResult(
            batch_key=result.batch_key,
            control_total=result.control_total,
            display_batch_no=result.display_batch_no,
            detail_count=result.detail_count,
            complete=False,
        )
    return result
