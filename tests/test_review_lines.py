"""Review line continuation previews between two editions of a book."""

import io

import pytest

from ebooklib import epub

LESSON = "K"
ATTACHMENT_CODE = "FJ"


def _chapter(uid, code, anchor="k"):
    chapter = epub.EpubHtml(uid=uid, file_name=f"{uid}.xhtml", title=uid)
    chapter.set_content(f'<h1 id="{anchor}" data-lesson="{code}">Section {uid}</h1>')
    return chapter


def _attachment():
    attachment = epub.EpubHtml(uid="attachment", file_name="attachment.xhtml", title="Attachment")
    attachment.set_content(f'<p id="a" data-lesson="{ATTACHMENT_CODE}">Attachment</p>')
    return attachment


def _old_book():
    book = epub.EpubBook()
    book.set_identifier("lecture-old")
    book.set_title("Lecture (old)")
    book.set_language("zh")
    for item in (_chapter("B", LESSON), _chapter("C", LESSON), _attachment(), epub.EpubNav(file_name="nav.xhtml")):
        book.add_item(item)
    book.toc = [
        epub.Link("C.xhtml#k", "导读", "guide"),
        epub.Link("C.xhtml#k", "复习", "review"),
        epub.Link("B.xhtml#k", "讲练", "drill"),
        epub.Link("attachment.xhtml#a", "附件", "attachment"),
    ]
    book.spine = ["B", "C", "attachment"]
    return book


def _new_book(with_index=False, toc_order=None):
    book = epub.EpubBook()
    book.set_identifier("lecture-new")
    book.set_title("Lecture (new)")
    book.set_language("zh")
    items = [_chapter("B", LESSON), _chapter("C", LESSON), _chapter("D", LESSON), _attachment()]
    items.append(epub.EpubNav(file_name="nav.xhtml"))
    for item in items:
        book.add_item(item)
    toc = [
        epub.Link("B.xhtml#k", "导读", "guide"),
        epub.Link("D.xhtml#k", "复习", "review"),
        (epub.Section("附录"), [epub.Link("C.xhtml#k", "讲义", "appendix-lesson")]),
        epub.Link("attachment.xhtml#a", "附件", "attachment"),
        epub.Link("C.xhtml#gone", "残页", "broken"),
    ]
    if with_index:
        toc.insert(4, (epub.Section("索引"), [epub.Link("C.xhtml#k", "讲义", "index-lesson")]))
    if toc_order is not None:
        toc = [toc[position] for position in toc_order]
    book.toc = toc
    book.spine = ["B", "C", ("attachment", "no"), "B", "D"]
    return book


def _roundtrip(book):
    output = io.BytesIO()
    epub.write_epub(output, book)
    output.seek(0)
    return epub.read_epub(output)


def _preview(with_index=False, old_toc_order=None, new_toc_order=None):
    old_book = _old_book()
    if old_toc_order is not None:
        old_book.toc = [old_book.toc[position] for position in old_toc_order]
    lines = [11, 22, 33, 44]
    if old_toc_order is not None:
        lines = [lines[position] for position in old_toc_order]
    old_book = _roundtrip(old_book)
    new_book = _roundtrip(_new_book(with_index=with_index, toc_order=new_toc_order))
    return epub.preview_review_lines(old_book, new_book, old_lines=lines)


def _by_line(preview):
    return {line_preview.line: line_preview for line_preview in preview.lines}


def test_new_toc_records_and_body_summary():
    preview = _preview()

    assert [(record.title, record.href) for record in preview.records] == [
        ("导读", "B.xhtml#k"),
        ("复习", "D.xhtml#k"),
        ("讲义", "C.xhtml#k"),
        ("附件", "attachment.xhtml#a"),
        ("残页", "C.xhtml#gone"),
    ]
    located = [record for record in preview.records if record.located]
    assert len(located) == 4
    assert all(record.code == LESSON for record in located if record.title != "附件")

    broken = preview.records[-1]
    assert not broken.located
    assert broken.reason == epub.MISSING_ANCHOR
    assert broken.code is None

    assert preview.body.documents == ["B.xhtml", "C.xhtml", "attachment.xhtml", "D.xhtml"]
    assert preview.body.spine_positions == 5
    assert preview.body.linear_positions == 4


def test_unique_arrangement_inherits_all_lines():
    preview = _preview()
    lines = _by_line(preview)

    assert all(line.status == epub.INHERIT for line in lines.values())
    # 新版导读沿用旧讲练的行号（同一正文文件和锚）
    assert lines[33].target.title == "导读"
    # 附录下的条目沿用旧导读的行号（同一正文文件和锚）
    assert lines[11].target.path == ("附录", "讲义")
    # 复习和附件各沿用自己的行号（目录标题路径相同）
    assert lines[22].target.title == "复习"
    assert lines[44].target.title == "附件"


def test_ambiguous_lines_wait_for_confirmation():
    preview = _preview(with_index=True)
    lines = _by_line(preview)

    # 旧导读在附录和索引之间待确认
    assert lines[11].status == epub.CONFIRM
    assert lines[11].target is None
    assert [candidate.path for candidate in lines[11].candidates] == [("附录", "讲义"), ("索引", "讲义")]

    # 旧复习在复习、附录和索引之间待确认
    assert lines[22].status == epub.CONFIRM
    assert [candidate.path for candidate in lines[22].candidates] == [
        ("复习",),
        ("附录", "讲义"),
        ("索引", "讲义"),
    ]

    # 导读和附件仍沿用刚才的行号
    assert lines[33].status == epub.INHERIT
    assert lines[33].target.title == "导读"
    assert lines[44].status == epub.INHERIT
    assert lines[44].target.title == "附件"


@pytest.mark.parametrize("with_index", [False, True])
def test_old_toc_traversal_order_does_not_change_outcome(with_index):
    baseline = _preview(with_index=with_index)
    reordered = _preview(with_index=with_index, old_toc_order=[3, 2, 1, 0])

    def outcome(preview):
        return {
            line_preview.line: (
                line_preview.status,
                line_preview.target.path if line_preview.target else None,
                tuple(candidate.path for candidate in line_preview.candidates),
            )
            for line_preview in preview.lines
        }

    assert outcome(reordered) == outcome(baseline)


@pytest.mark.parametrize("with_index", [False, True])
def test_new_toc_traversal_order_does_not_change_outcome(with_index):
    baseline = _preview(with_index=with_index)
    new_toc_order = [4, 3, 2, 1, 0] + ([5] if with_index else [])
    reordered = _preview(with_index=with_index, new_toc_order=new_toc_order)

    def outcome(preview):
        return {
            line_preview.line: (
                line_preview.status,
                line_preview.target.path if line_preview.target else None,
                frozenset(candidate.path for candidate in line_preview.candidates),
            )
            for line_preview in preview.lines
        }

    assert outcome(reordered) == outcome(baseline)


def test_default_line_numbers_follow_old_toc_positions():
    old_book = _roundtrip(_old_book())
    new_book = _roundtrip(_new_book())
    preview = epub.preview_review_lines(old_book, new_book)

    assert [line_preview.line for line_preview in preview.lines] == [1, 2, 3, 4]
    assert [line_preview.status for line_preview in preview.lines] == [epub.INHERIT] * 4


def test_old_lines_must_align_with_flattened_old_toc():
    old_book = _roundtrip(_old_book())
    new_book = _roundtrip(_new_book())

    with pytest.raises(ValueError):
        epub.preview_review_lines(old_book, new_book, old_lines=[1, 2])

    assert len(epub.flatten_toc(old_book)) == 4
