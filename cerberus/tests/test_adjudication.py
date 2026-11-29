# -*- coding: utf-8 -*-

from itertools import permutations

import pytest

from cerberus import errors
from cerberus.adjudication import (
    AdjudicationError,
    BatchAdjudicator,
    Permit,
    adjudicate_batch,
)


SCHEMA = {
    'warehouse': {'type': 'string'},
    'weight': {'type': 'integer', 'max': 10},
    'seal': {'type': 'string', 'allowed': ['ok']},
}


PERMITS = [
    {
        'id': 'shared-weight',
        'warehouse': ['east', 'west'],
        'path': ('weight',),
        'rule': 'max',
        'max_uses': 1,
    },
    {
        'id': 'east-weight',
        'warehouse': 'east',
        'path': ('weight',),
        'rule': 'max',
        'max_uses': 1,
    },
    {
        'id': 'east-seal',
        'warehouse': 'east',
        'path': ('seal',),
        'rule': 'allowed',
        'max_uses': 1,
    },
]


def east_and_west():
    return [
        {
            'id': 'east-1',
            'warehouse': 'east',
            'weight': 15,
            'seal': 'broken',
        },
        {'id': 'west-1', 'warehouse': 'west', 'weight': 12, 'seal': 'ok'},
    ]


def test_batch_allocation_preserves_shared_permit_for_west():
    receipt = adjudicate_batch(east_and_west(), SCHEMA, PERMITS)

    assert receipt['accepted'] == ['east-1', 'west-1']
    assert list(receipt['rejected']) == []
    assert receipt.permit_usage == {
        'shared-weight': 1,
        'east-weight': 1,
        'east-seal': 1,
    }
    assert {
        (approval['record_id'], approval['permit_id'])
        for approval in receipt['approvals']
    } == {
        ('east-1', 'east-weight'),
        ('east-1', 'east-seal'),
        ('west-1', 'shared-weight'),
    }


@pytest.mark.parametrize('records', list(permutations(east_and_west())))
def test_allocation_is_order_independent(records):
    receipt = adjudicate_batch(records, SCHEMA, PERMITS)

    assert receipt['accepted'] == ['east-1', 'west-1']
    assert receipt['permit_usage'] == {
        'shared-weight': 1,
        'east-weight': 1,
        'east-seal': 1,
    }


def test_rejected_records_keep_native_errors_and_reason():
    records = east_and_west() + [
        {
            'id': 'east-2',
            'warehouse': 'east',
            'weight': 20,
            'seal': 'unknown',
        },
        {'id': 'clean', 'warehouse': 'east', 'weight': 5, 'seal': 'ok'},
    ]
    receipt = adjudicate_batch(records, SCHEMA, PERMITS)

    assert receipt['accepted'] == ['clean', 'east-1', 'west-1']
    rejected = receipt['rejected']
    assert [item['record_id'] for item in rejected] == ['east-2']
    rejection = rejected[0]
    assert rejection.reason == 'insufficient_permit_capacity'
    assert rejection.message
    assert {violation['document_path'] for violation in rejection.violations} == {
        ('seal',),
        ('weight',),
    }
    native = rejection['errors']
    assert isinstance(native, errors.ErrorList)
    assert {error.document_path for error in native} == {('seal',), ('weight',)}
    assert {error.rule for error in native} == {'allowed', 'max'}
    assert all(isinstance(error, errors.ValidationError) for error in native)


def test_rejection_exposes_schema_paths_and_messages():
    records = [
        {'id': 'a', 'warehouse': 'east', 'weight': 11, 'seal': 'ok'},
        {'id': 'b', 'warehouse': 'east', 'weight': 12, 'seal': 'ok'},
    ]
    permits = [
        {
            'id': 'only-one',
            'warehouse': ['east', 'west'],
            'path': ('weight',),
            'rule': 'max',
            'max_uses': 1,
        }
    ]
    receipt = adjudicate_batch(records, SCHEMA, permits)

    assert receipt['accepted'] == ['a']
    rejection = receipt['rejected'][0]
    assert rejection['record_id'] == 'b'
    assert rejection['reason'] == 'insufficient_permit_capacity'
    assert rejection['error_details'][0] == {
        'document_path': ('weight',),
        'schema_path': ('weight', 'max'),
        'rule': 'max',
        'code': errors.MAX_VALUE.code,
        'constraint': 10,
        'value': 12,
        'is_group_error': False,
        'message': 'max value is 10',
    }
    assert rejection['violations'][0]['schema_path'] == ('weight', 'max')


