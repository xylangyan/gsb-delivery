===============================
Core API: Partial Evidence
===============================

These classes query a Construct format against bytes kept in cold storage.
The original document is split into blocks that can only be fetched whole,
each for a fixed fee, so a duty officer can hand in confirmed fields early,
track which format variants remain possible, and plan the cheapest
worst-case sequence of block fetches that settles the variant.

A registry (:class:`~construct.evidence.EvidenceFormat`) pairs the ordinary
Construct layout with per-field byte offsets, allowed values, fixed-length
channel arrays, and the equality relations that distinguish the variants.
Relations and allowed values are declared in the registry; they are never
inferred from the data.

.. autoclass:: construct.StorageBlock
    :members:

.. autoclass:: construct.ColdStorage
    :members:

.. autoclass:: construct.EvidenceField
    :members:

.. autoclass:: construct.EvidenceRelation
    :members:

.. autoclass:: construct.EvidenceVariant
    :members:

.. autoclass:: construct.EvidenceFormat
    :members:

.. autoclass:: construct.EvidenceStore
    :members:

.. autoclass:: construct.FetchPlanner
    :members:

.. autoclass:: construct.VariantVerdict
    :members:

.. autoclass:: construct.EvidenceRecord
    :members:

.. autoclass:: construct.Signoff
    :members:

.. autoclass:: construct.SignoffAudit
    :members:

.. autoexception:: construct.EvidenceError
