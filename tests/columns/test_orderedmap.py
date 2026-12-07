from io import BytesIO
from unittest import TestCase

from clickhouse_driver.bufferedreader import CompressedBufferedReader
from clickhouse_driver.bufferedwriter import CompressedBufferedWriter
from clickhouse_driver.columns.orderedmap import OrderedMap
from clickhouse_driver.columns.service import read_column, write_column
from clickhouse_driver.context import Context
from clickhouse_driver.streams import streaming


def make_context(ordered_maps=False):
    context = Context()
    context.client_settings = {
        'use_numpy': False,
        'strings_as_bytes': False,
        'input_format_null_as_default': False,
        'ordered_maps': ordered_maps,
    }
    context.settings = {}
    return context


def make_native_context(ordered_maps=True):
    # The production block streams read the framing revision off the
    # server info. Offline we claim the newest revision the driver
    # speaks, which is exactly what a current server would negotiate.
    from clickhouse_driver import defines
    from clickhouse_driver.connection import ServerInfo

    context = make_context(ordered_maps)
    revision = defines.CLIENT_REVISION
    context.server_info = ServerInfo(
        'offline', 0, 0, 0, revision, 'UTC', 'offline', revision)
    return context


def column_round_trip(spec, items, context):
    sink = BytesIO()
    writer = CompressedBufferedWriter(sink, 1024)
    # prepare_items can mutate its input; write a copy.
    write_column(context, 'a', spec, list(items), writer)
    writer.flush()

    chunks = [sink.getvalue()]
    reader = CompressedBufferedReader(
        lambda: chunks.pop() if chunks else b'', 1024)
    column = list(read_column(context, spec, len(items), reader))
    return column, sink.getvalue()


def outer_offsets(rows):
    offsets = []
    total = 0
    for row in rows:
        total += len(row)
        offsets.append(total)
    return offsets


def inner_offsets(rows):
    offsets = []
    total = 0
    for row in rows:
        for map_value in row:
            total += len(map_value)
            offsets.append(total)
    return offsets


class OrderedMapContainerTestCase(TestCase):

    def test_keeps_duplicate_keys_and_order(self):
        ordered = OrderedMap([
            ('slot', {'before': 1}),
            ('slot', {'after': 'ok'}),
        ])
        self.assertEqual(ordered.keys(), ['slot', 'slot'])
        self.assertEqual(
            ordered.values(), [{'before': 1}, {'after': 'ok'}])
        self.assertEqual(ordered.items(), [
            ('slot', {'before': 1}),
            ('slot', {'after': 'ok'}),
        ])
        self.assertEqual(len(ordered), 2)
        # Dict-compatible lookup resolves to the last pair.
        self.assertEqual(ordered['slot'], {'after': 'ok'})
        self.assertEqual(ordered.get('missing', 7), 7)

    def test_pop_at_and_equality(self):
        ordered = OrderedMap([('a', 1), ('a', 2), ('b', 3)])
        self.assertEqual(ordered.pop_at(0), ('a', 1))
        self.assertEqual(ordered.items(), [('a', 2), ('b', 3)])
        self.assertEqual(ordered, OrderedMap([('a', 2), ('b', 3)]))
        self.assertEqual(ordered, {'a': 2, 'b': 3})

    def test_dict_view_collapses_duplicates(self):
        ordered = OrderedMap([('slot', 1), ('slot', 2)])
        self.assertEqual(ordered.to_dict(), {'slot': 2})


