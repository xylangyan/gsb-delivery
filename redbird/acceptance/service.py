"""Acceptance batches: isolated tickets, drafts, sealing and receipts.

The :class:`AcceptanceBatch` orchestrates tickets over one or more
:class:`~redbird.acceptance.ledger.VersionedLedger` warehouses.

Isolation guarantees
--------------------
* Each warehouse ledger is independent; rows that initially cite the
  same inspection content are separate rows with separate version
  chains and journals.
* A ticket's page draft is a private deep copy. Preview edits or
  samples never reach a ledger or another ticket.
* A ticket only writes through its own approved receipt when the batch
  is committed. Until then the original ledgers are untouched.
* A ticket captured against row version *v* is rejected if the head has
  moved, even when the newer version displays the same values.
* Commit is all-or-nothing: any block leaves every ledger at its
  original versions with the block reasons recorded on the receipt.
"""

import copy
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from redbird.acceptance.exceptions import (
    BatchClosedError,
    StaleChangeError,
)
from redbird.acceptance.ledger import VersionedLedger
from redbird.acceptance.models import (
    Condition,
    MemberEffect,
    TicketReceipt,
    TicketSpec,
)


class PageDraft:
    """Private page workspace for one ticket.

    Holds deep copies of the rows captured at opening plus arbitrary
    preview samples. Drafts are never read by the sealing engine, so
    preview work cannot leak into a ledger or another ticket.
    """

    def __init__(self, members: Dict[Any, Dict[str, Any]]):
        self._rows = {
            row_id: copy.deepcopy(data) for row_id, data in members.items()
        }
        self.samples: List[Any] = []
        self.edits: Dict[Any, Dict[str, Any]] = {}

    def rows(self) -> Dict[Any, Dict[str, Any]]:
        return copy.deepcopy(self._rows)

    def set_edit(self, row_id: Any, field: str, value: Any):
        self._rows.setdefault(row_id, {})[field] = value
        self.edits.setdefault(row_id, {})[field] = value

    def add_sample(self, sample: Any):
        self.samples.append(copy.deepcopy(sample))


class _Member(BaseModel):
    row_id: Any
    base_version: int
    data: Dict[str, Any]
    read_seq: int

    class Config:
        arbitrary_types_allowed = True


class _PendingWrite(BaseModel):
    scope: str
    row_id: Any
    base_version: int
    changes: Dict[str, Any]
    ticket_id: str
    seal_order: int

    class Config:
        arbitrary_types_allowed = True


class _TicketState(BaseModel):
    spec: TicketSpec
    status: str = "open"  # open | sealed | blocked
    members: List[_Member] = Field(default_factory=list)
    opening_passed: bool = False
    opening_failure: Optional[str] = None
    has_hold: bool = False
    hold_passed_at_open: bool = False
    pending: List[_PendingWrite] = Field(default_factory=list)
    block_reasons: List[str] = Field(default_factory=list)
    seal_order: Optional[int] = None

    class Config:
        arbitrary_types_allowed = True


class BatchReceipt(BaseModel):
    """Auditable whole-batch receipt reconstructed from real records."""

    batch_id: str
    status: str  # committed | blocked
    ticket_receipts: List[TicketReceipt] = Field(default_factory=list)
    block_reasons: List[str] = Field(default_factory=list)
    journal_seqs: Dict[str, List[int]] = Field(default_factory=dict)

    class Config:
        arbitrary_types_allowed = True

    def get(self, ticket_id: str) -> TicketReceipt:
        for receipt in self.ticket_receipts:
            if receipt.ticket_id == ticket_id:
                return receipt
        raise KeyError(ticket_id)

    def to_dict(self) -> Dict[str, Any]:
        return copy.deepcopy(self.dict())


