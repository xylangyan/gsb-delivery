"""
Tests for verifiable ingestion records over parsed CoNLL-U sentences.
"""

import unicodedata

import pytest

from pyconll.conllu import ConlluFormat, Sentence, Token, conllu, fast_conllu
from pyconll.ingest import (
    EMPTY_NODE,
    MULTIWORD,
    UNEXPECTED_TEXT,
    UNMATCHED_TOKEN,
    WORD,
    SearchIndex,
    ingest_corpus,
    ingest_sentence,
    iter_ingest,
)


@pytest.fixture(params=[conllu, fast_conllu], ids=["conllu", "fast_conllu"])
def conllu_format(request):
    """Parameterize tests over both CoNLL-U format providers."""
    return request.param


def parse(source: str, conllu_format: ConlluFormat = conllu) -> Sentence[Token]:
    """Parse a single sentence using the given format."""
    return conllu_format.parse_sentence(source)


REPEATED_CONTRACTION = (
    "# sent_id = repeated-contraction\n"
    "# text = Aujourd’hui du aujourd’hui\n"
    "1\tAujourd’hui\taujourd’hui\tADV\t_\t_\t2\tadvmod\t_\t_\n"
    "2-3\tdu\t_\t_\t_\t_\t_\t_\t_\t_\n"
    "2\tde\tde\tADP\t_\t_\t4\tcase\t_\t_\n"
    "3\tle\tle\tDET\t_\t_\t4\tdet\t_\t_\n"
    "4\taujourd’hui\taujourd’hui\tADV\t_\t_\t0\troot\t_\t_\n"
    "4.1\t—\t—\tPUNCT\t_\t_\t_\t_\t_\t_\n"
)


def test_original_bytes_are_the_exact_text_metadata():
    sentence = parse(REPEATED_CONTRACTION)
    record = ingest_sentence(sentence)

    assert record.text == sentence.meta["text"]
    assert record.text_bytes == sentence.meta["text"].encode("utf-8")
    assert record.text_bytes == "Aujourd’hui du aujourd’hui".encode("utf-8")
    assert record.original_bytes == record.text_bytes


def test_repeated_surface_words_are_located_separately():
    record = ingest_sentence(parse(REPEATED_CONTRACTION))

    first = record.word_record(1)
    last = record.word_record(4)

    assert first.span.text == "Aujourd’hui"
    assert first.span.char_range == (0, 11)
    assert last.span.text == "aujourd’hui"
    assert last.span.char_range == (15, 26)
    assert first.span.byte_range != last.span.byte_range


def test_multiword_range_has_one_shared_surface_span():
    record = ingest_sentence(parse(REPEATED_CONTRACTION))

    multiword = record.record("2-3")
    second = record.word_record(2)
    third = record.word_record(3)

    assert multiword.kind == MULTIWORD
    assert multiword.word_ids == (2, 3)
    assert multiword.span.text == "du"
    assert second.span == multiword.span
    assert third.span == multiword.span
    assert second.surface_owner == "2-3"
    assert third.surface_owner == "2-3"
    assert second.word_ids == (2,)
    assert third.word_ids == (3,)


def test_multiword_bytes_are_delivered_once():
    record = ingest_sentence(parse(REPEATED_CONTRACTION))

    spans = record.surface_spans()
    assert [span.text for span in spans] == ["Aujourd’hui", "du", "aujourd’hui"]
    assert record.surface_bytes() == (
        "Aujourd’hui".encode("utf-8"),
        "du".encode("utf-8"),
        "aujourd’hui".encode("utf-8"),
    )

    surface_records = record.surface_records()
    assert [token.token_id for token in surface_records] == ["1", "2-3", "4"]
    assert sum(span.text == "du" for span in spans) == 1


def test_empty_node_keeps_only_its_identity():
    record = ingest_sentence(parse(REPEATED_CONTRACTION))

    empty = record.record("4.1")
    assert empty.kind == EMPTY_NODE
    assert empty.span is None
    assert empty.surface_text is None
    assert empty.word_ids == ()
    assert empty.annotation.form == "—"
    assert record.surface_span("4.1") is None
    assert all(span.text != "—" for span in record.surface_spans())


