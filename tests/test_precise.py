from fractions import Fraction

import pytest

import ciso8601
import precise
from precise import (
    ExportInfeasible,
    PreciseError,
    difference,
    difference_nanoseconds,
    export_legacy,
    make_window,
    naive_labels,
    order,
    parse_batch,
    parse_precise,
    range_query,
    verify_export,
)

A = "2024-03-01T00:59:59.999999999+01:00"
B = "2024-02-29T23:59:59.999999999Z"
C = "2024-03-01T00:00:00Z"
D = "2024-02-29T23:59:59.999999998Z"


def test_equal_instant_records_are_not_merged():
    labels = parse_batch([A, B, C, D])
    a, b, c, d = labels
    # A and B are the same actual instant, but stay two distinct records.
    assert a.key == b.key
    assert a.raw != b.raw
    assert len(order(labels)) == 4
    # D is genuinely one nanosecond earlier than A/B.
    assert difference_nanoseconds(a, d) == 1
    # A to C is exactly one nanosecond.
    assert difference_nanoseconds(c, a) == 1
    assert difference(c, a) == Fraction(1, 1_000_000_000)


def test_declared_fraction_digits_and_standard_utc_value():
    a, b, c, d = parse_batch([A, B, C, D])
    assert a.utc_value == "2024-02-29T23:59:59.999999999Z"
    assert b.utc_value == "2024-02-29T23:59:59.999999999Z"
    assert c.utc_value == "2024-03-01T00:00:00Z"
    assert (a.fraction_digits, b.fraction_digits, c.fraction_digits, d.fraction_digits) == (
        9,
        9,
        0,
        9,
    )


def test_trailing_zeros_keep_declared_digits_but_stay_equal():
    padded = parse_precise("2024-02-29T23:59:59.99999999900Z")
    b = parse_precise(B)
    assert padded.fraction_digits == 11
    assert padded.utc_value == "2024-02-29T23:59:59.99999999900Z"
    assert padded.key == b.key


def test_order_keeps_occurrence_for_equal_instants():
    labels = parse_batch([A, B, C, D])
    ordered = order(labels)
    assert [label.raw for label in ordered] == [D, A, B, C]
    assert [label.occurrence for label in ordered] == [3, 0, 1, 2]


def test_range_query_half_open():
    labels = parse_batch([A, B, C, D])
    # [B, C) yields exactly A and B, in input order.
    assert [label.raw for label in range_query(labels, B, C)] == [A, B]
    # D is before the window; C is excluded by the half-open bound.
    assert [label.raw for label in range_query(labels, D, C)] == [D, A, B]
    assert [label.raw for label in range_query(labels, D, C, profile="iso")] == [D, A, B]
    # Bounds may be PreciseLabel objects too.
    b, c = parse_precise(B), parse_precise(C)
    assert [label.raw for label in range_query(labels, b, c)] == [A, B]


def test_naive_label_kept_with_provenance_but_not_in_utc_order():
    naive = parse_precise("2024-03-01T00:00:00.123456789")
    assert not naive.aware
    assert naive.naive_value == "2024-03-01T00:00:00.123456789"
    assert naive.fraction_digits == 9
    assert naive.raw == "2024-03-01T00:00:00.123456789"
    labels = parse_batch([A, B, C, D]) + [naive]
    assert naive not in order(labels)
    assert naive not in range_query(labels, D, C)
    assert naive_labels(labels) == [naive]
    with pytest.raises(PreciseError):
        naive.utc_value


def test_midnight_24_supported_by_normal_profile():
    label = parse_precise("2024-02-29T24:00:00.000000000Z", profile="iso")
    c = parse_precise(C)
    assert label.key == c.key
    assert label.fraction_digits == 9
    assert label.utc_value == "2024-03-01T00:00:00.000000000Z"


def test_midnight_24_rejected_by_strict_profile():
    with pytest.raises(ValueError, match="24"):
        parse_precise("2024-02-29T24:00:00.000000000Z", profile="rfc3339")


def test_midnight_24_with_nonzero_fraction_is_not_signed_as_midnight():
    raw = "2024-02-29T24:00:00.000000001Z"
    # The old entry accepts it only because it truncates the fraction first.
    assert ciso8601.parse_datetime(raw).hour == 0
    # The precise report must flag the conflict instead of signing midnight.
    with pytest.raises(PreciseError, match="24:00:00"):
        parse_precise(raw, profile="iso")


def test_nonconforming_labels_fail_with_original_errors():
    with pytest.raises(ValueError, match="month"):
        parse_precise("2024-13-01T00:00:00Z", profile="iso")
    with pytest.raises(ValueError):
        parse_precise("2024-02-29T235959Z", profile="rfc3339")
    with pytest.raises(ValueError):
        parse_precise("not a timestamp", profile="iso")
    with pytest.raises(ValueError, match="unknown profile"):
        parse_precise(B, profile="martian")


