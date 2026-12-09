"""Receipt identity lookup and typed JSON field tests."""
import pytest

from pypyr.receiving import (DuplicateReceipt,
                             InvalidFieldValue,
                             ReceivingEngine,
                             SpecError,
                             canonical_json)
from pypyr.receiving.model import Receipt, field_presence, receipt_digest


def test_lookup_uses_work_order_and_step_not_material(engine):
    """Two receipts with identical display material stay distinct pieces."""
    first = engine.receive(
        receipt_id='A-check-1', work_order='WO-42', step='check', branch='A',
        revision=1, material={'label': 'AC-99', 'wgt': '12kg'})
    second = engine.receive(
        receipt_id='B-check-1', work_order='WO-42', step='check', branch='B',
        revision=1, material={'label': 'AC-99', 'wgt': '12kg'})

    assert first.receipt_id != second.receipt_id
    assert first.identity == second.identity == ('WO-42', 'check')

    evidence_a = engine.store.evidence('WO-42', 'check', 'A', 1)
    evidence_b = engine.store.evidence('WO-42', 'check', 'B', 1)
    assert evidence_a.completion.receipt_id == 'A-check-1'
    assert evidence_b.completion.receipt_id == 'B-check-1'


def test_same_receipt_id_same_content_is_idempotent(engine):
    """Replaying the exact same formal receipt returns the stored one."""
    payload = dict(receipt_id='A-check-1', work_order='WO-42', step='check',
                   branch='A', revision=1, fields={'lot': 'L-1', 'qty': 4})
    first = engine.receive(payload)
    second = engine.receive(payload)

    assert first is second
    assert engine.store.receipt_ids() == ['A-check-1']


def test_same_content_new_id_rejected_as_duplicate(engine):
    """A retry inventing a new id must not process the piece twice."""
    engine.receive(receipt_id='A-check-1', work_order='WO-42', step='check',
                   branch='A', revision=1, fields={'lot': 'L-1', 'qty': 4})

    with pytest.raises(DuplicateReceipt) as err:
        engine.receive(receipt_id='A-check-1-retry', work_order='WO-42',
                       step='check', branch='A', revision=1,
                       fields={'lot': 'L-1', 'qty': 4})

    assert 'treat as already applied' in str(err.value)
    assert engine.store.receipt_ids() == ['A-check-1']


def test_same_id_different_content_rejected(engine):
    """Reusing a receipt id for different formal content is an error."""
    engine.receive(receipt_id='A-check-1', work_order='WO-42', step='check',
                   branch='A', revision=1, fields={'lot': 'L-1'})

    with pytest.raises(DuplicateReceipt) as err:
        engine.receive(receipt_id='A-check-1', work_order='WO-42',
                       step='check', branch='A', revision=1,
                       fields={'lot': 'L-2'})

    assert 'different formal content' in str(err.value)


def test_receipt_identity_requires_all_parts(engine):
    """Missing stable identity parts fail loudly."""
    with pytest.raises(SpecError, match='work_order'):
        engine.receive(receipt_id='r', step='check', branch='A')

    with pytest.raises(SpecError, match='step'):
        engine.receive(receipt_id='r', work_order='WO-42', branch='A')

    with pytest.raises(SpecError, match='branch'):
        engine.receive(receipt_id='r', work_order='WO-42', step='check',
                       branch=None)


@pytest.mark.parametrize('value', [
    1, '1', True, False, 1.5, 1.0, None, [1, 2], {'a': 1}
])
def test_canonical_json_roundtrip_preserves_type(value):
    """Canonical JSON keeps type and value."""
    rendered = canonical_json(value)
    import json
    assert json.loads(rendered) == value


def test_canonical_json_types_do_not_collide():
    """Numeric one, string one and true are all different JSON values."""
    assert canonical_json(1) != canonical_json('1')
    assert canonical_json(True) != canonical_json(1)
    assert canonical_json(None) != canonical_json('null')
    assert canonical_json({'b': 1, 'a': 2}) == canonical_json({'a': 2,
                                                               'b': 1})


def test_field_value_rejects_non_json_types(engine):
    """Non-JSON field values fail before reaching the journal."""
    with pytest.raises(InvalidFieldValue):
        engine.receive(receipt_id='r', work_order='WO-42', step='check',
                       branch='A', fields={'qty': {1, 2}})


def test_field_presence_distinguishes_missing_and_null():
    """Field presence separates missing from explicit null."""
    assert field_presence({}, 'qty') == ('missing', None)
    assert field_presence({'qty': None}, 'qty') == ('null', None)
    assert field_presence({'qty': 0}, 'qty') == ('value', 0)
    assert field_presence({'qty': False}, 'qty') == ('value', False)


def test_receipt_digest_stable_across_instances():
    """Digest depends on formal content, not object identity."""
    first = Receipt(receipt_id='r1', work_order='W', step='s',
                    branch='A', fields={'qty': 3})
    second = Receipt(receipt_id='r1', work_order='W', step='s',
                     branch='A', fields={'qty': 3})
    assert receipt_digest(first) == receipt_digest(second)

    changed = Receipt(receipt_id='r1', work_order='W', step='s',
                      branch='A', fields={'qty': '3'})
    assert receipt_digest(first) != receipt_digest(changed)


def test_display_material_is_never_an_identity(engine):
    """Changing only display material gives a distinct formal receipt."""
    first = Receipt(receipt_id='r1', work_order='W', step='s', branch='A',
                    material={'label': 'same'})
    second = Receipt(receipt_id='r2', work_order='W', step='s', branch='A',
                     material={'label': 'same'})
    assert first.fingerprint == second.fingerprint

    third = Receipt(receipt_id='r3', work_order='W', step='s2', branch='A',
                    material={'label': 'same'})
    assert first.fingerprint != third.fingerprint


def test_receipts_survive_reopen(tmp_path):
    """A new engine on the same root sees every durable receipt."""
    first = ReceivingEngine(tmp_path)
    first.define_work_order(
        'W',
        {'branches': {'A': {'required_receipts': ['s'],
                            'fields': ['qty']}},
         'required_fields': ['qty']})
    first.save_spec()
    first.receive(receipt_id='r1', work_order='W', step='s', branch='A',
                  fields={'qty': 3})

    reopened = ReceivingEngine(tmp_path)
    assert reopened.store.get_receipt('r1') is not None
    assert reopened.readiness('W').publishable


def test_json_number_equality_uses_one_number_type():
    """1 and 1.0 are JSON-equal; 1, "1" and true are not."""
    from pypyr.receiving.model import json_equal

    assert json_equal(1, 1.0)
    assert json_equal(1, 1)
    assert not json_equal(1, '1')
    assert not json_equal(1, True)
    assert not json_equal({'a': 1}, {'a': '1'})
    assert json_equal({'a': 1, 'b': [2]}, {'b': [2.0], 'a': 1})