def test_actual_ordinary_word_ids_for_a_shared_span():
    record = ingest_sentence(parse(REPEATED_CONTRACTION))

    multiword = record.record("2-3")
    assert record.word_ids_in_span(multiword.span) == (2, 3)
    assert record.word_ids_at_byte(multiword.span.byte_start) == (2, 3)
    assert record.word_ids_at_byte(multiword.span.byte_end) == ()
    assert record.word_ids_at_byte(record.word_record(4).span.byte_start) == (4,)


def test_normalized_search_offsets_map_back_to_original_bytes():
    source = (
        "# text = café noir\n"
        "1\tcafé\tcafé\tNOUN\t_\t_\t0\troot\t_\t_\n"
        "2\tnoir\tnoir\tADJ\t_\t_\t1\tamod\t_\t_\n"
    )
    record = ingest_sentence(parse(source))

    assert record.text == "café noir"
    assert record.normalized_text == "café noir"
    assert len(record.text) != len(record.normalized_text)

    match = record.find("café")
    assert match is not None
    assert match.normalized_start == 0
    assert match.normalized_end == 4
    assert match.span.text == "café"
    assert match.span.byte_range == (0, 6)
    assert record.text_bytes[match.byte_range[0] : match.byte_range[1]] == b"cafe\xcc\x81"
    assert record.text[match.start : match.end] != match.span.text


def test_searching_a_combining_mark_returns_the_whole_original_cluster():
    source = (
        "# text = café noir\n"
        "1\tcafé\tcafé\tNOUN\t_\t_\t0\troot\t_\t_\n"
        "2\tnoir\tnoir\tADJ\t_\t_\t1\tamod\t_\t_\n"
    )
    record = ingest_sentence(parse(source))

    match = record.find("é")
    assert match is not None
    assert match.span.text == "é"
    assert record.text_bytes[match.byte_range[0] : match.byte_range[1]] == b"e\xcc\x81"


def test_search_index_maps_prefix_and_empty_ranges():
    index = SearchIndex("café noir")

    assert index.span(0, 1).text == "c"
    assert index.span(1, 2).text == "a"
    assert index.span(3, 4).text == "é"
    assert index.span(3, 3).text == ""
    assert index.span(3, 3).byte_range == (3, 3)
    assert index.byte_range(0, 4) == (0, 6)


def test_search_match_reports_words_at_the_original_position():
    record = ingest_sentence(parse(REPEATED_CONTRACTION))

    matches = record.find_all("aujourd’hui")
    assert [match.span.text for match in matches] == ["aujourd’hui"]
    assert [record.words_for_match(match) for match in matches] == [(4,)]

    first = record.find("Aujourd’hui")
    assert first is not None
    assert record.words_for_match(first) == (1,)


def test_conflicting_text_is_preserved_and_not_rebuilt():
    source = (
        "# text = The cat.\n"
        "1\tThe\tthe\tDET\t_\t_\t2\tdet\t_\t_\n"
        "2\tdog\tdog\tNOUN\t_\t_\t0\troot\t_\t_\n"
        "3\t.\t.\tPUNCT\t_\t_\t2\tpunct\t_\t_\n"
    )
    sentence = parse(source)
    record = ingest_sentence(sentence)

    assert record.text == "The cat."
    assert record.text_bytes == b"The cat."
    assert record.has_conflicts
    assert not record.is_consistent

    assert [(conflict.kind, conflict.text) for conflict in record.conflicts] == [
        (UNEXPECTED_TEXT, "cat."),
        (UNMATCHED_TOKEN, "cat."),
        (UNMATCHED_TOKEN, ""),
    ]
    assert record.record("2").span is None
    assert record.record("3").span is None

    # The unrepresented original text is kept exactly.
    unexpected = next(conflict for conflict in record.conflicts if conflict.kind == UNEXPECTED_TEXT)
    assert unexpected.span.byte_range == (4, 8)
    assert record.text_bytes[4:8] == b"cat."