class AcceptanceBatch:
    """An acceptance batch spanning one or more versioned ledgers."""

    def __init__(self, batch_id: str, ledgers: Dict[str, VersionedLedger]):
        self.batch_id = batch_id
        self.ledgers = dict(ledgers)
        self.status = "open"
        self._tickets: Dict[str, _TicketState] = {}
        self._drafts: Dict[str, PageDraft] = {}
        self._seal_counter = 0
        self.receipt: Optional[BatchReceipt] = None

    # ------------------------------------------------------------- opening
    def open_ticket(self, spec: TicketSpec) -> PageDraft:
        """Open a ticket: run its real filter and snapshot the members."""
        self._require_open()
        if spec.ticket_id in self._tickets:
            raise KeyError(f"Ticket {spec.ticket_id!r} already exists.")
        if spec.scope not in self.ledgers:
            raise KeyError(f"Unknown warehouse scope {spec.scope!r}.")

        ledger = self.ledgers[spec.scope]
        rows = ledger.read(spec.filter, actor=spec.ticket_id)
        read_seq = ledger.journal()[-1].seq

        state = _TicketState(spec=spec)
        if not rows:
            state.status = "blocked"
            state.block_reasons.append(
                f"filter {spec.filter!r} matched no rows in {spec.scope!r}"
            )
            self._tickets[spec.ticket_id] = state
            self._drafts[spec.ticket_id] = PageDraft({})
            return self._drafts[spec.ticket_id]

        state.members = [
            _Member(
                row_id=row.row_id,
                base_version=row.version,
                data=copy.deepcopy(row.data),
                read_seq=read_seq,
            )
            for row in rows
        ]
        state.opening_passed = self._conditions_pass(
            spec.opening_conditions, state.members
        )
        state.hold_passed_at_open = self._conditions_pass(
            spec.hold_conditions, state.members
        )
        state.has_hold = bool(spec.hold_conditions)

        missing = self._missing_evidence_rows(spec, state.members)
        if missing:
            state.opening_passed = False
            state.opening_failure = (
                "condition references row(s) not captured by the filter: "
                + ", ".join(repr(row_id) for row_id in missing)
            )
        elif not state.opening_passed:
            state.opening_failure = (
                "opening condition failed on captured values: "
                + self._condition_report(spec.opening_conditions, state.members)
            )

        self._tickets[spec.ticket_id] = state
        self._drafts[spec.ticket_id] = PageDraft(
            {m.row_id: m.data for m in state.members}
        )
        return self._drafts[spec.ticket_id]

    def draft(self, ticket_id: str) -> PageDraft:
        return self._drafts[ticket_id]

    # ------------------------------------------------------------- sealing
    def seal_ticket(self, ticket_id: str):
        """Seal a ticket, validating it against the real ledgers."""
        self._require_open()
        state = self._tickets[ticket_id]
        if state.status != "open":
            return

        ledger = self.ledgers[state.spec.scope]

        if not state.members:
            self._fail(state, "filter matched no rows at opening")
            return

        if not state.opening_passed:
            self._fail(state, state.opening_failure or "opening condition failed")
            return

        current_by_id: Dict[Any, Dict[str, Any]] = {}
        for member in state.members:
            head = ledger.head_version(member.row_id)
            if head != member.base_version:
                self._fail(
                    state,
                    f"stale base on {state.spec.scope}:{member.row_id}: "
                    f"opened at v{member.base_version}, head is v{head}",
                )
                raise StaleChangeError(
                    ticket_id,
                    state.spec.scope,
                    member.row_id,
                    member.base_version,
                    head,
                )
            current_by_id[member.row_id] = ledger.head_data(member.row_id)

        if state.has_hold and not self._conditions_pass(
            state.spec.hold_conditions, state.members, current_by_id
        ):
            self._fail(
                state,
                "hold condition no longer true at sealing: "
                + self._condition_report(
                    state.spec.hold_conditions, state.members, current_by_id
                ),
            )
            return

        self._seal_counter += 1
        order = self._seal_counter
        state.pending = [
            _PendingWrite(
                scope=state.spec.scope,
                row_id=member.row_id,
                base_version=member.base_version,
                changes=dict(state.spec.changes),
                ticket_id=ticket_id,
                seal_order=order,
            )
            for member in state.members
            if state.spec.is_target(member.row_id)
        ]
        state.status = "sealed"
        state.seal_order = order

    # ------------------------------------------------------------- commit
    def commit(self) -> BatchReceipt:
        """Atomically apply all sealed tickets or keep every ledger intact."""
        self._require_open()
        reasons: List[str] = []

        for state in self._tickets.values():
            if state.status == "open":
                reasons.append(
                    f"ticket {state.spec.ticket_id!r} was never sealed"
                )
            elif state.status == "blocked":
                reasons.extend(
                    f"{state.spec.ticket_id}: {why}"
                    for why in state.block_reasons
                )

        ordered = sorted(
            (t for t in self._tickets.values() if t.status == "sealed"),
            key=lambda t: t.seal_order,
        )

        if not reasons:
            self._validate_bases(ordered, reasons)
        if not reasons:
            projected = self._build_projection(ordered)
            self._check_holds_throughout(projected, ordered, reasons)

        if reasons:
            return self._abort(reasons)

        write_seqs: Dict[str, List[int]] = {}
        for state in ordered:
            write_seqs[state.spec.ticket_id] = []
            for pending in state.pending:
                ledger = self.ledgers[pending.scope]
                head = ledger.head_version(pending.row_id)
                new_data = {
                    **ledger.head_data(pending.row_id),
                    **pending.changes,
                }
                ledger.write_version(
                    pending.row_id,
                    new_data,
                    head,
                    actor=state.spec.ticket_id,
                    origin=(
                        f"batch:{self.batch_id}/ticket:{state.spec.ticket_id}"
                    ),
                )
                write_seqs[state.spec.ticket_id].append(
                    ledger.journal()[-1].seq
                )

        self.status = "committed"
        self.receipt = self._build_receipt("committed", [], write_seqs)
        return self.receipt

    def _validate_bases(self, ordered, reasons: List[str]):
        """Reject pending writes whose captured base was superseded.

        At commit start no batch write exists yet, so the real head must
        still equal the version each ticket captured. A newer external
        version blocks the ticket even if it displays the same values.
        """
        for state in ordered:
            ledger = self.ledgers[state.spec.scope]
            for pending in state.pending:
                head = ledger.head_version(pending.row_id)
                if head != pending.base_version:
                    self._fail(
                        state,
                        f"stale base on {pending.scope}:{pending.row_id} "
                        f"(v{pending.base_version} superseded by v{head})",
                    )
                    reasons.append(
                        f"{state.spec.ticket_id}: stale base on "
                        f"{pending.scope}:{pending.row_id} "
                        f"(v{pending.base_version} superseded by v{head})"
                    )
                    break

    def _build_projection(self, ordered) -> Dict[str, Dict[Any, Dict[str, Any]]]:
        """Merge field-level changes in seal order without touching ledgers."""
        projected: Dict[str, Dict[Any, Dict[str, Any]]] = {}
        for state in ordered:
            ledger = self.ledgers[state.spec.scope]
            for pending in state.pending:
                current = projected.setdefault(
                    pending.scope, {}
                ).setdefault(
                    pending.row_id, ledger.head_data(pending.row_id)
                )
                current.update(copy.deepcopy(pending.changes))
        return projected

    def _check_holds_throughout(self, projected, ordered, reasons: List[str]):
        """Re-evaluate every hold at each intermediate projected step.

        A final state where every value is correct is not enough: a hold
        that was broken midway through the batch blocks the commit.
        """
        hold_tickets = [state for state in ordered if state.has_hold]
        if not hold_tickets:
            return

        # Start from the real ledgers. Evidence rows a ticket does not
        # change are seeded too, so holds over them stay observable.
        current: Dict[str, Dict[Any, Dict[str, Any]]] = {}
        for state in hold_tickets:
            ledger = self.ledgers[state.spec.scope]
            for member in state.members:
                current.setdefault(state.spec.scope, {})[member.row_id] = (
                    ledger.head_data(member.row_id)
                )

        def evaluate(label: str):
            for state in hold_tickets:
                for member in state.members:
                    row = current.get(state.spec.scope, {}).get(member.row_id)
                    if row is None:
                        reasons.append(
                            f"{state.spec.ticket_id}: member "
                            f"{member.row_id} lost at {label}"
                        )
                        continue
                    for condition in state.spec.hold_conditions:
                        if condition.applies_to(member.row_id) and not (
                            condition.evaluate(row)
                        ):
                            reasons.append(
                                f"{state.spec.ticket_id}: hold "
                                f"{condition.describe()!r} broken at {label} "
                                f"on {member.row_id}"
                            )

        evaluate("seal start")
        for state in ordered:
            for pending in state.pending:
                current.setdefault(pending.scope, {}).setdefault(
                    pending.row_id,
                    self.ledgers[pending.scope].head_data(pending.row_id),
                ).update(copy.deepcopy(pending.changes))
            evaluate(f"after {state.spec.ticket_id}")

    # ------------------------------------------------------------- abort/receipt
    def _abort(self, reasons: List[str]) -> BatchReceipt:
        self.status = "blocked"
        self.receipt = self._build_receipt("blocked", reasons, {})
        return self.receipt

    def _build_receipt(self, status, reasons, write_seqs) -> BatchReceipt:
        ticket_receipts = []
        for state in self._tickets.values():
            ticket_effective = (
                status == "committed" and state.status == "sealed"
            )
            written_rows = {p.row_id for p in state.pending}
            ledger = self.ledgers[state.spec.scope]
            members = []
            for member in state.members:
                members.append(
                    MemberEffect(
                        row_id=member.row_id,
                        base_version=member.base_version,
                        head_version=ledger.head_version(member.row_id),
                        data=ledger.head_data(member.row_id),
                        effective=(
                            ticket_effective
                            and member.row_id in written_rows
                        ),
                    )
                )
            ticket_receipts.append(
                TicketReceipt(
                    ticket_id=state.spec.ticket_id,
                    scope=state.spec.scope,
                    status=state.status,
                    effective=ticket_effective,
                    marked_at_open=(
                        state.opening_passed and state.hold_passed_at_open
                    ),
                    hold_until_seal=state.has_hold,
                    members=members,
                    block_reasons=list(state.block_reasons),
                )
            )
        journal_seqs = {
            state.spec.ticket_id: [m.read_seq for m in state.members]
            for state in self._tickets.values()
        }
        for ticket_id, seqs in write_seqs.items():
            journal_seqs.setdefault(ticket_id, []).extend(seqs)
        return BatchReceipt(
            batch_id=self.batch_id,
            status=status,
            ticket_receipts=ticket_receipts,
            block_reasons=list(reasons),
            journal_seqs=journal_seqs,
        )

    # ------------------------------------------------------------- verification
    def verify(self) -> "BatchVerification":
        """Confirm the receipt against real version history and journals."""
        if self.receipt is None:
            raise ValueError("Batch has not been committed or blocked yet.")
        return verify_receipt(self.receipt, self.ledgers)

    # ------------------------------------------------------------- helpers
    def _require_open(self):
        if self.status != "open":
            raise BatchClosedError(self.batch_id, self.status)

    def _fail(self, state: _TicketState, reason: str):
        state.status = "blocked"
        state.block_reasons.append(reason)
        state.pending = []

    @staticmethod
    def _missing_evidence_rows(
        spec: TicketSpec, members: List["_Member"]
    ) -> List[Any]:
        """Condition rows that the ticket's filter never captured.

        A condition can only rely on rows that were really screened at
        opening; referencing an uncaptured row cannot produce evidence.
        """
        captured = {member.row_id for member in members}
        referenced = {
            condition.row_id
            for condition in spec.conditions
            if condition.row_id is not None
        }
        return sorted(referenced - captured, key=str)

    @staticmethod
    def _conditions_pass(
        conditions: List[Condition],
        members: List["_Member"],
        current_by_id: Optional[Dict[Any, Dict[str, Any]]] = None,
    ) -> bool:
        if not conditions:
            return True
        for member in members:
            row = (
                current_by_id[member.row_id]
                if current_by_id is not None
                else member.data
            )
            for condition in conditions:
                if condition.applies_to(member.row_id) and not (
                    condition.evaluate(row)
                ):
                    return False
        return True

    @staticmethod
    def _condition_report(
        conditions: List[Condition],
        members: List["_Member"],
        current_by_id: Optional[Dict[Any, Dict[str, Any]]] = None,
    ) -> str:
        failures = []
        for member in members:
            row = (
                current_by_id[member.row_id]
                if current_by_id is not None
                else member.data
            )
            for condition in conditions:
                if condition.applies_to(member.row_id) and not (
                    condition.evaluate(row)
                ):
                    failures.append(
                        f"{member.row_id}:{condition.describe()}"
                    )
        return ", ".join(failures)


