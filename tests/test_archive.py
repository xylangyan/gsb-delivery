"""Tests for the minimum-page receipt archive planner."""
from io import BytesIO

import pytest

from pypdf import PdfReader, PdfWriter
from pypdf.archive import (
    ArchivePlanner,
    DuplicationConflictError,
    ReceiptSpec,
    build_archive_pdf,
    paper_fingerprint,
)
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NumberObject,
    RectangleObject,
    TextStringObject,
)


def _set_content(writer, page, marker):
    stream = DecodedStreamObject()
    stream.set_data(
        f"% {marker}\n0.1 0.2 0.3 rg\n50 700 {100 + len(marker)} 80 re f\n".encode()
    )
    page[NameObject("/Contents")] = writer._add_object(stream)


def _add_link(writer, pages, page_index, target, *, named=False, page_index_form=False):
    rect = RectangleObject([0, 0, 60, 20])
    annotation = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/Link"),
            NameObject("/Rect"): rect,
            NameObject("/Border"): ArrayObject([NumberObject(0)] * 3),
        }
    )
    if named:
        destination = TextStringObject(target)
        annotation[NameObject("/A")] = DictionaryObject(
            {
                NameObject("/S"): NameObject("/GoTo"),
                NameObject("/D"): destination,
            }
        )
    elif page_index_form:
        annotation[NameObject("/Dest")] = ArrayObject(
            [NumberObject(target), NameObject("/Fit")]
        )
    else:
        annotation[NameObject("/Dest")] = ArrayObject(
            [pages[target].indirect_reference, NameObject("/Fit")]
        )
    annotations = pages[page_index].get("/Annots")
    if annotations is None:
        annotations = ArrayObject()
        pages[page_index][NameObject("/Annots")] = annotations
    annotations.append(writer._add_object(annotation))


def make_receipt(prefix, *, markers):
    """Build a 4-page receipt: conclusion, inspection P, glossary G, note S."""
    buf = BytesIO()
    writer = PdfWriter()
    pages = [writer.add_blank_page(width=595, height=842) for _ in range(4)]
    _set_content(writer, pages[0], f"{prefix}-conclusion")
    _set_content(writer, pages[1], markers["P"])
    _set_content(writer, pages[2], markers["G"])
    _set_content(writer, pages[3], markers["S"])
    # P -> conclusion (direct page reference), P -> G (named destination).
    _add_link(writer, pages, 1, 0)
    _add_link(writer, pages, 1, "G", named=True)
    # G -> P (named destination, same bookmark name in every receipt).
    _add_link(writer, pages, 2, "inspection", named=True)
    # conclusion -> S (zero-based page index form); S is a static one-way note.
    _add_link(writer, pages, 0, 3, page_index_form=True)
    writer.add_named_destination("G", 2)
    writer.add_named_destination("inspection", 1)
    writer.write(buf)
    buf.seek(0)
    return buf


def make_static_receipt(marker):
    """Two identical-on-paper pages with a single one-way link, no back jump."""
    buf = BytesIO()
    writer = PdfWriter()
    pages = [writer.add_blank_page(width=595, height=842) for _ in range(2)]
    _set_content(writer, pages[0], f"cover-{marker}")
    _set_content(writer, pages[1], f"static-{marker}")
    _add_link(writer, pages, 0, 1)
    writer.write(buf)
    buf.seek(0)
    return buf


def _specs(buf_a, buf_b):
    return [
        ReceiptSpec(
            receipt_id="甲",
            source=PdfReader(buf_a),
            order=[0, 1, 2, 3],
            conclusion=0,
            destinations=(
                ("结论", 0),
                ("检查", "inspection"),
                ("术语", "G"),
            ),
            name="jia.pdf",
        ),
        ReceiptSpec(
            receipt_id="乙",
            source=PdfReader(buf_b),
            order=[0, 1, 2, 3],
            conclusion=0,
            destinations=(
                ("结论", 0),
                ("检查", "inspection"),
                ("术语", "G"),
            ),
            name="yi.pdf",
        ),
    ]


def _resolved_links(reader):
    """Map (zero-based output page) -> list of resolved target page numbers."""
    result = {}
    for page_number, page in enumerate(reader.pages):
        targets = []
        for annotation in page.get("/Annots", []) or []:
            link = annotation.get_object()
            if link.get("/Subtype") != "/Link":
                continue
            destination = link["/Dest"] if "/Dest" in link else link["/A"]["/D"]
            if isinstance(destination, str):
                page_object = reader.named_destinations[destination].page
                targets.append(reader.get_page_number(page_object.get_object()))
            else:
                targets.append(reader.get_page_number(destination[0].get_object()))
        if targets:
            result[page_number] = targets
    return result


