"""Release-point-preserving queries with MinHashLSHForest tickets.

This script reproduces the catalog scenario from the task brief with the
tiny ``l=2``, four-value signatures:

* release v1 publishes A=[1,2,3,4] and R=[1,5,6,7];
* draft B with A's identical signature is added afterwards and must stay
  invisible to the v1 ticket;
* publishing v2 makes B visible, with A before B on the tie (registration
  order inside the approved release);
* an approved replacement moves A to [8,8,9,9] in v3; querying v3 with
  A's old value no longer reaches the current A generation through the old
  buckets, while the v1 ticket still returns the original A;
* a query built with a different permutation scheme is rejected explicitly.

Run with the project virtualenv::

    .venv/bin/python examples/lshforest_release_ticket_example.py
"""

import numpy as np

from datasketch import MinHash, MinHashLSHForest


def signature(values, scheme="affine32"):
    dtype = np.uint32 if scheme == "affine32" else np.uint64
    return MinHash(hashvalues=np.array(values, dtype=dtype), scheme=scheme)


def show(title, matches):
    print(title)
    for match in matches:
        print(
            "  key=%r version=%d generation=%d seq=%d prefix_length=%d "
            "band=%d prefix_values=%s bucket=%s"
            % (
                match.key,
                match.version,
                match.generation,
                match.seq,
                match.prefix_length,
                match.band,
                match.prefix_values,
                match.bucket_hex,
            )
        )
    print()


def main():
    forest = MinHashLSHForest(num_perm=4, l=2)

    # End of first shift: register the old edition and publish release v1.
    forest.add("A", signature([1, 2, 3, 4]))
    forest.add("R", signature([1, 5, 6, 7]))
    ticket_v1 = forest.publish_release()
    print("Published versions:", forest.release_versions)

    # A new sample B has the same signature as A and lands in A's old buckets.
    forest.add("B", signature([1, 2, 3, 4]))
    query_a_old = signature([1, 2, 3, 4])

    # The old ticket must not see the unpublished draft B.
    v1_matches = ticket_v1.query(query_a_old, k=10)
    show("v1 ticket query with A's signature (draft B exists):", v1_matches)
    v1_keys = [match.key for match in v1_matches]
    assert v1_keys == ["A", "R"], v1_keys
    assert "B" not in v1_keys

    # Publishing one more edition makes B visible in the new ticket.
    ticket_v2 = forest.publish_release()
    v2_matches = ticket_v2.query(query_a_old, k=10)
    show("v2 ticket query after publishing draft B:", v2_matches)
    v2_keys = [match.key for match in v2_matches]
    assert v2_keys[:2] == ["A", "B"], v2_keys

    # Approved replacement: A gets a brand-new signature generation.
    forest.replace_key("A", signature([8, 8, 9, 9]), approved=True)
    ticket_v3 = forest.publish_release()

    # Querying the new edition with A's old value cannot reach A's new bands.
    v3_old_query = ticket_v3.query(query_a_old, k=10)
    show("v3 ticket query with A's OLD signature:", v3_old_query)
    v3_old_keys = [match.key for match in v3_old_query]
    assert "A" not in v3_old_keys, v3_old_keys
    assert "B" in v3_old_keys

    # The new edition answers with A's new value at generation 2.
    v3_new_query = ticket_v3.query(signature([8, 8, 9, 9]), k=10)
    show("v3 ticket query with A's NEW signature:", v3_new_query)
    assert [match.key for match in v3_new_query] == ["A"]
    assert v3_new_query[0].generation == 2

    # The v1 ticket is immutable and still returns the original A.
    v1_again = ticket_v1.query(query_a_old, k=10)
    show("v1 ticket re-query after v2/v3 rounds:", v1_again)
    assert [match.key for match in v1_again] == ["A", "R"]
    assert next(m for m in v1_again if m.key == "A").generation == 1

    # A different permutation scheme is rejected with a clear error.
    try:
        ticket_v3.query(signature([1, 2, 3, 4], scheme="legacy"), k=10)
    except ValueError as exc:
        print("Cross-scheme query rejected: %s\n" % exc)
    else:
        raise AssertionError("cross-scheme query was not rejected")

    print("Release manifests:")
    for version in forest.release_versions:
        rows = [
            (entry.key, entry.generation, entry.seq, entry.status)
            for entry in forest.release_manifest(version)
        ]
        print("  v%d: %s" % (version, rows))

    print("\nAll release-ticket scenario checks passed.")


if __name__ == "__main__":
    main()
