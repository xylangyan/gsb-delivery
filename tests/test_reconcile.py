"""
Tests for the reconciliation of the jsonlines Reader.
"""

import io

import jsonlines
import pytest

from jsonlines import ChangeType


DETAIL_TEXT = "\n".join(
    [
        '{"po": "P7", "supplier": "A", "amount": 100}',  # line 1
        '{"po": "P8", "supplier": "A", "amount": 100}',  # line 2
        "",  # line 3: empty, still occupies a line number
        "{corrupt",  # line 4: invalid json, still occupies a line number
        '{"po": "P7", "supplier": "B", "amount": 100}',  # line 5
        '{"po": "P8", "supplier": "B", "amount": 100}',  # line 6
        '{"po": "P9", "supplier": "A", "amount": 40}',  # line 7
        '{"po": "P10", "supplier": null, "amount": 30}',  # line 8
        '{"po": "P7", "supplier": "B", "amount": 100}',  # line 9: same as 5
    ]
)


def make_recon() -> jsonlines.Reconciliation:
    reader = jsonlines.Reader(io.StringIO(DETAIL_TEXT))
    recon = reader.reconcile()
    recon.add_statement("甲", ["P7", "P8"], {"A": 100, "B": 100})
    recon.add_statement("乙", ["P9"], {"A": 40})
    recon.add_statement("丙", ["P10"], {None: 30})
    # every valid line has its own amount voucher
    for lineno in (1, 2, 5, 6, 7, 8, 9):
        assert recon.add_voucher(f"M{lineno}", "amount", [lineno])
    # supplier voucher S works on line 1 or line 7
    assert recon.add_voucher("S", "supplier", [1, 7])
    # lines 2, 5, 6, 8 each have their own supplier voucher; line 9 has none
    for lineno in (2, 5, 6, 8):
        assert recon.add_voucher(f"V{lineno}", "supplier", [lineno])
    return recon


def payable_linenos(recon: jsonlines.Reconciliation, supplier=jsonlines.ANY_SUPPLIER):
    return sorted(line.lineno for line in recon.payable(supplier))


def test_first_settlement_batch() -> None:
    recon = make_recon()
    batch = recon.settle()
    assert not batch.frozen_regions
    changes = {(c.statement_id, c.purchase_order): c for c in batch.changes}
    assert set(changes) == {
        ("甲", "P7"),
        ("甲", "P8"),
        ("乙", "P9"),
        ("丙", "P10"),
    }
    # voucher S can only be used once per payment result, so the only
    # ledger-consistent arrangement pays lines 5, 2, 7 and 8
    assert changes[("甲", "P7")].type is ChangeType.PAYABLE
    assert changes[("甲", "P7")].line.lineno == 5
    assert changes[("甲", "P8")].line.lineno == 2
    assert changes[("乙", "P9")].line.lineno == 7
    assert changes[("丙", "P10")].line.lineno == 8
    # downstream queries by supplier, with physical line numbers
    assert payable_linenos(recon, "B") == [5]
    assert payable_linenos(recon, "A") == [2, 7]
    assert payable_linenos(recon, None) == [8]
    assert payable_linenos(recon) == [2, 5, 7, 8]
    # a second settle without new events is a no-op
    assert recon.settle().changes == ()


def test_late_voucher_turns_orders_pending() -> None:
    recon = make_recon()
    recon.settle()
    # 乙 receives voucher S2, attesting only line 7's supplier
    assert recon.add_voucher("S2", "supplier", [7])
    batch = recon.settle()
    assert not batch.frozen_regions
    changes = {(c.statement_id, c.purchase_order): c for c in batch.changes}
    # P7 and P8 map to different lines in different arrangements now
    assert changes[("甲", "P7")].type is ChangeType.PENDING
    assert changes[("甲", "P8")].type is ChangeType.PENDING
    # line 7 is still the only option for P9, now backed by S or S2
    p9 = changes[("乙", "P9")]
    assert p9.type is ChangeType.PAYABLE
    assert p9.line.lineno == 7
    supplier_vouchers = {
        use.voucher_id for use in p9.line.vouchers if use.field == "supplier"
    }
    assert supplier_vouchers == {"S", "S2"}
    # 丙 shares no vouchers and is not recomputed: no change emitted
    assert ("丙", "P10") not in changes
    # line 5 is pending, so a query by supplier B no longer shows it
    assert payable_linenos(recon, "B") == []
    assert payable_linenos(recon, None) == [8]


