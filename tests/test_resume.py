import io
import json
import os
import tempfile
import unittest

import pytest

import cantools
from cantools import resume

DBC_PATH = os.path.join(os.path.dirname(__file__),
                        'files',
                        'dbc',
                        'resume.dbc')


def sample_bytes(raw, message='Sample', signal='Reading'):
    dbase = cantools.database.load_file(DBC_PATH)
    message = dbase.get_message_by_name(message)
    data = message.encode({signal: raw}, scaling=False)
    return data


def checksum_bytes(raw):
    return sample_bytes(raw, 'Checksum', 'Check')


class ResumeTestCase(unittest.TestCase):
    def setUp(self):
        self.dbase = cantools.database.load_file(DBC_PATH)
        self.sample_message = self.dbase.get_message_by_name('Sample')
        self.checksum_message = self.dbase.get_message_by_name('Checksum')
        self.tmpdir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmpdir.name, 'resume.json')

    def tearDown(self):
        self.tmpdir.cleanup()

    def sample(self, line, number, raw):
        return resume.FrameRecord.sample(line, number,
                                         sample_bytes(raw))

    def checksum(self, line, raw, covers):
        return resume.FrameRecord.checksum(line, checksum_bytes(raw), covers)

    def warehouse(self):
        return resume.Warehouse(self.dbase,
                                'Sample',
                                'Reading',
                                'Checksum',
                                'Check',
                                path=self.path)

    def ledger(self):
        """The A/B/C/D capture from the specification."""

        return self.warehouse()

    def test_abc_d_ledger(self):
        warehouse = self.ledger()

        result = warehouse.submit(
            resume.Volume('bench', 1, (
                self.checksum(10, 0x03, [1, 2]),
                self.checksum(11, 0x06, [2, 3]),
                self.checksum(12, 0x09, [1, 4]),
            )))

        # Every sample is still underdetermined.
        self.assertEqual(result.changed, ())
        self.assertEqual(warehouse.results('bench'), ())

        sealed = warehouse.seal('bench', 2)
        self.assertEqual([(item.sample_number, item.status)
                          for item in sealed],
                         [(1, resume.Status.MISSING),
                          (2, resume.Status.MISSING)])

        # Drop the sealed volume file and reopen from the resume state.
        reopened = self.warehouse()

        self.assertEqual([(item.sample_number, item.status)
                          for item in reopened.sealed('bench')],
                         [(1, resume.Status.MISSING),
                          (2, resume.Status.MISSING)])
        self.assertEqual(reopened.values('bench'),
                         {1: None, 2: None})

        result = reopened.submit(
            resume.Volume('bench', 2, (self.sample(13, 4, 0x08),)))

        changed = {item.sample_number: item for item in result.changed}
        self.assertEqual(set(changed), {3, 4})

        self.assertEqual(changed[4].status, resume.Status.DIRECT)
        self.assertEqual(changed[4].raw_value, 0x08)
        self.assertEqual(changed[4].value, 0x08)
        self.assertEqual(changed[4].line_number, 13)

        self.assertEqual(changed[3].status, resume.Status.RECOVERED)
        self.assertEqual(changed[3].raw_value, 0x04)
        self.assertEqual(changed[3].value, 0x04)
        # The recovery can be re-checked from the original lines.
        self.assertEqual(set(changed[3].provenance), {10, 11, 12, 13})

        self.assertEqual(reopened.values('bench'),
                         {1: None, 2: None, 3: 0x04, 4: 0x08})

        # The sealed missing records are final.
        self.assertEqual([(item.sample_number, item.status)
                          for item in reopened.sealed('bench')],
                         [(1, resume.Status.MISSING),
                          (2, resume.Status.MISSING)])

        with pytest.raises(resume.ConflictError) as cm:
            reopened.submit(
                resume.Volume('bench', 3,
                              (self.checksum(14, 0x0D, [3, 4]),)))

        self.assertEqual(set(cm.value.witness_lines), {10, 11, 12, 14})
        self.assertEqual(reopened.values('bench'),
                         {1: None, 2: None, 3: 0x04, 4: 0x08})

    def test_conflicting_direct_reading_is_rejected_atomically(self):
        warehouse = self.ledger()
        warehouse.submit(
            resume.Volume('bench', 1, (self.sample(10, 1, 0x11),)))

        with pytest.raises(resume.ConflictError) as cm:
            warehouse.submit(
                resume.Volume('bench', 2, (
                    self.checksum(11, 0x00, [2, 3]),
                    self.sample(12, 1, 0x22),
                )))

        self.assertEqual(set(cm.value.witness_lines), {10, 12})
        # The checksum in the rejected volume was not accepted either.
        self.assertEqual(warehouse.values('bench'), {1: 0x11})

        # The already accepted delivery can still be replayed.
        result = warehouse.submit(
            resume.Volume('bench', 1, (self.sample(10, 1, 0x11),)))
        self.assertTrue(result.replayed)
        self.assertEqual(result.changed, ())

    def test_conflicting_checksum_within_one_volume_is_atomic(self):
        warehouse = self.ledger()
        warehouse.submit(
            resume.Volume('bench', 1, (
                self.sample(10, 1, 0x01),
                self.sample(11, 2, 0x02),
            )))

        with pytest.raises(resume.ConflictError) as cm:
            warehouse.submit(
                resume.Volume('bench', 2, (
                    self.checksum(12, 0x00, [1, 2]),
                    self.sample(13, 3, 0x05),
                )))

        self.assertEqual(set(cm.value.witness_lines), {10, 11, 12})
        self.assertEqual(warehouse.values('bench'), {1: 0x01, 2: 0x02})

    def test_checksum_received_before_seal_constrains_open_samples(self):
        warehouse = self.ledger()
        warehouse.submit(
            resume.Volume('bench', 1,
                          (self.checksum(10, 0x01, [1, 2]),)))
        warehouse.seal('bench', 1)

        reopened = self.warehouse()
        result = reopened.submit(
            resume.Volume('bench', 2, (self.sample(11, 2, 0x05),)))

        changed = {item.sample_number: item for item in result.changed}
        # Sample 1 is sealed missing, but its checksum still determines
        # sample 2 from a check received before the seal.
        self.assertEqual(changed[2].status, resume.Status.DIRECT)
        self.assertEqual(reopened.sealed('bench')[0].status,
                         resume.Status.MISSING)

    def test_sealed_gap_is_missing_and_later_rejected(self):
        warehouse = self.ledger()
        warehouse.submit(resume.Volume('bench', 1, ()))
        sealed = warehouse.seal('bench', 0)
        self.assertEqual(sealed, ())

        with pytest.raises(ValueError):
            warehouse.submit(
                resume.Volume('bench', 2, (self.sample(10, 0, 0x01),)))

    def test_unmentioned_sample_numbers_are_not_invented_at_seal(self):
        warehouse = self.ledger()
        warehouse.submit(resume.Volume('bench', 1, ()))
        warehouse.seal('bench', 5)

        self.assertEqual(warehouse.sealed('bench'), ())

    def test_wider_unsigned_group_recovers_transitively(self):
        data = open(DBC_PATH, encoding='utf-8').read()
        data = data.replace('SG_ Reading : 0|8@1+', 'SG_ Reading : 0|16@1+')
        data = data.replace('SG_ Check : 0|8@1+', 'SG_ Check : 0|16@1+')
        data = data.replace('[0|255]', '[0|65535]')
        dbase = cantools.database.load_string(data, 'dbc')
        sample_message = dbase.get_message_by_name('Sample')
        checksum_message = dbase.get_message_by_name('Checksum')

        def sample(number, raw):
            return resume.FrameRecord.sample(
                number,
                number - 9,
                sample_message.encode({'Reading': raw}, scaling=False))

        def checksum(line, raw, covers):
            return resume.FrameRecord.checksum(
                line, checksum_message.encode({'Check': raw}, scaling=False),
                covers)

        warehouse = resume.Warehouse(dbase, 'Sample', 'Reading',
                                     'Checksum', 'Check', path=self.path)
        warehouse.submit(
            resume.Volume('bench', 1, (
                sample(10, 0x1234),
                checksum(11, 0x1234 ^ 0x00FF, [1, 2]),
                checksum(12, 0x00FF ^ 0xABCD, [2, 3]),
            )))

        self.assertEqual(warehouse.values('bench'),
                         {1: 0x1234, 2: 0x00FF, 3: 0xABCD})

    def test_delivery_numbers_must_increase_and_retry_is_idempotent(self):
        warehouse = self.ledger()
        volume = resume.Volume('bench', 1, (self.sample(10, 1, 0x01),))

        first = warehouse.submit(volume)
        self.assertFalse(first.replayed)
        self.assertEqual([item.sample_number for item in first.changed], [1])

        before = open(self.path, encoding='utf-8').read()
        retry = warehouse.submit(volume)
        self.assertTrue(retry.replayed)
        self.assertEqual(retry.changed, ())
        self.assertEqual(open(self.path, encoding='utf-8').read(), before)

        # An accepted delivery number cannot be replaced by other content.
        with pytest.raises(ValueError):
            warehouse.submit(
                resume.Volume('bench', 1, (self.sample(10, 1, 0x02),)))

        # A retry of the accepted delivery still changes nothing.
        older = warehouse.submit(volume)
        self.assertTrue(older.replayed)
        self.assertEqual(warehouse.values('bench'), {1: 0x01})

    def test_direct_value_is_published_with_its_own_conversion(self):
        dbase = cantools.database.load_file(DBC_PATH)
        message = dbase.get_message_by_name('ScaledSample')
        data = message.encode({'Reading': 8}, scaling=False)

        warehouse = resume.Warehouse(dbase, 'ScaledSample', 'Reading',
                                     'Checksum', 'Check', path=self.path)
        result = warehouse.submit(
            resume.Volume('bench', 1,
                          (resume.FrameRecord.sample(10, 1, data),)))

        # Raw 8 is published as 8 * 0.5 + 1.
        self.assertEqual(result.changed[0].raw_value, 8)
        self.assertEqual(result.changed[0].value, 5.0)

    def test_captures_and_groups_are_accounted_separately(self):
        warehouse = self.ledger()
        warehouse.submit(
            resume.Volume('a', 1, (self.sample(10, 1, 0x01),)))
        warehouse.submit(
            resume.Volume('b', 1, (self.sample(10, 1, 0x02),)))
        warehouse.submit(
            resume.Volume('a', 1, (self.sample(10, 1, 0x03),),
                          group='other'))

        self.assertEqual(warehouse.values('a'), {1: 0x01})
        self.assertEqual(warehouse.values('b'), {1: 0x02})
        self.assertEqual(warehouse.values('a', group='other'), {1: 0x03})

        reopened = self.warehouse()
        self.assertEqual(reopened.values('a'), {1: 0x01})
        self.assertEqual(reopened.values('b'), {1: 0x02})
        self.assertEqual(reopened.values('a', group='other'), {1: 0x03})

    def test_resume_state_does_not_grow_with_settled_volumes(self):
        warehouse = self.ledger()
        warehouse.submit(resume.Volume('bench', 1, ()))
        warehouse.seal('bench', 0)

        sizes = []
        for delivery_number in range(2, 30):
            warehouse.submit(
                resume.Volume('bench', delivery_number, (
                    self.sample(delivery_number * 10,
                                delivery_number,
                                delivery_number),
                )))
            warehouse.seal('bench', delivery_number)

            with open(self.path, encoding='utf-8') as fin:
                state = json.load(fin)
            group = state['captures']['bench']['groups']['default']
            # Resume facts, not the sealed deliverable ledger, stay
            # bounded as settled volumes accumulate.
            sizes.append(len(json.dumps({
                'samples': group['samples'],
                'checksums': group['checksums'],
            })))

        self.assertEqual(max(sizes), min(sizes))
        self.assertLessEqual(max(sizes), 100)

    def test_checksum_validates_a_direct_reading(self):
        warehouse = self.ledger()
        warehouse.submit(
            resume.Volume('bench', 1, (
                self.sample(10, 1, 0x01),
                self.sample(11, 2, 0x02),
            )))

        # A correct checksum adds no new fact and is accepted silently.
        warehouse.submit(
            resume.Volume('bench', 2,
                          (self.checksum(12, 0x03, [1, 2]),)))

        # A contradicting checksum is rejected with both readings.
        with pytest.raises(resume.ConflictError) as cm:
            warehouse.submit(
                resume.Volume('bench', 3,
                              (self.checksum(13, 0x04, [1, 2]),)))

        self.assertEqual(set(cm.value.witness_lines), {10, 11, 13})

    def test_signed_or_width_mismatched_signals_are_rejected(self):
        data = open(DBC_PATH, encoding='utf-8').read()
        data = data.replace('SG_ Check : 0|8@1+', 'SG_ Check : 0|7@1+')
        dbase = cantools.database.load_string(data, 'dbc')

        with pytest.raises(ValueError):
            resume.Warehouse(dbase, 'Sample', 'Reading', 'Checksum', 'Check')

    def test_candump_and_dbc_decoding_are_unchanged(self):
        parser = cantools.logreader.Parser(
            io.StringIO('(000.000000)  vcan0  100   [8]  '
                        '01 00 00 00 00 00 00 00\n'))

        frames = list(parser)
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0].frame_id, 0x100)

        message = self.dbase.get_message_by_name('Sample')
        self.assertEqual(message.decode(frames[0].data),
                         {'Reading': 1})


if __name__ == '__main__':
    unittest.main()
