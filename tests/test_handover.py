"""Tests for pypdf._handover (approval-sheet driven handover packages)."""

from io import BytesIO

import pytest

from pypdf import (
    AnnotationEntry,
    ApprovalSheet,
    AssociatedFileEntry,
    CatalogEntry,
    EntryAction,
    EntryApproval,
    HandoverError,
    PdfReader,
    PdfWriter,
    StreamReference,
    build_handover_package,
)
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    IndirectObject,
    NameObject,
    NullObject,
    NumberObject,
    StreamObject,
    TextStringObject,
)

QUOTE = b"superseded quotation"
ANNEX = b"approved annex"


def _embedded_file_stream(writer: PdfWriter, data: bytes) -> IndirectObject:
    stream = DecodedStreamObject()
    stream.set_data(data)
    stream[NameObject("/Type")] = NameObject("/EmbeddedFile")
    return writer._add_object(stream)


def _paperclip(writer: PdfWriter, filespec_ref: IndirectObject) -> IndirectObject:
    annotation = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/FileAttachment"),
            NameObject("/Rect"): ArrayObject([NumberObject(0), NumberObject(0), NumberObject(10), NumberObject(10)]),
            NameObject("/Name"): NameObject("/PushPin"),
            NameObject("/FS"): filespec_ref,
        }
    )
    return writer._add_object(annotation)


def _build_original(extra_reference: bool = False) -> tuple[bytes, int]:
    """Build the original PDF bytes and the id of the name-tree leaf."""
    writer = PdfWriter()
    # Objects 1-3: the writer's default /Info, /Pages and catalog.
    for _ in range(16):
        writer._add_object(NullObject())  # 4..19
    fs20 = writer._add_object(DictionaryObject())  # 20
    fs21 = writer._add_object(DictionaryObject())  # 21
    fs22 = writer._add_object(DictionaryObject())  # 22
    for _ in range(17):
        writer._add_object(NullObject())  # 23..39
    stream40 = _embedded_file_stream(writer, QUOTE)  # 40 (revoked)
    stream41 = _embedded_file_stream(writer, ANNEX)  # 41 (still approved)
    stream42 = _embedded_file_stream(writer, QUOTE)  # 42 (same bytes as 40)
    assert (fs20.idnum, fs21.idnum, fs22.idnum) == (20, 21, 22)
    assert (stream40.idnum, stream41.idnum, stream42.idnum) == (40, 41, 42)

    ef_shared = writer._add_object(DictionaryObject({NameObject("/F"): stream40, NameObject("/UF"): stream41}))
    ef22 = writer._add_object(DictionaryObject({NameObject("/F"): stream42, NameObject("/UF"): stream42}))
    for ref, name, ef in (
        (fs20, "quote.pdf", ef_shared),
        (fs21, "quote-page1.pdf", ef_shared),
        (fs22, "quote-page2.pdf", ef22),
    ):
        filespec = writer.get_object(ref)
        filespec.update(
            {
                NameObject("/Type"): NameObject("/Filespec"),
                NameObject("/F"): TextStringObject(name),
                NameObject("/UF"): TextStringObject(name),
                NameObject("/EF"): ef,
            }
        )

    # The document /AF and the first page /AF share one array: [20, 22].
    af_array = writer._add_object(ArrayObject([fs20, fs22]))
    paperclip1 = _paperclip(writer, fs21)
    paperclip2 = _paperclip(writer, fs22)
    leaf = writer._add_object(
        DictionaryObject({NameObject("/Names"): ArrayObject([TextStringObject("公开报价"), fs20])})
    )

    page1 = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Page"),
            NameObject("/MediaBox"): ArrayObject(
                [NumberObject(0), NumberObject(0), NumberObject(612), NumberObject(792)]
            ),
            NameObject("/Resources"): DictionaryObject(),
            NameObject("/Annots"): ArrayObject([paperclip1]),
            NameObject("/AF"): af_array,
        }
    )
    page1_ref = writer._add_object(page1)
    page2 = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Page"),
            NameObject("/MediaBox"): ArrayObject(
                [NumberObject(0), NumberObject(0), NumberObject(612), NumberObject(792)]
            ),
            NameObject("/Resources"): DictionaryObject(),
            NameObject("/Annots"): ArrayObject([paperclip2]),
        }
    )
    if extra_reference:
        # A reference to the revoked stream outside any attachment entry.
        page2[NameObject("/Other")] = stream40
    page2_ref = writer._add_object(page2)
    pages = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Pages"),
                NameObject("/Kids"): ArrayObject([page1_ref, page2_ref]),
                NameObject("/Count"): NumberObject(2),
            }
        )
    )
    page1[NameObject("/Parent")] = pages
    page2[NameObject("/Parent")] = pages
    root = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Catalog"),
            NameObject("/Pages"): pages,
            NameObject("/Names"): DictionaryObject({NameObject("/EmbeddedFiles"): leaf}),
            NameObject("/AF"): af_array,
        }
    )
    writer._add_object(root)
    writer._root_object = root

    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue(), leaf.idnum


