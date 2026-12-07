from dataclasses import dataclass
from datetime import timedelta
from typing import List, Optional

import pytest

import betterproto
from betterproto import (
    DurationError,
    _Duration,
)
from betterproto.lib.google.protobuf import Duration as WireDuration


# ---------------------------------------------------------------------------
# Ordinary timedelta <-> Duration conversion (microsecond resolution)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "delta,seconds,nanos",
    [
        (timedelta(0), 0, 0),
        (timedelta(microseconds=-1), 0, -1000),
        (timedelta(seconds=-1.25), -1, -250000000),
        (
            timedelta(seconds=100000000000, microseconds=1),
            100000000000,
            1000,
        ),
    ],
)
def test_timedelta_to_duration_is_exact(delta, seconds, nanos):
    duration = _Duration.from_timedelta(delta)
    assert (duration.seconds, duration.nanos) == (seconds, nanos)
    assert duration.to_timedelta() == delta


def test_negative_duration_uses_same_sign_components():
    # A Duration must not reuse the Timestamp borrow representation
    # (-2, 750000000); the canonical form keeps both components negative.
    duration = _Duration.from_timedelta(timedelta(seconds=-1.25))
    assert (duration.seconds, duration.nanos) == (-1, -250000000)


def test_negative_microsecond_does_not_flip_positive():
    duration = _Duration.from_timedelta(timedelta(microseconds=-1))
    assert (duration.seconds, duration.nanos) == (0, -1000)
    assert duration.to_timedelta() == timedelta(microseconds=-1)


# ---------------------------------------------------------------------------
# Canonical JSON rendering / parsing (integer only, 0/3/6/9 fraction digits)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "delta,text",
    [
        (timedelta(0), "0s"),
        (timedelta(microseconds=-1), "-0.000001s"),
        (timedelta(seconds=-1.25), "-1.250s"),
        (
            timedelta(seconds=100000000000, microseconds=1),
            "100000000000.000001s",
        ),
    ],
)
def test_timedelta_json_is_canonical(delta, text):
    assert _Duration.delta_to_json(delta) == text
    # The large value must never be rendered through float/exponent notation.
    assert "e" not in text and "E" not in text


@pytest.mark.parametrize(
    "seconds,nanos,text",
    [
        (0, 0, "0s"),
        (0, 1, "0.000000001s"),
        (0, -1, "-0.000000001s"),
        (0, 1000, "0.000001s"),
        (0, 1000000, "0.001s"),
        (1, 1, "1.000000001s"),
        (-1, -250000000, "-1.250s"),
        (100000000000, 1000, "100000000000.000001s"),
    ],
)
def test_precise_json_roundtrip(seconds, nanos, text):
    duration = _Duration(seconds, nanos)
    assert duration.to_json_value() == text
    parsed = _Duration.from_json_value(text)
    assert (parsed.seconds, parsed.nanos) == (seconds, nanos)


@pytest.mark.parametrize(
    "text",
    ["", "s", "1", "1.x", ".s", "1.2", "1e3s", "NaN", "1.0000000001s"],
)
def test_invalid_json_strings_raise(text):
    with pytest.raises(DurationError):
        _Duration.from_json_value(text)


def test_large_duration_distinguishes_one_microsecond_without_float():
    base = _Duration(100000000000, 0)
    plus_one_us = _Duration(100000000000, 1000)

    assert base.to_json_value() == "100000000000s"
    assert plus_one_us.to_json_value() == "100000000000.000001s"

    rebuilt = _Duration.from_json_value(plus_one_us.to_json_value())
    assert (rebuilt.seconds, rebuilt.nanos) == (100000000000, 1000)


# ---------------------------------------------------------------------------
# Generated-style message carrying precise Durations
# ---------------------------------------------------------------------------


@dataclass
class PrecisionRoll(betterproto.Message):
    main_duration: timedelta = betterproto.message_field(1)
    retest_durations: List[timedelta] = betterproto.message_field(2)


def _sample_roll() -> PrecisionRoll:
    return PrecisionRoll(
        main_duration=_Duration(0, -1),
        retest_durations=[
            _Duration(0, 0),
            _Duration(0, -1),
            _Duration(1, 1),
        ],
    )


def test_precision_roll_preserves_values_and_order_through_json():
    roll = _sample_roll()
    assert roll.to_json() == (
        '{"mainDuration": "-0.000000001s", '
        '"retestDurations": ["0s", "-0.000000001s", "1.000000001s"]}'
    )

    back = PrecisionRoll().from_json(roll.to_json())
    assert (back.main_duration.seconds, back.main_duration.nanos) == (0, -1)
    assert [(d.seconds, d.nanos) for d in back.retest_durations] == [
        (0, 0),
        (0, -1),
        (1, 1),
    ]


def test_precision_roll_survives_wire_roundtrip():
    roll = _sample_roll()
    wire_back = PrecisionRoll.FromString(bytes(roll))
    assert bytes(wire_back) == bytes(roll)
    assert (
        wire_back.main_duration.seconds,
        wire_back.main_duration.nanos,
    ) == (0, -1)
    assert [(d.seconds, d.nanos) for d in wire_back.retest_durations] == [
        (0, 0),
        (0, -1),
        (1, 1),
    ]
    assert wire_back.to_json() == roll.to_json()


def test_main_duration_absent_vs_present_zero():
    absent = PrecisionRoll(retest_durations=[_Duration(0, 0)])
    assert "mainDuration" not in absent.to_json()

    present_zero = PrecisionRoll(main_duration=_Duration(0, 0))
    assert present_zero.to_json() == '{"mainDuration": "0s"}'

    assert absent.to_dict() != present_zero.to_dict()


