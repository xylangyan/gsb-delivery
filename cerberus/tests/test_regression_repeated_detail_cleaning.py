"""
Offline regression for cleaning rules applied to repeated detail rows.

Scenario
--------
A document carries a list of row mappings.  Every row has a textual ``amount``
that is cleaned by a *strip whitespace -> convert to integer -> mark unit*
processor chain.  The first sample row triggers a deterministic integer
conversion failure, while the second row converts with the very same chain.
Each row additionally carries an unknown field that passes through a *named*
(registered) coercion handler; the handler is checked both for an explicitly
allowed and a disallowed ``None`` value.

The processors are plain, deterministic test doubles.  They count every call
and record the actual order, input value and failure position so that the
three plausible regressions below can be told apart:

1. the failure path of row 0 leaks into row 1,
2. the processor chain resumes on the original field after an exception,
3. the saved error record of the first validation is overwritten by the
   result of the next ``validate()`` call on the same validator.

Running this group
------------------
::

    pytest -q cerberus/tests/test_regression_repeated_detail_cleaning.py

The complete suite is run with::

    pytest -q cerberus/tests

These tests use only the currently shipped production rules; no changes to
``cerberus.validator`` are required.
"""

from pytest import fixture

from cerberus import Validator, errors


@fixture(autouse=True)
def isolated_schema_cache():
    """Keep this module's schemas out of the global valid-schema ledger."""
    Validator.clear_caches()
    yield
    Validator.clear_caches()


class RecordingProcessors:
    """Pure, counting test processors shared by all cases in this module."""

    def __init__(self):
        self.calls = []
        self.failures = []

    def _record(self, processor, value):
        position = len(self.calls)
        self.calls.append((position, processor, value))
        return position

    def strip_amount(self, value):
        self._record('strip_amount', value)
        return value.strip()

    def to_integer(self, value):
        position = self._record('to_integer', value)
        try:
            return int(value)
        except (TypeError, ValueError) as exc:
            self.failures.append((position, 'to_integer', value, type(exc).__name__))
            raise

    def mark_unit(self, value):
        self._record('mark_unit', value)
        return value

    def registered_note(self, value):
        self._record('registered_note', value)
        if value is None:
            return None
        return value.strip().lower()


class RegisteredCoercionValidator(Validator):
    """Validator that dispatches the registered coercion by its rule name."""

    @property
    def processors(self):
        return self._config['processors']

    def _normalize_coerce_registered_note(self, value):
        return self.processors.registered_note(value)


def make_validator(recorder, nullable=True):
    row_rules = {
        'amount': {
            'coerce': [
                recorder.strip_amount,
                recorder.to_integer,
                recorder.mark_unit,
            ]
        }
    }
    schema = {
        'rows': {
            'type': 'list',
            'schema': {
                'type': 'dict',
                'schema': row_rules,
                'allow_unknown': {
                    'coerce': 'registered_note',
                    'nullable': nullable,
                },
            },
        }
    }
    return RegisteredCoercionValidator(schema, processors=recorder)


def flatten_errors(_errors):
    for error in _errors:
        yield error
        if error.child_errors:
            yield from flatten_errors(error.child_errors)


def failing_document():
    return {
        'rows': [
            {'amount': ' nope ', 'reference': None},
            {'amount': ' 23 ', 'reference': ' ABC '},
        ]
    }


def test_repeated_rows_record_call_order_inputs_and_failure():
    recorder = RecordingProcessors()
    validator = make_validator(recorder)

    assert validator(failing_document()) is False

    assert [name for _, name, _ in recorder.calls] == [
        'strip_amount',
        'to_integer',
        'registered_note',
        'strip_amount',
        'to_integer',
        'mark_unit',
        'registered_note',
    ]
    assert [value for _, _, value in recorder.calls] == [
        ' nope ',
        'nope',
        None,
        ' 23 ',
        '23',
        23,
        ' ABC ',
    ]
    assert recorder.failures == [(1, 'to_integer', 'nope', 'ValueError')]

    # The failing row keeps the stripped value; the succeeding row yields the
    # value it actually became after the whole chain ran.
    assert validator.document == {
        'rows': [
            {'amount': 'nope', 'reference': None},
            {'amount': 23, 'reference': 'abc'},
        ]
    }


