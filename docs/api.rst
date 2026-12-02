.. currentmodule:: betterproto

API reference
=============

The following document outlines betterproto's api. **None** of these classes should be
extended by the user manually.


Message
--------

.. autoclass:: betterproto.Message
    :members:
    :special-members: __bytes__, __bool__


.. autofunction:: betterproto.serialized_on_wire

.. autofunction:: betterproto.which_one_of


Enumerations
-------------

.. autoclass:: betterproto.Enum()
    :members:


.. autoclass:: betterproto.Casing()
    :members:


Dictionary snapshots and pick orders
-------------------------------------

The optional snapshot entry point exports selected positions of a message tree
as plain Python dictionaries using the native
:meth:`betterproto.Message.to_pydict` field values and default handling.  Each
:class:`~betterproto.PickOrder` lists ordered real field paths (Python field
names, map keys and list indices) plus the ``casing`` and
``include_default_values`` options.  Positions in one order that select the
same actual sub-message with the same options share one dictionary node, and
every returned graph is detached from the source message and from other
orders.

.. autofunction:: betterproto.snapshot_pydicts

.. autoclass:: betterproto.PickOrder
    :members:

.. autoclass:: betterproto.Pick
    :members:

.. autoclass:: betterproto.Snapshot
    :members:

.. autoclass:: betterproto.OrderResult
    :members:

.. autoexception:: betterproto.SnapshotError

.. autoexception:: betterproto.SnapshotPathError
