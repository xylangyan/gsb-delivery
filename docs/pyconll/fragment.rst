fragment
===================================

The ``fragment`` module reviews a CoNLL-U sentence fragment (a slice of a source sentence) against
an approved work order. It reconstructs the fragment's enhanced dependencies (``DEPS``) from the
approved original rather than trusting the incoming slice.

Overview
----------------------------------

A fragment may come from a source version other than the version named in the ticket. Different
versions can display the same sentence id, token positions, punctuation, and empty node numbers
while carrying different annotations. Review therefore has three inputs:

- ``Ticket`` - the approved work order: the approved source version, the approved tokenization,
  and the approved original enhanced dependency relations.
- the approved original sentence - the sentence from the ticket's version, used as the authority
  for which relations actually exist and in what word order the retained tokens must appear.
- the candidate fragment - the slice under review, whose relations and forms are not trusted.

Outcomes
----------------------------------

Each approved relation receives one ``RelationStatus``:

- ``INCLUDED`` - the relation exists in the approved original and both endpoints are retained. It
  is the only status written to the fragment's ``DEPS``.
- ``EXTERNAL`` - the relation exists in the approved original and an endpoint is outside the
  fragment. The decision retains the target's original form as out-of-fragment evidence, but is
  not a connection in the fragment.
- ``PENDING`` - the source or target cannot be confirmed against the ticket. The decision is
  recorded for later review, but is not a connection in the fragment.
- ``DROPPED`` - the incoming slice claimed a relation which the ticket does not approve or which
  the approved original does not contain.

``Fragment.included``, ``Fragment.external``, ``Fragment.pending``, and ``Fragment.dropped`` expose
the decisions in each category, and ``Fragment.deps`` exposes the reviewed ``DEPS`` mapping.

Example
----------------------------------

.. code:: python

    from pyconll.conllu import conllu
    from pyconll.fragment import FragmentReviewer, Ticket

    original = conllu.parse_sentence(approved_text)
    ticket = Ticket.from_sentence(original, version="approved")

    reviewer = FragmentReviewer({"approved": "approved.conllu"}, ticket)
    reviewed = reviewer.review(conllu.parse_sentence(fragment_text))

    for decision in reviewed.external:
        print("outside the slice:", decision.dependent_id, decision.head_id, decision.head_form)

    for gap in reviewed.range_gaps:
        print("original range:", gap.range_id, "missing:", gap.missing)

    print(reviewed.serialize())

The reviewed fragment can be re-checked from the original empty nodes and word order because
``Fragment.issues`` reports ordering mismatches, empty nodes without their base token, forms which
differ from the approved tokenization, and multiword ranges whose members or word order do not
match the approved source. Each retained token keeps its original empty node id and the approved
forms.

Lazy corpus windows
----------------------------------

``CorpusWindow`` indexes only the source version a ``Ticket`` selects. A file source is indexed by
sentence id to byte offsets, and loading a sentence parses only that sentence's block.
``CorpusWindow.window`` loads only the requested adjacent boundaries. Other versions in the
mapping are never opened, so growing unselected corpora does not increase the read volume.

.. code:: python

    from pyconll.fragment import CorpusWindow, FragmentReviewer

    window = CorpusWindow({"approved": "approved.conllu", "other": "other.conllu"})
    reviewer = FragmentReviewer(window, ticket)
    reviewed = reviewer.review(candidate)

    print(window.stats.versions_opened)   # {'approved'}
    print(window.stats.sentences_loaded)  # the direct target and boundaries only

A later source version which happens to show the same numbering cannot change an earlier review:
``FragmentReviewer`` caches reviewed fragments by the ticket fingerprint and the candidate content,
and returns the same snapshot on repeated review.

API
----------------------------------
.. automodule:: pyconll.fragment
    :members:
    :exclude-members: __dict__, __weakref__