class OrderedMapNativeColumnTestCase(TestCase):

    spec = 'Array(Map(String, JSON))'

    def sample_rows(self):
        return [
            [
                OrderedMap([
                    ('slot', {'before': 1}),
                    ('slot', {'after': 'ok'}),
                ]),
                OrderedMap(),
            ],
            [
                OrderedMap([
                    ('slot', {'before': 0}),
                    ('slot', {'before': 0}),
                ]),
            ],
            [],
        ]

    def test_round_trip_preserves_pairs_order_and_empty_shapes(self):
        context = make_context(ordered_maps=True)
        rows = self.sample_rows()
        back, _ = column_round_trip(self.spec, rows, context)

        self.assertEqual(back, rows)

        # Empty map (row 0, second entry) vs empty array (row 2).
        self.assertEqual(len(back[0][1]), 0)
        self.assertIsInstance(back[0][1], OrderedMap)
        self.assertEqual(back[2], [])

        # All four original JSON occurrences survive, including the
        # two same-named slot pairs in the first map.
        first_map = back[0][0]
        self.assertEqual(first_map.items(), [
            ('slot', {'before': 1}),
            ('slot', {'after': 'ok'}),
        ])
        self.assertEqual(back[1][0].items(), [
            ('slot', {'before': 0}),
            ('slot', {'before': 0}),
        ])

    def test_cumulative_offsets(self):
        context = make_context(ordered_maps=True)
        back, _ = column_round_trip(
            self.spec, self.sample_rows(), context)

        self.assertEqual(outer_offsets(back), [2, 3, 3])
        self.assertEqual(inner_offsets(back), [2, 2, 4])

    def test_default_dict_interface_unchanged(self):
        context = make_context(ordered_maps=False)
        rows = [
            [
                OrderedMap([
                    ('slot', {'before': 1}),
                    ('slot', {'after': 'ok'}),
                ]),
                OrderedMap(),
            ],
        ]
        back, _ = column_round_trip(self.spec, rows, context)

        # Reading stays dict-based and duplicate keys collapse.
        self.assertIsInstance(back[0][0], dict)
        self.assertEqual(back[0][0], {'slot': {'after': 'ok'}})
        self.assertEqual(back[0][1], {})

    def test_bare_map_empty_map(self):
        context = make_context(ordered_maps=True)
        back, _ = column_round_trip(
            'Map(String, JSON)', [OrderedMap()], context)
        self.assertIsInstance(back[0], OrderedMap)
        self.assertEqual(len(back[0]), 0)

    def test_no_rows_column(self):
        context = make_context(ordered_maps=True)
        back, _ = column_round_trip(self.spec, [], context)
        self.assertEqual(back, [])

    def test_delete_first_pair_and_rewrite(self):
        context = make_context(ordered_maps=True)
        back, _ = column_round_trip(
            self.spec, self.sample_rows(), context)

        # Caller explicitly deletes the first item read in.
        back[0][0].pop_at(0)
        rewritten, _ = column_round_trip(self.spec, back, context)

        self.assertEqual(outer_offsets(rewritten), [2, 3, 3])
        self.assertEqual(inner_offsets(rewritten), [1, 1, 3])
        self.assertEqual(rewritten[0][0].items(), [
            ('slot', {'after': 'ok'}),
        ])


class OrderedMapNativeBlockTestCase(TestCase):

    spec = 'Array(Map(String, JSON))'

    def test_block_read_write_read(self):
        context = make_context(ordered_maps=True)
        rows = [
            [
                OrderedMap([
                    ('slot', {'before': 1}),
                    ('slot', {'after': 'ok'}),
                ]),
                OrderedMap(),
            ],
            [
                OrderedMap([
                    ('slot', {'before': 0}),
                    ('slot', {'before': 0}),
                ]),
            ],
            [],
        ]

        def source():
            yield iter([
                iter([
                    ('slot', {'before': 1}),
                    ('slot', {'after': 'ok'}),
                ]),
                iter([]),
            ])
            yield iter([
                iter([
                    ('slot', {'before': 0}),
                    ('slot', {'before': 0}),
                ]),
            ])
            yield iter([])

        archive = BytesIO()
        streaming.stream_write_block(
            streaming.AppendOnlySink(archive),
            [('tracks', self.spec)],
            [streaming.StreamingRows(source())],
            context,
        )

        block = streaming.read_native_block(archive.getvalue(), context)
        self.assertEqual(block.num_rows, 3)
        self.assertEqual(block.num_columns, 1)
        self.assertEqual(block.get_column_by_index(0), rows)

        # Rewrite the read block through the ordinary native entry and
        # read it again: the rows, entries and ordering stay identical.
        re_sink = BytesIO()
        writer = CompressedBufferedWriter(re_sink, 1024)
        write_column(
            context, 'tracks', self.spec,
            block.get_column_by_index(0), writer)
        writer.flush()

        chunks = [re_sink.getvalue()]
        reader = CompressedBufferedReader(
            lambda: chunks.pop() if chunks else b'', 1024)
        again = list(read_column(context, self.spec, 3, reader))
        self.assertEqual(again, rows)

    def test_empty_block(self):
        context = make_context(ordered_maps=True)
        archive = BytesIO()

        def empty():
            return
            yield  # pragma: no cover

        streaming.stream_write_block(
            streaming.AppendOnlySink(archive),
            [('tracks', self.spec)],
            [streaming.StreamingRows(empty())],
            context,
        )
        block = streaming.read_native_block(archive.getvalue(), context)
        # Native stream convention: a zero-row block carries the column
        # names/types but no column data.
        self.assertEqual(block.num_rows, 0)
        self.assertEqual(block.columns_with_types, [
            ('tracks', self.spec),
        ])
        self.assertEqual(block.get_columns(), [])


