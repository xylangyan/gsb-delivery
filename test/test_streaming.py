"""
Tests for the streaming RFC 8785 canonicalizer.
"""

from __future__ import annotations

import io
import json
import random
import tempfile
from pathlib import Path

import pytest

import rfc8785
from rfc8785 import (
    CanonicalizationResult,
    CanonicalStream,
    DuplicateKeyError,
    FloatDomainError,
    IntegerDomainError,
    StreamingCanonicalizationError,
    canonicalize,
)

_ASSETS = Path(__file__).parent / "assets"
_ASSET_NAMES = ["arrays", "french", "structures", "unicode", "values", "weird"]
_ALL_CHUNK_SIZES = "chunk_size", [1, 2, 3, 5, 7, 16, 64, 4096]


class _OneShotStream:
    """Binary stream that forbids seeks and forgets everything it has handed out."""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self._idx = 0
        self.read_calls = 0
        self.max_read = 0

    def read(self, size: int = -1) -> bytes:
        self.read_calls += 1
        if size is None or size < 0:
            size = len(self._data) - self._idx
        self.max_read = max(self.max_read, size)
        chunk = self._data[self._idx : self._idx + size]
        self._idx += len(chunk)
        return chunk

    def seek(self, *args: object) -> None:
        raise AssertionError("input stream must not be seeked")


def _all_chunk_sizes(data: bytes) -> list[int]:
    sizes = {1, 2, 3, len(data) - 1, len(data), len(data) + 1, 1 << 16}
    return sorted(size for size in sizes if size > 0)


_LEFT_BOUNDARY_OK = set(b" {[:,:\t\n\r")
_RIGHT_BOUNDARY_OK = set(b" }],:\t\n\r,")


def _check_locations(result: CanonicalizationResult, data: bytes) -> None:
    for loc in result.locations:
        raw_key = data[loc.key_span.start : loc.key_span.end]
        raw_value = data[loc.value_span.start : loc.value_span.end]
        assert json.loads(raw_key) == loc.key
        json.loads(raw_value)  # every value span must be a standalone JSON token

        # Spans must hug the real tokens without swallowing whitespace or
        # structural punctuation.
        assert loc.key_span.start == 0 or data[loc.key_span.start - 1] in _LEFT_BOUNDARY_OK
        assert loc.key_span.end == len(data) or data[loc.key_span.end] in _RIGHT_BOUNDARY_OK
        assert loc.value_span.start == 0 or data[loc.value_span.start - 1] in _LEFT_BOUNDARY_OK
        assert loc.value_span.end == len(data) or data[loc.value_span.end] in _RIGHT_BOUNDARY_OK

        member = result.canonical[loc.canonical_span.start : loc.canonical_span.end]
        assert member.startswith(b'"')
        parsed = json.loads(b"{" + member + b"}")
        assert list(parsed) == [loc.key]
        assert loc.canonical_span.end > loc.canonical_span.start
        assert loc.key_span.end > loc.key_span.start
        assert loc.value_span.end > loc.value_span.start


@pytest.mark.parametrize("name", _ASSET_NAMES)
def test_matches_native_on_assets(name: str) -> None:
    data = (_ASSETS / "input" / f"{name}.json").read_bytes()
    expected = rfc8785.dumps(json.loads(data))

    for chunk_size in _all_chunk_sizes(data):
        result = canonicalize(data, chunk_size=chunk_size)
        assert result.canonical == expected
        _check_locations(result, data)

        stream = _OneShotStream(data)
        result_stream = canonicalize(stream, chunk_size=chunk_size)
        assert result_stream.canonical == expected
        assert result_stream.locations == result.locations
        assert stream.read_calls >= 1


@pytest.mark.parametrize(*_ALL_CHUNK_SIZES)
def test_chunk_size_invariance(chunk_size: int) -> None:
    data = (
        b'{"b":[1,2,{"x":1,"y":[true,null,false]}],'
        b'"a":"\\u554a\\ud83d\\udd17",'
        b'"c":{"z":3.5,"w":-1e-7}}'
    )
    expected = rfc8785.dumps(json.loads(data))
    result = canonicalize(data, chunk_size=chunk_size)
    assert result.canonical == expected
    _check_locations(result, data)


@pytest.mark.parametrize("chunk_size", [1, 2, 3, 4, 5, 6, 7, 8, 64])
def test_escape_split_across_reads(chunk_size: int) -> None:
    # The first key is an escape that must survive being cut at every
    # possible point between two reads.
    data = b'{"\\u0078": 1, "y": "\\tabc\\n", "z": "\\u0078"}'
    result = canonicalize(data, chunk_size=chunk_size)
    assert result.canonical == rfc8785.dumps(json.loads(data))
    assert result.locations[0].key == "x"
    assert result.locations[0].key_span == rfc8785.Span(1, 9)