def test_one_permit_covers_exactly_one_leaf_violation():
    records = [
        {
            'id': 'east-1',
            'warehouse': 'east',
            'weight': 15,
            'seal': 'broken',
        },
        {'id': 'west-1', 'warehouse': 'west', 'weight': 12, 'seal': 'ok'},
    ]
    permits = [
        {
            'id': 'shared-weight',
            'warehouse': ['east', 'west'],
            'path': ('weight',),
            'rule': 'max',
            'max_uses': 2,
        }
    ]
    receipt = adjudicate_batch(records, SCHEMA, permits)

    assert receipt['accepted'] == ['west-1']
    assert receipt['rejected'][0]['record_id'] == 'east-1'
    assert receipt['rejected'][0]['reason'] == 'no_covering_permit'
    assert receipt.permit_usage == {'shared-weight': 1}


def test_same_leaf_with_two_rules_requires_independent_permits():
    schema = {'x': {'type': 'string', 'allowed': ['a'], 'regex': '^z'}}
    records = [{'id': 'r', 'x': 'b'}]
    only_allowed = [
        {'id': 'allowed', 'path': ('x',), 'rule': 'allowed', 'max_uses': 1}
    ]
    receipt = adjudicate_batch(records, schema, only_allowed)

    assert receipt['accepted'] == []
    rejection = receipt['rejected'][0]
    assert rejection['reason'] == 'no_covering_permit'
    assert [item['rule'] for item in rejection.uncovered] == ['regex']

    both = only_allowed + [
        {'id': 'regex', 'path': ('x',), 'rule': 'regex', 'max_uses': 1}
    ]
    receipt = adjudicate_batch(records, schema, both)

    assert receipt['accepted'] == ['r']
    assert receipt.permit_usage == {'allowed': 1, 'regex': 1}
    assert {
        (approval['permit_id'], approval['document_path'], approval['schema_path'])
        for approval in receipt['approvals']
    } == {
        ('allowed', ('x',), ('x', 'allowed')),
        ('regex', ('x',), ('x', 'regex')),
    }


def test_nested_and_sequence_paths_are_bound_to_leaf_errors():
    schema = {
        'warehouse': {'type': 'string'},
        'cargo': {
            'type': 'list',
            'schema': {
                'type': 'dict',
                'schema': {
                    'temp': {'type': 'number', 'max': -5},
                    'grade': {'type': 'string', 'allowed': ['A', 'B']},
                },
            },
        },
    }
    permits = [
        {
            'id': 'temp-2',
            'warehouse': 'east',
            'path': ('cargo', 1, 'temp'),
            'rule': 'max',
            'max_uses': 1,
        },
        {
            'id': 'grade',
            'warehouse': 'east',
            'path': ('cargo', 1, 'grade'),
            'rule': 'allowed',
            'max_uses': 1,
        },
    ]
    records = [
        {
            'id': 'n',
            'warehouse': 'east',
            'cargo': [{'temp': -9}, {'temp': -1, 'grade': 'C'}],
        }
    ]
    receipt = adjudicate_batch(records, schema, permits)

    assert receipt['accepted'] == ['n']
    assert receipt.permit_usage == {'temp-2': 1, 'grade': 1}
    detail = {
        approval['permit_id']: approval for approval in receipt['approvals']
    }
    assert detail['temp-2']['document_path'] == ('cargo', 1, 'temp')
    assert detail['temp-2']['schema_path'] == (
        'cargo',
        'schema',
        'schema',
        'temp',
        'max',
    )
    assert [
        context['document_path'] for context in detail['temp-2']['context']
    ] == [('cargo',), ('cargo', 1)]


def test_literal_dotted_key_differs_from_nested_path():
    schema = {
        'a.b': {'type': 'integer', 'max': 1},
        'a': {'type': 'dict', 'schema': {'b': {'type': 'integer', 'max': 2}}},
    }
    permits = [
        {'id': 'dot', 'path': ('a.b',), 'rule': 'max', 'max_uses': 1},
        {'id': 'nested', 'path': ('a', 'b'), 'rule': 'max', 'max_uses': 1},
    ]
    records = [{'id': 'dots', 'a.b': 5, 'a': {'b': 9}}]
    receipt = adjudicate_batch(records, schema, permits)

    assert receipt['accepted'] == ['dots']
    assert [(item['permit_id'], item['document_path']) for item in receipt[
        'approvals'
    ]] == [('nested', ('a', 'b')), ('dot', ('a.b',))]
    assert receipt.permit_usage == {'dot': 1, 'nested': 1}


def test_group_messages_are_context_not_charged():
    schema = {
        'cargo': {
            'type': 'list',
            'schema': {
                'type': 'dict',
                'schema': {'temp': {'type': 'number', 'max': -5}},
            },
        }
    }
    permits = [
        {
            'id': 'temp',
            'path': ('cargo', 0, 'temp'),
            'rule': 'max',
            'max_uses': 1,
        }
    ]
    records = [{'id': 'r', 'cargo': [{'temp': 1}]}]
    receipt = adjudicate_batch(records, schema, permits)

    assert receipt['accepted'] == ['r']
    assert receipt.permit_usage == {'temp': 1}
    approval = receipt['approvals'][0]
    assert approval['document_path'] == ('cargo', 0, 'temp')
    assert [
        (context['document_path'], context['is_group_error'])
        for context in approval['context']
    ] == [(('cargo',), True), (('cargo', 0), True)]


