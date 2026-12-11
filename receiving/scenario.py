"""Run the complete GSB1109-PERSONAL-62510 receiving scenario.

The runner is both the executable specification used by ``solve.py`` /
``python -m receiving`` and the fixture for the pytest suite. Every statement
from the question becomes an explicit check with an actual observed value.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Any

from .fixtures import (
    BASIC_A_TEXT,
    EXPECTED_BASIC_BINS,
    EXPECTED_BASIC_CODES,
    EXPECTED_CHECK_BINS,
    EXPECTED_CHECK_CODES,
    SWAPPED_A_TEXT,
    TICKET_A_NO_PARENT_STAMP_TEXT,
    TICKET_A_WITH_CHECK_TEXT,
)
from .pipeline import ReceivingDesk, TicketIncoming, parse_ticket
from .templates import SWAPPED_PARENT_TEMPLATE, run_ttp, single_group_dict

TICKET_ONE_ID = "A-CHECK-001"
TICKET_TWO_ID = "A-NO-PARENT-002"


@dataclass
class Check:
    name: str
    ok: bool
    expected: Any = None
    observed: Any = None
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ScenarioReport:
    checks: list[Check] = field(default_factory=list)
    basic: dict[str, Any] = field(default_factory=dict)
    swapped: dict[str, Any] = field(default_factory=dict)
    receipts: list[dict[str, Any]] = field(default_factory=list)
    published_ids: list[str] = field(default_factory=list)
    rejected_ids: list[str] = field(default_factory=list)
    acceptance_count: int = 0
    repeat_finalize_receipts: list[dict[str, Any]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(check.ok for check in self.checks)

    def add(
        self,
        name: str,
        ok: bool,
        expected: Any = None,
        observed: Any = None,
        detail: str = "",
    ) -> Check:
        check = Check(
            name=name, ok=bool(ok), expected=expected, observed=observed, detail=detail
        )
        self.checks.append(check)
        return check

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "checks": [check.to_dict() for check in self.checks],
            "basic": self.basic,
            "swapped": self.swapped,
            "receipts": self.receipts,
            "published_ids": self.published_ids,
            "rejected_ids": self.rejected_ids,
            "acceptance_count": self.acceptance_count,
            "repeat_finalize_receipt_ids": [
                receipt["receipt_id"] for receipt in self.repeat_finalize_receipts
            ],
        }


def _parse_basic() -> tuple[dict[str, str], dict[str, Any]]:
    ticket = parse_ticket(BASIC_A_TEXT, ticket_id="BASIC-A")
    return ticket.actual_fields(), ticket.full_content()


def _parse_swapped() -> dict[str, str]:
    result = run_ttp(SWAPPED_PARENT_TEMPLATE, SWAPPED_A_TEXT)
    return single_group_dict(result, "ticket")


def run_scenario() -> ScenarioReport:
    report = ScenarioReport()

    basic_fields, basic_content = _parse_basic()
    report.basic = basic_content
    report.add(
        "basic_codes_comma_then_space",
        basic_fields["codes"] == EXPECTED_BASIC_CODES,
        expected=EXPECTED_BASIC_CODES,
        observed=basic_fields["codes"],
    )
    report.add(
        "basic_bins_slash_then_default_newline",
        basic_fields["bins"] == EXPECTED_BASIC_BINS,
        expected=EXPECTED_BASIC_BINS,
        observed=basic_fields["bins"],
        detail="bins 期望为 'n/s' + 换行 + 'e'",
    )
    report.add(
        "duplicate_remark_keeps_first",
        basic_fields["remark"] == "同一备注",
        expected="同一备注",
        observed=basic_fields["remark"],
    )

    swapped_data = _parse_swapped()
    report.swapped = swapped_data
    report.add(
        "swapped_definitions_and_text_order_same_codes",
        str(swapped_data.get("codes")) == EXPECTED_BASIC_CODES,
        expected=EXPECTED_BASIC_CODES,
        observed=swapped_data.get("codes"),
    )
    report.add(
        "swapped_definitions_and_text_order_same_bins",
        str(swapped_data.get("bins")) == EXPECTED_BASIC_BINS,
        expected=EXPECTED_BASIC_BINS,
        observed=swapped_data.get("bins"),
    )
    report.add(
        "swapped_remark_first_wins",
        swapped_data.get("remark") == "同一备注",
        expected="同一备注",
        observed=swapped_data.get("remark"),
    )

    desk = ReceivingDesk()
    ticket_one = desk.parse(
        TicketIncoming(text=TICKET_A_WITH_CHECK_TEXT, ticket_id=TICKET_ONE_ID)
    )
    ticket_two = desk.parse(
        TicketIncoming(text=TICKET_A_NO_PARENT_STAMP_TEXT, ticket_id=TICKET_TWO_ID)
    )

    report.add(
        "ticket_one_display_no_is_A",
        ticket_one.display_no == "A",
        expected="A",
        observed=ticket_one.display_no,
    )
    report.add(
        "ticket_one_parent_codes_unchanged_by_subgroup",
        ticket_one.codes == EXPECTED_BASIC_CODES,
        expected=EXPECTED_BASIC_CODES,
        observed=ticket_one.codes,
    )
    report.add(
        "ticket_one_parent_bins_unchanged_by_subgroup",
        ticket_one.bins == EXPECTED_BASIC_BINS,
        expected=EXPECTED_BASIC_BINS,
        observed=repr(ticket_one.bins),
    )
    report.add(
        "ticket_one_has_one_check_subgroup",
        len(ticket_one.check_groups) == 1,
        expected=1,
        observed=len(ticket_one.check_groups),
    )
    if ticket_one.check_groups:
        check = ticket_one.check_groups[0]
        report.add(
            "check_subgroup_codes_plus_join",
            check.codes == EXPECTED_CHECK_CODES,
            expected=EXPECTED_CHECK_CODES,
            observed=check.codes,
        )
        report.add(
            "check_subgroup_bins_colon_join",
            check.bins == EXPECTED_CHECK_BINS,
            expected=EXPECTED_CHECK_BINS,
            observed=check.bins,
        )
        report.add(
            "check_subgroup_inserted_after_first_parent_entry",
            check.after_parent_entries == 1,
            expected=1,
            observed=check.after_parent_entries,
        )
        report.add(
            "ticket_one_real_parent_stamp_OK",
            ticket_one.parent_stamp == "OK",
            expected="OK",
            observed=ticket_one.parent_stamp,
        )

    receipt_one = desk.finalize(ticket_one)
    receipt_two = desk.finalize(ticket_two)

    repeat_one = desk.finalize(ticket_one)
    repeat_two = desk.finalize(ticket_two)
    report.repeat_finalize_receipts = [repeat_one.to_dict(), repeat_two.to_dict()]

    report.receipts = [receipt_one.to_dict(), receipt_two.to_dict()]
    report.published_ids = [ticket.ticket_id for ticket in desk.published]
    report.rejected_ids = [ticket.ticket_id for ticket in desk.rejected]
    report.acceptance_count = desk.acceptance_count

    report.add(
        "ticket_one_accepted_on_real_parent_OK",
        receipt_one.accepted and receipt_one.verdict == "accepted",
        expected="accepted",
        observed=receipt_one.verdict,
        detail=receipt_one.reason,
    )
    report.add(
        "ticket_two_same_display_A_parent_stamp_missing",
        ticket_two.display_no == "A" and ticket_two.parent_stamp is None,
        expected="display A, parent_stamp None",
        observed=(
            f"display={ticket_two.display_no!r}, "
            f"parent_stamp={ticket_two.parent_stamp!r}"
        ),
    )
    report.add(
        "ticket_two_subgroup_itself_stamped",
        bool(ticket_two.check_groups) and ticket_two.check_groups[0].stamp == "OK",
        expected="OK",
        observed=ticket_two.check_groups[0].stamp if ticket_two.check_groups else None,
    )
    report.add(
        "ticket_two_rejected_when_only_subgroup_stamped",
        not receipt_two.accepted and receipt_two.verdict == "rejected",
        expected="rejected",
        observed=receipt_two.verdict,
        detail=receipt_two.reason,
    )
    report.add(
        "only_ticket_one_published",
        report.published_ids == [TICKET_ONE_ID],
        expected=[TICKET_ONE_ID],
        observed=report.published_ids,
    )
    report.add(
        "ticket_two_not_published",
        TICKET_TWO_ID in report.rejected_ids
        and TICKET_TWO_ID not in report.published_ids,
        expected="rejected, not published",
        observed={"published": report.published_ids, "rejected": report.rejected_ids},
    )
    report.add(
        "exactly_two_final_acceptances_one_per_parent",
        desk.acceptance_count == 2 and len(desk.receipts) == 2,
        expected=2,
        observed={
            "acceptance_count": desk.acceptance_count,
            "receipts": len(desk.receipts),
        },
    )
    report.add(
        "repeat_finalize_does_not_create_new_acceptance",
        repeat_one is receipt_one
        and repeat_two is receipt_two
        and desk.acceptance_count == 2,
        expected="same receipts, count still 2",
        observed=desk.acceptance_count,
    )

    attribution_one = receipt_one.subgroup_attributions
    attribution_two = receipt_two.subgroup_attributions
    report.add(
        "receipt_one_records_check_subgroup_attribution",
        len(attribution_one) == 1
        and attribution_one[0]["parent_ticket_id"] == TICKET_ONE_ID
        and attribution_one[0]["codes"] == EXPECTED_CHECK_CODES
        and attribution_one[0]["bins"] == EXPECTED_CHECK_BINS,
        expected=(
            f"parent={TICKET_ONE_ID}, "
            f"{EXPECTED_CHECK_CODES}/{EXPECTED_CHECK_BINS}"
        ),
        observed=attribution_one,
    )
    report.add(
        "receipt_two_keeps_its_subgroup_attributed_to_itself",
        len(attribution_two) == 1
        and attribution_two[0]["parent_ticket_id"] == TICKET_TWO_ID
        and attribution_two[0]["stamp"] == "OK",
        expected=f"parent={TICKET_TWO_ID}, subgroup stamp OK",
        observed=attribution_two,
    )
    report.add(
        "receipt_two_actual_fields_not_borrowed_from_ticket_one",
        receipt_two.fields["codes"] != EXPECTED_BASIC_CODES
        and receipt_two.fields["bins"] != EXPECTED_BASIC_BINS
        and receipt_two.fields["parent_stamp"] is None
        and receipt_one.fields["parent_stamp"] == "OK",
        expected="ticket2 own fields and no parent stamp",
        observed=receipt_two.fields,
    )
    report.add(
        "receipts_contain_full_ticket_content",
        set(receipt_one.full_ticket["fields"])
        == {"ticket_no", "remark", "codes", "bins", "parent_stamp"}
        and len(receipt_one.full_ticket["entries"]) == 3
        and len(receipt_two.full_ticket["entries"]) == 3,
        expected="fields + 3 parent entries each",
        observed={
            "one_entries": len(receipt_one.full_ticket["entries"]),
            "two_entries": len(receipt_two.full_ticket["entries"]),
        },
    )

    return report


def render_json(report: ScenarioReport) -> str:
    return json.dumps(report.to_dict(), ensure_ascii=False, indent=2)


def main() -> int:
    report = run_scenario()
    print(render_json(report))
    passed = sum(check.ok for check in report.checks)
    total = len(report.checks)
    import sys

    print(
        f"\nreceiving scenario: {passed}/{total} checks passed; overall ok={report.ok}",
        file=sys.stderr,
    )
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
