``reconutils`` - Store-name reconciliation handoff
===================================================

.. automodule:: boltons.reconutils

Permanent row IDs
-----------------

.. autoclass:: boltons.reconutils.PermanentRowID
   :members:

Merge orders
------------

.. autoclass:: boltons.reconutils.MergeOrder
   :members:

Split orders
------------

.. autoclass:: boltons.reconutils.SplitOrder
   :members:

Temporary groups
----------------

.. autoclass:: boltons.reconutils.GroupRegistry
   :members:

Reconciliation ledger
---------------------

.. autoclass:: boltons.reconutils.ReconciliationLedger
   :members:

Delivered reports and receipts
------------------------------

.. autoclass:: boltons.reconutils.DailyReport
   :members:

.. autoclass:: boltons.reconutils.Receipt
   :members:

Previews
--------

.. autoclass:: boltons.reconutils.Preview
   :members:

Errors
------

.. autoexception:: boltons.reconutils.ReconciliationError
.. autoexception:: boltons.reconutils.UnknownReportError
.. autoexception:: boltons.reconutils.UnknownOrderError
.. autoexception:: boltons.reconutils.UnknownGroupError
.. autoexception:: boltons.reconutils.OrderConflictError
