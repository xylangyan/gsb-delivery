import pytest

from pyrsistent import (
    pmap,
    pvector,
    discard,
    inc,
    audit_transform,
    Change,
    Deletion,
    OperationRecord,
    RevisionReport,
    RowHistory,
    CheckedPMap,
    CheckedPVector,
)


def _xiaozhang_page():
    # A and D share the very same pmap row object.
    zero_row = pmap({"qty": 0, "check": False})
    return pmap({
        "rows": pvector([
            zero_row,
            pmap({"qty": 2, "check": False}),
            pmap({"qty": 3, "check": False}),
            zero_row,
        ]),
        "warehouse": "W1",
    })


def _xiaozhang_operations():
    return [
        # Delete every row whose quantity is zero.
        (["rows", lambda _key, row: row["qty"] == 0], discard),
        # Rewrite the quantity of the row now sitting at index 0.
        (["rows", 0, "qty"], 3),
        # Check every row whose quantity is now three.
        (["rows", lambda _key, row: row["qty"] == 3, "check"], True),
    ]


def test_full_xiaozhang_revision():
    page = _xiaozhang_page()
    report = audit_transform(page, _xiaozhang_operations())

    # Natively only B and C remain, both qty 3 and checked.
    assert report.revised == pmap({
        "rows": pvector([
            pmap({"qty": 3, "check": True}),
            pmap({"qty": 3, "check": True}),
        ]),
        "warehouse": "W1",
    })

    # B (original index 1) carries both batch corrections, C only the check.
    b_history = report.row_at(0)
    c_history = report.row_at(1)
    assert b_history.origin == 1
    assert list(b_history.changed_by) == [2, 3]
    assert c_history.origin == 2
    assert list(c_history.changed_by) == [3]

    # A and D keep their own original registration numbers as deletion evidence.
    deletion_a = report.deletion_of(0)
    deletion_d = report.deletion_of(3)
    assert deletion_a.seq == 1
    assert deletion_a.origin == 0
    assert deletion_a.key == 0
    assert deletion_a.value == pmap({"qty": 0, "check": False})
    assert deletion_d.seq == 1
    assert deletion_d.key == 3
    assert deletion_a.origin != deletion_d.origin


def test_index_operation_uses_current_positions():
    report = audit_transform(_xiaozhang_page(), _xiaozhang_operations())

    # The index-0 write happens after the deletions, so it hits B (origin 1),
    # never A which used to sit at index 0 in the old page.
    index_write = report.operation(2)
    assert index_write.selector == "index"
    assert [change.origin for change in index_write.changes] == [1]
    assert report.row(0).status == "deleted"


def test_shared_row_object_still_registers_twice():
    page = _xiaozhang_page()
    assert page["rows"][0] is page["rows"][3]

    report = audit_transform(page, _xiaozhang_operations())
    origins = {history.origin for history in report.deleted_rows}
    assert origins == {0, 3}
    assert len(report.deleted_rows) == 2
    assert all(history.status == "deleted" for history in report.deleted_rows)


def test_equal_rows_from_different_sources_stay_distinct():
    row_one = pmap({"qty": 5})
    row_two = pmap({"qty": 5})
    assert row_one == row_two and row_one is not row_two

    report = audit_transform(pvector([row_one, row_two]), [
        ([0, "qty"], 9),
        ([1, "qty"], 9),
    ])

    first = report.row_at(0)
    second = report.row_at(1)
    assert first.origin == 0
    assert second.origin == 1
    assert first.origin != second.origin
    assert first.initial_index == 0
    assert second.initial_index == 1


def test_revised_matches_native_transform():
    page = _xiaozhang_page()
    native = page.transform(
        _xiaozhang_operations()[0][0], discard,
        _xiaozhang_operations()[1][0], 3,
        _xiaozhang_operations()[2][0], True,
    )
    report = audit_transform(page, _xiaozhang_operations())
    assert report.revised == native
    assert report.original is page


def test_unchanged_rows_keep_their_original_objects():
    page = _xiaozhang_page()
    report = audit_transform(page, [
        (["rows", 1, "qty"], 2),  # writes the same value back
    ])

    change = report.operation(1).changes[0]
    assert isinstance(change, Change)
    assert change.changed is False
    assert change.seq == 1
    # The approved write is still recorded with its operation number.
    assert report.row_at(1).changed_by == pvector([1])
    # Nothing changed structurally: the whole page and every row are shared.
    assert report.revised is page
    assert report.revised["rows"][0] is page["rows"][0]


def test_real_change_only_copies_touched_row():
    page = _xiaozhang_page()
    report = audit_transform(page, [(["rows", 1, "qty"], 9)])

    assert report.revised is not page
    assert report.revised["rows"][0] is page["rows"][0]
    assert report.revised["rows"][2] is page["rows"][2]
    assert report.revised["rows"][1] != page["rows"][1]
    assert report.revised["warehouse"] is page["warehouse"]


