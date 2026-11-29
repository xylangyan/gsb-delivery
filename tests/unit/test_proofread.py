"""
Tests for whole-batch proofreading of corpora with missing basic HEAD values.

The tests exercise both the data model and the solver end to end: the S12/S23 scenario, the
recheck that pins marker 丙, the unsatisfiable trio with its minimal core, independent ambiguous
pairs at batch scale, preservation of the original sentence structure, and the performance
expectation for a single-core review process.
"""

import time

import pytest

from pyconll.conllu import conllu
from pyconll.exception import CandidateError, TableError, UnsatisfiableError
from pyconll.proofread import (
    ANY_VERSION,
    BatchVerifier,
    ProofreadTable,
    SentenceRecord,
    verify_batch,
)


def _pair_table(sent_id: str, first: str, second: str, other_first: str, other_second: str):
    """
    Build the two-slot, two-version table used throughout the scenario.

    Version 1 points at the root; version 2 points at the other word in the sentence.
    """
    table = ProofreadTable()
    table.add_candidate(sent_id, "1", first, 1, "0", source=f"{sent_id}-{first}-v1")
    table.add_candidate(sent_id, "1", first, 2, other_first, source=f"{sent_id}-{first}-v2")
    table.add_candidate(sent_id, "2", second, 1, "0", source=f"{sent_id}-{second}-v1")
    table.add_candidate(sent_id, "2", second, 2, other_second, source=f"{sent_id}-{second}-v2")
    return table


def _sentences(*sent_ids: str):
    """Create two-word sentence records for the given ids."""
    return [{"sent_id": sent_id, "token_ids": ("1", "2")} for sent_id in sent_ids]


def test_independent_pair_is_not_confirmed():
    """A single locally ambiguous pair leaves both slots open."""
    table = _pair_table("S12", "甲", "乙", "2", "1")
    result = verify_batch(table, _sentences("S12"))

    assert result.satisfiable
    assert result.status("S12", "1").confirmed is None
    assert result.status("S12", "1").possible == ("0", "2")
    assert result.status("S12", "2").possible == ("0", "1")
    assert result.ambiguous_slots() == {
        ("S12", "1"): ("0", "2"),
        ("S12", "2"): ("0", "1"),
    }


def test_each_candidate_has_a_whole_batch_witness():
    """Each candidate for an unresolved slot can be witnessed without listing all completions."""
    table = _pair_table("S12", "甲", "乙", "2", "1")
    table.add_candidate("S23", "1", "乙", 1, "0", source="S23-乙-v1")
    table.add_candidate("S23", "1", "乙", 2, "2", source="S23-乙-v2")
    table.add_candidate("S23", "2", "丙", 1, "0", source="S23-丙-v1")
    table.add_candidate("S23", "2", "丙", 2, "1", source="S23-丙-v2")

    result = verify_batch(table, _sentences("S12", "S23"))
    assert result.satisfiable
    assert result.completions is None

    for head in ("0", "2"):
        witness = result.witness_for("S12", "1", head)
        assert witness.heads
        resolved = {
            (item.sent_id, item.word_id): item.head
            for item in witness.heads
            if item.sent_id == "S12" and item.word_id == "1"
        }
        assert resolved[("S12", "1")] == head
        versions = {term.marker: term.version for term in witness.assignments}
        assert set(versions) == {"甲", "乙", "丙"}
        assert witness.sent_ids == ("S12", "S23")

    with pytest.raises(CandidateError):
        result.witness_for("S12", "1", "1")


def test_pinning_a_marker_confirms_dependent_slots():
    """Once 丙 version 2 is confirmed, S12/1 and S23/1 become confirmed."""
    table = _pair_table("S12", "甲", "乙", "2", "1")
    table.add_candidate("S23", "1", "乙", 1, "0", source="S23-乙-v1")
    table.add_candidate("S23", "1", "乙", 2, "2", source="S23-乙-v2")
    table.add_candidate("S23", "2", "丙", 1, "0", source="S23-丙-v1")
    table.add_candidate("S23", "2", "丙", 2, "1", source="S23-丙-v2")

    original = verify_batch(table, _sentences("S12", "S23"))
    assert original.status("S12", "1").confirmed is None

    table.pin("丙", 2)
    rechecked = verify_batch(table, _sentences("S12", "S23"))
    assert rechecked.satisfiable
    assert rechecked.status("S12", "1").confirmed == "2"
    assert rechecked.status("S23", "1").confirmed == "0"
    assert rechecked.status("S12", "2").confirmed is None
    assert rechecked.status("S23", "2").confirmed is None


