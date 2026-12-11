"""Unbuffered multi-result-set regression tests without a MySQL server."""

import struct
from unittest import mock

import pymysql
from pymysql.constants import SERVER_STATUS
from pymysql.protocol import MysqlPacket


def packet(data):
    return MysqlPacket(data, "utf8")


def ok_packet(*, affected_rows=0, status=0):
    return (
        b"\x00"
        + bytes([affected_rows])
        + b"\x00"
        + struct.pack("<H", status)
        + b"\x00\x00"
    )


def eof_packet(*, status=0):
    return b"\xfe" + b"\x00\x00" + struct.pack("<H", status)


def text_row(value):
    data = str(value).encode()
    return bytes([len(data)]) + data


def descriptor(name=b"value", type_code=3):
    return (
        b"\x03def"
        + b"\x00"
        + b"\x00"
        + b"\x00"
        + bytes([len(name)])
        + name
        + bytes([len(name)])
        + name
        + b"\x0c"
        + struct.pack("<HIBHB", 33, 11, type_code, 0, 0)
        + b"\x00\x00"
    )


class TestUnbufferedNextSet:
    def test_nextset_drains_partial_first_result(self):
        conn = pymysql.connect(
            user="user", password="pass", ssl_disabled=True, defer_connect=True
        )
        conn.server_status = 0
        conn._result = None

        cursor = conn.cursor(pymysql.cursors.SSCursor)
        cursor._executed = "CALL reconcile()"

        packets = [
            b"\x01",
            descriptor(),
            eof_packet(),
            text_row(4),
            text_row(6),
            eof_packet(status=SERVER_STATUS.SERVER_MORE_RESULTS_EXISTS),
            b"\x01",
            descriptor(),
            eof_packet(),
            text_row(10),
            eof_packet(),
        ]
        iterator = iter(packets)

        def read_packet(packet_type=MysqlPacket):
            return packet_type(next(iterator), "utf8")

        with mock.patch.object(conn, "_read_packet", side_effect=read_packet):
            conn._read_query_result(unbuffered=True)
            cursor._do_get_result()

            assert cursor.fetchone() == (4,)
            assert cursor.nextset() is True
            assert cursor.fetchone() == (10,)
            assert cursor.fetchone() is None
            assert cursor.nextset() is None
