import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from reconciliation import (
    BprShare,
    DepositGroup,
    DepositRecord,
    FeeAllowance,
    FeeShare,
    FeeVoucher,
    InfeasiblePlan,
    Ledger,
    MissingBprAmount,
    ReconciliationError,
    dollars_to_cents,
    load_remittance,
    solve_fees,
    solve_global,
)

FEE = 'BANK_FEE'
REMIT = os.path.join(os.path.dirname(__file__), '..', 'remittances')


@pytest.fixture
def local_remittances():
    return [
        load_remittance(os.path.join(REMIT, 'remit_a.835'), 'ORIGIN-A', 'TRN-9001'),
        load_remittance(os.path.join(REMIT, 'remit_b.835'), 'ORIGIN-B', 'TRN-9001'),
        load_remittance(os.path.join(REMIT, 'remit_c_refund.835'), 'ORIGIN-C', 'TRN-9001'),
    ]


@pytest.fixture
def mapping_sheet():
    return {
        'ORIGIN-A': (FeeAllowance(FEE, choices=(1, 2)),),
        'ORIGIN-B': (FeeAllowance(FEE, minimum=0, maximum=2),),
        'ORIGIN-C': (),
    }


def test_bpr_amounts_are_exact_cents(local_remittances):
    assert [r.bpr_cents for r in local_remittances] == [101, 101, -20]


def test_missing_bpr_amount_is_not_zero():
    with pytest.raises(MissingBprAmount):
        load_remittance(os.path.join(REMIT, 'remit_no_bpr_amount.835'), 'ORIGIN-D', 'TRN-9002')


def test_sub_cent_amounts_rejected():
    with pytest.raises(ReconciliationError):
        dollars_to_cents(1.001)


def test_batch_plan_min_spread_then_earlier_tx_charged_less(local_remittances, mapping_sheet):
    plan = solve_fees(local_remittances, mapping_sheet, 179, FEE)
    nets = {a.origin_id: a.net_cents for a in plan}
    # both (fee 1, 2) and (2, 1) give spread 1; the earlier transaction is charged less
    assert (nets['ORIGIN-A'], nets['ORIGIN-B'], nets['ORIGIN-C']) == (100, 99, -20)
    assert sum(nets.values()) == 179
    # equal BPRs are not collapsed: each origin keeps its own line
    assert len(plan) == 3


def test_revoked_allowance_makes_real_fee_infeasible(local_remittances, mapping_sheet):
    revoked = dict(mapping_sheet, **{'ORIGIN-B': ()})
    with pytest.raises(InfeasiblePlan) as excinfo:
        solve_fees(local_remittances, revoked, 179, FEE)
    evidence = excinfo.value.evidence
    assert evidence['required_fee_cents'] == 3
    assert evidence['max_coverable_cents'] == 2


def test_unmapped_remittance_same_trace_does_not_add_fees(local_remittances, mapping_sheet):
    extra = load_remittance(os.path.join(REMIT, 'remit_unmapped.835'), 'ORIGIN-X', 'TRN-9001')
    assert extra.trace == local_remittances[0].trace
    plan = solve_fees(local_remittances, mapping_sheet, 179, FEE)
    assert sum(a.fee_cents for a in plan) == 3
    assert all(a.origin_id != 'ORIGIN-X' for a in plan)


def test_shared_voucher_global_infeasibility():
    g1 = load_remittance(os.path.join(REMIT, 'remit_g1.835'), 'ORIGIN-G1', 'TRN-7001')
    g2 = load_remittance(os.path.join(REMIT, 'remit_g2.835'), 'ORIGIN-G2', 'TRN-7002')
    mapping = {
        'ORIGIN-G1': (FeeAllowance(FEE, minimum=0, maximum=2),),
        'ORIGIN-G2': (FeeAllowance(FEE, minimum=0, maximum=2),),
    }
    groups = (DepositGroup('DEP-1', 'TRN-7001', 99, (g1,)),
              DepositGroup('DEP-2', 'TRN-7002', 99, (g2,)))
    for group in groups:  # each group passes on its own
        assert solve_fees(group.remittances, mapping, group.deposit_cents, FEE)
    voucher = FeeVoucher('VCH-3CENT', FEE, total_cents=3)
    with pytest.raises(InfeasiblePlan) as excinfo:
        solve_global(groups, mapping, voucher)
    evidence = excinfo.value.evidence
    assert evidence['voucher_total_cents'] == 3
    assert evidence['required_fee_cents'] == 4
    assert evidence['shortfall_cents'] == 1


@pytest.fixture
def ledger():
    voucher = FeeVoucher('VCH-4CENT', FEE, total_cents=4)
    book = Ledger([voucher], {'ORIGIN-G1': 101, 'ORIGIN-G2': 101})
    book.book(DepositRecord('DEP-1', 'TRN-7001', 99,
                            bpr_shares=(BprShare('ORIGIN-G1', 101),),
                            fee_shares=(FeeShare('VCH-4CENT', FEE, 2),)))
    book.book(DepositRecord('DEP-2', 'TRN-7002', 99,
                            bpr_shares=(BprShare('ORIGIN-G2', 101),),
                            fee_shares=(FeeShare('VCH-4CENT', FEE, 2),)))
    return book


def test_shares_released_only_after_exact_reversal_confirmation(ledger):
    ledger.request_reversal('DEP-1')
    assert ledger.voucher_available('VCH-4CENT') == 0  # still held
    with pytest.raises(ReconciliationError):
        ledger.confirm_reversal('DEP-1', 'TRN-7001', 98)  # imprecise
    assert ledger.voucher_available('VCH-4CENT') == 0
    ledger.confirm_reversal('DEP-1', 'TRN-7001', 99)
    assert ledger.voucher_available('VCH-4CENT') == 2


def test_failed_replacement_publishes_nothing(ledger):
    ledger.request_reversal('DEP-1')
    ledger.confirm_reversal('DEP-1', 'TRN-7001', 99)
    versions_before = len(ledger.versions)
    with pytest.raises(ReconciliationError):
        ledger.replace('DEP-1', [
            DepositRecord('DEP-1A', 'TRN-7001', 50,
                          bpr_shares=(BprShare('ORIGIN-G1', 53),),
                          fee_shares=(FeeShare('VCH-4CENT', FEE, 3),)),
            DepositRecord('DEP-1B', 'TRN-7001', 49,
                          bpr_shares=(BprShare('ORIGIN-G1', 48),)),
        ])
    assert len(ledger.versions) == versions_before
    assert 'DEP-1A' not in ledger.deposits


def test_closed_transactions_cannot_be_reallocated(ledger):
    ledger.request_reversal('DEP-1')
    ledger.confirm_reversal('DEP-1', 'TRN-7001', 99)
    ledger.close('ORIGIN-G2')
    with pytest.raises(ReconciliationError):
        ledger.replace('DEP-1', [
            DepositRecord('DEP-1A', 'TRN-7001', 50,
                          bpr_shares=(BprShare('ORIGIN-G1', 45), BprShare('ORIGIN-G2', 6)),
                          fee_shares=(FeeShare('VCH-4CENT', FEE, 1),)),
            DepositRecord('DEP-1B', 'TRN-7001', 49,
                          bpr_shares=(BprShare('ORIGIN-G1', 50),),
                          fee_shares=(FeeShare('VCH-4CENT', FEE, 1),)),
        ])


def test_valid_replacement_matches_bpr_shares_exactly(ledger):
    ledger.request_reversal('DEP-1')
    ledger.confirm_reversal('DEP-1', 'TRN-7001', 99)
    ledger.replace('DEP-1', [
        DepositRecord('DEP-1A', 'TRN-7001', 50,
                      bpr_shares=(BprShare('ORIGIN-G1', 51),),
                      fee_shares=(FeeShare('VCH-4CENT', FEE, 1),)),
        DepositRecord('DEP-1B', 'TRN-7001', 49,
                      bpr_shares=(BprShare('ORIGIN-G1', 50),),
                      fee_shares=(FeeShare('VCH-4CENT', FEE, 1),)),
    ])
    assert ledger.attributed('ORIGIN-G1') == 101
    assert ledger.voucher_available('VCH-4CENT') == 0
    assert len(ledger.versions) == 5  # old versions stay readable