def _full_sheet(leaf_id: int) -> ApprovalSheet:
    return ApprovalSheet(
        revoked_streams=(StreamReference(40, 0),),
        approvals=(
            EntryApproval(
                CatalogEntry(key="公开报价", leaf=StreamReference(leaf_id, 0)),
                EntryAction.REPLACE,
                b"approved-name",
            ),
            EntryApproval(AssociatedFileEntry(page=None, index=0), EntryAction.CLOSE),
            EntryApproval(
                AssociatedFileEntry(page=0, index=0),
                EntryAction.REPLACE,
                b"approved-page",
            ),
            EntryApproval(
                AnnotationEntry(page=0, annotation=0),
                EntryAction.REPLACE,
                b"approved-page",
            ),
            EntryApproval(AssociatedFileEntry(page=None, index=1), EntryAction.KEEP),
            EntryApproval(AssociatedFileEntry(page=0, index=1), EntryAction.KEEP),
        ),
    )


def _ef_of_filespec(filespec: DictionaryObject) -> DictionaryObject:
    return filespec["/EF"].get_object()


def _embedded_file_contents(pdf: PdfReader) -> list[bytes]:
    contents = []
    for idnum in range(1, pdf.trailer["/Size"]):
        obj = pdf.get_object(IndirectObject(idnum, 0, pdf))
        if isinstance(obj, StreamObject) and obj.get("/Type") == "/EmbeddedFile":
            contents.append(obj.get_data())
    return contents


def _reachable_ids(pdf: PdfReader) -> set[int]:
    seen = set()
    stack = [pdf.trailer.raw_get("/Root")]
    if pdf.trailer.raw_get("/Info") is not None:
        stack.append(pdf.trailer.raw_get("/Info"))
    while stack:
        obj = stack.pop()
        if isinstance(obj, IndirectObject):
            if obj.idnum in seen:
                continue
            seen.add(obj.idnum)
            obj = obj.get_object()
        if isinstance(obj, DictionaryObject):
            stack.extend(obj.values())
        elif isinstance(obj, ArrayObject):
            stack.extend(obj)
    return seen


