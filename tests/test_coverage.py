import io
from decimal import Decimal

import pytest

import pyorc.coverage as coverage_module
from pyorc import CompressionKind, Reader, TypeKind, Writer
from pyorc.coverage import (
    BatchCoverage,
    CoverageError,
    Source,
    ZeroKind,
    coverage_report,
)

SCHEMA = "struct<invoice_id:int,amount:decimal(10,3)>"
SCALE = 3
UNKNOWN_TAG = 0x7A


def _build_orc(blocks, stripe_size=200):
    data = io.BytesIO()
    with Writer(
        data,
        SCHEMA,
        batch_size=1,
        stripe_size=stripe_size,
        compression=CompressionKind.NONE,
        compression_block_size=128,
        memory_block_size=64,
    ) as writer:
        for block in blocks:
            writer.writerows(block)
            writer.write_intermediate_footer()
    return io.BytesIO(data.getvalue())


def _three_stripe_bytes():
    blocks = [
        [(1, Decimal("1.20")), (2, Decimal("2.30"))],
        [(3, None), (4, None)],
        [(5, Decimal("0.005")), (6, Decimal("-0.015"))],
    ]
    return _build_orc(blocks).getvalue()


def _stripe_range(raw, stripe_index):
    reader = Reader(io.BytesIO(raw))
    stripe = reader.read_stripe(stripe_index)
    return stripe.bytes_offset, stripe.bytes_offset + stripe.bytes_length


def _drop_stripe_sum(raw, stripe_index):
    """Length preserving rewrite: turn the decimal sum field into an unknown field."""
    raw = bytearray(raw)
    lo, hi = _stripe_range(bytes(raw), stripe_index)
    needle = b"\x1a\x05-0.01"
    hits = [
        position
        for position in range(lo, hi - len(needle) + 1)
        if raw[position : position + len(needle)] == needle
    ]
    assert len(hits) == 1
    raw[hits[0]] = UNKNOWN_TAG
    return bytes(raw)


@pytest.fixture
def intact_batch():
    return io.BytesIO(_three_stripe_bytes())


@pytest.fixture
def gap_batch():
    return io.BytesIO(_drop_stripe_sum(_three_stripe_bytes(), 2))


def test_directory_kept_null_skipped_gap_resummed(gap_batch):
    report = coverage_report(gap_batch, "amount")

    assert isinstance(report, BatchCoverage)
    assert report.column == "amount"
    assert report.column_index == 2
    assert (report.precision, report.scale) == (10, SCALE)
    assert report.complete is True
    assert report.total == Decimal("3.490")
    assert report.formatted_total() == "3.490"

    stripe0, stripe1, stripe2 = report.stripes

    assert stripe0.source is Source.DIRECTORY
    assert stripe0.subtotal == Decimal("3.5")
    assert stripe0.formatted_subtotal() == "3.500"
    assert stripe0.number_of_values == 2
    assert stripe0.zero_kind is ZeroKind.NOT_ZERO

    assert stripe1.source is Source.DIRECTORY
    assert stripe1.number_of_values == 0
    assert stripe1.has_null is True
    assert stripe1.zero_kind is ZeroKind.NULL_ONLY
    assert stripe1.subtotal == Decimal(0)
    assert "body skipped" in stripe1.note

    assert stripe2.source is Source.RECALCULATED
    assert stripe2.subtotal == Decimal("-0.010")
    assert stripe2.number_of_values == 2
    assert report.recalculated_stripes == (2,)
    assert report.read_stripes == (2,)
    assert report.missing_stripes == ()

    for stripe in report.stripes:
        assert stripe.scale == SCALE
        assert stripe.bytes_length > 0
        assert stripe.rows == 2


def test_only_gap_stripe_body_is_read(gap_batch):
    report = coverage_report(gap_batch, 2)
    assert report.read_stripes == (2,)
    assert report.recalculated_stripes == (2,)
    assert all(
        stripe.source is not Source.RECALCULATED
        for stripe in (report.stripes[0], report.stripes[1])
    )


def test_file_footer_sum_is_still_present_over_gap(gap_batch):
    reader = Reader(gap_batch)
    assert reader[2].statistics["sum"] == Decimal("3.49")

    gap_batch.seek(0)
    report = coverage_report(gap_batch, "amount")
    assert report.naive_file_sum == Decimal("3.49")
    assert report.file_level_misleading is True
    assert report.total == Decimal("3.490")


def test_offline_gap_is_not_a_final_amount(gap_batch):
    report = coverage_report(gap_batch, "amount", unavailable=(2,))

    assert report.complete is False
    assert report.total is None
    assert report.formatted_total() == "UNAVAILABLE"
    assert report.missing_stripes == (2,)
    assert report.read_stripes == ()
    assert report.recalculated_stripes == ()

    stripe2 = report.stripes[2]
    assert stripe2.source is Source.MISSING
    assert stripe2.subtotal is None
    assert stripe2.formatted_subtotal() == "-"
    assert stripe2.zero_kind is ZeroKind.UNKNOWN
    assert "offline" in stripe2.note

    assert report.proven_subtotal == Decimal("3.500")
    assert report.naive_file_sum == Decimal("3.49")
    assert report.file_level_misleading is True


def test_intact_file_needs_no_body_reads(intact_batch):
    report = coverage_report(intact_batch, "amount")
    assert report.complete is True
    assert report.read_stripes == ()
    assert report.recalculated_stripes == ()
    assert report.total == Decimal("3.490")
    assert report.file_level_misleading is False
    sources = [stripe.source for stripe in report.stripes]
    assert sources == [Source.DIRECTORY, Source.DIRECTORY, Source.DIRECTORY]


