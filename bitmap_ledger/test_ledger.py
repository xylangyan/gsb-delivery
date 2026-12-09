"""
Tests for the versioned, ticket-gated bitmap ledger.

The scenario from the task is exercised end to end:

* sparse-compressed old archives that carry their own endianness and size;
* corrections across a byte boundary reading back at the right positions;
* whole-ticket atomicity when one entry's original value does not match;
* empty windows distinguished from all-zero windows, padding excluded;
* short append segments with zeros and ones, old versions staying queryable;
* a bit returning to its initial value still tracing the newer ticket;
* narrow windows and tail corrections that never touch unrelated chunks.
"""
import os
import tempfile
import unittest

from bitarray import bitarray
from bitarray.util import deserialize, intervals

from bitmap_ledger import (
    BitmapStore, Ticket, TicketRejected, verify_store, load_ticket,
    DENSE, SPARSE,
)
from bitmap_ledger.encoding import (
    decode_chunk, encode_chunk, encode_dense, encode_sparse,
)


def correction(ticket_id, entries):
    return Ticket.from_dict({
        "ticket_id": ticket_id,
        "kind": "correction",
        "entries": [
            {"id": "e%d" % i, "position": p, "original": o, "new": n}
            for i, (p, o, n) in enumerate(entries)
        ],
    })


def append_ticket(ticket_id, segment):
    return Ticket.from_dict({"ticket_id": ticket_id, "kind": "append",
                             "segment": segment})


