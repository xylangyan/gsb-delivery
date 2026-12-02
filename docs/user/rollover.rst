.. _rollover:

HTML Encoding Rollover
======================

The optional **rollover** entry point (``charset_normalizer.rollover`` and the
``rollover`` command) converts locally circulated HTML pages for two reading
stations at once. It is separate from the ordinary detection and normalize
entries, which keep their historical behaviour.

The source encoding is never guessed: the correct originating encoding is
attached to the batch by the delivery note and passed as ``source_encoding``.

The two reading stations
------------------------

Each finished page is re-read with the declaration the station actually finds
in the produced bytes:

- The **normalizer station** uses Charset Normalizer's existing declaration
  lookup, :func:`charset_normalizer.utils.any_specified_encoding`, over the
  first zone. That lookup also sees a legacy declaration left in a page-top
  HTML comment.
- The **head-meta station** only considers the first real
  ``<meta charset>`` inside ``<head>``. HTML comments are masked before
  scanning, so a commented-out declaration is ignored.

A candidate target is accepted only when both stations find an encoding
equivalent to the target (same Python codec, e.g. ``windows-1252`` and
``cp1252``) and both recover the exact original body, character for character.

Rules enforced while building a volume
--------------------------------------

- The body is carried over one character at a time with strict codecs. An
  encoding that cannot represent a character (for example ``€`` in
  ISO-8859-1) rejects the candidate and reports the character, codepoint and
  the original source byte (``€`` is ``0x80`` in Windows-1252). A ``?``
  replacement or entity rewriting is never used to bypass a limit.
- Only the declaration sites selected by ``modifiable_declarations`` are
  relabelled (by default the first real head meta charset). The new label is
  the target spelling, and equivalence is checked through codec aliases.
- Regions listed in ``protected_regions`` are spliced back as their original
  bytes and verified unchanged in the product (for example the legacy
  page-top comment, including its hyphens and letter case).
- Targets are tried in the given order. The first acceptable candidate is the
  only volume that gets published; failed trials never write output files.
- When every allowed target is incompatible, the returned
  :class:`~charset_normalizer.rollover.RolloverResult` carries one
  :class:`~charset_normalizer.rollover.CandidateAttempt` per target with the
  rejection stage (``encode``, ``declaration_equivalence``,
  ``station_normalizer``, ``station_head_meta``, ``body_identity`` or
  ``protected``) and structured details naming the offending byte,
  declaration or body difference.

Python API
----------

.. code-block:: python

    from charset_normalizer.rollover import rollover

    page = (
        b"<!-- charset=windows-1252 -->\n"
        b"<head><meta charset=windows-1252></head>\n"
        b"<body><p>\x80</p></body>\n"
    )

    result = rollover(
        page,
        source_encoding="windows-1252",          # from the delivery note
        target_encodings=["utf-8", "iso-8859-1", "windows-1252"],
        protected_regions=[b"<!-- charset=windows-1252 -->"],
        output_path="out/published.html",
    )

    if result.ok:
        print(result.selected_target, result.data)
    else:
        print(result.message)        # per-candidate incompatibility report
        report = result.to_report()  # JSON-serializable evidence

In the worked example above, the UTF-8 trial relabels only the meta and makes
the head-meta station read ``€`` correctly, but the normalizer station still
finds the frozen comment declaration ``windows-1252`` and decodes the UTF-8
body as mojibake, so that trial is rejected. ISO-8859-1 cannot encode ``€``.
The ordered batch therefore publishes the Windows-1252 volume with the comment
kept byte-for-byte; the product equals the original bytes. Removing the last
``windows-1252`` permission leaves no acceptable candidate and no output is
written.

``protected_regions`` accepts :class:`~charset_normalizer.rollover.Region`
objects, ``(start, end)`` byte spans, raw ``bytes``/``str`` literals (every
occurrence is protected), the selector ``"comments"`` (all HTML comments),
or an iterable of those. ``modifiable_declarations`` accepts
``"first-head-meta"`` (default), ``"all-head-meta"``, ``"none"``, a site index,
a :class:`~charset_normalizer.rollover.DeclarationSite`, a value span, a
declaration label or a callable selecting sites.

Use :func:`~charset_normalizer.rollover.rollover_file` for path-based batches
(naming the published file ``<stem>.<target><ext>`` next to the source or in
``output_dir``), or :func:`~charset_normalizer.rollover.rollover_or_raise` to
get a :class:`~charset_normalizer.rollover.RolloverError` when no candidate
qualifies.

Command line
------------

The ``rollover`` console script (also runnable as
``python -m charset_normalizer.cli.rollover``) exposes the same workflow:

.. code-block:: console

    rollover page.html \
        --source-encoding windows-1252 \
        --targets utf-8,iso-8859-1,windows-1252 \
        --protect 'literal:<!-- charset=windows-1252 -->' \
        --output published.html \
        --report rollover-report.json

Protection specs are repeatable: ``--protect comments`` freezes every HTML
comment, ``--protect literal:TEXT`` protects a literal marker,
``--protect span:START:END`` protects byte offsets and
``--protect bytes-hex:HEX`` protects raw bytes. Use ``--output-dir DIR`` for
batches, ``--stdout`` for the winning bytes, and ``--json`` for the structured
report. Exit status is ``0`` when every input was published, ``3`` when all
allowed targets were incompatible (the report explains why), and ``2`` for
usage or I/O errors.

The repository ships a repeatable acceptance script and pytest coverage for
the scenario above and for an interference-free UTF-8 short page with a
protected comment:

.. code-block:: console

    .venv/bin/python scripts/acceptance_rollover.py
    .venv/bin/python -m pytest tests/test_rollover.py -q