def test_null_only_and_net_zero_are_distinct():
    all_null = _build_orc([[(1, None), (2, None)]])
    null_report = coverage_report(all_null, "amount")
    null_stripe = null_report.stripes[0]
    assert null_stripe.zero_kind is ZeroKind.NULL_ONLY
    assert null_stripe.number_of_values == 0
    assert null_stripe.subtotal == Decimal(0)
    assert null_stripe.source is Source.DIRECTORY
    assert null_report.read_stripes == ()

    net_zero = _build_orc([[(1, Decimal("0.010")), (2, Decimal("-0.010"))]])
    zero_report = coverage_report(net_zero, "amount")
    zero_stripe = zero_report.stripes[0]
    assert zero_stripe.zero_kind is ZeroKind.NET_ZERO
    assert zero_stripe.number_of_values == 2
    assert zero_stripe.has_null is False
    assert zero_stripe.subtotal == Decimal(0)
    assert zero_stripe.formatted_subtotal() == "0.000"
    assert zero_stripe.source is Source.DIRECTORY

    description = null_report.describe() + "\n" + zero_report.describe()
    assert "null-only zero" in description
    assert "net zero" in description


def test_report_marks_stripe_and_scale(gap_batch):
    report = coverage_report(gap_batch, "amount")
    text = report.describe()
    assert "stripe 0" in text and "stripe 1" in text and "stripe 2" in text
    assert "decimal(10,3)" in text
    assert "adopted scale 3" in text
    assert "bytes {0}..".format(report.stripes[2].bytes_offset) in text
    assert "3.490" in text
    assert "source=recalculated" in text
    assert "source=directory" in text


def test_offline_report_lists_proven_and_gap(gap_batch):
    report = coverage_report(gap_batch, "amount", unavailable=(2,))
    text = report.describe()
    assert "UNAVAILABLE" in text
    assert "missing directory coverage on stripes (2,)" in text
    assert "proven subtotal from covered stripes: 3.500" in text
    assert "present despite a stripe sum gap" in text


def test_directory_body_count_mismatch_raises(gap_batch):
    raw = bytearray(gap_batch.getvalue())
    lo, hi = _stripe_range(bytes(raw), 2)
    needle = b"\x08\x02\x32\x16"
    hits = [
        position
        for position in range(lo, hi - len(needle) + 1)
        if raw[position : position + len(needle)] == needle
    ]
    assert len(hits) == 1
    raw[hits[0] + 1] = 3
    corrupted = io.BytesIO(bytes(raw))
    assert Reader(corrupted).read_stripe(2)[2].statistics["number_of_values"] == 3

    corrupted.seek(0)
    with pytest.raises(CoverageError, match="non-null values"):
        coverage_report(corrupted, "amount")


def test_column_index_and_name_resolve_the_same_way(intact_batch):
    by_name = coverage_report(intact_batch, "amount")
    intact_batch.seek(0)
    by_index = coverage_report(intact_batch, 2)
    assert by_name.column_index == by_index.column_index == 2
    assert by_name.total == by_index.total == Decimal("3.490")


def test_non_decimal_column_rejected(intact_batch):
    with pytest.raises(TypeError, match="sum coverage"):
        coverage_report(intact_batch, "invoice_id")


def test_unknown_column_rejected(intact_batch):
    with pytest.raises(KeyError):
        coverage_report(intact_batch, "missing")


def test_amount_column_is_decimal_kind(gap_batch):
    report = coverage_report(gap_batch, "amount")
    reader = Reader(gap_batch)
    assert reader.schema.fields["amount"].kind is TypeKind.DECIMAL
    assert all(stripe.precision == 10 for stripe in report.stripes)


def test_invalid_unavailable_index_raises(intact_batch):
    with pytest.raises(IndexError, match="Unavailable stripe indices"):
        coverage_report(intact_batch, "amount", unavailable=(3,))


def test_offline_without_gap_does_not_break_total(intact_batch):
    report = coverage_report(intact_batch, "amount", unavailable=(0, 1))
    assert report.complete is True
    assert report.total == Decimal("3.490")
    assert report.missing_stripes == ()
    assert report.read_stripes == ()
    assert report.stripes[0].source is Source.DIRECTORY


def test_multiple_gaps_share_one_projected_reader(monkeypatch):
    blocks = [
        [(1, Decimal("0.005")), (2, Decimal("-0.015"))],
        [(3, None), (4, None)],
        [(5, Decimal("0.005")), (6, Decimal("-0.015"))],
    ]
    raw = _build_orc(blocks).getvalue()
    raw = _drop_stripe_sum(raw, 0)
    raw = _drop_stripe_sum(raw, 2)

    constructions = {"count": 0}
    original_reader = coverage_module.Reader

    def counting_reader(stream, *args, **kwargs):
        if kwargs.get("column_names"):
            constructions["count"] += 1
        return original_reader(stream, *args, **kwargs)

    monkeypatch.setattr(coverage_module, "Reader", counting_reader)

    report = coverage_report(io.BytesIO(raw), "amount")
    assert report.complete is True
    assert report.recalculated_stripes == (0, 2)
    assert report.read_stripes == (0, 2)
    assert report.stripes[0].source is Source.RECALCULATED
    assert report.stripes[2].source is Source.RECALCULATED
    assert report.stripes[1].zero_kind is ZeroKind.NULL_ONLY
    assert constructions["count"] == 1
    assert report.total == Decimal("-0.020")