def test_utf16_ordering_opposite_to_python() -> None:
    link = "\U0001f517"  # UTF-16: D83D DD17
    private = "\ue000"  # UTF-16: E000
    assert [private, link] == sorted([link, private])  # Python code-point order
    assert [link, private] == sorted([link, private], key=lambda key: key.encode("utf-16-be"))

    data = json.dumps({private: 1, link: 2}).encode("utf-8")
    result = canonicalize(data)
    assert result.canonical.startswith(b'{"\xf0\x9f\x94\x97":2')
    assert [loc.key for loc in result.locations] == [link, private]


def test_separate_objects_may_share_key_names() -> None:
    # An object inside an array has x, and a later object has its own x:
    # these are distinct objects and both members are valid.
    data = b'[{"x": 1, "a": 0}, {"k": [1, 2]}, {"x": 2}]'
    result = canonicalize(data)
    assert result.canonical == rfc8785.dumps(json.loads(data))
    x_locations = [loc for loc in result.locations if loc.key == "x"]
    assert len(x_locations) == 2
    assert x_locations[0].value_span != x_locations[1].value_span


def test_duplicate_escaped_key_is_rejected_not_overwritten() -> None:
    data = b'[{"x": 1, "\\u0078": 2}]'
    with pytest.raises(DuplicateKeyError) as exc_info:
        canonicalize(data)
    error = exc_info.value
    assert error.object_position == data.index(b"{")
    assert error.position == data.index(b'"\\u0078"')
    # The failure must not be republished as a completed package.
    assert StreamingCanonicalizationError is type(error).__mro__[1]


def test_duplicate_key_via_surrogate_escape_forms() -> None:
    data = b'{"\xf0\x9f\x94\x97": 1, "\\ud83d\\udd17": 2}'
    with pytest.raises(DuplicateKeyError) as exc_info:
        canonicalize(data, chunk_size=1)
    assert exc_info.value.object_position == 0


@pytest.mark.parametrize("chunk_size", [1, 3, 17, 128])
def test_failure_positions_stable_across_chunk_sizes(chunk_size: int) -> None:
    good_prefix = b'{"a": [1, 2, {"ok": true}], "b": "fine", "c": '
    bad_tail = b'{"x": 1, "x": 2}}'
    data = good_prefix + bad_tail

    with pytest.raises(DuplicateKeyError) as exc_info:
        canonicalize(data, chunk_size=chunk_size)
    error = exc_info.value
    assert error.position == data.index(b'"x": 2')
    assert error.object_position == data.index(b'{"x"')


def test_late_integer_domain_failure_publishes_nothing() -> None:
    data = b'{"a": [1, 2, 3], "b": {"c": 4}, "tail": 9007199254740992}'
    token_end = data.index(b"9007199254740992") + len(b"9007199254740992")
    with pytest.raises(IntegerDomainError) as exc_info:
        canonicalize(data, chunk_size=1)
    error = exc_info.value
    assert error.position == token_end
    assert error.object_position == 0

    stream = CanonicalStream(data, chunk_size=4)
    with pytest.raises(IntegerDomainError):
        stream.run()
    with pytest.raises(StreamingCanonicalizationError):
        stream.read_output()
    with pytest.raises(StreamingCanonicalizationError):
        _ = stream.locations
    stream.close()  # idempotent after failure


def test_late_float_domain_failure() -> None:
    data = b'{"a": 1, "b": 1e999}'
    token_end = data.index(b"1e999") + len(b"1e999")
    with pytest.raises(FloatDomainError) as exc_info:
        canonicalize(data, chunk_size=2)
    assert exc_info.value.object_position == 0
    assert exc_info.value.position == token_end


def test_lone_surrogate_key_failure_at_end() -> None:
    data = b'{"valid": 1, "\\ud800": 2}'
    with pytest.raises(StreamingCanonicalizationError) as exc_info:
        canonicalize(data, chunk_size=1)
    assert exc_info.value.object_position == 0
    assert isinstance(exc_info.value, rfc8785.CanonicalizationError)


