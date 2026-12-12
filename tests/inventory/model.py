"""Domain model behind the inventory import regression samples.

The module keeps the inventory import scenarios in plain Python: receipts,
acceptance lists, per-item discrepancy sheets, the round A -> round B recovery
and the large manifest sample. The GraphQL-specific checks live in the test
modules, which execute their receipts through the public execution APIs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

__all__ = [
    "ACCEPTANCE_ROUND_A",
    "ACCEPTANCE_ROUND_B",
    "C_ORIGINAL",
    "Disposition",
    "DiscrepancyRow",
    "DiscrepancySheet",
    "ImportState",
    "LEGACY_ALL_WITHDRAWN",
    "LineItem",
    "MANIFEST",
    "ManifestDiff",
    "ReceiptError",
    "ReceiptRecord",
    "ResponseDiscrepancy",
    "ROUND_A_ERRORS",
    "ROUND_A_POSITIONS",
    "ROUND_B_POSITIONS",
    "WarehouseSource",
    "apply_rounds",
    "build_invalid_field_receipt",
    "build_round_a_discrepancy",
    "build_round_b_discrepancy",
    "diff_manifests",
    "download_discrepancies",
    "make_manifest",
    "positions_of",
]


@dataclass(frozen=True)
class LineItem:
    """One warehouse line with its business values."""

    warehouse: str
    line_no: str
    sku: str | None
    note: str | None = None


C_ORIGINAL: tuple[LineItem, ...] = (
    LineItem("C", "R11", "S11", "手工核对"),
    LineItem("C", "R12", "S12", "手工核对"),
)
"""Original C warehouse lines: R11 at S11, R12 at S12, both manually checked."""

ROUND_A_POSITIONS: tuple[int, ...] = (0, 1)
"""Round A accepted positions 0 and 1 for R11 and R12."""

ROUND_B_POSITIONS: tuple[int, ...] = (0, 1)
"""Round B accepted positions 0 and 1 for R12 and R11."""


class Disposition(Enum):
    """How one aliased receipt response affects the original goods."""

    WITHDRAWAL_CONFIRMED = "withdrawal-confirmed"
    RETAINED_INCOMPLETE = "retained-incomplete"
    ITEMIZED = "itemized"


LEGACY_ALL_WITHDRAWN: dict[str, str] = {
    "A": "withdrawn",
    "B": "withdrawn",
    "C": "withdrawn",
}
"""The legacy discrepancy sheet collapsed all three responses to a withdrawal."""


@dataclass(frozen=True)
class DiscrepancyRow:
    """One business change in a per-item discrepancy sheet."""

    line_no: str
    change: str
    field_name: str | None
    before: Any
    after: Any


@dataclass(frozen=True)
class ResponseDiscrepancy:
    """The discrepancy outcome for one aliased receipt response."""

    alias: str
    disposition: Disposition
    complete: bool
    rows: tuple[DiscrepancyRow, ...] = ()


@dataclass(frozen=True)
class DiscrepancySheet:
    """A discrepancy sheet published for one import round."""

    run_no: str
    version: int
    responses: tuple[ResponseDiscrepancy, ...]

    def by_alias(self, alias: str) -> ResponseDiscrepancy:
        return next(response for response in self.responses if response.alias == alias)

    def rows_for(self, alias: str) -> tuple[DiscrepancyRow, ...]:
        return self.by_alias(alias).rows


def build_round_a_discrepancy(version: int = 1) -> DiscrepancySheet:
    """Build the round A sheet for the incident receipt.

    A confirms the withdrawal of its original goods. B keeps its original valid
    goods but its whole non-null item column stays incomplete. C is itemized:
    R11 waits for a replenished SKU and the R12 note is corrected to null.
    """
    return DiscrepancySheet(
        "A-RUN-001",
        version,
        (
            ResponseDiscrepancy("A", Disposition.WITHDRAWAL_CONFIRMED, True),
            ResponseDiscrepancy("B", Disposition.RETAINED_INCOMPLETE, False),
            ResponseDiscrepancy(
                "C",
                Disposition.ITEMIZED,
                False,
                (
                    DiscrepancyRow("R11", "pending_replenishment", None, "S11", None),
                    DiscrepancyRow("R12", "value_correction", "note", "手工核对", None),
                ),
            ),
        ),
    )


def build_round_b_discrepancy(version: int = 2) -> DiscrepancySheet:
    """Build the recovered round B sheet after the interleaved receipt.

    The already delivered round A C correction of R12 is kept. The new receipt
    confirms that R11 is corrected from S11 to S21. B still timed out, so it
    keeps its original valid goods.
    """
    return DiscrepancySheet(
        "B-RUN-002",
        version,
        (
            ResponseDiscrepancy("B", Disposition.RETAINED_INCOMPLETE, False),
            ResponseDiscrepancy(
                "C",
                Disposition.ITEMIZED,
                True,
                (
                    DiscrepancyRow("R11", "value_correction", "sku", "S11", "S21"),
                    DiscrepancyRow("R12", "value_correction", "note", "手工核对", None),
                ),
            ),
        ),
    )


# ---------------------------------------------------------------------------
# Acceptance lists and receipt records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AcceptanceEntry:
    """One line accepted at one position for a specific import run."""

    run_no: str
    warehouse: str
    line_no: str
    position: int
    sku: str | None


ACCEPTANCE_ROUND_A: tuple[AcceptanceEntry, ...] = (
    AcceptanceEntry("A-RUN-001", "C", "R11", 0, "S11"),
    AcceptanceEntry("A-RUN-001", "C", "R12", 1, "S12"),
)
ACCEPTANCE_ROUND_B: tuple[AcceptanceEntry, ...] = (
    AcceptanceEntry("B-RUN-002", "C", "R12", 0, "S12"),
    AcceptanceEntry("B-RUN-002", "C", "R11", 1, "S21"),
)


def positions_of(
    entries: tuple[AcceptanceEntry, ...], run_no: str, warehouse: str = "C"
) -> dict[str, int]:
    """Return the accepted positions per line for one run and warehouse."""
    return {
        entry.line_no: entry.position
        for entry in entries
        if entry.run_no == run_no and entry.warehouse == warehouse
    }


@dataclass(frozen=True)
class ReceiptError:
    """The inspectable alias/index pair of one item error."""

    alias: str
    index: int
    field_name: str
    message: str


ROUND_A_ERRORS: tuple[ReceiptError, ...] = (
    ReceiptError("B", 0, "sku", "same failure"),
    ReceiptError("C", 0, "sku", "same failure"),
)


@dataclass
class ReceiptRecord:
    """The published state of one received import round."""

    run_no: str
    published_list: dict[str, Any] | None
    errors: tuple[ReceiptError, ...]
    rejected: bool = False
    submitted: bool = False
    delivered_sheets: list[DiscrepancySheet] = field(default_factory=list)


def build_invalid_field_receipt() -> ReceiptRecord:
    """Reject a receipt whose field names are invalid before execution."""
    return ReceiptRecord(
        "REJECTED-001",
        published_list=None,
        errors=(
            ReceiptError(
                "-", -1, "nope", "Cannot query field 'nope' on type 'Item'."
            ),
        ),
        rejected=True,
    )


@dataclass
class ImportState:
    """The mutable import state across the interleaved rounds."""

    current_c: dict[str, LineItem] = field(
        default_factory=lambda: {item.line_no: item for item in C_ORIGINAL}
    )
    version: int = 0
    receipts: dict[str, ReceiptRecord] = field(default_factory=dict)
    sheets: list[DiscrepancySheet] = field(default_factory=list)
    sent_sheets: list[DiscrepancySheet] = field(default_factory=list)
    withdrawal_confirmations: int = 0
    corrections: int = 0

    @property
    def current_sheet(self) -> DiscrepancySheet:
        return self.sheets[-1]

    def record_round_a(
        self, record: ReceiptRecord, sheet: DiscrepancySheet
    ) -> bool:
        """Record round A at most once; duplicate receipts are no-ops."""
        if record.run_no in self.receipts:
            return False
        self.version += 1
        self.receipts[record.run_no] = record
        self.sheets.append(sheet)
        self.withdrawal_confirmations += 1
        self.corrections += len(sheet.rows_for("C"))
        self.current_c["R12"] = LineItem("C", "R12", "S12", None)
        return True

    def deliver(self, sheet: DiscrepancySheet) -> None:
        """Deliver a C discrepancy sheet to the on-duty side."""
        self.sent_sheets.append(sheet)

    def record_round_b(
        self, record: ReceiptRecord, sheet: DiscrepancySheet
    ) -> None:
        """Record the interleaved round B receipt and its correction."""
        if record.run_no in self.receipts:
            return
        self.version += 1
        self.receipts[record.run_no] = record
        self.sheets.append(sheet)
        self.current_c["R11"] = LineItem("C", "R11", "S21", None)
        self.current_c["R12"] = LineItem("C", "R12", "S12", None)


def apply_rounds() -> (
    tuple[ImportState, ReceiptRecord, DiscrepancySheet, ReceiptRecord, DiscrepancySheet]
):
    """Replay the full incident scenario and return the resulting state."""
    state = ImportState()

    round_a_record = ReceiptRecord(
        "A-RUN-001",
        published_list={"A": [], "B": None, "C": [None, {"sku": "S12", "note": None}]},
        errors=ROUND_A_ERRORS,
        submitted=False,
    )
    round_a_sheet = build_round_a_discrepancy()
    state.record_round_a(round_a_record, round_a_sheet)
    state.deliver(round_a_sheet)

    round_b_record = ReceiptRecord(
        "B-RUN-002",
        published_list={"B": None, "C": [None, {"sku": "S21", "note": None}]},
        errors=(ReceiptError("B", 0, "sku", "same failure"),),
        submitted=True,
    )
    round_b_sheet = build_round_b_discrepancy(version=state.version + 1)
    state.record_round_b(round_b_record, round_b_sheet)
    return state, round_a_record, round_a_sheet, round_b_record, round_b_sheet


# ---------------------------------------------------------------------------
# Large manifest sample
# ---------------------------------------------------------------------------


@dataclass
class WarehouseSource:
    """A warehouse source that tracks how often its snapshot is read."""

    items: tuple[LineItem, ...]
    read_count: int = 0

    def read(self) -> tuple[LineItem, ...]:
        self.read_count += 1
        return self.items


def make_manifest(
    count: int = 50_000, warehouse: str = "central"
) -> tuple[LineItem, ...]:
    """Build a large manifest whose first line is corrected later."""
    return tuple(
        LineItem(warehouse, f"R{index:05d}", f"S{index:05d}", None)
        for index in range(count)
    )


MANIFEST: tuple[LineItem, ...] = make_manifest()


def diff_manifests(
    old_items: tuple[LineItem, ...], new_items: tuple[LineItem, ...]
) -> tuple[DiscrepancyRow, ...]:
    """Return the business changes between two manifest snapshots."""
    old_by_line = {item.line_no: item for item in old_items}
    new_by_line = {item.line_no: item for item in new_items}
    changes: list[DiscrepancyRow] = []
    for new_item in new_items:
        old_item = old_by_line.get(new_item.line_no)
        if old_item is None:
            changes.append(
                DiscrepancyRow(new_item.line_no, "added", None, None, new_item.sku)
            )
            continue
        for field_name in ("sku", "note"):
            before = getattr(old_item, field_name)
            after = getattr(new_item, field_name)
            if before != after:
                changes.append(
                    DiscrepancyRow(
                        new_item.line_no,
                        "value_correction",
                        field_name,
                        before,
                        after,
                    )
                )
    for line_no, old_item in old_by_line.items():
        if line_no not in new_by_line:
            changes.append(
                DiscrepancyRow(line_no, "removed", None, old_item.sku, None)
            )
    return tuple(changes)


class ManifestDiff:
    """A downloaded manifest discrepancy carrying its business changes."""

    __slots__ = ("rows", "source_reads")

    rows: tuple[DiscrepancyRow, ...]
    """The business changes found against the old manifest snapshot."""

    source_reads: int
    """How often the old snapshot was read to produce this download."""

    def __init__(self, rows: tuple[DiscrepancyRow, ...], source_reads: int) -> None:
        self.rows = rows
        self.source_reads = source_reads

    def __repr__(self) -> str:
        return (
            f"{self.__class__.__name__}(rows={self.rows!r},"
            f" source_reads={self.source_reads!r})"
        )


def download_discrepancies(
    source: WarehouseSource, new_items: tuple[LineItem, ...]
) -> ManifestDiff:
    """Download the discrepancy rows against the old snapshot.

    The snapshot is read once for the whole download; the diff never re-reads
    the source per line or per changed line. This mirrors the regression sample
    where a 50,000 item manifest has a single business correction and the old
    sheet's source read count stays unchanged.
    """
    reads_before = source.read_count
    old_items = source.read()
    reads = source.read_count - reads_before
    return ManifestDiff(diff_manifests(old_items, new_items), reads)

