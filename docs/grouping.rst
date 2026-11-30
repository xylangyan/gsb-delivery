Reduction & Grouping
====================

This document contains glom techniques for transforming a collection
of data to a smaller set, otherwise known as "grouping" or
"reduction".

Combining iterables with Flatten and Merge
------------------------------------------

.. versionadded:: 19.1.0

Got lists of lists? Sets of tuples? A sequence of dicts (but only want
one)? Do you find yourself reaching for Python's builtin :func:`sum`
and :func:`reduce`? To handle these situations and more, glom has five
specifier types and two convenience functions:

.. autofunction:: glom.flatten

.. autoclass:: glom.Flatten

.. autofunction:: glom.merge

.. autoclass:: glom.Merge

.. autoclass:: glom.Sum

.. autoclass:: glom.Fold

Exceptions
----------

.. autoclass:: glom.FoldError

Anomaly segments across shards
-------------------------------

When rows from several stations arrive interleaved and are processed
in time-ordered shards, :class:`~glom.grouping.SegStats` tracks each
station's runs of over-threshold readings independently. A normal
reading, an explicit missing reading, or a gap larger than the
declared sampling interval terminates only that station's segment;
rows from other stations never do.

Each shard yields a constant-size, mergeable
:class:`~glom.grouping.SegStatsResult` per station -- head/tail
candidates plus fixed statistics, never the raw rows -- so shard
files can be merged in any parenthesization without buffering a whole
period of data.

.. autoclass:: glom.grouping.SegStats

.. autoclass:: glom.grouping.SegStatsResult
   :members: merge, finalize, segment_count, longest_length,
             longest_start, segment_max_average, open_length,
             open_max, open_start, first, last

.. autofunction:: glom.grouping.merge_seg_shards

.. autofunction:: glom.grouping.finalize_seg_shards

.. data:: glom.grouping.MISSING_READING
