SCC Review Windows
=================

The ``pycaption.review`` subsystem assembles overlapping **SCC review
tracks** against an inbound delivery manifest (``来件清单``) and produces a
reopenable review window containing the actual text, CEA-608 screen position
(row/column), styles and the original-track provenance of every visible line.

It is built for the situation where two SCC review tracks cover the same
program segment: a high-priority track may have explicitly cleared the
screen (``EDM``), while a later fragment was delivered without confirmed
receipt.  Naive trimming from the middle of a roll-up used to show blank
screens or borrow captions from an unrelated original-broadcast track; this
module reconstructs the exact screen state at every window boundary and
keeps every result attributable to a manifest track and reel.

Concepts
--------

* **Manifest** — per track: ``priority``, program ``offset_us``
  (``program_us = scc_local_us + offset_us``), proven coverage intervals with
  a ``confirmed`` flag, and reels/volumes (SCC files) with their own
  coverage.  The manifest indexes what arrived; the SCC files supply the
  events, text, positions and styles.
* **Replay** — a frame-accurate event scan plus a 15×32 cell screen model and
  roll-up window history.  ``state_at_local(t)`` replays the whole reel, so a
  window starting mid roll-up keeps the lines genuinely visible at the start
  (including the partial current row) and excludes rows that scrolled off.
* **Verdicts** for each coalesced segment:

  - ``content`` — the authoritative track shows captions;
  - ``active_clear`` (审阅本主动清空) — the authoritative confirmed track
    emitted an ``EDM`` whose validity still holds;
  - ``missing_material`` (审阅本缺料) — no confirmed coverage, or the
    authoritative fragment's receipt was not confirmed.

* **Clear validity** — every ``EDM`` becomes a :class:`~pycaption.review.model.ClearAudit`
  re-checkable from the track's own proven coverage and the next display
  event: ``valid_until = min(next_display_time, coverage_end)`` with a
  ``recheck`` reason (``valid``, ``bounded_by_coverage``,
  ``followed_by_display``, ``outside_coverage``,
  ``unconfirmed_coverage``).
* **Provenance disambiguation** — identical text on two tracks or in two
  screen regions yields separate :class:`~pycaption.review.model.TextOccurrence`
  values with the real ``track_id``, ``reel_id``, row and column.
* **Reel-scoped reads** — a request only opens reels whose declared coverage
  intersects it; a very narrow intersection never reads later unrelated
  volumes.

Manifest format
---------------

.. code-block:: json

   {
     "schema": "pycaption.review-manifest/1",
     "manifest_id": "example",
     "tracks": [
       {
         "track_id": "high-review",
         "label": "高优先审阅轨",
         "role": "review",
         "priority": 100,
         "offset_us": 0,
         "coverage": [
           {"start": "0s", "end": "14.5s", "confirmed": true},
           {"start": "16s", "end": "19s", "confirmed": false,
            "receipt": "fragment_not_confirmed"}
         ],
         "reels": [
           {"reel_id": "high-r1", "path": "reels/high-r1.scc",
            "coverage_us": ["0s", "14.5s"], "confirmed": true}
         ]
       }
     ]
   }

Times accept integer microseconds (fields named ``*_us``), floats as seconds,
and strings such as ``"12.5s"``, ``"250ms"`` or SCC timecodes
``"00:00:12;15"``.  Tracks with ``role: "original"`` are excluded by default
so original-broadcast captions are never borrowed into a review window; pass
``include_original=True`` (or ``--include-original``) to include them.

Python API
----------

.. code-block:: python

   from pycaption.review import (
       ReviewBook,
       build_review_window,
       export_srt,
       read_review_window,
   )

   book = ReviewBook.load("examples/review_window/manifest.json")
   window = book.build_window("7s", "20s")

   for segment in window.segments:
       print(segment.start_us, segment.verdict,
             segment.authoritative_track_id,
             [line.text for line in segment.lines])

   # Identical text in different regions resolves to the actual track.
   for occurrence in book.find_text("SAME CAPTION LINES", match="exact"):
       print(occurrence.track_id, occurrence.row, occurrence.column,
             occurrence.source.path, occurrence.source.scc_line)

   # Offset correction moves only intersection boundaries.
   corrected = book.build_window(
       "7s", "20s", offset_overrides={"low-review": 2_000_000}
   )

   # Tiling a segment and stitching reproduces one full build.
   tiled = book.build_segment(0, 20_000_000, tile_us=2_000_000)

   # Persist and reopen the window (JSON bundle + self-contained HTML).
   paths = build_review_window(
       "manifest.json", "7s", "20s", output_dir="out"
   )
   reopened = read_review_window("out/review-window.json")
   srt = export_srt(window)

The JSON window is the read-back contract: :meth:`ReviewWindow.load_json` /
:func:`read_review_window` reconstruct segments, clips, clear audits and
occurrences.  :func:`pycaption.review.artifacts.export_srt` serializes the
authoritative clips through pycaption's own SRT writer.

Command line
------------

.. code-block:: bash

   python -m pycaption.review build manifest.json --start 7s --end 20s --out out
   python -m pycaption.review find manifest.json --text "SAME CAPTION LINES" --exact --json
   python -m pycaption.review readback out/review-window.json
   python -m pycaption.review export out/review-window.json --format srt -o clips.srt
   python -m pycaption.review build manifest.json --tile 2s --out tiled-out

The ``build`` command writes ``review-window.json`` and a single offline
``review-window.html`` viewer (embedded data, no external resources).

Example and tests
-----------------

A complete generated scenario lives under
``examples/review_window/`` (see its ``README.md``); the behavior is pinned
by ``tests/test_review_window.py``.
