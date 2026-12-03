import pytest

from json_repair import repair_json
from src.json_repair.stream_signoff import (
    PATH_MISSING,
    PATH_PRESENT,
    PATH_TYPE_ERROR,
    STATUS_CONFLICT,
    STATUS_ERROR,
    STATUS_INDETERMINATE,
    STATUS_SIGNED,
    STATUS_STRING_PREFIX,
    ContinuationTicket,
    StreamSignOff,
    sign_off,
    stream_preview,
)
from src.json_repair.utils.constants import MISSING_VALUE


def test_stream_preview_uses_stream_stable_entry_only() -> None:
    prefix = '{"key": "val\\'
    assert stream_preview(prefix) == repair_json(prefix, return_objects=True, stream_stable=True)
    report = StreamSignOff(
        prefix,
        [
            ContinuationTicket("nl", 'n"}', len(prefix), terminal=True),
            ContinuationTicket("bs", '\\"}', len(prefix), terminal=True),
        ],
    ).sign_off([("key",)])
    assert report.preview == {"key": "val"}
    field = report.fields[0]
    # The preview is never itself the signed value when completions diverge.
    assert field.status == STATUS_STRING_PREFIX
    assert field.signed
    assert field.signed_value == "val"
    assert field.unconfirmed_suffix is True
    assert [w.value for w in field.witnesses] == ["val\n", "val\\"]
    assert all(w.valid_json for w in field.witnesses)


def test_backslash_split_signs_prefix_until_dispatch_confirms() -> None:
    prefix = '{"key": "val\\'
    desk = StreamSignOff(
        prefix,
        [
            ContinuationTicket("nl", 'n"}', len(prefix), terminal=True),
            ContinuationTicket("bs", '\\"}', len(prefix), terminal=True),
        ],
    )
    field = desk.sign_off([("key",)]).fields[0]
    assert field.status == STATUS_STRING_PREFIX
    assert field.signed_value == "val"
    assert field.unconfirmed_suffix is True
    assert field.reopen_dispatch_ids == frozenset({"nl", "bs"})

    sealed = desk.advance('n"}', "nl")
    assert sealed.sealed is True
    confirmed = sealed.sign_off([("key",)]).fields[0]
    assert confirmed.status == STATUS_SIGNED
    assert confirmed.signed_value == "val\n"
    assert confirmed.unconfirmed_suffix is False
    assert confirmed.witnesses[0].dispatch_chain == ()
    assert confirmed.witnesses[0].valid_json is True

    # The old checkpoint remains available for reopening and keeps the weaker claim.
    reopened = desk.sign_off([("key",)]).fields[0]
    assert reopened.status == STATUS_STRING_PREFIX
    assert reopened.signed_value == "val"


def test_null_missing_and_empty_string_are_accounted_separately() -> None:
    prefix = '{"a": 1'
    desk = StreamSignOff(
        prefix,
        [
            ContinuationTicket("null", ', "b": null}', len(prefix), terminal=True),
            ContinuationTicket("empty", ', "b": ""}', len(prefix), terminal=True),
            ContinuationTicket("absent", "}", len(prefix), terminal=True),
        ],
    )
    field = desk.sign_off([("b",)]).fields[0]
    assert field.status == STATUS_CONFLICT
    assert field.signed is False
    assert field.signed_value is MISSING_VALUE
    categories = [(w.category, w.value) for w in field.witnesses]
    assert (PATH_PRESENT, None) in categories
    assert (PATH_PRESENT, "") in categories
    assert (PATH_MISSING, MISSING_VALUE) in categories
    assert field.conflict_witness is not None

    # An explicit null and an absent field cannot both be signed as blank.
    null_vs_absent = (
        StreamSignOff(
            prefix,
            [
                ContinuationTicket("null", ', "b": null}', len(prefix), terminal=True),
                ContinuationTicket("absent", "}", len(prefix), terminal=True),
            ],
        )
        .sign_off([("b",)])
        .fields[0]
    )
    assert null_vs_absent.status == STATUS_CONFLICT


