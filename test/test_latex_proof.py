# -*- coding: utf-8 -*-
"""Tests for the proofreading map."""

import pytest

import latexcodec  # noqa: F401  registers the codec
from latexcodec.lexer import Token
from latexcodec.proof import (
    Evidence,
    LatexProofMap,
    LatexProofReader,
    PublishedChar,
    SilentSpan,
    SourceSpan,
)


TITLE = r"r\'esum\'e \LaTeX x"


def decode_latex(source):
    return source.encode("ascii").decode("latex")


def test_unicode_matches_plain_decode():
    proof_map = LatexProofMap(TITLE)
    assert proof_map.unicode == decode_latex(TITLE)
    # the plain decoding entry points keep working unchanged
    assert TITLE.encode("ascii").decode("latex") == "résumé \\LaTeX x"


def test_e_acute_evidence_keeps_accent_command_and_e():
    proof_map = LatexProofMap(TITLE)
    published = proof_map.published_at(1)
    assert published.text == "é"
    assert published.kind == "translation"
    # the complete raw marker is the accent command together with the e
    assert published.markers == (
        Token("control_symbol", "\\'"),
        Token("chars", "e"),
    )
    assert [(span.start, span.end) for span in published.source] == [
        (1, 3),
        (3, 4),
    ]
    assert "".join(span.text for span in published.source) == "\\'e"
    # the second é has its own, later source range
    second = proof_map.published_at(5)
    assert second.text == "é"
    assert [(span.start, span.end) for span in second.source] == [
        (7, 9),
        (9, 10),
    ]


def test_latex_command_is_preserved_literal():
    proof_map = LatexProofMap(TITLE)
    index, spans = proof_map.find_published("\\LaTeX")
    published = proof_map.published_at(index)
    assert published.kind == "literal"
    assert published.markers == (Token("control_word", "\\LaTeX"),)
    assert [(span.start, span.end) for span in spans] == [(11, 17)]
    assert spans[0].text == "\\LaTeX"
    # the control word keeps its native trailing separator in output
    assert published.text == "\\LaTeX "


def test_raw_byte_looks_up_published_position():
    proof_map = LatexProofMap(TITLE)
    # raw bytes of the accent command both point at the same é
    evidence = proof_map.evidence_for_span(1, 3)
    assert isinstance(evidence, Evidence)
    assert evidence.span == SourceSpan(1, 3, "\\'")
    assert [item.text for item in evidence.published] == ["é"]
    assert evidence.silent is None
    # every published fragment is reachable from its raw spans
    for published in proof_map.published_chars:
        for span in published.source:
            evidence = proof_map.evidence_for_span(span.start, span.end)
            assert published in evidence.published


def test_published_position_looks_up_raw_material():
    proof_map = LatexProofMap(TITLE)
    spans = proof_map.source_for_published(1)
    assert [span.text for span in spans] == ["\\'", "e"]
    index, spans = proof_map.find_published("é")
    assert index == 1
    assert "".join(span.text for span in spans) == "\\'e"
    with pytest.raises(KeyError):
        proof_map.published_at(len(proof_map.unicode))
    with pytest.raises(KeyError):
        proof_map.find_published("zzz")


def test_eaten_command_space_is_silent_but_still_locatable():
    proof_map = LatexProofMap(TITLE)
    # the plain title space at [10, 11) produces an ordinary space
    title_space = proof_map.evidence_for_span(10, 11)
    assert title_space.silent is None
    assert [item.text for item in title_space.published] == [" "]
    # the space after \LaTeX at [17, 18) was eaten by the lexer
    eaten = proof_map.evidence_for_span(17, 18)
    assert eaten.published == ()
    assert isinstance(eaten.silent, SilentSpan)
    assert eaten.silent.span == SourceSpan(17, 18, " ")
    assert "terminator" in eaten.silent.reason
    # the eaten space must not be confused with the plain title space
    assert eaten.span is not title_space.span
    assert any(
        silent.span.start == 17 for silent in proof_map.silent_spans
    )
    with pytest.raises(KeyError):
        # only genuine lexed spans are valid lookup entries
        proof_map.evidence_for_span(17, 19)


def test_comment_and_newline_silence_reasons():
    proof_map = LatexProofMap("a% note\nb")
    reasons = {
        (silent.span.start, silent.span.end): silent.reason
        for silent in proof_map.silent_spans
    }
    assert reasons[(1, 7)].startswith("comment removed")
    assert reasons[(7, 8)].startswith("line break")
    assert proof_map.unicode == "ab"