def test_failure_path_does_not_leak_into_the_other_row():
    recorder = RecordingProcessors()
    validator = make_validator(recorder)

    assert validator(failing_document()) is False

    coercion_errors = [
        error for error in flatten_errors(validator._errors) if error.rule == 'coerce'
    ]
    assert len(coercion_errors) == 1
    error = coercion_errors[0]
    assert error.document_path == ('rows', 0, 'amount')
    assert error.schema_path == ('rows', 'schema', 'schema', 'amount', 'coerce')
    assert error.code == errors.COERCION_FAILED.code

    # No coercion error may be attributed to the row that converts fine.
    assert not any(
        error.document_path[:2] == ('rows', 1)
        for error in flatten_errors(validator._errors)
    )


def test_processor_chain_does_not_continue_after_exception():
    recorder = RecordingProcessors()
    validator = make_validator(recorder)

    assert validator(failing_document()) is False

    invoked = [(name, value) for _, name, value in recorder.calls]
    assert ('mark_unit', 'nope') not in invoked
    assert ('mark_unit', 23) in invoked
    assert [name for name, _ in invoked].count('mark_unit') == 1

    # The next row is still processed after the first row's exception.
    assert ('strip_amount', ' 23 ') in invoked
    assert recorder.calls[0][1] == 'strip_amount'
    assert recorder.failures[0][0] == 1


def test_registered_unknown_coercion_allows_explicit_none():
    recorder = RecordingProcessors()
    validator = make_validator(recorder, nullable=True)

    document = {'rows': [{'amount': ' 1 ', 'reference': None}]}
    assert validator(document) is True

    assert ('registered_note', None) in [
        (name, value) for _, name, value in recorder.calls
    ]
    assert validator.document == {'rows': [{'amount': 1, 'reference': None}]}
    assert list(flatten_errors(validator._errors)) == []


def test_registered_unknown_coercion_rejects_explicit_none():
    recorder = RecordingProcessors()
    validator = make_validator(recorder, nullable=False)

    document = {'rows': [{'amount': ' 1 ', 'reference': None}]}
    assert validator(document) is False

    assert ('registered_note', None) in [
        (name, value) for _, name, value in recorder.calls
    ]
    assert validator.document == {'rows': [{'amount': 1, 'reference': None}]}

    nullable_errors = [
        error
        for error in flatten_errors(validator._errors)
        if error.code == errors.NOT_NULLABLE.code
    ]
    assert len(nullable_errors) == 1
    error = nullable_errors[0]
    assert error.document_path == ('rows', 0, 'reference')
    assert error.schema_path == (
        'rows',
        'schema',
        'schema',
        'allow_unknown',
        'reference',
        'nullable',
    )
    assert error.rule == 'nullable'
    assert error.constraint is False
    assert not any(
        error.code == errors.COERCION_FAILED.code
        for error in flatten_errors(validator._errors)
    )


def test_saved_errors_are_not_overwritten_by_later_validation():
    recorder = RecordingProcessors()
    validator = make_validator(recorder)

    assert validator(failing_document()) is False
    saved_errors = validator._errors
    saved_error = saved_errors[0]
    saved_state = [
        (error.document_path, error.schema_path, error.code, error.rule)
        for error in saved_errors
    ]
    recorded_failures = list(recorder.failures)
    recorder.calls.clear()

    # The rows are handed in in reversed order afterwards: the successfully
    # converted row comes first and the previously failing row is replaced by
    # a convertible value, so this run has no failure at all.
    _, succeeding_row = failing_document()['rows']
    second_document = {
        'rows': [
            succeeding_row,
            {'amount': ' 8 ', 'reference': None},
        ]
    }
    assert validator(second_document) is True
    assert validator.document == {
        'rows': [
            {'amount': 23, 'reference': 'abc'},
            {'amount': 8, 'reference': None},
        ]
    }

    assert recorder.failures == recorded_failures
    assert [(name, value) for _, name, value in recorder.calls] == [
        ('strip_amount', ' 23 '),
        ('to_integer', '23'),
        ('mark_unit', 23),
        ('registered_note', ' ABC '),
        ('strip_amount', ' 8 '),
        ('to_integer', '8'),
        ('mark_unit', 8),
        ('registered_note', None),
    ]

    # A later validate() must start a fresh error list and leave the saved
    # record of the first run untouched.
    assert validator._errors is not saved_errors
    assert list(validator._errors) == []
    assert saved_error.document_path == ('rows', 0, 'amount')
    assert saved_error.rule == 'coerce'
    assert saved_error.code == errors.COERCION_FAILED.code
    assert [
        (error.document_path, error.schema_path, error.code, error.rule)
        for error in saved_errors
    ] == saved_state
