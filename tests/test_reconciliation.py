from decimal import Decimal

import pytest
from pydantic import BaseModel, ValidationError

from pydantic_extra_types.currency_code import Currency, ISO4217
from pydantic_extra_types.reconciliation import (
    CashEntry,
    Disposition,
    GroupSummary,
    PricingRule,
    Reconciler,
    Rulebook,
    VoucherEntry,
    Warehouse,
    is_amount_aligned,
)


def make_rulebook() -> Rulebook:
    return Rulebook(
        rules=(
            PricingRule(rule_id='USD-OLD', instrument='USD', version='old', min_unit=Decimal('0.05')),
            PricingRule(rule_id='USD-NEW', instrument='USD', version='new', min_unit=Decimal('0.01')),
            PricingRule(rule_id='XAU-V1', instrument='XAU', version='metal-v1', min_unit=Decimal('1')),
        )
    )


def cash_entry(**overrides: object) -> CashEntry:
    payload: dict[str, object] = {
        'entry_id': 'e-1',
        'business_no': 'b-1',
        'instrument': 'USD',
        'amount': '1.05',
        'rule_version': 'old',
        'pricing_rule': 'USD-OLD',
    }
    payload.update(overrides)
    return CashEntry(**payload)  # type: ignore[arg-type]


def test_is_amount_aligned_uses_whole_multiples_of_min_unit() -> None:
    assert is_amount_aligned(Decimal('1.05'), Decimal('0.05')) is True
    assert is_amount_aligned(Decimal('3.02'), Decimal('0.01')) is True
    assert is_amount_aligned(Decimal('3.02'), Decimal('0.05')) is False
    assert is_amount_aligned(Decimal('10.50'), Decimal('0.01')) is True


def test_entry_captures_original_amount_spelling_automatically() -> None:
    entry = cash_entry(amount='10.50')
    assert entry.amount == Decimal('10.50')
    assert entry.amount_text == '10.50'


def test_entry_accepts_float_and_keeps_its_text() -> None:
    entry = cash_entry(amount=10.5)
    assert entry.amount == Decimal('10.5')
    assert entry.amount_text == '10.5'


def test_entry_preserves_explicit_amount_text_when_supplied() -> None:
    entry = cash_entry(amount=Decimal('1.05'), amount_text='1.0500')
    assert entry.amount_text == '1.0500'


def test_entry_amount_text_must_spell_same_amount() -> None:
    with pytest.raises(ValidationError, match='amount_text must spell the same amount as amount'):
        cash_entry(amount='1.05', amount_text='1.06')


def test_entry_amount_text_must_be_numeric() -> None:
    with pytest.raises(ValidationError, match='amount_text is not a valid decimal number'):
        cash_entry(amount='1.05', amount_text='abc')


def test_entry_amount_must_be_positive() -> None:
    with pytest.raises(ValidationError, match='Entry amount must be strictly positive'):
        cash_entry(amount='0')


def test_entry_requires_amount() -> None:
    with pytest.raises(ValidationError):
        CashEntry(
            entry_id='e-1',
            business_no='b-1',
            instrument='USD',
            rule_version='old',
            pricing_rule='USD-OLD',
        )


def test_entry_accepts_another_model_instance() -> None:
    entry = cash_entry()
    copied = CashEntry.model_validate(entry)
    assert copied == entry
    assert copied.amount_text == '1.05'


def test_rulebook_rejects_duplicate_instrument_version_pairs() -> None:
    with pytest.raises(ValidationError, match='rulebook_conflict'):
        Rulebook(
            rules=(
                PricingRule(rule_id='r1', instrument='USD', version='v1', min_unit=Decimal('0.01')),
                PricingRule(rule_id='r2', instrument='USD', version='v1', min_unit=Decimal('0.02')),
            )
        )


def test_rulebook_rejects_non_positive_min_unit() -> None:
    with pytest.raises(ValidationError):
        PricingRule(rule_id='r1', instrument='USD', version='v1', min_unit=Decimal('0'))


