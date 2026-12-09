"""
Tests for the fragment review module.
"""

from pathlib import Path

from pyconll.conllu import Sentence, conllu
from pyconll.fragment import (
    CorpusWindow,
    FragmentReviewer,
    Ticket,
    review_fragment,
)


def sentence_lines(sent_id: str, rows: list[str], text: str | None = None) -> str:
    lines = [f"# sent_id = {sent_id}"]
    if text is not None:
        lines.append(f"# text = {text}")
    lines.extend(rows)
    return "\n".join(lines) + "\n\n"


def parse_sent(sent_id: str, rows: list[str], text: str | None = None) -> Sentence:
    return conllu.load_from_string(sentence_lines(sent_id, rows, text))[0]


ORIGINAL_ROWS = [
    "1\ta\ta\tX\t_\t_\t2\tdet\t2:nsubj|3:obj\t_",
    "2\tb\tb\tX\t_\t_\t0\troot\t_\t_",
    "3\tc\tc\tX\t_\t_\t2\tobj\t_\t_",
    "4\td\td\tX\t_\t_\t2\tobj\t_\t_",
    "5\te\te\tX\t_\t_\t2\tobj\t_\t_",
]


def make_ticket(
    *,
    sent_id: str = "s1",
    version: str = "approved",
    rows: list[str] | None = None,
    relations: dict | None = None,
) -> Ticket:
    original = parse_sent(sent_id, rows or ORIGINAL_ROWS)
    if relations is None:
        return Ticket.from_sentence(original, version=version)
    return Ticket(
        sent_id=sent_id,
        version=version,
        tokenization={token.id: token.form for token in original.tokens},
        relations=relations,
    )


def test_relation_claimed_by_candidate_must_exist_in_source():
    original = parse_sent("s1", ORIGINAL_ROWS)
    ticket = Ticket.from_sentence(original, version="approved")
    candidate = parse_sent(
        "s1",
        [
            "1\ta\ta\tX\t_\t_\t2\tdet\t2:nsubj\t_",
            "3\tc\tc\tX\t_\t_\t2\tobj\t2:obj|4:obj\t_",
        ],
    )

    reviewed = review_fragment(candidate, original, ticket)

    assert [token.id for token in reviewed.tokens] == ["1", "3"]
    assert reviewed.token_by_id["1"].deps == {"3": ("obj",)}
    assert reviewed.token_by_id["3"].deps == {}

    dropped = {(d.dependent_id, d.head_id) for d in reviewed.dropped}
    assert dropped == {("3", "2"), ("3", "4")}


def test_external_approved_relation_is_evidence_but_not_a_link():
    original = parse_sent("s1", ORIGINAL_ROWS)
    ticket = Ticket.from_sentence(original, version="approved")
    candidate = parse_sent("s1", ["3\tc\tc\tX\t_\t_\t2\tobj\t_\t_"])

    reviewed = review_fragment(candidate, original, ticket)

    assert reviewed.tokens[0].deps == {}
    external = reviewed.external
    assert [(d.dependent_id, d.head_id, d.components) for d in external] == [
        ("1", "3", ("obj",))
    ]
    assert external[0].head_form == "c"


def test_missing_source_endpoint_is_pending():
    ticket = make_ticket(relations={"5": [("2", "obj"), ("9", "obj")]})
    original = parse_sent("s1", ORIGINAL_ROWS)
    candidate = parse_sent("s1", ["5\te\te\tX\t_\t_\t2\tobj\t2:obj\t_"])

    reviewed = review_fragment(candidate, original, ticket)

    assert reviewed.tokens[0].deps == {}
    pending = {(d.dependent_id, d.head_id) for d in reviewed.pending}
    assert pending == {("5", "9")}
    assert "absent from the approved source" in reviewed.pending[0].reason


def test_root_target_is_external_evidence():
    original = parse_sent(
        "s1",
        [
            "1\ta\ta\tX\t_\t_\t2\tdet\t2:nsubj|3:obj\t_",
            "2\tb\tb\tX\t_\t_\t0\troot\t0:root\t_",
            "3\tc\tc\tX\t_\t_\t2\tobj\t_\t_",
            "4\td\td\tX\t_\t_\t2\tobj\t_\t_",
            "5\te\te\tX\t_\t_\t2\tobj\t_\t_",
        ],
    )
    ticket = Ticket.from_sentence(original, version="approved")
    candidate = parse_sent("s1", ["2\tb\tb\tX\t_\t_\t0\troot\t_\t_"])

    reviewed = review_fragment(candidate, original, ticket)

    assert reviewed.tokens[0].deps == {}
    root_evidence = [(d.dependent_id, d.head_id) for d in reviewed.external if d.head_id == "0"]
    assert root_evidence == [("2", "0")]
    assert reviewed.pending == []