def test_conflicting_text_does_not_create_an_old_word():
    source = (
        "# text = a b\n"
        "1\ta\ta\tX\t_\t_\t0\troot\t_\t_\n"
        "2\tc\tc\tX\t_\t_\t1\tdep\t_\t_\n"
    )
    record = ingest_sentence(parse(source))

    assert record.text == "a b"
    assert record.record("2").span is None
    assert record.record("2").form == "c"
    assert all(span.text != "c" for span in record.surface_spans())
    assert record.text_bytes == b"a b"


def test_original_annotation_is_available_by_word_number():
    record = ingest_sentence(parse(REPEATED_CONTRACTION))

    second = record.word_record(2)
    assert second.annotation is not None
    assert second.annotation.id == "2"
    assert second.lemma == "de"
    assert second.upos == "ADP"
    assert second.deprel == "case"
    assert second.annotation_dict()["lemma"] == "de"

    third = record.word_record("3")
    assert third.lemma == "le"
    assert third.upos == "DET"


def test_missing_text_metadata_keeps_records_and_reports_conflict():
    source = "1\ta\ta\tX\t_\t_\t0\troot\t_\t_\n"
    record = ingest_sentence(parse(source))

    assert record.text is None
    assert record.text_bytes is None
    assert record.record("1").kind == WORD
    assert record.record("1").span is None
    assert record.conflicts[0].kind == "missing_text"


def test_reader_result_is_not_modified_and_legacy_read_does_not_need_index():
    sentence = parse(REPEATED_CONTRACTION)
    before = conllu.serialize_sentence(sentence)

    record = ingest_sentence(sentence)

    assert conllu.serialize_sentence(sentence) == before
    assert record.record("2").annotation is sentence.tokens[2]
    assert sentence.tokens[2].lemma == "de"


def test_to_ingest_method_matches_module_function():
    sentence = parse(REPEATED_CONTRACTION)
    assert sentence.to_ingest().as_dict() == ingest_sentence(sentence).as_dict()


def test_corpus_helpers_preserve_order(conllu_format: ConlluFormat):
    sentences = conllu_format.load_from_string(REPEATED_CONTRACTION + "\n")

    records = ingest_corpus(sentences)
    streamed = list(iter_ingest(sentences))

    assert len(records) == len(streamed) == 1
    assert records[0].sent_id == "repeated-contraction"
    assert streamed[0].as_dict() == records[0].as_dict()


@pytest.mark.parametrize("conllu_format", [conllu, fast_conllu], ids=["conllu", "fast_conllu"])
def test_both_formats_produce_equivalent_records(conllu_format: ConlluFormat):
    reference = ingest_sentence(parse(REPEATED_CONTRACTION)).as_dict()
    candidate = ingest_sentence(parse(REPEATED_CONTRACTION, conllu_format)).as_dict()
    assert candidate == reference


def test_unsupported_normalization_still_has_exact_byte_offsets():
    source = (
        "# text = café\n"
        "1\tcafé\tcafé\tNOUN\t_\t_\t0\troot\t_\t_\n"
    )
    record = ingest_sentence(parse(source), normalizer=lambda value: value.casefold())

    assert record.text == "café"
    assert record.search_text == "café"
    assert record.record("1").span.byte_range == (0, 5)
    assert unicodedata.normalize("NFC", record.text) == record.text


def test_json_friendly_representation_is_complete():
    record = ingest_sentence(parse(REPEATED_CONTRACTION))
    data = record.as_dict()

    assert data["sent_id"] == "repeated-contraction"
    assert data["text"] == "Aujourd’hui du aujourd’hui"
    assert len(data["records"]) == 6
    assert data["conflicts"] == []
    assert data["records"][0]["span"]["byte_start"] == 0
    assert data["records"][0]["annotation"]["upos"] == "ADV"


