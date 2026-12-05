python-snappy
=============

Python library for the snappy compression library from Google.
This library is distributed under the New BSD License
(https://opensource.org/license/bsd-3-clause).

Dependencies
============

* cramjam

* Supports Python >=3.8

Install
=======

Install it from PyPI:

::

  pip install python-snappy

Run tests
=========

::

  # run python snappy tests
  nosetest test_snappy.py

  # support for cffi backend
  nosetest test_snappy_cffi.py

Benchmarks
==========

See ``cramjam`` for speed tests.

Commandline usage
=================

You can invoke Python Snappy to compress or decompress files or streams from
the commandline after installation as follows

Compressing and decompressing a file:

::

  $ python -m snappy -c uncompressed_file compressed_file.snappy
  $ python -m snappy -d compressed_file.snappy uncompressed_file

Compressing and decompressing a stream:

::

  $ cat uncompressed_data | python -m snappy -c > compressed_data.snappy
  $ cat compressed_data.snappy | python -m snappy -d > uncompressed_data

You can get help by running

::

  $ python -m snappy --help


Reading members of a combined volume
====================================

A transfer machine may concatenate several independent, complete Snappy
members into one local volume and keep a registry of each member's exact
half-open byte interval ``[start, end)`` (without always recording the
format).  ``snappy`` provides a member-aware entry point that opens an
independent bounded cursor per approved interval and classifies every member
with the same auto-detection path used for ordinary files (``framed``,
``hadoop`` or ``raw``)::

  import snappy

  # One-shot: detect + fully decode one registered member.
  receipt = snappy.read_member(volume_path, start, end, member_id="C")
  print(receipt.format, receipt.body)
  for frame in receipt.frames:
      print(frame.kind, frame.input_range, frame.output_range)

  # Stateful workflow for interleaved receiving ports: probe first, pause,
  # work on another member, then resume from the detected position.
  reader_c = snappy.open_member(volume_path, c_start, c_end, member_id="C")
  reader_c.detect_format()          # runs the original auto path once
  receipt_b = snappy.read_member(volume_path, b_start, b_end, member_id="B")
  body_c = reader_c.read_all()      # resumes after C's detected header

  # Registry-backed ledger with independent cursors over one volume.
  ledger = snappy.build_ledger(volume_path, [
      {"id": "A", "start": a_start, "end": a_end},
      (b_start, b_end),
      ("C", c_start, c_end),
  ])
  receipts = ledger.read_all()
  ledger.audit_reads()              # any read outside an approved interval

Cursors never read outside their approved interval: format probes see the
member end as EOF, every read is logged as an absolute range, and multiple
cursors advance independently without seeking the physical volume back to
zero.  Each receipt records the finished body plus frame-accurate input
intervals (one record per framed chunk, Hadoop block or raw slice) and the
corresponding output intervals, so an output offset can be traced back to
its true source member.  Only complete, legal members are supported; an
extracted member slice (``snappy.extract_member(...)``) is itself a valid
input for the ordinary ``auto`` decompress path.  See
``test_members.py`` and ``verify_member_volume.py`` for the full
three-generator scenario.


Snappy - compression library from Google (c)
 https://google.github.io/snappy
