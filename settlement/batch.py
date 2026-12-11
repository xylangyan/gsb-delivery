"""Batches, line items and the legacy whole-cent view."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from typing import Optional

from .money import (
    Amount,
    AmountError,
    AmountNotExactInCents,
    sum_amounts,
)


class LineStatus(str, Enum):
    """Delivery status of a single original line."""

    SIGNED = "signed"
    PENDING_AUTHORIZATION = "pending_authorization"
    UNAVAILABLE = "unavailable"


class BatchState(str, Enum):
    """Whether a batch may be reported as completely delivered."""

    COMPLETE = "complete"
    PARTIAL = "partial"
    INCOMPLETE = "incomplete"


@dataclass(frozen=True)
class Line:
    """One original detail line, preserving amount and sign."""

    key: str
    amount: Amount
    description: str = ""
    status: LineStatus = LineStatus.SIGNED
    pending_reason: Optional[str] = None

    def __post_init__(self):
        if self.status is LineStatus.PENDING_AUTHORIZATION:
            if not self.pending_reason:
                raise ValueError("a pending line needs a reason")
        elif self.pending_reason is not None:
            raise ValueError("only a pending line may carry a reason")

    @property
    def signed(self) -> bool:
        return self.status is LineStatus.SIGNED

    @property
    def signed_amount(self) -> Decimal:
        return self.amount.as_decimal()


@dataclass(frozen=True)
class Authorization:
    """Permission to present a group of lines using the legacy interface.

    The group is converted as a whole.  A group that covers several original
    lines is delivered as one receipt that points back at those originals.
    """

    group_id: str
    line_keys: tuple[str, ...]
    cents: int

    @classmethod
    def for_group(
        cls,
        group_id: str,
        lines: Sequence[Line],
        cents: int,
    ) -> "Authorization":
        keys = tuple(line.key for line in lines)
        if not keys:
            raise ValueError("an authorization group needs at least one line")
        return cls(group_id=group_id, line_keys=keys, cents=cents)

    @property
    def is_group(self) -> bool:
        return len(self.line_keys) > 1


class LegacyDisplayStatus(str, Enum):
    """How a line is represented through the whole-cent interface."""

    DELIVERED = "delivered"
    GROUPED = "grouped"
    PENDING = "pending"


@dataclass(frozen=True)
class LegacyLine:
    """A line as it appears through the whole-cent interface."""

    key: str
    cents: Optional[int]
    status: LegacyDisplayStatus
    reason: Optional[str] = None
    exact: bool = True
    group_id: Optional[str] = None

    @property
    def display(self) -> Optional[int]:
        return self.cents


@dataclass(frozen=True)
class LegacyGroupReceipt:
    group_id: str
    cents: int
    original_keys: tuple[str, ...]

    def to_dict(self) -> dict:
        return {
            "group_id": self.group_id,
            "cents": self.cents,
            "original_keys": list(self.original_keys),
        }


@dataclass(frozen=True)
class LegacyView:
    """The result of reading a batch through the legacy interface."""

    batch_id: str
    lines: tuple[LegacyLine, ...]
    receipts: tuple[LegacyGroupReceipt, ...] = ()
    complete: bool = False
    complete_reason: str = ""

    @property
    def cents(self) -> int:
        """Whole-cent total of only what was actually delivered.

        A group receipt is counted once as a whole.  Its original lines are
        not counted individually, otherwise a pair of 0.005 lines could be
        turned into two cents instead of the authorized single cent.
        """

        grouped_keys = set()
        total = 0
        for receipt in self.receipts:
            grouped_keys.update(receipt.original_keys)
            total += receipt.cents
        for line in self.lines:
            if line.key in grouped_keys:
                continue
            if line.status is LegacyDisplayStatus.PENDING:
                continue
            if line.cents is not None:
                total += line.cents
        return total

    def to_dict(self) -> dict:
        return {
            "batch_id": self.batch_id,
            "lines": [
                {
                    "key": line.key,
                    "cents": line.cents,
                    "status": line.status.value,
                    "reason": line.reason,
                    "exact": line.exact,
                    "group_id": line.group_id,
                }
                for line in self.lines
            ],
            "receipts": [receipt.to_dict() for receipt in self.receipts],
            "cents": self.cents,
            "complete": self.complete,
            "complete_reason": self.complete_reason,
        }


@dataclass(frozen=True)
class Batch:
    """A signed batch of original detail lines."""

    batch_id: str
    lines: tuple[Line, ...]
    official_total: Optional[Amount]
    authorized_groups: tuple[Authorization, ...] = ()

    def __post_init__(self):
        keys = [line.key for line in self.lines]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate line key in batch")
        known = set(keys)
        for authorization in self.authorized_groups:
            unknown = set(authorization.line_keys) - known
            if unknown:
                raise ValueError(
                    f"authorization {authorization.group_id!r} references "
                    f"unknown lines: {sorted(unknown)!r}"
                )

    @classmethod
    def from_values(
        cls,
        batch_id: str,
        values: Iterable[tuple[str, object]],
        *,
        official_total: Optional[object] = None,
        pending: Optional[dict[str, str]] = None,
        descriptions: Optional[dict[str, str]] = None,
        authorized_groups: Sequence[Authorization] = (),
    ) -> "Batch":
        pending = pending or {}
        descriptions = descriptions or {}
        lines = []
        for key, value in values:
            amount = value if isinstance(value, Amount) else Amount.from_decimal(value)
            if key in pending:
                lines.append(
                    Line(
                        key,
                        amount,
                        descriptions.get(key, ""),
                        LineStatus.PENDING_AUTHORIZATION,
                        pending[key],
                    )
                )
            else:
                lines.append(
                    Line(key, amount, descriptions.get(key, ""), LineStatus.SIGNED)
                )
        total = (
            official_total
            if isinstance(official_total, Amount) or official_total is None
            else Amount.from_decimal(official_total)
        )
        return cls(batch_id, tuple(lines), total, tuple(authorized_groups))

    # -- inspection ---------------------------------------------------
    def line(self, key: str) -> Line:
        for line in self.lines:
            if line.key == key:
                return line
        raise KeyError(key)

    def signed_lines(self) -> Iterator[Line]:
        return (line for line in self.lines if line.signed)

    def signed_total(self) -> Optional[Decimal]:
        return sum_amounts(line.amount for line in self.signed_lines())

    def state(self) -> BatchState:
        if any(line.status is LineStatus.PENDING_AUTHORIZATION for line in self.lines):
            return BatchState.INCOMPLETE
        if any(line.status is LineStatus.UNAVAILABLE for line in self.lines):
            return BatchState.INCOMPLETE
        return BatchState.COMPLETE

    def assert_official_total(self) -> Decimal:
        """The official total must equal the sum of all original lines.

        Absent amounts (SQL ``NULL`` or a missing column) still contribute
        zero to the published total, but their state is kept on the line.
        They are never rewritten into an integer or decimal zero.
        """

        if self.official_total is None or not self.official_total.present:
            raise AmountError("batch has no official total")
        total = sum(
            (line.amount.as_decimal() for line in self.lines if line.amount.present),
            Decimal(0),
        )
        if total != self.official_total.as_decimal():
            raise AmountError(
                f"official total {self.official_total.text} != line sum {total}"
            )
        return total

    # -- legacy interface ---------------------------------------------
    def legacy_view(self) -> LegacyView:
        """Render the batch for readers that only understand whole cents.

        Only lines that are both signed and exactly representable in cents are
        displayed as amounts.  A signed line such as ``0.005`` is not silently
        rounded; it is reported as pending because converting it would change
        the amount.  Pending lines keep their reason.  The batch is complete
        only when every original line is both signed and exactly convertible.
        """

        self._validate_authorizations()

        authorized_by_key = {}
        for authority in self.authorized_groups:
            for key in authority.line_keys:
                authorized_by_key[key] = authority

        legacy_lines = []
        receipts = []
        seen_groups = set()
        complete = True
        reasons = []

        for line in self.lines:
            authority = authorized_by_key.get(line.key)
            if line.status is LineStatus.PENDING_AUTHORIZATION:
                legacy_lines.append(
                    LegacyLine(
                        line.key,
                        None,
                        LegacyDisplayStatus.PENDING,
                        line.pending_reason,
                    )
                )
                complete = False
                reasons.append(f"{line.key}: {line.pending_reason}")
                continue

            if authority is not None:
                if authority.group_id not in seen_groups:
                    seen_groups.add(authority.group_id)
                    receipts.append(
                        LegacyGroupReceipt(
                            authority.group_id,
                            authority.cents,
                            authority.line_keys,
                        )
                    )
                # The group receipt carries the group's cents exactly once.
                # The original lines remain visible but are not individually
                # converted.  Their exact value stays available in the new
                # interface.
                legacy_lines.append(
                    LegacyLine(
                        line.key,
                        None,
                        LegacyDisplayStatus.GROUPED,
                        f"delivered by group receipt {authority.group_id}",
                        group_id=authority.group_id,
                    )
                )
                continue

            cents = line.amount.exact_cents()
            if cents is None:
                if not line.amount.present:
                    reason = (
                        "line amount is absent "
                        f"({line.amount.state.value}); it is not a zero amount"
                    )
                else:
                    reason = (
                        "line amount is not an exact number of cents and is "
                        "not authorized for conversion"
                    )
                legacy_lines.append(
                    LegacyLine(
                        line.key,
                        None,
                        LegacyDisplayStatus.PENDING,
                        reason,
                        exact=False,
                    )
                )
                complete = False
                reasons.append(f"{line.key}: no whole-cent authorization")
            else:
                legacy_lines.append(
                    LegacyLine(line.key, cents, LegacyDisplayStatus.DELIVERED)
                )

        return LegacyView(
            batch_id=self.batch_id,
            lines=tuple(legacy_lines),
            receipts=tuple(receipts),
            complete=complete,
            complete_reason="; ".join(reasons),
        )

    def _validate_authorizations(self) -> None:
        """Check that authorized groups are internally consistent.

        Authorization is explicitly *not* the sum of per-line rounding: a
        group of two 0.005 lines is authorized as a single cent, while
        rounding each line separately would produce two cents.  The group
        amount is therefore checked against the exact group sum rounded once.
        """

        for authority in self.authorized_groups:
            lines = [self.line(key) for key in authority.line_keys]
            for line in lines:
                if not line.signed:
                    raise ValueError(
                        f"authorization {authority.group_id!r} includes "
                        f"unsigned line {line.key!r}"
                    )
            group_total = sum_amounts(line.amount for line in lines)
            if group_total is None:
                raise ValueError(
                    f"authorization {authority.group_id!r} includes an absent amount"
                )
            rounded = int(
                (group_total / Decimal("0.01")).to_integral_value(
                    rounding="ROUND_HALF_UP"
                )
            )
            if rounded != authority.cents:
                raise ValueError(
                    f"authorization {authority.group_id!r} has "
                    f"{authority.cents} cents, group rounds to {rounded}"
                )

    def new_view(self) -> list[dict]:
        """Exact values and declared scale for the new interface."""

        result = []
        for line in self.lines:
            result.append(
                {
                    "key": line.key,
                    "amount": line.amount.to_dict(),
                    "scale": line.amount.scale,
                    "status": line.status.value,
                    "pending_reason": line.pending_reason,
                }
            )
        return result


def legacy_line_from_rounded(line: Line, cents: int) -> LegacyLine:
    """Explicitly round one line, used only when a caller asks for it."""

    try:
        exact = line.amount.require_exact_cents()
    except AmountNotExactInCents:
        exact = None
    if exact is not None and exact != cents:
        raise ValueError(f"explicit {cents} cents does not match {line.key}")
    return LegacyLine(line.key, cents, line.status, exact=False)