def test_pending_and_external_never_appear_in_deps():
    ticket = make_ticket(
        relations={
            "1": [("2", "nsubj"), ("3", "obj")],
            "3": [("2", "obj")],
            "4": [("2", "obj")],
            "5": [("9", "obj")],
        }
    )
    original = parse_sent("s1", ORIGINAL_ROWS)
    candidate = parse_sent("s1", ["3\tc\tc\tX\t_\t_\t2\tobj\t2:obj\t_"])

    reviewed = review_fragment(candidate, original, ticket)

    assert reviewed.tokens[0].deps == {}
    for decision in reviewed.external + reviewed.pending + reviewed.dropped:
        dependent = reviewed.token_by_id.get(decision.dependent_id)
        if dependent is not None:
            assert decision.head_id not in dependent.deps

    for token in reviewed.tokens:
        if token.id == "5":
            raise AssertionError("Token 5 should not be retained in this fragment.")


def test_ticket_does_not_accept_unapproved_relation():
    original = parse_sent("s1", ORIGINAL_ROWS)
    ticket = Ticket(
        sent_id="s1",
        version="approved",
        tokenization={token.id: token.form for token in original.tokens},
        relations={"1": [("3", "obj")]},
    )
    candidate = parse_sent(
        "s1",
        [
            "1\ta\ta\tX\t_\t_\t2\tdet\t2:nsubj|3:obj\t_",
            "3\tc\tc\tX\t_\t_\t2\tobj\t_\t_",
        ],
    )

    reviewed = review_fragment(candidate, original, ticket)

    assert reviewed.token_by_id["1"].deps == {"3": ("obj",)}
    assert all(d.head_id != "2" for d in reviewed.included)


def test_ticket_accepts_mapping_style_relations():
    original = parse_sent("s1", ORIGINAL_ROWS)
    ticket = Ticket(
        sent_id="s1",
        version="approved",
        tokenization={token.id: token.form for token in original.tokens},
        relations={"1": {"2": "nsubj", "3": "obj"}},
    )
    candidate = parse_sent(
        "s1",
        [
            "1\ta\ta\tX\t_\t_\t2\tdet\t_\t_",
            "3\tc\tc\tX\t_\t_\t2\tobj\t_\t_",
        ],
    )

    reviewed = review_fragment(candidate, original, ticket)

    assert reviewed.included[0].components == ("obj",)
    assert reviewed.token_by_id["1"].deps == {"3": ("obj",)}


def test_candidate_extra_relation_is_dropped():
    original = parse_sent("s1", ORIGINAL_ROWS)
    ticket = Ticket.from_sentence(original, version="approved")
    candidate = parse_sent(
        "s1",
        ["3\tc\tc\tX\t_\t_\t2\tobj\t2:obj|5:obj\t_"],
    )

    reviewed = review_fragment(candidate, original, ticket)

    assert reviewed.tokens[0].deps == {}
    dropped = {(d.dependent_id, d.head_id) for d in reviewed.dropped}
    assert dropped == {("3", "2"), ("3", "5")}


def test_ticket_is_immutable_against_later_source():
    original = parse_sent("s1", ORIGINAL_ROWS)
    ticket = Ticket.from_sentence(original, version="approved")
    candidate = parse_sent("s1", ["3\tc\tc\tX\t_\t_\t2\tobj\t2:obj\t_"])

    reviewed = review_fragment(candidate, original, ticket)

    # Simulate a later source version with the same numbers and different relations.
    later = parse_sent(
        "s1",
        [
            "1\tz\tz\tX\t_\t_\t2\tdet\t2:nsubj|3:obj\t_",
            "2\tb\tb\tX\t_\t_\t0\troot\t_\t_",
            "3\tc\tc\tX\t_\t_\t2\tobj\t3:nsubj\t_",
        ],
    )

    assert reviewed.tokens[0].deps == {}
    assert reviewed.serialize() == "# sent_id = s1\n3\tc\tc\tX\t_\t_\t2\tobj\t_\t_\n"

    later_review = review_fragment(candidate, later, ticket)
    assert later_review.included == []
    assert later_review.dropped