def test_newline_generates_space_and_par_evidence():
    proof_map = LatexProofMap("a\n\nb")
    assert proof_map.silent_spans == ()
    # first line break yields a synthetic space, the second yields \par;
    # the table translates the pair together into two newlines
    assert [item.text for item in proof_map.published_chars] == [
        "a",
        "\n\n",
        "b",
    ]
    par = proof_map.published_at(1)
    assert par.kind == "translation"
    assert [span.text for span in par.source] == ["\n", "\n"]
    assert [token.name for token in par.markers] == ["space", "control_word"]


def test_shared_span_is_not_copied_between_windows():
    proof_map = LatexProofMap(TITLE)
    first_window = proof_map.evidence_for_window(0, 10)
    second_window = proof_map.evidence_for_window(1, 17)
    accent_first = next(
        evidence
        for evidence in first_window
        if (evidence.span.start, evidence.span.end) == (1, 3)
    )
    accent_second = next(
        evidence
        for evidence in second_window
        if (evidence.span.start, evidence.span.end) == (1, 3)
    )
    # same interned span and evidence objects: the title is not copied
    assert accent_first.span is accent_second.span
    assert accent_first is accent_second
    # windows only contain spans fully inside the requested range
    assert all(evidence.span.end <= 10 for evidence in first_window)


def test_chunked_feeding_keeps_unicode_and_evidence():
    # cut between accent and e, and inside the \LaTeX control word
    chunks = [r"r\'", r"e", r"sum\'e \La", r"TeX x"]
    reader = LatexProofReader()
    fragments = [
        reader.feed(chunk, final=position == len(chunks) - 1)
        for position, chunk in enumerate(chunks)
    ]
    assert "".join(fragments) == decode_latex(TITLE)
    chunked = reader.build()
    whole = LatexProofMap(TITLE)
    assert chunked.unicode == whole.unicode
    assert [
        (
            tuple((span.start, span.end) for span in item.source),
            item.text,
            item.kind,
        )
        for item in chunked.published_chars
    ] == [
        (
            tuple((span.start, span.end) for span in item.source),
            item.text,
            item.kind,
        )
        for item in whole.published_chars
    ]
    assert [
        (silent.span.start, silent.span.end)
        for silent in chunked.silent_spans
    ] == [
        (silent.span.start, silent.span.end)
        for silent in whole.silent_spans
    ]


def test_from_chunks_helper():
    proof_map = LatexProofReader.from_chunks([r"\'", r"e"])
    assert proof_map.unicode == "é"
    assert proof_map.published_at(0).markers == (
        Token("control_symbol", "\\'"),
        Token("chars", "e"),
    )


def test_unfinished_command_only_finalized_at_real_end():
    reader = LatexProofReader()
    # native buffering: while more input may arrive, nothing is emitted
    assert reader.feed("abc\\", final=False) == ""
    # the following block completes the command natively, no error
    reader.feed("def", final=True)
    proof_map = reader.build()
    assert proof_map.unicode == "abc\\def "
    assert proof_map.evidence_for_span(3, 7).published[0].kind == "literal"
    # at the real end of input, native strict behaviour applies
    with pytest.raises(UnicodeDecodeError):
        LatexProofMap("abc\\")


def test_trailing_backslash_error_modes():
    ignored = LatexProofMap("abc\\", errors="ignore")
    assert ignored.unicode == "abc"
    assert [silent.span.text for silent in ignored.silent_spans] == ["\\"]
    replaced = LatexProofMap("abc\\", errors="replace")
    assert replaced.unicode == "abc�"
    assert replaced.silent_spans == ()
    published = replaced.published_at(3)
    assert published.kind == "literal"
    assert [(span.start, span.end) for span in published.source] == [(3, 4)]


def test_invalid_source_type():
    with pytest.raises(TypeError):
        LatexProofMap(b"abc")  # type: ignore
    reader = LatexProofReader()
    with pytest.raises(TypeError):
        reader.feed(b"abc")  # type: ignore


def test_source_spans_cover_title_once():
    proof_map = LatexProofMap(TITLE)
    spans = proof_map.source_spans
    # spans are contiguous, non overlapping, and cover the whole title
    boundaries = [(span.start, span.end) for span in spans]
    assert boundaries[0][0] == 0
    assert boundaries[-1][1] == len(TITLE)
    for earlier, later in zip(boundaries, boundaries[1:]):
        assert earlier[1] == later[0]
    assert all(isinstance(item, PublishedChar) for item in proof_map.published_chars)