def test_long_package_last_key_sorts_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rng = random.Random(20261127)
    members: list[tuple[str, object]] = []
    for index in range(2000):
        members.append((f"ward-{index:06d}", rng.randint(0, 1_000_000)))
    # Deep objects validated earlier keep their own member ordering.
    members.insert(500, ("deep", [{"z": 1, "a": 2, "m": 3}, {"y": 4, "b": 5}]))
    members.insert(1200, ("deeper", {"q": [{"last": 0, "first": 9}]}))
    # The last arriving outer key must sort to the first canonical position.
    members.append(("aaa-first-when-sorted", "tail"))
    data = json.dumps(dict(members), ensure_ascii=False).encode("utf-8")

    expected = rfc8785.dumps(json.loads(data))

    # Count how often spools actually roll over from memory to disk.
    import rfc8785._streaming as streaming

    rollovers = 0
    original = tempfile.SpooledTemporaryFile

    class CountingSpool(original):  # type: ignore[misc]
        def rollover(self) -> None:
            nonlocal rollovers
            rollovers += 1
            super().rollover()

    monkeypatch.setattr(streaming.tempfile, "SpooledTemporaryFile", CountingSpool)

    # A tiny spool forces rollover to real temporary files while the input
    # chunk stays small, so neither full copy is resident in memory.
    result = canonicalize(
        _OneShotStream(data), chunk_size=37, spool_size=64, spool_dir=str(tmp_path)
    )
    assert result.canonical == expected
    assert rollovers > 0
    assert result.locations[0].key == "aaa-first-when-sorted"
    assert {loc.key for loc in result.locations if loc.key in ("z", "a", "m")} == {"z", "a", "m"}
    deep = next(loc for loc in result.locations if loc.key == "z")
    deep_member = result.canonical[deep.canonical_span.start : deep.canonical_span.end]
    assert deep_member == b'"z":1'


def test_randomized_roundtrip_and_locations() -> None:
    rng = random.Random(8785)

    def make_value(depth: int) -> object:
        if depth <= 0:
            return rng.choice(
                [
                    rng.randint(-(2**52), 2**52),
                    rng.random() * 1000 - 500,
                    rng.choice([True, False, None]),
                    "".join(
                        rng.choice('ab\u00e9\U0001f517\ue000\\\n\t"')
                        for _ in range(rng.randint(0, 12))
                    ),
                ]
            )
        kind = rng.randrange(3)
        if kind == 0:
            return [make_value(depth - 1) for _ in range(rng.randrange(4))]
        if kind == 1:
            keys = rng.sample([f"k{index}" for index in range(8)], rng.randrange(1, 5))
            return {key: make_value(depth - 1) for key in keys}
        return make_value(depth - 1)

    for trial in range(40):
        obj = make_value(4)
        data = json.dumps(obj, ensure_ascii=rng.choice([True, False])).encode("utf-8")
        expected = rfc8785.dumps(json.loads(data))
        chunk_size = rng.choice([1, 2, 5, 31, 257])
        result = canonicalize(data, chunk_size=chunk_size)
        assert result.canonical == expected, trial
        _check_locations(result, data)


def test_root_scalars_and_empty_containers() -> None:
    for raw, expected in [
        (b"null", b"null"),
        (b"true", b"true"),
        (b"false", b"false"),
        (b"123", b"123"),
        (b"-0.50", b"-0.5"),
        (b'  "hi\\n"  ', b'"hi\\n"'),
        (b"[]", b"[]"),
        (b"{}", b"{}"),
        (b"[ [], {} ]", b"[[],{}]"),
    ]:
        result = canonicalize(raw, chunk_size=1)
        assert result.canonical == expected
        assert isinstance(result.locations, tuple)


def test_native_api_unchanged() -> None:
    assert rfc8785.dumps({"b": 1, "a": [1, 2]}) == b'{"a":[1,2],"b":1}'
    sink = io.BytesIO()
    rfc8785.dump([1, 2, 3], sink)
    assert sink.getvalue() == b"[1,2,3]"


def test_malformed_packages() -> None:
    for raw in [
        b"",
        b"   ",
        b"tru",
        b"nulx",
        b"01",
        b"1.",
        b"1e",
        b"-x",
        b'{"a"}',
        b'{"a" 1}',
        b"[1,]",
        b'{"a":1,}',
        b"[1 2]",
        b'{"a":1} extra',
        b'{"a":',
        b"[1,",
        b'"unterminated',
        b'"bad\\x"',
        b'"\\u12"',
        b'"\x00"',
    ]:
        with pytest.raises(rfc8785.CanonicalizationError):
            canonicalize(raw, chunk_size=1)


def test_reader_never_holds_more_than_one_chunk() -> None:
    data = b'{"v": "' + b"a" * 10_000 + b'"}'
    stream = _OneShotStream(data)
    canonical = CanonicalStream(stream, chunk_size=128)
    canonical.run()
    assert canonical.max_input_bytes_buffered <= 128
    assert canonical.reader_position == len(data)
    assert canonical.read_output() == rfc8785.dumps(json.loads(data))


def test_canonical_stream_context_manager() -> None:
    with CanonicalStream(b'{"a":1}', chunk_size=1) as stream:
        stream.run()
        assert stream.read_output() == b'{"a":1}'
        assert len(stream.locations) == 1
    with pytest.raises(StreamingCanonicalizationError):
        stream.read_output()


