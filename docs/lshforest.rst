.. _minhash_lsh_forest:

MinHash LSH Forest
==================

:ref:`minhash_lsh` answers radius (threshold) queries; often what you
want instead is the **top-k** most similar sets. LSH Forest by Bawa et
al. (WWW 2005) is a general LSH data structure that supports top-k
queries, and :class:`datasketch.MinHashLSHForest` applies it to MinHash:
given the :ref:`minhash` sketch of a query set, it returns up to k keys
whose sets have **approximately** the highest Jaccard similarities to
the query.

The interface is similar to :class:`datasketch.MinHashLSH`, with one
important difference: after adding keys you must call the ``index``
method -- keys are not searchable until then.

.. code:: python

    from datasketch import MinHashLSHForest, MinHash

    data1 = ['minhash', 'is', 'a', 'probabilistic', 'data', 'structure', 'for',
            'estimating', 'the', 'similarity', 'between', 'datasets']
    data2 = ['minhash', 'is', 'a', 'probability', 'data', 'structure', 'for',
            'estimating', 'the', 'similarity', 'between', 'documents']
    data3 = ['minhash', 'is', 'probability', 'data', 'structure', 'for',
            'estimating', 'the', 'similarity', 'between', 'documents']

    # Create MinHash objects
    m1 = MinHash(num_perm=128)
    m2 = MinHash(num_perm=128)
    m3 = MinHash(num_perm=128)
    for d in data1:
        m1.update(d.encode('utf8'))
    for d in data2:
        m2.update(d.encode('utf8'))
    for d in data3:
        m3.update(d.encode('utf8'))

    # Create a MinHash LSH Forest with the same num_perm parameter
    forest = MinHashLSHForest(num_perm=128)

    # Add m2 and m3 into the index
    forest.add("m2", m2)
    forest.add("m3", m3)

    # IMPORTANT: must call index() otherwise the keys won't be searchable
    forest.index()

    # Check for membership using the key
    print("m2" in forest)
    print("m3" in forest)

    # Using m1 as the query, retrieve top 2 keys that have the highest Jaccard
    result = forest.query(m1, 2)
    print("Top 2 candidates", result)

Release-point queries: versioned releases and tickets
------------------------------------------------------

The ordinary ``add`` / ``index`` / ``query`` flow above is a *live* index:
after ``index``, every later ``add`` appends its key directly into the same
bucket lists that ``query`` reads. When a not-yet-published draft happens to
share an existing bucket prefix, a formal query can therefore return that
draft key before the end-of-shift catalog round.

