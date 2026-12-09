"""补账前后的 Ion 精度、负零与请求关系端到端保真。"""

from decimal import Decimal as D

import pytest

from settlement import LedgerService, PlanStatus
from settlement.errors import VoucherValidationError
from settlement.ionio import dump_one, is_negative_zero, load_one
from tests.settlement_factories import line_text, request_text, voucher_text


@pytest.fixture()
def service(tmp_path):
    svc = LedgerService(tmp_path)
    svc.ingest_voucher(voucher_text("V1", [
        {"line_id": "L0", "store": "S1", "category": "C1", "approved": None, "actual": "0.00"}
    ]))
    svc.set_opening_balances("P", {("S1", "C1"): D("0.00")})
    return svc


def test_negative_zero_line_keeps_sign_in_posted_entry(service):
    text = request_text("R1", [
        line_text("R1-1", "S1", "C1", "-0.00", fee="0.00")
    ])
    result = service.submit_backfill(text)
    assert result["status"] == PlanStatus.OK.value

    entry = service.history()[0]
    assert str(entry.line.actual) == "-0.00"
    assert is_negative_zero(entry.line.actual)
    assert entry.line.actual.as_tuple().exponent == -2
    assert entry.balance_after == D("0.00")

    binary = dump_one(result, binary=True)
    decoded = load_one(binary)
    posted_actual = decoded["posted"][0]["actual"]
    assert is_negative_zero(posted_actual)
    assert str(posted_actual) == "-0.00"


def test_balances_keep_quantization_before_and_after_backfill(service):
    service.set_opening_balances("P", {("S1", "C1"): D("100.000")})
    text = request_text("R1", [
        line_text("R1-1", "S1", "C1", "30.0000", approved="20.0000")
    ])
    result = service.submit_backfill(text)
    assert result["status"] == PlanStatus.OK.value
    assert service.get_balance("S1", "C1").as_tuple().exponent == -4
    assert service.get_balance("S1", "C1") == D("90.0000")


def test_binary_request_is_accepted_and_binary_voucher_retained(service):
    service.set_opening_balances("P", {("S1", "C1"): D("10.00")})
    text = request_text("R1", [line_text("R1-1", "S1", "C1", "1.00")])
    result = service.submit_backfill(dump_one(load_one(text), binary=True))
    assert result["status"] == PlanStatus.OK.value

    payload = service.get_voucher_payload("V1", binary=True)
    assert payload[:4] == b"\xe0\x01\x00\xea"
    assert load_one(payload)["voucher_id"] == "V1"


def test_reversal_inside_request_must_be_paired_and_balanced():
    text = request_text("R1", [
        line_text("R1-1", "S1", "C1", "10.00", reversal_of="R1-2"),
        line_text("R1-2", "S1", "C1", "-9.00", reversal_of="R1-1"),
    ])
    load_one(text)
    from settlement.protocol import parse_request
    with pytest.raises(VoucherValidationError, match="未抵平"):
        parse_request(text)


def test_correction_chain_ordering_is_reflected_in_posting_sequence(service):
    service.set_opening_balances("P", {("S1", "C1"): D("100.00")})
    text = request_text("R1", [
        line_text("R1-2", "S1", "C1", "5.00", corrects="R1-1"),
        line_text("R1-1", "S1", "C1", "5.00"),
    ])
    result = service.submit_backfill(text)
    assert result["status"] == PlanStatus.OK.value
    assert list(result["posting_sequence"]) == ["R1-1", "R1-2"]


def test_response_contains_distinguishable_violation_and_block_sections(service):
    infeasible = request_text("RBAD", [line_text("RBAD-1", "S1", "C1", "999.00")])
    bad = service.submit_backfill(infeasible)
    assert bad["status"] == PlanStatus.INFEASIBLE.value
    assert len(bad["violations"]) == 1 and bad["blocks"] == []

    unauthorized = request_text("RAUTH", [
        line_text("RAUTH-1", "S1", "C1", "60.00"),
        line_text("RAUTH-2", "S1", "C1", "-60.00", corrects="RAUTH-1"),
    ])
    blocked = service.submit_backfill(unauthorized)
    assert blocked["status"] == PlanStatus.UNAUTHORIZED.value
    assert blocked["violations"] == [] and len(blocked["blocks"]) == 1