def test_revoke_restores_previous_payment() -> None:
    recon = make_recon()
    recon.settle()
    recon.add_voucher("S2", "supplier", [7])
    recon.settle()
    assert recon.revoke_voucher("S2")
    batch = recon.settle()
    changes = {(c.statement_id, c.purchase_order): c for c in batch.changes}
    assert changes[("甲", "P7")].type is ChangeType.PAYABLE
    assert changes[("甲", "P7")].line.lineno == 5
    assert changes[("甲", "P8")].line.lineno == 2
    p9 = changes[("乙", "P9")]
    assert p9.line.lineno == 7
    supplier_vouchers = {
        use.voucher_id for use in p9.line.vouchers if use.field == "supplier"
    }
    assert supplier_vouchers == {"S"}
    assert payable_linenos(recon) == [2, 5, 7, 8]


def test_missing_voucher_freezes_contending_statements() -> None:
    recon = make_recon()
    recon.settle()
    # revoke the supplier voucher of line 5: 甲 and 乙 both need voucher S
    # now, and line 9 cannot stand in because it has no supplier voucher
    assert recon.revoke_voucher("V5")
    batch = recon.settle()
    changes = {(c.statement_id, c.purchase_order): c for c in batch.changes}
    assert changes[("甲", "P7")].type is ChangeType.FROZEN
    assert changes[("甲", "P8")].type is ChangeType.FROZEN
    assert changes[("乙", "P9")].type is ChangeType.FROZEN
    assert ("丙", "P10") not in changes
    (region,) = batch.frozen_regions
    assert set(region.statement_ids) == {"甲", "乙"}
    assert set(region.purchase_orders) == {"P7", "P8", "P9"}
    # the contended voucher is S; line 5 and 9 lack supplier vouchers
    assert "S" in region.contended_vouchers
    problems = {(p.statement_id, p.purchase_order): p for p in region.problems}
    assert (5, "supplier") in problems[("甲", "P7")].missing_vouchers
    assert (9, "supplier") in problems[("甲", "P7")].missing_vouchers
    # 丙 still pays out on its own, queryable by the null supplier
    assert payable_linenos(recon, None) == [8]
    assert recon.payable(None)[0].lineno == 8


def test_frozen_region_recovers_after_re_signing() -> None:
    recon = make_recon()
    recon.settle()
    recon.revoke_voucher("V5")
    recon.settle()
    assert recon.statement_status("甲") == {
        "P7": ChangeType.FROZEN,
        "P8": ChangeType.FROZEN,
    }
    # re-signing uses a new voucher id
    assert recon.add_voucher("V5b", "supplier", [5])
    batch = recon.settle()
    assert not batch.frozen_regions
    assert payable_linenos(recon) == [2, 5, 7, 8]


def test_voucher_lifecycle() -> None:
    recon = make_recon()
    # re-sending a live voucher with identical content counts as one copy
    assert not recon.add_voucher("S", "supplier", [1, 7])
    # same id with different content is rejected
    with pytest.raises(ValueError):
        recon.add_voucher("S", "supplier", [1])
    # revocation may arrive before the voucher itself
    assert not recon.revoke_voucher("S9")
    # the original voucher can no longer be activated under that id
    assert not recon.add_voucher("S9", "supplier", [9])
    # re-signing with a new id works
    assert recon.add_voucher("S9b", "supplier", [9])
    assert recon.revoke_voucher("S9b")
    assert not recon.add_voucher("S9b", "supplier", [9])


def test_line_without_supplier_field_cannot_settle() -> None:
    text = '{"po": "P1", "amount": 10}\n'
    recon = jsonlines.Reader(io.StringIO(text)).reconcile()
    recon.add_statement("单", ["P1"], {"A": 10})
    recon.add_voucher("M1", "amount", [1])
    recon.add_voucher("V1", "supplier", [1])
    batch = recon.settle()
    (region,) = batch.frozen_regions
    assert region.problems[0].detail == "no matching detail line in the file"


def test_queries_require_settled_state() -> None:
    recon = make_recon()
    with pytest.raises(RuntimeError):
        recon.payable()
    recon.settle()
    recon.add_voucher("S2", "supplier", [7])
    with pytest.raises(RuntimeError):
        recon.statement_status("甲")
    recon.settle()
    assert recon.statement_status("甲") == {
        "P7": ChangeType.PENDING,
        "P8": ChangeType.PENDING,
    }


def test_statement_validation() -> None:
    recon = jsonlines.Reader(io.StringIO(DETAIL_TEXT)).reconcile()
    recon.add_statement("甲", ["P7"], {"A": 100})
    with pytest.raises(ValueError):
        recon.add_statement("乙", ["P7"], {"A": 100})  # po already used
    with pytest.raises(ValueError):
        recon.add_statement("甲", ["P8"], {"A": 100})  # duplicate id
    with pytest.raises(ValueError):
        recon.add_voucher("X", "currency", [1])  # invalid field


def test_reader_normal_mode_unaffected() -> None:
    reader = jsonlines.Reader(io.StringIO('{"a": 1}\n{"b": 2}\n'))
    assert list(reader) == [{"a": 1}, {"b": 2}]
