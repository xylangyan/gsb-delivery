# test_backfill.py - tests for reconciliation-only MOD 97, 10 backfill

"""Tests for :mod:`stdnum.backfill`.

These tests encode the synthetic batch from the task specification:

* ``?0000?0000000?98`` (three ``?``) and ``?10138`` (one ``?``) share one
  slot with domain ``{1, 7}``; the long row accepts both values while the
  short row only accepts ``7``, so the whole batch deterministically fills
  ``7`` everywhere.
* Adding ``?10193`` (which only accepts ``1``) makes the shared slot
  unsatisfiable; the minimal conflicting original rows are ``?10138`` and
  ``?10193``.
"""

import io
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from stdnum import backfill
from stdnum.backfill import (
    BackfillSpecError,
    BackfillVerificationError,
    RecordSpec,
    SlotSpec,
    reconcile,
    reconcile_batch,
    stream_checksum,
)
from stdnum.iso7064 import mod_97_10

ROOT = Path(__file__).resolve().parents[1]

LONG_TEMPLATE = '?0000?0000000?98'
SHORT_38 = '?10138'
SHORT_93 = '?10193'
DOMAIN_17 = {'?': ['1', '7']}


def test_task_batch_one_all_question_marks_fill_with_seven():
    """The two-row batch resolves the shared slot uniquely to 7."""
    receipt = reconcile([LONG_TEMPLATE, SHORT_38], DOMAIN_17)

    assert receipt.ok is True
    assert receipt.unique is True
    slot = receipt.slots['?']
    assert slot.allowed == ['1', '7']
    assert slot.occurrences == 4
    assert slot.feasible == ['7']
    assert slot.determined is True
    assert slot.value == '7'

    assert receipt.solution is not None
    assert [row.filled for row in receipt.solution.rows] == [
        '7000070000000798',
        '710138',
    ]
    for row in receipt.solution.rows:
        # The untouched trailing check digits are preserved and the library
        # re-read accepts the complete sheet.
        assert row.template[-2:] == row.check_digits
        assert row.check_digits == row.calc_check_digits
        assert row.remainder == 1
        assert row.valid is True
        assert row.check_digits_match is True
        assert mod_97_10.validate(row.filled) == row.filled


def test_each_short_row_individually_needs_a_different_value():
    """The two short rows are each solvable but demand opposite chars."""
    long_only = reconcile([LONG_TEMPLATE], DOMAIN_17)
    short_38 = reconcile([SHORT_38], DOMAIN_17)
    short_93 = reconcile([SHORT_93], DOMAIN_17)

    assert long_only.slots['?'].feasible == ['1', '7']
    assert short_38.slots['?'].feasible == ['7']
    assert short_93.slots['?'].feasible == ['1']

    # Ambiguous batches hand out at least two complete, directly verifiable
    # example sheets, one per surviving value.
    assert len(long_only.examples) >= 2
    assert [sheet.assignment['?'] for sheet in long_only.examples] == ['1', '7']
    assert [row.filled for row in long_only.examples[0].rows] == [
        '1000010000000198']
    assert [row.filled for row in long_only.examples[1].rows] == [
        '7000070000000798']
    for sheet in long_only.examples:
        assert sheet.verified is True
        for row in sheet.rows:
            assert mod_97_10.is_valid(row.filled) is True