def test_handover_package_follows_approval_sheet():
    data, leaf_id = _build_original()
    reader = PdfReader(BytesIO(data))
    result = build_handover_package(reader, _full_sheet(leaf_id))
    out = PdfReader(BytesIO(result.pdf_bytes))

    # The catalog entry reads the approved replacement through /F and still
    # delivers stream 41 through /UF.
    names = out.root_object["/Names"]["/EmbeddedFiles"]["/Names"]
    assert str(names[0]) == "公开报价"
    ef = _ef_of_filespec(names[1].get_object())
    assert ef["/F"].get_object().get_data() == b"approved-name"
    assert ef["/UF"].get_object().get_data() == ANNEX

    # The document /AF only holds the original second element (FileSpec 22).
    document_af = out.root_object["/AF"]
    assert len(document_af) == 1
    filespec = document_af[0].get_object()
    assert filespec["/F"] == "quote-page2.pdf"
    ef = _ef_of_filespec(filespec)
    assert ef["/F"].get_object().get_data() == QUOTE  # stream 42
    assert ef["/UF"].get_object().get_data() == QUOTE

    # The first page /AF still has two entries; the first one was replaced.
    page1 = out.pages[0]
    page_af = page1["/AF"]
    assert len(page_af) == 2
    ef = _ef_of_filespec(page_af[0].get_object())
    assert ef["/F"].get_object().get_data() == b"approved-page"
    assert ef["/UF"].get_object().get_data() == ANNEX
    assert page_af[1].get_object()["/F"] == "quote-page2.pdf"

    # The first page paperclip reads the approved replacement through /F.
    annotation = page1["/Annots"][0].get_object()
    assert annotation["/Subtype"] == "/FileAttachment"
    ef = _ef_of_filespec(annotation["/FS"].get_object())
    assert ef["/F"].get_object().get_data() == b"approved-page"
    assert ef["/UF"].get_object().get_data() == ANNEX

    # The second page still opens its own stream 42.
    page2 = out.pages[1]
    filespec = page2["/Annots"][0].get_object()["/FS"].get_object()
    assert filespec["/F"] == "quote-page2.pdf"
    ef = _ef_of_filespec(filespec)
    assert ef["/F"].get_object().get_data() == QUOTE
    assert ef["/UF"].get_object().get_data() == QUOTE

    # No object content carried over from stream 40 remains, not even
    # unreferenced; stream 42's identical bytes stay (exactly once).
    assert sorted(_embedded_file_contents(out)) == sorted(
        [ANNEX, QUOTE, b"approved-name", b"approved-page", b"approved-page"]
    )
    everything = set()
    for idnum in range(1, out.trailer["/Size"]):
        obj = out.get_object(IndirectObject(idnum, 0, out))
        if obj is not None and not isinstance(obj, NullObject):
            everything.add(idnum)
    assert _reachable_ids(out) == everything

    # The original document is untouched and still delivers stream 40.
    assert reader.get_object(IndirectObject(40, 0, reader)).get_data() == QUOTE
    assert len(reader.root_object["/AF"]) == 2


def test_manifest_maps_original_entries_to_product_objects():
    data, leaf_id = _build_original()
    result = build_handover_package(PdfReader(BytesIO(data)), _full_sheet(leaf_id))
    out = PdfReader(BytesIO(result.pdf_bytes))
    manifest = {entry.locator: entry for entry in result.manifest}
    assert len(result.manifest) == 7

    def product_data(ref: StreamReference) -> bytes:
        return out.get_object(IndirectObject(ref.idnum, ref.generation, out)).get_data()

    catalog = manifest[CatalogEntry("公开报价", StreamReference(leaf_id, 0))]
    assert catalog.action == "replaced"
    assert catalog.filespec == StreamReference(20, 0)
    assert catalog.original_streams == {
        "/F": StreamReference(40, 0),
        "/UF": StreamReference(41, 0),
    }
    assert product_data(catalog.product_streams["/F"]) == b"approved-name"
    assert product_data(catalog.product_streams["/UF"]) == ANNEX

    closed = manifest[AssociatedFileEntry(None, 0)]
    assert closed.action == "closed"
    assert closed.filespec == StreamReference(20, 0)
    assert closed.original_streams["/F"] == StreamReference(40, 0)
    assert closed.product_filespec is None
    assert closed.product_streams == {"/F": None, "/UF": None}

    page_entry = manifest[AssociatedFileEntry(0, 0)]
    assert page_entry.action == "replaced"
    assert product_data(page_entry.product_streams["/F"]) == b"approved-page"
    assert product_data(page_entry.product_streams["/UF"]) == ANNEX

    paperclip = manifest[AnnotationEntry(0, 0)]
    assert paperclip.action == "replaced"
    assert paperclip.filespec == StreamReference(21, 0)
    assert product_data(paperclip.product_streams["/F"]) == b"approved-page"
    assert product_data(paperclip.product_streams["/UF"]) == ANNEX

    for locator in (AssociatedFileEntry(None, 1), AssociatedFileEntry(0, 1)):
        kept = manifest[locator]
        assert kept.action == "kept"
        assert kept.filespec == StreamReference(22, 0)
        assert kept.original_streams["/F"] == StreamReference(42, 0)
        assert product_data(kept.product_streams["/F"]) == QUOTE
        assert product_data(kept.product_streams["/UF"]) == QUOTE

    page2_paperclip = manifest[AnnotationEntry(1, 0)]
    assert page2_paperclip.action == "kept"
    assert page2_paperclip.filespec == StreamReference(22, 0)
    assert product_data(page2_paperclip.product_streams["/F"]) == QUOTE


