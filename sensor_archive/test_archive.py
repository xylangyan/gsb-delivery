import unittest

from bitarray import bitarray

from sensor_archive import (
    BatchVerification, Ledger, Page, Receipt, TableSpec,
    code_dict, code_words, complete_tables, completion_count,
    native_reread, scan_symbol_positions,
)
from sensor_archive.pages import FragmentStore, PageStore

W, Y, T, X = '温', '压', '停', '校'


def packed(bit_string):
    """Pack a bit string into bytes, returning (data, nbits)."""
    bits = bitarray(bit_string, endian='big')
    nbits = len(bits)
    bits.fill()
    return bytes(bits), nbits


class CodeTableTests(unittest.TestCase):

    def test_code_words_match_worked_example(self):
        self.assertEqual(code_words([0, 1, 2]), ['0', '10', '11'])
        self.assertEqual(code_words([0, 0, 4]),
                         ['00', '01', '10', '11'])

    def test_native_reread_slot_indices_and_spans(self):
        bits = bitarray('0011')
        indices, spans = native_reread(bits, [0, 1, 2])
        self.assertEqual(indices, [0, 0, 2])
        self.assertEqual(spans, [(0, 1), (1, 2), (2, 4)])

        indices, spans = native_reread(bits, [0, 0, 4])
        self.assertEqual(indices, [0, 3])
        self.assertEqual(spans, [(0, 2), (2, 4)])

    def test_native_reread_respects_effective_limit(self):
        # 4 effective bits plus 4 padding tail bits; padding never read.
        data, nbits = packed('0011')
        page = Page(data, nbits, 'p')
        self.assertEqual(page.data, bytes([0b00110000]))
        view = bitarray(buffer=page.data, endian='big')
        indices, spans = native_reread(view, [0, 1, 2], nbits)
        self.assertEqual(indices, [0, 0, 2])
        self.assertEqual(spans[-1], (2, 4))

    def test_code_crossing_limit_is_rejected(self):
        data, _ = packed('0100')          # second code '10' would end at 3
        page = Page(data, 2, 'p')
        view = bitarray(buffer=page.data, endian='big')
        with self.assertRaises(ValueError):
            native_reread(view, [0, 1, 2], 2)

    def test_code_dict_roundtrip_with_bitarray_codec(self):
        symbols = [W, Y, T]
        codedict = code_dict([0, 1, 2], symbols)
        stream = bitarray()
        stream.encode(codedict, [W, W, T])
        self.assertEqual(stream.to01(), '0011')
        self.assertEqual(list(stream.decode(codedict)), [W, W, T])

    def test_complete_tables_known_slots_only(self):
        spec = TableSpec([0, 1, 2], known={0: W, 1: Y, 2: T})
        self.assertEqual(list(complete_tables(spec)), [[W, Y, T]])

    def test_complete_tables_candidate_slots_and_distinctness(self):
        spec = TableSpec(
            [0, 0, 4],
            known={0: W, 3: X},
            candidates={1: (Y, T), 2: (Y, T)},
            distinct=((1, 2),),
        )
        self.assertEqual(completion_count(spec), 4)
        self.assertEqual(sorted(complete_tables(spec)),
                         sorted([[W, Y, T, X], [W, T, Y, X]]))

    def test_distinct_pins_validated_upfront(self):
        with self.assertRaises(ValueError):
            TableSpec([0, 0, 4], known={1: Y, 2: Y},
                      distinct=((1, 2),))


