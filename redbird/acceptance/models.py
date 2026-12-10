"""Specifications for an acceptance ticket.

A ticket carries:

* the warehouse scope it may touch,
* the filter that selects rows at sealing time,
* the field/value changes it approves,
* preconditions, each explicitly marked as either an opening-time
  check (``hold_until_seal=False``) or a hold that must stay true from
  opening until the whole batch is sealed (``hold_until_seal=True``).
"""

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from redbird.oper import Operation


class Condition(BaseModel):
    """A precondition on one field of the scoped ledger.

    Parameters
    ----------
    field : str
        Row field the condition reads.
    operation : redbird.oper.Operation
        Predicate evaluated against the field value, e.g.
        ``greater_than(1)``.
    hold_until_seal : bool
        When ``True`` the condition must hold at opening and remain
        true until the batch is sealed. When ``False`` it is only
        evaluated against the values captured when the ticket opened.
    row_id : Any, optional
        When set, the condition applies only to the captured member
        with this id (evidence rows need not carry the field). When
        ``None`` every captured member must satisfy it.
    label : str, optional
        Human-readable description stored on the receipt.
    """

    field: str
    operation: Operation
    hold_until_seal: bool = False
    row_id: Any = None
    label: Optional[str] = None

    class Config:
        arbitrary_types_allowed = True

    def evaluate(self, row: Dict[str, Any]) -> bool:
        return self.operation.evaluate(row.get(self.field))

    def applies_to(self, row_id: Any) -> bool:
        return self.row_id is None or self.row_id == row_id

    def describe(self) -> str:
        if self.label is not None:
            return self.label
        return f"{self.field} {self.operation.__class__.__name__} {getattr(self.operation, 'value', '')}".strip()


class Change(BaseModel):
    """One approved field/value modification."""

    field: str
    value: Any


class TicketSpec(BaseModel):
    """Immutable description of one acceptance ticket."""

    ticket_id: str
    scope: str
    filter: Dict[str, Any] = Field(default_factory=dict)
    changes: Dict[str, Any] = Field(default_factory=dict)
    conditions: List[Condition] = Field(default_factory=list)
    targets: Optional[List[Any]] = None

    class Config:
        arbitrary_types_allowed = True

    @property
    def hold_conditions(self) -> List[Condition]:
        return [c for c in self.conditions if c.hold_until_seal]

    @property
    def opening_conditions(self) -> List[Condition]:
        return [c for c in self.conditions if not c.hold_until_seal]

    def is_target(self, row_id: Any) -> bool:
        """Whether approved changes apply to a captured member row."""
        return self.targets is None or row_id in self.targets


class MemberEffect(BaseModel):
    """The version a ticket used for one row and the values it wrote."""

    row_id: Any
    base_version: int
    head_version: int
    data: Dict[str, Any]
    effective: bool


class TicketReceipt(BaseModel):
    """Per-ticket outcome embedded in the batch receipt."""

    ticket_id: str
    scope: str
    status: str
    effective: bool
    marked_at_open: bool
    hold_until_seal: bool
    members: List[MemberEffect] = Field(default_factory=list)
    block_reasons: List[str] = Field(default_factory=list)

    class Config:
        arbitrary_types_allowed = True
