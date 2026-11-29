"""Device resolution and read-along position regressions.

The book mirrors the scenario from the task:

* V (SVG) falls back to H (XHTML, media overlay H_MP3), which falls back to
  T (XHTML, media overlay T_OGG), which falls back to V.
* H and T share ``lesson.xhtml`` with ``#warn`` and ``#example`` anchors.
* The spine is V, L (linear="no", unsupported, fallback Ghost), V, M (SVG, missing
  file, fallback V).
"""

import io
import zipfile

import pytest

from ebooklib import epub

OPF = "http://www.idpf.org/2007/opf"
CONTAINER = """<?xml version="1.0" encoding="utf-8"?>
<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0">
  <rootfiles>
    <rootfile media-type="application/oebps-package+xml" full-path="EPUB/content.opf"/>
  </rootfiles>
</container>
"""

LESSON = """<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml">
  <body>
    <p id="warn">Warning</p>
    <p id="example">Example</p>
  </body>
</html>
"""

H_SMIL = """<?xml version="1.0" encoding="utf-8"?>
<smil xmlns="http://www.w3.org/ns/SMIL" version="3.0">
  <body>
    <par><text src="lesson.xhtml#warn"/><audio src="h.mp3" clipBegin="0:00:10" clipEnd="0:00:14"/></par>
    <par><text src="lesson.xhtml#example"/><audio src="h.mp3" clipBegin="0:00:20" clipEnd="0:00:24"/></par>
    <par><text src="lesson.xhtml#warn"/><audio src="h.mp3" clipBegin="0:00:40" clipEnd="0:00:46"/></par>
  </body>
</smil>
"""

T_SMIL = """<?xml version="1.0" encoding="utf-8"?>
<smil xmlns="http://www.w3.org/ns/SMIL" version="3.0">
  <body>
    <par><text src="lesson.xhtml#warn"/><audio src="t.ogg" clipBegin="0:00:20" clipEnd="0:00:24"/></par>
    <par><text src="lesson.xhtml#example"/><audio src="t.ogg" clipBegin="0:00:30" clipEnd="0:00:34"/></par>
    <par>
      <text src="lesson.xhtml#warn"/>
      <audio src="t.ogg" clipBegin="0:01:10" clipEnd="0:01:12"/>
      <audio src="t.ogg" clipBegin="0:01:30" clipEnd="0:01:34"/>
    </par>
  </body>
</smil>
"""

MANIFEST = """
    <item id="V" href="v.svg" media-type="image/svg+xml" fallback="H"/>
    <item id="H" href="lesson.xhtml" media-type="application/xhtml+xml" fallback="T"
          media-overlay="H_MP3"/>
    <item id="T" href="lesson.xhtml" media-type="application/xhtml+xml" fallback="V"
          media-overlay="T_OGG"/>
    <item id="L" href="l.bin" media-type="application/x-unknown" fallback="Ghost"/>
    <item id="M" href="m.svg" media-type="image/svg+xml" fallback="V"/>
    <item id="H_MP3" href="h.smil" media-type="application/smil+xml"/>
    <item id="T_OGG" href="t.smil" media-type="application/smil+xml"/>
    <item id="h.mp3" href="h.mp3" media-type="audio/mpeg"/>
    <item id="t.ogg" href="t.ogg" media-type="audio/ogg"/>
"""


def _book() -> bytes:
    opf = f"""<?xml version="1.0" encoding="utf-8"?>
<package xmlns="{OPF}" unique-identifier="id" version="3.0">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="id">device-resolution</dc:identifier>
    <dc:title>Device resolution</dc:title>
    <dc:language>en</dc:language>
  </metadata>
  <manifest>{MANIFEST}</manifest>
  <spine>
    <itemref idref="V"/>
    <itemref idref="L" linear="no"/>
    <itemref idref="V"/>
    <itemref idref="M"/>
  </spine>
</package>
"""
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr("META-INF/container.xml", CONTAINER)
        zf.writestr("EPUB/content.opf", opf)
        zf.writestr("EPUB/v.svg", "<svg xmlns='http://www.w3.org/2000/svg'/>")
        zf.writestr("EPUB/lesson.xhtml", LESSON)
        zf.writestr("EPUB/l.bin", b"\x00")
        zf.writestr("EPUB/h.smil", H_SMIL)
        zf.writestr("EPUB/t.smil", T_SMIL)
        zf.writestr("EPUB/h.mp3", b"")
        zf.writestr("EPUB/t.ogg", b"")
    archive.seek(0)
    return archive.read()


