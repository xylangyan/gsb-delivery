"""Ion 文本/二进制保真：精度、负零、注解、两张小计与补账前后。"""

from decimal import Decimal

import pytest

from settlement.ionio import (
    annotations_of,
    canonical_fingerprint,
    deep_equal,
    dump_one,
    is_negative_zero,
    load_one,
)
from settlement.model import parse_voucher, precision_report
from tests.settlement_factories import voucher_text


def test_decimal_precision_and_negative_zero_survive_binary():
    text = '{a: -0.00, b: 0.000, c: 12.30, d: 100, e: null.decimal}'
    value = load_one(text)
    binary = dump_one(value, binary=True)
    again = load_one(binary)

    assert again['a'].as_tuple().exponent == Decimal('-0.00').as_tuple().exponent
    assert is_negative_zero(again['a'])
    assert not is_negative_zero(again['b'])
    assert again['b'].as_tuple().exponent == Decimal('0.000').as_tuple().exponent
    assert str(again['c']) == '12.30'
    assert again['c'].as_tuple().exponent == -2
    assert again['d'] == 100 and isinstance(again['d'], int)
    from settlement.ionio import is_ion_null, null_type_name
    assert is_ion_null(again['e'])
    assert null_type_name(again['e']) == 'DECIMAL'


def test_text_and_binary_versions_of_same_paper_have_one_fingerprint():
    rows = [
        {"line_id": "L1", "store": "S1", "category": "C1", "approved": "50.00", "actual": "30.00"},
        {"line_id": "L2", "store": "S1", "category": "C2", "approved": "40.00", "actual": "-0.00"},
        {"line_id": "L3", "store": "S2", "category": "C1", "approved": None, "actual": "20.00"},
    ]
    text = voucher_text("V1", rows)
    from_text = load_one(text)
    binary = dump_one(from_text, binary=True)
    from_binary = load_one(binary)

    assert canonical_fingerprint(from_text) == canonical_fingerprint(from_binary)
    assert deep_equal(from_text, from_binary)
    assert annotations_of(from_text) == ("voucher",)
    assert annotations_of(from_text["store_subtotals"]) == ("signed",)
    assert annotations_of(from_text["lines"][0]) == ("line",)


def test_field_order_does_not_change_fingerprint_but_value_does():
    a = load_one('voucher::{voucher_id:"V1", period:"P", x:1.20, y:-0.00}')
    b = load_one('voucher::{y:-0.00, x:1.20, voucher_id:"V1", period:"P"}')
    c = load_one('voucher::{voucher_id:"V1", period:"P", x:1.2, y:-0.00}')
    assert canonical_fingerprint(a) == canonical_fingerprint(b)
    assert canonical_fingerprint(a) != canonical_fingerprint(c)
    assert deep_equal(a, b)
    assert not deep_equal(a, c)


def test_voucher_precision_report_captures_both_subtotals_and_negative_zero():
    rows = [
        {"line_id": "L1", "store": "S1", "category": "C1", "approved": "50.00", "actual": "30.00"},
        {"line_id": "L2", "store": "S1", "category": "C2", "approved": None, "actual": "-0.00"},
    ]
    voucher = parse_voucher(load_one(voucher_text("V1", rows)))
    report = precision_report(voucher)

    assert report["store_subtotals"] == {"S1": "30.00"}
    assert report["category_subtotals"] == {"C1": "30.00", "C2": "-0.00"}
    neg = next(item for item in report["lines"] if item["line_id"] == "L2")
    assert neg["negative_zero"] is True
    assert neg["actual_exponent"] == -2
    pos = next(item for item in report["lines"] if item["line_id"] == "L1")
    assert pos["negative_zero"] is False


def test_signed_zero_addition_keeps_sign_across_subtotal():
    negative_rows = [
        {"line_id": "L1", "store": "S1", "category": "C1", "approved": None, "actual": "-0.00"},
    ]
    negative = parse_voucher(load_one(voucher_text("VN", negative_rows)))
    assert str(negative.store_subtotals["S1"]) == "-0.00"
    assert negative.store_subtotals["S1"].is_signed()

    canceled_rows = [
        {"line_id": "L1", "store": "S1", "category": "C1", "approved": None, "actual": "5.00"},
        {"line_id": "L2", "store": "S1", "category": "C1", "approved": None, "actual": "-5.00"},
    ]
    canceled = parse_voucher(load_one(voucher_text("VP", canceled_rows)))
    assert str(canceled.store_subtotals["S1"]) == "0.00"
    assert not canceled.store_subtotals["S1"].is_signed()


def test_binary_and_text_payloads_round_trip_through_service(tmp_path):
    from settlement import LedgerService

    rows = [
        {"line_id": "L1", "store": "S1", "category": "C1", "approved": "50.00", "actual": "30.00"},
    ]
    text = voucher_text("V1", rows)
    service = LedgerService(tmp_path)
    first = service.ingest_voucher(text)
    binary = service.get_voucher_payload("V1", binary=True)
    text_again = service.get_voucher_payload("V1", binary=False)

    assert binary[:4] == b"\xe0\x01\x00\xea"
    assert b"voucher::" in text_again
    second = service.ingest_voucher(binary)
    third = service.ingest_voucher(text_again)
    assert first.fingerprint == second.fingerprint == third.fingerprint


def test_unknown_scalar_type_is_rejected_explicitly():
    with pytest.raises(TypeError):
        canonical_fingerprint(object())
