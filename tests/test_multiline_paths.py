import sys

import pytest

import tomli_w
from tomli_w import Path

if sys.version_info >= (3, 11):
    import tomllib as tomli
else:
    import tomli


CRLF_NOTE = "甲\r\n乙"


def _handover_doc():
    # One plain mapping shared by the single-element root "a.b" array and the
    # array nested under root key "a" -> "b".
    shared = {"note": CRLF_NOTE}
    return {"a.b": [shared], "a": {"b": [shared]}}


def test_dotted_root_key_and_nested_key_are_distinct_locations():
    doc = _handover_doc()
    output = tomli_w.dumps(doc, multiline_strings=[Path("a.b", 0, "note")])
    expected = '''\
[["a.b"]]
note = """
甲\\r
乙"""

[a]
b = [
    { note = "甲\\r\\n乙" },
]
'''
    assert output == expected

    parsed = tomli.loads(output)
    assert parsed["a.b"][0]["note"] == CRLF_NOTE
    assert parsed["a"]["b"][0]["note"] == CRLF_NOTE


def test_inline_location_has_no_real_newline_in_note():
    doc = _handover_doc()
    output = tomli_w.dumps(doc, multiline_strings=[Path("a.b", 0, "note")])
    inline_line = '{ note = "甲\\r\\n乙" },'
    assert inline_line in output
    assert '"""' not in inline_line
    assert "\n" not in inline_line.split("note = ", 1)[1]


def test_heuristic_follows_the_actually_generated_text():
    # The expanded note forces an array of tables because the inline rendering
    # would contain a literal newline; the other location stays inline.
    expanded = tomli_w.dumps(
        _handover_doc(), multiline_strings=[Path("a.b", 0, "note")]
    )
    assert '[["a.b"]]' in expanded
    assert "[[a.b]]" not in expanded

    # Moving the rule to the nested location flips the forms independently.
    nested = tomli_w.dumps(
        _handover_doc(), multiline_strings=[Path("a", "b", 0, "note")]
    )
    assert "[[a.b]]" in nested
    assert '"a.b" = [\n    { note = "甲\\r\\n乙" },\n]' in nested
    assert tomli.loads(nested) == _handover_doc()


def test_swapping_input_order_does_not_change_location_rules():
    shared = {"note": CRLF_NOTE}
    doc = {"a": {"b": [shared]}, "a.b": [shared]}
    output = tomli_w.dumps(doc, multiline_strings=[Path("a.b", 0, "note")])
    expected = '''\
[a]
b = [
    { note = "甲\\r\\n乙" },
]

[["a.b"]]
note = """
甲\\r
乙"""
'''
    assert output == expected
    parsed = tomli.loads(output)
    assert parsed["a.b"][0]["note"] == CRLF_NOTE
    assert parsed["a"]["b"][0]["note"] == CRLF_NOTE


def test_same_object_rendered_with_per_location_rules():
    shared = {"note": "line1\nline2"}
    doc = {"first": [shared], "second": [shared]}
    output = tomli_w.dumps(doc, multiline_strings=[Path("first", 0, "note")])
    assert 'note = """\nline1\nline2"""' in output
    assert '{ note = "line1\\nline2" }' in output
    assert tomli.loads(output) == doc


def test_two_leading_line_feeds():
    doc = {"note": "\n\n甲"}
    output = tomli_w.dumps(doc, multiline_strings=[Path("note")])
    assert output == 'note = """\n\n\n甲"""\n'
    assert tomli.loads(output) == doc


def test_trailing_quote_is_escaped_in_multiline_string():
    doc = {"note": '甲\n乙"'}
    output = tomli_w.dumps(doc, multiline_strings=[Path("note")])
    assert output == 'note = """\n甲\n乙\\""""\n'
    assert tomli.loads(output) == doc


def test_lone_carriage_return_stays_single_line():
    doc = {"note": "甲\r乙"}
    output = tomli_w.dumps(doc, multiline_strings=[Path("note")])
    assert output == 'note = "甲\\r乙"\n'
    assert '"""' not in output
    assert tomli.loads(output) == doc


def test_string_without_line_feed_never_uses_multiline():
    doc = {"note": "plain text"}
    output = tomli_w.dumps(doc, multiline_strings=[Path("note")])
    assert output == 'note = "plain text"\n'


