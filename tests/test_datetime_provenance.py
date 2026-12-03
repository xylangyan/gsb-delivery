"""DB-free tests for the optional DateTime provenance entry point.

These build short native blocks entirely in memory (no ClickHouse server),
round-trip them through the real ``BlockOutputStream``/``BlockInputStream``
and assert the source evidence the datetime columns expose when the
``datetime_provenance`` client setting is enabled.
"""

from io import BytesIO
from datetime import datetime
from unittest import TestCase
from unittest.mock import patch

from pytz import utc

from clickhouse_driver import defines
from clickhouse_driver.block import ColumnOrientedBlock
from clickhouse_driver.columns.datetime_provenance import (
    DateTimeTickProvenance,
)
from clickhouse_driver.context import Context
from clickhouse_driver.connection import ServerInfo
from clickhouse_driver.client import Client
from clickhouse_driver.errors import LogicalError
from clickhouse_driver.streams.native import (
    BlockInputStream, BlockOutputStream,
)
import clickhouse_driver.columns.datetimecolumn as datetimecolumn


# 2024-10-27 00:30Z and 01:30Z. Europe/Berlin falls back 03:00 -> 02:00 that
# morning, so both instants render as local 02:30, one at +02:00 (CEST) and
# one at +01:00 (CET).
TICK_0030Z_MS = 1729989000000
TICK_0130Z_MS = 1729992600000
TICK_0030Z_US = TICK_0030Z_MS * 1000
TICK_0130Z_US = TICK_0130Z_MS * 1000

BERLIN_MS = "DateTime64(3, 'Europe/Berlin')"
UTC_MS = "DateTime64(3, 'UTC')"


class NativeBuffer(BytesIO):
    """The Cython varint reader asks for ``read_one`` in addition to read."""

    def read_one(self):
        byte = self.read(1)
        if not byte:
            raise EOFError('unexpected end of native block')
        return byte[0]


def make_context(provenance, server_timezone='UTC'):
    context = Context()
    context.server_info = ServerInfo(
        name='ClickHouse', version_major=20, version_minor=10,
        version_patch=2, revision=1, timezone=server_timezone,
        display_name='in-memory',
        used_revision=defines.DBMS_MIN_REVISION_WITH_CUSTOM_SERIALIZATION,
    )
    context.settings = {'use_client_time_zone': False}
    context.client_settings = {
        'use_numpy': False,
        'input_format_null_as_default': False,
        'strings_as_bytes': False,
        'strings_encoding': 'utf-8',
        'datetime_provenance': provenance,
    }
    return context


def write_block(columns_with_types, columns, context=None):
    context = context or make_context(False)
    buffer = NativeBuffer()
    BlockOutputStream(buffer, context).write(
        ColumnOrientedBlock(
            columns_with_types=columns_with_types, data=list(columns),
        )
    )
    return buffer.getvalue()


def read_block(blob, context):
    return BlockInputStream(NativeBuffer(blob), context).read()


class ProvenanceDisabledTestCase(TestCase):
    def test_default_path_unchanged_and_no_provenance(self):
        blob = write_block(
            [('ts', BERLIN_MS)], [[TICK_0030Z_MS, TICK_0130Z_MS]]
        )
        block = read_block(blob, make_context(False))

        rows = block.get_rows()
        # Same naive wall time, but aware datetimes keep their own offsets.
        self.assertEqual(rows[0][0].replace(tzinfo=None),
                         datetime(2024, 10, 27, 2, 30))
        self.assertEqual(rows[1][0].replace(tzinfo=None),
                         datetime(2024, 10, 27, 2, 30))
        self.assertIsNone(block.datetime_provenance)

    def test_integer_write_path_still_supported(self):
        # Raw integers must pass through writing without timezone work.
        context = make_context(False)
        blob = write_block(
            [('ts', UTC_MS)], [[TICK_0030Z_MS]], context=context
        )
        block = read_block(blob, context)
        self.assertEqual(
            block.get_rows()[0][0],
            datetime(2024, 10, 27, 0, 30, tzinfo=utc),
        )


