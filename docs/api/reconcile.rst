Batch Reconciliation
====================

.. module:: babel.reconcile

The batch reconciliation support migrates ledgers of legacy compact-number
displays (such as ``2K`` or ``21 милион``) to exact integer counts.  Given
the original display of every row, optional integer bounds, a list of
candidate legacy display settings and paper subtotals, it determines which
single setting reconciles the whole ledger, answers per-row count queries
and reports shared new-table display buckets for pairs of rows.

Display Settings
----------------

.. autoclass:: FormatSpec
   :members:

Ledger Model
------------

.. autoclass:: LedgerRow
   :members:

.. autoclass:: Subtotal
   :members:

Reconciliation
--------------

.. autofunction:: reconcile_ledger

.. autoclass:: Reconciliation
   :members:

.. autoclass:: Solution
   :members:

.. autoclass:: Bucket
   :members:

.. autoclass:: Failure
   :members:

Count Sets
----------

.. autoclass:: CountSet
   :members:

.. autofunction:: format_count

.. autofunction:: format_inverse

Exceptions
----------

.. autoexception:: ReconcileError
    :members:
