.. highlight:: python

Redacted Copies
===============

``dbfread.redact`` creates a new DBF/FPT pair from a read-only Visual FoxPro
pair.  The source files are never modified.  Only approved memo pointers in
the main table change; every other DBF byte is copied as-is.  The memo file is
rebuilt with only the approved contents, fixed signed regions, and zero-filled
unused space.

The handover manifest is a JSON document.  It can also be supplied as a
Python mapping or as a :class:`dbfread.redact.Manifest` object.


Example
-------

.. code-block:: python

    from dbfread.redact import redact

    report = redact('handover.json')

    for item in report['items']:
        print(item['row'], item['field'], item['original_block'],
              item['copy_block'], item['block_range'])

Command line use validates the same plan and writes the report::

    python -m dbfread.redact handover.json --out-dir delivered

Use ``--plan`` to validate without writing DBF or FPT files.


Manifest
--------

``limits``
  ``block_size`` is the FPT block size; ``total_blocks`` is the maximum
  number of blocks allowed by the import checklist.  ``header_blocks`` is
  the number of reserved blocks at the start of the memo file (8 for an
  8-block, 512-byte header).

``dbf`` and ``fpt``
  Source paths.  Relative paths are resolved against the manifest file.
  ``--dbf`` and ``--fpt`` override them.

``cells``
  A list of approved cells.  ``row`` is the 1-based physical row in the
  main table; deleted rows count.  ``field`` is the memo field name.  The
  action is one of:

  ``replace``
    Supply ``text``.  It is encoded in the main table code page and must
    round-trip exactly.

  ``clear``
    Write a zero memo pointer, so the cell has no memo.

  ``preserve``
    Keep the original memo.  ``block`` is its locked original block.  A
    shared original block may have one preserved cell and any number of
    redacted cells; the preserved cell keeps the original block.

``signed_regions``
  Fixed byte ranges, given as ``start_block`` plus ``block_count`` or
  ``block_count``/``byte_length``.  The bytes are copied verbatim and may
  not be used by memo allocation.  Optional ``fingerprint`` (for example
  ``{"sha256": "..."}``) verifies them before output.

``encoding_certificates``
  Confirmed source encodings for preserved text: ``file``, ``block``,
  ``encoding``, and optionally ``fingerprint``/``sha256`` of the original
  payload.  Without a certificate the main table code page is used.


Layout rules
------------

Each distinct memo payload occupies one contiguous run of blocks, including
its 8-byte memo header.  The allocator searches all free runs and all memo
orders; it does not simply place memos in manifest order.  It refuses only
when no legal assignment exists.  A refusal report includes the free runs,
the best partial placement, and a smallest set of mutually incompatible
memos.

Important: a memo that is preserved keeps its original block.  A cell that
shared that block but is being redacted receives its own approved copy of the
value.  This is why the first example's row 1 gets a new block while row 7
continues to read the original at block 8.


Audit report
------------

Each item contains ``row``, ``field``, ``action``, ``original_block``,
``copy_block``, ``allocated_blocks``, ``block_range``, ``byte_offset``,
``byte_end``, and the approved ``text``.  ``locked_items`` repeats the
preserved cells.  ``signed_regions`` lists the copied signed ranges and
``capacity`` lists the free runs and total demand.

Both output files are written through temporary files and published only
after the copy passes verification.  If planning or verification fails, no
DBF or FPT is published.
