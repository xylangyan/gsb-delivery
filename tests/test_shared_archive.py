"""Tests for the zero-width findall fix and the append-only shared-read
archive with preserved search windows and memoised screen/review conversion.

The central scenario is the one from the task specification:

    user field pattern: (?=a)|a{1,64}|$
    archive starts as "a"; old window pinned at end=1;
    append one "a"; new window pinned at end=2.
"""

import re

import pytest

import parse
from parse import (
    AppendOnlyArchive,
    ConversionMemo,
    ScreenedMatch,
    SearchWindow,
    shared_read,
)

FIELD_PATTERN = r"(?=a)|a{1,64}|$"


def make_converter(record, reject_empty_start=True):
    """Build a recording custom-field converter around FIELD_PATTERN."""

    @parse.with_pattern(FIELD_PATTERN)
    def convert_point(text):
        record.append(text)
        if reject_empty_start and text == "":
            raise ValueError("start empty capture is rejected")
        return "value:%s" % text

    return convert_point


def make_parser(record, **kwargs):
    converter = make_converter(record, **kwargs)
    return parse.compile(
        "{point:reg}",
        extra_types={"reg": converter},
        case_sensitive=True,
    ), converter


def plain_regex_spans(text, end):
    return [m.span() for m in re.compile(FIELD_PATTERN).finditer(text, 0, end)]


# ---------------------------------------------------------------------------
# Iteration fix: findall must not park on a zero-width match.
# ---------------------------------------------------------------------------


def test_findall_empty_match_order_matches_plain_regex():
    record = []
    parser, _ = make_parser(record, reject_empty_start=False)

    for text, end in (("a", 1), ("aa", 2), ("aaa", 3), ("aab", 3)):
        spans = [
            m.match.span()
            for m in parser.findall(text, 0, end, evaluate_result=False)
        ]
        assert spans == plain_regex_spans(text, end)

    # The exact specification sequences.
    assert [
        m.match.span()
        for m in parse.findall(
            "{point:reg}",
            "a",
            extra_types={"reg": make_converter([])},
            evaluate_result=False,
            case_sensitive=True,
        )
    ] == [(0, 0), (0, 1), (1, 1)]
    assert [
        m.match.span()
        for m in parse.findall(
            "{point:reg}",
            "aa",
            extra_types={"reg": make_converter([])},
            evaluate_result=False,
            case_sensitive=True,
        )
    ] == [(0, 0), (0, 2), (2, 2)]


def test_findall_evaluated_results_include_empty_matches():
    # A converter that accepts the empty captures lets the evaluated
    # iterator run to completion and expose every field value.
    converter = make_converter([], reject_empty_start=False)
    results = list(
        parse.findall(
            "{point:reg}",
            "aa",
            extra_types={"reg": converter},
            case_sensitive=True,
        )
    )
    assert [r["point"] for r in results] == [
        "value:",
        "value:aa",
        "value:",
    ]


def test_findall_zero_width_does_not_hang_with_raw_pattern_field():
    # Direct regression for the original "findall stays at the same spot"
    # failure: the previous ResultIterator loop repeated [0,0) forever.
    pattern = r"(?=a)|a{1,64}|$"

    @parse.with_pattern(pattern)
    def conv(text):
        return text

    iterator = parse.findall(
        "{x:f}", "a", extra_types={"f": conv}, evaluate_result=False,
        case_sensitive=True,
    )
    spans = []
    for match in iterator:
        spans.append(match.match.span())
        assert len(spans) <= 10  # would otherwise spin until the test timeout
    assert spans == [(0, 0), (0, 1), (1, 1)]


# ---------------------------------------------------------------------------
# The specification scenario: old window end=1, append "a", new window end=2.
# ---------------------------------------------------------------------------


def test_spec_scenario_windows_and_shared_rejection():
    calls = []
    parser, converter = make_parser(calls)

    archive = AppendOnlyArchive("a", parser)
    assert isinstance(archive.memo, ConversionMemo)

    # Open the old window with right endpoint 1 and take the first screening
    # match [0,0); the screen pass itself must not call the converter.
    old_window = archive.window(end=1)
    assert isinstance(old_window, SearchWindow)
    first = next(old_window)
    assert isinstance(first, ScreenedMatch)
    assert first.span() == (0, 0)
    assert calls == []

    # Review the start empty capture: the converter records once and rejects.
    with pytest.raises(ValueError, match="rejected"):
        first.evaluate_result()
    assert calls == [""]

    # The paused old window resumes and sees the [0,1) "a" and the [1,1)
    # tail empty match.
    old_rest = list(old_window)
    assert [m.span() for m in old_rest] == [(0, 1), (1, 1)]

    a_match = old_rest[0]
    result_a = a_match.evaluate_result()
    assert result_a["point"] == "value:a"
    assert calls == ["", "a"]

    # Append one "a" (a stamp pushes the frontier) and open a new window
    # pinned at endpoint 2.
    stamp = archive.append("a")
    assert stamp.start == 1
    assert stamp.end == 2
    assert archive.text == "aa"

    new_window = archive.window(end=2)
    new_matches = list(new_window)
    assert [m.span() for m in new_matches] == [(0, 0), (0, 2), (2, 2)]

    # The new window's [0,0) is the same physical capture: both windows must
    # observe the same cached rejection and the converter is not recalled.
    with pytest.raises(ValueError, match="rejected"):
        new_matches[0].evaluate_result()
    assert calls == ["", "a"]
    assert archive.memo.hits >= 1

    # "aa" is a distinct physical capture and converts on its own.
    result_aa = new_matches[1].evaluate_result()
    assert result_aa["point"] == "value:aa"
    assert calls == ["", "a", "aa"]

    # The old window is unchanged and already exhausted; its endpoint stays 1
    # even though the archive now holds "aa".
    assert old_window.end == 1
    assert list(old_window) == []
    assert archive.window(end=1).spans() == [(0, 0), (0, 1), (1, 1)]


