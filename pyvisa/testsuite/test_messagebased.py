# -*- coding: utf-8 -*-
"""Test the message based resource helpers that do not need an instrument."""

import contextlib
import struct

import pytest

from pyvisa import constants, errors
from pyvisa.resources.messagebased import MessageBasedResource


class FakeTermcharLibrary:
    """Serve a byte stream the way a backend does with the termchar enabled."""

    def __init__(self, data: bytes, termchar: bytes) -> None:
        self.data = data
        self.termchar = termchar

    def ignore_warning(self, session, *warnings_constants):
        return contextlib.nullcontext()

    def read(self, session, count):
        chunk = self.data[:count]
        status = constants.StatusCode.success_max_count_read
        index = chunk.find(self.termchar)
        if index >= 0:
            chunk = chunk[: index + 1]
            status = constants.StatusCode.success_termination_character_read
        elif len(chunk) < count:
            status = constants.StatusCode.success
        self.data = self.data[len(chunk) :]
        return chunk, status


class ChunkedTransport:
    """Local stand-in for a VISA transport.

    The byte stream is provided as transport level chunks, each of them being
    available to the session independently, so a header can be split across
    read blocks and a single block may span two frames. When a termchar is
    configured, reads stop on it like a backend with the termchar enabled; with
    ``termchar=None`` bytes are delivered untouched, as on a device without a
    read terminator. ``fail_on_read`` makes the given read report a lost
    connection.
    """

    def __init__(self, chunks, termchar=None, fail_on_read=None):
        self.chunks = [bytearray(chunk) for chunk in chunks]
        self.termchar = termchar
        self.fail_on_read = fail_on_read
        self.read_count = 0

    def ignore_warning(self, session, *warnings_constants):
        return contextlib.nullcontext()

    def flush(self, session, mask):
        pass

    def clear(self, session):
        pass

    def read(self, session, count):
        self.read_count += 1
        if self.fail_on_read is not None and self.read_count >= self.fail_on_read:
            raise errors.VisaIOError(constants.StatusCode.error_connection_lost)

        out = bytearray()
        status = constants.StatusCode.success_max_count_read
        while len(out) < count and self.chunks:
            chunk = self.chunks[0]
            size = min(count - len(out), len(chunk))
            piece = bytes(chunk[:size])
            if self.termchar is not None:
                index = piece.find(self.termchar)
                if index >= 0:
                    piece = piece[: index + 1]
                    size = len(piece)
                    status = constants.StatusCode.success_termination_character_read
            del chunk[:size]
            if not chunk:
                self.chunks.pop(0)
            out.extend(piece)
            if status == constants.StatusCode.success_termination_character_read:
                break

        if status != constants.StatusCode.success_termination_character_read:
            if not self.chunks:
                if not out:
                    # A real backend would time out instead of returning no byte.
                    raise errors.VisaIOError(constants.StatusCode.error_timeout)
                # The whole pending message has been delivered.
                status = constants.StatusCode.success

        return bytes(out), status


def _make_resource(transport, read_termination, chunk_size=4):
    resource = MessageBasedResource.__new__(MessageBasedResource)
    resource.visalib = transport
    resource.session = 1
    resource._resource_name = "TEST"
    resource.chunk_size = chunk_size
    resource._read_termination = read_termination
    return resource


# A 4 byte payload deliberately containing 0x0A, which is also the termination
# character used by terminator-appending devices.
PAYLOAD = b"\x01\x0a\x03\x04"
VALUES = [1, 10, 3, 4]


def test_read_binary_values_with_termination_keeps_diagnostic_apart():
    """A registered terminator is consumed, the following text frame is not."""
    # The header starts in its own read block; the payload 0x0A cuts a read
    # because the termchar is enabled on this device.
    transport = ChunkedTransport(
        [b"#1", b"4" + PAYLOAD, b"\n", b"DIAG\n"], termchar=b"\n"
    )
    resource = _make_resource(transport, "\n")
    try:
        values = resource.read_binary_values(
            datatype="B", header_fmt="ieee", expect_termination=True
        )
        assert values == VALUES

        # Only the terminator belonging to the binary frame was consumed; the
        # full text diagnostic remains readable through the usual entry point.
        assert resource.read() == "DIAG"
    finally:
        resource.session = None

    # No diagnostic byte leaked into the binary frame.
    assert b"".join(bytes(chunk) for chunk in transport.chunks) == b""


def test_read_binary_values_without_termination_preserves_next_message():
    """A frame-less device hands over its last bytes and keeps the diagnostic.

    The diagnostic starts with 0x0A, i.e. the very same character that acts as
    a terminator on other devices, and one transport block spans the boundary
    between the samples and that diagnostic.
    """
    diagnostic = b"\nDIAG\n"
    transport = ChunkedTransport(
        [b"#1", b"4" + PAYLOAD[:2], PAYLOAD[2:] + diagnostic[:3], diagnostic[3:]]
    )
    resource = _make_resource(transport, None)
    try:
        values = resource.read_binary_values(
            datatype="B", header_fmt="ieee", expect_termination=False
        )
        assert values == VALUES

        # The next read gets the complete diagnostic, leading 0x0A included,
        # through the conventional raw entry point.
        assert resource.read_bytes(len(diagnostic)) == diagnostic
    finally:
        resource.session = None

    assert transport.chunks == []


def test_flush_discards_retained_bytes():
    """Flushing the receive buffer also drops the software-side surplus."""
    diagnostic = b"\nDIAG\n"
    transport = ChunkedTransport([b"#14" + PAYLOAD + diagnostic])
    resource = _make_resource(transport, None, chunk_size=64)
    try:
        resource.read_binary_values(
            datatype="B", header_fmt="ieee", expect_termination=False
        )
        assert bytes(resource._read_buffer) == diagnostic

        resource.flush(constants.BufferOperation.discard_read_buffer_no_io)
        assert resource._read_buffer is None

        # The next read goes straight to the (now empty) transport.
        with pytest.raises(errors.VisaIOError):
            resource.read_bytes(1)
    finally:
        resource.session = None


def test_read_bytes_break_on_termchar_uses_retained_bytes():
    """A termchar inside retained bytes stops read_bytes without a session read."""
    # The transport does not stop on any character, so both text messages are
    # fetched together with the binary frame; the resource is still configured
    # with a "\n" read termination.
    transport = ChunkedTransport([b"#14" + PAYLOAD + b"first\nsecond\n"])
    resource = _make_resource(transport, "\n", chunk_size=64)
    try:
        resource.read_binary_values(
            datatype="B", header_fmt="ieee", expect_termination=False
        )
        assert bytes(resource._read_buffer) == b"first\nsecond\n"

        # Both text messages are already retained; each call must return only
        # the message ending at the first termchar, without touching the wire.
        reads_before = transport.read_count
        assert resource.read_bytes(100, break_on_termchar=True) == b"first\n"
        assert transport.read_count == reads_before
        assert bytes(resource._read_buffer) == b"second\n"
        assert resource.read_bytes(100, break_on_termchar=True) == b"second\n"
        assert not resource._read_buffer
    finally:
        resource.session = None


def test_read_binary_values_raises_on_connection_lost_with_remaining_count():
    """A valid declared length that cannot be filled reports the missing bytes."""
    transport = ChunkedTransport([b"#18", PAYLOAD[:3]], termchar=None, fail_on_read=3)
    resource = _make_resource(transport, None)
    try:
        with pytest.raises(errors.InvalidBinaryFormat) as exc_info:
            resource.read_binary_values(
                datatype="B", header_fmt="ieee", expect_termination=False
            )
    finally:
        resource.session = None

    # 11 frame bytes are expected (3 header + 8 data), 6 were received.
    message = str(exc_info.value)
    assert "5" in message
    assert "incomplete" in message
    # Nothing is retained as if a truncated record had been returned.
    assert not resource._read_buffer


@pytest.mark.parametrize(
    "values, datatype, is_big_endian",
    [
        # 2560 bytes: the big endian length starts with 0x0A
        (list(range(640)), "f", True),
        # 266 bytes: the little endian length starts with 0x0A
        (list(range(133)), "h", False),
    ],
)
def test_read_hp_block_whose_length_contains_the_termchar(
    values, datatype, is_big_endian
):
    endianess = ">" if is_big_endian else "<"
    data = struct.pack("%s%d%s" % (endianess, len(values), datatype), *values)
    header = b"#A" + struct.pack(endianess + "H", len(data))
    assert header[2:3] == b"\n"

    resource = MessageBasedResource.__new__(MessageBasedResource)
    resource.visalib = FakeTermcharLibrary(header + data + b"\n", b"\n")
    resource.session = 1
    resource._resource_name = "TEST"
    resource._read_termination = "\n"
    try:
        read = resource.read_binary_values(
            datatype=datatype, is_big_endian=is_big_endian, header_fmt="hp"
        )
    finally:
        resource.session = None

    assert read == values
    assert resource.visalib.data == b""
