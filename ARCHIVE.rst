HdrHistogram log-slice archive (GSB1109-PERSONAL-59970)
=======================================================

The ``hdrh.archive`` module layers a queryable archive over several
instruments' HdrHistogram log slices.  Every slice remains a standalone log
readable by ``hdrh.log.HistogramLogReader``; the archive adds a prescanned
catalog, sparse checkpoints, absolute/relative window queries, original
slice/line provenance, signed receipts and versioned base-time corrections.

Time coordinates are seconds in the log text, exactly as
``HistogramLogReader`` uses them; histogram stamps stay in milliseconds.

Concepts
--------

* **Slice** -- one original ``*.log`` file (or one byte range inside one
  concatenated byte archive).  Its identity binds ``slice id`` + SHA-256 of
  the slice bytes + size.
* **Catalog** -- one prescan pass per slice records the first explicit
  ``#[StartTime:]`` (the fixed anchor for slice-relative time), every
  ``#[BaseTime:]`` declaration, the reader-derived fallback base, line/interval
  counts and the native absolute/relative start ranges.  Payloads are **not**
  decoded during prescan.
* **Checkpoint** -- a sparse line boundary holding a snapshot of the reader
  parser state (``start_time_sec`` / ``observed_start_time`` /
  ``base_time_sec`` / ``observed_base_time`` plus the latest explicit base)
  and the segment's absolute/relative start ranges.  A checkpoint is emitted
  at line 1, at every StartTime/BaseTime header line (so one can sit exactly
  on a BaseTime rewrite with the first data row after it), and every
  ``checkpoint_stride`` interval rows.
* **Query** -- inclusive start-point window ``[lo, hi]`` like the real
  reader; ``absolute=True`` compares ``raw_line_time + effective_base``,
  ``absolute=False`` compares ``absolute - first_explicit_StartTime``.
  Only checkpoint segments whose ranges touch the window are read; only
  matching payloads are decoded.
* **Hit / receipt** -- each hit carries the decoded histogram, absolute and
  half-open relative intervals, original slice id, 1-based line number,
  byte offset of the line, the base used and its source
  (``explicit`` / ``catalog_default`` / ``deduced``), the catalog version and
  an HMAC-signed receipt token that reopens the exact line and keeps the
  version's interpretation.
* **Corrections / versions** -- a catalog revision is a full snapshot of
  per-slice directory default bases.  A default base applies **only** to
  slices with no genuinely explicit in-file BaseTime; a correction can
  replace it or withdraw it (falling back to the real reader's one-year
  deduction).  Old versions stay queryable and old receipts keep their
  original base.  The checkpoint routing cache is keyed by slice content
  hash + line + offset + policy digest, so a correction never reuses a stale
  base; receipts verify the slice hash and the exact line hash/position.

Quick start
-----------

Build the required fixtures (two short slices 甲/乙 plus the StartTime-only
丙, a BaseTime-reset pair and a long daily slice), the concatenated byte
archive, run all 43 acceptance checks and write
``fixtures/gsb59970/ACCEPTANCE_REPORT.txt``::

    .venv/bin/python examples/archive_acceptance.py

Library use::

    from hdrh.archive import LogArchive

    archive = LogArchive.from_log_files(
        ["jia.log", "yi.log", "bing.log"],
        slice_ids=["jia", "yi", "bing"],
        receipt_key=b"any-stable-secret")

    # Absolute start window [93, 99]: 甲 (start 104) is out, 乙 (start 94) hits.
    result = archive.query(93, 99, absolute=True)
    for hit in result:
        print(hit.slice_id, hit.line_number,
              hit.abs_start_sec, hit.abs_end_sec,
              hit.rel_start_sec, hit.rel_end_sec,
              hit.base_time_sec, hit.base_source)

    # Equal relative coordinates across different slices.
    archive.query_relative(4, 4)

    # Reopen a submitted record by its signed receipt, or by slice + line.
    again = archive.reopen_receipt(hit.token)
    again = archive.reopen_line("jia", 5)

    # Directory default-base correction for a slice without explicit BaseTime.
    archive.apply_correction({"daily-alpha": 1700001000.0},
                             note="replace directory default")
    archive.query(1700001003, 1700001005, slice_ids=["daily-alpha"])
    archive.query(1700000003, 1700000005, version_id="v1",
                  slice_ids=["daily-alpha"])  # old signed version

Byte archive::

    archive = LogArchive.build_byte_archive("archive/gsb.bin",
                                            ["yi.log", "jia.log", "bing.log"],
                                            slice_ids=["yi", "jia", "bing"])
    archive.save_catalog_sidecar("archive/gsb.bin")
    reopened = LogArchive.open_byte_archive("archive/gsb.bin",
                                            receipt_key=key)

CLI::

    .venv/bin/python -m hdrh.archive query fixtures/gsb59970/slices/yi.log 93 99
    .venv/bin/python -m hdrh.archive query fixtures/gsb59970/archive/gsb-59970.bin 93 99

Tests
-----

``test/test_archive.py`` encodes every numeric and structural acceptance
rule (14 tests).  The original suite remains green::

    .venv/bin/python -m pytest test/ -q

Reference truth
---------------

``hdrh.archive.sequential_truth(path)`` drives the untouched
``HistogramLogReader`` from the slice head through a line-counting wrapper
and returns original line numbers, byte offsets and windows; the acceptance
script cross-checks the checkpoint-driven archive results against it,
including the two rows with identical raw start 4 on either side of a
BaseTime rewrite.
