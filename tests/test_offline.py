import io
import tempfile
import unittest
from pathlib import Path

import cantools
from cantools.offline import (
    OfflineDictionaryRegistry,
    OfflineLogParseError,
    OfflineLogParser,
    OfflineLogReader,
)


def dbc_source(frame_id, message_name, signal_name, factor, offset,
               node='NODE', extended=False, length=1):
    raw_id = frame_id | 0x80000000 if extended else frame_id
    return f'''VERSION ""
NS_ :
BS_:
BU_: {node}
BO_ {raw_id} {message_name}: {length} {node}
 SG_ {signal_name} : 0|8@1+ ({factor},{offset}) [0|255] "" {node}
'''


# Device jia, old approved version: standard 0x121, raw * 2.
JIA_OLD = dbc_source(0x121, 'JiaOld121', 'JiaSignal', 2, 0, node='JIA')

# Device jia, new approved version: 0x121 stays raw * 2 and 0x122
# becomes raw * 2 + 3 (raw 3 -> 9).
JIA_NEW = (
    dbc_source(0x121, 'JiaNew121', 'JiaSignal', 2, 0, node='JIA')
    + dbc_source(0x122, 'JiaNew122', 'JiaSignal122', 2, 3, node='JIA')
)

# Device yi: standard 0x122, raw + 4 (raw 3 -> 7).
YI = dbc_source(0x122, 'Yi122', 'YiSignal', 1, 4, node='YI')

# An extended-frame dictionary sharing the small id 0x122.
EXT = dbc_source(0x122, 'Ext122', 'ExtSignal', 1, 0, node='EXT',
                 extended=True)


def build_registry():
    # The old jia dictionary is approved until t = 1.0 s, the new one
    # from t = 1.0 s onwards.
    registry = OfflineDictionaryRegistry(frame_id_mask=0x7F0)
    registry.add_dbc_string(JIA_OLD,
                            source='jia-old.dbc',
                            channel='canA',
                            end=1.0)
    registry.add_dbc_string(JIA_NEW,
                            source='jia-new.dbc',
                            channel='canA',
                            start=1.0)
    registry.add_dbc_string(YI, source='yi.dbc', channel='canB')
    registry.add_dbc_string(EXT, source='ext.dbc')
    return registry


LOG = """# synthetic offline log
1 0.500 canA std 121 03
2 0.600 canB std 122 03
3 1.500 canA std 122 03
4 1.600 - std 122 03
5 1.700 - std 121 03
6 1.800 canB ext 122 03
7 1.900 canB std 122
8 - - std 122 03
"""