def test_true_external_relation_drawn_inside_is_removed():
    original = parse_sent(
        "s1",
        [
            "1\ta\ta\tX\t_\t_\t2\tdet\t_\t_",
            "2\tb\tb\tX\t_\t_\t0\troot\t_\t_",
            "3\tc\tc\tX\t_\t_\t5\tdep\t5:obj\t_",
            "4\td\td\tX\t_\t_\t5\tdep\t_\t_",
            "5\te\te\tX\t_\t_\t0\troot\t_\t_",
        ],
    )
    ticket = Ticket.from_sentence(original, version="approved")
    candidate = parse_sent(
        "s1",
        [
            "3\tc\tc\tX\t_\t_\t2\tobj\t2:obj\t_",
            "4\td\td\tX\t_\t_\t2\tobj\t_\t_",
        ],
    )

    reviewed = review_fragment(candidate, original, ticket)

    assert reviewed.token_by_id["3"].deps == {}
    assert [(d.dependent_id, d.head_id, d.head_form) for d in reviewed.external] == [
        ("3", "5", "e")
    ]
    assert [(d.dependent_id, d.head_id, d.reason) for d in reviewed.dropped] == [
        ("3", "2", "Relation is not present in the approved source.")
    ]


def test_multiword_range_gap_reports_original_range():
    original = parse_sent(
        "s1",
        [
            "1\ta\ta\tX\t_\t_\t2\tdet\t_\t_",
            "2-3\tbc\t_\t_\t_\t_\t_\t_\t_\t_",
            "2\tb\tb\tX\t_\t_\t0\troot\t_\t_",
            "3\tc\tc\tX\t_\t_\t2\tobj\t_\t_",
        ],
    )
    ticket = Ticket.from_sentence(original, version="approved")
    candidate = parse_sent(
        "s1",
        [
            "2-3\tbc\t_\t_\t_\t_\t_\t_\t_\t_",
            "2\tb\tb\tX\t_\t_\t0\troot\t_\t_",
        ],
    )

    reviewed = review_fragment(candidate, original, ticket)

    assert [gap.range_id for gap in reviewed.range_gaps] == ["2-3"]
    gap = reviewed.range_gaps[0]
    assert gap.members == ("2", "3")
    assert gap.missing == ("3",)
    assert gap.retained == ("2",)
    assert not gap.complete


def test_empty_node_is_reproducible_from_original_and_word_order():
    original = parse_sent(
        "s1",
        [
            "1\ta\ta\tX\t_\t_\t0\troot\t_\t_",
            "1.1\tx\tx\tX\t_\t_\t1\tdep\t1:dep\t_",
            "2\tb\tb\tX\t_\t_\t1\tdep\t1:dep\t_",
        ],
    )
    ticket = Ticket.from_sentence(original, version="approved")
    candidate = parse_sent(
        "s1",
        [
            "2\tbb\tb\tX\t_\t_\t1\tdep\t_\t_",
            "1\ta\ta\tX\t_\t_\t0\troot\t_\t_",
            "1.1\tx\tx\tX\t_\t_\t1\tdep\t1:dep\t_",
        ],
    )

    reviewed = review_fragment(candidate, original, ticket)

    assert [token.id for token in reviewed.tokens] == ["1", "1.1", "2"]
    assert reviewed.token_by_id["2"].form == "b"
    assert reviewed.issues


def test_empty_node_without_base_is_reported():
    original = parse_sent(
        "s1",
        [
            "1\ta\ta\tX\t_\t_\t0\troot\t_\t_",
            "1.1\tx\tx\tX\t_\t_\t1\tdep\t1:dep\t_",
        ],
    )
    ticket = Ticket.from_sentence(original, version="approved")
    candidate = parse_sent("s1", ["1.1\tx\tx\tX\t_\t_\t1\tdep\t1:dep\t_"])

    reviewed = review_fragment(candidate, original, ticket)

    assert [token.id for token in reviewed.tokens] == ["1.1"]
    assert reviewed.tokens[0].deps == {}
    assert any("without its base token" in issue for issue in reviewed.issues)


def _window_source(tmp_path: Path, name: str, sentences: list[str]) -> Path:
    path = tmp_path / name
    path.write_text("\n".join(sentences), encoding="utf-8")
    return path


