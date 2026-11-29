.. currentmodule:: bitstring.temperature

Temperature Logs
================

.. note::

    Everything in this module is addressed in *bits*. Record numbers are the
    original numbers assigned when a volume was first written; correcting a
    volume never renumbers a record.

The :mod:`bitstring.temperature` module stores a temperature log as a bitstream
of records. A *delta* record holds the change in a running cumulative
temperature as an unsigned exponential-Golomb code (the ``ue`` dtype), while an
*absolute* report resets the cumulative value back to a known baseline using a
fixed-width unsigned field. A one-bit marker distinguishes the two kinds, and
zero padding closes the stream up to a configurable alignment boundary.

The module answers two distinct needs:

* reading an old, frozen volume exactly as it was, including queries opened
  before a correction; and
* applying a correction to one delta to produce a new, separately readable
  volume with an exact mapping between the old and new bit positions.

Formats
-------

.. class:: ShiftFormat(absolute_width, alignment, pad_deltas=False, align_every=None)

    Describes the format in force for a shift. *absolute_width* is the bit
    width of an absolute report's value field and *alignment* is the boundary,
    in bits, that padding closes up to. An absolute report is always padded to
    the boundary. Delta records are packed tightly by default; pass
    ``pad_deltas=True`` to pad after every delta, or *align_every* to pad only
    after every Nth delta.

::

    >>> from bitstring.temperature import ShiftFormat, TemperatureVolume, CorrectionOrder, correct
    >>> fmt = ShiftFormat(absolute_width=3, alignment=8, pad_deltas=False)

Building and parsing
--------------------

.. class:: TemperatureVolume

    Build a volume from ``(kind, value)`` pairs, where *kind* is ``'delta'`` or
    ``'absolute'``::

        >>> volume = TemperatureVolume.build(
        ...     fmt,
        ...     [('delta', 0), ('delta', 2), ('delta', 1),
        ...      ('absolute', 6), ('delta', 2), ('delta', 1)])
        >>> volume.parsed.readings()
        [0, 2, 3, 6, 8, 9]

    Each parsed :class:`Record` carries its original record number and its bit
    positions: ``start`` at the marker, ``body_start``/``body_end`` around the
    value code and ``end`` after the closing padding, together with the
    cumulative reading in force after it::

        >>> record = volume.parsed.record(0)
        >>> record.start, record.body_start, record.body_end, record.cumulative
        (0, 1, 2, 0)

    An existing bitstring is read with :meth:`TemperatureVolume.parse`. If it
    ends part-way through a record, the complete records are still parsed and
    the leftover bits are reported as an un-numbered tail rather than being
    treated as a reopenable record.

Correcting a delta
------------------

.. class:: CorrectionOrder(record_number, new_delta)

    Corrects one delta, addressed by its original record number. Correcting a
    delta of 0 changes its code from the one-bit ``1`` to the three-bit
    ``010``, so following bits shift until an alignment absorbs the difference.

::

    >>> result = correct(volume, CorrectionOrder(record_number=0, new_delta=1))

The old volume is untouched. The result is a new readable volume plus the
proof of how the two line up:

* :attr:`CorrectionResult.new_volume` decodes normally with a :class:`Reader`.
* :attr:`CorrectionResult.mappings` gives, per original record number, the old
  and new whole-record and body positions and both cumulative values.
* :attr:`CorrectionResult.readings_changed` is the exact range of operator
  readings that change; :attr:`CorrectionResult.positions_shifted` is the range
  whose bit position moves. The two ranges can end at different records.
* :attr:`CorrectionResult.absolutes_passed` lists the absolute reports crossed.
* :meth:`CorrectionResult.report` prints the correction sheet.

::

    >>> result.new_volume.parsed.readings()
    [1, 3, 4, 6, 8, 9]
    >>> result.mapping_for(3).new_start - volume.parsed.record(3).start
    2
    >>> result.reuse_from_record
    4
    >>> print(result.report())                       # doctest: +SKIP

A position and the cumulative value can re-converge at different records: an
intermediate alignment can absorb a position shift while the cumulative value
only settles at a later absolute report. A suffix is therefore copied verbatim
only once its position, its format and its cumulative state have *all* been
confirmed again, so a local correction in a long volume never re-decodes the
confirmed tail. Neither matching starts alone nor matching values alone stop
the review.

Legacy queries
--------------

A query opened before a correction captures the original record number, the
original bit section and the reading the duty officer was given. It keeps
answering that old reading after the correction, while the new volume answers
the same record number at its new section::

    >>> query = volume.open_query(2)
    >>> query.record_number, query.old_start, query.old_end, query.reading
    (2, 6, 10, 3)
