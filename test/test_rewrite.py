from __future__ import annotations

import pytest

from v8serialize import dumps
from v8serialize.constants import SerializationTag
from v8serialize.jstypes import JSArray, JSObject
from v8serialize.rewrite import (
    ApprovalSheet,
    BackReference,
    ByteSpan,
    FreshArray,
    FreshObject,
    KeepOriginal,
    OneByteText,
    RewriteNoPlanError,
    Scalar,
    Slot,
    find_value,
    parse_document,
    rewrite,
)


def _sample() -> bytes:
    a = JSObject()
    return dumps(JSArray([JSObject(p=None), a, None, a]))


def test_sample_layout() -> None:
    data = _sample()
    doc = parse_document(data)
    assert doc.registrations[1].span == ByteSpan(4, 11)
    assert doc.registrations[2].span == ByteSpan(11, 14)
    assert find_value(doc, [2]).span == ByteSpan(14, 15)
    assert find_value(doc, [3]).span == ByteSpan(15, 17)
    assert doc.references[0].target_id == 2


def test_signed_reference_forces_array_not_text() -> None:
    data = _sample()
    sheet = ApprovalSheet(
        slots=[
            Slot((4, 11), [FreshArray([]), OneByteText("x")]),
            Slot((14, 15), [FreshArray([]), OneByteText("x")]),
        ],
        signed_spans=[ByteSpan(15, 17)],
    )
    result = rewrite(data, sheet)
    assert result.choices == (FreshArray([]), OneByteText("x"))
    assert result.data[15:17] == data[15:17]
    assert result.changed_bytes == 10
    out = result.decode()
    assert isinstance(out, JSArray)
    assert isinstance(out[0], JSArray)
    assert out[1] is out[3]
    assert out[2] == "x"
    result.verify_signed_spans(data)


def test_text_does_not_preserve_identity() -> None:
    data = _sample()
    sheet = ApprovalSheet(
        slots=[
            Slot((4, 11), [OneByteText("x")]),
            Slot((14, 15), [FreshArray([])]),
        ],
        signed_spans=[ByteSpan(15, 17)],
    )
    with pytest.raises(RewriteNoPlanError):
        rewrite(data, sheet)


def test_untouched_equal_objects_keep_identity() -> None:
    first, second = JSObject(x=1), JSObject(x=1)
    data = dumps(JSArray([first, second]))
    doc = parse_document(data)
    assert len(doc.registrations) == 3
    result = rewrite(data, ApprovalSheet(slots=[]))
    assert result.data == data
    out = result.decode()
    assert out[0] is not out[1]
    assert type(out[0]) is JSObject and type(out[1]) is JSObject
    assert out[0] == out[1]


def test_keep_original_form() -> None:
    data = _sample()
    slot = Slot((4, 11), [KeepOriginal()])
    result = rewrite(data, ApprovalSheet(slots=[slot]))
    assert result.data == data
    assert result.choices == (KeepOriginal(),)


def test_back_reference_form_collapses_to_same_object() -> None:
    a = JSObject(v=1)
    b = JSObject(v=2)
    c = JSObject(a=a)
    data = dumps(JSArray([a, b, c]))
    doc = parse_document(data)

    slot = Slot(doc.registrations[2].span, [BackReference(1), FreshObject(v=2)])
    result = rewrite(data, ApprovalSheet(slots=[slot]))
    assert result.choices in ((BackReference(1),), (FreshObject(v=2),))
    out = result.decode()
    assert out[1] is not out[0]
    assert out[2]["a"] is out[0]


def test_reference_width_boundary() -> None:
    # Cross-references at 127/129 straddle the point where a reference id
    # needs a second varint byte.
    objects = [JSObject(i=i) for i in range(130)]
    objects[127]["peer"] = objects[129]
    objects[129]["peer"] = objects[127]
    data = dumps(JSArray(objects))
    doc = parse_document(data)

    # Replacing an unreferenced neighbour with the same number of registrations
    # must preserve the cross references, including the two-byte ^128.
    result = rewrite(
        data,
        ApprovalSheet(slots=[Slot(doc.registrations[126].span, [FreshObject(i=126)])]),
    )
    out = result.decode()
    rows = list(out.array)
    by_i = {row["i"]: row for row in rows if isinstance(row, JSObject)}
    assert by_i[129]["peer"] is by_i[127]
    assert by_i[127]["peer"] is by_i[129]
    assert result.data.find(bytes([SerializationTag.kObjectReference, 0x80, 0x01])) >= 0