def test_correcting_one_precise_value_keeps_other_nanoseconds():
    roll = PrecisionRoll().from_json(_sample_roll().to_json())
    roll.retest_durations[1] = _Duration(0, -1000)

    corrected = PrecisionRoll().from_json(roll.to_json())
    assert (
        corrected.retest_durations[1].seconds,
        corrected.retest_durations[1].nanos,
    ) == (0, -1000)
    # The other entries, including the main field, keep their original nanos.
    assert (
        corrected.main_duration.seconds,
        corrected.main_duration.nanos,
    ) == (0, -1)
    assert [(d.seconds, d.nanos) for d in corrected.retest_durations] == [
        (0, 0),
        (0, -1000),
        (1, 1),
    ]


def test_large_value_one_microsecond_distinct_on_json_and_wire():
    base = PrecisionRoll(main_duration=_Duration(100000000000, 0))
    plus = PrecisionRoll(main_duration=_Duration(100000000000, 1000))

    assert base.to_json() != plus.to_json()
    assert bytes(base) != bytes(plus)

    json_back = PrecisionRoll().from_json(plus.to_json()).main_duration
    wire_back = PrecisionRoll.FromString(bytes(plus)).main_duration
    assert (json_back.seconds, json_back.nanos) == (100000000000, 1000)
    assert (wire_back.seconds, wire_back.nanos) == (100000000000, 1000)


# ---------------------------------------------------------------------------
# Validation: out of range / illegal sign combinations carry location info
# ---------------------------------------------------------------------------


def _length_delimited(field_number: int, payload: bytes) -> bytes:
    key = bytes([(field_number << 3) | 2])
    length = len(payload)
    buffer = b""
    while True:
        if length < 128:
            buffer += bytes([length])
            break
        buffer += bytes([(length & 0x7F) | 0x80])
        length >>= 7
    return key + buffer + payload


def test_direct_invalid_sign_combination_raises():
    with pytest.raises(DurationError, match="same sign"):
        _Duration(1, -1)


@pytest.mark.parametrize(
    "seconds,nanos",
    [(315576000001, 0), (-315576000001, 0), (0, 1000000000), (0, -1000000000)],
)
def test_direct_out_of_range_raises(seconds, nanos):
    with pytest.raises(DurationError):
        _Duration(seconds, nanos)


def test_json_error_points_to_main_field_and_list_index():
    with pytest.raises(DurationError, match="main_duration"):
        PrecisionRoll().from_json('{"mainDuration": "garbage"}')

    with pytest.raises(DurationError, match=r"retest_durations\[1\]"):
        PrecisionRoll().from_json('{"retestDurations": ["0s", "1.0000000001s"]}')


def test_wire_error_points_to_main_field():
    bad = bytes(WireDuration(seconds=1, nanos=-1))
    with pytest.raises(DurationError, match="main_duration"):
        PrecisionRoll.FromString(_length_delimited(1, bad))


def test_wire_error_points_to_list_index():
    good = bytes(WireDuration(0, 0))
    bad = bytes(WireDuration(1, -1))
    payload = (
        _length_delimited(2, good)
        + _length_delimited(2, good)
        + _length_delimited(2, bad)
    )
    with pytest.raises(DurationError, match=r"retest_durations\[2\]"):
        PrecisionRoll.FromString(payload)


# ---------------------------------------------------------------------------
# Backwards compatibility: plain timedelta fields and python dict API
# ---------------------------------------------------------------------------


@dataclass
class LegacyMessage(betterproto.Message):
    duration: timedelta = betterproto.message_field(3)
    durations: List[timedelta] = betterproto.message_field(4)
    maybe_duration: Optional[timedelta] = betterproto.message_field(5, optional=True)


def test_plain_timedelta_still_works():
    message = LegacyMessage(duration=timedelta(seconds=1, microseconds=200000))
    assert message.to_dict() == {"duration": "1.200s"}

    back = LegacyMessage().from_json('{"duration": "1.200s"}')
    assert back.duration.to_timedelta() == timedelta(seconds=1, microseconds=200000)
    assert bytes(back) == bytes(message)


def test_repeated_plain_timedelta_fixture():
    message = LegacyMessage().from_json('{"durations": ["1.200s", "1.200s"]}')
    assert message.to_dict() == {"durations": ["1.200s", "1.200s"]}
    assert [d.to_timedelta() for d in message.durations] == [
        timedelta(seconds=1, microseconds=200000),
        timedelta(seconds=1, microseconds=200000),
    ]


def test_pydict_uses_plain_timedelta_and_truncates_nanos():
    precise = LegacyMessage().from_json('{"duration": "1.000000001s"}')
    pydict = precise.to_pydict()
    assert type(pydict["duration"]) is timedelta
    assert pydict["duration"] == timedelta(seconds=1)

    aligned = LegacyMessage().from_json('{"duration": "-0.000001001s"}')
    assert aligned.to_pydict()["duration"] == timedelta(microseconds=-1)


def test_from_pydict_accepts_timedelta_and_precise_duration():
    plain = LegacyMessage().from_pydict({"duration": timedelta(seconds=2)})
    assert plain.duration == timedelta(seconds=2)

    precise = LegacyMessage().from_pydict({"duration": _Duration(0, -1)})
    assert isinstance(precise.duration, _Duration)
    assert (precise.duration.seconds, precise.duration.nanos) == (0, -1)


def test_duration_equality_and_hash_with_timedelta():
    precise = _Duration(0, -1000)
    assert precise == timedelta(microseconds=-1)
    assert hash(precise) == hash(timedelta(microseconds=-1))

    # Sub-microsecond nanoseconds cannot equal a whole-microsecond timedelta.
    assert _Duration(0, -1) != timedelta(0)
    assert _Duration(0, 0) == timedelta(0)