def test_other_independent_sources_keep_their_uncertainty():
    """Pinning a marker only affects sentences that use it."""
    table = _pair_table("S12", "甲", "乙", "2", "1")
    table.add_candidate("S23", "1", "乙", 1, "0")
    table.add_candidate("S23", "1", "乙", 2, "2")
    table.add_candidate("S23", "2", "丙", 1, "0")
    table.add_candidate("S23", "2", "丙", 2, "1")
    independent = _pair_table("S99", "丁", "戊", "2", "1")

    table = table.extend(independent)
    table.pin("丙", 2)
    result = verify_batch(table, _sentences("S12", "S23", "S99"))

    assert result.satisfiable
    assert result.status("S12", "1").confirmed == "2"
    assert result.status("S99", "1").confirmed is None
    assert result.status("S99", "1").possible == ("0", "2")


def test_every_pair_of_trio_sentences_is_satisfiable():
    """Any two of S12, S23, and S13 have a common completion."""
    trio = {
        "S12": ("甲", "乙", "2", "1"),
        "S23": ("乙", "丙", "2", "1"),
        "S13": ("甲", "丙", "2", "1"),
    }
    for left, right in (("S12", "S23"), ("S12", "S13"), ("S23", "S13")):
        table = ProofreadTable()
        for sent_id in (left, right):
            first, second, other_first, other_second = trio[sent_id]
            table = table.extend(
                _pair_table(sent_id, first, second, other_first, other_second)
            )
        assert verify_batch(table, _sentences(left, right)).satisfiable


def test_full_trio_has_a_minimal_conflict():
    """The three coupled sentences together are unsatisfiable, with a deletion-minimal core."""
    trio = {
        "S12": ("甲", "乙", "2", "1"),
        "S23": ("乙", "丙", "2", "1"),
        "S13": ("甲", "丙", "2", "1"),
    }
    table = ProofreadTable()
    for sent_id, slots in trio.items():
        table = table.extend(_pair_table(sent_id, *slots))

    result = verify_batch(table, _sentences("S12", "S23", "S13"))
    assert not result.satisfiable
    assert result.confirmed_heads() == {}

    conflict = result.conflicts[0]
    assert conflict.minimal
    assert conflict.sent_ids == ("S12", "S13", "S23")
    assert {item.sent_id for item in conflict.items} == {"S12", "S23", "S13"}
    assert len(conflict.items) == 6

    # Removing any single item must make the remainder satisfiable.
    for removed in conflict.items:
        reduced = ProofreadTable()
        for item in conflict.items:
            if item is removed:
                continue
            assert item.kind == "slot"
            for version, heads in item.versions.items():
                for head in heads:
                    reduced.add_candidate(
                        item.sent_id,
                        item.word_id,
                        item.marker,
                        version,
                        head,
                        item.sources.get(f"{version}:{head}"),
                    )
        sentences = [
            {"sent_id": sent_id, "token_ids": ("1", "2")}
            for sent_id in {item.sent_id for item in conflict.items}
        ]
        assert verify_batch(reduced, sentences).satisfiable

    # The conflict items retain traceable provenance back to the proofreading table.
    sources = {
        source for item in conflict.items for source in item.sources.values() if source
    }
    assert sources == {
        f"{sent_id}-{marker}-v{version}"
        for sent_id, (first, second, _, _) in trio.items()
        for marker in (first, second)
        for version in (1, 2)
    }


def test_unsatisfiable_batch_offers_no_importable_edges():
    """An unsatisfiable batch exposes no confirmed edges and refuses witnesses."""
    table = ProofreadTable()
    for sent_id, slots in {
        "S12": ("甲", "乙", "2", "1"),
        "S23": ("乙", "丙", "2", "1"),
        "S13": ("甲", "丙", "2", "1"),
    }.items():
        table = table.extend(_pair_table(sent_id, *slots))

    result = verify_batch(table, _sentences("S12", "S23", "S13"))
    assert not result.satisfiable
    assert result.confirmed_heads() == {}
    assert all(not status.is_confirmed for status in result.slots.values())
    assert all(status.reason == "unsatisfiable" for status in result.slots.values())

    with pytest.raises(UnsatisfiableError):
        result.witness_for("S12", "1", "0")
    with pytest.raises(UnsatisfiableError):
        result.require_satisfiable()