class NativeBlockStreamTestCase(TestCase):
    """Read/write/read through the production native block stream classes,
    not the streaming module's own block helper."""

    spec = 'Array(Map(String, JSON))'

    def _native_read(self, data, context):
        from clickhouse_driver.streams.native import BlockInputStream

        chunks = [data]
        reader = CompressedBufferedReader(
            lambda: chunks.pop() if chunks else b'', 1024)
        return BlockInputStream(reader, context).read()

    def _native_write(self, block, context):
        from clickhouse_driver.streams.native import BlockOutputStream

        sink = BytesIO()
        writer = CompressedBufferedWriter(sink, 1024)
        BlockOutputStream(writer, context).write(block)
        writer.flush()
        return sink.getvalue()

    def _streamed_block_bytes(self, context):
        def source():
            yield iter([
                iter([
                    ('slot', {'before': 1}),
                    ('slot', {'after': 'ok'}),
                ]),
                iter([]),
            ])
            yield iter([
                iter([
                    ('slot', {'before': 0}),
                    ('slot', {'before': 0}),
                ]),
            ])
            yield iter([])

        archive = BytesIO()
        streaming.stream_write_block(
            streaming.AppendOnlySink(archive),
            [('tracks', self.spec)],
            [streaming.StreamingRows(source())],
            context,
        )
        return archive.getvalue()

    def test_read_rewrite_read_via_native_streams(self):
        context = make_native_context()
        block = self._native_read(
            self._streamed_block_bytes(context), context)

        self.assertEqual(block.num_rows, 3)
        column = block.get_column_by_index(0)
        self.assertEqual(inner_like_offsets(column), [2, 2, 4])

        # Rewrite the block with the production block output stream and
        # read it back with the production input stream.
        rewritten = self._native_write(block, context)
        again = self._native_read(rewritten, context)
        self.assertEqual(
            again.get_column_by_index(0),
            block.get_column_by_index(0))

    def test_delete_first_item_then_native_rewrite(self):
        context = make_native_context()
        block = self._native_read(
            self._streamed_block_bytes(context), context)
        column = block.get_column_by_index(0)

        # Caller explicitly deletes the first item read in.
        column[0][0].pop_at(0)

        rewritten = self._native_write(block, context)
        again = self._native_read(rewritten, context)
        result = again.get_column_by_index(0)

        self.assertEqual(outer_like_offsets(result), [2, 3, 3])
        self.assertEqual(inner_like_offsets(result), [1, 1, 3])
        self.assertEqual(result[0][0].items(), [
            ('slot', {'after': 'ok'}),
        ])


def outer_like_offsets(rows):
    offsets = []
    total = 0
    for row in rows:
        total += len(row)
        offsets.append(total)
    return offsets


def inner_like_offsets(rows):
    offsets = []
    total = 0
    for row in rows:
        for map_value in row:
            total += len(map_value)
            offsets.append(total)
    return offsets