class LoadTrackingStore(BitmapStore):
    """Store that records which chunk hashes are actually read from disk."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.loads: list[str] = []

    def _load_chunk(self, ref):
        if ref.hash not in self._cache:  # count actual disk decodes only
            self.loads.append(ref.hash)
        return super()._load_chunk(ref)

    def reset_loads(self):
        self.loads = []
        self._cache.clear()


class EncodingTests(unittest.TestCase):

    def test_roundtrip_both_endians_and_encodings(self):
        for endian in ("little", "big"):
            for bits in ("", "0", "1", "10110011", "0001110001110" * 7):
                original = bitarray(bits, endian=endian)
                for encoding in (DENSE, SPARSE):
                    blob = encode_chunk(original, encoding)
                    decoded = decode_chunk(blob)
                    self.assertEqual(decoded.endian, endian)
                    self.assertEqual(decoded.to01(), bits)
                    self.assertEqual(len(decoded), len(bits))

    def test_padding_bits_are_zero_and_excluded(self):
        ba = bitarray("1011", endian="little")  # 4 pad bits
        blob = encode_dense(ba)
        self.assertEqual(blob[-1] & 0xF0, 0)  # little-endian high pad bits
        ba2 = bitarray("1011", endian="big")
        blob2 = encode_dense(ba2)
        self.assertEqual(blob2[-1] & 0x0F, 0)  # big-endian low pad bits
        decoded = decode_chunk(blob2)
        self.assertEqual(len(decoded), 4)      # padding never becomes length
        self.assertEqual(decoded.count(1), 3)

    def test_sparse_runs_sum_to_logical_length(self):
        ba = bitarray("0" * 1000 + "1" * 24, endian="little")
        blob = encode_sparse(ba)
        self.assertLess(len(blob), len(encode_dense(ba)))
        decoded = decode_chunk(blob)
        self.assertEqual(decoded, ba)
        self.assertEqual(list(intervals(decoded)), list(intervals(ba)))

    def test_all_zero_is_stored_but_distinct_from_absent_data(self):
        zeros = bitarray(64, endian="big")
        blob = encode_sparse(zeros)
        decoded = decode_chunk(blob)
        self.assertEqual(len(decoded), 64)  # real, queryable zero bits
        self.assertEqual(decoded.count(1), 0)
        self.assertEqual(decode_chunk(encode_chunk(bitarray())),
                         bitarray())


class StoreTestBase(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def open(self, chunk_size=16):
        return LoadTrackingStore(self.root, chunk_size=chunk_size)


class InitializationTests(StoreTestBase):

    def test_initialize_big_endian_sparse_archive(self):
        old = bitarray("000000000000111100000000000000001", endian="big")
        store = self.open()
        receipt = store.initialize(old, "T-INIT", force_sparse=True)
        self.assertEqual(store.head_version, 1)
        self.assertEqual(store.logical_length, 33)
        info = store.version_info(1)
        self.assertEqual(info["endian"], "big")
        self.assertEqual(info["logical_range"], [0, 33])
        self.assertEqual(info["rank"], 5)
        self.assertTrue(all(c["encoding"] == "sparse"
                            for c in info["chunks"]))
        self.assertEqual(receipt["ticket_id"], "T-INIT")
        self.assertTrue(os.path.exists(
            os.path.join(self.root, "receipts", "T-INIT.json")))
        self.assertEqual(store.read_window().to01(), old.to01())

    def test_reopen_persists(self):
        store = self.open()
        store.initialize(bitarray("101010", endian="little"), "T-INIT")
        again = BitmapStore(self.root, chunk_size=16)
        self.assertEqual(again.logical_length, 6)
        self.assertEqual(again.read_window().to01(), "101010")


class CorrectionTests(StoreTestBase):

    def test_correction_across_byte_boundary(self):
        # 24 logical bits, little endian; the correction flips bits on both
        # sides of the byte boundary at position 8.
        initial = bitarray("10110011" "10110011" "10110011", endian="little")
        store = self.open(chunk_size=8)
        store.initialize(initial, "T-INIT")
        ticket = correction("T-FIX", [
            (7, 1, 0),   # last bit of byte 0, was 1
            (8, 1, 0),   # first bit of byte 1, was 1
            (9, 0, 1),   # second bit of byte 1, was 0
        ])
        store.apply_correction(ticket)
        expected = bitarray("10110010" "01110011" "10110011", endian="little")
        got = store.read_window()
        self.assertEqual(got.to01(), expected.to01())
        # each individual position reads back at its own logical index
        for pos, value in enumerate(expected):
            self.assertEqual(store.bit_at(pos), int(value),
                             "position %d shifted across byte boundary" % pos)
        # materialized file reads back identically (the reported bug)
        path = os.path.join(self.root, "fixed.bitarray")
        meta = store.materialize(path)
        with open(path, "rb") as fh:
            disk = deserialize(fh.read())
        self.assertEqual(disk, expected)
        self.assertTrue(meta["readback_verified"])

    def test_ticket_is_atomic_when_one_original_is_wrong(self):
        initial = bitarray("1011001110110011", endian="little")
        store = self.open()
        store.initialize(initial, "T-INIT")
        before = store.read_window().to01()
        ticket = correction("T-BAD", [
            (2, 1, 0),   # position 2 really is 1 -> fine
            (5, 1, 1),   # position 5 is actually 0 -> mismatch
        ])
        with self.assertRaises(TicketRejected) as ctx:
            store.apply_correction(ticket)
        self.assertEqual(len(ctx.exception.mismatches), 1)
        self.assertEqual(ctx.exception.mismatches[0]["position"], 5)
        # nothing was applied: no new version, no receipt, bitmap untouched
        self.assertEqual(store.head_version, 1)
        self.assertEqual(store.read_window().to01(), before)
        self.assertFalse(os.path.exists(
            os.path.join(self.root, "receipts", "T-BAD.json")))

    def test_ticket_cannot_be_applied_twice(self):
        store = self.open()
        store.initialize(bitarray("1010", endian="little"), "T-INIT")
        ticket = correction("T-ONCE", [(1, 0, 1)])
        store.apply_correction(ticket)
        with self.assertRaises(ValueError):
            store.apply_correction(ticket)

    def test_correction_outside_logical_length_rejected(self):
        store = self.open()
        store.initialize(bitarray("1010", endian="little"), "T-INIT")
        with self.assertRaises(IndexError):
            store.apply_correction(correction("T-OUT", [(4, 0, 1)]))


class AppendAndHistoryTests(StoreTestBase):

    def test_append_mixed_segment_keeps_old_version_queryable(self):
        initial = bitarray("11110000", endian="little")
        store = self.open(chunk_size=8)
        store.initialize(initial, "T-INIT")
        store.apply_append(append_ticket("T-ADD", "0101"))
        self.assertEqual(store.logical_length, 12)
        # old version's bits and rank remain available
        self.assertEqual(store.read_window(version=1).to01(), "11110000")
        self.assertEqual(store.count_ones(version=1), 4)
        self.assertEqual(store.version_info(1)["rank"], 4)
        # new version contains the appended zeros and ones verbatim
        self.assertEqual(store.read_window().to01(), "11110000" + "0101")
        self.assertEqual(store.count_ones(), 6)
        receipt = store.read_receipt("T-ADD")
        self.assertEqual(receipt["segment"],
                         {"length": 4, "ones": 2, "zeros": 2})

    def test_append_into_partial_tail_chunk(self):
        store = self.open(chunk_size=8)
        store.initialize(bitarray("101", endian="little"), "T-INIT")
        store.apply_append(append_ticket("T-ADD", "11111"))  # 3+5 = 8
        self.assertEqual(store.read_window().to01(), "10111111")
        store.apply_append(append_ticket("T-ADD2", "00"))
        self.assertEqual(store.read_window().to01(), "1011111100")
        self.assertEqual(store.bit_at(8), 0)
        self.assertEqual(store.bit_at(3), 1)

    def test_empty_window_vs_all_zero_window(self):
        store = self.open()
        store.initialize(bitarray("00000000", endian="little"), "T-INIT")
        empty = store.read_window(3, 3)
        zeros = store.read_window(0, 8)
        self.assertEqual(len(empty), 0)
        self.assertEqual(len(zeros), 8)
        self.assertEqual(zeros.count(1), 0)
        self.assertEqual(store.count_ones(0, 8), 0)
        meta = store.materialize(os.path.join(self.root, "empty.bin"), 3, 3)
        self.assertTrue(meta["is_empty_window"])
        self.assertEqual(meta["ones"], 0)


class ProvenanceTests(StoreTestBase):

    def test_bit_returning_to_initial_value_traces_new_ticket(self):
        store = self.open(chunk_size=8)
        store.initialize(bitarray("1010", endian="little"), "T-INIT")
        store.apply_correction(correction("T-FLIP", [(1, 0, 1)]))
        self.assertEqual(store.bit_at(1), 1)
        # flip back to the initial value (0) under a brand new ticket
        store.apply_correction(correction("T-REVERT", [(1, 1, 0)]))
        self.assertEqual(store.bit_at(1), 0)
        origin = store.provenance(1)
        self.assertEqual(origin["ticket_id"], "T-REVERT")
        self.assertEqual(origin["version"], 3)
        self.assertEqual(origin["before"], 1)
        self.assertEqual(origin["new"], 0)
        # the initial version still records its own original value
        self.assertEqual(store.bit_at(1, version=1), 0)
        self.assertEqual(store.provenance.__self__.version_info(1)[
            "ticket_id"], "T-INIT")

    def test_provenance_for_appended_region(self):
        store = self.open(chunk_size=8)
        store.initialize(bitarray("1111", endian="little"), "T-INIT")
        store.apply_append(append_ticket("T-ADD", "10"))
        origin = store.provenance(5)
        self.assertEqual(origin["ticket_id"], "T-ADD")
        self.assertEqual(origin["kind"], "append")


class QueryTests(StoreTestBase):

    def test_rank_and_kth_one_match_reference(self):
        initial = bitarray("0010110011100011", endian="little")
        store = self.open(chunk_size=8)
        store.initialize(initial, "T-INIT")
        store.apply_correction(correction("T-FIX", [(0, 0, 1), (15, 1, 0)]))
        ref = bitarray(initial)
        ref[0] = 1
        ref[15] = 0
        for pos in range(len(ref) + 1):
            self.assertEqual(store.rank(pos), ref[:pos].count(1))
        ones = [i for i, v in enumerate(ref) if v]
        for k, position in enumerate(ones):
            self.assertEqual(store.kth_one(k), position)
        with self.assertRaises(IndexError):
            store.kth_one(len(ones))

    def test_version_info_reports_actual_range_and_size(self):
        store = self.open(chunk_size=8)
        store.initialize(bitarray("101100011", endian="big"), "T-INIT")
        info = store.version_info()
        self.assertEqual(info["logical_range"], [0, 9])
        self.assertEqual(info["logical_length"], 9)
        self.assertEqual(info["pad_bits"], 7)
        self.assertEqual(info["rank"], 5)
        self.assertEqual(info["endian"], "big")


class WindowedIOTests(StoreTestBase):

    def test_narrow_window_only_loads_overlapping_chunks(self):
        nbits = 100_000
        store = self.open(chunk_size=1024)
        initial = bitarray((i % 3 == 0 for i in range(nbits)),
                           endian="little")
        store.initialize(initial, "T-INIT")
        store.reset_loads()
        window = store.read_window(50_000, 50_050)
        self.assertEqual(window.to01(), initial[50_000:50_050].to01())
        # at most the two chunks touching a 50-bit window are decoded,
        # regardless of the 100k-bit logical length
        self.assertLessEqual(len(set(store.loads)), 2)

    def test_tail_correction_does_not_read_early_chunks(self):
        store = self.open(chunk_size=1024)
        initial = bitarray(20_000, endian="little")
        initial[-1] = 0
        store.initialize(initial, "T-INIT")
        store.reset_loads()
        store.apply_correction(correction("T-TAIL", [(19_999, 0, 1)]))
        self.assertEqual(store.bit_at(19_999), 1)
        self.assertEqual(len(set(store.loads)), 1)  # only the tail chunk

    def test_rank_uses_metadata_for_covered_chunks(self):
        store = self.open(chunk_size=1024)
        store.initialize(bitarray("1" * 10_000, endian="little"), "T-INIT")
        store.reset_loads()
        # 9 fully covered chunks (9 * 1024 bits); partial chunks excluded
        total = store.count_ones(0, 9216)
        self.assertEqual(total, 9216)
        self.assertEqual(store.loads, [])  # nothing decoded from disk


class ReceiptAndAuditTests(StoreTestBase):

    def test_receipt_chain_and_full_audit(self):
        store = self.open(chunk_size=8)
        store.initialize(bitarray("10101010", endian="little"), "T-INIT")
        store.apply_correction(correction("T-FIX", [(2, 1, 0)]))
        store.apply_append(append_ticket("T-ADD", "111"))
        hashes = [c["commit_hash"] for c in store.versions()]
        self.assertEqual(len(set(hashes)), 3)
        commits = list(store.versions())
        self.assertIsNone(commits[0]["prev_commit"])
        self.assertEqual(commits[1]["prev_commit"], commits[0]["commit_hash"])
        self.assertEqual(commits[2]["prev_commit"], commits[1]["commit_hash"])
        report = verify_store(store)
        self.assertTrue(report["ok"], report)
        for ticket_id in ("T-INIT", "T-FIX", "T-ADD"):
            receipt = store.read_receipt(ticket_id)
            self.assertEqual(receipt["commit_hash"],
                             store.version_info(receipt["version"])[
                                 "commit_hash"])

    def test_load_ticket_from_dict(self):
        ticket = load_ticket({"ticket_id": "X", "kind": "append",
                              "segment": "01"})
        self.assertEqual(ticket.segment, "01")
        with self.assertRaises(ValueError):
            load_ticket({"ticket_id": "X", "kind": "append", "segment": "2"})


if __name__ == "__main__":
    unittest.main()
