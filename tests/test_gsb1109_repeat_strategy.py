# -*- coding: utf-8 -*-
"""Acceptance tests for the explicit repeat-collation strategies.

These scenarios mirror the old delivery-record reading workflow:

* format ``[{qty:d}|{note}|{qty:d}|{tail}]`` reads bracket-delimited records
  whose ``|`` separators may also appear inside ``note`` / ``tail``;
* the ``"value"`` strategy collates repeated quantities by their parsed
  integer (``01`` and ``1`` both parse to ``1``);
* the ``"text"`` strategy collates repeated item codes by their original
  characters (``01`` != ``1``);
* a registered custom quantity type may match digits or ``x`` but only
  converts digits, reporting a located conversion error on ``x``;
* ``search`` / ``findall`` over a buffer skip a rejected record and stay
  inside the ``pos``/``endpos`` bounds;
* omitting the strategy keeps the historical back-reference behaviour.
"""

import pytest

import parse


FMT = "[{qty:d}|{note}|{qty:d}|{tail}]"
GOOD = "[01|复核|2|1|收口]"
BAD = "[01|复核|2|3|收口]"
BUFFER = BAD + "\n" + GOOD


def test_buffer_layout_matches_spec():
    assert len(GOOD) == 14
    assert len(BAD) == 14
    assert len(BUFFER) == 29
    assert BAD[1:3] == "01"
    assert BAD[7:8] == "2"
    assert BUFFER[16:18] == "01"
    assert BUFFER[24:25] == "1"


def test_value_strategy_selects_the_long_note_split():
    result = parse.parse(FMT, GOOD, repeat_strategy="value")

    assert result is not None
    assert result["note"] == "复核|2"
    assert result["qty"] == 1
    assert result["tail"] == "收口"

    qty_occurrences = result.occurrences_of("qty")
    assert [
        (occ.raw, occ.span, occ.value) for occ in qty_occurrences
    ] == [
        ("01", (1, 3), 1),
        ("1", (9, 10), 1),
    ]
    assert result.spans["qty"] == [(1, 3), (9, 10)]
    assert [GOOD[start:end] for start, end in result.spans["qty"]] == [
        "01",
        "1",
    ]
    assert result.raw_texts["qty"] == ("01", "1")
    assert [occ.span for occ in result.occurrences if occ.name == "note"] == [
        (4, 8)
    ]
    assert result["note"] == GOOD[4:8]


def test_bad_record_rejection_reports_first_complete_candidate():
    with pytest.raises(parse.RepeatMismatch) as exc_info:
        parse.parse(FMT, BAD, repeat_strategy="value")

    error = exc_info.value
    assert error.strategy == "value"
    assert len(error.candidates) == 2
    assert [candidate.index for candidate in error.candidates] == [0, 1]

    first = error.first_candidate
    first_qty = first.occurrences_of("qty")
    assert [(occ.raw, occ.span) for occ in first_qty] == [
        ("01", (1, 3)),
        ("2", (7, 8)),
    ]
    assert error.raw_texts == ("01", "2")
    assert error.spans == ((1, 3), (7, 8))
    assert [BAD[start:end] for start, end in error.spans] == ["01", "2"]

    second = error.candidates[1]
    assert [(occ.raw, occ.span) for occ in second.occurrences_of("qty")] == [
        ("01", (1, 3)),
        ("3", (9, 10)),
    ]
    assert [conflict.name for conflict in first.conflicts] == ["qty"]


def test_text_strategy_collates_item_codes_by_original_characters():
    with pytest.raises(parse.RepeatMismatch) as exc_info:
        parse.parse(FMT, GOOD, repeat_strategy="text")

    error = exc_info.value
    split_texts = [
        [occ.raw for occ in candidate.occurrences_of("qty")]
        for candidate in error.candidates
    ]
    assert split_texts == [["01", "2"], ["01", "1"]]

    intended = error.candidates[1]
    assert [(occ.raw, occ.span) for occ in intended.occurrences_of("qty")] == [
        ("01", (1, 3)),
        ("1", (9, 10)),
    ]

    code_format = "[{code}|{note}|{code}|{tail}]"
    matching = parse.parse(
        code_format, "[01|复核|01|收口]", repeat_strategy="text"
    )
    assert matching["code"] == "01"
    assert [occ.raw for occ in matching.occurrences_of("code")] == ["01", "01"]

    differing_record = "[01|复核|1|收口]"
    with pytest.raises(parse.RepeatMismatch) as mismatch:
        parse.parse(
            code_format, differing_record, repeat_strategy="text"
        )
    assert mismatch.value.spans == ((1, 3), (7, 8))
    assert mismatch.value.raw_texts == ("01", "1")