def test_markerless_slots_use_only_allowed_heads():
    """A slot without a marker accepts only the HEADs listed for it."""
    table = ProofreadTable()
    table.add_slot("S1", "1", allowed=("2",))
    table.add_slot("S1", "2", allowed=("0",))
    result = verify_batch(table, _sentences("S1"))

    assert result.satisfiable
    assert result.status("S1", "1").confirmed == "2"
    assert result.status("S1", "2").confirmed == "0"


def test_markerless_slot_with_several_allowed_heads_stays_open():
    """A markerless slot with several allowed HEADs stays ambiguous when all are feasible."""
    table = ProofreadTable()
    table.add_slot("S1", "1", allowed=("0", "2"))
    table.add_slot("S1", "2", allowed=("0", "1"))
    result = verify_batch(table, _sentences("S1"))

    assert result.satisfiable
    assert result.status("S1", "1").possible == ("0", "2")


def test_pre_parsed_conllu_preserves_structure():
    """Ordinary tokens are read from CoNLL-U; multiword rows and empty nodes are ignored."""
    source = (
        "# sent_id = S1\n"
        "# text = don't go\n"
        "1-2\tdon't\t_\t_\t_\t_\t_\t_\t_\t_\n"
        "1\tdo\tdo\tAUX\t_\t_\t_\t_\t_\t_\n"
        "2\tn't\tnot\tPART\t_\t_\t_\t_\t4:advmod\t_\n"
        "2.1\tsilent\tsilent\tX\t_\t_\t_\t_\t_\t_\n"
        "3\tgo\tgo\tVERB\t_\t_\t0\troot\t_\t_\n"
    )
    sentence = conllu.load_from_string(source)[0]
    before = [token.id for token in sentence.tokens]
    deps_before = sentence.tokens[2].deps

    table = ProofreadTable()
    table.add_slot("S1", "1", allowed=("3",))
    result = verify_batch(table, [sentence])

    assert result.satisfiable
    assert [token.id for token in sentence.tokens] == before
    assert sentence.tokens[2].deps == deps_before
    assert result.status("S1", "1").confirmed == "3"
    assert result.status("S1", "3").confirmed == "0"


def test_existing_heads_are_frozen():
    """A HEAD already present in the corpus cannot be reassigned."""
    table = ProofreadTable()
    table.add_slot("S1", "1", allowed=("0", "2"))

    # The corpus says 1 -> 2; slot 2 is already the root.
    corpus_sentence = {
        "sent_id": "S1",
        "token_ids": ("1", "2"),
        "existing": {"1": "2", "2": "0"},
    }
    result = verify_batch(table, [corpus_sentence])
    assert result.satisfiable
    assert result.status("S1", "1").confirmed == "2"

    # Contradicting the frozen HEAD leaves the corpus unsatisfiable.
    result = verify_batch(
        table, [{"sent_id": "S1", "token_ids": ("1", "2"), "existing": {"1": "0", "2": "0"}}]
    )
    assert not result.satisfiable


def test_two_roots_are_rejected():
    """A sentence with two ordinary roots has no tree."""
    table = ProofreadTable()
    table.add_slot("S1", "1", allowed=("0",))
    table.add_slot("S1", "2", allowed=("0",))
    result = verify_batch(table, _sentences("S1"))

    assert not result.satisfiable
    assert result.conflicts[0].kind == "proofreading"


def test_cycle_is_rejected():
    """A sentence whose forced edges form a cycle has no tree."""
    table = ProofreadTable()
    table.add_slot("S1", "1", allowed=("2",))
    table.add_slot("S1", "2", allowed=("1",))
    result = verify_batch(table, _sentences("S1"))

    assert not result.satisfiable


def test_self_head_is_rejected():
    """A token cannot be its own head."""
    table = ProofreadTable()
    table.add_slot("S1", "1", allowed=("1",))
    table.add_slot("S1", "2", allowed=("0",))
    assert not verify_batch(table, _sentences("S1")).satisfiable


