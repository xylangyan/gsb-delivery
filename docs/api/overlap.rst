Overlapping Writes
==================

When several indices are used as assignment targets on the same chunked
array, some elements may be written more than once. :func:`~.preview_writes`
reports the real element-level overlaps (rather than merely chunks that are
touched by more than one index), the order in which the writes happen, and
which write ultimately survives.

.. autofunction:: ndindex.preview_writes

.. autoclass:: ndindex.WritePreview
   :members:

.. autoclass:: ndindex.SheetResult
   :members:

.. autoclass:: ndindex.CellConflict
   :members:

.. autoclass:: ndindex.Occurrence
   :members:

.. autoclass:: ndindex.MemoryLimitExceeded