def test_custom_quantity_type_with_x_reports_located_conversion_error():
    @parse.with_pattern(r"[0-9x]+")
    def parse_quantity_x(text):
        if "x" in text:
            raise ValueError(
                "invalid quantity %r: 'x' is not a digit" % text
            )
        return int(text)

    quantity_format = "[{qty:qx}|{note}|{qty:qx}|{tail}]"
    x_record = "[01|复核|x|收口]"

    with pytest.raises(parse.ConversionError) as exc_info:
        parse.parse(
            quantity_format,
            x_record,
            extra_types={"qx": parse_quantity_x},
            repeat_strategy="value",
        )

    error = exc_info.value
    assert error.field == "qty"
    assert error.raw == "x"
    assert error.span == (7, 8)
    assert error.position == 7
    assert x_record[error.span[0]:error.span[1]] == "x"
    assert isinstance(error.cause, ValueError)
    assert isinstance(error, parse.ParseError)
    assert not isinstance(error, parse.RepeatMismatch)

    good_record = "[01|复核|1|收口]"
    result = parse.parse(
        quantity_format,
        good_record,
        extra_types={"qx": parse_quantity_x},
        repeat_strategy="value",
    )
    assert result["qty"] == 1
    assert [occ.raw for occ in result.occurrences_of("qty")] == ["01", "1"]


def test_buffer_search_skips_bad_record_and_selects_good_split():
    result = parse.search(FMT, BUFFER, pos=0, endpos=29, repeat_strategy="value")

    assert result is not None
    assert result["note"] == "复核|2"
    assert result["qty"] == 1
    assert result["tail"] == "收口"
    assert result.spans["qty"] == [(16, 18), (24, 25)]
    assert [BUFFER[start:end] for start, end in result.spans["qty"]] == [
        "01",
        "1",
    ]

    results = list(
        parse.findall(FMT, BUFFER, pos=0, endpos=29, repeat_strategy="value")
    )
    assert len(results) == 1
    assert results[0].spans["qty"] == [(16, 18), (24, 25)]
    assert results[0]["note"] == "复核|2"


def test_endpos_14_has_no_qualified_record_and_no_cross_record_borrowing():
    assert (
        parse.search(FMT, BUFFER, 0, 14, repeat_strategy="value") is None
    )
    assert (
        list(parse.findall(FMT, BUFFER, 0, 14, repeat_strategy="value"))
        == []
    )


def test_evaluate_result_false_match_can_evaluate_strategy_result():
    match = parse.search(
        FMT, BUFFER, 0, 29, repeat_strategy="value", evaluate_result=False
    )
    result = match.evaluate_result()
    assert result.spans["qty"] == [(16, 18), (24, 25)]
    assert result["note"] == "复核|2"


@pytest.mark.parametrize(
    "selector",
    ["value", "int", "integer", "Value", "numeric", "qty", parse.RepeatStrategy.VALUE],
)
def test_value_strategy_accepts_alias_selectors(selector):
    result = parse.parse(FMT, GOOD, repeat_strategy=selector)
    assert result["note"] == "复核|2"
    assert result["qty"] == 1


def test_strategy_alias_keywords_and_compile():
    result = parse.parse(FMT, GOOD, strategy="int")
    assert result["note"] == "复核|2"

    parser = parse.compile(FMT, repeat="value")
    assert parser.repeat_strategy == "value"
    assert parser.parse(GOOD)["qty"] == 1

    text_parser = parse.Parser(FMT, repeat_check="text")
    assert text_parser.repeat_strategy == "text"


def test_omitting_strategy_keeps_legacy_repeated_field_behavior():
    assert parse.parse(FMT, GOOD) is None
    assert parse.parse(FMT, BAD) is None
    assert parse.search(FMT, BUFFER, 0, 29) is None
    assert list(parse.findall(FMT, BUFFER, 0, 29)) == []

    repeated_int = parse.parse("{n:d} {n:d}", "1 1")
    assert repeated_int.named == {"n": 1}
    assert repeated_int.spans == {"n": (0, 1)}

    assert parse.parse("{n} {n}", "x x").named == {"n": "x"}
    assert parse.parse("{n} {n}", "x y") is None
    assert parse.parse("{n:d} {n:d}", "1 2") is None

    search_result = parse.search("a {} c", " a b c ")
    assert search_result.fixed == ("b",)
    assert parse.search("a {} c", " a b c ", 2) is None

    findall_result = list(parse.findall(">{}<", "<p>some <b>bold</b> text</p>"))
    assert "".join(item.fixed[0] for item in findall_result) == "some bold text"


def test_strategy_parser_is_reusable_and_pickleable():
    import pickle

    parser = parse.compile(FMT, repeat_strategy="value")
    assert parser.parse(GOOD)["note"] == "复核|2"
    assert parser.parse(GOOD)["note"] == "复核|2"

    restored = pickle.loads(pickle.dumps(parser))
    assert restored.parse(GOOD)["note"] == "复核|2"
    with pytest.raises(parse.RepeatMismatch):
        restored.parse(BAD)
