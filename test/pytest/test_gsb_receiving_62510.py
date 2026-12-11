"""Acceptance tests for GSB1109-PERSONAL-62510.

Covers the receiving-template specification end to end:

* TTP simultaneously joins ``codes`` and ``bins`` with per-field separators
  (comma/slash for normal rows, space/default-newline for supplement rows);
* swapped field definitions and swapped source-text order yield identical
  values;
* duplicate ordinary remarks keep the first value;
* an embedded check subgroup keeps its own ``+`` / ``:`` joins and is
  attributed to its parent ticket;
* publication is gated by the ticket's own real parent ``OK`` stamp;
* the second independent ticket displayed as ``A`` is rejected when its parent
  stamp is missing even though its subgroup is stamped, leaving no dangling
  subgroup;
* each parent ticket produces exactly one final acceptance receipt with actual
  fields, whole-ticket content and subgroup attribution, with no default or
  previous-ticket leakage;
* ordinary single-field joins and native nested group output keep working.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

WORKSPACE = Path(__file__).resolve().parents[2]
if str(WORKSPACE) not in sys.path:
    sys.path.insert(0, str(WORKSPACE))

from ttp import ttp  # noqa: E402

from receiving.fixtures import (  # noqa: E402
    BASIC_A_TEXT,
    EXPECTED_BASIC_BINS,
    EXPECTED_BASIC_CODES,
    EXPECTED_CHECK_BINS,
    EXPECTED_CHECK_CODES,
    SWAPPED_A_TEXT,
    TICKET_A_NO_PARENT_STAMP_TEXT,
    TICKET_A_WITH_CHECK_TEXT,
)
from receiving.pipeline import ReceivingDesk, TicketIncoming, parse_ticket  # noqa: E402
from receiving.scenario import (  # noqa: E402
    TICKET_ONE_ID,
    TICKET_TWO_ID,
    run_scenario,
)
from receiving.templates import (  # noqa: E402
    CANONICAL_PARENT_TEMPLATE,
    CHECK_GROUP_TEMPLATE,
    SWAPPED_PARENT_TEMPLATE,
    TEMPLATE_DIR,
    run_ttp,
    single_group_dict,
)


def _parse_template(template: str, data: str) -> dict:
    return single_group_dict(run_ttp(template, data), "ticket")


# ---------------------------------------------------------------------------
# Core TTP engine: per-variable join separators
# ---------------------------------------------------------------------------

def test_two_fields_join_with_their_own_separators_on_same_line():
    template = """
<group name="ticket">
票号 {{ ticket_no }}
普通 {{ codes | joinmatches(",") }}/{{ bins | joinmatches("/") }}
</group>
"""
    data = "票号 X\n普通 a/n\n普通 b/s\n"
    result = _parse_template(template, data)
    assert result["codes"] == "a,b"
    assert result["bins"] == "n/s"


def test_per_field_separators_change_between_row_kinds():
    template = CANONICAL_PARENT_TEMPLATE
    data = "\n".join(
        [
            "票号: A",
            "普通明细 a/n",
            "普通明细 b/s",
            "补充明细 c/e",
        ]
    ) + "\n"
    result = _parse_template(template, data)
    assert result["codes"] == EXPECTED_BASIC_CODES
    assert result["bins"] == EXPECTED_BASIC_BINS
    assert "\n" in result["bins"] and result["bins"].endswith("\ne")


def test_swapped_field_order_and_text_order_equivalent_at_engine_level():
    canonical = _parse_template(
        CANONICAL_PARENT_TEMPLATE,
        "票号: A\n普通明细 a/n\n普通明细 b/s\n补充明细 c/e\n",
    )
    swapped = _parse_template(
        SWAPPED_PARENT_TEMPLATE,
        "票号: A\n普通明细 n/a\n普通明细 s/b\n补充明细 e/c\n",
    )
    assert swapped["codes"] == canonical["codes"] == EXPECTED_BASIC_CODES
    assert swapped["bins"] == canonical["bins"] == EXPECTED_BASIC_BINS


def test_duplicate_plain_remark_keeps_first_value():
    template = """
<group name="ticket">
票号 {{ ticket_no }}
备注 {{ remark }}
</group>
"""
    data = "票号 X\n备注 第一条备注\n备注 第二条备注\n"
    result = _parse_template(template, data)
    assert result["remark"] == "第一条备注"


def test_single_field_joinmatches_unchanged():
    template = """
<group name="ifaces*">
interface {{ name }}
vlan {{ vlan | joinmatches(", ") }}
</group>
"""
    data = "interface Gi1\nvlan 10\nvlan 20\nvlan 30\n"
    parser = ttp(data, template, log_level="error")
    parser.parse()
    result = parser.result()
    assert result == [[{"ifaces": [{"name": "Gi1", "vlan": "10, 20, 30"}]}]]


def test_multiple_joinmatches_with_shared_separator_still_works():
    template = """
