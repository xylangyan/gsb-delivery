"""原票校验：两张小计、成对冲销、同号同纸、精度不符。"""

import pytest

from settlement.errors import VoucherValidationError
from settlement.ionio import load_one
from settlement.model import parse_voucher
from tests.settlement_factories import voucher_text


def test_store_subtotal_mismatch_is_rejected():
    text = voucher_text(
        "V1",
        [{"line_id": "L1", "store": "S1", "category": "C1", "approved": None, "actual": "10.00"}],
        store_subtotals={"S1": "11.00"},
    )
    with pytest.raises(VoucherValidationError) as exc:
        parse_voucher(load_one(text))
    assert "门店" in str(exc.value) and "不抵平" in str(exc.value)


def test_category_subtotal_mismatch_is_rejected():
    text = voucher_text(
        "V1",
        [{"line_id": "L1", "store": "S1", "category": "C1", "approved": None, "actual": "10.00"}],
        category_subtotals={"C1": "10.0"},
    )
    with pytest.raises(VoucherValidationError) as exc:
        parse_voucher(load_one(text))
    assert "分位精度不一致" in str(exc.value)


def test_signed_annotation_is_required_on_both_subtotals():
    text = voucher_text("V1", [
        {"line_id": "L1", "store": "S1", "category": "C1", "approved": None, "actual": "10.00"}
    ])
    broken = text.replace("signed::", "plain::", 1)
    with pytest.raises(VoucherValidationError, match="signed"):
        parse_voucher(load_one(broken))


def test_paired_reversals_must_net_to_zero():
    rows = [
        {"line_id": "L1", "store": "S1", "category": "C1", "approved": None,
         "actual": "10.00", "reversal_of": "L2"},
        {"line_id": "L2", "store": "S1", "category": "C1", "approved": None,
         "actual": "-9.00", "reversal_of": "L1"},
    ]
    with pytest.raises(VoucherValidationError, match="未抵平"):
        parse_voucher(load_one(voucher_text("V1", rows)))


def test_unpaired_reversal_is_rejected():
    rows = [
        {"line_id": "L1", "store": "S1", "category": "C1", "approved": None,
         "actual": "10.00", "reversal_of": "L9"},
    ]
    with pytest.raises(VoucherValidationError) as exc:
        parse_voucher(load_one(voucher_text("V1", rows)))
    assert "成对" in str(exc.value) or "不存在" in str(exc.value)


def test_balanced_reversal_pair_passes():
    rows = [
        {"line_id": "L1", "store": "S1", "category": "C1", "approved": None,
         "actual": "10.00", "reversal_of": "L2"},
        {"line_id": "L2", "store": "S1", "category": "C1", "approved": None,
         "actual": "-10.00", "reversal_of": "L1"},
    ]
    voucher = parse_voucher(load_one(voucher_text("V1", rows)))
    assert voucher.store_subtotals["S1"] == 0


def test_reversal_target_cannot_be_reused():
    rows = [
        {"line_id": "L1", "store": "S1", "category": "C1", "approved": None,
         "actual": "10.00", "reversal_of": "L3"},
        {"line_id": "L2", "store": "S1", "category": "C1", "approved": None,
         "actual": "10.00", "reversal_of": "L3"},
        {"line_id": "L3", "store": "S1", "category": "C1", "approved": None,
         "actual": "-20.00", "reversal_of": "L1"},
    ]
    with pytest.raises(VoucherValidationError, match="多笔"):
        parse_voucher(load_one(voucher_text("V1", rows)))


def test_correction_cycle_is_rejected():
    rows = [
        {"line_id": "L1", "store": "S1", "category": "C1", "approved": None,
         "actual": "1.00", "corrects": "L2"},
        {"line_id": "L2", "store": "S1", "category": "C1", "approved": None,
         "actual": "1.00", "corrects": "L1"},
    ]
    with pytest.raises(VoucherValidationError, match="环"):
        parse_voucher(load_one(voucher_text("V1", rows)))


def test_same_id_with_different_paper_is_rejected(tmp_path):
    from settlement import LedgerService

    service = LedgerService(tmp_path)
    text = voucher_text("V1", [
        {"line_id": "L1", "store": "S1", "category": "C1", "approved": None, "actual": "10.00"}
    ])
    service.ingest_voucher(text)
    with pytest.raises(VoucherValidationError, match="同一张纸"):
        service.ingest_voucher(text.replace("10.00", "10.01"))


def test_duplicate_line_id_within_voucher_is_rejected():
    rows = [
        {"line_id": "L1", "store": "S1", "category": "C1", "approved": None, "actual": "10.00"},
        {"line_id": "L1", "store": "S1", "category": "C2", "approved": None, "actual": "5.00"},
    ]
    with pytest.raises(VoucherValidationError, match="line_id 重复"):
        parse_voucher(load_one(voucher_text("V1", rows)))


def test_missing_required_field_is_rejected():
    raw = load_one('voucher::{voucher_id:"V1", period:"P"}')
    with pytest.raises(VoucherValidationError, match="必填字段"):
        parse_voucher(raw)