def test_removing_referenced_object_is_rejected() -> None:
    a = JSObject(v=1)
    b = JSObject(a=a)
    data = dumps(JSArray([a, b]))
    doc = parse_document(data)
    with pytest.raises(RewriteNoPlanError) as exc_info:
        rewrite(
            data,
            ApprovalSheet(slots=[Slot(doc.registrations[1].span, [OneByteText("x")])]),
        )
    assert exc_info.value.violations
    assert exc_info.value.violations[0].kind == "reference"


def test_forward_back_reference_is_rejected() -> None:
    a = JSObject(v=1)
    b = JSObject(v=2)
    data = dumps(JSArray([a, b]))
    doc = parse_document(data)
    with pytest.raises(RewriteNoPlanError) as exc_info:
        rewrite(
            data,
            ApprovalSheet(slots=[Slot(doc.registrations[1].span, [BackReference(2)])]),
        )
    assert exc_info.value.violations[0].kind == "target"


def test_no_plan_reports_reference_violation() -> None:
    a = JSObject(v=1)
    b = JSObject(v=2)
    c = JSObject(a=a)
    data = dumps(JSArray([a, b, c]))
    doc = parse_document(data)
    sheet = ApprovalSheet(slots=[Slot(doc.registrations[1].span, [OneByteText("x")])])
    with pytest.raises(RewriteNoPlanError) as exc_info:
        rewrite(data, sheet)
    assert exc_info.value.violations
    assert "reference" in str(exc_info.value)


def test_changed_bytes_and_tie_break_by_form_order() -> None:
    data = dumps(JSArray([JSObject(v=1), JSObject(v=2)]))
    doc = parse_document(data)
    first = doc.registrations[1].span
    sheet = ApprovalSheet(
        slots=[
            Slot(first, [FreshArray([]), OneByteText("x")]),
        ]
    )
    result = rewrite(data, sheet)
    # Both forms produce a 1-byte difference at the start; the first approved
    # form wins the tie.
    assert result.choices == (FreshArray([]),)


def test_scalar_forms() -> None:
    data = dumps([10, 20, 30])
    doc = parse_document(data)
    values = [v for v in doc.values if v.tag is SerializationTag.kUint32]
    result = rewrite(
        data,
        ApprovalSheet(slots=[Slot(values[0].span, [Scalar(99), Scalar(100)])]),
    )
    assert list(result.decode().array)[:3] == [99, 20, 30]


def test_both_text_same_size_but_reference_breaks() -> None:
    data = _sample()
    sheet = ApprovalSheet(
        slots=[
            Slot((4, 11), [OneByteText("x")]),
            Slot((14, 15), [OneByteText("x")]),
        ],
        signed_spans=[ByteSpan(15, 17)],
    )
    with pytest.raises(RewriteNoPlanError):
        rewrite(data, sheet)


def test_empty_array_and_text_are_same_size_and_text_is_infeasible() -> None:
    data = _sample()
    doc = parse_document(data)
    # The empty dense array and the one-byte text both occupy 5 bytes, but the
    # text removes the array's only object registration while the empty array
    # keeps its count. With a surviving ^2 back-reference, only the array keeps
    # the target id, regardless of the approved-form order.
    for forms in (
        [FreshArray([]), OneByteText("x")],
        [OneByteText("x"), FreshArray([])],
    ):
        result = rewrite(
            data, ApprovalSheet(slots=[Slot(doc.registrations[1].span, forms)])
        )
        assert result.choices == (FreshArray([]),)


def test_fresh_equal_value_is_distinct_public_object() -> None:
    a, b = JSObject(v=1), JSObject(v=1)
    data = dumps(JSArray([a, b]))
    doc = parse_document(data)
    result = rewrite(
        data,
        ApprovalSheet(
            slots=[Slot(doc.registrations[1].span, [FreshObject(v=1)])],
        ),
    )
    out = result.decode()
    assert out[0] is not out[1]
    assert out[0] == out[1]