def test_existing_datetime_interface_unchanged():
    assert ciso8601.parse_datetime(B).microsecond == 999999
    assert ciso8601.parse_datetime(A).utcoffset().total_seconds() == 3600


WINDOW_LO = "2024-02-29T23:59:59.999999Z"
WINDOW_HI = "2024-03-01T00:00:00Z"
WINDOW_HI_EXTENDED = "2024-03-01T00:00:00.000001Z"


def _signed_batch():
    # A, B signed as one equal-time group; D signed strictly before it.
    labels = parse_batch([A, B, D], profile="rfc3339")
    groups = [[2], [0, 1]]
    return labels, groups


def test_export_infeasible_under_original_window():
    labels, groups = _signed_batch()
    window = make_window(WINDOW_LO, WINDOW_HI, profile="rfc3339")
    # All three precise originals are inside the window, so every label is
    # forced onto the previous grid cell and D cannot stay ahead of A/B.
    with pytest.raises(ExportInfeasible) as excinfo:
        export_legacy(labels, groups, windows=[window])
    failure = excinfo.value
    assert sorted(failure.occurrences) == [0, 1, 2]
    assert failure.windows == ((WINDOW_LO, WINDOW_HI),)
    assert sorted(failure.labels) == sorted([A, B, D])


def test_export_with_extended_window():
    labels, groups = _signed_batch()
    window = make_window(WINDOW_LO, WINDOW_HI_EXTENDED, profile="rfc3339")
    result = export_legacy(labels, groups, windows=[window])
    by_occurrence = {record.occurrence: record for record in result.records}

    # D keeps the previous grid cell; A and B share the post-midnight cell.
    assert by_occurrence[2].exported == "2024-02-29T23:59:59.999999Z"
    assert by_occurrence[0].exported == "2024-03-01T00:00:00.000000Z"
    assert by_occurrence[1].exported == "2024-03-01T00:00:00.000000Z"

    # The shared midnight still traces back to each original literal.
    assert by_occurrence[0].original.raw == A
    assert by_occurrence[1].original.raw == B
    assert "+01:00" in by_occurrence[0].original.raw

    # Minimal total absolute shift: 998ns back for D, 1ns forward for A/B.
    assert by_occurrence[2].shift_nanoseconds == -998
    assert by_occurrence[0].shift_nanoseconds == 1
    assert by_occurrence[1].shift_nanoseconds == 1

    # The window is echoed as UTC half-open bounds.
    assert result.windows == ((WINDOW_LO, WINDOW_HI_EXTENDED),)

    # Read the stored labels back through the strict entry point.
    report = verify_export(result, groups, windows=[window])
    assert report.ok, report.problems
    assert report.memberships == ((0, 1, 2),)
    # Real gap between D's cell and the shared A/B cell: one microsecond.
    assert report.group_deltas == (Fraction(1000),)


def test_export_on_grid_label_is_never_moved():
    on_grid = parse_precise("2024-02-29T23:59:59.999999Z", profile="rfc3339")
    result = export_legacy([on_grid], [[0]])
    assert result.records[0].exported == "2024-02-29T23:59:59.999999Z"
    assert result.records[0].shift == 0


def test_export_tie_prefers_earlier_grid():
    half = parse_precise("2024-02-29T23:59:59.9999995Z", profile="rfc3339")
    result = export_legacy([half], [[0]])
    assert result.records[0].exported == "2024-02-29T23:59:59.999999Z"
    assert result.records[0].shift_nanoseconds == -500


def test_export_prefers_minimal_total_error():
    late = parse_precise("2024-02-29T23:59:59.9999999Z", profile="rfc3339")
    result = export_legacy([late], [[0]])
    assert result.records[0].exported == "2024-03-01T00:00:00.000000Z"
    assert result.records[0].shift_nanoseconds == 100


def test_export_preserves_window_membership():
    label = parse_precise("2024-03-01T00:00:00.0000016Z", profile="rfc3339")
    window = make_window(WINDOW_LO, "2024-03-01T00:00:00.0000015Z", profile="rfc3339")
    # The precise original is past the window, so snapping down into the
    # window is forbidden; only the next cell keeps membership identical.
    result = export_legacy([label], [[0]], windows=[window])
    assert result.records[0].exported == "2024-03-01T00:00:00.000002Z"
    report = verify_export(result, [[0]], windows=[window])
    assert report.ok, report.problems
    assert report.memberships == ((),)


def test_export_rejects_naive_labels():
    naive = parse_precise("2024-03-01T00:00:00.5")
    with pytest.raises(PreciseError, match="naive"):
        export_legacy([naive], [[0]])


def test_export_requires_complete_groups():
    labels, _ = _signed_batch()
    with pytest.raises(ValueError, match="groups"):
        export_legacy(labels, [[0, 1]])
