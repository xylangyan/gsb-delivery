unicodecsv
==========

The unicodecsv is a drop-in replacement for Python 2.7's csv module which supports unicode strings without a hassle.  Supported versions are python 2.6, 2.7, 3.3, 3.4, 3.5, and pypy 2.4.0.

More fully
----------

Python 2's csv module doesn't easily deal with unicode strings, leading to the dreaded "'ascii' codec can't encode characters in position ..." exception.

You can work around it by encoding everything just before calling write (or just after read), but why not add support to the serializer?

.. code-block:: pycon

   >>> import unicodecsv as csv
   >>> from io import BytesIO
   >>> f = BytesIO()
   >>> w = csv.writer(f, encoding='utf-8')
   >>> _ = w.writerow((u'é', u'ñ'))
   >>> _ = f.seek(0)
   >>> r = csv.reader(f, encoding='utf-8')
   >>> next(r) == [u'é', u'ñ']
   True

Note that unicodecsv expects a bytestream, not unicode -- so there's no need to use `codecs.open` or similar wrappers.  Plain `open(..., 'rb')` will do.

(Version 0.14.0 dropped support for python 2.6, but 0.14.1 added it back.  See c0b7655248c4249 for the mistaken, breaking change.)

Inspection-table ``note`` swap (GSB1109-PERSONAL-62513)
--------------------------------------------------------

The ``note_swap`` package adds the repair-side rearrangement for inspection
tables that contain two same-named ``note`` columns (device occurrence first,
manual occurrence second).  It classifies every source cell into explicit
clear (raw ``""``), present-but-blank (empty slot between delimiters) and
physically missing (row too short), gates delivery on two CSV read ports
(the byte-exact block scanner and ``unicodecsv`` with
``skipinitialspace=True``), supports the single customer-selected legacy
marker (``?`` or `` ?``) plus original-writing locks, and writes a provenance
archive (byte-exact source copy, per-record byte spans in ``records.jsonl``,
defect/blocker JSONL, manifest and a read-back report) alongside an ordinary
readable ``swapped.csv``.  Processing is streaming with bounded memory and
block-size/parallel invariance; the product is published atomically and a
review-held batch leaves no half product.

See ``NOTE_SWAP.md`` for the full contract and examples.

.. code-block:: python

   from note_swap import process_batch

   report = process_batch('inspection.csv', 'archive/run1', marker='?')
   assert report.status == 'ready'

Command line:

.. code-block:: bash

   python -m note_swap process inspection.csv --archive arch/run1 --marker '?'
   python -m note_swap verify arch/run1
   python -m note_swap locate arch/run1 --defect D000001

Tests:

.. code-block:: bash

   .venv/bin/python -m pytest tests/ -q