def test_three_row_batch_points_at_the_true_conflicting_rows():
    """Adding ?10193 creates a conflict whose minimal core is the two shorts."""
    receipt = reconcile(
        [LONG_TEMPLATE, SHORT_38, SHORT_93], DOMAIN_17)

    assert receipt.ok is False
    assert receipt.unique is False
    assert receipt.examples == []
    assert receipt.slots['?'].feasible == []
    assert len(receipt.conflicts) == 1

    conflict = receipt.conflicts[0]
    assert [row.template for row in conflict.core] == [SHORT_38, SHORT_93]
    assert [row.index for row in conflict.core] == [1, 2]
    assert LONG_TEMPLATE not in [row.template for row in conflict.core]

    assert len(conflict.clashes) == 1
    clash = conflict.clashes[0]
    assert clash.slot == '?'
    assert [(entry.row.template, entry.values) for entry in clash.entries] == [
        (SHORT_38, ['7']),
        (SHORT_93, ['1']),
    ]

    text = receipt.format_text()
    assert SHORT_38 in text
    assert SHORT_93 in text
    assert '只接受 7' in text
    assert '只接受 1' in text
    assert '最小冲突核心' in text

    # The receipt is JSON-safe and carries the same diagnosis.
    data = json.loads(receipt.to_json())
    assert data['ok'] is False
    core_templates = [
        row['template']
        for conflict_data in data['conflicts']
        for row in conflict_data['core']
    ]
    assert core_templates == [SHORT_38, SHORT_93]


def test_engine_remainder_matches_library_for_every_candidate():
    """The streaming fold is exactly the library's MOD 97-10 checksum."""
    templates = [
        LONG_TEMPLATE, SHORT_38, SHORT_93, '?B1281', '?0000?A000?98',
    ]
    domains = {'?': ['0', '1', '7', 'A', 'B', 'Z']}
    declared = backfill._coerce_slots(domains)
    for template in templates:
        compiled = backfill._compile_record(
            RecordSpec(template=template), 0, declared, '?')
        for character in domains['?']:
            assignment = {'?': character}
            assert backfill._fold_record(compiled, assignment) == (
                mod_97_10.checksum(template.replace('?', character)))
    # The public streaming helper agrees on plain mixed alphanumeric strings.
    for number in ['1000010000000198', 'AB1281', '710138', 'A0000B0000000C15']:
        assert stream_checksum(number) == mod_97_10.checksum(number)


def test_letter_slot_expands_per_character_like_the_library():
    """A letter candidate expands via int(ch, 36) rather than whole-string base36."""
    assert mod_97_10._to_base10('A') == '10'
    assert backfill.char_transition('A') == (pow(10, 2, 97), 10)
    assert backfill.char_transition('Z') == (pow(10, 2, 97), 35)
    assert backfill.char_transition('0') == (10, 0)

    # AB1281 is a genuine library-valid label; damage its leading A.
    assert mod_97_10.is_valid('AB1281')
    receipt = reconcile(['?B1281'], {'?': ['A', '0', 'B']})
    assert receipt.ok is True
    assert receipt.slots['?'].feasible == ['A']
    assert receipt.solution.rows[0].filled == 'AB1281'
    assert mod_97_10.validate('AB1281') == 'AB1281'


def test_named_marker_slots_support_letters_and_repeated_shape():
    """Distinct {slot} markers each keep their own finite domain."""
    receipt = reconcile(
        ['{a}0000{b}0000000{c}15'],
        {'a': ['A', '1'], 'b': ['B', '2'], 'c': ['C', '3']},
    )
    assert receipt.ok is True
    assert receipt.unique is True
    assert {name: slot.feasible for name, slot in receipt.slots.items()} == {
        'a': ['A'], 'b': ['B'], 'c': ['C']}
    assert receipt.solution.rows[0].filled == 'A0000B0000000C15'
    assert mod_97_10.is_valid('A0000B0000000C15')


def test_bare_question_markers_can_be_bound_to_distinct_slots():
    """RecordSpec.bindings disambiguates several bare ? positions."""
    template = '?23?5678901244'  # original valid number 12345678901244
    assert mod_97_10.is_valid('12345678901244')
    spec = RecordSpec(template=template, bindings={0: 'x', 3: 'y'})
    receipt = reconcile([spec], {'x': ['1', '9'], 'y': ['4', '8']})
    assert receipt.unique is True
    assert receipt.slots['x'].feasible == ['1']
    assert receipt.slots['y'].feasible == ['4']
    assert receipt.solution.rows[0].filled == '12345678901244'