def test_paused_window_keeps_its_version_when_other_side_appends():
    calls = []
    parser, _ = make_parser(calls, reject_empty_start=False)
    archive = AppendOnlyArchive("a", parser)

    paused = archive.window(1)
    assert next(paused).span() == (0, 0)

    # The other party advances the same archive.
    archive.stamp("a")
    other = archive.window(2)
    assert [m.span() for m in other] == [(0, 0), (0, 2), (2, 2)]

    # The paused party resumes its own end-1 version.
    assert [m.span() for m in paused] == [(0, 1), (1, 1)]


def test_two_windows_share_failure_outcome_object():
    calls = []
    parser, _ = make_parser(calls)
    archive = AppendOnlyArchive("a", parser)
    w1 = archive.window(1)
    m1 = next(w1)
    outcome1 = m1.review_outcome()
    assert outcome1.ok is False
    assert isinstance(outcome1.error, ValueError)

    archive.append("a")
    w2 = archive.window(2)
    m_start = next(w2)  # [0,0)
    outcome2 = m_start.review_outcome()
    assert outcome2.ok is False
    # Same cached failure is reused (the converter ran exactly once).
    assert outcome2.error is outcome1.error
    assert calls == [""]


def test_memo_keys_separate_rules_and_positions():
    calls_a = []
    calls_b = []

    @parse.with_pattern(FIELD_PATTERN)
    def conv_a(text):
        calls_a.append(text)
        return "A:" + text

    @parse.with_pattern(r"a{1,64}")
    def conv_b(text):
        calls_b.append(text)
        return "B:" + text

    parser_a = parse.compile(
        "{p:ta}", extra_types={"ta": conv_a}, case_sensitive=True
    )
    parser_b = parse.compile(
        "{p:tb}", extra_types={"tb": conv_b}, case_sensitive=True
    )

    archive = AppendOnlyArchive("aa", parser_a)
    w = archive.window(2)
    matches = list(w)
    # rule A over the scenario pattern: [0,0), [0,2), [2,2)
    assert [m.span() for m in matches] == [(0, 0), (0, 2), (2, 2)]
    for m in matches:
        m.evaluate_result()
    assert calls_a == ["", "aa", ""]  # three distinct physical captures

    # Same archive input, different field rule: no sharing with rule A.
    archive.parser = parser_b
    wb = archive.window(2)
    b_matches = list(wb)
    # rule B pattern a{1,64} on "aa" -> one non-empty match [0,2)
    assert [m.span() for m in b_matches] == [(0, 2)]
    b_matches[0].evaluate_result()
    assert calls_b == ["aa"]

    # Different physical positions for the same rule get separate conversions.
    archive2 = AppendOnlyArchive("aaa", parser_a)
    w2 = archive2.window(3)
    for m in w2:
        m.evaluate_result()
    # [0,0) empty, [0,3) aaa, [3,3) empty -> empties at distinct positions
    # are distinct keys even though the captured text is identical.
    assert calls_a[-3:] == ["", "aaa", ""]


# ---------------------------------------------------------------------------
# Later append of an unrelated tail: unchanged internal matches are not
# re-converted.
# ---------------------------------------------------------------------------


