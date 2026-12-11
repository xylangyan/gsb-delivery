Byte-budgeted Batch Writes
==========================

.. module:: pymysql.batch

The :mod:`pymysql.batch` module is an additive batch-write entry point for
repository imports.  It is independent of the single-statement
:meth:`pymysql.cursors.Cursor.execute` entry, whose behaviour and return
format are unchanged.

Each executed SQL body is measured as UTF-8 bytes after MySQL escaping (the
same text that reaches the wire), so emoji, quotes and newlines count at their
true encoded length rather than as Python characters.  Rows are packed
greedily into multi-row ``INSERT`` statements that never exceed the configured
receive ceiling.  A row whose singleton body is already too large is recorded
as a :class:`Rejection` with its original business key and reason; later rows
keep processing.

Every batch returns a :class:`WriteReceipt` carrying the actual body length and
the committed progress.  A :class:`BatchLedger` (SQLite, in-memory by default)
persists receipts and rejection records.  :meth:`BatchWriter.recover` replays
an incoming archive in input order, reconciles lost acknowledgements against
the durable business records and guards records with a monotonic revision so
a late redelivery of an older revision cannot roll the current record back.

Example
-------

.. code-block:: python

    from pymysql.batch import BatchWriter

    writer = BatchWriter(cursor, max_sql_bytes=128, table="material")
    result = writer.write([
        {"key": 1, "remark": "x"},
        {"key": 2, "remark": "a very long remark that may exceed the budget"},
    ])

    for receipt in result.receipts:
        print(receipt.body_length, receipt.committed_progress)
    for rejection in result.rejections:
        print(rejection.key, rejection.reason, rejection.body_length)

Recovery after a disconnected connection uses the same archive and a shared
ledger path:

.. code-block:: python

    writer = BatchWriter(
        connection,
        max_sql_bytes=128,
        revision_column="revision",
        ledger_path="batch-ledger.db",
    )
    result = writer.recover("incoming-archive.jsonl")
    assert result.committed_progress == len(writer.current_records())

API
---

.. autoclass:: BatchWriter
   :members:

.. autoclass:: BytePacker
   :members:

.. autoclass:: BatchResult
   :members:

.. autoclass:: WriteReceipt
   :members:

.. autoclass:: Rejection
   :members:

.. autoclass:: BatchItem
   :members:

.. autoclass:: BatchLedger
   :members:

.. autofunction:: batch_write
.. autofunction:: recover_batch
.. autofunction:: pack_batches
.. autofunction:: sql_body_byte_length
