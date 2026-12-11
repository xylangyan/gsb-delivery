"""Domain model for the receiving (收货) template workflow.

The model keeps three levels explicit:

* :class:`Ticket` - one parent receiving ticket, identified by a unique
  ``ticket_id`` even when several independent tickets share the same display
  number (``display_no``, e.g. two tickets both printed as ``A``);
* :class:`CheckGroup` - an inspection subgroup embedded between parent detail
  rows, carrying its own ``codes``/``bins`` joins and its own stamp;
* :class:`AcceptanceReceipt` - the single final-acceptance record produced for
  every parent ticket, whether it is published or rejected.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass(frozen=True)
class DetailEntry:
    """One raw detail pair as it appeared on the incoming ticket."""

    kind: str
    code: str
    bin_location: str
    raw: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "code": self.code,
            "bins": self.bin_location,
            "raw": self.raw,
        }


@dataclass
class CheckGroup:
    """An embedded inspection subgroup with its own join separators."""

    index: int
    codes: str
    bins: str
    stamp: Optional[str]
    group_tag: Optional[str] = None
    rows: list[tuple[str, str]] = field(default_factory=list)
    after_parent_entries: int = 0
    source_text: str = ""

    def attribution(self, parent_ticket_id: str, display_no: str) -> dict[str, Any]:
        return {
            "parent_ticket_id": parent_ticket_id,
            "parent_display_no": display_no,
            "subgroup_index": self.index,
            "group_tag": self.group_tag,
            "codes": self.codes,
            "bins": self.bins,
            "stamp": self.stamp,
            "position_after_parent_entries": self.after_parent_entries,
            "rows": [
                {"code": code, "bins": bin_location} for code, bin_location in self.rows
            ],
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "group_tag": self.group_tag,
            "codes": self.codes,
            "bins": self.bins,
            "stamp": self.stamp,
            "position_after_parent_entries": self.after_parent_entries,
            "rows": [
                {"code": code, "bins": bin_location} for code, bin_location in self.rows
            ],
        }


@dataclass
class Ticket:
    """A parsed parent receiving ticket."""

    ticket_id: str
    display_no: str
    codes: str
    bins: str
    remark: Optional[str] = None
    parent_stamp: Optional[str] = None
    entries: list[DetailEntry] = field(default_factory=list)
    check_groups: list[CheckGroup] = field(default_factory=list)
    template_variant: str = "canonical"
    source_text: str = ""
    ttp_parent_result: dict[str, Any] = field(default_factory=dict)
    ttp_check_results: list[dict[str, Any]] = field(default_factory=list)

    def actual_fields(self) -> dict[str, Any]:
        """The fields produced by the TTP template for this exact ticket."""
        return {
            "ticket_no": self.display_no,
            "remark": self.remark,
            "codes": self.codes,
            "bins": self.bins,
            "parent_stamp": self.parent_stamp,
        }

    def full_content(self) -> dict[str, Any]:
        """Whole-ticket content: aggregated fields, every row and subgroups."""
        return {
            "ticket_id": self.ticket_id,
            "display_no": self.display_no,
            "template_variant": self.template_variant,
            "fields": self.actual_fields(),
            "entries": [entry.to_dict() for entry in self.entries],
            "check_groups": [group.to_dict() for group in self.check_groups],
        }


@dataclass
class AcceptanceReceipt:
    """Final acceptance receipt - exactly one per parent ticket."""

    receipt_id: str
    acceptance_seq: int
    ticket_id: str
    display_no: str
    verdict: str
    accepted: bool
    reason: str
    fields: dict[str, Any]
    full_ticket: dict[str, Any]
    subgroup_attributions: list[dict[str, Any]]
    published: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "acceptance_seq": self.acceptance_seq,
            "ticket_id": self.ticket_id,
            "display_no": self.display_no,
            "verdict": self.verdict,
            "accepted": self.accepted,
            "reason": self.reason,
            "fields": self.fields,
            "full_ticket": self.full_ticket,
            "subgroup_attributions": self.subgroup_attributions,
            "published": self.published,
        }
