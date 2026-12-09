"""补账规划：PLAN_OK / INFEASIBLE / UNAUTHORIZED 三态与最小费用。"""

from decimal import Decimal as D

from settlement.model import BackfillRequest, Line, Option, OptionGroup
from settlement.planner import PlanStatus, plan_backfill
from tests.settlement_factories import line_text, option_group_text, request_text
from settlement.protocol import parse_request
from settlement.ionio import load_one

ACCOUNT = ("S1", "C1")


def make_line(line_id, actual, *, approved=None, corrects=None, fee="1.00"):
    return Line(
        line_id=line_id,
        voucher_id="V1",
        store="S1",
        category="C1",
        approved=None if approved is None else D(approved),
        actual=D(actual),
        fee=D(fee),
        reversal_of=None,
        corrects=corrects,
    )


def test_ok_when_every_posting_stays_within_approval():
    request = BackfillRequest(
        request_id="R1",
        period="P",
        required=(make_line("L1", "10.00"), make_line("L2", "5.00")),
    )
    plan = plan_backfill(request, {ACCOUNT: D("20.00")})
    assert plan.status is PlanStatus.OK
    assert plan.projected_balances[ACCOUNT] == D("5.00")
    assert set(plan.posting_sequence) == {"L1", "L2"}


def test_infeasible_when_final_balance_negative_under_every_choice():
    request = BackfillRequest(
        request_id="R1",
        period="P",
        required=(make_line("L1", "100.00"),),
    )
    plan = plan_backfill(request, {ACCOUNT: D("10.00")})
    assert plan.status is PlanStatus.INFEASIBLE
    assert plan.violations[0].shortfall == D("90.00")
    assert plan.posting_sequence == ()


def test_unauthorized_when_final_feasible_but_no_authorized_order_exists():
    request = BackfillRequest(
        request_id="R1",
        period="P",
        required=(
            make_line("L1", "60.00", corrects=None),
            make_line("L2", "-60.00", corrects="L1"),
        ),
    )
    plan = plan_backfill(request, {ACCOUNT: D("50.00")})
    assert plan.status is PlanStatus.UNAUTHORIZED
    assert plan.projected_balances[ACCOUNT] == D("50.00")
    assert plan.blocks[0].line_id == "L1"
    assert plan.posting_sequence == ()


def test_reorder_saves_authorization_when_precedence_allows():
    request = BackfillRequest(
        request_id="R1",
        period="P",
        required=(
            make_line("L1", "60.00"),
            make_line("L2", "-40.00"),
        ),
    )
    plan = plan_backfill(request, {ACCOUNT: D("50.00")})
    assert plan.status is PlanStatus.OK
    assert plan.posting_sequence[0] == "L2"
    assert plan.projected_balances[ACCOUNT] == D("30.00")


def test_minimum_fee_option_is_selected():
    cheap = Option("O1", D("1.00"), (make_line("O1L", "-5.00", fee="0.00"),))
    pricey = Option("O2", D("9.00"), (make_line("O2L", "-5.00", fee="0.00"),))
    request = BackfillRequest(
        request_id="R1",
        period="P",
        required=(make_line("L1", "12.00"),),
        option_groups=(OptionGroup("G1", (cheap, pricey)),),
    )
    plan = plan_backfill(request, {ACCOUNT: D("10.00")})
    assert plan.status is PlanStatus.OK
    assert plan.chosen_options == ("O1",)
    assert plan.total_fee == D("2.00")


def test_skipping_all_options_is_allowed_when_feasible():
    option = Option("O1", D("5.00"), (make_line("O1L", "-1.00", fee="0.00"),))
    request = BackfillRequest(
        request_id="R1",
        period="P",
        required=(make_line("L1", "5.00"),),
        option_groups=(OptionGroup("G1", (option,)),),
    )
    plan = plan_backfill(request, {ACCOUNT: D("10.00")})
    assert plan.status is PlanStatus.OK
    assert plan.chosen_options == ()
    assert plan.total_fee == D("1.00")


def test_unauthorized_preferred_over_infeasible_if_some_choice_ends_non_negative():
    rescue = Option("O1", D("1.00"), (make_line("O1L", "50.00", fee="0.00"),))
    request = BackfillRequest(
        request_id="R1",
        period="P",
        required=(
            make_line("L1", "60.00"),
            make_line("L2", "-60.00", corrects="L1"),
        ),
        option_groups=(OptionGroup("G1", (rescue,)),),
    )
    plan = plan_backfill(request, {ACCOUNT: D("50.00")})
    assert plan.status is PlanStatus.UNAUTHORIZED
    assert plan.violations == ()


def test_approved_line_replenishes_then_consumes():
    line = make_line("L1", "30.00", approved="50.00")
    request = BackfillRequest("R1", "P", (line,))
    plan = plan_backfill(request, {ACCOUNT: D("0.00")})
    assert plan.status is PlanStatus.OK
    assert plan.projected_balances[ACCOUNT] == D("20.00")


def test_negative_zero_does_not_turn_balance_negative():
    line = make_line("L1", "-0.00")
    request = BackfillRequest("R1", "P", (line,))
    plan = plan_backfill(request, {ACCOUNT: D("0.00")})
    assert plan.status is PlanStatus.OK
    assert plan.projected_balances[ACCOUNT] == D("0.00")


def test_request_text_parses_option_groups():
    text = request_text(
        "R1",
        [line_text("L1", "S1", "C1", "10.00")],
        option_groups=[
            option_group_text("G1", [
                {"option_id": "O1", "fee": "2.00",
                 "lines": [line_text("O1L", "S1", "C1", "-1.00", fee="0.00")]}
            ])
        ],
    )
    request = parse_request(load_one(text))
    assert request.option_groups[0].options[0].option_id == "O1"
    assert request.fingerprint
