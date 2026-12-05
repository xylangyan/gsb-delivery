archive (iXBRL continuation archive console)
============================================

The :mod:`xbrl.archive` module is an opt-in reading mode for the archive desk
(档案台).  It answers questions about the **full plain-text content of a
``nonNumeric`` fact across iXBRL ``continuedAt`` chains inside one signed
release version (签版)** without touching the existing XBRL/iXBRL parsing
entry points.

For every registered version it provides:

* the total number of Unicode code points of a fact's complete text
  (:meth:`xbrl.archive.Archive.length`);
* the content of a half-open code-point window ``[start, end)`` together with
  the per-piece original locations (:meth:`xbrl.archive.Archive.window`),
  including the source file identity (resolved path and SHA-256) and the
  actual byte range in the immutable original bytes;
* the assembled full text (:meth:`xbrl.archive.Archive.text`).

Counting rules follow a normal XML parse: inline tags such as ``<em>`` and
``<b>`` occupy zero characters while their text is counted in document order;
the whole content of an ``ix:exclude`` subtree is skipped; positions are code
points of the parsed text.  XML escapes may span several original bytes
(``&amp;`` is five bytes for one code point, ``&#x5df1;`` is eight), and the
reported byte ranges cover the raw reference bytes of the counted characters.

A registration manifest (登记清单) is a JSON object describing one signed
version: the admitted original files (原片), the optional explicit fact/node
bindings and the connection group (连接) of continuation edges.  A manifest
that carries ``base`` is an atomic correction slip: its edge group is applied
on top of the named signed version to issue a new immutable version.  Each
version keeps its own edge table, so switching ``A -> K, B -> M`` to
``A -> M, B -> K`` changes provenance while the fact's text, length and
windows stay identical; the old version still resolves the old originals.

The reader parses each original file at most once (keyed by resolved file
identity, so two different files with identical text remain distinct
sources) and caches per-fact chain indices; small windows in long appendices
only touch the intersecting runs.  Graph faults raise structured errors that
name the owed original edge:

* :class:`xbrl.archive.ContinuationOccupiedError` — a continuation id is
  claimed by more than one predecessor (续接重占), e.g. a one-line correction
  slip applied to a paired swap; the rejected slip never replaces the base
  version;
* :class:`xbrl.archive.ContinuationCycleError` — the fact's chain loops, with
  the cycle path and closing edge;
* :class:`xbrl.archive.MissingOriginalError` — an edge targets a continuation
  or original that is not registered/authorized in the version (or a file
  cannot be read), including the edge ``(from, to)`` and the ids defined in
  other versions when the same id coincides across releases.

The built-in canonical scenario from the task brief (facts ``F``/``G``, heads
``A``/``B``, originals ``K``/``M`` containing ``己庚辛``, and the opening
``甲<em><b>乙</b>丙</em>丁<ix:exclude>隐</ix:exclude>戊``) is executable
without any external data::

    python -m xbrl.archive demo

File-driven window queries print JSON::

    python -m xbrl.archive query manifest-v1.json v1-old F 4 7

The accompanying test suite encodes the same scenario and the fault and
performance contracts in ``tests/test_archive_continuation.py``.

Parameters
----------

.. autoclass:: xbrl.archive::Archive
    :members:

.. autoclass:: xbrl.archive::WindowResult
    :members:

.. autoclass:: xbrl.archive::Piece
    :members:

.. autoclass:: xbrl.archive::SourceLocation
    :members:

.. autoclass:: xbrl.archive::FactView
    :members:

.. autoclass:: xbrl.archive::ArchiveError
    :members:

.. autoclass:: xbrl.archive::ContinuationOccupiedError
    :members:

.. autoclass:: xbrl.archive::ContinuationCycleError
    :members:

.. autoclass:: xbrl.archive::MissingOriginalError
    :members:
