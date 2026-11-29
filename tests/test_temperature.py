"""Tests for the temperature-log delta/absolute correction model."""

import pytest

from bitstring import Bits, Reader
from bitstring.temperature import (
    CorrectionOrder,
    IncompleteTailError,
    ShiftFormat,
    TemperatureVolume,
    apply_corrections,
    correct,
    ue_code,
    ue_code_length,
)


def read_volume_readings(volume: TemperatureVolume) -> list[int]:
    """Independently decode a volume's complete records with a plain Reader."""
    fmt = volume.fmt
    reader = Reader(volume.bits)
    cumulative = 0
    readings = []
    # Only walk the complete records; any incomplete tail is not a record.
    for record in volume.parsed.records:
        if reader.read_value("bool"):
            cumulative = reader.read_value(f"u{fmt.absolute_width}")
            if fmt.aligns_after("absolute", record.record_number):
                reader.align(fmt.alignment)
        else:
            cumulative += reader.read_value("ue")
            if fmt.aligns_after("delta", record.record_number):
                reader.align(fmt.alignment)
        readings.append(cumulative)
    return readings


def test_ue_code_matches_bitstring_dtype():
    assert ue_code(0).bin == "1"
    assert ue_code(1).bin == "010"
    assert ue_code_length(0) == 1
    assert ue_code_length(1) == 3
    for value in range(20):
        assert ue_code(value) == Bits(ue=value)
        assert len(ue_code(value)) == ue_code_length(value)


def test_build_and_parse_roundtrip():
    fmt = ShiftFormat(absolute_width=4, alignment=8, pad_deltas=True)
    volume = TemperatureVolume.build(
        fmt, [("delta", 2), ("delta", 1), ("absolute", 5), ("delta", 3)])
    assert len(volume.parsed) == 4
    assert volume.parsed.readings() == [2, 3, 5, 8]
    assert read_volume_readings(volume) == [2, 3, 5, 8]
    # Records are bit addressed and deltas were padded to the 8-bit boundary.
    assert volume.parsed.record(0).start == 0
    assert volume.parsed.record(1).start == 8


def test_correction_grows_code_from_one_to_three_bits_tight_deltas():
    # Sample one: tightly packed deltas, padding only at absolute reports.
    # The absolute report ends two bits before an 8-bit boundary, so the old
    # stream holds two padding bits there which the shifted new stream uses up.
    fmt = ShiftFormat(absolute_width=3, alignment=8, pad_deltas=False)
    volume = TemperatureVolume.build(
        fmt,
        [("delta", 0), ("delta", 2), ("delta", 1),
         ("absolute", 6), ("delta", 2), ("delta", 1)],
        name="old-roll")
    old_bits = volume.bits
    assert volume.parsed.record(3).body_end == 14  # two padding bits to 16
    order = CorrectionOrder(record_number=0, new_delta=1)
    result = correct(volume, order)

    # The corrected code itself grows from 1 bit ('1') to 3 bits ('010').
    mapping0 = result.mapping_for(0)
    assert mapping0.old_end - mapping0.old_start == 2  # marker + one-bit code
    assert mapping0.new_end - mapping0.new_start == 4  # marker + three-bit code

    # The following delta body is copied verbatim yet yields the new cumulative.
    old_body = volume.bits[volume.parsed.record(1).body_start:volume.parsed.record(1).body_end]
    new_body = result.new_volume.bits[result.mapping_for(1).new_start + 1:
                                     result.mapping_for(1).new_start + 1 + len(old_body)]
    assert old_body == new_body
    # Readings change up to but not including the absolute report's own reading.
    assert list(result.readings_changed) == [0, 1, 2]
    assert result.mapping_for(3).new_cumulative == result.mapping_for(3).old_cumulative == 6
    # The absolute report's bit start is still two bits late.
    assert result.mapping_for(3).new_start == volume.parsed.record(3).start + 2
    # The absolute alignment burns two fewer padding bits and restores the position.
    assert result.mapping_for(4).new_start == volume.parsed.record(4).start
    assert result.reuse_from_record == 4

    # Fresh Reader decodes the new volume normally, and it matches old readings
    # from the closing absolute onwards.
    new_readings = read_volume_readings(result.new_volume)
    old_readings = volume.parsed.readings()
    assert new_readings == [1, 3, 4, 6, 8, 9]
    assert new_readings[3:] == old_readings[3:]

    # The old volume is untouched and still reads as it always did.
    assert volume.bits == old_bits
    assert read_volume_readings(volume) == [0, 2, 3, 6, 8, 9]