def test_replacing_a_referenced_target_is_rejected_even_with_equal_value() -> None:
    a = JSObject(v=1)
    b = JSObject(ref=a)
    data = dumps(JSArray([a, b]))
    doc = parse_document(data)
    with pytest.raises(RewriteNoPlanError) as exc_info:
        rewrite(
            data,
            ApprovalSheet(slots=[Slot(doc.registrations[1].span, [FreshObject(v=1)])]),
        )
    assert exc_info.value.violations[0].kind == "reference"


def test_tie_break_between_feasible_forms_uses_sheet_order() -> None:
    data = dumps([10, 20, 30])
    doc = parse_document(data)
    values = [v for v in doc.values if v.tag is SerializationTag.kUint32]
    # Both scalars produce the same byte length and differ by one byte; the
    # first approved form must win the tie.
    forward = rewrite(
        data, ApprovalSheet(slots=[Slot(values[0].span, [Scalar(11), Scalar(12)])])
    )
    reverse = rewrite(
        data, ApprovalSheet(slots=[Slot(values[0].span, [Scalar(12), Scalar(11)])])
    )
    assert forward.choices == (Scalar(11),)
    assert reverse.choices == (Scalar(12),)


def test_adjacent_slots_reuse_same_form_without_replanning() -> None:
    values_list = list(range(200))
    data = dumps(values_list)
    doc = parse_document(data)
    values = [v for v in doc.values if v.tag is SerializationTag.kUint32]
    slots = [Slot(v.span, [Scalar(7)]) for v in values[:20]]
    result = rewrite(data, ApprovalSheet(slots=slots))
    out = list(result.decode().array)
    assert out[:20] == [7] * 20
    assert out[20:] == values_list[20:]


def test_cross_references_and_reference_width_boundary() -> None:
    spare_p = JSObject(slot="p")
    spare_q = JSObject(slot="q")
    leaves = [JSObject(i=i) for i in range(130)]
    leaves[127]["peer"] = leaves[129]
    leaves[129]["peer"] = leaves[127]
    data = dumps(JSArray([spare_p, spare_q, *leaves]))
    doc = parse_document(data)

    # The cross-references target ids 130 and 131, whose varints need two
    # bytes (0x80 0x01 / 0x80 0x02). A replacement that removes one spare
    # object shifts those ids and must be rejected; one that collapses to a
    # back-reference keeps the bytes small but also removes a registration.
    ref_spans = [r.span for r in doc.references if int(r.target_id) >= 130]
    signed = [
        ByteSpan(r.span.start, r.span.end)
        for r in doc.references
        if int(r.target_id) >= 130
    ]
    assert ref_spans

    # Replace a spare object with an equal-registration-count fresh object so
    # the later ids do not shift; text (which removes a registration) must be
    # rejected.
    p_span = doc.registrations[1].span
    q_span = doc.registrations[2].span
    # Keep p as-is; replace q with a back-reference to p. Removing q's
    # registration would shift the later cross-referenced ids, so the planner
    # must also keep q's registration count by choosing a form that does so.
    sheet = ApprovalSheet(
        slots=[
            Slot(p_span, [KeepOriginal()]),
            Slot(q_span, [FreshObject(slot="z"), OneByteText("x")]),
        ],
        signed_spans=signed,
    )
    result = rewrite(data, sheet)
    out = result.decode()
    rows = list(out.array)[2:]
    by_i = {row["i"]: row for row in rows}
    assert by_i[129]["peer"] is by_i[127]
    assert by_i[127]["peer"] is by_i[129]
    # At least one surviving reference still uses a two-byte id.
    out_doc = parse_document(result.data)
    assert any((r.span.length > 2) for r in out_doc.references), (
        "expected a two-byte reference id in the output"
    )

    # A plan removing the registration that holds id 130 is rejected even
    # when the new value has the same fields.
    t = doc.registrations[130].span
    with pytest.raises(RewriteNoPlanError) as exc_info:
        rewrite(
            data,
            ApprovalSheet(slots=[Slot(t, [FreshObject(i=127)])]),
        )
    assert exc_info.value.violations[0].kind == "reference"
