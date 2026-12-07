import gc
import weakref
from io import BytesIO
from unittest import TestCase

from clickhouse_driver.columns.orderedmap import OrderedMap
from clickhouse_driver.columns.service import write_column
from clickhouse_driver.bufferedwriter import CompressedBufferedWriter
from clickhouse_driver.context import Context
from clickhouse_driver.streams import streaming

from tests.columns.test_orderedmap import (
    inner_offsets,
    make_context,
    outer_offsets,
)


ARRAY_SPEC = 'Array(Map(String, JSON))'
MAP_SPEC = 'Map(String, JSON)'


class StreamingColumnTestCase(TestCase):

    def setUp(self):
        self.context = make_context(ordered_maps=True)

    def read_back(self, spec, data, n_rows):
        return streaming.read_streamed_column(spec, data, n_rows, self.context)

    def test_matches_ordinary_wire_bytes(self):
        materialized = [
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

        ordinary = BytesIO()
        writer = CompressedBufferedWriter(ordinary, 1024)
        write_column(
            self.context, 'a', ARRAY_SPEC, materialized, writer)
        writer.flush()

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

        streamed = BytesIO()
        streaming.stream_write_column(
            streaming.AppendOnlySink(streamed),
            ARRAY_SPEC, source(), self.context)

        self.assertEqual(streamed.getvalue(), ordinary.getvalue())

    def test_offsets_and_empty_shapes(self):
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
        stats = streaming.stream_write_column(
            streaming.AppendOnlySink(archive),
            ARRAY_SPEC, source(), self.context)

        self.assertEqual(stats['rows'], 3)
        self.assertEqual(stats['maps'], 3)
        self.assertEqual(stats['pairs'], 4)
        # Path header is built from four real occurrences: before has
        # three Int64 leaves, after one String leaf.
        self.assertEqual(stats['paths'], {
            'before': {'Int64': 3},
            'after': {'String': 1},
        })

        back = self.read_back(ARRAY_SPEC, archive.getvalue(), 3)
        self.assertEqual(outer_offsets(back), [2, 3, 3])
        self.assertEqual(inner_offsets(back), [2, 2, 4])
        self.assertEqual(back[0][0].items(), [
            ('slot', {'before': 1}),
            ('slot', {'after': 'ok'}),
        ])
        self.assertEqual(back[1][0].items(), [
            ('slot', {'before': 0}),
            ('slot', {'before': 0}),
        ])
        # Empty map versus empty array stay distinguishable.
        self.assertIsInstance(back[0][1], OrderedMap)
        self.assertEqual(len(back[0][1]), 0)
        self.assertEqual(back[2], [])

    def test_borrowed_dict_cleared_and_refilled(self):
        # Only two pairs are ever consumed. The same borrowed dict is
        # handed over twice, cleared between the two yields.
        borrowed = {}

        def pairs():
            borrowed['before'] = 1
            yield ('slot', borrowed)
            del borrowed['before']
            borrowed['after'] = 'ok'
            yield ('slot', borrowed)

        def rows():
            yield pairs()

        archive = BytesIO()
        streaming.stream_write_column(
            streaming.AppendOnlySink(archive),
            MAP_SPEC, rows(), self.context)

        # The borrowed object ends up holding only the second value;
        # the archive must still carry both occurrences in order.
        self.assertEqual(borrowed, {'after': 'ok'})
        back = self.read_back(MAP_SPEC, archive.getvalue(), 1)
        self.assertEqual(back[0].items(), [
            ('slot', {'before': 1}),
            ('slot', {'after': 'ok'}),
        ])

    def test_nested_reused_value_keeps_its_snapshot(self):
        # The value of ``before`` itself borrows a reused nested array
        # and object. Mutating them after the pair is consumed must not
        # change the archived bytes.
        reused_array = [1, 2]
        reused_object = {'deep': 3}

        def pairs():
            yield ('slot', {'before': reused_array})
            yield ('slot', {'before': reused_object})

        def rows():
            yield pairs()

        archive = BytesIO()
        streaming.stream_write_column(
            streaming.AppendOnlySink(archive),
            MAP_SPEC, rows(), self.context)

        reused_array.append(99)
        reused_object['deep'] = 0

        back = self.read_back(MAP_SPEC, archive.getvalue(), 1)
        self.assertEqual(back[0].items(), [
            ('slot', {'before': [1, 2]}),
            ('slot', {'before': {'deep': 3}}),
        ])

    def test_consumed_value_is_not_retained(self):
        # Exercise through the public entry and prove the consumed leaf
        # object can be garbage collected (it was spooled, not retained).
        # A dict subclass instance is weak-referenceable, unlike dict.
        class Leaf(dict):
            pass

        leaf = Leaf(before=[1, 2, 3])
        reference = weakref.ref(leaf)

        def pairs():
            yield ('slot', leaf)

        def rows():
            yield pairs()

        archive = BytesIO()
        streaming.stream_write_column(
            streaming.AppendOnlySink(archive),
            MAP_SPEC, rows(), self.context)

        del leaf
        gc.collect()
        self.assertIsNone(reference())

        back = self.read_back(MAP_SPEC, archive.getvalue(), 1)
        self.assertEqual(back[0].items(), [
            ('slot', {'before': [1, 2, 3]}),
        ])

    def test_long_archive_rotating_values(self):
        n_rows = 2000

        def source():
            for i in range(n_rows):
                yield iter([
                    iter([('n', {'n': i % 7}), ('slot', {'k': i})]),
                    iter([('n', {'n': 'ok'})]),
                ])

        archive = BytesIO()
        stats = streaming.stream_write_column(
            streaming.AppendOnlySink(archive),
            ARRAY_SPEC, source(), self.context)

        # Same path ``n`` carries two distinct specs and reads back the
        # right value per map.
        self.assertEqual(stats['paths']['n'], {
            'Int64': n_rows,
            'String': n_rows,
        })

        back = self.read_back(ARRAY_SPEC, archive.getvalue(), n_rows)
        for i, row in enumerate(back):
            self.assertEqual(row[0]['n']['n'], i % 7)
            self.assertEqual(row[1]['n']['n'], 'ok')

    def test_source_failure_leaves_archive_untouched(self):
        n_rows = 100
        archive = BytesIO(b'MARKER')
        sink = streaming.AppendOnlySink(archive)
        before = sink.size

        def failing_source():
            for i in range(n_rows):
                maps = [iter([('slot', {'n': i})])]
                if i == n_rows - 1:
                    def boom():
                        raise RuntimeError('source exploded')
                        yield  # pragma: no cover
                    maps.append(boom())
                yield iter(maps)

        with self.assertRaises(RuntimeError):
            streaming.stream_write_column(
                sink, ARRAY_SPEC, failing_source(), self.context)

        self.assertEqual(archive.getvalue(), b'MARKER')
        self.assertEqual(sink.size, before)

        # Replace the failing last map with a legal one and read the
        # full archive back. Earlier rows reuse a dict whose ``before``
        # value must survive intact.
        reused = {}

        def legal_source():
            for i in range(n_rows):
                reused.clear()
                reused['before'] = i
                yield iter([
                    iter([('slot', reused)]),
                    iter([('slot', {'tail': 'ok'})]),
                ])

        good = BytesIO()
        streaming.stream_write_column(
            streaming.AppendOnlySink(good),
            ARRAY_SPEC, legal_source(), self.context)

        back = self.read_back(ARRAY_SPEC, good.getvalue(), n_rows)
        self.assertEqual(len(back), n_rows)
        self.assertEqual(back[0][0].items(), [('slot', {'before': 0})])
        self.assertEqual(back[-1][0].items(), [
            ('slot', {'before': n_rows - 1})])
        self.assertEqual(back[-1][1].items(), [
            ('slot', {'tail': 'ok'})])

    def test_unsupported_value_leaves_archive_untouched(self):
        archive = BytesIO(b'MARKER')
        sink = streaming.AppendOnlySink(archive)

        def source():
            yield iter([
                iter([('slot', {'a': [{'nested': 1}]})]),
            ])

        with self.assertRaises(streaming.StreamingValueError):
            streaming.stream_write_column(
                sink, ARRAY_SPEC, source(), self.context)

        self.assertEqual(archive.getvalue(), b'MARKER')

    def test_edge_json_values_match_ordinary_semantics(self):
        cases = [
            {'profile': {'name': 'x', 'age': 7}},
            {'a': 1, 'b': 'two', 'c': [1, None, 3], 'd': [1, 'x']},
            None,
            '{"text": 9}',
            {},
            {'flag': True, 'pi': 3.5},
        ]

        ordinary = BytesIO()
        writer = CompressedBufferedWriter(ordinary, 1024)
        write_column(
            self.context, 'a', MAP_SPEC,
            [{'slot': value} for value in cases], writer)
        writer.flush()

        def source():
            for value in cases:
                yield iter([('slot', value)])

        streamed = BytesIO()
        streaming.stream_write_column(
            streaming.AppendOnlySink(streamed),
            MAP_SPEC, source(), self.context)

        self.assertEqual(streamed.getvalue(), ordinary.getvalue())

        back = self.read_back(MAP_SPEC, streamed.getvalue(), len(cases))
        values = [map_value['slot'] for map_value in back]
        # The ordinary JSON writer coerces mixed-array nulls/ints to the
        # inferred element spec; streaming must produce identical bytes.
        self.assertEqual(values[1]['c'], [1, 0, 3])
        self.assertEqual(values[1]['d'], ['1', 'x'])
        self.assertEqual(values[3], {'text': 9})

    def test_source_is_consumed_only_once(self):
        class OneShotRows(object):
            def __init__(self):
                self.iterations = 0

            def __iter__(self):
                self.iterations += 1
                if self.iterations > 1:
                    raise AssertionError('source re-iterated')
                yield iter([iter([('slot', {'before': 1})])])

        rows = OneShotRows()
        archive = BytesIO()
        streaming.stream_write_column(
            streaming.AppendOnlySink(archive),
            ARRAY_SPEC, rows, self.context)

        self.assertEqual(rows.iterations, 1)
        back = self.read_back(ARRAY_SPEC, archive.getvalue(), 1)
        self.assertEqual(
            back[0][0].items(), [('slot', {'before': 1})])

    def test_default_tmp_dir_is_cleaned_up(self):
        import os
        import tempfile
        from unittest import mock

        created = []
        real_mkdtemp = tempfile.mkdtemp

        def tracking_mkdtemp(prefix=None):
            path = real_mkdtemp(prefix=prefix or 'ch-stream-')
            created.append(path)
            return path

        def source():
            # Bare Map: each row is one map (an iterator of pairs).
            yield iter([('slot', {'before': 1})])

        archive = BytesIO()
        with mock.patch.object(
                tempfile, 'mkdtemp', side_effect=tracking_mkdtemp):
            streaming.stream_write_column(
                streaming.AppendOnlySink(archive),
                MAP_SPEC, source(), self.context)

        self.assertEqual(len(created), 1)
        self.assertFalse(os.path.exists(created[0]))

    def test_caller_tmp_dir_is_left_alone(self):
        import os
        import shutil
        import tempfile

        tmp_dir = tempfile.mkdtemp(prefix='ch-test-')
        try:
            def source():
                # Bare Map: each row is one map (an iterator of pairs).
                yield iter([('slot', {'before': 1})])

            archive = BytesIO()
            streaming.stream_write_column(
                streaming.AppendOnlySink(archive),
                MAP_SPEC, source(), self.context, tmp_dir=tmp_dir)

            # Caller-owned area is not removed; all spool files inside it
            # are closed and readable for inspection.
            entries = os.listdir(tmp_dir)
            self.assertIn('map-offsets', entries)
            self.assertIn('keys', entries)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


class StreamingBlockTestCase(TestCase):

    def setUp(self):
        self.context = make_context(ordered_maps=True)

    def test_block_atomicity_on_column_failure(self):
        archive = BytesIO(b'MARKER')
        sink = streaming.AppendOnlySink(archive)

        def failing():
            yield iter([
                iter([('slot', {'n': 1})]),
            ])
            def boom():
                raise RuntimeError('boom')
                yield  # pragma: no cover
            yield iter([boom()])

        with self.assertRaises(RuntimeError):
            streaming.stream_write_block(
                sink,
                [('tracks', ARRAY_SPEC)],
                [streaming.StreamingRows(failing())],
                self.context,
            )

        self.assertEqual(archive.getvalue(), b'MARKER')

    def test_block_mixes_materialised_and_streaming_columns(self):
        def streaming_source():
            yield iter([
                iter([('slot', {'before': 1}), ('slot', {'after': 'ok'})]),
            ])
            yield iter([])

        archive = BytesIO()
        streaming.stream_write_block(
            streaming.AppendOnlySink(archive),
            [('id', 'Int32'), ('tracks', ARRAY_SPEC)],
            [[10, 20], streaming.StreamingRows(streaming_source())],
            self.context,
        )

        block = streaming.read_native_block(archive.getvalue(), self.context)
        self.assertEqual(block.num_rows, 2)
        self.assertEqual(list(block.get_column_by_index(0)), [10, 20])
        tracks = block.get_column_by_index(1)
        self.assertEqual(tracks[0][0].items(), [
            ('slot', {'before': 1}),
            ('slot', {'after': 'ok'}),
        ])
        self.assertEqual(tracks[1], [])

    def test_block_row_count_mismatch_rejected(self):
        def source():
            yield iter([iter([('slot', {'before': 1})])])

        archive = BytesIO()
        with self.assertRaises(ValueError):
            streaming.stream_write_block(
                streaming.AppendOnlySink(archive),
                [('id', 'Int32'), ('tracks', ARRAY_SPEC)],
                [[1, 2, 3], streaming.StreamingRows(source())],
                self.context,
            )
        self.assertEqual(archive.getvalue(), b'')

    def test_unsupported_spec_rejected(self):
        archive = BytesIO()
        with self.assertRaises(streaming.StreamingValueError):
            streaming.stream_write_column(
                streaming.AppendOnlySink(archive),
                'Map(String, UInt64)',
                iter([]), self.context)
        self.assertEqual(archive.getvalue(), b'')