def test_failed_record_does_not_consume_attempted_permit_uses():
    records = [
        {
            'id': 'east-1',
            'warehouse': 'east',
            'weight': 15,
            'seal': 'broken',
        }
    ]
    permits = [
        {'id': 'east-weight', 'warehouse': 'east', 'path': ('weight',)},
        {'id': 'west-seal', 'warehouse': 'west', 'path': ('seal',)},
    ]
    receipt = adjudicate_batch(records, SCHEMA, permits)

    assert receipt['accepted'] == []
    assert receipt.permit_usage == {'east-weight': 0, 'west-seal': 0}
    assert receipt['approvals'] == []


def test_clean_records_are_accepted_without_permits():
    records = [{'id': 'clean', 'warehouse': 'east', 'weight': 1, 'seal': 'ok'}]
    receipt = adjudicate_batch(records, SCHEMA, [])

    assert receipt['accepted'] == ['clean']
    assert receipt['permit_usage'] == {}
    assert receipt.records['clean']['accepted'] is True
    assert receipt.records['clean']['errors'] == []


def test_permits_can_be_keyed_and_accept_aliases():
    permits = {
        'p1': {
            'warehouses': ['east'],
            'field_path': ['weight'],
            'validation_rule': 'max',
            'limit': 1,
        }
    }
    receipt = adjudicate_batch(
        [{'id': 'east-1', 'warehouse': 'east', 'weight': 15, 'seal': 'ok'}],
        SCHEMA,
        permits,
    )

    assert receipt['accepted'] == ['east-1']
    assert receipt.permit_usage == {'p1': 1}


def test_permit_path_string_is_one_literal_key():
    permit = Permit(permit_id='p', path='a.b')
    assert permit.path == ('a.b',)


def test_duplicate_ids_and_bad_permits_are_errors():
    record = {'id': 'r', 'warehouse': 'east', 'weight': 1, 'seal': 'ok'}
    with pytest.raises(AdjudicationError, match='duplicate record id'):
        adjudicate_batch([record, dict(record)], SCHEMA, [])

    with pytest.raises(AdjudicationError, match='duplicate permit id'):
        adjudicate_batch(
            [record],
            SCHEMA,
            [
                {'id': 'p', 'path': ('weight',), 'max_uses': 1},
                {'id': 'p', 'path': ('seal',), 'max_uses': 1},
            ],
        )

    with pytest.raises(AdjudicationError, match='max_uses'):
        adjudicate_batch(
            [record], SCHEMA, [{'id': 'p', 'path': ('weight',), 'max_uses': -1}]
        )


def test_record_mapping_may_be_keyed_by_stable_id():
    receipt = adjudicate_batch(
        {'r': {'warehouse': 'east', 'weight': 15, 'seal': 'ok'}},
        SCHEMA,
        [{'id': 'p', 'path': ('weight',), 'rule': 'max', 'max_uses': 1}],
    )

    assert receipt['accepted'] == ['r']


def test_batch_adjudicator_is_reusable_and_callable():
    adjudicator = BatchAdjudicator(SCHEMA, permits=PERMITS)
    first = adjudicator(east_and_west())
    second = adjudicator(east_and_west())

    assert first['accepted'] == second['accepted'] == ['east-1', 'west-1']
    assert first['permit_usage'] == second['permit_usage']


def test_parent_wrapper_does_not_change_leaf_allocation():
    records = [
        {
            'id': 'east-1',
            'warehouse': 'east',
            'document': {
                'warehouse': 'east',
                'weight': 15,
                'seal': 'broken',
            },
        },
        {
            'id': 'west-1',
            'warehouse': 'west',
            'document': {'warehouse': 'west', 'weight': 12, 'seal': 'ok'},
        },
    ]
    receipt = adjudicate_batch(records, SCHEMA, PERMITS)

    assert receipt['accepted'] == ['east-1', 'west-1']
    assert receipt.permit_usage == {
        'shared-weight': 1,
        'east-weight': 1,
        'east-seal': 1,
    }


def test_ordinary_validation_keeps_failing():
    from cerberus import Validator

    validator = Validator(SCHEMA)
    assert validator.validate(east_and_west()[0]) is False
    assert errors.MAX_VALUE in validator._errors
    assert errors.UNALLOWED_VALUE in validator._errors


def test_validator_offers_optional_adjudication():
    from cerberus import Validator

    validator = Validator(SCHEMA)
    receipt = validator.adjudicate(east_and_west(), permits=PERMITS)

    assert receipt['accepted'] == ['east-1', 'west-1']
    assert validator.validate(east_and_west()[0]) is False


def test_unknown_adjudicator_argument_is_rejected():
    with pytest.raises(TypeError, match='unexpected adjudication argument'):
        BatchAdjudicator(SCHEMA, nonsense=True)


def test_records_may_be_grouped_by_warehouse():
    records = {
        'east': {'east-1': {'weight': 15, 'seal': 'broken'}},
        'west': {'west-1': {'weight': 12, 'seal': 'ok'}},
    }
    receipt = adjudicate_batch(records, SCHEMA, PERMITS)

    assert receipt['accepted'] == ['east-1', 'west-1']
    assert receipt['records']['east-1']['warehouse'] == 'east'
    assert receipt.permit_usage == {
        'shared-weight': 1,
        'east-weight': 1,
        'east-seal': 1,
    }


def test_permit_capacity_counts_each_leaf_use():
    schema = {'x': {'type': 'integer', 'allowed': [1], 'max': 0}}
    records = [{'id': 'r', 'x': 5}]

    too_small = adjudicate_batch(
        records,
        schema,
        [{'id': 'p', 'path': ('x',), 'rule': '*', 'max_uses': 1}],
    )
    assert too_small['accepted'] == []
    assert too_small['permit_usage'] == {'p': 0}
    assert too_small['approvals'] == []
    assert {
        tuple(item['document_path']) for item in too_small['rejected'][0][
            'violations'
        ]
    } == {('x',)}

    enough = adjudicate_batch(
        records,
        schema,
        [{'id': 'p', 'path': ('x',), 'rule': '*', 'max_uses': 2}],
    )
    assert enough['accepted'] == ['r']
    assert enough['permit_usage'] == {'p': 2}
    assert {item['rule'] for item in enough['approvals']} == {'allowed', 'max'}


def test_shared_permit_beats_east_only_when_both_records_need_it():
    schema = {
        'warehouse': {'type': 'string'},
        'weight': {'type': 'integer', 'max': 10},
    }
    records = [
        {'id': 'west', 'warehouse': 'west', 'weight': 11},
        {'id': 'east', 'warehouse': 'east', 'weight': 12},
    ]
    permits = [
        {
            'id': 'shared',
            'warehouse': ['east', 'west'],
            'path': ('weight',),
            'rule': 'max',
            'max_uses': 1,
        },
        {
            'id': 'east-only',
            'warehouse': 'east',
            'path': ('weight',),
            'rule': 'max',
            'max_uses': 1,
        },
    ]
    receipt = adjudicate_batch(records, schema, permits)

    assert receipt['accepted'] == ['east', 'west']
    assert receipt.permit_usage == {'shared': 1, 'east-only': 1}
    detail = {
        approval['record_id']: approval['permit_id']
        for approval in receipt['approvals']
    }
    assert detail == {'east': 'east-only', 'west': 'shared'}


def test_pooled_equivalent_permits_are_assigned_by_id_order():
    schema = {'x': {'type': 'integer', 'max': 0}}
    records = [{'id': 'r', 'x': 1}]
    permits = [
        {'id': 'b', 'path': ('x',), 'rule': 'max', 'max_uses': 1},
        {'id': 'a', 'path': ('x',), 'rule': 'max', 'max_uses': 1},
    ]
    first = adjudicate_batch(records, schema, permits)
    second = adjudicate_batch(records, schema, list(reversed(permits)))

    assert first['permit_usage'] == {'a': 1, 'b': 0}
    assert second['permit_usage'] == first['permit_usage']
    assert first['approvals'][0]['permit_id'] == 'a'


def test_unapprovable_two_violation_record_keeps_both_errors():
    records = east_and_west() + [
        {'id': 'north-1', 'warehouse': 'north', 'weight': 20, 'seal': 'broken'},
        {'id': 'clean', 'warehouse': 'east', 'weight': 5, 'seal': 'ok'},
    ]
    receipt = adjudicate_batch(records, SCHEMA, PERMITS)

    assert receipt['accepted'] == ['clean', 'east-1', 'west-1']
    rejection = receipt['rejected'][0]
    assert rejection['record_id'] == 'north-1'
    assert rejection.reason == 'no_covering_permit'
    assert {
        (item['document_path'], item['rule']) for item in rejection['uncovered']
    } == {(('weight',), 'max'), (('seal',), 'allowed')}
    assert {error.document_path for error in rejection['errors']} == {
        ('weight',),
        ('seal',),
    }
    assert receipt.permit_usage == {
        'shared-weight': 1,
        'east-weight': 1,
        'east-seal': 1,
    }