def test_unrelated_append_does_not_reconvert_internal_matches():
    calls = []
    parser, _ = make_parser(calls)
    archive = AppendOnlyArchive("aa", parser, radius=64)

    first = list(archive.window(2))
    assert [m.span() for m in first] == [(0, 0), (0, 2), (2, 2)]
    with pytest.raises(ValueError, match="rejected"):
        first[0].evaluate_result()  # start empty capture rejected once
    first[1].evaluate_result()  # "aa"
    assert calls == ["", "aa"]

    # Append a segment unrelated to the old a-tail (a 'b' plus filler).
    archive.append("b" + "z" * 20)
    assert archive.text == "aa" + "b" + "z" * 20

    later = list(archive.window(archive.length))
    spans = [m.span() for m in later]
    # The old boundary empty [2,2) has moved to the new end [23,23); the
    # internal [0,0) and [0,2) physical matches are unchanged.
    assert spans == [(0, 0), (0, 2), (23, 23)]

    before = len(calls)
    for match in later:
        if match.span() == (0, 0):
            with pytest.raises(ValueError, match="rejected"):
                match.evaluate_result()  # cached rejection, no new call
        elif match.span() == (0, 2):
            assert match.evaluate_result()["point"] == "value:aa"
    assert len(calls) == before  # no converter call for reused internals
    assert calls == ["", "aa"]

    # The new tail is a new physical position and converts independently.
    with pytest.raises(ValueError):
        later[-1].evaluate_result()
    assert calls == ["", "aa", ""]


# ---------------------------------------------------------------------------
# Bounded shared-read entry: radius declaration accepted only here and the
# long sealed prefix is reused for many short-tail windows.
# ---------------------------------------------------------------------------


def test_radius_declaration_validation_and_isolation():
    parser, _ = make_parser([])

    # Accepted on the bounded shared-read entries.
    archive = AppendOnlyArchive("a", parser, radius=64)
    assert archive.radius == 64
    assert archive.window(1, bounded=64).radius == 64
    assert shared_read("{point:reg}", "a", {"reg": make_converter([])},
                       case_sensitive=True, bounded=64).radius == 64

    # Bad declarations are rejected.
    with pytest.raises(ValueError):
        AppendOnlyArchive("a", parser, radius=-1)
    with pytest.raises(ValueError):
        AppendOnlyArchive("a", parser, radius="64")

    # The legacy entry points keep their original signature: the bounded
    # declaration is not accepted there.
    with pytest.raises(TypeError):
        parse.findall("{x}", "a", radius=64)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        parse.search("{x}", "a", radius=64)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        parse.parse("{x}", "a", radius=64)  # type: ignore[call-arg]


def test_bounded_short_tail_windows_reuse_long_prefix_and_stay_correct():
    record = []
    parser, _ = make_parser(record, reject_empty_start=False)

    long_prefix = "a" * 100_000 + "b" * 5
    archive = AppendOnlyArchive(long_prefix, parser, radius=64)

    first = [m.span() for m in archive.window(len(long_prefix))]
    assert first == plain_regex_spans(long_prefix, len(long_prefix))

    current = len(long_prefix)
    for i in range(60):
        chunk = "a" * (i % 3 + 1)  # short tails of 1..3 characters
        archive.append(chunk)
        current += len(chunk)
        got = [m.span() for m in archive.window(current)]
        want = plain_regex_spans(archive.text, current)
        assert got == want, i

    # Only the initial window ran a full search; every short-tail window used
    # the boundary band and reused the sealed prefix records.
    stats = archive.stats
    assert stats["full_scans"] == 1
    assert stats["band_scans"] == 60
    assert stats["reused_records"] > 100_000


@pytest.mark.parametrize("radius", [0, 1, 2, 5, 64, 128])
def test_incremental_window_sequence_matches_plain_regex_random(radius):
    import random

    rng = random.Random(20261206)
    parser = parse.compile(
        "{p:reg}",
        extra_types={"reg": make_converter([], reject_empty_start=False)},
        case_sensitive=True,
    )
    archive = AppendOnlyArchive("", parser, radius=radius)
    text = ""
    for _ in range(40):
        chunk = "".join(rng.choice("aaabx") for _ in range(rng.randint(0, 12)))
        archive.append(chunk)
        text += chunk
        end = len(text)
        got = [m.span() for m in archive.window(end)]
        want = plain_regex_spans(text, end)
        assert got == want


# ---------------------------------------------------------------------------
# Public surface / aliases / integration with Parser.
# ---------------------------------------------------------------------------


def test_public_api_aliases_and_parser_factory():
    parser, _ = make_parser([])
    archive = parser.archive("a", radius=64)
    assert isinstance(archive, AppendOnlyArchive)
    assert archive.radius == 64
    assert archive.window(1).end == 1

    assert parse.Archive is AppendOnlyArchive
    assert parse.ScanArchive is AppendOnlyArchive
    assert parse.SharedArchive is AppendOnlyArchive
    assert parse.Window is SearchWindow
    assert parse.ReadWindow is SearchWindow
    assert parse.ScreenedMatch is ScreenedMatch
    assert parse.ConversionCache is ConversionMemo
    assert parse.shared_read is parse.open_archive
    assert parse.scan_archive is parse.shared_read

    # import * style surface
    import parse as parse_module

    for name in parse_module.__all__:
        assert hasattr(parse_module, name), name


def test_window_rejects_end_beyond_archive():
    parser, _ = make_parser([])
    archive = AppendOnlyArchive("a", parser)
    with pytest.raises(ValueError):
        archive.window(2)