def test_plain_lf_and_crlf_round_trip():
    doc = {"lf": "甲\n乙", "crlf": "甲\r\n乙", "cr": "甲\r乙"}
    output = tomli_w.dumps(
        doc, multiline_strings=[Path("lf"), Path("crlf"), Path("cr")]
    )
    assert tomli.loads(output) == doc
    assert 'lf = """\n甲\n乙"""' in output
    assert 'crlf = """\n甲\\r\n乙"""' in output
    assert 'cr = "甲\\r乙"' in output


def test_duplicate_locations_are_allowed():
    doc = {"note": "甲\n乙"}
    output = tomli_w.dumps(doc, multiline_strings=[Path("note"), Path("note")])
    assert output == 'note = """\n甲\n乙"""\n'


def test_default_usage_is_unchanged_without_location_rules():
    doc = {"note": "甲\r\n乙"}
    assert tomli_w.dumps(doc) == 'note = "甲\\r\\n乙"\n'
    assert tomli_w.dumps(doc, multiline_strings=False) == 'note = "甲\\r\\n乙"\n'
    assert (
        tomli_w.dumps(doc, multiline_strings=True)
        == 'note = """\n甲\\r\n乙"""\n'
    )


def test_dump_to_file(tmp_path):
    doc = _handover_doc()
    path = tmp_path / "handover.toml"
    with open(path, "wb") as fp:
        tomli_w.dump(doc, fp, multiline_strings=[Path("a.b", 0, "note")])
    content = path.read_bytes().decode()
    assert tomli.loads(content) == doc
    assert '[["a.b"]]' in content


def test_missing_key_reports_the_original_location():
    doc = {"a": {"b": "x"}}
    with pytest.raises(ValueError) as exc_info:
        tomli_w.dumps(doc, multiline_strings=[Path("a", "missing")])
    message = str(exc_info.value)
    assert "Path('a', 'missing')" in message
    assert "'missing'" in message


def test_dotted_key_is_matched_verbatim():
    doc = {"a.b": "x"}
    with pytest.raises(ValueError):
        tomli_w.dumps(doc, multiline_strings=[Path("a", "b")])
    assert tomli_w.dumps(doc, multiline_strings=[Path("a.b")]) == '"a.b" = "x"\n'


def test_array_index_out_of_range_reports_the_location():
    doc = {"a": ["x"]}
    with pytest.raises(ValueError) as exc_info:
        tomli_w.dumps(doc, multiline_strings=[Path("a", 1)])
    message = str(exc_info.value)
    assert "Path('a', 1)" in message
    assert "index 1" in message


def test_negative_index_reports_the_location():
    doc = {"a": ["x"]}
    with pytest.raises(ValueError) as exc_info:
        tomli_w.dumps(doc, multiline_strings=[Path("a", -1)])
    assert "Path('a', -1)" in str(exc_info.value)
    assert "index -1" in str(exc_info.value)


def test_index_used_on_non_array_reports_the_location():
    doc = {"a": "x"}
    with pytest.raises(ValueError, match=r"Path\('a', 0\)"):
        tomli_w.dumps(doc, multiline_strings=[Path("a", 0)])


def test_location_not_pointing_to_string_reports_type():
    doc = {"a": {"b": 1}}
    with pytest.raises(ValueError) as exc_info:
        tomli_w.dumps(doc, multiline_strings=[Path("a", "b")])
    assert "Path('a', 'b')" in str(exc_info.value)
    assert "int" in str(exc_info.value)


def test_bare_path_is_rejected():
    with pytest.raises(TypeError, match="iterable of Path"):
        tomli_w.dumps({"a": "x"}, multiline_strings=Path("a"))


def test_non_path_element_is_rejected():
    with pytest.raises(TypeError, match="Path instances"):
        tomli_w.dumps({"a": "x"}, multiline_strings=[("a",)])


def test_invalid_path_part_type_is_rejected():
    with pytest.raises(TypeError, match="str keys or int array indices"):
        tomli_w.dumps({"a": "x"}, multiline_strings=[Path("a", None)])
    with pytest.raises(TypeError, match="str keys or int array indices"):
        tomli_w.dumps({"a": "x"}, multiline_strings=[Path(True)])