def test_cash_gate_rejects_metal_and_testing_codes() -> None:
    for code in ('XAU', 'XTS', 'xau'):
        with pytest.raises(ValidationError):
            cash_entry(instrument=code)


def test_voucher_gate_accepts_metal_codes_and_normalizes_case() -> None:
    entry = VoucherEntry(
        entry_id='v-1',
        business_no='b-9',
        instrument='xau',
        amount='2',
        rule_version='metal-v1',
        pricing_rule='XAU-V1',
    )
    assert entry.instrument == 'XAU'
    assert entry.instrument in ISO4217.allowed_currencies
    assert entry.instrument not in Currency.allowed_currencies


def test_existing_single_code_models_keep_their_behavior() -> None:
    class CashModel(BaseModel):
        code: Currency

    class VoucherModel(BaseModel):
        code: ISO4217

    assert CashModel(code='usd').code == 'USD'
    assert VoucherModel(code='xau').code == 'XAU'
    with pytest.raises(ValidationError):
        CashModel(code='XAU')


def test_two_302_bills_split_on_rule_version() -> None:
    old_bill = cash_entry(entry_id='old-302', business_no='b-old', rule_version='old',
                          pricing_rule='USD-OLD', amount='3.02')
    new_bill = cash_entry(entry_id='new-302', business_no='b-new', rule_version='new',
                          pricing_rule='USD-NEW', amount='3.02')
    report = Reconciler(make_rulebook()).reconcile([old_bill, new_bill])
    by_id = {result.entry_id: result for result in report.results}
    assert by_id['old-302'].disposition is Disposition.CORRECT_SOURCE
    assert by_id['new-302'].disposition is Disposition.READY
    assert 'minimum unit' in by_id['old-302'].detail


def test_original_without_supplied_rule_is_held() -> None:
    entry = cash_entry(rule_version='future', pricing_rule='USD-FUTURE')
    result = Reconciler(make_rulebook()).reconcile([entry]).results[0]
    assert result.disposition is Disposition.HOLD_NO_RULE
    assert result.warehouse is Warehouse.CASH


def test_declared_pricing_rule_mismatch_requires_source_correction() -> None:
    entry = cash_entry(rule_version='new', pricing_rule='USD-OLD')
    result = Reconciler(make_rulebook()).reconcile([entry]).results[0]
    assert result.disposition is Disposition.CORRECT_SOURCE
    assert 'does not match rulebook rule' in result.detail


def test_reversal_checked_under_original_bill_version_and_keeps_reference() -> None:
    original = cash_entry(entry_id='old-105', business_no='b-old', amount='1.05')
    reversal = cash_entry(
        entry_id='rev-105',
        business_no='b-rev',
        amount=Decimal('1.05'),
        amount_text='1.0500',
        reversal_of='old-105',
    )
    result = Reconciler(make_rulebook()).reconcile([original, reversal]).results[1]
    assert result.disposition is Disposition.READY
    assert result.rule_version == 'old'
    assert result.pricing_rule == 'USD-OLD'
    assert result.referenced_entry_id == 'old-105'
    assert result.warehouse is Warehouse.CASH


def test_reversal_with_missing_original_is_held() -> None:
    reversal = cash_entry(entry_id='rev-x', reversal_of='gone')
    result = Reconciler(make_rulebook()).reconcile([reversal]).results[0]
    assert result.disposition is Disposition.HOLD_NO_RULE
    assert 'absent from the supplied accounts' in result.detail


def test_reversal_instrument_mismatch_requires_correction() -> None:
    original = cash_entry(entry_id='old-1')
    reversal = VoucherEntry(
        entry_id='rev-1',
        business_no='b-rev',
        instrument='XAU',
        amount='1.05',
        rule_version='old',
        pricing_rule='USD-OLD',
        reversal_of='old-1',
    )
    result = Reconciler(make_rulebook()).reconcile([original, reversal]).results[1]
    assert result.disposition is Disposition.CORRECT_SOURCE
    assert 'instrument' in result.detail


