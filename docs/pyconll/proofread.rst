proofread
===================================

The ``proofread`` module verifies a whole batch of CoNLL-U sentences whose ordinary tokens have
missing basic ``HEAD`` values. It is meant for the review side of an export pipeline that writes a
companion proofreading table.

The table is keyed by the original sentence id and the original word id, never by a position in the
batch. For each hole it can record either allowed HEADs (no marker) or a template marker together
with the HEAD each candidate version of that marker selects at that slot. One marker uses one
version across the entire batch; the same version may point at different words in different
sentences.

A batch verifies when every sentence forms a tree over its ordinary tokens with exactly one root
and no cycles, using the marker versions, the allowed HEADs, and the HEADs already present in the
corpus. Multiword rows, empty nodes, existing HEADs, and DEPS are preserved and never rewritten.

.. code:: python

    from pyconll.conllu import conllu
    from pyconll.proofread import ProofreadTable, verify_batch

    sentences = conllu.load_from_file("batch.conllu")
    table = ProofreadTable.load("batch.proofread.json")
    result = verify_batch(table, sentences)

    for (sent_id, word_id), head in result.confirmed_heads().items():
        print(sent_id, word_id, head)

    for (sent_id, word_id), heads in result.ambiguous_slots().items():
        print(sent_id, word_id, heads)

Results
----------------------------------

``BatchResult.status(sent_id, word_id)`` returns a ``SlotStatus`` with the confirmed HEAD, if any,
and every HEAD that remains possible. ``BatchResult.witness_for(sent_id, word_id, head)`` returns a
``Witness``: one full-batch marker-version assignment and HEAD assignment that makes the candidate
valid. Witnesses are built on demand for the slot being reviewed, so the frontend never receives all
whole-batch completions.

``BatchResult.markers`` reports which versions of each marker occur in at least one completion.
``BatchResult.completions`` is populated only when a caller explicitly requests enumeration with
``max_completions``; this is never needed for confirmation and can grow exponentially.

An unsatisfiable batch has ``satisfiable == False`` and exposes no confirmed edges.
``BatchResult.confirmed_heads()`` returns an empty mapping in that case.

Conflicts
----------------------------------

When no completion exists, ``BatchResult.conflicts`` contains a ``Conflict`` whose ``items`` form a
deletion-minimal core: every item is necessary, and removing any one of them makes the remainder
satisfiable. Each item points back to the original sentence and word, its marker or allowed HEADs,
the candidate versions and HEADs, and any table provenance recorded on the rows. A reviewer can
therefore trace a conflict to the original corpus sentence and the original proofreading table.

Pins and rechecks
----------------------------------

A marker version that has been confirmed from an independent record can be recorded with
``ProofreadTable.pin`` before re-verifying. Pins are separate from ordinary candidate rows, so they
remain visible in conflict evidence. ``ProofreadTable.extend`` merges tables while retaining
contradictory rows rather than overwriting them.

Tables can be loaded from the JSON document written by the exporter, a JSON list of rows, a
delimited export with ``sent_id``, ``word_id``, ``marker``, ``version``, and ``head`` columns, a
path, or in-memory ``Candidate`` and ``SlotRule`` objects. ``ProofreadTable.to_json`` round-trips
the table.

API
----------------------------------
.. automodule:: pyconll.proofread
    :members:
