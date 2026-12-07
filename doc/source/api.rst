API
===

This page contains a comprehensive list of all functions within ``toolz``.
Docstrings should provide sufficient understanding for any individual function.

Itertoolz
---------

.. currentmodule:: toolz.itertoolz

.. autosummary::
   accumulate
   concat
   concatv
   cons
   count
   diff
   drop
   first
   frequencies
   get
   groupby
   interleave
   interpose
   isdistinct
   isiterable
   iterate
   join
   last
   mapcat
   merge_sorted
   nth
   partition
   partition_all
   peek
   peekn
   pluck
   random_sample
   reduceby
   remove
   second
   sliding_window
   tail
   take
   take_nth
   topk
   unique

Recoverable round reading
-------------------------

Crash-recoverable round-robin reading over registered supply sources,
with immutable round reports, separate late-supplement receipts and
suspended sequence conflicts.  The ordinary :func:`toolz.interleave`
entry is unchanged.

.. currentmodule:: toolz.recoverable

.. autosummary::
   RecoverableRoundReader
   round_read
   recoverable_interleave
   Record
   Cargo
   RoundReport
   SupplementReceipt
   SeqConflict
   Checkpoint
   MemoryCheckpointStore
   JsonCheckpointStore
   ListSupplySource

Functoolz
---------

.. currentmodule:: toolz.functoolz

.. autosummary::
   apply
   complement
   compose
   compose_left
   curry
   do
   excepts
   flip
   identity
   juxt
   memoize
   pipe
   thread_first
   thread_last

Dicttoolz
---------

.. currentmodule:: toolz.dicttoolz

.. autosummary::
   assoc
   assoc_in
   dissoc
   get_in
   itemfilter
   itemmap
   keyfilter
   keymap
   merge
   merge_with
   update_in
   valfilter
   valmap

Recipes
---------

.. currentmodule:: toolz.recipes

.. autosummary::
   countby
   partitionby

Sandbox
-------

.. currentmodule:: toolz.sandbox

.. autosummary::
   parallel.fold
   core.EqualityHashKey
   core.unzip


Definitions
-----------

.. automodule:: toolz.itertoolz
   :members:

.. automodule:: toolz.recoverable
   :members:

.. automodule:: toolz.recipes
   :members:

.. automodule:: toolz.functoolz
   :members:

.. automodule:: toolz.dicttoolz
   :members:

.. automodule:: toolz.sandbox.core
   :members:

.. automodule:: toolz.sandbox.parallel
   :members:
