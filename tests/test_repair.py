"""Tests for the repair-transcription correction ledger (formencode.repair).

These tests only compare in-process Python data and the real errors
raised by the schema; no form is ever submitted over the wire.
"""

import pytest

from formencode.api import Invalid
from formencode.repair import (
    CellChange,
    CorrectionConflict,
    CorrectionTicket,
    DeleteRow,
    PaddedForEach,
    RepairFormSchema,
    RepairLedger,
    RepairRowSchema,
    RejectedRound,
    SuccessVoucher,
    UniqueControlIds,
    WithdrawCell,
)
from formencode.variabledecode import variable_decode


def original_flat():
    # The approved original sheet: physical controls 2 and 7, both
    # cells present and non-empty, posted as plain strings.
    return {
        'item-2.qty': '4',
        'item-2.confirm': '4',
        'item-7.qty': '8',
        'item-7.confirm': '8',
        'item--repetitions': '2',
    }


@pytest.fixture()
def ledger():
    book = RepairLedger()
    book.sign_original(original_flat())
    return book


class TestOriginalSheet:

    def test_original_converts_to_two_int_rows(self, ledger):
        current = ledger.current
        assert current.table == (
            {'qty': 4, 'confirm': 4},
            {'qty': 8, 'confirm': 8},
        )
        assert all(
            isinstance(row[name], int)
            for row in current.table
            for name in ('qty', 'confirm'))

    def test_row_schema_keeps_default_fields_match(self):
        # FieldsMatch stays in chained_validators with its default
        # validate_partial_form behaviour.
        names = [type(v).__name__ for v in RepairRowSchema.chained_validators]
        assert names == ['FieldsMatch']

    def test_original_locations_use_physical_control_names(self, ledger):
        voucher = ledger.current
        assert voucher.locations[2] == ['item-2.confirm', 'item-2.qty']
        assert voucher.locations[7] == ['item-7.confirm', 'item-7.qty']
        assert ledger.locate(7) == ['item-7.confirm', 'item-7.qty']

    def test_physical_order_tracks_flattened_positions(self, ledger):
        assert ledger.physical_order() == [(0, 2), (1, 7)]

    def test_prior_versions_remain_available(self, ledger):
        assert [v.version_id for v in ledger.versions] == [0]
        assert ledger.versions[0].flat == ledger.current.flat

    def test_locate_follows_control_after_compression(self, ledger):
        ledger.submit_round([
            CorrectionTicket('T1', 'alice', 0, (
                DeleteRow(2),
                CellChange(7, 'qty', '9'),
                CellChange(7, 'confirm', '9'),
            )),
        ])
        # Control 7 now sits at flattened position 0; locate still
        # resolves it through the physical control stamp.
        assert ledger.locate(7, version_id=1) == [
            'item-0.confirm', 'item-0.qty']
        with pytest.raises(LookupError):
            ledger.locate(2, version_id=1)


class TestFirstCorrectionRound:

    def test_delete_row_and_change_other_row_in_one_round(self, ledger):
        result = ledger.submit_round([
            CorrectionTicket('T1', 'alice', 0, (
                DeleteRow(2),
                CellChange(7, 'qty', '9'),
                CellChange(7, 'confirm', '9'),
            )),
        ])

        assert isinstance(result, SuccessVoucher)
        assert result.version_id == 1
        # Only the real control 7 survives, as table row 0.
        assert result.table == ({'qty': 9, 'confirm': 9},)
        assert result.locations == {
            7: ['item-0.confirm', 'item-0.qty']}
        # The compressed flat sheet still stamps the row as control 7.
        assert result.flat['item-0._control'] == 7
        assert ledger.physical_order(1) == [(0, 7)]
        assert not any(key.startswith('item-2.') for key in result.flat)

    def test_signed_version_advances_only_on_success(self, ledger):
        ledger.submit_round([
            CorrectionTicket('T1', 'alice', 0, (
                DeleteRow(2),
                CellChange(7, 'qty', '9'),
                CellChange(7, 'confirm', '9'),
            )),
        ])
        assert ledger.current.version_id == 1
        # Version 0 is still fully queryable.
        assert ledger.physical_order(0) == [(0, 2), (1, 7)]


class TestZeroPaddedRejection:

    def test_original_fields_match_rejects_09_even_after_int_conversion(
            self, ledger):
        # First get to the one-row sheet from the task.
        ledger.submit_round([
            CorrectionTicket('T1', 'alice', 0, (
                DeleteRow(2),
                CellChange(7, 'qty', '9'),
                CellChange(7, 'confirm', '9'),
            )),
        ])

        rejected = ledger.submit_round([
            CorrectionTicket('T2', 'bob', 1, (
                CellChange(7, 'confirm', '09'),
            )),
        ])

        assert isinstance(rejected, RejectedRound)
        # The flattened error points at the flattened row 0 confirm cell...
        assert rejected.encoded_errors == {
            'item-0.confirm': 'Fields do not match'}
        # ...which maps back to the real physical control 7.
        assert rejected.errors_by_control == {
            7: {'confirm': 'Fields do not match'}}

    def test_rejected_round_leaves_signed_version_untouched(self, ledger):
        ledger.submit_round([
            CorrectionTicket('T1', 'alice', 0, (
                DeleteRow(2),
                CellChange(7, 'qty', '9'),
                CellChange(7, 'confirm', '9'),
            )),
        ])
        before = ledger.current
        rejected = ledger.submit_round([
            CorrectionTicket('T2', 'bob', 1, (
                CellChange(7, 'confirm', '09'),
            )),
        ])

        assert rejected.retained_version == 1
        assert ledger.current.version_id == 1
        assert ledger.current.flat == before.flat
        assert ledger.current.table == before.table
        assert len(ledger.versions) == 2

    def test_both_raw_strings_convert_to_same_int_but_still_differ(self):
        # Proves the rejection is the raw FieldsMatch check, not Int.
        from formencode import validators
        assert validators.Int().to_python('9') == 9
        assert validators.Int().to_python('09') == 9
        with pytest.raises(Invalid):
            RepairRowSchema().to_python({'qty': '9', 'confirm': '09'})


class TestMissingVersusEmpty:

    def _candidate(self, ledger, operation):
        ticket = CorrectionTicket('P', 'pat', 0, (operation,))
        # Reuse the ledger merge internals to inspect the raw candidate.
        return ledger._merge(ledger.current, [ticket])

    def test_withdraw_removes_the_key_entirely(self, ledger):
        candidate = self._candidate(ledger, WithdrawCell(7, 'confirm'))
        assert 'item-7.confirm' not in candidate
        decoded = variable_decode(candidate)['item'][1]
        assert 'confirm' not in decoded

    def test_empty_string_keeps_the_key_with_blank_value(self, ledger):
        candidate = self._candidate(
            ledger, CellChange(7, 'confirm', ''))
        assert candidate['item-7.confirm'] == ''
        decoded = variable_decode(candidate)['item'][1]
        assert decoded['confirm'] == ''

    def test_schema_hooks_distinguish_missing_and_empty(self):
        from formencode import Schema, validators

        class ProbeRow(Schema):
            qty = validators.Int(if_missing='MISSING', if_empty='EMPTY')
            confirm = validators.Int(
                if_missing='MISSING', if_empty='EMPTY')
            allow_extra_fields = True

        assert ProbeRow().to_python({'qty': '8'})['confirm'] == 'MISSING'
        assert (ProbeRow().to_python(
            {'qty': '8', 'confirm': ''})['confirm']) == 'EMPTY'

    def test_strict_row_rejects_partial_withdraw_and_blank_alike(self, ledger):
        for operation in (
                WithdrawCell(7, 'confirm'),
                CellChange(7, 'confirm', '')):
            result = ledger.submit_round([
                CorrectionTicket('P', 'pat', 0, (operation,))])
            assert isinstance(result, RejectedRound)
            assert result.errors_by_control == {
                7: {'confirm': 'Fields do not match'}}
            assert ledger.current.version_id == 0


class TestRepetitionsPadding:

    def test_trailing_pad_has_no_control_and_is_tolerated(self):
        book = RepairLedger()
        flat = dict(original_flat(), **{'item--repetitions': '5'})
        voucher = book.sign_original(flat)

        # variable_decode pads three empty entries...
        preview = book.flattened_preview()
        assert preview[:2] == [
            {'qty': '4', 'confirm': '4', '_control': 2},
            {'qty': '8', 'confirm': '8', '_control': 7},
        ]
        assert preview[2:] == ['', '', '']
        # ...but they carry no control id and never reach the table.
        assert book.physical_order() == [(0, 2), (1, 7)]
        assert voucher.table == (
            {'qty': 4, 'confirm': 4},
            {'qty': 8, 'confirm': 8},
        )

    def test_padded_foreach_drops_blank_entries(self):
        foreach = PaddedForEach(RepairRowSchema())
        result = foreach.to_python([
            {'qty': '8', 'confirm': '8'}, '', '', None])
        assert result == [{'qty': 8, 'confirm': 8}]


class TestMultiPersonRounds:

    def test_delete_and_other_row_edit_merge_without_index_confusion(
            self, ledger):
        result = ledger.submit_round([
            CorrectionTicket('A', 'ann', 0, (DeleteRow(2),)),
            CorrectionTicket('B', 'ben', 0, (
                CellChange(7, 'qty', '5'),
                CellChange(7, 'confirm', '5'),
            )),
        ])

        assert isinstance(result, SuccessVoucher)
        # The edit addressed physical control 7, which compresses to
        # flattened row 0 only after control 2 is removed.
        assert result.table == ({'qty': 5, 'confirm': 5},)
        assert result.flat['item-0._control'] == 7

    def test_compatible_edits_on_different_controls_merge(self, ledger):
        result = ledger.submit_round([
            CorrectionTicket('A', 'ann', 0, (
                CellChange(2, 'qty', '1'),
                CellChange(2, 'confirm', '1'),
            )),
            CorrectionTicket('C', 'cy', 0, (
                CellChange(7, 'qty', '9'),
                CellChange(7, 'confirm', '9'),
            )),
        ])

        assert isinstance(result, SuccessVoucher)
        assert result.table == (
            {'qty': 1, 'confirm': 1},
            {'qty': 9, 'confirm': 9},
        )
        # An edit-only round keeps the approved physical names; no
        # list compression takes place.
        assert result.locations[2] == ['item-2.confirm', 'item-2.qty']
        assert result.locations[7] == ['item-7.confirm', 'item-7.qty']
        assert ledger.physical_order(1) == [(0, 2), (1, 7)]

    def test_delete_and_same_control_edit_reject_whole_round(self, ledger):
        result = ledger.submit_round([
            CorrectionTicket('A', 'ann', 0, (DeleteRow(2),)),
            CorrectionTicket('C', 'cy', 0, (
                CellChange(2, 'qty', '6'),
                CellChange(2, 'confirm', '6'),
            )),
        ])

        assert isinstance(result, RejectedRound)
        assert result.reason == 'correction conflict'
        assert len(result.conflicts) == 1
        assert 'control 2' in result.conflicts[0]
        # Nothing was applied.
        assert ledger.current.version_id == 0
        assert ledger.current.table == (
            {'qty': 4, 'confirm': 4},
            {'qty': 8, 'confirm': 8},
        )

    def test_same_control_different_values_reject_whole_round(self, ledger):
        result = ledger.submit_round([
            CorrectionTicket('A', 'ann', 0, (
                CellChange(7, 'qty', '5'),
                CellChange(7, 'confirm', '5'),
            )),
            CorrectionTicket('C', 'cy', 0, (
                CellChange(7, 'qty', '6'),
                CellChange(7, 'confirm', '6'),
            )),
        ])

        assert isinstance(result, RejectedRound)
        assert result.conflicts
        assert ledger.current.version_id == 0

    def test_identical_concurrent_writes_are_compatible(self, ledger):
        result = ledger.submit_round([
            CorrectionTicket('A', 'ann', 0, (
                CellChange(7, 'qty', '5'),
                CellChange(7, 'confirm', '5'),
            )),
            CorrectionTicket('C', 'cy', 0, (
                CellChange(7, 'qty', '5'),
                CellChange(7, 'confirm', '5'),
            )),
        ])
        assert isinstance(result, SuccessVoucher)
        assert result.table[1] == {'qty': 5, 'confirm': 5}

    def test_stale_ticket_is_rejected_and_round_retained(self, ledger):
        ledger.submit_round([
            CorrectionTicket('A', 'ann', 0, (
                CellChange(7, 'qty', '5'),
                CellChange(7, 'confirm', '5'),
            )),
        ])
        result = ledger.submit_round([
            CorrectionTicket('X', 'xo', 0, (DeleteRow(2),)),
        ])

        assert isinstance(result, RejectedRound)
        assert result.reason == 'stale base version'
        assert result.retained_version == 1

    def test_explicit_later_round_replays_on_signed_draft(self, ledger):
        first = ledger.submit_round([
            CorrectionTicket('A', 'ann', 0, (
                CellChange(7, 'qty', '5'),
                CellChange(7, 'confirm', '5'),
            )),
        ])
        assert first.version_id == 1

        second = ledger.submit_round([
            CorrectionTicket('X', 'xo', 1, (DeleteRow(2),)),
        ])
        assert isinstance(second, SuccessVoucher)
        assert second.version_id == 2
        # The prior successful draft (control 7 = 5) is preserved.
        assert second.table == ({'qty': 5, 'confirm': 5},)
        assert second.flat['item-0._control'] == 7


class TestWholeFormPreRule:

    def test_duplicate_control_id_rejected(self, ledger):
        bad = dict(ledger.current.flat)
        bad['item-7._control'] = 2  # force a duplicate of control 2
        with pytest.raises(Invalid) as excinfo:
            ledger.validate(bad)
        assert 'Duplicated physical control id: 2' in str(excinfo.value)

    def test_pre_rule_runs_once_on_merged_candidate_only(self, ledger):
        from formencode.validators import FormValidator

        class Counting(FormValidator):
            calls = 0

            def _convert_to_python(self, value_dict, state):
                Counting.calls += 1
                return value_dict

        schema = RepairFormSchema()
        schema.pre_validators = list(schema.pre_validators) + [Counting()]
        book = RepairLedger(schema=schema)
        book.sign_original(original_flat())
        Counting.calls = 0

        result = book.submit_round([
            CorrectionTicket('A', 'ann', 0, (
                CellChange(2, 'qty', '1'),
                CellChange(2, 'confirm', '1'),
            )),
            CorrectionTicket('B', 'ben', 0, (
                CellChange(7, 'qty', '9'),
                CellChange(7, 'confirm', '9'),
            )),
        ])

        assert isinstance(result, SuccessVoucher)
        # No per-ticket intermediate validation: one merged candidate,
        # one pre-rule pass.
        assert Counting.calls == 1

    def test_conflict_round_never_reaches_schema(self, ledger):
        from formencode.validators import FormValidator

        class Counting(FormValidator):
            calls = 0

            def _convert_to_python(self, value_dict, state):
                Counting.calls += 1
                return value_dict

        schema = RepairFormSchema()
        schema.pre_validators = list(schema.pre_validators) + [Counting()]
        book = RepairLedger(schema=schema)
        book.sign_original(original_flat())
        Counting.calls = 0

        result = book.submit_round([
            CorrectionTicket('A', 'ann', 0, (DeleteRow(2),)),
            CorrectionTicket('C', 'cy', 0, (
                CellChange(2, 'qty', '6'),
                CellChange(2, 'confirm', '6'),
            )),
        ])

        assert isinstance(result, RejectedRound)
        assert Counting.calls == 0

    def test_unique_control_ids_is_a_pre_validator(self):
        names = [type(v).__name__ for v in
                 RepairFormSchema.pre_validators]
        assert names == ['UniqueControlIds']
        assert UniqueControlIds.validate_partial_form is False


class TestVoucherAndErrors:

    def test_voucher_carries_new_table_locations_and_flat_sheet(self, ledger):
        voucher = ledger.submit_round([
            CorrectionTicket('T1', 'alice', 0, (
                DeleteRow(2),
                CellChange(7, 'qty', '9'),
                CellChange(7, 'confirm', '9'),
            )),
        ])
        assert isinstance(voucher, SuccessVoucher)
        assert voucher.version_id == 1
        assert voucher.table == ({'qty': 9, 'confirm': 9},)
        assert voucher.locations == {
            7: ['item-0.confirm', 'item-0.qty']}
        assert voucher.flat['item--repetitions'] == '1'

    def test_unknown_control_and_locate_failures(self, ledger):
        result = ledger.submit_round([
            CorrectionTicket('G', 'gus', 0, (DeleteRow(99),)),
        ])
        assert isinstance(result, RejectedRound)
        assert 'unknown control 99' in result.conflicts[0]

        with pytest.raises(LookupError):
            ledger.locate(99)
        with pytest.raises(LookupError):
            ledger.locate(2, version_id=99)

    def test_empty_round_and_empty_ticket_rejected(self, ledger):
        with pytest.raises(ValueError):
            ledger.submit_round([])
        with pytest.raises(ValueError):
            CorrectionTicket('empty', 'nobody', 0, ())

    def test_conflict_exception_type(self):
        with pytest.raises(CorrectionConflict):
            raise CorrectionConflict(['boom'])
