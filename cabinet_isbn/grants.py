"""Batch grant (批签) and ticket scope validation."""

from __future__ import annotations

from dataclasses import dataclass

from cabinet_isbn.ledger import InventoryLedger
from cabinet_isbn.models import BatchGrant, LibraryPolicy, Ticket


@dataclass
class TicketValidation:
    ticket_id: str
    ok: bool
    errors: list[str]
    item_count: int

    def to_dict(self) -> dict:
        return {
            "ticket_id": self.ticket_id,
            "ok": self.ok,
            "errors": self.errors,
            "item_count": self.item_count,
        }


def get_policy(
    policies: dict[str, LibraryPolicy] | None, library_id: str
) -> LibraryPolicy:
    """Default policy is fixed-source; only explicitly configured libraries choose."""
    if policies and library_id in policies:
        return policies[library_id]
    return LibraryPolicy(library_id=library_id, source_selection="fixed")


def validate_grant(grant: BatchGrant) -> list[str]:
    """Structural checks for an approved batch grant.

    The signing source (the 批签 identity used by the co-issue rule) is not
    required to be one of the combinable supply sources: a cross-library
    batch authority may sign a grant covering sources it does not itself issue.
    """
    errors: list[str] = []
    if grant.status != "approved":
        errors.append(f"grant {grant.grant_id} status is {grant.status}")
    if not grant.signing_source_id:
        errors.append(f"grant {grant.grant_id} has no signing source identity")
    if not grant.approved_sources:
        errors.append(f"grant {grant.grant_id} has no explicit combinable sources")
    if not grant.applicable_editions:
        errors.append(f"grant {grant.grant_id} has no applicable editions")
    return errors


def validate_ticket(
    ticket: Ticket,
    ledger: InventoryLedger,
    grants: dict[str, BatchGrant],
) -> TicketValidation:
    """Validate a ticket manifest as one atomic batch against its grant.

    Every item must exist and satisfy the grant's explicit source and edition
    scope. Any error rejects the whole ticket (no partial admission).
    """
    errors: list[str] = []
    grant = grants.get(ticket.grant_id)
    if grant is None:
        return TicketValidation(
            ticket_id=ticket.ticket_id,
            ok=False,
            errors=[f"ticket {ticket.ticket_id} references unknown grant {ticket.grant_id}"],
            item_count=len(ticket.registration_ids),
        )

    errors.extend(validate_grant(grant))
    if not ticket.registration_ids:
        errors.append(f"ticket {ticket.ticket_id} has an empty manifest")

    seen: set[str] = set()
    for registration_id in ticket.registration_ids:
        if registration_id in seen:
            errors.append(
                f"ticket {ticket.ticket_id} lists duplicate item {registration_id}"
            )
            continue
        seen.add(registration_id)
        registration = ledger.registrations.get(registration_id)
        if registration is None:
            errors.append(
                f"ticket {ticket.ticket_id} references missing registration {registration_id}"
            )
            continue
        if registration.source_id not in grant.approved_sources:
            errors.append(
                f"item {registration_id} source {registration.source_id} is not a "
                f"combinable source of grant {grant.grant_id} "
                f"(allowed: {grant.approved_sources})"
            )
        if registration.edition_id not in grant.applicable_editions:
            errors.append(
                f"item {registration_id} edition {registration.edition_id} is not "
                f"applicable to grant {grant.grant_id} "
                f"(allowed: {grant.applicable_editions})"
            )

    return TicketValidation(
        ticket_id=ticket.ticket_id,
        ok=not errors,
        errors=errors,
        item_count=len(ticket.registration_ids),
    )