def test_paper_fingerprint_matches_only_identical_paper():
    buf_a = make_static_receipt("x")
    buf_b = make_static_receipt("x")
    buf_c = make_static_receipt("different")
    a = PdfReader(buf_a)
    b = PdfReader(buf_b)
    c = PdfReader(buf_c)
    assert paper_fingerprint(a.pages[1]) == paper_fingerprint(b.pages[1])
    assert paper_fingerprint(a.pages[1]) != paper_fingerprint(c.pages[1])


def test_archive_uses_minimum_physical_pages():
    buf_a = make_receipt("A", markers={"P": "P", "G": "G", "S": "S"})
    buf_b = make_receipt("B", markers={"P": "P", "G": "G", "S": "S"})
    plan = ArchivePlanner(_specs(buf_a, buf_b)).build()

    # TOC + four 甲 pages + split P/G of 乙 + the shared note S.
    assert plan.physical_page_count == 8

    content = [page for page in plan.physical_pages if not page.is_toc]
    p_pages = [page for page in content if page.source_page == 1]
    g_pages = [page for page in content if page.source_page == 2]
    s_pages = [page for page in content if page.source_page == 3]
    assert len(p_pages) == 2 and all(page.is_copy for page in p_pages)
    assert len(g_pages) == 2 and all(page.is_copy for page in g_pages)
    assert len(s_pages) == 1
    assert set(s_pages[0].receipt_ids) == {"甲", "乙"}
    assert s_pages[0].is_copy is False


def test_one_way_static_pages_are_shared_without_splitting():
    buf_a = make_static_receipt("same")
    buf_b = make_static_receipt("same")
    specs = [
        ReceiptSpec("甲", PdfReader(buf_a), [0, 1], 0),
        ReceiptSpec("乙", PdfReader(buf_b), [0, 1], 0),
    ]
    plan = ArchivePlanner(specs).build()
    # One TOC and one copy of each of the two identical pages.
    assert plan.physical_page_count == 3
    assert all(not page.is_copy for page in plan.physical_pages if not page.is_toc)


def test_every_jump_trails_back_to_source_page_and_receipt():
    buf_a = make_receipt("A", markers={"P": "P", "G": "G", "S": "S"})
    buf_b = make_receipt("B", markers={"P": "P", "G": "G", "S": "S"})
    plan = ArchivePlanner(_specs(buf_a, buf_b)).build()

    back_from_p = {
        jump.source_receipt_ids[0]: jump.target_physical_index
        for jump in plan.jumps
        if jump.source_page == 1 and jump.kind == "direct"
    }
    conclusion_pages = {
        record.receipt_id: record.physical_index
        for record in plan.entries
        if record.source_page == 0
    }
    assert back_from_p["甲"] == conclusion_pages["甲"]
    assert back_from_p["乙"] == conclusion_pages["乙"]

    # Each back jump points at a page carrying the same source page number,
    # and the physical target is reachable from the receipt owning the link.
    # A shared page serves all incoming receipts at once.
    for jump in plan.jumps:
        target_record = plan.physical_pages[jump.target_physical_index]
        assert target_record.source_page == jump.target_page
        assert set(jump.source_receipt_ids) & set(target_record.receipt_ids)


def test_same_named_toc_titles_route_inside_their_own_receipt():
    buf_a = make_receipt("A", markers={"P": "P", "G": "G", "S": "S"})
    buf_b = make_receipt("B", markers={"P": "P", "G": "G", "S": "S"})
    plan = ArchivePlanner(_specs(buf_a, buf_b)).build()

    inspection = {entry.receipt_id: entry.physical_index for entry in plan.toc_entries if entry.title == "检查"}
    p_pages = [page for page in plan.physical_pages if page.source_page == 1]
    assert inspection["甲"] == next(page.physical_index for page in p_pages if "甲" in page.receipt_ids)
    assert inspection["乙"] == next(page.physical_index for page in p_pages if "乙" in page.receipt_ids)