@pytest.fixture()
def book():
    return epub.read_epub(io.BytesIO(_book()))


def _media(*types, read_along=False, linear_only=False):
    return epub.Device.from_media_types(types, read_along=read_along, linear_only=linear_only)


def test_spine_and_manifest_ids_are_preserved(book):
    assert book.spine == [("V", "yes"), ("L", "no"), ("V", "yes"), ("M", "yes")]
    assert book.get_item_with_id("V").fallback == "H"
    assert book.get_item_with_id("H").fallback == "T"
    assert book.get_item_with_id("T").fallback == "V"
    assert book.get_item_with_id("M").missing is True
    assert book.get_item_with_id("M").fallback == "V"


def test_svg_reader_selects_v_for_1_3_4(book):
    pages = book.get_pages_for_device(_media("image/svg+xml"))

    assert [(page.spine_position, page.spine_id, page.id) for page in pages] == [
        (0, "V", "V"),
        (1, "L", "Ghost"),
        (2, "V", "V"),
        (3, "M", "V"),
    ]
    assert pages[0].selected and pages[2].selected and pages[3].selected
    assert pages[3].missing_items == ("M",)
    assert "missing" in pages[3].warnings[0]
    assert not pages[1].selected
    assert pages[1].id == "Ghost"
    assert "Ghost" in pages[1].error


def test_read_along_without_mp3_or_ogg_reports_the_loop(book):
    page = book.get_page_for_device(2, _media("application/xhtml+xml", "audio/aac", read_along=True))

    assert not page.selected
    assert page.id == "V"
    assert "V" in page.error
    assert "loop" in page.error


def test_xhtml_mp3_and_ogg_readers_get_their_own_edition(book):
    mp3_page = book.get_page_for_device(2, _media("application/xhtml+xml", "audio/mpeg", read_along=True))
    ogg_page = book.get_page_for_device(2, _media("application/xhtml+xml", "audio/ogg", read_along=True))

    assert (mp3_page.id, mp3_page.media_overlay.smil_id) == ("H", "H_MP3")
    assert (ogg_page.id, ogg_page.media_overlay.smil_id) == ("T", "T_OGG")
    assert mp3_page.media_overlay.audio == ("h.mp3",)
    assert ogg_page.media_overlay.audio == ("t.ogg",)
    assert mp3_page.media_overlay.content_name == ogg_page.media_overlay.content_name == "lesson.xhtml"
    assert mp3_page.media_overlay.valid and ogg_page.media_overlay.valid


def test_both_editions_narrate_the_same_text_offsets(book):
    mp3 = book.get_page_for_device(2, _media("application/xhtml+xml", "audio/mpeg", read_along=True))
    ogg = book.get_page_for_device(2, _media("application/xhtml+xml", "audio/ogg", read_along=True))

    assert mp3.narration.fragments() == ("warn", "example", "warn")
    assert ogg.narration.fragments() == ("warn", "example", "warn")
    assert mp3.narration.duration == ogg.narration.duration == 14
    assert [(n.text_begin, n.text_end) for n in mp3.narration.narrations] == [
        (0, 4),
        (4, 8),
        (8, 14),
    ]
    assert [(n.text_begin, n.text_end) for n in ogg.narration.narrations] == [
        (0, 4),
        (4, 8),
        (8, 14),
    ]


@pytest.mark.parametrize(("mp3_second", "ogg_expected"), [(43, 91), (42, 90), (45, 93)])
def test_switch_from_mp3_to_ogg_continues_in_the_second_warning(book, mp3_second, ogg_expected):
    mp3 = book.get_page_for_device(2, _media("application/xhtml+xml", "audio/mpeg", read_along=True))
    ogg = book.get_page_for_device(2, _media("application/xhtml+xml", "audio/ogg", read_along=True))

    position = mp3.narration_position("warn", 1, mp3_second)
    page, translated = book.resolve_position(_media("application/xhtml+xml", "audio/ogg", read_along=True), position)

    assert page.id == "T"
    assert translated.spine_position == 2
    assert translated.page_id == "T"
    assert translated.fragment == "warn"
    assert translated.occurrence == 1
    assert translated.audio_time == ogg_expected
    assert ogg.audio_position(position) == ogg_expected