def test_other_pages_sharing_the_archive_are_untouched():
    shared_archive = pmap({"rows": pvector([pmap({"qty": 1})])})
    other_page = pmap({"archive": shared_archive})

    report = audit_transform(shared_archive, [(["rows", 0, "qty"], 2)])

    assert other_page["archive"] is shared_archive
    assert shared_archive["rows"][0]["qty"] == 1
    assert report.revised["rows"][0]["qty"] == 2


def test_no_new_rows_are_created():
    rows = pvector([pmap({"qty": 1})])
    with pytest.raises(TypeError, match="never create"):
        audit_transform(rows, [([5, "qty"], 2)])
    # Existing rows can still gain an ordinary field.
    report = audit_transform(rows, [([0, "note"], "checked")])
    assert report.revised[0] == pmap({"qty": 1, "note": "checked"})
    assert report.row_at(0).changes[0].changed is True


def test_each_operation_sees_the_previous_result():
    rows = pvector([pmap({"qty": 0}), pmap({"qty": 2})])
    report = audit_transform(rows, [
        ([0, "qty"], 3),
        ([lambda _key, row: row["qty"] == 3, "check"], True),
    ])
    # The second operation sees the value written by the first one and only
    # selects row 0, not row 1.
    assert [change.origin for change in report.operation(2).changes] == [0]
    assert report.revised == pvector([
        pmap({"qty": 3, "check": True}),
        pmap({"qty": 2}),
    ])


def test_key_only_predicate_and_raw_key_on_map_rows():
    page = pmap({
        "rows": pmap({"x": pmap({"qty": 1}), "y": pmap({"qty": 2})}),
    })
    report = audit_transform(page, [
        (["rows", lambda key: key == "x", "qty"], 7),
        (["rows", "y", "qty"], inc),
    ])

    assert report.operation(1).selector == "key predicate"
    assert report.operation(2).selector == "key"
    assert report.revised["rows"] == pmap({
        "x": pmap({"qty": 7}),
        "y": pmap({"qty": 3}),
    })
    assert report.row("x").changed_by == pvector([1])
    assert report.row("y").changed_by == pvector([2])


def test_discard_on_map_rows_records_slot_and_operation():
    page = pmap({"rows": pmap({"a": pmap({"qty": 0}), "b": pmap({"qty": 1})})})
    report = audit_transform(
        page, [(["rows", lambda _key, row: row["qty"] == 0], discard)]
    )

    assert report.revised["rows"] == pmap({"b": pmap({"qty": 1})})
    deletion = report.deletion_of("a")
    assert isinstance(deletion, Deletion)
    assert deletion.seq == 1
    assert deletion.key == "a"
    assert report.row("b").status == "current"


def test_vector_discard_keeps_later_indexes_coherent():
    rows = pvector([
        pmap({"qty": 0}),
        pmap({"qty": 1}),
        pmap({"qty": 0}),
    ])
    report = audit_transform(
        rows, [( [lambda key, row: row["qty"] == 0], discard)]
    )

    assert report.revised == pvector([pmap({"qty": 1})])
    deleted = sorted(h.origin for h in report.deleted_rows)
    assert deleted == [0, 2]
    remaining = report.row_at(0)
    assert remaining.origin == 1
    assert remaining.final_index == 0


def test_lookup_by_final_index_and_original_index():
    report = audit_transform(_xiaozhang_page(), _xiaozhang_operations())

    assert isinstance(report, RevisionReport)
    assert isinstance(report.row_at(0), RowHistory)
    assert report.row_at(0).origin == 1
    assert report.rows_from(1) == pvector([report.row(1)])
    assert report.operation(1).seq == 1
    assert isinstance(report.operation(1), OperationRecord)


def test_vector_page_without_wrapper():
    rows = pvector([pmap({"qty": 1}), pmap({"qty": 2})])
    report = audit_transform(rows, [([0, "qty"], 5)])
    assert report.rows_path == ()
    assert report.revised == pvector([pmap({"qty": 5}), pmap({"qty": 2})])
    assert report.row_at(0).origin == 0


def test_static_fields_can_be_rewritten_outside_rows():
    page = pmap({
        "rows": pvector([pmap({"qty": 1})]),
        "meta": pmap({"n": 1}),
    })
    report = audit_transform(page, [(["meta", "n"], inc)])
    assert report.revised["meta"] == pmap({"n": 2})
    assert report.revised["rows"] is page["rows"]


def test_bad_predicate_arity_rejected():
    with pytest.raises(ValueError, match="1 or 2 arguments"):
        audit_transform(
            pvector([pmap({"qty": 1})]),
            [([lambda a, b, c: True], discard)],
        )


def test_replacing_or_discarding_the_row_container_is_rejected():
    page = pmap({"rows": pvector([pmap({"qty": 1})])})
    with pytest.raises(ValueError, match="row container"):
        audit_transform(page, [(["rows"], discard)])
    with pytest.raises(ValueError, match="row container"):
        audit_transform(page, [(["rows"], pvector([]))])


def test_non_persistent_container_rejected():
    with pytest.raises(TypeError, match="PMap and PVector"):
        audit_transform([pmap({"qty": 1})], [([0, "qty"], 2)])


def test_missing_row_key_rejected():
    with pytest.raises(KeyError):
        audit_transform(pmap({"items": pvector([])}), [])