def test_output_pdf_resolves_all_three_destination_forms():
    buf_a = make_receipt("A", markers={"P": "P", "G": "G", "S": "S"})
    buf_b = make_receipt("B", markers={"P": "P", "G": "G", "S": "S"})
    plan = ArchivePlanner(_specs(buf_a, buf_b)).build()

    output = BytesIO()
    build_archive_pdf(plan).write(output)
    output.seek(0)
    reader = PdfReader(output)
    links = _resolved_links(reader)

    # Direct reference: each P copy returns to its own conclusion page.
    assert links[2] == [1, 3]
    assert links[6] == [5, 7]
    # Page index form: both conclusions reach the single shared note S.
    assert links[1] == [4]
    assert links[5] == [4]
    # Named destinations are isolated per split copy.
    assert set(reader.named_destinations) == {
        "G",
        "inspection",
        "G#乙",
        "inspection#乙",
    }
    assert reader.get_page_number(reader.named_destinations["G"].page.get_object()) == 3
    assert reader.get_page_number(reader.named_destinations["G#乙"].page.get_object()) == 7
    # The TOC links to every requested destination.
    toc_targets = links[0]
    assert sorted(toc_targets) == sorted(entry.physical_index for entry in plan.toc_entries)


def test_direct_page_reference_destination_form():
    buf_a = make_receipt("A", markers={"P": "P", "G": "G", "S": "S"})
    reader = PdfReader(buf_a)
    spec = ReceiptSpec(
        "甲",
        reader,
        [0, 1, 2, 3],
        0,
        destinations=(("检查页", reader.pages[1]),),
    )
    plan = ArchivePlanner([spec]).build()
    assert plan.toc_entries[0].physical_index == plan.entries[1].physical_index


def test_duplication_conflict_reports_the_two_entry_routes():
    buf_a = make_receipt("A", markers={"P": "P", "G": "G", "S": "S"})
    buf_b = make_receipt("B", markers={"P": "P", "G": "G", "S": "S"})
    specs = _specs(buf_a, buf_b)
    allowed = [
        (receipt_id, page_index)
        for receipt_id in ("甲", "乙")
        for page_index in range(4)
        if page_index != 1
    ]
    with pytest.raises(DuplicationConflictError) as exc_info:
        ArchivePlanner(specs, allowed_copy_pages=allowed).build()

    error = exc_info.value
    assert error.page_index == 1
    route_receipts = {route[0] for route in error.routes}
    assert route_receipts == {"甲", "乙"}
    # The routes explain how each receipt reaches the protected inspection page.
    assert all(1 in route[3] for route in error.routes)


def test_allowing_copy_resolves_the_conflict():
    buf_a = make_receipt("A", markers={"P": "P", "G": "G", "S": "S"})
    buf_b = make_receipt("B", markers={"P": "P", "G": "G", "S": "S"})
    specs = _specs(buf_a, buf_b)
    allowed = [(receipt_id, page_index) for receipt_id in ("甲", "乙") for page_index in range(4)]
    plan = ArchivePlanner(specs, allowed_copy_pages=allowed).build()
    assert plan.physical_page_count == 8


def test_protected_page_that_stays_shared_does_not_conflict():
    buf_a = make_receipt("A", markers={"P": "P", "G": "G", "S": "S"})
    buf_b = make_receipt("B", markers={"P": "P", "G": "G", "S": "S"})
    specs = _specs(buf_a, buf_b)
    # The static note S (page 3) is shared, never copied: forbidding it is fine.
    allowed = [
        (receipt_id, page_index)
        for receipt_id in ("甲", "乙")
        for page_index in range(4)
        if page_index != 3
    ]
    plan = ArchivePlanner(specs, allowed_copy_pages=allowed).build()
    note = [page for page in plan.physical_pages if page.source_page == 3]
    assert len(note) == 1


def test_distinct_paper_annotations_are_not_merged():
    buf_a = make_receipt("A", markers={"P": "P", "G": "G", "S": "S"})
    buf_b = make_receipt("B", markers={"P": "P", "G": "G", "S": "S"})
    # Add a non-link markup annotation to S of only the second receipt.
    reader_b = PdfReader(buf_b)
    markup = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/Highlight"),
            NameObject("/Rect"): RectangleObject([10, 10, 20, 20]),
        }
    )
    note_page = reader_b.pages[3]
    note_page[NameObject("/Annots")] = ArrayObject([markup])

    specs = [
        ReceiptSpec("甲", PdfReader(buf_a), [0, 1, 2, 3], 0),
        ReceiptSpec("乙", reader_b, [0, 1, 2, 3], 0),
    ]
    plan = ArchivePlanner(specs).build()
    note = [page for page in plan.physical_pages if page.source_page == 3]
    # The two notes now differ on paper and must not be collapsed.
    assert len(note) == 2