def test_shared_dispatch_binds_one_value_and_witnesses_share_chains() -> None:
    prefix = '{"x": "ab'
    desk = StreamSignOff(
        prefix,
        [
            ContinuationTicket("a", "xy", len(prefix)),
            ContinuationTicket("b", "pq", len(prefix)),
            ContinuationTicket("c", '"}', len(prefix) + 2, terminal=True),
        ],
    )
    report = desk.sign_off([("x",), ("x", "tail")])
    assert [completion.dispatch_chain for completion in report.completions] == [("a", "c"), ("b", "c")]
    values = report.fields[0]
    assert values.status == STATUS_STRING_PREFIX
    assert values.signed_value == "ab"
    assert {w.value for w in values.witnesses} == {"abxy", "abpq"}
    # Both paths are witnessed against the same chains, not independent optima.
    nested = report.fields[1]
    assert all(w.category == PATH_TYPE_ERROR for w in nested.witnesses)
    assert [w.dispatch_chain for w in nested.witnesses] == [("a", "c"), ("b", "c")]

    with pytest.raises(ValueError, match="already bound"):
        StreamSignOff(prefix, [ContinuationTicket("a", "xy", len(prefix)), ContinuationTicket("a", "zz", len(prefix))])


def test_cross_path_optimistic_values_do_not_combine_across_dispatches() -> None:
    prefix = '{"x": 1'
    desk = StreamSignOff(
        prefix,
        [
            ContinuationTicket("a", ', "y": 10}', len(prefix), terminal=True),
            ContinuationTicket("b", ', "y": 20}', len(prefix), terminal=True),
        ],
    )
    report = desk.sign_off([("x",), ("y",)])
    x_field, y_field = report.fields
    assert x_field.status == STATUS_SIGNED
    assert x_field.signed_value == 1
    assert y_field.status == STATUS_CONFLICT
    assert [(w.dispatch_chain, w.value) for w in y_field.witnesses] == [(("a",), 10), (("b",), 20)]
    assert y_field.conflict_witness is not None


def test_common_prefix_is_codepoint_based_for_multibyte_strings() -> None:
    prefix = '{"名": "你'
    field = (
        StreamSignOff(
            prefix,
            [
                ContinuationTicket("hao", '好"}', len(prefix), terminal=True),
                ContinuationTicket("men", '们"}', len(prefix), terminal=True),
            ],
        )
        .sign_off([("名",)])
        .fields[0]
    )
    assert field.status == STATUS_STRING_PREFIX
    assert field.signed_value == "你"
    assert field.unconfirmed_suffix is True


def test_equal_non_string_values_are_signed_but_types_are_not_mixed() -> None:
    prefix = '{"a": 1, "b": tr'
    field = StreamSignOff(
        prefix,
        [
            ContinuationTicket("ue", "ue}", len(prefix), terminal=True),
            ContinuationTicket("ail", "ail}", len(prefix), terminal=True),
        ],
    ).sign_off([("a",), ("b",)])
    assert field.fields[0].status == STATUS_SIGNED
    assert field.fields[0].signed_value == 1

    prefix_bool_int = '{"v": '
    mixed = (
        StreamSignOff(
            prefix_bool_int,
            [
                ContinuationTicket("t", "true}", len(prefix_bool_int), terminal=True),
                ContinuationTicket("o", "1}", len(prefix_bool_int), terminal=True),
            ],
        )
        .sign_off([("v",)])
        .fields[0]
    )
    assert mixed.status == STATUS_CONFLICT
    witness_values = [w.value for w in mixed.witnesses]
    assert {type(value) for value in witness_values} == {bool, int}
    assert any(value is True for value in witness_values)
    assert any(type(value) is int for value in witness_values)


def test_path_errors_are_classified_like_the_frozen_entry() -> None:
    prefix = '{"a": [1], "b": 1'
    desk = StreamSignOff(
        prefix,
        [
            ContinuationTicket("end", "}", len(prefix), terminal=True),
            ContinuationTicket("more", ', "c": null}', len(prefix), terminal=True),
        ],
    )
    report = desk.sign_off([("b", "z"), ("missing",), ("a", 9), ("a", "x")])
    by_path = {field.path: field for field in report.fields}
    assert by_path[("b", "z")].status == STATUS_ERROR
    assert all(w.category == PATH_TYPE_ERROR for w in by_path[("b", "z")].witnesses)
    # Uniformly absent object keys and out-of-range indexes are signable absences.
    missing_field = by_path[("missing",)]
    assert missing_field.status == STATUS_SIGNED
    assert missing_field.signed_value is MISSING_VALUE
    assert all(w.category == PATH_MISSING for w in missing_field.witnesses)
    out_of_range = by_path[("a", 9)]
    assert out_of_range.status == STATUS_SIGNED
    assert out_of_range.signed_value is MISSING_VALUE
    assert all(w.category == PATH_MISSING for w in out_of_range.witnesses)
    # A string index into a list is a type mismatch, not an absence.
    assert by_path[("a", "x")].status == STATUS_ERROR
    assert all(w.category == PATH_TYPE_ERROR for w in by_path[("a", "x")].witnesses)