def test_reversal_rule_version_mismatch_requires_correction() -> None:
    original = cash_entry(entry_id='old-1')
    reversal = cash_entry(
        entry_id='rev-1', rule_version='new', pricing_rule='USD-NEW', reversal_of='old-1'
    )
    result = Reconciler(make_rulebook()).reconcile([original, reversal]).results[1]
    assert result.disposition is Disposition.CORRECT_SOURCE
    assert 'rule version' in result.detail


def test_reversal_pricing_rule_mismatch_requires_correction() -> None:
    original = cash_entry(entry_id='old-1')
    reversal = cash_entry(
        entry_id='rev-1', rule_version='old', pricing_rule='USD-NEW', reversal_of='old-1'
    )
    result = Reconciler(make_rulebook()).reconcile([original, reversal]).results[1]
    assert result.disposition is Disposition.CORRECT_SOURCE
    assert 'rule version' in result.detail


def test_reversal_held_when_original_version_has_no_supplied_rule() -> None:
    original = cash_entry(entry_id='old-1', rule_version='future', pricing_rule='USD-FUTURE')
    reversal = cash_entry(
        entry_id='rev-1', rule_version='future', pricing_rule='USD-FUTURE', reversal_of='old-1'
    )
    result = Reconciler(Rulebook(rules=())).reconcile([original, reversal]).results[1]
    assert result.disposition is Disposition.HOLD_NO_RULE


def test_reversal_with_rule_id_unknown_to_rulebook_requires_correction() -> None:
    rulebook = Rulebook(
        rules=(PricingRule(rule_id='USD-OTHER', instrument='USD', version='old',
                           min_unit=Decimal('0.05')),)
    )
    original = cash_entry(entry_id='old-1')
    reversal = cash_entry(entry_id='rev-1', reversal_of='old-1')
    result = Reconciler(rulebook).reconcile([original, reversal]).results[1]
    assert result.disposition is Disposition.CORRECT_SOURCE
    assert 'absent from the rulebook' in result.detail


def test_reversal_amount_mismatch_requires_correction() -> None:
    original = cash_entry(entry_id='old-1', amount='1.05')
    reversal = cash_entry(entry_id='rev-1', amount='1.10', reversal_of='old-1')
    result = Reconciler(make_rulebook()).reconcile([original, reversal]).results[1]
    assert result.disposition is Disposition.CORRECT_SOURCE
    assert 'amount' in result.detail


def test_reversal_misaligned_with_original_version_requires_correction() -> None:
    rulebook = Rulebook(
        rules=(PricingRule(rule_id='USD-OLD', instrument='USD', version='old',
                           min_unit=Decimal('0.05')),)
    )
    original = cash_entry(entry_id='old-1', amount='3.02')
    reversal = cash_entry(entry_id='rev-1', amount='3.02', reversal_of='old-1')
    result = Reconciler(rulebook).reconcile([original, reversal]).results[1]
    assert result.disposition is Disposition.CORRECT_SOURCE
    assert 'minimum unit' in result.detail


def test_same_business_number_keeps_cash_and_voucher_amounts_in_separate_groups() -> None:
    cash = cash_entry(entry_id='usd-1', business_no='shared', amount='10.50')
    metal = VoucherEntry(
        entry_id='xau-1',
        business_no='shared',
        instrument='XAU',
        amount='2',
        rule_version='metal-v1',
        pricing_rule='XAU-V1',
    )
    report = Reconciler(make_rulebook()).reconcile([cash, metal])
    assert len(report.summaries) == 2
    warehouses = {summary.warehouse for summary in report.summaries}
    assert warehouses == {Warehouse.CASH, Warehouse.VOUCHER}
    for summary in report.summaries:
        assert summary.business_no == 'shared'
        assert summary.entry_count == 1


def test_equivalent_spellings_share_a_group_and_keep_both_texts() -> None:
    first = cash_entry(entry_id='e-10.50', business_no='b-x', amount='10.50')
    second = cash_entry(entry_id='e-10.5', business_no='b-x', amount='10.5')
    assert first.amount == second.amount
    report = Reconciler(make_rulebook()).reconcile([first, second])
    (summary,) = report.summaries
    assert isinstance(summary, GroupSummary)
    assert summary.total == Decimal('21.00')
    assert summary.amount_texts == ('10.50', '10.5')