def test_visual_detour_keeps_progress_in_the_same_page(book):
    positions = book.new_positions()
    ogg_device = _media("application/xhtml+xml", "audio/ogg", read_along=True)
    mp3_device = _media("application/xhtml+xml", "audio/mpeg", read_along=True)
    svg_device = _media("image/svg+xml")

    t_page = book.get_page_for_device(2, ogg_device)
    position = t_page.narration_position("warn", 1, 93)
    positions.save(position)

    svg_page, svg_position = book.resolve_position(svg_device, positions.load(2))
    positions.save(svg_position)
    assert svg_page.id == "V"
    assert svg_page.spine_position == 2
    assert svg_position.text_offset == position.text_offset

    mp3_page, mp3_position = book.resolve_position(mp3_device, positions.load(2))
    assert mp3_page.id == "H"
    assert mp3_position.spine_position == 2
    assert mp3_position.fragment == "warn"
    assert mp3_position.occurrence == 1
    assert mp3_position.audio_time == 45


def test_progress_on_page_1_is_independent(book):
    positions = book.new_positions()
    mp3_device = _media("application/xhtml+xml", "audio/mpeg", read_along=True)

    page_1 = book.get_page_for_device(0, _media("image/svg+xml"))
    assert page_1.id == "V"

    page_3 = book.get_page_for_device(2, mp3_device)
    positions.save(page_3.narration_position("warn", 0, 10))

    assert positions.load(0) is None
    assert positions.load(2).audio_time == 10
    positions.save(epub.Position(spine_position=0, page_id="V", text_offset=0))
    assert positions.load(0).page_id == "V"
    assert positions.load(2).audio_time == 10


def test_positions_round_trip_for_another_machine(book):
    mp3 = book.get_page_for_device(2, _media("application/xhtml+xml", "audio/mpeg", read_along=True))
    positions = book.new_positions()
    positions.save(mp3.narration_position("warn", 1, 42))

    restored = epub.BookPositions.from_dict(book, positions.to_dict())
    assert restored.load(2) == positions.load(2)
    assert restored.to_dict() == {"2": positions.load(2).as_dict()}


def test_read_epub_still_returns_normal_manifest_spine_and_content():
    book = epub.read_epub(io.BytesIO(_book()))

    assert [item.get_id() for item in book.get_items()] == [
        "V",
        "H",
        "T",
        "L",
        "M",
        "H_MP3",
        "T_OGG",
        "h.mp3",
        "t.ogg",
    ]
    assert book.spine == [("V", "yes"), ("L", "no"), ("V", "yes"), ("M", "yes")]
    assert b'id="warn"' in book.get_item_with_id("H").content
    assert book.get_item_with_id("H").media_overlay == "H_MP3"
    assert book.get_item_with_id("T").media_overlay == "T_OGG"


def test_missing_smil_and_audio_are_reported(book):
    with zipfile.ZipFile(io.BytesIO(_book())) as source:
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as target:
            for entry in source.infolist():
                if entry.filename in {"EPUB/t.smil", "EPUB/h.mp3"}:
                    continue
                target.writestr(entry, source.read(entry.filename))
    archive.seek(0)

    broken = epub.read_epub(archive)
    ogg_page = broken.get_page_for_device(2, _media("application/xhtml+xml", "audio/ogg", read_along=True))
    mp3_page = broken.get_page_for_device(2, _media("application/xhtml+xml", "audio/mpeg", read_along=True))

    assert not ogg_page.selected
    assert "t.smil" in ogg_page.error
    assert "loop" in ogg_page.error
    assert not mp3_page.selected
    assert "h.mp3" in mp3_page.error


def test_text_anchor_must_exist(book):
    with zipfile.ZipFile(io.BytesIO(_book())) as source:
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as target:
            for entry in source.infolist():
                content = source.read(entry.filename)
                if entry.filename == "EPUB/h.smil":
                    content = content.replace(b'#warn"', b'#missing"')
                target.writestr(entry, content)
    archive.seek(0)

    broken = epub.read_epub(archive)
    page = broken.get_page_for_device(2, _media("application/xhtml+xml", "audio/mpeg", read_along=True))

    assert not page.selected
    assert "Text anchor" in page.error
    assert "H_MP3" in page.error


def test_fallback_loop_is_reported_once(book):
    # An XHTML-only device can use H, so the V -> H -> T -> V loop is never entered.
    page = book.get_page_for_device(2, _media("application/xhtml+xml"))

    assert page.selected
    assert page.id == "H"

    # An XHTML device that cannot play either audio format must walk the whole loop.
    page = book.get_page_for_device(2, _media("application/xhtml+xml", "audio/aac", read_along=True))
    assert not page.selected
    assert "loop" in page.error
    assert page.error.count("loop") == 1