def test_correction_position_converges_before_cumulative_periodic_alignment():
    # Sample two: an intermediate delta alignment burns two pad bits, so the
    # position returns to its old place while the cumulative reading stays
    # wrong until a later absolute report resets it.
    fmt = ShiftFormat(absolute_width=3, alignment=8, align_every=2)
    volume = TemperatureVolume.build(
        fmt,
        [("delta", 0), ("delta", 0), ("delta", 1),
         ("absolute", 6), ("delta", 1), ("absolute", 2), ("delta", 1)],
        name="second-sample")
    result = correct(volume, CorrectionOrder(0, 1))

    position_reconverges = next(
        m.record_number for m in result.mappings if m.new_start == m.old_start
        and m.record_number > 0)
    readings_reconverge = next(
        m.record_number for m in result.mappings
        if m.new_cumulative == m.old_cumulative and m.record_number > 0)
    assert position_reconverges < readings_reconverge
    assert position_reconverges == 2 and readings_reconverge == 3

    # At the position-convergence record the cumulative is still wrong.
    early = result.mapping_for(position_reconverges)
    assert early.new_start == early.old_start
    assert early.new_cumulative != early.old_cumulative
    # Only the record between the correction and that alignment actually moved.
    assert list(result.positions_shifted) == [1]

    # Nothing after the reuse point moves, and reused bits are identical.
    assert result.reuse_from_record == 4
    reused = result.new_volume.bits[result.mapping_for(4).new_start:
                                    result.new_volume.parsed.complete_end]
    original = volume.bits[volume.parsed.record(4).start:volume.parsed.complete_end]
    assert reused == original

    # A fresh Reader decodes the whole corrected volume; readings only settle
    # at the later absolute report.
    assert read_volume_readings(result.new_volume) == [1, 1, 2, 6, 7, 2, 3]
    assert list(result.readings_changed) == [0, 1, 2]


def test_padding_every_delta_keeps_all_positions_fixed():
    # With a slot for every delta, a grown code never shifts later records.
    fmt = ShiftFormat(absolute_width=4, alignment=8, pad_deltas=True)
    volume = TemperatureVolume.build(
        fmt, [("delta", 0), ("delta", 5), ("delta", 3), ("absolute", 4)])
    result = correct(volume, CorrectionOrder(0, 1))
    assert len(list(result.positions_shifted)) == 0
    assert read_volume_readings(result.new_volume) == [1, 6, 9, 4]


def test_neither_matching_position_nor_matching_value_stops_review_early():
    # Tight-delta stream where the first absolute does not sit on an alignment
    # that absorbs the shift, so position and value converge at different times.
    fmt = ShiftFormat(absolute_width=3, alignment=8, pad_deltas=False)
    volume = TemperatureVolume.build(
        fmt,
        [("delta", 0), ("delta", 0), ("delta", 4),
         ("absolute", 7), ("delta", 0), ("absolute", 1), ("delta", 0)])
    result = correct(volume, CorrectionOrder(0, 1))
    # The internal verification would have raised if either condition alone
    # was treated as convergence; explicitly assert both ranges are reported.
    assert result.positions_shifted.stop > result.readings_changed.stop or \
        result.readings_changed.stop > result.positions_shifted.stop
    assert read_volume_readings(result.new_volume) == [1, 1, 5, 7, 7, 1, 1]