def test_undisposed_entry_is_rejected_and_original_stays_usable():
    data, leaf_id = _build_original()
    reader = PdfReader(BytesIO(data))
    full = _full_sheet(leaf_id)
    # Resubmit the sheet without the replacement for the first page paperclip.
    sheet = ApprovalSheet(
        revoked_streams=full.revoked_streams,
        approvals=tuple(
            approval for approval in full.approvals if approval.locator != AnnotationEntry(page=0, annotation=0)
        ),
    )
    with pytest.raises(HandoverError) as exc_info:
        build_handover_package(reader, sheet)
    message = str(exc_info.value)
    assert "annotation 0 on page 0" in message
    assert "40 0 R" in message

    # The original is still usable for the next approval sheet.
    result = build_handover_package(reader, full)
    out = PdfReader(BytesIO(result.pdf_bytes))
    annotation = out.pages[0]["/Annots"][0].get_object()
    ef = _ef_of_filespec(annotation["/FS"].get_object())
    assert ef["/F"].get_object().get_data() == b"approved-page"


def test_conflicting_approvals_are_rejected():
    data, _leaf_id = _build_original()
    sheet = ApprovalSheet(
        revoked_streams=(StreamReference(40, 0),),
        approvals=(
            EntryApproval(AssociatedFileEntry(None, 0), EntryAction.CLOSE),
            EntryApproval(AssociatedFileEntry(None, 0), EntryAction.REPLACE, b"other"),
        ),
    )
    with pytest.raises(HandoverError, match="conflicting approvals"):
        build_handover_package(PdfReader(BytesIO(data)), sheet)


def test_revoked_stream_reachable_elsewhere_is_rejected():
    data, leaf_id = _build_original(extra_reference=True)
    with pytest.raises(HandoverError) as exc_info:
        build_handover_package(PdfReader(BytesIO(data)), _full_sheet(leaf_id))
    message = str(exc_info.value)
    assert "revoked stream 40 0 R is still referenced at" in message
    assert "/Other" in message


def test_identical_duplicate_approvals_are_tolerated():
    data, leaf_id = _build_original()
    sheet = _full_sheet(leaf_id)
    duplicated = ApprovalSheet(
        revoked_streams=sheet.revoked_streams,
        approvals=(*sheet.approvals, sheet.approvals[1]),
    )
    result = build_handover_package(PdfReader(BytesIO(data)), duplicated)
    assert len(result.manifest) == 7


def test_catalog_entry_matched_by_key_only(tmp_path):
    data, leaf_id = _build_original()
    sheet = _full_sheet(leaf_id)
    by_key = ApprovalSheet(
        revoked_streams=sheet.revoked_streams,
        approvals=(
            EntryApproval(CatalogEntry(key="公开报价"), EntryAction.REPLACE, b"approved-name"),
            *sheet.approvals[1:],
        ),
    )
    result = build_handover_package(PdfReader(BytesIO(data)), by_key)
    out = PdfReader(BytesIO(result.pdf_bytes))
    names = out.root_object["/Names"]["/EmbeddedFiles"]["/Names"]
    ef = _ef_of_filespec(names[1].get_object())
    assert ef["/F"].get_object().get_data() == b"approved-name"

    target = tmp_path / "new-handover.pdf"
    result.write(target)
    assert target.read_bytes() == result.pdf_bytes


def test_encrypted_input_is_out_of_scope():
    data, leaf_id = _build_original()
    writer = PdfWriter(BytesIO(data))
    writer.encrypt("secret")
    buffer = BytesIO()
    writer.write(buffer)
    with pytest.raises(HandoverError, match="encrypted"):
        build_handover_package(PdfReader(buffer), _full_sheet(leaf_id))


def test_entry_approval_validation():
    with pytest.raises(ValueError, match="requires replacement content"):
        EntryApproval(AssociatedFileEntry(None, 0), EntryAction.REPLACE)
    with pytest.raises(ValueError, match="only meaningful for a replace"):
        EntryApproval(AssociatedFileEntry(None, 0), EntryAction.CLOSE, b"x")


def test_unknown_entry_is_rejected():
    data, _leaf_id = _build_original()
    sheet = ApprovalSheet(
        revoked_streams=(StreamReference(40, 0),),
        approvals=(EntryApproval(AnnotationEntry(page=5, annotation=0), EntryAction.CLOSE),),
    )
    with pytest.raises(HandoverError, match="no entry found"):
        build_handover_package(PdfReader(BytesIO(data)), sheet)
