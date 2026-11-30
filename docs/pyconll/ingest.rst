Ingestion records
=================

The ``pyconll.ingest`` module builds records for search ingestion. The ordinary readers expose the
annotation columns exactly as written in the CoNLL-U file. Those columns do not reconstruct the
sentence text: multiword tokens cover two ordinary word numbers with one surface form, empty nodes
have no surface text, and Unicode normalization can change string length.

An ingestion record is opt-in. Loading or re-reading a sentence with ``conllu`` or ``fast_conllu``
does not build an index and does not change any token annotations.

Building a record
-----------------

.. code:: python

    from pyconll.conllu import conllu
    from pyconll.ingest import ingest_sentence

    sentence = conllu.parse_sentence(source)
    record = ingest_sentence(sentence)

    # Equivalent convenience method
    record = sentence.to_ingest()

    # Or for a whole corpus
    from pyconll.ingest import ingest_corpus, iter_ingest
    records = ingest_corpus(conllu.iter_from_file("train.conllu"))

Original text and bytes
-----------------------
``record.text`` is always the exact ``# text`` metadata value. ``record.text_bytes`` is its UTF-8
encoding. Neither value is rebuilt from token forms.

.. code:: python

    assert record.text == sentence.meta["text"]
    assert record.text_bytes == record.text.encode("utf-8")

Token records
-------------
``record.records`` has one :class:`~pyconll.ingest.TokenRecord` per token line, in file order. A
record has a ``token_id``, a ``kind`` of ``"word"``, ``"multiword"``, or ``"empty_node"``, an
optional ``span``, and the covered ordinary ``word_ids``.

.. code:: python

    record.record("2-3")       # exact token id
    record.word_record(2)      # ordinary word number
    record.surface_span(2)     # shared or direct surface span

For a contraction such as ``2-3 du`` with ordinary words ``2`` and ``3``, the multiword record and
both word records share one span. ``surface_owner`` on the word records names the multiword id.
``record.surface_spans()`` returns each distinct original span once, so the bytes are not delivered
twice. ``record.word_ids_in_span(span)`` returns ``(2, 3)``: the actual ordinary word numbers
covering that surface occurrence.

Empty nodes such as ``4.1`` have ``span is None`` and no ordinary word ids. Their record still
keeps the parsed annotation object, but it contributes no surface bytes.

Lookups
-------
The three lookups are intentionally separate:

- ``record.text_bytes`` / ``record.original_bytes`` - the original sentence bytes.
- ``record.find(query)`` / ``record.find_all(query)`` - normalized search positions mapped back to
  original spans.
- ``record.word_record(n)`` / ``record.records_for_word(n)`` - the actual ordinary word number and
  its untouched annotation columns.

.. code:: python

    match = record.find("du")
    assert match is not None
    assert record.word_ids_in_span(match.span) == (2, 3)
    assert record.word_record(2).lemma == "de"

Surface spans
-------------
A :class:`~pyconll.ingest.SurfaceSpan` is a half-open range in the original text:

- ``char_start`` / ``char_end`` index the original ``str``.
- ``byte_start`` / ``byte_end`` index its UTF-8 bytes.
- ``text`` is the exact original substring.

.. code:: python

    span = record.record("4").span
    original = record.text_bytes[span.byte_start : span.byte_end]
    assert original == span.text.encode("utf-8")

Searching normalized text
-------------------------
``record.search`` is a :class:`~pyconll.ingest.SearchIndex`, NFC by default. The normalized string
may have a different length from the original.

.. code:: python

    match = record.find("café")
    assert match is not None

    # Correct: use the original span.
    original = record.text_bytes[match.byte_start : match.byte_end]

    # Wrong: normalized offsets are not original offsets when lengths differ.
    # record.text[match.start : match.end]

Matching is cluster aware. Searching for a composed character maps back to the complete original
cluster, including combining marks, instead of slicing an unrelated character at the same numeric
position. ``record.words_for_match(match)`` and ``record.word_ids_at_byte(offset)`` report the
actual ordinary word numbers at that position.

Conflicts
---------
If the comment text and token forms disagree, the record does not invent a word. The original text
stays intact, and ``record.conflicts`` lists the problematic places with their original byte ranges.
``record.record(token_id).span`` is ``None`` when that annotation could not be aligned. A
zero-length conflict span marks a missing surface occurrence.

.. code:: python

    for conflict in record.conflicts:
        print(conflict.kind, conflict.text, conflict.byte_range)

    assert record.text == sentence.meta["text"]

API
---
.. automodule:: pyconll.ingest
    :members: SentenceIngest, TokenRecord, SurfaceSpan, Conflict, SearchIndex, SearchMatch
    :special-members: __len__
