=================
The heapq library
=================

.. py:module:: asyncstdlib.heapq
    :synopsis: async heapq variants

The :py:mod:`asyncstdlib.heapq` library implements
Python's :py:mod:`heapq` for (async) functions and (async) iterables.

.. versionadded:: 3.10.3

This module does not re-implement the functions to maintain a heap data structure.
Since Python's :py:mod:`heapq` module does not support an internal ``key`` function
but relies on ``(key, item)`` pairs as needed,
the same interface can be used for ``async`` key function.
For example, an ``async`` key function would be used as
``heappush(heap, (await key_func(item), item))`` instead of
``heappush(heap, (key_func(item), item))``.

Iterator merging
================

.. autofunction:: merge(*iterables: (async) iter T, key: (T) → (await) Any = None, reverse: bool = False)
    :async-for: :T

Bound-aware acknowledged merging
================================

The :class:`ReliableMerge` merger keeps the same ordering contract as
:func:`merge` (ascending/descending keys, equal keys resolved by source
registration order) but additionally supports sources that stall while
reading, computing keys or ending, signed key boundaries for pending
heads, caller-cancellable fetches with retained in-flight actions, and
stable numbered deliveries that are redelivered until explicitly
acknowledged.

.. autoclass:: ReliableMerge
    :members:

.. autoclass:: MergeRoute
    :members:

.. autoclass:: MergeTicket
    :members:

Iterator selecting
==================

.. autofunction:: nlargest(*iterables: (async) iter T, n: int, key: (T) → (await) Any = None) -> [T, ...]

.. autofunction:: nsmallest(*iterables: (async) iter T, n: int, key: (T) → (await) Any = None) -> [T, ...]