def test_held_entries_are_excluded_from_summaries() -> None:
    held = cash_entry(entry_id='held', business_no='b-h', rule_version='future',
                      pricing_rule='USD-FUTURE')
    ready = cash_entry(entry_id='ready', business_no='b-r')
    report = Reconciler(make_rulebook()).reconcile([held, ready])
    assert [summary.business_no for summary in report.summaries] == ['b-r']


def test_groups_split_on_business_number_and_instrument() -> None:
    entries = [
        cash_entry(entry_id='a1', business_no='b-a', amount='1.00', rule_version='new',
                   pricing_rule='USD-NEW'),
        cash_entry(entry_id='a2', business_no='b-a', amount='2.00', rule_version='new',
                   pricing_rule='USD-NEW'),
        cash_entry(entry_id='c1', business_no='b-c', amount='1.00', rule_version='new',
                   pricing_rule='USD-NEW'),
    ]
    report = Reconciler(make_rulebook()).reconcile(entries)
    keys = {(summary.business_no, summary.instrument) for summary in report.summaries}
    assert keys == {('b-a', 'USD'), ('b-c', 'USD')}
    ba_summary = next(summary for summary in report.summaries if summary.business_no == 'b-a')
    assert ba_summary.total == Decimal('3.00')
    assert ba_summary.entry_count == 2


def test_amounts_survive_json_round_trip_with_exact_values_and_spelling() -> None:
    entry = cash_entry(amount='10.50')
    restored = CashEntry.model_validate_json(entry.model_dump_json())
    assert restored.amount == Decimal('10.50')
    assert restored.amount_text == '10.50'

    report = Reconciler(make_rulebook()).reconcile(
        [cash_entry(entry_id='e-10.50', business_no='b-x', amount='10.50'),
         cash_entry(entry_id='e-10.5', business_no='b-x', amount='10.5')]
    )
    restored_report = report.model_dump_json()
    assert '"amount":"10.50"' in restored_report
    assert '"amount_text":"10.50"' in restored_report
    assert '"amount_text":"10.5"' in restored_report
    assert '"total":"21.00"' in restored_report


def test_full_handover_story() -> None:
    rulebook = make_rulebook()
    reconciler = Reconciler(rulebook)

    old_bill = cash_entry(entry_id='old-302', business_no='biz-1', amount='3.02')
    new_bill = cash_entry(
        entry_id='new-302', business_no='biz-2', amount='3.02',
        rule_version='new', pricing_rule='USD-NEW',
    )
    original = cash_entry(entry_id='old-105', business_no='biz-3', amount='1.05')
    reversal = cash_entry(
        entry_id='rev-105', business_no='biz-3', amount='1.05',
        amount_text='1.0500', reversal_of='old-105',
    )
    metal = VoucherEntry(
        entry_id='xau-1', business_no='biz-4', instrument='XAU', amount='2',
        rule_version='metal-v1', pricing_rule='XAU-V1',
    )

    report = reconciler.reconcile([old_bill, new_bill, original, reversal, metal])
    by_id = {result.entry_id: result for result in report.results}

    assert by_id['old-302'].disposition is Disposition.CORRECT_SOURCE
    assert by_id['new-302'].disposition is Disposition.READY
    assert by_id['old-105'].disposition is Disposition.READY
    assert by_id['rev-105'].disposition is Disposition.READY
    assert by_id['rev-105'].rule_version == 'old'
    assert by_id['rev-105'].referenced_entry_id == 'old-105'
    assert by_id['xau-1'].disposition is Disposition.READY
    assert by_id['xau-1'].warehouse is Warehouse.VOUCHER

    with pytest.raises(ValidationError):
        cash_entry(entry_id='xau-cash', instrument='XAU')

    summary_keys = {(summary.business_no, summary.instrument, summary.warehouse)
                    for summary in report.summaries}
    assert ('biz-4', 'XAU', Warehouse.VOUCHER) in summary_keys
    assert all(key[0] != 'biz-4' or key[2] is not Warehouse.CASH for key in summary_keys)