def test_window_reads_only_selected_version_and_boundaries(tmp_path: Path):
    approved_rows = ["1\ta\ta\tX\t_\t_\t0\troot\t_\t_"]
    larger_rows = [f"{i}\tw{i}\tw{i}\tX\t_\t_\t0\troot\t_\t_" for i in range(1, 40)]
    selected = [
        sentence_lines("a", approved_rows),
        sentence_lines("b", approved_rows),
        sentence_lines("c", approved_rows),
        sentence_lines("d", approved_rows),
    ]
    unselected = [sentence_lines(f"u{i}", larger_rows) for i in range(200)]

    selected_path = _window_source(tmp_path, "selected.conllu", selected)
    unselected_path = _window_source(tmp_path, "unselected.conllu", unselected)

    window = CorpusWindow({"approved": str(selected_path), "other": str(unselected_path)})
    sentences = window.window("approved", "b", before=1, after=1)

    assert [s.meta["sent_id"] for s in sentences] == ["a", "b", "c"]
    assert window.stats.versions_opened == {"approved"}
    assert "other" not in window.stats.versions_opened
    assert window.stats.sentences_loaded == 3

    before_growth = window.stats.copy()
    unselected_path.write_text("\n".join(unselected * 10), encoding="utf-8")

    again = window.window("approved", "b", before=1, after=1)
    assert [s.meta["sent_id"] for s in again] == ["a", "b", "c"]
    assert window.stats.bytes_read == before_growth.bytes_read


def test_reviewer_sees_only_direct_external_targets(tmp_path: Path):
    approved = [
        sentence_lines("s1", ORIGINAL_ROWS),
        sentence_lines("s2", ORIGINAL_ROWS),
        sentence_lines("s3", ORIGINAL_ROWS),
        sentence_lines("s4", ORIGINAL_ROWS),
    ]
    other = [sentence_lines(f"o{i}", ORIGINAL_ROWS) for i in range(100)]
    approved_path = _window_source(tmp_path, "approved.conllu", approved)
    other_path = _window_source(tmp_path, "other.conllu", other)

    window = CorpusWindow({"approved": str(approved_path), "tenfold": str(other_path)})
    original = window.sentence("approved", "s2")
    ticket = Ticket.from_sentence(original, version="approved")
    candidate = parse_sent("s1", ["3\tc\tc\tX\t_\t_\t2\tobj\t_\t_"])

    reviewer = FragmentReviewer(window, ticket)
    first = reviewer.review(candidate)
    stats = window.stats.copy()

    other_path.write_text("\n".join(other * 10), encoding="utf-8")
    second = reviewer.review(candidate)

    assert first is second
    assert window.stats.versions_opened == {"approved"}
    assert window.stats.bytes_read == stats.bytes_read
    assert window.stats.sentences_loaded == stats.sentences_loaded


def test_reviewer_verify_is_idempotent():
    original = parse_sent("s1", ORIGINAL_ROWS)
    ticket = Ticket.from_sentence(original, version="approved")
    reviewer = FragmentReviewer({"approved": [original]}, ticket)

    candidate = parse_sent(
        "s1",
        [
            "1\ta\ta\tX\t_\t_\t2\tdet\t2:nsubj\t_",
            "3\tc\tc\tX\t_\t_\t2\tobj\t_\t_",
        ],
    )

    reviewed = reviewer.review(candidate)
    verified = reviewer.verify(reviewed)

    assert verified.deps == reviewed.deps
    assert verified.serialize() == reviewed.serialize()
    assert verified.token_by_id["1"].deps == {"3": ("obj",)}
    assert verified.external


def test_reviewer_reads_only_approved_version_when_versions_share_numbering(tmp_path: Path):
    approved = [sentence_lines("s1", ORIGINAL_ROWS)]
    same_numbering = [
        sentence_lines(
            "s1",
            [
                "1\tzz\tzz\tX\t_\t_\t2\tdet\t3:dep\t_",
                "2\tb\tb\tX\t_\t_\t0\troot\t_\t_",
                "3\tc\tc\tX\t_\t_\t2\tobj\t3:dep\t_",
            ],
        )
    ]
    approved_path = _window_source(tmp_path, "approved.conllu", approved)
    other_path = _window_source(tmp_path, "other.conllu", same_numbering)

    window = CorpusWindow({"approved": str(approved_path), "other": str(other_path)})
    ticket = Ticket.from_sentence(window.sentence("approved", "s1"), version="approved")
    candidate = parse_sent("s1", ["3\tc\tc\tX\t_\t_\t2\tobj\t3:dep\t_"])

    reviewed = FragmentReviewer(window, ticket).review(candidate)

    assert reviewed.token_by_id["3"].deps == {}
    assert [(d.dependent_id, d.head_id, d.components) for d in reviewed.external] == [
        ("1", "3", ("obj",))
    ]
    assert not any(
        d.components == ("dep",) for d in reviewed.external + reviewed.pending + reviewed.included
    )
    assert reviewed.pending == []
    assert window.stats.versions_opened == {"approved"}


