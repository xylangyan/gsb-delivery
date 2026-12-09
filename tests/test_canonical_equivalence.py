import parse

# "e" followed by a combining acute accent, and the single precomposed code
# point; the two are canonically equivalent but not byte-for-byte identical
COMBINING_E_ACUTE = "e" + chr(0x0301)
E_ACUTE = chr(0x00E9)

FORMAT = "{{{tag}}}:{volume:d}:{tag};"


def meter_string():
    return (
        "G|{"
        + COMBINING_E_ACUTE
        + "}:7:"
        + E_ACUTE
        + ";{"
        + E_ACUTE
        + "}:8:"
        + E_ACUTE
        + ";Z"
    )


def test_repeated_label_matches_canonical_equivalent_form():
    string = "{" + COMBINING_E_ACUTE + "}:7:" + E_ACUTE + ";"
    result = parse.parse(FORMAT, string)
    assert result is not None
    assert result.named["volume"] == 7
    # the captured value keeps the original characters of the first field
    assert result.named["tag"] == COMBINING_E_ACUTE


def test_search_window_finds_fully_contained_record_with_raw_spans():
    string = meter_string()
    assert len(string) == 20

    result = parse.search(FORMAT, string, 2, 11)
    assert result is not None
    assert result.named["volume"] == 7

    # the first label's raw range is [3, 5) and keeps the combining form
    assert result.spans["tag"] == (3, 5)
    start, end = result.spans["tag"]
    assert string[start:end] == COMBINING_E_ACUTE
    assert result.spans["volume"] == (7, 8)

    # the second record starts at the window edge, so it stays out of range
    assert parse.search(FORMAT, string, 2, 10) is None


def test_second_record_found_from_its_own_window():
    string = meter_string()
    result = parse.search(FORMAT, string, 11, 19)
    assert result is not None
    assert result.named["volume"] == 8
    assert result.spans["tag"] == (12, 13)


def test_findall_returns_every_complete_record():
    string = meter_string()
    results = list(parse.findall(FORMAT, string))
    assert [r.named["volume"] for r in results] == [7, 8]
    assert [r.match.span() for r in parse.findall(FORMAT, string, evaluate_result=False)] == [
        (2, 11),
        (11, 19),
    ]


def test_visually_similar_non_equivalent_labels_conflict():
    # plain "e" looks like the accented label but is not equivalent to it
    conflict = "{" + COMBINING_E_ACUTE + "}:7:e;"
    assert parse.parse(FORMAT, conflict) is None
    assert parse.search(FORMAT, conflict) is None
    assert list(parse.findall(FORMAT, conflict)) == []
    # the conflict is filtered before a Result or Match is ever produced
    assert parse.search(FORMAT, conflict, evaluate_result=False) is None


def test_window_opening_mid_grapheme_cluster_skips_partial_candidate():
    pair = COMBINING_E_ACUTE + ":" + E_ACUTE
    pattern = parse.compile("{t}:{t}")

    result = pattern.search(pair)
    assert result is not None
    assert result.spans["t"] == (0, 2)

    # position 1 lands on the dangling combining mark: only that partial
    # candidate is excluded, rather than matching inside the cluster
    assert pattern.search(pair, 1) is None
    assert pattern.search(pair, 2) is None


def test_exact_repeated_fields_still_match():
    assert parse.parse("{n} {n}", "x x").named == {"n": "x"}
    assert parse.parse("{n} {n}", "x y") is None
    assert parse.parse("{n:d} {n:d}", "1 1").named == {"n": 1}
    assert parse.parse("{n:d} {n:d}", "1 2") is None
    assert parse.parse("{{n}} {n} {n}", "{n} x x").named == {"n": "x"}


def test_equivalence_respects_case_sensitivity_flag():
    insensitive = parse.compile("{n} {n}")
    assert insensitive.parse("X x") is not None

    sensitive = parse.compile("{n} {n}", case_sensitive=True)
    assert sensitive.parse("X x") is None
    assert sensitive.parse("x x") is not None
    # canonical equivalence still applies in case-sensitive mode
    assert (
        sensitive.parse(
            "{" + COMBINING_E_ACUTE + "} {" + E_ACUTE + "}"
        )
        is not None
    )


def test_rejected_candidate_does_not_swallow_overlapping_valid_match():
    # the first "a:b" pair conflicts, but a valid equal pair "c:c" starts
    # inside that rejected candidate; it must still be found as the regex
    # engine would by retrying each successive start position
    assert parse.search("{x}:{x}", "a:b:c:c").named == {"x": "c"}
    assert [r.named for r in parse.findall("{x}:{x}", "a:b:c:c:d:e:f:f")] == [
        {"x": "c"},
        {"x": "f"},
    ]
    assert parse.search("{x}:{x}", "a:b:c:d") is None


def test_held_match_defers_conversion_until_redeemed():
    calls = []

    def convert(text):
        calls.append(text)
        return int(text)

    convert.pattern = r"\d+"
    parser = parse.compile(
        "{{{tag}}}:{volume:Effect}:{tag};",
        extra_types={"Effect": convert},
    )
    string = meter_string()

    held = parser.search(string, evaluate_result=False)
    assert held is not None
    assert calls == []
    assert held.evaluate_result().named["volume"] == 7
    assert calls == ["7"]

    # nothing converts for a window that contains no complete record
    assert parser.search(string, 2, 10, evaluate_result=False) is None
    assert calls == ["7"]


def test_rejected_candidates_never_run_converters():
    calls = []

    def convert(text):
        calls.append(text)
        return int(text)

    convert.pattern = r"\d+"
    parser = parse.compile(
        "{{{tag}}}:{volume:Effect}:{tag};",
        extra_types={"Effect": convert},
    )
    string = (
        "{" + COMBINING_E_ACUTE + "}:1:" + E_ACUTE + ";"
        "{a}:2:b;"
        "{" + E_ACUTE + "}:3:" + E_ACUTE + ";"
    )

    results = list(parser.findall(string))
    assert [r.named["volume"] for r in results] == [1, 3]
    # the conflicting middle record's converter never ran
    assert calls == ["1", "3"]


def test_located_search_independent_of_prefix_length():
    parser = parse.compile(FORMAT)
    prefix = "Q" * 100000
    string = prefix + meter_string()

    result = parser.search(string, len(prefix) + 2, len(prefix) + 11)
    assert result is not None
    assert result.named["volume"] == 7
    assert result.spans["tag"] == (len(prefix) + 3, len(prefix) + 5)


def test_out_of_range_window_indices():
    string = meter_string()
    assert parse.search(FORMAT, string, len(string) + 5) is None
    result = parse.search(FORMAT, string, 0, len(string) + 5)
    assert result is not None
    assert result.named["volume"] == 7