class WorkedExampleTests(unittest.TestCase):
    """The two full tables and two pages described in the task brief."""

    def setUp(self):
        self.spec_a = TableSpec(
            [0, 1, 2], known={0: W, 1: Y, 2: T})
        self.spec_b = TableSpec(
            [0, 0, 4], known={0: W, 1: Y, 2: T, 3: X})
        self.store = PageStore()
        data1, n1 = packed('0011')
        data2, n2 = packed('0100')
        self.store.add_page('p1', data1, n1)
        self.store.add_page('p2', data2, n2)

    def test_signed_span_receipt_only_supports_first_table(self):
        verification = BatchVerification(
            self.store, [self.spec_a, self.spec_b])
        verification.add_receipt('p1', 1, W, span=(0, 1))
        survivors = verification.survivors()
        self.assertEqual(len(survivors), 1)
        self.assertEqual(survivors[0].count, (0, 1, 2))

        # table B dies on the span evidence, and the reason is recorded
        conflicts = verification.conflicts('p1')
        self.assertTrue(any(v.kind == 'span' for _, v in conflicts))
        dead = [o for o in verification.outcomes() if not o.alive]
        self.assertEqual(dead[0].count, (0, 0, 4))

    def test_value_only_receipt_keeps_both_tables(self):
        verification = BatchVerification(
            self.store, [self.spec_a, self.spec_b])
        verification.add_receipt('p1', 1, W)
        self.assertEqual(len(verification.survivors()), 2)

    def test_second_page_receipt_eliminates_second_table(self):
        verification = BatchVerification(
            self.store, [self.spec_a, self.spec_b])
        verification.add_receipt('p1', 1, W)          # bit evidence dropped
        verification.add_receipt('p2', 2, Y)
        survivors = verification.survivors()
        self.assertEqual(len(survivors), 1)
        self.assertEqual(survivors[0].count, (0, 1, 2))

        # B can only read p2 as (Y, W); the value conflict is evidenced
        conflicts = verification.conflicts('p2')
        violation = next(v for key, v in conflicts
                         if key[0] == (0, 0, 4))
        self.assertEqual(violation.kind, 'value')
        self.assertEqual((violation.expected, violation.actual), (Y, W))

    def test_surviving_table_proves_three_symbols_and_last_interval(self):
        verification = BatchVerification(self.store, [self.spec_a])
        verification.add_receipt('p2', 2, Y)
        verification.run()
        indices, spans = verification._reread((0, 1, 2), 'p1')
        symbols = verification.survivors()[0].symbols
        decoded = [symbols[i] for i in indices]
        self.assertEqual(decoded, [W, W, T])
        self.assertEqual(spans[-1], (2, 4))

        report = verification.find_symbol('p1', T)
        self.assertEqual(report.status, 'ok')
        self.assertEqual(len(report.hits), 1)
        hit = report.hits[0]
        self.assertEqual(hit.span, (2, 4))
        # interval maps back into the original page byte
        self.assertEqual(hit.byte_offset, 0)
        self.assertEqual(hit.head_skip, 2)
        self.assertEqual(hit.tail_keep, 4)
        self.assertEqual(hit.span_bytes, bytes([0b00110000]))

    def test_late_contradictory_receipt_kills_everything_on_both_pages(self):
        verification = BatchVerification(
            self.store, [self.spec_a, self.spec_b])
        verification.add_receipt('p1', 1, W)
        verification.add_receipt('p2', 2, Y)
        verification.add_receipt('p1', 2, X)          # late contradiction
        self.assertEqual(verification.survivors(), [])

        # conflicting evidence exists for each of the two pages
        pages_in_conflict = {v.page_no
                             for _, v in verification.conflicts()}
        self.assertEqual(pages_in_conflict, {'p1', 'p2'})
        report = verification.find_symbol('p1', W)
        self.assertEqual(report.status, 'no_valid_table')
        self.assertTrue(report.pending_reasons)

    def test_symbol_absent_under_surviving_tables(self):
        verification = BatchVerification(self.store, [self.spec_a])
        verification.run()
        report = verification.find_symbol('p1', X)
        self.assertEqual(report.status, 'symbol_absent')
        self.assertEqual(report.hits, [])


class CandidateSlotJointTests(unittest.TestCase):
    """Two slots only carry candidates; all pages check the same slots."""

    def setUp(self):
        self.spec = TableSpec(
            [0, 0, 4],
            known={0: W, 3: X},
            candidates={1: (Y, T), 2: (Y, T)},
            distinct=((1, 2),),
        )
        self.store = PageStore()
        d1, n1 = packed('01')             # slot 1
        d2, n2 = packed('10')             # slot 2
        self.store.add_page('p1', d1, n1)
        self.store.add_page('p2', d2, n2)

    def test_receipts_on_all_pages_jointly_pin_one_completion(self):
        verification = BatchVerification(self.store, [self.spec])
        verification.add_receipt('p1', 1, Y)   # slot 1 must be Y
        verification.add_receipt('p2', 1, T)   # slot 2 must be T
        survivors = verification.survivors()
        self.assertEqual(len(survivors), 1)
        self.assertEqual(survivors[0].symbols, (W, Y, T, X))

    def test_conflicting_pages_leave_no_table_with_evidence_each(self):
        verification = BatchVerification(self.store, [self.spec])
        verification.add_receipt('p1', 1, Y)   # forces slot 1 = Y
        verification.add_receipt('p2', 1, Y)   # forces slot 2 = Y
        self.assertEqual(verification.survivors(), [])
        self.assertEqual(
            {v.page_no for _, v in verification.conflicts()},
            {'p1', 'p2'})


