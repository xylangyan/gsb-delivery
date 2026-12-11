"""Snapshot and incremental delivery reconciliation.

This module exposes :class:`graphql.delivery.DeliveryLedger`, a small SQLite
backed store that combines complete snapshots with an incremental
notification feed.

>>> from delivery import DeliveryLedger
>>> ledger = DeliveryLedger()
>>> ledger.present_item("old/A1", "old/")
'present'
>>> ledger.apply_notification("1", 1, "withdraw", "old/A1", "old/")["disposition"]
'effective'
>>> ledger.query("old/", "old/A1", "retired")
[{'location': 'old/', 'item_id': 'old/A1', 'status': 'retired'}]
>>> ledger.close()
"""

from __future__ import annotations

from graphql.delivery import (
    SCHEMA_VERSION,
    ConfirmationStore,
    Delivery,
    DeliveryLedger,
    DeliveryStore,
    Ledger,
    ManifestCompletion,
    SnapshotLedger,
    open_ledger,
)

__all__ = [
    "SCHEMA_VERSION",
    "ConfirmationStore",
    "Delivery",
    "DeliveryLedger",
    "DeliveryStore",
    "Ledger",
    "ManifestCompletion",
    "SnapshotLedger",
    "open_ledger",
]