def test_shared_slot_must_agree_across_records_brute_force_oracle():
    """The receipt's feasible sets equal an independent global brute force."""
    templates = [LONG_TEMPLATE, SHORT_38, '?B1281']
    domain = ['1', '7', 'A', '0']

    receipt = reconcile(templates, {'?': domain})

    expected = set()
    for character in domain:
        filled_rows = [template.replace('?', character) for template in templates]
        if all(mod_97_10.is_valid(row) for row in filled_rows):
            expected.add(character)
    assert set(receipt.slots['?'].feasible) == expected

    # Adding the mutually exclusive 38/93 pair leaves the batch unsatisfiable;
    # the reported core must itself be an unsat, inclusion-minimal set of
    # original rows (the canonical three-row batch is asserted exactly in
    # test_three_row_batch_points_at_the_true_conflicting_rows).
    conflicting = reconcile(
        templates + [SHORT_93], {'?': domain})
    assert conflicting.ok is False
    core_templates = [row.template for row in conflicting.conflicts[0].core]
    assert len(core_templates) >= 2

    def core_is_satisfiable(subset):
        receipt_subset = reconcile(subset, {'?': domain})
        return receipt_subset.ok

    assert core_is_satisfiable(core_templates) is False
    for removed in core_templates:
        remaining = [row for row in core_templates if row != removed]
        assert core_is_satisfiable(remaining) is True


def test_long_segment_is_filtered_by_remainder_states_not_saved_strings():
    """A >4300-digit segment solves fast via streaming remainder folding."""
    length = 6000  # expanded length exceeds Python's int-string digit cap
    positions = (0, 1234, 3000, length - 1)
    chars = ['0'] * length
    for position in positions:
        chars[position] = 'S'
    payload = ''.join(chars).replace('S', '5')
    with backfill._relax_int_digit_limit():
        check_digits = mod_97_10.calc_check_digits(payload)
    template = ''.join('?' if char == 'S' else char for char in chars) + check_digits

    started = time.perf_counter()
    receipt = reconcile([template], {'?': ['5', '0', '7']})
    elapsed = time.perf_counter() - started

    assert receipt.ok is True
    assert receipt.slots['?'].feasible == ['5']
    filled = receipt.solution.rows[0].filled
    assert filled == payload + check_digits
    assert len(filled) > 4300
    assert stream_checksum(filled) == 1
    assert elapsed < 5.0
    # The unchanged library functions still perform the independent re-read,
    # with the digit cap relaxed only around those calls.
    with backfill._relax_int_digit_limit():
        assert mod_97_10.validate(filled) == filled


def test_int_digit_limit_context_restores_previous_value():
    if not hasattr(sys, 'get_int_max_str_digits'):
        pytest.skip('Python without the int string digit limit')
    previous = sys.get_int_max_str_digits()
    with backfill._relax_int_digit_limit():
        assert sys.get_int_max_str_digits() == 0
    assert sys.get_int_max_str_digits() == previous


def test_slot_spec_and_function_aliases():
    slot = SlotSpec('?', '17')
    assert slot.allowed == ('1', '7')
    receipt = backfill.backfill([SHORT_38], slot)
    assert receipt.slots['?'].feasible == ['7']
    assert backfill.backfill_batch is reconcile_batch

    # A bare character list denotes the default ? slot too.
    receipt_list = reconcile([SHORT_38], ['1', '7'])
    assert receipt_list.slot('?').value == '7'


def test_reconcile_batch_accepts_json_safe_mapping():
    receipt = reconcile_batch({
        'records': [LONG_TEMPLATE, SHORT_38],
        'slots': {'?': ['1', '7']},
        'max_examples': 2,
    })
    assert receipt.unique is True
    assert receipt.solution.rows[1].filled == '710138'
    serialized = json.loads(receipt.to_json())
    assert serialized['slots']['?']['feasible'] == ['7']
    assert serialized['record_count'] == 2

    with pytest.raises(BackfillSpecError):
        reconcile_batch({'slots': {'?': '17'}})