def test_head_outside_sentence_is_rejected():
    """A HEAD must refer to an ordinary token in the same sentence, or to 0."""
    table = ProofreadTable()
    table.add_slot("S1", "1", allowed=("9",))
    table.add_slot("S1", "2", allowed=("0",))
    assert not verify_batch(table, _sentences("S1")).satisfiable


def test_table_round_trips_through_json():
    """A table serializes to JSON and reloads to the same candidates and pins."""
    table = _pair_table("S12", "甲", "乙", "2", "1")
    table.pin("甲", 1, 2)
    reloaded = ProofreadTable.load(table.to_json())

    assert [
        (row.sent_id, row.word_id, row.marker, row.version, row.head)
        for row in reloaded.rows()
    ] == [
        (row.sent_id, row.word_id, row.marker, row.version, row.head) for row in table.rows()
    ]
    assert reloaded.pins == {"甲": (1, 2)}
    assert reloaded.rules() == table.rules()


def test_table_loads_delimited_rows():
    """A headerless TSV export with sent_id, word_id, marker, version, head is accepted."""
    text = "\n".join(
        [
            "S12\t1\t甲\t1\t0",
            "S12\t1\t甲\t2\t2",
            "S12\t2\t乙\t1\t0",
            "S12\t2\t乙\t2\t1",
        ]
    )
    table = ProofreadTable.load(text)
    result = verify_batch(table, _sentences("S12"))
    assert result.status("S12", "1").possible == ("0", "2")


def test_apply_confirmed_writes_only_certain_edges():
    """Only confirmed HEADs are written; ambiguous slots and structure stay untouched."""
    source = (
        "# sent_id = S1\n"
        "# text = aa bb cc\n"
        "1\taa\taa\tNOUN\t_\t_\t_\t_\t4:x\t_\n"
        "2\tbb\tbb\tNOUN\t_\t_\t_\t_\t_\t_\n"
        "3\tcc\tcc\tNOUN\t_\t_\t_\t_\t_\t_\n"
    )
    sentence = conllu.load_from_string(source)[0]

    table = ProofreadTable()
    table.add_slot("S1", "1", allowed=("2",))
    table.add_slot("S1", "2", allowed=("0",))
    table.add_slot("S1", "3", allowed=("1", "2"))
    result = verify_batch(table, [sentence])

    assert result.status("S1", "1").confirmed == "2"
    assert result.status("S1", "2").confirmed == "0"
    assert result.status("S1", "3").confirmed is None
    assert result.status("S1", "3").possible == ("1", "2")
    deps = sentence.tokens[0].deps

    written = result.apply_confirmed([sentence])
    assert written == 2
    assert sentence.tokens[0].head == "2"
    assert sentence.tokens[1].head == "0"
    assert sentence.tokens[2].head is None
    assert sentence.tokens[0].deps == deps


def test_apply_confirmed_refuses_unsatisfiable_batch():
    """An unsatisfiable batch cannot write edges into the corpus."""
    source = (
        "# sent_id = S1\n"
        "# text = aa bb\n"
        "1\taa\taa\tNOUN\t_\t_\t_\t_\t_\t_\n"
        "2\tbb\tbb\tNOUN\t_\t_\t_\t_\t_\t_\n"
    )
    sentence = conllu.load_from_string(source)[0]

    table = ProofreadTable()
    table.add_slot("S1", "1", allowed=("0",))
    table.add_slot("S1", "2", allowed=("0",))
    result = verify_batch(table, [sentence])
    assert not result.satisfiable

    with pytest.raises(UnsatisfiableError):
        result.apply_confirmed([sentence])
    assert all(token.head is None for token in sentence.tokens)


def test_wildcard_candidate_applies_to_every_version():
    """A ``*`` row offers the same HEAD for every recorded version of its slot."""
    table = ProofreadTable()
    table.add_candidate("S1", "1", "甲", 1, "0")
    table.add_candidate("S1", "1", "甲", 2, "2")
    table.add_candidate("S1", "2", "乙", ANY_VERSION, "1")
    table.add_slot("S1", "2", marker="乙")
    table.add_candidate("S1", "2", "乙", 1, "0")

    result = verify_batch(table, _sentences("S1"))
    assert result.satisfiable
    assert result.status("S1", "2").possible == ("0", "1")