def test_source_documents_are_not_modified():
    buf_a = make_receipt("A", markers={"P": "P", "G": "G", "S": "S"})
    buf_b = make_receipt("B", markers={"P": "P", "G": "G", "S": "S"})
    original_a, original_b = buf_a.getvalue(), buf_b.getvalue()

    plan = ArchivePlanner(_specs(buf_a, buf_b)).build()
    output = BytesIO()
    build_archive_pdf(plan).write(output)

    assert buf_a.getvalue() == original_a
    assert buf_b.getvalue() == original_b


def test_plain_append_workflow_still_works():
    buf_a = make_receipt("A", markers={"P": "P", "G": "G", "S": "S"})
    buf_b = make_receipt("B", markers={"P": "P", "G": "G", "S": "S"})
    writer = PdfWriter()
    writer.append(buf_a)
    writer.append(buf_b, import_outline=False)
    output = BytesIO()
    writer.write(output)
    output.seek(0)
    assert len(PdfReader(output).pages) == 8


def test_toc_and_outline_fall_back_to_conclusion_without_destinations():
    buf_a = make_receipt("A", markers={"P": "P", "G": "G", "S": "S"})
    buf_b = make_receipt("B", markers={"P": "P", "G": "G", "S": "S"})
    specs = [
        ReceiptSpec("甲", PdfReader(buf_a), [0, 1, 2, 3], 0),
        ReceiptSpec("乙", PdfReader(buf_b), [0, 1, 2, 3], 0),
    ]
    plan = ArchivePlanner(specs).build()
    assert plan.toc_entries == ()

    output = BytesIO()
    build_archive_pdf(plan).write(output)
    output.seek(0)
    reader = PdfReader(output)
    # The TOC still offers one link per receipt, landing on its conclusion page.
    toc_targets = _resolved_links(reader)[0]
    conclusion = {
        record.receipt_id: record.physical_index for record in plan.entries if record.source_page == 0
    }
    assert sorted(toc_targets) == sorted([conclusion["甲"], conclusion["乙"]])
    outline_titles = [item.title for item in reader.outline]
    assert "甲" in outline_titles and "乙" in outline_titles


def test_conclusion_must_belong_to_the_archived_order():
    buf_a = make_receipt("A", markers={"P": "P", "G": "G", "S": "S"})
    spec = ReceiptSpec("甲", PdfReader(buf_a), [0, 1], 2)
    with pytest.raises(ValueError, match="conclusion page"):
        ArchivePlanner([spec]).build()


def test_link_to_excluded_page_is_dropped_without_dangling_reference():
    buf = BytesIO()
    writer = PdfWriter()
    pages = [writer.add_blank_page(width=595, height=842) for _ in range(3)]
    _set_content(writer, pages[0], "cover")
    _set_content(writer, pages[1], "middle")
    _set_content(writer, pages[2], "dropped-target")
    _add_link(writer, pages, 0, 2)
    writer.write(buf)
    buf.seek(0)

    spec = ReceiptSpec("甲", PdfReader(buf), [0, 1], 0)
    plan = ArchivePlanner([spec]).build()
    output = BytesIO()
    build_archive_pdf(plan).write(output)
    output.seek(0)
    reader = PdfReader(output)
    # The cover no longer carries the internal link to the omitted page.
    assert _resolved_links(reader).get(1, []) == []
    # Non-navigation content of the cover is still present.
    assert len(reader.pages) == plan.physical_page_count


def test_external_uri_link_is_preserved_untouched():
    from pypdf.annotations import Link as UriLink

    buf = BytesIO()
    writer = PdfWriter()
    page = writer.add_blank_page(width=595, height=842)
    writer.add_annotation(0, UriLink(rect=(0, 0, 40, 20), url="https://example.org"))
    writer.write(buf)
    buf.seek(0)

    spec = ReceiptSpec("甲", PdfReader(buf), [0], 0)
    plan = ArchivePlanner([spec]).build()
    output = BytesIO()
    build_archive_pdf(plan).write(output)
    output.seek(0)
    reader = PdfReader(output)
    annotation = reader.pages[1]["/Annots"][0].get_object()
    assert annotation["/Subtype"] == "/Link"
    assert annotation["/A"]["/S"] == "/URI"
    assert annotation["/A"]["/URI"] == "https://example.org"
    # The retained annotation is attached to its new physical page.
    page_reference = annotation["/P"]
    if hasattr(page_reference, "get_object"):
        page_reference = page_reference.get_object()
    assert page_reference == reader.pages[1]