def test_legacy_query_keeps_original_number_section_and_reading():
    fmt = ShiftFormat(absolute_width=4, alignment=8, pad_deltas=False)
    volume = TemperatureVolume.build(
        fmt, [("delta", 0), ("delta", 2), ("absolute", 5)], name="old-roll")
    query = volume.open_query(1)
    old_record = volume.parsed.record(1)
    assert query.record_number == 1
    assert (query.old_start, query.old_end) == (old_record.start, old_record.end)
    assert query.reading == 2

    corrected = correct(volume, CorrectionOrder(0, 1)).new_volume
    # The old query is unaffected: same original number, section, reading.
    assert query.reading == 2
    assert query.old_start == old_record.start
    # The new volume answers the same record number at a new section.
    new_mapping = correct(volume, CorrectionOrder(0, 1)).mapping_for(1)
    assert new_mapping.new_start != query.old_start
    assert corrected.parsed.record(1).cumulative == new_mapping.new_cumulative


def test_correction_order_validation():
    fmt = ShiftFormat(absolute_width=4, alignment=8)
    volume = TemperatureVolume.build(fmt, [("delta", 1), ("absolute", 3)])
    with pytest.raises(ValueError):
        correct(volume, CorrectionOrder(0, 1))  # no actual change
    with pytest.raises(ValueError):
        correct(volume, CorrectionOrder(1, 2))  # absolute record
    with pytest.raises(ValueError):
        correct(volume, CorrectionOrder(0, -1))
    with pytest.raises(IndexError):
        correct(volume, CorrectionOrder(99, 2))


def test_incomplete_tail_takes_no_record_number_but_keeps_boundaries():
    fmt = ShiftFormat(absolute_width=4, alignment=8, pad_deltas=False)
    # One complete delta (marker '0' + ue(1) '010' = '0010'), then a lone zero
    # that cannot complete another code.
    bits = Bits("0b00100")
    with pytest.raises(IncompleteTailError) as exc_info:
        TemperatureVolume.parse(fmt, bits)
    parsed = exc_info.value.parsed
    assert len(parsed.records) == 1
    assert parsed.record(0).cumulative == 1
    # The tail is the un-numbered record's lone marker bit.
    assert parsed.trailing_bits.bin == "0"
    assert parsed.trailing_start == 4
    # The verified boundary before the tail is still usable.
    assert parsed.complete_end == 4


def test_correction_preserves_incomplete_tail_without_numbering_it():
    fmt = ShiftFormat(absolute_width=4, alignment=8, pad_deltas=False)
    volume = TemperatureVolume.build(fmt, [("delta", 1), ("delta", 2)])
    # Append an unparseable fragment (a delta marker with no complete code).
    tailed = TemperatureVolume.parse(fmt, volume.bits + Bits("0b00"),
                                     allow_incomplete_tail=True)
    parsed = tailed.parsed
    assert len(parsed.trailing_bits) == 2

    result = correct(tailed, CorrectionOrder(0, 2))
    new_parsed = result.new_volume.parsed
    assert len(new_parsed.records) == len(parsed.records)
    assert new_parsed.trailing_bits == parsed.trailing_bits
    assert read_volume_readings(result.new_volume) == [2, 4]


def test_chain_of_corrections_uses_original_record_numbers():
    fmt = ShiftFormat(absolute_width=4, alignment=8, pad_deltas=True)
    volume = TemperatureVolume.build(
        fmt, [("delta", 0), ("delta", 0), ("absolute", 6), ("delta", 1)])
    final, results = apply_corrections(
        volume, [CorrectionOrder(0, 1), CorrectionOrder(1, 2)])
    assert len(results) == 2
    assert read_volume_readings(final) == [1, 3, 6, 7]
    # Each intermediate volume is independently readable.
    assert read_volume_readings(results[0].new_volume) == [1, 1, 6, 7]
    # Original volume stays frozen.
    assert read_volume_readings(volume) == [0, 0, 6, 7]


def test_file_roundtrip(tmp_path):
    fmt = ShiftFormat(absolute_width=4, alignment=8, pad_deltas=True)
    volume = TemperatureVolume.build(fmt, [("delta", 3), ("absolute", 9), ("delta", 1)])
    path = tmp_path / "roll.bin"
    with open(path, "wb") as f:
        volume.to_file(f)
    reloaded = TemperatureVolume.from_file(fmt, path)
    assert reloaded.parsed.readings() == volume.parsed.readings()