class RepeatedFragmentTests(unittest.TestCase):

    def test_repeated_page_shares_fragment_and_locates_bits(self):
        store = PageStore()
        # byte-aligned fragment: under table A, W W T W W T (two T per copy)
        fragment, nbits = packed('00110011')
        fid = store.fragments.register(fragment)
        repeats = 100
        store.add_repeated_page(
            'long', [(fid, repeats)], repeats * nbits)

        # only one distinct fragment is registered
        self.assertEqual(len(store.fragments), 1)

        spec = TableSpec([0, 1, 2], known={0: W, 1: Y, 2: T})
        verification = BatchVerification(store, [spec])
        verification.run()
        report = verification.find_symbol('long', T)
        self.assertEqual(report.status, 'ok')
        self.assertEqual(len(report.hits), 2 * repeats)
        # first and last T occurrence across the repeated copies
        self.assertEqual(report.hits[0].span, (2, 4))
        self.assertEqual(report.hits[-1].span,
                         (8 * (repeats - 1) + 6, 8 * repeats))

        # fragment lookup walks the table, no expanded prefix materialised
        self.assertEqual(store.locate_fragment('long', 5), (fid, 5))
        self.assertEqual(store.locate_fragment('long', 8 * 7 + 3),
                         (fid, 3))

        # streaming scan yields the same spans without a full decode list
        page = store.get_page('long')
        streamed = list(scan_symbol_positions(
            page, (0, 1, 2), (W, Y, T), T))
        self.assertEqual(streamed, [hit.span for hit in report.hits])


class LedgerTests(unittest.TestCase):

    def test_ledger_records_verified_and_pending_pages(self):
        ledger = Ledger()
        data1, n1 = packed('0011')
        data2, n2 = packed('0100')
        ledger.add_page('b', 'p1', data1, n1)
        ledger.add_page('b', 'p2', data2, n2)
        specs = [
            TableSpec([0, 1, 2], known={0: W, 1: Y, 2: T}),
            TableSpec([0, 0, 4], known={0: W, 1: Y, 2: T, 3: X}),
        ]
        verification = ledger.verify_batch(
            'b', specs,
            [Receipt('p1', 1, W), Receipt('p2', 2, Y)])
        self.assertEqual(len(verification.survivors()), 1)

        report = ledger.record_symbol('b', 'p1', T)
        self.assertEqual(report.status, 'ok')
        record = ledger.get_record('b', 'p1')
        self.assertEqual(record.status, 'verified')
        self.assertEqual(record.matching_tables,
                         [((0, 1, 2), (W, Y, T))])

        # bit interval resolves back onto original bytes
        offset, raw, head_skip, tail_keep = ledger.source_bytes(
            'p1', (2, 4))
        self.assertEqual((offset, raw, head_skip, tail_keep),
                         (0, bytes([0b00110000]), 2, 4))

    def test_ledger_pending_reasons_when_no_table_fits(self):
        ledger = Ledger()
        data, nbits = packed('0011')
        ledger.add_page('b', 'p1', data, nbits)
        spec = TableSpec([0, 1, 2], known={0: W, 1: Y, 2: T})
        ledger.verify_batch(
            'b', [spec], [Receipt('p1', 2, X)])
        record = ledger.get_record('b', 'p1')
        self.assertEqual(record.status, 'pending')
        self.assertTrue(record.pending_reasons)
        self.assertTrue(ledger.conflicts('b', 'p1'))

    def test_undecodable_page_is_evidence_not_a_crash(self):
        store = PageStore()
        data, _ = packed('1')               # single bit, no complete code
        store.add_page('p', data, 1)
        spec = TableSpec([0, 1, 2], known={0: W, 1: Y, 2: T})
        verification = BatchVerification(store, [spec])
        verification.add_receipt('p', 1, W)
        self.assertEqual(verification.survivors(), [])
        kind = next(iter(verification.conflicts()))[1].kind
        self.assertEqual(kind, 'undecodable')


if __name__ == '__main__':
    unittest.main()