class DateTime64ProvenanceTestCase(TestCase):
    def test_dst_fallback_keeps_two_source_offsets_and_raw_ticks(self):
        blob = write_block(
            [('ts', BERLIN_MS)], [[TICK_0030Z_MS, TICK_0130Z_MS]]
        )
        block = read_block(blob, make_context(True))

        provenance = block.datetime_provenance[0]
        self.assertEqual(len(provenance), 2)

        first, second = provenance
        self.assertEqual(first.tick, TICK_0030Z_MS)
        self.assertEqual(second.tick, TICK_0130Z_MS)
        for record in provenance:
            self.assertEqual(record.scale, 3)
            self.assertEqual(record.tz_name, 'Europe/Berlin')
            self.assertEqual(record.tz_source, 'column')
            self.assertFalse(record.offset_naive)
            self.assertFalse(record.is_null)

        # Both display as 02:30 but carry distinct real source offsets.
        self.assertEqual(first.offset_seconds, 2 * 3600)
        self.assertEqual(second.offset_seconds, 1 * 3600)
        self.assertEqual(
            first.display.replace(tzinfo=None), datetime(2024, 10, 27, 2, 30)
        )
        self.assertEqual(
            second.display.replace(tzinfo=None), datetime(2024, 10, 27, 2, 30)
        )

        # Filing order follows the original ticks, not the colliding display.
        ordered = sorted(provenance, key=lambda record: record.tick)
        self.assertEqual(
            [record.tick for record in ordered],
            [TICK_0030Z_MS, TICK_0130Z_MS],
        )
        self.assertLess(ordered[0].tick, ordered[1].tick)

    def test_same_column_name_different_definition_is_independent(self):
        ticks = [TICK_0030Z_MS, TICK_0130Z_MS]

        berlin_blob = write_block([('ts', BERLIN_MS)], [ticks])
        utc_blob = write_block([('ts', UTC_MS)], [ticks])

        berlin_block = read_block(berlin_blob, make_context(True))
        utc_block = read_block(utc_blob, make_context(True))

        # Same name, same raw ticks, different column definition -> different
        # display and timezone evidence, with no cross-block leakage.
        self.assertEqual(
            berlin_block.columns_with_types, [('ts', BERLIN_MS)]
        )
        self.assertEqual(
            utc_block.columns_with_types, [('ts', UTC_MS)]
        )

        berlin_records = berlin_block.datetime_provenance[0]
        utc_records = utc_block.datetime_provenance[0]
        self.assertEqual(
            [r.tick for r in berlin_records],
            [r.tick for r in utc_records],
        )
        self.assertEqual(
            {r.tz_name for r in berlin_records}, {'Europe/Berlin'}
        )
        self.assertEqual({r.tz_name for r in utc_records}, {'UTC'})
        self.assertEqual(
            utc_block.get_rows()[0][0],
            datetime(2024, 10, 27, 0, 30, tzinfo=utc),
        )
        self.assertEqual(
            berlin_block.get_rows()[0][0].replace(tzinfo=None),
            datetime(2024, 10, 27, 2, 30),
        )

    def test_nullable_null_with_zero_slot_vs_genuine_zero_tick(self):
        spec = 'Nullable({})'.format(BERLIN_MS)
        # The NULL's underlying integer slot is the plain default 0; the
        # second row genuinely stores tick 0.
        blob = write_block([('ts', spec)], [[None, 0]])
        block = read_block(blob, make_context(True))

        rows = block.get_rows()
        self.assertIsNone(rows[0][0])
        self.assertEqual(
            rows[1][0].replace(tzinfo=None),
            datetime(1970, 1, 1, 1, 0),
        )

        null_record, zero_record = block.datetime_provenance[0]
        self.assertTrue(null_record.is_null)
        self.assertIsNone(null_record.tick)
        self.assertIsNone(null_record.offset_seconds)
        self.assertIsNone(null_record.display)

        self.assertFalse(zero_record.is_null)
        self.assertEqual(zero_record.tick, 0)
        self.assertEqual(zero_record.offset_seconds, 3600)
        self.assertEqual(
            zero_record.display.replace(tzinfo=None),
            datetime(1970, 1, 1, 1, 0),
        )

    def test_naive_display_still_preserves_source_offset(self):
        # No timezone on the column type: the regular display is offset
        # naive, but the provenance must retain the server-timezone basis.
        with patch.object(
            datetimecolumn, 'get_localzone_name_compat',
            return_value='Asia/Novosibirsk',
        ):
            context = make_context(True, server_timezone='Europe/Berlin')
            blob = write_block(
                [('ts', 'DateTime64(3)')],
                [[TICK_0030Z_MS, TICK_0130Z_MS]],
            )
            block = read_block(blob, context)

        records = block.datetime_provenance[0]
        self.assertTrue(all(record.offset_naive for record in records))
        self.assertEqual(
            [record.tz_source for record in records], ['server', 'server']
        )
        self.assertEqual(
            [record.tz_name for record in records],
            ['Europe/Berlin', 'Europe/Berlin'],
        )
        self.assertEqual(
            [record.offset_seconds for record in records], [7200, 3600]
        )
        # Display values are naive and collide; source offsets differ.
        self.assertEqual(
            [record.display for record in records],
            [datetime(2024, 10, 27, 2, 30),
             datetime(2024, 10, 27, 2, 30)],
        )

    def test_plain_datetime_scale_zero(self):
        seconds = [TICK_0030Z_MS // 1000, TICK_0130Z_MS // 1000]
        blob = write_block(
            [('ts', "DateTime('UTC')")], [seconds]
        )
        block = read_block(blob, make_context(True))
        records = block.datetime_provenance[0]
        self.assertEqual([record.scale for record in records], [0, 0])
        self.assertEqual(
            [record.tick for record in records], seconds
        )
        self.assertEqual(
            [record.offset_seconds for record in records], [0, 0]
        )

    def test_non_datetime_column_has_no_provenance(self):
        blob = write_block(
            [('id', 'Int32'), ('ts', BERLIN_MS)],
            [[1, 2], [TICK_0030Z_MS, TICK_0130Z_MS]],
        )
        block = read_block(blob, make_context(True))
        self.assertIsNone(block.datetime_provenance[0])
        self.assertIsInstance(
            block.datetime_provenance[1][0], DateTimeTickProvenance
        )


class DateTime64ProvenanceSparseTestCase(TestCase):
    def _sparse_blob(self):
        # Custom (sparse) serialization prefix byte 1, then the sparse
        # granule layout exercised by the driver's SparseSerialization.
        from clickhouse_driver.varint import write_varint
        from clickhouse_driver.writer import write_binary_uint8

        buffer = NativeBuffer()
        info_bytes = NativeBuffer()
        # BlockInfo: field 1 (is_overflows=0), field 2 (bucket_num=-1), end 0.
        write_varint(1, info_bytes)
        write_binary_uint8(0, info_bytes)
        write_varint(2, info_bytes)
        info_bytes.write((-1).to_bytes(4, 'little', signed=True))
        write_varint(0, info_bytes)
        buffer.write(info_bytes.getvalue())

        write_varint(1, buffer)  # one column
        write_varint(3, buffer)  # three rows
        name = b'ts'
        write_varint(len(name), buffer)
        buffer.write(name)
        spec = BERLIN_MS.encode()
        write_varint(len(spec), buffer)
        buffer.write(spec)
        write_binary_uint8(1, buffer)  # custom serialization present
        write_binary_uint8(1, buffer)  # use sparse

        # Two non-default values at granule positions 1 and 3.
        write_varint(0, buffer)  # index of first non-default -> position 1
        write_varint(1, buffer)  # gap to next -> position 3
        end_flag = 1 << 62
        write_varint(end_flag, buffer)
        # Non-default ticks at positions 1 and 3.
        buffer.write(TICK_0030Z_MS.to_bytes(8, 'little', signed=True))
        buffer.write(TICK_0130Z_MS.to_bytes(8, 'little', signed=True))
        return buffer.getvalue()

    def test_sparse_fillers_keep_aligned_default_provenance(self):
        block = read_block(self._sparse_blob(), make_context(True))
        records = block.datetime_provenance[0]
        self.assertEqual(len(records), 3)

        # Positions 1 and 3 carry the explicit ticks; position 2 is the
        # default filler with a genuine (non-NULL) tick 0.
        self.assertEqual(
            [record.tick for record in records],
            [TICK_0030Z_MS, 0, TICK_0130Z_MS],
        )
        self.assertFalse(any(record.is_null for record in records))
        self.assertEqual(records[1].tick, 0)
        # The filler provenance aligns with the filler display value.
        self.assertEqual(
            records[1].display, block.get_rows()[1][0]
        )


class CompanionEntryGuardTestCase(TestCase):
    def _client(self):
        # Construction does not open a connection.
        return Client('localhost')

    def test_insert_params_rejected_before_connecting(self):
        client = self._client()
        with patch.object(
            client.connection, 'force_connect', side_effect=AssertionError(
                'must not connect for an invalid call')
        ):
            with self.assertRaises(LogicalError):
                client.execute_with_datetime_provenance(
                    'INSERT INTO t (a) VALUES', [(1,)]
                )

    def test_numpy_mode_rejected(self):
        client = self._client()
        # Simulate the NumPy result path without NumPy being installed.
        client.client_settings['use_numpy'] = True
        with patch.object(
            client.connection, 'force_connect', side_effect=AssertionError(
                'must not connect when NumPy is enabled')
        ):
            with self.assertRaises(LogicalError):
                client.execute_with_datetime_provenance('SELECT 1')

    def test_setting_is_client_side_only(self):
        # The opt-in lives in available_client_settings, so it is consumed as
        # a client setting and never sent to the server as a ClickHouse
        # setting.
        self.assertIn(
            'datetime_provenance', Client.available_client_settings
        )