class TicketVerification(BaseModel):
    ticket_id: str
    outcome: str  # applied | blocked | stale_rejected
    scope: str
    members: List[MemberEffect] = Field(default_factory=list)
    reasons: List[str] = Field(default_factory=list)

    class Config:
        arbitrary_types_allowed = True


class BatchVerification(BaseModel):
    batch_id: str
    status: str
    consistent: bool
    ticket_verifications: List[TicketVerification] = Field(default_factory=list)

    class Config:
        arbitrary_types_allowed = True


def verify_receipt(
    receipt: BatchReceipt, ledgers: Dict[str, VersionedLedger]
) -> BatchVerification:
    """Reconstruct what really happened from ledgers and the receipt.

    Three outcomes are distinguishable purely from real versions and
    warehouse data:

    * ``applied``: a write carrying this batch/ticket origin exists in
      the row version history at the claimed version.
    * ``blocked``: no write with this batch origin exists and the row
      head stays at the version the ticket opened against.
    * ``stale_rejected``: the ticket opened against a version that has
      since been superseded; no write from it exists, even if the head
      displays the same values again.
    """
    verifications = []
    consistent = True
    for ticket in receipt.ticket_receipts:
        ledger = ledgers[ticket.scope]
        origin_prefix = (
            f"batch:{receipt.batch_id}/ticket:{ticket.ticket_id}"
        )
        reasons = list(ticket.block_reasons)
        member_checks = []
        wrote_anything = False
        stale = False

        for member in ticket.members:
            chain = ledger.history(member.row_id)
            head = chain[-1].version
            own_writes = [
                row.version for row in chain
                if row.origin == origin_prefix
            ]
            wrote_anything |= bool(own_writes)
            if member.base_version < head and not own_writes:
                stale = True
            member_checks.append(
                MemberEffect(
                    row_id=member.row_id,
                    base_version=member.base_version,
                    head_version=head,
                    data=ledger.head_data(member.row_id),
                    effective=bool(own_writes),
                )
            )
            if member.effective and not own_writes:
                consistent = False
                reasons.append(
                    f"receipt claims effect on {member.row_id} but no "
                    f"version carries origin {origin_prefix!r}"
                )
            if not member.effective and own_writes:
                consistent = False
                reasons.append(
                    f"receipt claims no effect on {member.row_id} but "
                    f"versions {own_writes} carry origin {origin_prefix!r}"
                )

        if ticket.effective and not wrote_anything:
            consistent = False
            reasons.append(
                "receipt marks the ticket effective but no version carries "
                f"origin {origin_prefix!r}"
            )

        if wrote_anything:
            outcome = "applied"
        elif stale:
            outcome = "stale_rejected"
        else:
            outcome = "blocked"
        verifications.append(
            TicketVerification(
                ticket_id=ticket.ticket_id,
                outcome=outcome,
                scope=ticket.scope,
                members=member_checks,
                reasons=reasons,
            )
        )

    return BatchVerification(
        batch_id=receipt.batch_id,
        status=receipt.status,
        consistent=consistent,
        ticket_verifications=verifications,
    )