class OfflineLogReaderTest(unittest.TestCase):

    def setUp(self):
        self.reader = OfflineLogReader(build_registry())
        self.frames = self.reader.read_stream(io.StringIO(LOG))

    def test_original_frame_fields_are_preserved(self):
        first = self.frames[0]
        self.assertEqual(first.sequence, 1)
        self.assertEqual(first.timestamp, 0.5)
        self.assertEqual(first.channel, 'canA')
        self.assertEqual(first.frame_id, 0x121)
        self.assertFalse(first.is_extended_frame)
        self.assertEqual(first.data, b'\x03')

    def test_mask_only_feeds_the_family_report(self):
        # 0x121 and 0x122 are the same device family under 0x7F0, but
        # decoding keeps the original frame ids.
        self.assertTrue(all(frame.family == 0x120 for frame in self.frames))
        self.assertEqual(self.reader.family_summary(self.frames),
                         {0x120: len(self.frames)})

    def test_same_raw_is_split_between_channels(self):
        jia_121 = self.frames[0]
        yi_122 = self.frames[1]
        self.assertEqual([i.value for i in jia_121.interpretations], [6])
        self.assertEqual(jia_121.interpretations[0].dictionary_source,
                         'jia-old.dbc')
        self.assertEqual([i.value for i in yi_122.interpretations], [7])
        self.assertEqual(yi_122.interpretations[0].dictionary_source,
                         'yi.dbc')
        self.assertFalse(jia_121.pending or yi_122.pending)

    def test_new_jia_dictionary_is_used_in_its_segment(self):
        # After the approved switch, canA 0x122 must use jia's own new
        # value (9), never yi's value (7).
        jia_122 = self.frames[2]
        self.assertEqual(len(jia_122.interpretations), 1)
        interpretation = jia_122.interpretations[0]
        self.assertEqual(interpretation.value, 9)
        self.assertEqual(interpretation.dictionary_source, 'jia-new.dbc')
        self.assertFalse(jia_122.pending)

    def test_missing_channel_lists_all_readable_interpretations(self):
        # Without the channel labels the same raw 0x122 frame has two
        # different explanations (7 and 9); both must be listed and the
        # frame stays pending instead of picking one by load order.
        unlabeled = self.frames[3]
        self.assertIsNone(unlabeled.channel)
        values = sorted(i.value for i in unlabeled.interpretations)
        sources = sorted(i.dictionary_source
                         for i in unlabeled.interpretations)
        self.assertEqual(values, [7, 9])
        self.assertEqual(sources, ['jia-new.dbc', 'yi.dbc'])
        self.assertTrue(unlabeled.pending)

    def test_missing_channel_with_equal_values_is_not_pending(self):
        # With both jia versions approved at the same time, an unlabeled
        # 0x121 frame is explained twice but both yield 6: one distinct
        # value, so nothing is left pending.
        registry = OfflineDictionaryRegistry(frame_id_mask=0x7F0)
        registry.add_dbc_string(JIA_OLD, source='jia-old.dbc')
        registry.add_dbc_string(JIA_NEW, source='jia-new.dbc')
        registry.add_dbc_string(YI, source='yi.dbc')
        reader = OfflineLogReader(registry)

        unlabeled_121 = reader.read_stream(
            io.StringIO('1 - - std 121 03\n'))[0]
        self.assertEqual(
            sorted(i.value for i in unlabeled_121.interpretations), [6, 6])
        self.assertEqual(
            sorted(i.dictionary_source
                   for i in unlabeled_121.interpretations),
            ['jia-new.dbc', 'jia-old.dbc'])
        self.assertFalse(unlabeled_121.pending)

        # The same setup on 0x122 yields genuinely different values
        # (9 from jia-new, 7 from yi) and must stay pending.
        unlabeled_122 = reader.read_stream(
            io.StringIO('2 - - std 122 03\n'))[0]
        self.assertEqual(
            sorted(i.value for i in unlabeled_122.interpretations), [7, 9])
        self.assertTrue(unlabeled_122.pending)

    def test_standard_frame_does_not_borrow_extended_dictionary(self):
        extended = self.frames[5]
        self.assertTrue(extended.is_extended_frame)
        self.assertEqual(len(extended.interpretations), 1)
        self.assertEqual(extended.interpretations[0].value, 3)
        self.assertEqual(extended.interpretations[0].dictionary_source,
                         'ext.dbc')

        # A registry that only knows the extended 0x122 must not decode
        # an ordinary standard 0x122 frame with it.
        ext_only = OfflineDictionaryRegistry(frame_id_mask=0x7F0)
        ext_only.add_dbc_string(EXT, source='ext.dbc')
        reader = OfflineLogReader(ext_only)
        std_frame = reader.read_stream(
            io.StringIO('1 0.0 canB std 122 03\n'))[0]
        ext_frame = reader.read_stream(
            io.StringIO('1 0.0 canB ext 122 03\n'))[0]
        self.assertTrue(std_frame.undecodable)
        self.assertEqual(std_frame.interpretations, [])
        self.assertEqual(ext_frame.interpretations[0].value, 3)

    def test_undecodable_payload_is_reported_not_raised(self):
        empty = self.frames[6]
        self.assertEqual(empty.data, b'')
        self.assertTrue(empty.undecodable)
        self.assertEqual(empty.interpretations, [])
        self.assertFalse(empty.pending)

    def test_timestampless_frame_cannot_enter_a_timed_segment(self):
        # No timestamp means the time-scoped jia dictionaries do not
        # apply; the channel-independent yi dictionary still reads it.
        timeless = self.frames[7]
        self.assertIsNone(timeless.timestamp)
        self.assertEqual(len(timeless.interpretations), 1)
        self.assertEqual(timeless.interpretations[0].value, 7)
        self.assertEqual(timeless.interpretations[0].dictionary_source,
                         'yi.dbc')

    def test_old_records_remain_readable_with_the_old_dictionary(self):
        # The frame recorded before the approved switch keeps its old
        # explanation, sourced from the old dictionary version.
        old_frame = self.reader.read_stream(
            io.StringIO('1 0.500 canA std 121 03\n'))[0]
        self.assertEqual(old_frame.interpretations[0].value, 6)
        self.assertEqual(old_frame.interpretations[0].dictionary_source,
                         'jia-old.dbc')


class OfflineLogParserTest(unittest.TestCase):

    def test_blank_lines_and_comments_are_skipped(self):
        parser = OfflineLogParser()
        self.assertIsNone(parser.parse_line(''))
        self.assertIsNone(parser.parse_line('  # comment'))

    def test_missing_fields_raise(self):
        with self.assertRaises(OfflineLogParseError):
            OfflineLogParser().parse_line('1 0.0 canA std')

    def test_bad_frame_format_raises(self):
        with self.assertRaises(OfflineLogParseError):
            OfflineLogParser().parse_line('1 0.0 canA weird 121 03')

    def test_bad_frame_id_raises(self):
        with self.assertRaises(OfflineLogParseError):
            OfflineLogParser().parse_line('1 0.0 canA std xyz 03')

    def test_missing_channel_and_timestamp_tokens(self):
        entry = OfflineLogParser().parse_line('9 - - ext 122 03 ff')
        self.assertEqual(entry.sequence, 9)
        self.assertIsNone(entry.timestamp)
        self.assertIsNone(entry.channel)
        self.assertTrue(entry.is_extended_frame)
        self.assertEqual(entry.frame_id, 0x122)
        self.assertEqual(entry.data, b'\x03\xff')


class OfflineDictionaryFileTest(unittest.TestCase):

    def test_add_dbc_file_uses_basename_as_source(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'yi.dbc'
            path.write_text(YI, encoding='utf-8')

            registry = OfflineDictionaryRegistry(frame_id_mask=0x7F0)
            registry.add_dbc_file(path, channel='canB')
            reader = OfflineLogReader(registry)
            frame = reader.read_stream(
                io.StringIO('1 0.0 canB std 122 03\n'))[0]

        self.assertEqual(frame.interpretations[0].value, 7)
        self.assertEqual(frame.interpretations[0].dictionary_source,
                         'yi.dbc')


class PlainDatabaseDecodeTest(unittest.TestCase):

    def test_single_database_decode_message_is_unchanged(self):
        database = cantools.database.load_string(JIA_OLD, 'dbc')
        self.assertEqual(database.decode_message(0x121, b'\x03'),
                         {'JiaSignal': 6})


if __name__ == '__main__':
    unittest.main()