def test_absent_and_null_diverge_into_conflict() -> None:
    prefix = '{"a": 1'
    report = StreamSignOff(
        prefix,
        [
            ContinuationTicket("null", ', "b": null}', len(prefix), terminal=True),
            ContinuationTicket("absent", "}", len(prefix), terminal=True),
        ],
    ).sign_off([("b",)])
    field = report.fields[0]
    assert field.status == STATUS_CONFLICT
    assert {w.category for w in field.witnesses} == {PATH_PRESENT, PATH_MISSING}


def test_indeterminate_when_no_terminal_completion_exists() -> None:
    prefix = '{"a": 1'
    desk = StreamSignOff(prefix, [ContinuationTicket("loop", ",", len(prefix), terminal=False)])
    report = desk.sign_off([("a",)])
    assert report.completions == ()
    assert report.fields[0].status == STATUS_INDETERMINATE
    assert report.unreachable_dispatch_ids == frozenset()


def test_unreachable_dispatch_is_reported() -> None:
    prefix = '{"a": 1'
    desk = StreamSignOff(
        prefix,
        [
            ContinuationTicket("end", "}", len(prefix), terminal=True),
            ContinuationTicket("ghost", "x", len(prefix) + 10),
        ],
    )
    report = desk.sign_off([("a",)])
    assert report.available_dispatch_ids == frozenset({"end"})
    assert report.unreachable_dispatch_ids == frozenset({"ghost"})


def test_incomplete_utf8_is_rejected() -> None:
    broken = '{"名": "你'.encode()[:-1]
    with pytest.raises(ValueError, match="complete UTF-8"):
        StreamSignOff(broken)
    with pytest.raises(ValueError, match="complete UTF-8"):
        stream_preview(broken)


def test_advance_validates_dispatch_fragment_and_position() -> None:
    prefix = '{"k": "'
    desk = StreamSignOff(prefix, [ContinuationTicket("a", "xy", len(prefix))])
    with pytest.raises(ValueError, match="Unknown dispatch"):
        desk.advance("xy", "zz")
    with pytest.raises(ValueError, match="does not match"):
        desk.advance("qq", "a")
    with pytest.raises(ValueError, match="position"):
        StreamSignOff(prefix, [ContinuationTicket("late", "xy", len(prefix) + 3)]).advance("xy", "late")


def test_non_terminal_advance_narrows_the_plan_and_keeps_prefix() -> None:
    prefix = '{"k": "'
    desk = StreamSignOff(
        prefix,
        [
            ContinuationTicket("a", "xy", len(prefix)),
            ContinuationTicket("b", "pq", len(prefix)),
            ContinuationTicket("c", '"}', len(prefix) + 2, terminal=True),
        ],
    )
    step = desk.advance("xy", "a")
    assert step.sealed is False
    assert step.received == prefix + "xy"
    report = step.sign_off([("k",)])
    assert [completion.dispatch_chain for completion in report.completions] == [("c",)]
    assert report.fields[0].status == STATUS_SIGNED
    assert report.fields[0].signed_value == "xy"


def test_repaired_only_completion_is_a_legal_witness() -> None:
    # Single-quoted documents are not stdlib-valid but are approved via json_repair.
    prefix = "{'k': 'va"
    desk = StreamSignOff(
        prefix,
        [
            ContinuationTicket("l", "l'}", len(prefix), terminal=True),
            ContinuationTicket("x", "x'}", len(prefix), terminal=True),
        ],
    )
    report = desk.sign_off([("k",)])
    assert all(completion.valid_json is False for completion in report.completions)
    field = report.fields[0]
    assert field.status == STATUS_STRING_PREFIX
    assert field.signed_value == "va"
    assert [w.value for w in field.witnesses] == ["val", "vax"]