For workloads where queries must be pinned to a published catalog point,
``MinHashLSHForest`` additionally keeps a **release catalog**. Each
``publish_release`` call cuts an immutable release (a numbered edition with a
manifest of every business key's real generation and registration order),
builds the release's own band prefix indexes once, and returns a
:class:`datasketch.ReleaseTicket`. A ticket only reads the release it was
issued for, so subsequent ``add``, ``index``, replacement or revocation
rounds never change an already issued query. New forest-level queries default
to the latest published release:

.. code:: python

    import numpy as np
    from datasketch import MinHash, MinHashLSHForest

    def signature(values, scheme="affine32"):
        return MinHash(
            hashvalues=np.array(values, dtype=np.uint32), scheme=scheme
        )

    forest = MinHashLSHForest(num_perm=4, l=2)
    forest.add("A", signature([1, 2, 3, 4]))
    forest.add("R", signature([1, 5, 6, 7]))
    ticket_v1 = forest.publish_release()   # release v1

    # Draft B has exactly A's signature and lands in A's old buckets.
    forest.add("B", signature([1, 2, 3, 4]))

    # The v1 ticket cannot see the unpublished draft B.
    ticket_v1.query(signature([1, 2, 3, 4]), k=10)
    # [ReleaseMatch(key='A', version=1, generation=1, prefix_length=2,
    #                band=0, bucket=b'\x00\x00\x00\x01\x00\x00\x00\x02', ...),
    #  ReleaseMatch(key='R', version=1, generation=1, prefix_length=1, ...)]

    ticket_v2 = forest.publish_release()   # release v2 now includes B
    ticket_v2.query(signature([1, 2, 3, 4]), k=10)
    # A and B tie at prefix_length=2; registration order inside v2 puts A
    # (seq=1) before B (seq=3).

Each :class:`datasketch.ReleaseMatch` reports the candidate's actual
``version`` (the edition it was matched in), ``generation`` (the business
key's generation on that release's manifest), ``seq`` (registration order
used to break ties), ``prefix_length`` (the deepest matched prefix in hash
values), ``band`` and ``bucket`` (the original full-depth bucket key that was
hit; ``bucket_hex`` is its hex rendering), plus ``bands`` with every
band-level best hit and ``prefix_values`` with the decoded prefix integers.
Use ``ticket.query_keys(...)`` for plain key lists, or
``forest.query_release(minhash, k, version=None)`` to query the latest
release (or a specific version) without holding a ticket;
``forest.release_ticket(version)`` returns the cached ticket for an edition,
and ``forest.release_manifest(version)`` inspects its 发布单.

Changing the signature of an already registered business key or withdrawing
it goes through the approved catalog paths instead of the duplicate-rejecting
``add`` entry:

.. code:: python

    # Approved replacement: A moves to a new generation (v3).
    forest.replace_key("A", signature([8, 8, 9, 9]), approved=True)
    ticket_v3 = forest.publish_release()

    # Querying v3 with A's OLD values reaches B (same old signature) but not
    # the current A generation: A's new bands [8,8] and [9,9] share no prefix
    # start with [1,2]/[3,4] at any depth.
    ticket_v3.query(signature([1, 2, 3, 4]), k=10)

    # The v1 ticket is unaffected and still returns the original A generation.
    ticket_v1.query(signature([1, 2, 3, 4]), k=10)

    # Approved revocation records a revoked generation on the new manifest;
    # older tickets keep returning the key.
    forest.revoke_key("R", approved=True)
    ticket_v4 = forest.publish_release()

Replacing or revoking without ``approved=True`` raises ``ValueError``, and a
query sketch built with a different permutation scheme (for example
``scheme="legacy"`` against an ``"affine32"`` release) is rejected with a
clear ``ValueError``. Ticket indexes are retained per version and built only
once per release: issuing more catalog rounds reuses existing tickets and
never rebuilds older editions. The runnable version of the scenario above is
``examples/lshforest_release_ticket_example.py``, and
``test/test_versioned_lshforest.py`` cross-checks every reachable prefix
depth against the original :meth:`MinHashLSHForest.query` entry on tiny
arrays.

Benchmarks
----------

Internally, the forest splits the ``num_perm`` hash values of each
signature into ``l`` prefix trees ("LSH Trees" in the Bawa et al.
paper), each indexing hash-value prefixes of maximum depth
``num_perm / l``. Unlike the paper, which fixes the tree depth, this
implementation derives it from the MinHash's ``num_perm``, keeping the
two interfaces coherent. The number of trees is a constructor parameter
(default ``l=8``):

.. code:: python

    # 16 prefix trees, each of maximum depth 128 / 16 = 8.
    forest = MinHashLSHForest(num_perm=128, l=16)

How much accuracy a ``(num_perm, l)`` budget buys depends on the corpus,
so the benchmark below runs top-10 queries on two synthetic corpora at
opposite extremes of the similarity distribution -- one line per ``l``
-- against a linear scan that ranks all indexed sets by MinHash
estimate. Accuracy is the `mean average precision
(MAP@10) <https://en.wikipedia.org/wiki/Evaluation_measures_(information_retrieval)#Mean_average_precision>`__
relative to the exact-Jaccard top-10; retrieved candidates are re-ranked
by exact Jaccard before scoring, and queries are held out of the index
(``benchmark/indexes/lshforest_synthetic_benchmark.py``):

- a *near-duplicate* corpus: each query has 1--3 planted
  near-duplicates (Jaccard 0.6--0.95) among otherwise-disjoint sets, so
  the true top-k is a short list of clearly similar sets;
- a *clustering* corpus: 10,000 heavily overlapping sets give every
  query a deep pool of moderately similar neighbours, so the true top-k
  is a fine ranking among close calls.

.. figure:: /_static/lshforest_neardup_benchmark.png
   :alt: MinHashLSHForest MAP and query time on the near-duplicate corpus
   :align: center

.. figure:: /_static/lshforest_clustering_benchmark.png
   :alt: MinHashLSHForest MAP and query time on the clustering corpus
   :align: center

The figures share axes. On the near-duplicate corpus every forest with
``l >= 4`` scores a MAP of 1.0 or within 0.01 of it at every
``num_perm``: the planted duplicates are far more similar than
everything else, and the prefix search surfaces them every time, in
well under a millisecond versus about 4 ms for the scan. Only ``l=2``
leaves accuracy behind (MAP ~0.94): two trees give a duplicate too few
chances to share a prefix, and no amount of extra depth buys them back.

On the clustering corpus -- separating sets that differ by a few
percent of similarity -- the split of the hash-value budget between
tree count and tree depth becomes a visible trade-off. With a small
budget, depth is the scarce resource: at ``num_perm=32``, two deep trees rank
best (MAP 0.62 for ``l=2`` against 0.46 for ``l=16``, whose depth-2
prefixes barely discriminate). As the budget grows, the balance tips
toward more trees: ``l=8`` leads from ``num_perm=128`` on and ``l=16``
catches it by 256 (both near 0.76), while ``l=2`` never rises past
about 0.66 -- extra depth stops helping once prefixes are already
selective, but extra trees keep adding independent chances to catch a
neighbour. Every configuration plateaus well below the linear scan,
whose ranking uses all ``num_perm`` hash values instead of prefix
collisions; that gap is the price of queries an order of magnitude or
more faster (0.01--0.75 ms versus about 7 ms).

Retrieval characteristics
-------------------------

MAP is a single aggregate number; it helps to see how retrieval depends on
how similar a neighbour actually is. The figure below plants, for each
query, one neighbour at every true Jaccard similarity from 0.05 to 0.95,
then measures the probability that ``forest.query(query, k)`` returns it
(see ``benchmark/indexes/lshforest_similarity_benchmark.py``).

.. figure:: /_static/lshforest_characteristics.png
   :alt: LSH Forest retrieval probability vs. true Jaccard similarity
   :align: center

   Probability that a neighbour is returned, as a function of its true
   Jaccard similarity to the query, on planted synthetic data.

The result is the characteristic LSH *soft threshold*: neighbours above a
certain similarity are almost always returned, those below almost never,
with a smooth transition in between. Two parameters move this curve.

**Number of trees** ``l`` **(left panel).** A query matches the deepest
prefix (length ``num_perm / l``) across all ``l`` trees, then shortens it
until it has gathered ``k`` candidates. With few, deep trees (small ``l``)
long-prefix matches are rare, so the query shortens the prefix a lot and
sweeps in weaker neighbours -- a flatter, less selective curve. With many,
shallow trees (large ``l``) it collects ``k`` candidates while the prefix
is still near its maximum, concentrating on the most similar sets -- a
sharper curve. The curves cross: above the crossing similarity more trees
give higher recall, below it fewer trees do.

**Query** ``k`` **(right panel).** Asking for more results makes the query
descend to shorter prefixes, shifting the whole curve to lower similarity:
at ``k = 20`` neighbours down to Jaccard ~0.2 are usually retrieved, while
at ``k = 5`` only those above ~0.7 are. This is exactly why over-retrieving
and then re-ranking (see `Tips for Improving Accuracy`_ below) recovers
accuracy -- a larger ``k`` widens the net enough to catch true neighbours a
tighter query would miss, and exact re-ranking restores precision. Note
that ``num_perm`` barely moves these curves: it sets the *resolution* of
the similarity estimate, not how many candidates the query gathers, so
``l`` and ``k`` are the effective retrieval knobs.

Tips for Improving Accuracy
---------------------------

The default parameters may not be good enough for all data. Here are
some tips for improving the accuracy of LSH Forest.

**Use 2\*k**: You can use a multiple of `k` (e.g., `2*k`) in the argument, then
compute the exact (or approximate using MinHash) Jaccard
similarities of the sets referenced by the returned keys,
from which you then take the top-k. For example:

.. code:: python

    # Set our k to 10.
    k = 10

    # Do work to create index...

    # When you query, instead of use k, use 2*k.
    result = forest.query(minhash, 2*k)

    # Let's say you store the sets in a dictionary (not a good idea for
    # millions of sets) referenced by keys, you can use them to compute
    # the exact Jaccard similarities of the returned sets to your query set.
    # You can also use MinHashes instead.
    result = [(key, compute_jaccard(index_sets[key], query_set)
            for key in result]

    # Then you can take the final top-k.
    result = sorted(result, key=lambda x: x[1], reverse=True)[:k]

This is often called
"post-processing". Because the total number of similarity
computations is still bounded by a constant multiple of `k`, the
performance won't degrade too much -- however you do have to keep
the original sets (or MinHashes) around somewhere
(in-memory, databases, etc.) so that you
can make references to them. The right panel of the retrieval-characteristics
figure above shows why this works: raising the query ``k`` shifts the
retrieval curve toward lower similarity, so a larger ``k`` recovers true
neighbours that the tighter query would drop, and the exact re-ranking then
discards the extra low-similarity candidates it swept in.


Common Issues with MinHash LSH Forest
-------------------------------------

1. `Unexpected/Incorrect results by MinHash LSH Forest <https://github.com/ekzhu/datasketch/issues/89>`__
2. `MinHash LSH Forest Accuracy <https://github.com/ekzhu/datasketch/issues/52>`__
3. `Minhash LSH Forest Top-K results differs from MinHash LSH <https://github.com/ekzhu/datasketch/issues/42>`__
4. `No result for top-k <https://github.com/ekzhu/datasketch/issues/35>`__