def test_report_is_readable_and_persistent():
    report = audit_transform(_xiaozhang_page(), _xiaozhang_operations())
    text = report.describe()
    assert "Operation 1" in text
    assert "deleted: origin=0" in text
    assert "index 0: origin=1" in text

    # All report pieces are ordinary immutable pyrsistent objects.
    assert report.operations == pvector(report.operations)
    with pytest.raises(TypeError):
        report.operations[0] = None


def test_empty_work_order_returns_original_page():
    page = _xiaozhang_page()
    report = audit_transform(page, [])
    assert report.revised is page
    assert len(report.rows) == 4
    assert report.deleted_rows == pvector([])
    assert report.operations == pvector([])


def test_discard_of_a_field_inside_a_row_is_a_write():
    rows = pvector([pmap({"qty": 1, "note": "x"})])
    report = audit_transform(rows, [([0, "note"], discard)])

    assert report.revised == pvector([pmap({"qty": 1})])
    change = report.operation(1).changes[0]
    assert change.origin == 0
    assert change.changed is True
    assert report.deleted_rows == pvector([])


def test_negative_index_uses_the_native_position():
    rows = pvector([pmap({"qty": 1}), pmap({"qty": 2})])
    report = audit_transform(rows, [([-1, "qty"], 9)])
    assert report.row_at(1).origin == 1
    assert report.revised == pvector([pmap({"qty": 1}), pmap({"qty": 9})])


def test_callable_command_replaces_the_whole_row():
    rows = pvector([pmap({"qty": 1})])
    report = audit_transform(
        rows, [([0], lambda row: row.set("qty", row["qty"] + 10))]
    )
    assert report.revised == pvector([pmap({"qty": 11})])
    assert report.row_at(0).changes[0].before == pmap({"qty": 1})


def test_nested_field_can_be_added_to_an_existing_row():
    rows = pvector([pmap({"qty": 1})])
    report = audit_transform(rows, [([0, "detail", "price"], 42)])
    assert report.revised == pvector([
        pmap({"qty": 1, "detail": pmap({"price": 42})})
    ])


def test_selector_without_matches_records_nothing_and_creates_no_row():
    rows = pvector([pmap({"qty": 1})])
    report = audit_transform(
        rows, [([lambda _key, row: row["qty"] == 99, "qty"], 0)]
    )
    assert report.revised is rows
    assert report.operation(1).changes == pvector([])

    discard_report = audit_transform(
        rows, [([lambda _key, row: row["qty"] == 99], discard)]
    )
    assert discard_report.revised is rows
    assert discard_report.deleted_rows == pvector([])


def test_report_survives_pickling():
    import pickle

    report = audit_transform(_xiaozhang_page(), _xiaozhang_operations())
    restored = pickle.loads(pickle.dumps(report))
    assert restored.revised == report.revised
    assert restored.deletion_of(0).key == 0
    assert restored.row_at(0).changed_by == pvector([2, 3])


def test_operation_records_carry_the_command_and_selector():
    report = audit_transform(_xiaozhang_page(), _xiaozhang_operations())
    assert report.operation(1).selector == "key/value predicate"
    assert report.operation(2).selector == "index"
    assert report.operation(2).command == 3
    assert report.operation(3).command is True


def test_path_text_is_readable_and_free_of_callable_addresses():
    report = audit_transform(_xiaozhang_page(), _xiaozhang_operations())
    assert report.operation(1).path_text == (
        "/'rows'/<predicate(key, value)>"
    )
    assert report.operation(2).path_text == "/'rows'/0/'qty'"
    assert "0x" not in report.describe()


def test_custom_row_key():
    page = pmap({"items": pvector([pmap({"qty": 1})])})
    report = audit_transform(
        page, [(["items", 0, "qty"], 4)], row_key="items"
    )
    assert report.rows_path == ("items",)
    assert report.revised["items"][0]["qty"] == 4


def test_checked_containers_keep_their_types():
    class Row(CheckedPMap):
        __key_type__ = str
        __value_type__ = object

    class Rows(CheckedPVector):
        __type__ = Row

    class Page(CheckedPMap):
        __key_type__ = str
        __value_type__ = object

    page = Page.create({
        "rows": Rows.create([
            Row.create({"qty": 0}),
            Row.create({"qty": 2}),
        ]),
        "warehouse": "W",
    })
    report = audit_transform(
        page, [(["rows", lambda _key, row: row["qty"] == 0], discard)]
    )
    assert isinstance(report.revised, Page)
    assert isinstance(report.revised["rows"], Rows)
    assert report.deletion_of(0).key == 0
    assert report.deletion_of(1) is None


def test_direct_value_can_replace_a_whole_selected_row():
    rows = pvector([pmap({"qty": 1}), pmap({"qty": 1})])
    report = audit_transform(
        rows, [([lambda _key, row: row["qty"] == 1], pmap({"qty": 7}))]
    )
    assert report.revised == pvector([pmap({"qty": 7}), pmap({"qty": 7})])
    assert [change.origin for change in report.operation(1).changes] == [0, 1]

