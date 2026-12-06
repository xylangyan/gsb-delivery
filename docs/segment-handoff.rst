.. _segment-handoff:

Segment claim handoff for NDJSON volumes
========================================

Quality inspection sometimes splits one immutable NDJSON **volume version**
into byte segments chosen by storage blocks and hands each segment to a
different worker.  A segment boundary can fall inside a CRLF pair, inside a
multi-byte UTF-8 character, or in the middle of a long record.  The
:mod:`simdjson.segments` module adds a claim-based handoff reader on top of
pysimdjson: records are parsed with :meth:`simdjson.Parser.parse`
(``recursive=True``) so workers receive native Python values together with
their provenance.

Ownership and provenance
------------------------

* A physical line is numbered from ``1`` over the original bytes, with CRLF
  and LF treated as one line ending.
* A non-empty record belongs to the segment that contains its first original
  byte (the line start).  The owning claim may read bytes beyond its assigned
  segment end to finish a record that started inside it.
* Every :class:`~simdjson.segments.Record` carries ``line`` (physical line
  number), ``span`` / ``start`` / ``end`` (the original half-open byte
  interval), ``volume_id`` (the volume version) and ``segment`` (the segment
  that processed it).
* Outcomes are ``value`` (including JSON ``null`` as ``value=None``),
  ``empty`` (blank or whitespace-only lines, confirmed without a value) and
  ``rejected`` (over-wide or invalid records with ``reason_code`` and
  ``reason``).  A rejection never stops later lines or segments.
* A UTF-8 BOM is accepted only at byte offset ``0`` of the whole volume; the
  same three bytes on any other line are rejected as ``unexpected_bom``.

Claims, confirmation and ordered publication
---------------------------------------------

Create a :class:`~simdjson.segments.Volume` from the original bytes and the
internal cut offsets (or explicit ``(start, end)`` segment ranges), then a
:class:`~simdjson.segments.SegmentHandoff` coordinator::

    from simdjson.segments import Volume, SegmentHandoff

    payload = open("records.ndjson", "rb").read()
    volume = Volume(payload, volume_id="batch-2026-12-07-v1",
                    boundaries=[block_end_1, block_end_2])
    handoff = SegmentHandoff(volume)

    claim = handoff.claim(segment_index=0, worker="worker-a")
    for record in claim:                 # iterating processes and acknowledges
        inspect(record.value, record.line, record.span, record.volume_id)

Workers may finish segments out of order.  :attr:`SegmentHandoff.published`
is the ordered output released only up to the longest contiguous prefix of
**confirmed** physical lines.  Confirmation is per actual line
(``claim.confirm(line_or_record)``); a segment re-claimed by another thread
only reprocesses lines that are not yet confirmed, and
:meth:`SegmentHandoff.merged_confirmed_ranges` merges the confirmed intervals.

The one-shot helpers :func:`~simdjson.segments.read_segment` and
:func:`~simdjson.segments.read_all_segments` cover the common single-worker
and parallel cases.

Signed continuation positions
-----------------------------

:meth:`SegmentHandoff.checkpoint` returns an HMAC-signed
:class:`~simdjson.segments.ResumeCheckpoint` naming the exact next physical
line and byte offset.  :meth:`SegmentHandoff.resume` verifies the signature
and binds the checkpoint to the volume version; an old claim token or
checkpoint presented to a new volume version raises
:class:`~simdjson.segments.StaleClaimError`.  Values already extracted from an
older version remain readable as ordinary Python objects with their original
provenance, and the publication order always traces each record to the
segment that processed it.