def test_truncated_alignment_padding_is_an_incomplete_tail():
    # A complete delta whose closing padding is cut off is still one complete
    # value, but the alignment can't complete, so the fragment from the marker
    # is kept as an un-numbered tail rather than crashing with a ValueError.
    fmt = ShiftFormat(absolute_width=4, alignment=8, pad_deltas=True)
    full = TemperatureVolume.build(fmt, [("delta", 1), ("delta", 2)])
    first_end = full.parsed.record(0).end
    second_marker = full.parsed.record(1).start
    cut = full.bits[:second_marker + 2]  # marker plus one code bit, no padding
    with pytest.raises(IncompleteTailError) as exc_info:
        TemperatureVolume.parse(fmt, cut)
    parsed = exc_info.value.parsed
    assert len(parsed.records) == 1
    assert parsed.record(0).end == first_end
    assert parsed.trailing_start == second_marker


def test_mid_stream_correction_stays_aligned_and_reparses_identically():
    for pad_deltas in (False, True):
        fmt = ShiftFormat(absolute_width=3, alignment=8, pad_deltas=pad_deltas)
        entries = [("delta", 1), ("delta", 0), ("delta", 2),
                   ("absolute", 6), ("delta", 1), ("delta", 3)]
        volume = TemperatureVolume.build(fmt, entries)
        result = correct(volume, CorrectionOrder(1, 2))  # not the first record

        # The synthesized layout must match a genuinely independent re-parse.
        reparsed = TemperatureVolume.parse(fmt, result.new_volume.bits)
        assert [(r.start, r.end, r.value, r.cumulative) for r in reparsed.parsed] == \
               [(r.start, r.end, r.value, r.cumulative) for r in result.new_volume.parsed]
        assert read_volume_readings(result.new_volume) == [1, 3, 5, 6, 7, 10]
        # Original record numbers and the frozen old volume are untouched.
        assert [m.record_number for m in result.mappings] == list(range(len(entries)))
        assert read_volume_readings(volume) == [1, 1, 3, 6, 7, 10]


def test_long_volume_reuses_suffix_without_rebuilding_it():
    # A local correction early in a long volume must stop rebuilding as soon as
    # both position and cumulative state re-converge, leaving the long suffix
    # bit-for-bit identical and keeping every record number.
    fmt = ShiftFormat(absolute_width=3, alignment=8, pad_deltas=False)
    # The absolute ends two bits before a boundary, so its padding absorbs the
    # two-bit shift and the long delta suffix after it keeps every old position.
    entries = [("delta", 0), ("delta", 2), ("delta", 1), ("absolute", 6)]
    entries += [("delta", index % 7) for index in range(200)]
    volume = TemperatureVolume.build(fmt, entries)
    result = correct(volume, CorrectionOrder(0, 1))

    assert result.reuse_from_record == 4  # absolute at 3, next delta converges
    reused = result.new_volume.bits[result.mapping_for(4).new_start:
                                    result.new_volume.parsed.complete_end]
    original = volume.bits[volume.parsed.record(4).start:volume.parsed.complete_end]
    assert reused == original
    assert len(result.mappings) == len(volume.parsed.records)
    # Lengths match because the two-bit code growth was absorbed by padding.
    assert len(result.new_volume.bits) == len(volume.bits)
    assert read_volume_readings(result.new_volume)[3:] == volume.parsed.readings()[3:]


def test_report_lists_positions_anchors_and_ranges():
    fmt = ShiftFormat(absolute_width=4, alignment=8, pad_deltas=False)
    volume = TemperatureVolume.build(
        fmt, [("delta", 0), ("delta", 1), ("absolute", 4), ("delta", 1)])
    result = correct(volume, CorrectionOrder(0, 1))
    text = result.report()
    assert "body old bits" in text and "new bits" in text
    assert "record 2" in text  # the absolute anchor crossed
    assert "reused without re-decoding" in text