def test_unknown_table_slot_is_rejected():
    """A table slot that is not an ordinary token in the batch is an error."""
    table = ProofreadTable()
    table.add_slot("S1", "9", allowed=("0",))
    with pytest.raises(TableError):
        BatchVerifier(table, _sentences("S1"))


def test_conflicting_markers_at_one_slot_are_rejected():
    """One slot cannot use two different markers."""
    table = ProofreadTable()
    table.add_candidate("S1", "1", "甲", 1, "0")
    with pytest.raises(TableError):
        table.add_candidate("S1", "1", "乙", 1, "0")


def test_records_support_explicit_existing_heads():
    """SentenceRecord accepts token ids and existing HEADs directly."""
    records = [
        SentenceRecord("S1", ("1", "2"), {"2": "0"}),
        SentenceRecord("S2", ("1", "2"), {}),
    ]
    table = ProofreadTable()
    table.add_slot("S2", "1", allowed=("0",))
    table.add_slot("S2", "2", allowed=("1",))
    result = verify_batch(table, records)

    assert result.satisfiable
    assert result.status("S1", "2").confirmed == "0"
    assert result.status("S2", "1").confirmed == "0"


def _batch_with_pairs(pairs: int, include_trio: bool = True):
    """Build a 200-or-so sentence batch with independent ambiguous pairs and an optional trio."""
    table = ProofreadTable()
    sentences = []
    for pair in range(pairs):
        first = f"P{pair}a"
        second = f"P{pair}b"
        first_marker = f"M{pair}a"
        second_marker = f"M{pair}b"
        for sent_id, slots in (
            (first, [("1", first_marker), ("2", second_marker)]),
            (second, [("1", second_marker), ("2", first_marker)]),
        ):
            sentences.append({"sent_id": sent_id, "token_ids": ("1", "2")})
            for index, (word_id, marker) in enumerate(slots):
                other = slots[1 - index][0]
                table.add_candidate(sent_id, word_id, marker, 1, "0")
                table.add_candidate(sent_id, word_id, marker, 2, other)
    if include_trio:
        for sent_id, slots in {
            "S12": ("甲", "乙", "2", "1"),
            "S23": ("乙", "丙", "2", "1"),
        }.items():
            table = table.extend(_pair_table(sent_id, *slots))
            sentences.append({"sent_id": sent_id, "token_ids": ("1", "2")})
    return table, sentences


def test_batch_scale_verification_is_under_five_seconds():
    """A single-core review pass handles a few hundred sentences well under five seconds."""
    table, sentences = _batch_with_pairs(48, include_trio=True)

    started = time.perf_counter()
    result = verify_batch(table, sentences)
    elapsed = time.perf_counter() - started

    assert result.satisfiable
    assert len(result.slots) == len(sentences) * 2
    assert elapsed < 5.0


def test_batch_scale_conflict_is_fast_and_minimal():
    """Adding S13 to the large batch reports a conflict quickly with a six-item core."""
    table, sentences = _batch_with_pairs(48, include_trio=True)
    table = table.extend(_pair_table("S13", "甲", "丙", "2", "1"))
    sentences.append({"sent_id": "S13", "token_ids": ("1", "2")})

    started = time.perf_counter()
    result = verify_batch(table, sentences)
    elapsed = time.perf_counter() - started

    assert not result.satisfiable
    assert elapsed < 5.0
    assert len(result.conflicts[0].items) == 6
    assert result.confirmed_heads() == {}


def test_many_versions_in_one_independent_component_stay_fast():
    """A component with many locally independent marker slots does not explode."""
    table = ProofreadTable()
    sentences = []
    for pair in range(48):
        sent_id = f"W{pair}"
        ids = tuple(str(index) for index in range(1, 7))
        sentences.append({"sent_id": sent_id, "token_ids": ids})
        for index, word_id in enumerate(ids, start=1):
            marker = f"V{pair}-{word_id}"
            head = "0" if index == 1 else "1"
            table.add_candidate(sent_id, word_id, marker, 1, head)
            table.add_candidate(sent_id, word_id, marker, 2, head)

    started = time.perf_counter()
    result = verify_batch(table, sentences)
    elapsed = time.perf_counter() - started

    assert result.satisfiable
    assert elapsed < 5.0
    assert len(result.slots) == 48 * 6