def test_run_is_single_shot() -> None:
    stream = CanonicalStream(b'{"a":1}', chunk_size=1)
    stream.run()
    with pytest.raises(StreamingCanonicalizationError):
        stream.run()


def test_locations_unavailable_before_run() -> None:
    stream = CanonicalStream(b'{"a":1}', chunk_size=1)
    with pytest.raises(StreamingCanonicalizationError):
        _ = stream.locations
    with pytest.raises(StreamingCanonicalizationError):
        stream.read_output()


def test_bad_constructor_arguments() -> None:
    with pytest.raises(TypeError):
        CanonicalStream(object(), chunk_size=1)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        CanonicalStream(b"{}", chunk_size=0)


def test_bytearray_and_memoryview_sources() -> None:
    expected = b'{"a":1}'
    for source in (bytearray(b'{"a": 1}'), memoryview(b'{"a": 1}')):
        assert canonicalize(source, chunk_size=1).canonical == expected


def test_more_malformed_packages() -> None:
    for raw in [
        b'"trailing backslash\\',
        b'"bad \\u00"',
        b'{"\\ud800": 1}',  # lone high surrogate key
        b'{"a": "\\udc00"}',  # lone low surrogate value
        b'{"a": 2e}',
        b'{"a": 2.}',
        b'{"a": -}',
        b'{"a": txx}',
        b'{"a": n}',
        b'{"a" ,',
        b"[1, , 2]",
        b"{,}",
        b'{"a":1 "b":2}',
        b'{"a": [1 2]}',
        b"\xff\xfe",  # non-UTF-8 input bytes
        b'{"\xff": 1}',
    ]:
        with pytest.raises(rfc8785.CanonicalizationError):
            canonicalize(raw, chunk_size=1)


def test_duplicate_key_whose_value_is_a_container() -> None:
    data = b'{"a": [1, 2], "a": {"x": 1}}'
    with pytest.raises(DuplicateKeyError) as exc_info:
        canonicalize(data, chunk_size=1)
    # The second key starts right after the first member's container value.
    assert exc_info.value.object_position == 0
    assert data[exc_info.value.position : exc_info.value.position + 3] == b'"a"'


def test_failure_inside_nested_object_points_at_enclosing_object() -> None:
    inner = b'{"ok": 1, "ok": 2}'
    data = b'{"outer": [1, ' + inner + b"]}"
    inner_start = data.index(b'{"ok"')
    with pytest.raises(DuplicateKeyError) as exc_info:
        canonicalize(data, chunk_size=2)
    assert exc_info.value.object_position == inner_start


def test_whitespace_and_trailing_whitespace_accepted() -> None:
    assert canonicalize(b"\n\t [ 1 , 2 ] \r\n", chunk_size=1).canonical == b"[1,2]"


def test_output_can_be_streamed_in_blocks() -> None:
    data = b'{"b": 1, "a": "value", "c": [1, 2, 3]}'
    expected = rfc8785.dumps(json.loads(data))

    with CanonicalStream(data, chunk_size=2) as stream:
        stream.run()
        assert stream.read_output() == expected
        pieces = list(stream.iter_output(block_size=4))
        assert all(len(piece) <= 4 for piece in pieces)
        assert b"".join(pieces) == expected

        sink = io.BytesIO()
        count = stream.write_output(sink)
        assert sink.getvalue() == expected
        assert count == len(expected)

    with pytest.raises(StreamingCanonicalizationError):
        list(stream.iter_output())


def test_iter_output_rejects_bad_block_size() -> None:
    stream = CanonicalStream(b"{}", chunk_size=1)
    stream.run()
    with pytest.raises(ValueError):
        list(stream.iter_output(block_size=0))


def test_end_to_end_bounded_memory(tmp_path: Path) -> None:
    # A package large enough that decoded tree + full source would not fit
    # a tight budget, but chunked reading and spooled output do.
    members = {f"ward-{index:08d}": index for index in range(20_000)}
    data = json.dumps(members).encode()
    expected = rfc8785.dumps(json.loads(data))

    output_path = tmp_path / "signed.json"
    source = _OneShotStream(data)
    with CanonicalStream(source, chunk_size=512, spool_size=4096) as stream:
        stream.run()
        assert stream.max_input_bytes_buffered <= 512
        with output_path.open("wb") as sink:
            written = stream.write_output(sink)
        locations = stream.locations

    assert output_path.read_bytes() == expected
    assert written == len(expected)
    assert len(locations) == 20_000
    # The last source key sorts to the first canonical position.
    assert locations[0].key == "ward-00000000"
    sample = locations[12_345]
    assert json.loads(data[sample.key_span.start : sample.key_span.end]) == sample.key
