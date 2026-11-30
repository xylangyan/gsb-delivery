.. _replay:

=========================
Field-Isolated Replay
=========================

.. versionadded:: 24.0.0

:class:`~mimesis.schema.Schema` and
:class:`~mimesis.builder.SchemaBuilder` both draw values from a single
sequential random stream.  That makes values depend on how many fields were
declared before a field, on the order of rows, and on whether a page was
generated in one go or in shards.

:class:`~mimesis.replay.ReplaySchema` is built for the opposite case: a
**workbook-style table** whose callers already know the stable identifiers of
the table, the rows and the fields.  Every value is derived from those
identities, the input version and the replay seed, so the same input always
reopens to the same values.

.. code-block:: python

    from mimesis import ReplaySchema
    from mimesis.locales import Locale

    table = ReplaySchema("positions", version="2026-11", seed=0xFF, locale=Locale.EN)
    table.field("warehouse", "word", name="warehouse")
    table.field("quantity", "integer_number", name="quantity", start=1, end=100)

    page = table.create(rows=3)

Identifiers
-----------

Four identifiers define a value:

- ``table_id`` — passed to :class:`~mimesis.replay.ReplaySchema`
- ``version`` — the input version
- ``seed`` — the replay seed
- ``row_id`` and ``field_id`` — stable row and field identities

Declaring a field with :meth:`~mimesis.replay.ReplaySchema.field` takes the
field identity as the first argument and the display column name as ``name``::

    table.field("quantity", "integer_number", name="quantity", start=1, end=100)

Because identity and display name are separate, two columns may intentionally
share a display name::

    table.field("reviewer_a", "full_name", name="reviewer")
    table.field("reviewer_b", "full_name", name="reviewer")

Such a column becomes a :class:`~mimesis.replay.ReplayColumnGroup` keyed by
field identity, and individual values remain available through
:meth:`ReplayRow.by_id`.

Field order, sharding and unrelated fields
------------------------------------------

Values do not depend on declaration order.  Reordering fields, adding an
unrelated column or splitting a page into shards leaves existing values
unchanged::

    first = table.create(rows=6)
    resumed = table.create(rows=6, shard=1, shards=3)

    # row identities are covered exactly once across shards
    assert resumed.row_ids == [1, 4]

Use :meth:`~mimesis.replay.ReplaySchema.resume` to reopen at a specific row, or
``page``/``page_size`` for fixed-size slices::

    tail = table.resume(4, rows=2)
    page = table.create(page=1, page_size=3)

Derived fields
--------------

A derived field uses other fields of the same row.  Declare its dependencies
explicitly with ``depends_on``; only the chain rooted at the declared
dependencies can change::

    table.field(
        "total",
        derive(lambda ctx: ctx["quantity"] * ctx["price"],
               depends_on=["quantity", "price"]),
    )

The context is a :class:`~mimesis.replay.ReplayContext` and exposes:

- ``ctx["field_id"]`` — dependency value by identity
- ``ctx["name"]`` — dependency value by unique display name
- ``ctx.row_id``, ``ctx.field_id``, ``ctx.seed``
- ``ctx.random`` — a per-field generator, isolated from global state

Use :meth:`~mimesis.replay.ReplaySchema.update_dependencies` to change a
derived field's dependencies and :meth:`~mimesis.replay.ReplaySchema.replace_field_id`
to rename an identity.  A rename affects values derived from that identity and
leaves independent branches untouched.

Circular declarations
---------------------

Declarations are validated before any value is generated.  A cycle raises
:class:`~mimesis.exceptions.ReplayCycleError` and reports the actual fields in
the cycle::

    >>> table.field("a", derive(lambda ctx: ctx["b"], depends_on=["b"]))
    >>> table.field("b", derive(lambda ctx: ctx["a"], depends_on=["a"]))
    >>> table.create(rows=1)
    Traceback (most recent call last):
        ...
    mimesis.exceptions.ReplayCycleError: Circular field dependency detected: a -> b -> a

No partial page is returned, and no value is generated for any field.

Nested schemas
--------------

A field may embed another :class:`~mimesis.replay.ReplaySchema`.  When
``count`` is given it becomes a list of nested rows::

    parts = ReplaySchema("parts", version="2026-11", seed=0xFF, locale=Locale.EN)
    parts.field("part_id", "increment", name="part_id")
    parts.field("name", "word", name="name")

    warehouses = ReplaySchema("warehouses", version="2026-11", seed=0xFF, locale=Locale.EN)
    warehouses.field("warehouse_id", "increment", name="warehouse_id")
    warehouses.field("parts", nested(parts, count=2), name="parts")

Nested row identities are derived from the parent row and field, so nested data
is stable across reopens as well.

Isolation from the normal API
-----------------------------

Replay never reseeds or shares the global provider random state.  Regular
:class:`~mimesis.schema.Schema` generation keeps its existing sequential order
and is unaffected by replay calls, and replay values are unaffected by ordinary
provider seeds.

API reference
-------------

See :class:`~mimesis.replay.ReplaySchema`,
:class:`~mimesis.replay.ReplayField`,
:class:`~mimesis.replay.ReplayContext`,
:class:`~mimesis.replay.ReplayRow`, and
:class:`~mimesis.replay.ReplayPage`.