def test_sealed_checkpoint_repairs_the_authentic_document_once() -> None:
    document = '{"k": "v", "tail": [1, 2'
    desk = StreamSignOff(document, sealed=True)
    assert desk.sealed is True
    report = desk.sign_off([("k",), ("tail",)])
    assert len(report.completions) == 1
    assert report.completions[0].document == document
    assert report.completions[0].valid_json is False
    assert report.for_path(("k",)).status == STATUS_SIGNED
    assert report.for_path(("k",)).signed_value == "v"
    with pytest.raises(KeyError):
        report.for_path(("unknown",))


def test_documents_are_repaired_once_and_shared_across_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    prefix = '{"a": 1, "b": "'
    desk = StreamSignOff(
        prefix,
        [
            ContinuationTicket("x", 'x"}', len(prefix), terminal=True),
            ContinuationTicket("y", 'y"}', len(prefix), terminal=True),
        ],
    )
    calls: list[str] = []
    original = repair_json

    def counting(document: str, **kwargs: object) -> object:
        if not kwargs.get("stream_stable"):
            calls.append(document)
        return original(document, **kwargs)

    monkeypatch.setattr("src.json_repair.stream_signoff.repair_json", counting)
    # Two paths over two completions repair each assembled document only once.
    desk.sign_off([("a",), ("b",)])
    documents = [completion.document for completion in desk._enumerate_completions()]
    assert set(calls) == set(documents)
    assert len(calls) == len(documents)


def test_convenience_sign_off_wrapper() -> None:
    prefix = '{"a": '
    report = sign_off(
        prefix,
        [("a",)],
        [
            ContinuationTicket("n", "null}", len(prefix), terminal=True),
            ContinuationTicket("t", "true}", len(prefix), terminal=True),
        ],
    )
    field = report.fields[0]
    assert field.status == STATUS_CONFLICT
    assert {w.value for w in field.witnesses} == {None, True}
    # The preview may already surface the dangling value as an empty string;
    # it stays display-only and never becomes the signed value.
    assert field.preview_category == PATH_PRESENT
    assert field.preview_value == ""
    assert field.signed_value is MISSING_VALUE


def test_negative_positions_are_rejected() -> None:
    with pytest.raises(ValueError, match="negative"):
        ContinuationTicket("bad", "x", -1)


def test_in_range_array_index_resolves_through_the_list_branch() -> None:
    first_item = 10
    prefix = '{"a": [10'
    report = StreamSignOff(
        prefix,
        [
            ContinuationTicket("short", "]}", len(prefix), terminal=True),
            ContinuationTicket("long", ", 20]}", len(prefix), terminal=True),
        ],
    ).sign_off([("a", 0), ("a", 1)])
    first, second = report.fields
    assert first.status == STATUS_SIGNED
    assert first.signed_value == first_item
    # The longer array may add index 1; the shorter one leaves it absent.
    assert second.status == STATUS_CONFLICT
    assert [w.category for w in second.witnesses] == [PATH_MISSING, PATH_PRESENT]


def test_cyclic_non_terminal_ticket_is_cut_without_looping() -> None:
    prefix = '{"a": 1'
    desk = StreamSignOff(prefix, [ContinuationTicket("spin", "", len(prefix), terminal=False)])
    report = desk.sign_off([("a",)])
    assert report.completions == ()
    assert report.fields[0].status == STATUS_INDETERMINATE


def test_distinct_dispatches_assembling_one_document_are_deduplicated() -> None:
    prefix = '{"a": 1'
    report = StreamSignOff(
        prefix,
        [
            ContinuationTicket("first", "}", len(prefix), terminal=True),
            ContinuationTicket("second", "}", len(prefix), terminal=True),
        ],
    ).sign_off([("a",)])
    assert len(report.completions) == 1
    assert report.completions[0].dispatch_chain == ("first",)
    assert report.fields[0].status == STATUS_SIGNED


def test_conflict_search_skips_witnesses_that_agree_on_non_present_category() -> None:
    prefix = '{"a": 1'
    report = StreamSignOff(
        prefix,
        [
            ContinuationTicket("absent-one", "}", len(prefix), terminal=True),
            ContinuationTicket("absent-two", ', "c": 2}', len(prefix), terminal=True),
            ContinuationTicket("null-b", ', "b": null}', len(prefix), terminal=True),
        ],
    ).sign_off([("b",)])
    field = report.fields[0]
    assert field.status == STATUS_CONFLICT
    assert [w.category for w in field.witnesses] == [PATH_MISSING, PATH_MISSING, PATH_PRESENT]
    assert field.conflict_witness is not None
    assert field.conflict_witness.dispatch_chain == ("null-b",)
