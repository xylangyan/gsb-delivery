"""Tests for the optional archive extraction surface in `arxiv._archive`.

These run entirely against a local Atom file: no network access and no
execution of the content carried by the feed. The default `Client.results`
path is exercised separately and must keep its existing behavior.
"""

from pathlib import Path

import arxiv
from arxiv import _archive, _feed

_FIXTURE = Path(__file__).parent / "fixtures" / "archive_feed.atom"


def _fields() -> dict[tuple[str, str], _archive.ArchiveField]:
    content = _FIXTURE.read_bytes()
    return {(f.entry_id, f.field): f for f in _archive.iter_archive_fields(content)}


def test_text_summary_keeps_decoded_literal_markup() -> None:
    """A `text` field hands over Atom-decoded characters verbatim."""
    field = _fields()[("http://arxiv.org/abs/ARCHIVE-0001v1", "summary")]
    assert field.content_type == "text"
    assert field.verified is True
    # The XML writes &lt;b&gt;A&lt;/b&gt;; after XML decoding that is literal text.
    assert field.text == "<b>A</b>"
    assert field.original == "<b>A</b>"


def test_html_summary_flattens_blocks_and_inlines() -> None:
    """Escaped HTML keeps joined inline words and breaks between paragraphs."""
    field = _fields()[("http://arxiv.org/abs/ARCHIVE-0002v1", "summary")]
    assert field.content_type == "html"
    assert field.verified is True
    assert field.text == "AB\nC"
    # The original field retains the escaped markup as decoded by the XML layer.
    assert field.original == "<p>A<em>B</em></p><p>C</p>"


def test_xhtml_summary_matches_html_search_text_but_keeps_type() -> None:
    """The html and xhtml summaries share search text; their types differ."""
    html_field = _fields()[("http://arxiv.org/abs/ARCHIVE-0002v1", "summary")]
    xhtml_field = _fields()[("http://arxiv.org/abs/ARCHIVE-0003v1", "summary")]
    assert xhtml_field.content_type == "xhtml"
    assert xhtml_field.verified is True
    assert xhtml_field.text == html_field.text == "AB\nC"
    assert xhtml_field.original != html_field.original
    assert "xhtml" in xhtml_field.original or "http://www.w3.org/1999/xhtml" in xhtml_field.original


def test_xhtml_title_joins_inline_words_without_added_spaces() -> None:
    """`pre<em>fix</em>` flattens to the single word `prefix`."""
    field = _fields()[("http://arxiv.org/abs/ARCHIVE-0003v1", "title")]
    assert field.content_type == "xhtml"
    assert field.verified is True
    assert field.text == "prefix"


def test_plain_entry_default_reading_unchanged() -> None:
    """A no-type entry reads through the standard parser exactly as before."""
    feed = _feed.parse(_FIXTURE.read_bytes())
    plain = next(r for r in feed.results if r.entry_id == "http://arxiv.org/abs/ARCHIVE-0004v1")
    assert plain.title == "Plain entry"
    assert plain.summary == "Plain summary text."

    extracted = _fields()[("http://arxiv.org/abs/ARCHIVE-0004v1", "summary")]
    assert extracted.content_type == "text"
    assert extracted.text == plain.summary
    assert extracted.original == plain.summary


def test_anchor_text_is_indexed_but_attributes_are_not() -> None:
    """`a` contributes its content text; its href attribute never becomes text."""
    field = _fields()[("http://arxiv.org/abs/ARCHIVE-0005v1", "summary")]
    assert field.verified is True
    # Inline anchor keeps `xyz` joined; br and the second paragraph break lines.
    assert field.text == "xyz\nA\nB"
    assert "https://example.org/egg" not in field.text
    assert "example.org" not in field.text


def test_unsupported_markup_is_returned_unverified_for_review() -> None:
    """Unknown tags cannot be verified: the raw field is retained for review."""
    field = _fields()[("http://arxiv.org/abs/ARCHIVE-0006v1", "summary")]
    assert field.content_type == "xhtml"
    assert field.verified is False
    assert field.text == ""
    assert "underlined" in field.original
    assert "u" in field.original


def test_html_comments_are_stripped_not_indexed() -> None:
    """HTML comments carry no content; surrounding markup still flattens."""
    field = _fields()[("http://arxiv.org/abs/ARCHIVE-0007v1", "summary")]
    assert field.content_type == "html"
    assert field.verified is True
    assert field.text == "after"
    assert field.original == "<!-- leading comment --><p>after</p>"


def test_each_entry_exposes_both_fields_with_provenance() -> None:
    fields = list(_archive.iter_archive_fields(_FIXTURE.read_bytes()))
    assert len(fields) == 14
    for field in fields:
        assert field.entry_id.startswith("http://arxiv.org/abs/ARCHIVE-")
        assert field.field in ("title", "summary")
        assert field.content_type in ("text", "html", "xhtml")
        assert isinstance(field.text, str) and isinstance(field.original, str)


def test_iter_archive_fields_accepts_bytearray_and_handles_empty_feed() -> None:
    fields = list(_archive.iter_archive_fields(bytearray(_FIXTURE.read_bytes())))
    assert len(fields) == 14
    assert list(_archive.iter_archive_fields(b" ")) == []


def test_default_result_construction_is_unchanged() -> None:
    """`Client.results`-built Results do not gain archive extraction state."""
    result = arxiv.Result(entry_id="http://arxiv.org/abs/x")
    assert not hasattr(result, "archive_fields")
    assert result.title == "" and result.summary == ""