def test_reviewer_snapshot_survives_approved_file_rewrite(tmp_path: Path):
    approved_path = _window_source(
        tmp_path, "approved.conllu", [sentence_lines("s1", ORIGINAL_ROWS)]
    )
    window = CorpusWindow({"approved": str(approved_path)})
    ticket = Ticket.from_sentence(window.sentence("approved", "s1"), version="approved")
    candidate = parse_sent("s1", ["3\tc\tc\tX\t_\t_\t2\tobj\t_\t_"])

    reviewer = FragmentReviewer(window, ticket)
    first = reviewer.review(candidate)
    snapshot = first.serialize()

    approved_path.write_text(
        sentence_lines(
            "s1",
            [
                "1\ta\ta\tX\t_\t_\t2\tdet\t_\t_",
                "2\tb\tb\tX\t_\t_\t0\troot\t_\t_",
                "3\tc\tc\tX\t_\t_\t2\tobj\t_\t_",
            ],
        ),
        encoding="utf-8",
    )

    assert reviewer.review(candidate).serialize() == snapshot
    assert first.tokens[0].deps == {}


def test_window_offsets_survive_non_ascii_text(tmp_path: Path):
    rows = ["1\tétude\tétude\tX\t_\t_\t0\troot\t_\t_"]
    approved_path = _window_source(
        tmp_path,
        "approved.conllu",
        [
            sentence_lines("a", rows, text="étude"),
            sentence_lines("b", rows, text="日本語の文"),
            sentence_lines("c", rows, text="emoji 😀"),
        ],
    )

    window = CorpusWindow({"approved": str(approved_path)})
    sentence = window.sentence("approved", "b")

    assert sentence.meta["sent_id"] == "b"
    assert sentence.tokens[0].form == "étude"
    assert [s.meta["sent_id"] for s in window.window("approved", "b", before=1, after=1)] == [
        "a",
        "b",
        "c",
    ]


def test_reviewer_cache_is_keyed_on_candidate_content():
    original = parse_sent("s1", ORIGINAL_ROWS)
    ticket = Ticket.from_sentence(original, version="approved")
    reviewer = FragmentReviewer({"approved": [original]}, ticket)

    first = reviewer.review(parse_sent("s1", ["3\tc\tc\tX\t_\t_\t2\tobj\t_\t_"]))
    second = reviewer.review(parse_sent("s1", ["3\tc\tc\tX\t_\t_\t2\tobj\t_\t_"]))
    changed = reviewer.review(parse_sent("s1", ["4\td\td\tX\t_\t_\t2\tobj\t_\t_"]))

    assert first is second
    assert changed.tokens[0].id == "4"


def test_review_output_is_a_snapshot():
    original = parse_sent("s1", ORIGINAL_ROWS)
    ticket = Ticket.from_sentence(original, version="approved")
    candidate = parse_sent("s1", ["1\ta\ta\tX\t_\t_\t2\tdet\t_\t_"])
    reviewed = review_fragment(candidate, original, ticket)

    snapshot = reviewed.serialize()
    original.tokens[0].form = "changed"
    original.tokens[0].deps = {"9": ("dep",)}

    assert reviewed.serialize() == snapshot
    assert reviewed.token_by_id["1"].form == "a"


def test_word_order_mismatch_is_reported():
    original = parse_sent("s1", ORIGINAL_ROWS)
    ticket = Ticket.from_sentence(original, version="approved")
    candidate = parse_sent(
        "s1",
        [
            "3\tc\tc\tX\t_\t_\t2\tobj\t_\t_",
            "1\ta\ta\tX\t_\t_\t2\tdet\t_\t_",
        ],
    )

    reviewed = review_fragment(candidate, original, ticket)

    assert [token.id for token in reviewed.tokens] == ["1", "3"]
    assert any("word order" in issue for issue in reviewed.issues)


def test_mixed_scripts_and_bad_ids_are_handled():
    original = parse_sent("s1", ORIGINAL_ROWS)
    ticket = Ticket.from_sentence(original, version="approved")
    candidate = parse_sent("s1", ["۹\tweird\tweird\tX\t_\t_\t0\troot\t_\t_"])

    reviewed = review_fragment(candidate, original, ticket)

    assert reviewed.tokens == []
    assert any("not present in the approved tokenization" in issue for issue in reviewed.issues)