<group name="ports*">
port {{ port }}
{{ tagged | joinmatches(", ") }} {{ name | joinmatches(", ") }}
</group>
"""
    data = "port 1\n60 ABC\n70 DEF\n"
    parser = ttp(data, template, log_level="error")
    parser.parse()
    result = parser.result()
    assert result == [
        [{"ports": [{"port": "1", "tagged": "60, 70", "name": "ABC, DEF"}]}]
    ]


def test_native_nested_group_output_still_attributes_child():
    template = """
<group name="interfaces*">
interface {{ name }}
<group name="ipv4*">
ipv4 address {{ ip }} {{ mask }}
</group>
!{{ _end_ }}
</group>
"""
    data = (
        "interface Gig1\n"
        "ipv4 address 1.2.3.4 255.255.255.0\n"
        "!\n"
        "interface Gig2\n"
        "ipv4 address 5.6.7.8 255.255.255.0\n"
        "!\n"
    )
    parser = ttp(data, template, log_level="error")
    parser.parse()
    result = parser.result()
    interfaces = result[0][0]["interfaces"]
    assert [item["name"] for item in interfaces] == ["Gig1", "Gig2"]
    assert interfaces[0]["ipv4"] == [{"ip": "1.2.3.4", "mask": "255.255.255.0"}]
    assert interfaces[1]["ipv4"] == [{"ip": "5.6.7.8", "mask": "255.255.255.0"}]


def test_check_group_template_joins_with_its_own_separators():
    block = (
        "【检查子组】\n"
        "检查组 CK-X\n"
        "检查明细 u/x\n"
        "检查明细 v/y\n"
        "子章: OK\n"
        "【/检查子组】\n"
    )
    data = single_group_dict(run_ttp(CHECK_GROUP_TEMPLATE, block), "check")
    assert data["codes"] == EXPECTED_CHECK_CODES
    assert data["bins"] == EXPECTED_CHECK_BINS
    assert data["sub_stamp"] == "OK"


# ---------------------------------------------------------------------------
# Package-level scenario from the question
# ---------------------------------------------------------------------------

def test_basic_ticket_values_and_duplicate_remark():
    ticket = parse_ticket(BASIC_A_TEXT, ticket_id="BASIC-A")
    assert ticket.display_no == "A"
    assert ticket.codes == EXPECTED_BASIC_CODES
    assert ticket.bins == EXPECTED_BASIC_BINS
    assert ticket.remark == "同一备注"
    assert len(ticket.entries) == 3
    assert [(entry.code, entry.bin_location) for entry in ticket.entries] == [
        ("a", "n"),
        ("b", "s"),
        ("c", "e"),
    ]


def test_swapped_variant_package_parse_matches_canonical():
    canonical = parse_ticket(BASIC_A_TEXT, ticket_id="CANON")
    swapped = parse_ticket(
        TicketIncoming(text=SWAPPED_A_TEXT, ticket_id="SWAPPED", template_variant="swapped")
    )
    assert swapped.codes == canonical.codes == EXPECTED_BASIC_CODES
    assert swapped.bins == canonical.bins == EXPECTED_BASIC_BINS
    assert swapped.remark == canonical.remark == "同一备注"


def test_template_files_exist_and_contain_distinct_field_separators():
    assert (TEMPLATE_DIR / "parent_canonical.ttp").is_file()
    assert (TEMPLATE_DIR / "parent_swapped.ttp").is_file()
    assert (TEMPLATE_DIR / "check_group.ttp").is_file()
    assert 'codes | joinmatches(",")' in CANONICAL_PARENT_TEMPLATE
    assert 'bins | joinmatches("/")' in CANONICAL_PARENT_TEMPLATE
    assert 'codes | joinmatches(" ")' in CANONICAL_PARENT_TEMPLATE
    assert "bins | joinmatches }}" in CANONICAL_PARENT_TEMPLATE or (
        "bins | joinmatches\n" in CANONICAL_PARENT_TEMPLATE
    )
    assert 'codes | joinmatches("+")' in CHECK_GROUP_TEMPLATE
    assert 'bins | joinmatches(":")' in CHECK_GROUP_TEMPLATE
    assert "default" not in CANONICAL_PARENT_TEMPLATE.replace(" ", "")


def test_ticket_with_check_subgroup_keeps_parent_values_and_attributes_group():
    desk = ReceivingDesk()
    ticket = desk.parse(
        TicketIncoming(text=TICKET_A_WITH_CHECK_TEXT, ticket_id=TICKET_ONE_ID)
    )
    assert ticket.display_no == "A"
    assert ticket.codes == EXPECTED_BASIC_CODES
    assert ticket.bins == EXPECTED_BASIC_BINS
    assert ticket.parent_stamp == "OK"
    assert len(ticket.check_groups) == 1
    subgroup = ticket.check_groups[0]
    assert subgroup.codes == EXPECTED_CHECK_CODES
    assert subgroup.bins == EXPECTED_CHECK_BINS
    assert subgroup.stamp == "OK"
    assert subgroup.after_parent_entries == 1
    assert subgroup.rows == [("u", "x"), ("v", "y")]


def test_full_scenario_report_all_checks_pass():
    report = run_scenario()
    failed = [check for check in report.checks if not check.ok]
    assert not failed, [(check.name, check.expected, check.observed) for check in failed]
    assert report.ok is True
    assert report.acceptance_count == 2
    assert report.published_ids == [TICKET_ONE_ID]
    assert report.rejected_ids == [TICKET_TWO_ID]


def test_two_same_display_a_tickets_gate_and_receipts():
    desk = ReceivingDesk()
    first = desk.parse(
        TicketIncoming(text=TICKET_A_WITH_CHECK_TEXT, ticket_id=TICKET_ONE_ID)
    )
    second = desk.parse(
        TicketIncoming(text=TICKET_A_NO_PARENT_STAMP_TEXT, ticket_id=TICKET_TWO_ID)
    )

    receipt_first = desk.finalize(first)
    receipt_second = desk.finalize(second)

    assert receipt_first.accepted is True
    assert receipt_first.verdict == "accepted"
    assert receipt_first.fields["parent_stamp"] == "OK"
    assert receipt_first.fields["codes"] == EXPECTED_BASIC_CODES

    assert second.display_no == "A"
    assert second.parent_stamp is None
    assert second.check_groups[0].stamp == "OK"
    assert receipt_second.accepted is False
    assert receipt_second.verdict == "rejected"
    assert receipt_second.fields["parent_stamp"] is None
    assert receipt_second.fields["codes"] != EXPECTED_BASIC_CODES

    assert [ticket.ticket_id for ticket in desk.published] == [TICKET_ONE_ID]
    assert [ticket.ticket_id for ticket in desk.rejected] == [TICKET_TWO_ID]
    assert len(desk.receipts) == 2
    assert desk.acceptance_count == 2

    for receipt, parent_id in (
        (receipt_first, TICKET_ONE_ID),
        (receipt_second, TICKET_TWO_ID),
    ):
        assert len(receipt.subgroup_attributions) == 1
        attribution = receipt.subgroup_attributions[0]
        assert attribution["parent_ticket_id"] == parent_id
        assert attribution["parent_display_no"] == "A"
        assert set(receipt.full_ticket.keys()) == {
            "ticket_id",
            "display_no",
            "template_variant",
            "fields",
            "entries",
            "check_groups",
        }
        assert len(receipt.full_ticket["entries"]) == 3

    assert receipt_first.subgroup_attributions[0]["codes"] == EXPECTED_CHECK_CODES
    assert receipt_first.subgroup_attributions[0]["bins"] == EXPECTED_CHECK_BINS
    assert receipt_second.subgroup_attributions[0]["codes"] == "w+z"
    assert receipt_second.subgroup_attributions[0]["bins"] == "k:l"


def test_finalize_is_exactly_once_per_parent_ticket():
    desk = ReceivingDesk()
    first_ticket, first_receipt = desk.process(
        TicketIncoming(text=TICKET_A_WITH_CHECK_TEXT, ticket_id=TICKET_ONE_ID)
    )
    second_ticket, second_receipt = desk.process(
        TicketIncoming(text=TICKET_A_NO_PARENT_STAMP_TEXT, ticket_id=TICKET_TWO_ID)
    )
    assert desk.finalize(first_ticket) is first_receipt
    assert desk.finalize(second_ticket) is second_receipt
    assert desk.acceptance_count == 2
    assert [receipt.acceptance_seq for receipt in desk.receipts] == [1, 2]


def test_rejected_ticket_leaves_no_dangling_published_subgroup():
    report = run_scenario().to_dict()
    published = [
        receipt for receipt in report["receipts"] if receipt["published"]
    ]
    assert [receipt["ticket_id"] for receipt in published] == [TICKET_ONE_ID]

    published_attribution_parents = {
        item["parent_ticket_id"]
        for receipt in published
        for item in receipt["subgroup_attributions"]
    }
    assert published_attribution_parents == {TICKET_ONE_ID}

    rejected = [receipt for receipt in report["receipts"] if not receipt["published"]]
    assert len(rejected) == 1
    assert rejected[0]["ticket_id"] == TICKET_TWO_ID
    assert rejected[0]["subgroup_attributions"][0]["parent_ticket_id"] == TICKET_TWO_ID

    serialized = json.dumps(report, ensure_ascii=False)
    assert TICKET_TWO_ID in serialized


def test_processing_order_does_not_cross_contaminate_stamps():
    desk = ReceivingDesk()
    second = desk.parse(
        TicketIncoming(text=TICKET_A_NO_PARENT_STAMP_TEXT, ticket_id=TICKET_TWO_ID)
    )
    first = desk.parse(
        TicketIncoming(text=TICKET_A_WITH_CHECK_TEXT, ticket_id=TICKET_ONE_ID)
    )
    receipt_second = desk.finalize(second)
    receipt_first = desk.finalize(first)
    assert receipt_second.verdict == "rejected"
    assert receipt_second.fields["parent_stamp"] is None
    assert receipt_first.verdict == "accepted"
    assert receipt_first.fields["parent_stamp"] == "OK"
    assert [receipt.acceptance_seq for receipt in desk.receipts] == [1, 2]


@pytest.mark.parametrize("stamp_value,expected_verdict", [("OK", "accepted"), ("ok", "rejected"), ("PENDING", "rejected")])
def test_gate_requires_exact_own_parent_ok(stamp_value, expected_verdict):
    text = (
        "票号: Z\n"
        "备注: gate\n"
        "普通明细 a/n\n"
        f"父章: {stamp_value}\n"
    )
    desk = ReceivingDesk()
    ticket = desk.parse(TicketIncoming(text=text, ticket_id="GATE"))
    receipt = desk.finalize(ticket)
    assert receipt.verdict == expected_verdict


def test_solve_entrypoint_exits_zero_and_emits_report_json():
    completed = subprocess.run(
        [sys.executable, str(WORKSPACE / "solve.py")],
        cwd=str(WORKSPACE),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    report = json.loads(completed.stdout)
    assert report["ok"] is True
    assert all(check["ok"] for check in report["checks"])
    assert "26/26 checks passed" in completed.stderr


def test_python_module_entrypoint_runs():
    completed = subprocess.run(
        [sys.executable, "-m", "receiving"],
        cwd=str(WORKSPACE),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["ok"] is True


EXAMPLES_DIR = WORKSPACE / "receiving" / "examples"


def test_example_artifacts_parse_to_spec_values():
    parent = single_group_dict(
        run_ttp(
            CANONICAL_PARENT_TEMPLATE,
            (EXAMPLES_DIR / "parent_a.txt").read_text(encoding="utf-8"),
        ),
        "ticket",
    )
    assert parent["codes"] == EXPECTED_BASIC_CODES
    assert parent["bins"] == EXPECTED_BASIC_BINS

    swapped = single_group_dict(
        run_ttp(
            SWAPPED_PARENT_TEMPLATE,
            (EXAMPLES_DIR / "parent_a_swapped.txt").read_text(encoding="utf-8"),
        ),
        "ticket",
    )
    assert swapped["codes"] == EXPECTED_BASIC_CODES
    assert swapped["bins"] == EXPECTED_BASIC_BINS

    check = single_group_dict(
        run_ttp(
            CHECK_GROUP_TEMPLATE,
            (EXAMPLES_DIR / "check_a.txt").read_text(encoding="utf-8"),
        ),
        "check",
    )
    assert check["codes"] == EXPECTED_CHECK_CODES
    assert check["bins"] == EXPECTED_CHECK_BINS

    desk = ReceivingDesk()
    ticket_one = desk.parse(
        TicketIncoming(
            text=(EXAMPLES_DIR / "ticket_a_with_check.txt").read_text(encoding="utf-8"),
            ticket_id=TICKET_ONE_ID,
        )
    )
    ticket_two = desk.parse(
        TicketIncoming(
            text=(EXAMPLES_DIR / "ticket_a_no_parent_stamp.txt").read_text(encoding="utf-8"),
            ticket_id=TICKET_TWO_ID,
        )
    )
    assert desk.finalize(ticket_one).accepted is True
    assert desk.finalize(ticket_two).accepted is False


def test_ttp_cli_runs_canonical_template_on_example_data():
    completed = subprocess.run(
        [
            str(WORKSPACE / ".venv" / "bin" / "ttp"),
            "--data",
            str(EXAMPLES_DIR / "parent_a.txt"),
            "--template",
            str(TEMPLATE_DIR / "parent_canonical.ttp"),
            "--outputter",
            "json",
        ],
        cwd=str(WORKSPACE),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)
    ticket = payload[0][0]["ticket"]
    assert ticket["codes"] == EXPECTED_BASIC_CODES
    assert ticket["bins"] == EXPECTED_BASIC_BINS
