analysis
===================================

The ``analysis`` module implements joint morphological analysis tables that accompany a CoNLL-U
corpus. pyconll reads the FEATS column of a token as independent value sets per feature, so
multiplying those sets out suggests feature pairings that were never actually approved. A joint
analysis table records, per participating ordinary token, the exact approved analysis tuples, and
resolves them against a shared registry of feature groups.

Overview
----------------------------------

The analysis module provides:

- ``AnalysisOrder`` - The input: registered feature groups with costs, plus each token's approved
  analyses and claimable groups.
- ``solve()`` - Picks the cheapest set of actually shared groups that exactly covers every token's
  approved analyses, breaking ties by the registered group ids.
- ``AnalysisTable`` - The solved table, serializable to JSON and readable alongside the original
  corpus, which keeps its original forms, lemmas, basic edges, DEPS, and empty nodes.
- ``CorpusAnalysis`` - An overlay of a table on a pyconll-parsed corpus, reporting per token the
  truly legal combos with their original FEATS positions, and per group which analyses it carries
  too many of or misses.

Each feature group lists allowed values for several features in columns, read as their full
Cartesian product. A token claims whichever groups union exactly to its approved analyses, and a
group claimed by several tokens is only paid for once.

Usage
----------------------------------

.. code:: python

    from pyconll.analysis import AnalysisOrder, solve
    from pyconll.conllu import conllu

    order = AnalysisOrder()
    order.register_group("X", {"Case": ["Nom"], "Number": ["Sing"]}, 2)
    order.register_group("Y", {"Case": ["Acc"], "Number": ["Plur"]}, 2)
    order.add_word(
        "case-number-1",
        "1",
        approved=[
            {"Case": "Nom", "Number": "Sing"},
            {"Case": "Acc", "Number": "Plur"},
        ],
        groups=["X", "Y"],
    )

    table = solve(order)
    table.dump("analysis_table.json")

    sentences = conllu.load_from_file("old_table.conllu")
    corpus = table.attach(sentences)
    report = corpus.report("case-number-1", "1")
    for combo in report.legal:
        print(dict(combo.analysis))

API
----------------------------------
.. automodule:: pyconll.analysis
    :members:
    :special-members:
    :exclude-members: __dict__, __weakref__