@pytest.mark.parametrize(
    'records,slots',
    [
        ([], {'?': '17'}),
        ([SHORT_38], None),
        ([SHORT_38], {'?': []}),
        ([SHORT_38], {'?': ['!']}),
        ([SHORT_38], {'a': '17', 'b': '17'}),
        (['{z}10138'], {'?': '17'}),
        ([{'unexpected': 'value'}], {'?': '17'}),
    ],
)
def test_invalid_batch_specifications_raise(records, slots):
    with pytest.raises(BackfillSpecError):
        reconcile(records, slots)


def test_empty_slot_name_and_bad_placeholder_are_rejected():
    with pytest.raises(BackfillSpecError):
        SlotSpec('', '17')
    with pytest.raises(BackfillSpecError):
        reconcile([SHORT_38], DOMAIN_17, placeholder='??')
    with pytest.raises(BackfillSpecError):
        RecordSpec(SHORT_38, bindings='not-a-mapping')  # type: ignore[arg-type]


def test_library_re_read_failure_becomes_verification_error(monkeypatch):
    def failing_validate(number):
        raise mod_97_10.InvalidChecksum()

    monkeypatch.setattr(mod_97_10, 'validate', failing_validate)
    with pytest.raises(BackfillVerificationError):
        reconcile([SHORT_38], DOMAIN_17)


def test_cli_demo_prints_both_task_scenarios(capsys):
    code = backfill.main(['--demo'])
    captured = capsys.readouterr()
    assert code == 0
    output = captured.out
    assert '7000070000000798' in output
    assert '710138' in output
    assert SHORT_38 in output and SHORT_93 in output
    assert '最小冲突核心' in output
    assert '真正冲突原行' in output


def test_cli_without_arguments_runs_the_demo(capsys):
    code = backfill.main([])
    captured = capsys.readouterr()
    assert code == 0
    assert '710138' in captured.out
    assert SHORT_93 in captured.out


def test_cli_positional_records_and_allow(capsys):
    code = backfill.main([SHORT_38, '--allow', '17'])
    captured = capsys.readouterr()
    assert code == 0
    assert '710138' in captured.out
    assert '确定性回填：7' in captured.out


def test_cli_json_conflict_uses_exit_code_three(capsys):
    code = backfill.main([
        LONG_TEMPLATE, SHORT_38, SHORT_93, '--slot', '?=17', '--json'])
    captured = capsys.readouterr()
    assert code == 3
    data = json.loads(captured.out)
    assert data['ok'] is False
    core = [
        row['template']
        for conflict in data['conflicts']
        for row in conflict['core']
    ]
    assert core == [SHORT_38, SHORT_93]


def test_cli_missing_domains_is_spec_error(capsys):
    code = backfill.main([SHORT_38])
    captured = capsys.readouterr()
    assert code == 1
    assert 'backfill:' in captured.err


def test_cli_reads_json_batch_from_stdin(capsys, monkeypatch):
    batch = json.dumps({
        'records': [LONG_TEMPLATE, SHORT_38],
        'slots': DOMAIN_17,
    })
    monkeypatch.setattr('sys.stdin', io.StringIO(batch))
    code = backfill.main(['--input', '-', '--json'])
    captured = capsys.readouterr()
    assert code == 0
    data = json.loads(captured.out)
    assert data['ok'] is True
    assert data['slots']['?']['feasible'] == ['7']


def test_scripts_backfill_wrapper_runs_as_subprocess():
    script = ROOT / 'scripts' / 'backfill.py'
    process = subprocess.run(
        [sys.executable, str(script), SHORT_38, '--allow', '17'],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        timeout=60,
    )
    assert process.returncode == 0, process.stderr
    assert '710138' in process.stdout


def test_root_backfill_shim_runs_as_subprocess():
    script = ROOT / 'backfill.py'
    process = subprocess.run(
        [sys.executable, str(script), SHORT_38, SHORT_93, '--slot', '?=17'],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        timeout=60,
    )
    assert process.returncode == 3, process.stdout + process.stderr
    assert SHORT_38 in process.stdout and SHORT_93 in process.stdout
