Snapshot and Incremental Delivery
=================================

.. currentmodule:: graphql.delivery

Sometimes confirmations arrive from two places at once: a periodic complete
snapshot and a continuous, ordered notification feed.  A snapshot is only
allowed to erase a confirmation when it declares complete coverage of a
prefix and was fully observed.  Notifications that the snapshot already
covers are recorded as covered and do not change the ledger.  Notifications
outside the covered prefix keep being applied, and a late notification for a
covered item never overrides the newer snapshot.

All operations are idempotent, so replaying a page, re-completing a manifest,
or re-reading a notification after a crash does not create duplicate
confirmations.

.. autoclass:: DeliveryLedger
   :members:

.. autoclass:: ManifestCompletion
   :members:

Reading confirmations
---------------------

:meth:`DeliveryLedger.query` returns exactly three stable columns,
``location``, ``item_id`` and ``status``, whether or not a snapshot covered
the item and whether or not the query filters anything:

>>> from delivery import DeliveryLedger
>>> ledger = DeliveryLedger()
>>> ledger.present_item("old/A1", "old/")
'present'
>>> ledger.apply_notification("1", 1, "withdraw", "old/A1", "old/")["disposition"]
'effective'
>>> ledger.query("old/", "old/A1", "retired")
[{'location': 'old/', 'item_id': 'old/A1', 'status': 'retired'}]
>>> ledger.close()

Provenance reports
------------------

:meth:`DeliveryLedger.provenance` splits the current state into
``snapshot``, ``incremental`` and ``unproven`` sets, and
:meth:`DeliveryLedger.status` groups the same information per location:

>>> from delivery import DeliveryLedger
>>> ledger = DeliveryLedger()
>>> ledger.present_item("old/A1", "old/")
'present'
>>> ledger.apply_notification("1", 1, "add", "current/A4", "current/")["disposition"]
'effective'
>>> report = ledger.status()
>>> report["confirmed_by_incremental"]
['current/A4']
>>> report["not_yet_proven"]
['old/A1']
>>> report["segments"]["current/"]["incremental"]
['current/A4']
>>> ledger.close()
