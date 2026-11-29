Batch Adjudication
==================

Regular validation is unchanged: :meth:`~cerberus.Validator.validate` fails a
document as soon as it violates the schema.  Some workflows nevertheless
pre-approve a small number of known deviations.  The optional
:mod:`cerberus.adjudication` module decides offline whether such documents may
enter a batch.

The input consists of records with stable identifiers, an existing Cerberus
schema and a list of approved permits.  A permit states which warehouse or
warehouses it applies to, the exact document path of the covered field, the
Cerberus rule, and the maximum number of times it may be used.

A permit covers exactly one *leaf* violation.  Group errors that contain child
errors are context, not separately charged violations.  A record can enter the
batch under permits only if every leaf violation is covered; otherwise no
permit use is consumed for that record.

Allocations are made for the complete batch.  The order of precedence is:

1. admit as many complete records as possible;
2. among equally large results, use the fewest permit uses;
3. break remaining ties by record id and then permit id, giving a stable
   result independent of input order.

Paths are structural
-------------------

Permit paths are compared with Cerberus' ``document_path`` tuples, so a literal
dictionary key that contains a dot is distinct from a nested path::

    from cerberus.adjudication import Permit

    assert Permit(permit_id='literal', path='a.b').path == ('a.b',)
    assert Permit(permit_id='nested', path=('a', 'b')).path == ('a', 'b')

A string path always denotes one literal key.  Use a list or tuple for a
structural path, or a leading-slash JSON pointer such as ``/cargo/0/temp``.

A permit only covers violations for the warehouses it names; omitting the
warehouse or using ``'*'`` makes it usable everywhere.  Each use covers one
leaf violation, so a permit with ``max_uses`` two can cover two violations in
one record or one violation in each of two records.

Example
-------

::

    from cerberus import adjudicate_batch

    schema = {
        'warehouse': {'type': 'string'},
        'weight': {'type': 'integer', 'max': 10},
        'seal': {'type': 'string', 'allowed': ['ok']},
    }
    permits = [
        {'id': 'shared-weight', 'warehouse': ['east', 'west'],
         'path': ('weight',), 'rule': 'max', 'max_uses': 1},
        {'id': 'east-weight', 'warehouse': 'east',
         'path': ('weight',), 'rule': 'max', 'max_uses': 1},
        {'id': 'east-seal', 'warehouse': 'east',
         'path': ('seal',), 'rule': 'allowed', 'max_uses': 1},
    ]
    records = [
        {'id': 'east-1', 'warehouse': 'east', 'weight': 15, 'seal': 'broken'},
        {'id': 'west-1', 'warehouse': 'west', 'weight': 12, 'seal': 'ok'},
    ]
    receipt = adjudicate_batch(records, schema, permits)

Both records are admitted: the east record uses the east-only weight and seal
permits, leaving the shared weight permit for the west record.  A greedy pass
that handles the east record first would exhaust the shared permit and admit
only one record.

Receipt
-------

The returned :class:`~cerberus.adjudication.AdjudicationReceipt` is a mapping
with these keys:

``accepted``
    Record ids that entered the batch, in id order.

``accepted_count`` / ``rejected_count``
    Convenience counts, also available as attributes.

``rejected``
    :class:`~cerberus.adjudication.Rejection` mappings.  Each keeps the native
    Cerberus errors in ``errors`` (an :class:`~cerberus.errors.ErrorList`),
    a plain ``error_details`` rendering, the leaf ``violations`` and a
    ``reason``/``message`` explaining why admission or allocation failed.

``approvals``
    One :class:`~cerberus.adjudication.Approval` per actual permit use.  Each
    binds ``record_id``, ``permit_id``, ``document_path``, ``schema_path``,
    ``rule``, ``code``, and carries parent group errors under ``context``.

``permit_usage``
    A permit-id to use-count mapping.

``records``
    A record-id keyed view including the normalized document, violations and
    native errors.

The same result is available through the opt-in
:meth:`~cerberus.Validator.adjudicate` method::

    from cerberus import Validator

    validator = Validator(schema)
    accepted = validator.adjudicate(records, permits=permits)['accepted']
    # ['east-1', 'west-1']

    # Regular validation still fails the same record.
    assert validator.validate(records[0]) is False

Input shapes
------------

``records`` may be a sequence of mappings (a stable ``id`` field is used by
default) or a mapping keyed by record id.  ``{warehouse: {record_id: record}}``
is accepted as well.  A record wrapper with a ``document``, ``data``,
``payload`` or ``record`` key is unwrapped; id and warehouse envelope fields
are removed before validation when they are not part of the schema.  Existing
validator settings such as ``allow_unknown`` are respected when a configured
:class:`~cerberus.Validator` is reused.

Permits may be a sequence or a mapping keyed by permit id.  In addition to
the canonical names, the following aliases are accepted: ``field_path`` or
``document_path`` for ``path``, ``validation_rule`` for ``rule``,
``warehouses``/``allowed_warehouses`` for ``warehouse``, and ``limit`` or
``quota`` for ``max_uses``.

Limitations
-----------

The schema must contain only built-in Cerberus rules with native constraints;
custom callbacks and compound *of-rule alternatives are outside the scope of
batch adjudication.  This mirrors the supported validation subset of the
adjudication workflow.

Small and medium batches are solved exactly with dynamic programming.
Independent groups of records are solved separately, and permits that are
interchangeable for the whole batch are pooled.  For very large groups that
share permits, a deterministic search with a node budget returns the best
admission found so far; result stability and permit capacities are preserved.
