Local replay
============

The :mod:`aiostream.replay` module provides a one-shot, deterministic replay
entry point for recorded calibration streams.  It deliberately differs from the
``cycle`` operator:

* ``cycle`` iterates a re-iterable source from the beginning again.
* Replay opens the source exactly once, drains it, and answers later queries
  from a local snapshot.
* Replay computes concrete occurrences in a requested window by arithmetic, so
  round numbers and windows may reach a billion without expanding from round
  zero.

The module is independent from the ``Stream`` operator machinery because a
``Stream`` object is expected to be re-iterable, whereas a recorded volume is
often a one-shot resource.

Recorded samples
----------------

Each sample carries an original second and an original occurrence number.  Two
samples with equal values remain distinct if their occurrence numbers differ.
Samples are ordered increasingly by second; several samples may share a second
and are ordered by occurrence.

An occurrence of sample ``occurrence`` in round ``k`` normally happens at
``original_second + k * period``.  The zero-based round, not the original stream
end, determines which rounds exist: a round whose time is beyond the last
original second is still valid.

Queries
-------

:meth:`ReplayTimeline.count` returns the number of concrete rows in an
inclusive actual-time window.  :meth:`ReplayTimeline.rows` accepts an
``offset`` and ``limit`` for small pages, and :meth:`ReplayTimeline.page`
provides paged access.  Rows are ordered by ``(actual second, round, original
occurrence)``.  :meth:`ReplayTimeline.lookup` addresses a row by ``(round,
original occurrence)``.

Corrections
-----------

A :class:`ReplayCorrection` moves one sample's *relative* second for an
inclusive range of rounds.  Corrections neither add nor remove occurrences.
They are appended in ledger order; for a sample and round the last correction
covering that round wins.  Each receipt records the correction version it was
taken at, so later corrections never retroactively change a historical receipt.

A receipt can be a count or a concrete set of row identities.  A count-only
receipt proves a count; it does not prove which originals were present when two
different pages happen to have the same size.  Preserve row identities when
that distinction matters.

Scheduling shifts
-----------------

A :class:`ReplayShift` adds a constant offset to every actual time from a
cutover round onward.  One cutover is shared by all original samples in a replay
batch.  :class:`ReplaySchedule` holds several candidate cutovers.  While the
cutover is not established, safe page queries return only occurrences present in
every candidate version.

Receipts and periods
--------------------

:func:`resolve_periods` checks candidate periods against historical receipts,
evaluating each receipt at its own correction version.  :func:`resolve_cutovers`
does the same for candidate cutovers.  This is useful when a replay batch lost
its period, when several counts disagree, or when two receipts each explain a
different cutover but have no common cutover.

Example
-------

.. code:: python

    from aiostream.replay import replay

    async def main():
        reader = replay(recorded_source, period=5)
        print(await reader.count((4, 10)))
        print(await reader.rows((4, 10), offset=1, limit=2))
        print(await reader.lookup(10**8, 0))

    # asyncio.run(main())