def test_clock_values_round_trip():
    for seconds in (0, 4, 42, 90.5, 93, 3723.25):
        assert epub.parse_clock(epub.format_clock(seconds)) == seconds


def test_reader_gets_selected_id_and_edition_content(book):
    mp3 = book.get_page_for_device(2, _media("application/xhtml+xml", "audio/mpeg", read_along=True))
    ogg = book.get_page_for_device(2, _media("application/xhtml+xml", "audio/ogg", read_along=True))
    svg = book.get_page_for_device(2, _media("image/svg+xml"))

    assert (mp3.manifest_id, ogg.manifest_id, svg.manifest_id) == ("H", "T", "V")
    assert mp3.selected_item is book.get_item_with_id("H")
    assert ogg.selected_item is book.get_item_with_id("T")
    assert svg.selected_item is book.get_item_with_id("V")
    assert b'id="warn"' in mp3.text and b'id="warn"' in ogg.text
    assert b"<svg" in bytes(svg.text)


def test_narration_fragment_can_include_hash(book):
    track = book.get_page_for_device(2, _media("application/xhtml+xml", "audio/mpeg", read_along=True)).narration

    assert track.narration_for_fragment("#warn", 1).clips == ((40, 46),)
    assert [narration.clips for narration in track.narrations_for_fragment("#warn")] == [
        ((10, 14),),
        ((40, 46),),
    ]


def test_smil_parser_reads_multi_clip_narrations(book):
    track = book.get_page_for_device(2, _media("application/xhtml+xml", "audio/ogg", read_along=True)).narration

    second = track.narration_for_fragment("warn", 1)
    assert second.clips == ((70, 72), (90, 94))
    assert second.duration == 6
    assert second.audio_at(second.text_begin + 4) == 92
    assert second.text_at(92) == second.text_begin + 4


def test_device_media_types_can_be_passed_directly(book):
    page = book.get_page_for_device(2, ["application/xhtml+xml", "audio/ogg"])

    assert page.id == "H"
    assert page.selected


def test_fallback_chain_reports_missing_target(book):
    assert epub.fallback_chain(book, "V") == ["V", "H", "T", "V"]
    assert epub.fallback_chain(book, "L") == ["L", "Ghost"]
    assert epub.fallback_chain(book, "M") == ["M", "V", "H", "T", "V"]


def test_describe_page_is_serialisable(book):
    import json

    page = book.get_page_for_device(2, _media("application/xhtml+xml", "audio/mpeg", read_along=True))
    described = epub.describe_page(page)

    assert described["spine_position"] == 2
    assert described["id"] == "H"
    assert described["media_overlay"]["smil_id"] == "H_MP3"
    assert described["media_overlay"]["content_name"] == "lesson.xhtml"
    assert described["media_overlay"]["audio"] == ["h.mp3"]
    json.dumps(described)


def test_fallback_and_missing_round_trip_through_writer(book):
    book.add_item(epub.EpubNcx())
    output = io.BytesIO()
    epub.write_epub(output, book)
    output.seek(0)

    with zipfile.ZipFile(output) as archive:
        names = archive.namelist()
        assert "EPUB/lesson.xhtml" in names
        assert names.count("EPUB/lesson.xhtml") == 1
        assert "EPUB/m.svg" not in names
        assert b'id="M"' in archive.read("EPUB/content.opf")
        assert b'fallback="V"' in archive.read("EPUB/content.opf")

    output.seek(0)
    restored = epub.read_epub(output)
    assert restored.get_item_with_id("V").fallback == "H"
    assert restored.get_item_with_id("H").fallback == "T"
    assert restored.get_item_with_id("T").fallback == "V"
    assert restored.get_item_with_id("M").fallback == "V"
    assert restored.get_item_with_id("M").missing is True
    # A missing manifest item is kept in the package, not silently dropped.
    assert restored.get_item_with_id("M") is not None


def test_unsupported_linear_no_entry_can_be_skipped(book):
    pages = book.get_pages_for_device(_media("application/xhtml+xml", linear_only=True))

    assert not pages[1].selected
    assert "not linear" in pages[1].error
    # The next spine position is still 2, not renumbered.
    assert pages[2].spine_position == 2
    assert pages[2].selected
