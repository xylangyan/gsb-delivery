
CSV Repository
==============

CSV (Comma-separated values file) repository is a data store
in which each item represents a row in the given CSV file.

With dict:

.. code-block:: python

    from redbird.repos import CSVFileRepo
    repo = CSVFileRepo(filename="my_repo.csv", fieldnames=['id', 'name', 'age'])

.. warning::

    CSV files don't maintain the data types. All field values are considered
    ``str`` and empty values are considered ``None``. It is adviced to use
    Pydantic model (see below) instead if the type matters.

With Pydantic model:

.. code-block:: python

    from pydantic import BaseModel
    from redbird.repos import CSVFileRepo

    class MyItem(BaseModel):
        id: str
        name: str
        age: int

    repo = CSVFileRepo(filename="my_repo.csv", model=MyItem)


Usage
-----

Now you may use the repository the same
way as any other repository. Please see:

- :ref:`Reading the repository <read>`
- :ref:`Creating an item to the repository <create>`
- :ref:`Deleting an item from the repository <delete>`
- :ref:`Updating an item in the repository <update>`

Correction orders (更正单)
-------------------------

``errors_query="discard"`` lets ordinary queries skip rows that fail
model conversion (for example a ``qty`` of ``待核``). The classic
``filter_by(...).update(...)`` path, however, converts *every* row back
into the item model before rewriting the file, so a single bad row makes
the whole update fail.

For corrections that must preserve the original records, use the unified
``submit_correction`` entry. It works on the raw CSV grammar: a
correction order references the ledger version it was opened against
(``base_version``), the 1-based CSV **logical** record number
(``record_no``; a quoted field with a real newline is still one record)
and the fields signed at claim time (``signed``).

.. code-block:: python

    from redbird.repos import CSVFileRepo, CorrectionOrder

    repo = CSVFileRepo(filename="ledger.csv", model=MyItem,
                       errors_query="discard")

    order = CorrectionOrder(
        order_id="C-001",
        base_version=repo.ledger_version,   # 当时打开的账本版本
        record_no=3,                       # CSV 逻辑记录号
        signed={"item": "X", "qty": "4"}, # 该行已签字段（生效条件）
        changes={"qty": 7},                # 只改这些字段，其余原件保留
    )
    receipt = repo.submit_correction(order)
    print(receipt.original_record_no, receipt.new_position, receipt.version)

Guarantees:

- Unchanged records are copied verbatim from the original file text, so
  bad fields, record order and real newlines inside quoted fields are
  preserved. The ordinary ``errors_query="discard"`` query still hides
  bad rows for display.
- Target identity follows the versioned lineage journal: approved
  inserts (submitted through the same entry with ``action="insert"`` and
  ``position="front"``) shift positions but the original occurrence is
  found by following the confirmed insert records. A row whose old
  values happen to match is never retargeted.
- Signed fields are checked against the current raw record. A writer
  changing only unsigned fields merges with the order; changing a signed
  dependency raises ``CorrectionConflict`` (with ``field``, ``expected``
  and ``actual``) and the whole order is rejected before any write.
- Publication is atomic (temp file plus ``os.replace``) and every
  published version keeps a snapshot and lineage record under
  ``<filename>.ledger/``. Resubmitting the same ``order_id`` replays
  the stored receipt (``status="replayed"``, ``actual_changes=0``); the
  receipt reports the claimed original position and the new position.
  ``submit_corrections([...])`` publishes a batch all-or-nothing.

A runnable end-to-end verification of the multiline bad-row, concurrent
correction merge, front-insert lineage, signed-field conflict and
crash/resend idempotency scenario lives at
``verify_gsb1109_60066.py`` in the repository root; its report is written
to ``gsb1109_60066_output/report.txt``.

Class
-----

.. autoclass:: redbird.repos.CSVFileRepo
    :members: insert, filter_by, update, delete, submit_correction, submit_corrections, read_logical_records, ledger_version
