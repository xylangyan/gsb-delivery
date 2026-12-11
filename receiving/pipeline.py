"""Parse receiving tickets with TTP and run stamp-gated final acceptance."""

from __future__ import annotations

import itertools
from dataclasses import dataclass
from typing import Any, Optional

from .model import AcceptanceReceipt, CheckGroup, DetailEntry, Ticket
from .sections import (
    extract_check_rows,
    extract_parent_rows,
    split_subgroups,
)
from .templates import (
    CANONICAL_PARENT_TEMPLATE,
    CHECK_GROUP_TEMPLATE,
    SWAPPED_PARENT_TEMPLATE,
    run_ttp,
    single_group_dict,
)

PARENT_STAMP_OK = "OK"


@dataclass
class TicketIncoming:
    text: str
    ticket_id: str
    display_no: Optional[str] = None
    template_variant: str = "canonical"


def _clean_stamp(value: Any) -> Optional[str]:
    if value is None:
        return None
    stamp = str(value).strip()
    return stamp or None


def parse_ticket(
    incoming: TicketIncoming | str,
    ticket_id: str = "TICKET",
    template_variant: str = "canonical",
) -> Ticket:
    """Parse one incoming ticket document into a :class:`Ticket`.

    The parent stream (subgroup blocks removed, original row order kept) is
    parsed with the parent TTP template; every embedded subgroup is parsed with
    its own TTP template so its ``+`` / ``:`` joins stay independent.
    """
    if isinstance(incoming, TicketIncoming):
        text = incoming.text
        ticket_id = incoming.ticket_id
        template_variant = incoming.template_variant
    else:
        text = incoming

    parent_template = (
        SWAPPED_PARENT_TEMPLATE
        if template_variant == "swapped"
        else CANONICAL_PARENT_TEMPLATE
    )

    document = split_subgroups(text)
    parent_result = run_ttp(parent_template, document.parent_text)
    parent_data = single_group_dict(parent_result, "ticket")

    display_no = str(parent_data.get("ticket_no") or ticket_id)
    remark = parent_data.get("remark")
    if remark is not None:
        remark = str(remark)

    rows = extract_parent_rows(document.parent_text)
    entries = [
        DetailEntry(
            kind=row["kind"],
            code=row["code"],
            bin_location=row["bins"],
            raw=row["raw"],
        )
        for row in rows
    ]

    check_groups: list[CheckGroup] = []
    check_results: list[dict[str, Any]] = []
    for block in document.blocks:
        check_result = run_ttp(CHECK_GROUP_TEMPLATE, block.text)
        check_data = single_group_dict(check_result, "check")
        check_results.append(check_data)
        check_groups.append(
            CheckGroup(
                index=block.ordinal,
                codes=str(check_data.get("codes", "")),
                bins=str(check_data.get("bins", "")),
                stamp=_clean_stamp(check_data.get("sub_stamp")),
                group_tag=(
                    str(check_data["group_tag"])
                    if check_data.get("group_tag") is not None
                    else block.meta or None
                ),
                rows=extract_check_rows(block.text),
                after_parent_entries=block.after_parent_entries,
                source_text=block.text,
            )
        )

    return Ticket(
        ticket_id=ticket_id,
        display_no=display_no,
        codes=str(parent_data.get("codes", "")),
        bins=str(parent_data.get("bins", "")),
        remark=remark,
        parent_stamp=_clean_stamp(parent_data.get("parent_stamp")),
        entries=entries,
        check_groups=check_groups,
        template_variant=template_variant,
        source_text=text,
        ttp_parent_result=parent_data,
        ttp_check_results=check_results,
    )


class ReceivingDesk:
    """Stateful acceptance desk.

    Each parent ticket is finalized exactly once: repeated ``finalize`` calls
    return the stored receipt. Display numbers are never used as identity, so two
    independent tickets both printed as ``A`` cannot borrow each other's stamp
    or parsed fields.
    """

    def __init__(self) -> None:
        self._receipts_by_ticket: dict[str, AcceptanceReceipt] = {}
        self.receipts: list[AcceptanceReceipt] = []
        self.published: list[Ticket] = []
        self.rejected: list[Ticket] = []
        self.acceptance_count = 0
        self._receipt_seq = itertools.count(1)

    def parse(
        self, incoming: TicketIncoming | str, ticket_id: str = "TICKET"
    ) -> Ticket:
        return parse_ticket(incoming, ticket_id=ticket_id)

    def finalize(self, ticket: Ticket) -> AcceptanceReceipt:
        existing = self._receipts_by_ticket.get(ticket.ticket_id)
        if existing is not None:
            return existing

        self.acceptance_count += 1
        seq = next(self._receipt_seq)

        stamp_is_real_parent_ok = ticket.parent_stamp == PARENT_STAMP_OK
        if stamp_is_real_parent_ok:
            verdict = "accepted"
            accepted = True
            reason = "父章为本次来件真实的 OK，整票与子组归属核验通过，准予发布"
            self.published.append(ticket)
        else:
            verdict = "rejected"
            accepted = False
            if ticket.parent_stamp is None:
                reason = "父章缺失：子组有章不能替代父章，整张票不予发布"
            else:
                reason = (
                    f"父章不是 OK（实际为 {ticket.parent_stamp!r}），整张票不予发布"
                )
            self.rejected.append(ticket)

        receipt = AcceptanceReceipt(
            receipt_id=f"RCP-{seq:03d}-{ticket.ticket_id}",
            acceptance_seq=seq,
            ticket_id=ticket.ticket_id,
            display_no=ticket.display_no,
            verdict=verdict,
            accepted=accepted,
            reason=reason,
            fields=ticket.actual_fields(),
            full_ticket=ticket.full_content(),
            subgroup_attributions=[
                group.attribution(ticket.ticket_id, ticket.display_no)
                for group in ticket.check_groups
            ],
            published=accepted,
        )
        self._receipts_by_ticket[ticket.ticket_id] = receipt
        self.receipts.append(receipt)
        return receipt

    def process(
        self, incoming: TicketIncoming | str, ticket_id: str = "TICKET"
    ) -> tuple[Ticket, AcceptanceReceipt]:
        ticket = self.parse(incoming, ticket_id=ticket_id)
        receipt = self.finalize(ticket)
        return ticket, receipt