def test_adjacent_tokens_without_whitespace_are_aligned():
    source = (
        "# text = l’homme\n"
        "1\tl’\tl’\tDET\t_\t_\t2\tdet\t_\t_\n"
        "2\thomme\thomme\tNOUN\t_\t_\t0\troot\t_\t_\n"
    )
    record = ingest_sentence(parse(source))

    assert record.is_consistent
    assert [span.text for span in record.surface_spans()] == ["l’", "homme"]
    assert record.record("1").span.byte_range == (0, 4)


def test_decomposed_surface_matches_precomposed_annotation():
    source = (
        "# text = Café noir\n"
        "1\tCafé\tcafé\tNOUN\t_\t_\t0\troot\t_\t_\n"
        "2\tnoir\tnoir\tADJ\t_\t_\t1\tamod\t_\t_\n"
    )
    record = ingest_sentence(parse(source))

    assert record.is_consistent
    assert record.record("1").span.text == "Café"
    assert record.record("1").span.byte_range == (0, 6)


def test_normalization_across_base_characters_maps_to_whole_cluster():
    source = (
        "# text = 각 x\n"
        "1\t각\t각\tX\t_\t_\t0\troot\t_\t_\n"
        "2\tx\tx\tX\t_\t_\t1\tdep\t_\t_\n"
    )
    record = ingest_sentence(parse(source))

    assert record.is_consistent
    assert record.record("1").span.text == "각"
    assert record.normalized_text == "각 x"


def test_surface_span_is_not_a_prefix_of_a_longer_word():
    source = (
        "# text = abc\n"
        "1\ta\ta\tX\t_\t_\t0\troot\t_\t_\n"
    )
    record = ingest_sentence(parse(source))

    assert not record.is_consistent
    assert record.record("1").span is None
    assert record.text == "abc"


def test_same_surface_form_twice_with_only_one_occurrence_conflicts():
    source = (
        "# text = x y\n"
        "1\tx\tx\tX\t_\t_\t0\troot\t_\t_\n"
        "2\tx\tx\tX\t_\t_\t1\tdep\t_\t_\n"
        "3\ty\ty\tX\t_\t_\t1\tdep\t_\t_\n"
    )
    record = ingest_sentence(parse(source))

    assert record.text == "x y"
    assert record.record("1").span.text == "x"
    assert record.record("2").span is None
    assert record.record("3").span.text == "y"
    assert any(conflict.kind == UNMATCHED_TOKEN for conflict in record.conflicts)


def test_empty_node_before_surface_words_does_not_consume_text():
    source = (
        "# text = gone\n"
        "0.1\t_\t_\t_\t_\t_\t_\t_\t_\t_\n"
        "1\tgone\tgo\tVERB\t_\t_\t0\troot\t_\t_\n"
    )
    record = ingest_sentence(parse(source))

    assert record.is_consistent
    assert record.record("0.1").span is None
    assert record.record("1").span.text == "gone"


def test_whitespace_in_text_is_never_assigned_to_token_bytes():
    source = (
        "# text = a  b\n"
        "1\ta\ta\tX\t_\t_\t0\troot\t_\t_\n"
        "2\tb\tb\tX\t_\t_\t1\tdep\t_\t_\n"
    )
    record = ingest_sentence(parse(source))

    assert [span.text for span in record.surface_spans()] == ["a", "b"]
    assert record.text_bytes == b"a  b"
    assert record.record("2").span.byte_range == (3, 4)


def test_reader_roundtrip_is_unaffected_by_records():
    sentence = parse(REPEATED_CONTRACTION)
    before = conllu.serialize_sentence(sentence)

    for _ in range(3):
        ingest_sentence(sentence)

    assert conllu.serialize_sentence(sentence) == before


def test_adjacent_chain_does_not_match_inside_a_longer_word():
    source = (
        "# text = abcd\n"
        "1\ta\ta\tX\t_\t_\t0\troot\t_\t_\n"
        "2\tbc\tbc\tX\t_\t_\t1\tdep\t_\t_\n"
    )
    record = ingest_sentence(parse(source))

    assert not record.is_consistent
    assert record.record("1").span is None
    assert record.record("2").span is None
    assert record.text == "abcd"
