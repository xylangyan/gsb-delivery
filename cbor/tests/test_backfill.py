# -*- coding: utf-8 -*-

import unittest

from cbor.cbor import loads
from cbor.backfill import (
    Append,
    BackfillError,
    Catalog,
    Reservation,
    ReservationOccurrence,
    SignedRange,
    backfill,
)


def sample_catalog():
    # [ [0]*22, R=3 zero bytes, S=24 zero bytes, 7 ]
    return (b"\x84"
            + b"\x96" + b"\x00" * 22
            + b"\x43" + b"\x00" * 3
            + b"\x58\x18" + b"\x00" * 24
            + b"\x07")


def second_catalog():
    # [ S=24 zero bytes, 8 ]
    return b"\x82" + b"\x58\x18" + b"\x00" * 24 + b"\x08"


def sample_reservations(*occurrences):
    return [
        Reservation("R", 1, [ReservationOccurrence("f1", 24, 4)]),
        Reservation("S", 1, list(occurrences)),
    ]


class TestBackfill(unittest.TestCase):
    def test_single_append_trims_r_only(self):
        result = backfill(
            [Catalog("f1", sample_catalog())],
            appends=[Append("f1", [0], value=1)],
            ranges=[SignedRange("f1", 54, 1, 7)],
            reservations=sample_reservations(
                ReservationOccurrence("f1", 28, 26)))
        self.assertTrue(result.published)
        self.assertEqual([(t.reservation_id, t.amount)
                          for t in result.trims], [("R", 1), ("S", 0)])
        new = result.files["f1"]
        self.assertEqual(new[54:55], b"\x07")
        self.assertEqual(loads(new)[0], [0] * 22 + [1])
        self.assertEqual(loads(new)[1], b"\x00\x00")
        self.assertEqual(loads(new)[3], 7)

    def test_double_append_trims_r_and_s(self):
        result = backfill(
            [Catalog("f1", sample_catalog())],
            appends=[Append("f1", [0], values=[1, 2])],
            ranges=[SignedRange("f1", 54, 1, 7)],
            reservations=sample_reservations(
                ReservationOccurrence("f1", 28, 26)))
        self.assertTrue(result.published)
        self.assertEqual([(t.reservation_id, t.amount)
                          for t in result.trims], [("R", 1), ("S", 1)])
        new = result.files["f1"]
        self.assertEqual(new[54:55], b"\x07")
        self.assertEqual(loads(new)[0], [0] * 22 + [1, 2])
        self.assertEqual(loads(new)[3], 7)

    def test_conflicting_shared_reservation_is_rejected(self):
        result = backfill(
            [Catalog("f1", sample_catalog()),
             Catalog("f2", second_catalog())],
            appends=[Append("f1", [0], values=[1, 2])],
            ranges=[SignedRange("f1", 54, 1, 7),
                    SignedRange("f2", 27, 1, 8)],
            reservations=sample_reservations(
                ReservationOccurrence("f1", 28, 26),
                ReservationOccurrence("f2", 1, 26)))
        self.assertFalse(result.published)
        self.assertEqual(result.reservation_ids, ["S"])
        self.assertEqual(result.files, {})
        refs = [(r.file_id, r.offset, r.length) for r in result.references]
        self.assertIn(("f1", 54, 1), refs)
        self.assertIn(("f2", 27, 1), refs)

    def test_signed_bytes_are_never_reencoded(self):
        data = sample_catalog()
        result = backfill(
            [Catalog("f1", data)],
            appends=[Append("f1", [0], value=1)],
            ranges=[SignedRange("f1", 54, 1, 7)],
            reservations=sample_reservations(
                ReservationOccurrence("f1", 28, 26)))
        self.assertTrue(result.published)
        self.assertEqual(result.files["f1"][54:55], data[54:55])

    def test_trim_must_come_from_zero_tail(self):
        data = b"\x84\x96" + b"\x00" * 22 + b"\x43\x01\x02\x03" + \
               b"\x58\x18" + b"\x00" * 24 + b"\x07"
        result = backfill(
            [Catalog("f1", data)],
            appends=[Append("f1", [0], value=1)],
            ranges=[SignedRange("f1", 54, 1, 7)],
            reservations=[Reservation(
                "R", 1, [ReservationOccurrence("f1", 24, 4)])])
        self.assertFalse(result.published)
        self.assertEqual(result.reservation_ids, ["R"])

    def test_indefinite_array_is_rejected(self):
        with self.assertRaises(BackfillError):
            backfill([Catalog("f1", b"\x9f\x01\xff")])

    def test_append_inside_signed_range_is_rejected(self):
        result = backfill(
            [Catalog("f1", sample_catalog())],
            appends=[Append("f1", [0], value=1)],
            ranges=[SignedRange("f1", 0, 55)])
        self.assertFalse(result.published)
        self.assertEqual(
            [(r.file_id, r.offset, r.length) for r in result.references],
            [("f1", 0, 55)])

    def test_header_growth_is_charged_to_the_signed_reference(self):
        # Appending three values grows the inner array header 0x96 -> 0x98 18.
        data = (b"\x85" + b"\x96" + b"\x00" * 22
                + b"\x43" + b"\x00" * 3
                + b"\x58\x18" + b"\x00" * 24
                + b"\x07"
                + b"\x96" + b"\x00" * 22)
        result = backfill(
            [Catalog("f1", data)],
            appends=[Append("f1", [0], values=[1, 2, 3])],
            ranges=[SignedRange("f1", 54, 1, 7)])
        # Header growth adds one byte of shift that no reservation can absorb.
        self.assertFalse(result.published)
        self.assertEqual(result.reservation_ids, [])

    def test_signed_inner_header_is_not_rewritten(self):
        # Sign the inner array header itself; appending must then be denied.
        data = b"\x82\x96" + b"\x00" * 22 + b"\x01"
        result = backfill(
            [Catalog("f1", data)],
            appends=[Append("f1", [0], value=1)],
            ranges=[SignedRange("f1", 1, 1)])
        self.assertFalse(result.published)
        self.assertEqual(
            [(r.file_id, r.offset, r.length) for r in result.references],
            [("f1", 1, 1)])

    def test_identical_trim_required_across_copies(self):
        # One file has a single S copy; trimming it is not needed, so zero.
        result = backfill(
            [Catalog("f1", sample_catalog())],
            appends=[Append("f1", [0], value=1)],
            ranges=[SignedRange("f1", 54, 1, 7)],
            reservations=sample_reservations(
                ReservationOccurrence("f1", 28, 26)))
        self.assertTrue(result.published)
        s = [t.amount for t in result.trims if t.reservation_id == "S"][0]
        self.assertEqual(s, 0)


if __name__ == "__main__":
    unittest.main()


class TestBackfillInvariants(unittest.TestCase):
    def test_all_new_values_decode_and_ranges_read_old_bytes(self):
        data = sample_catalog()
        result = backfill(
            [Catalog("f1", data)],
            appends=[Append("f1", [0], values=[1, 2])],
            ranges=[SignedRange("f1", 54, 1, 7)],
            reservations=sample_reservations(
                ReservationOccurrence("f1", 28, 26)))
        self.assertTrue(result.published)
        new = result.files["f1"]
        decoded = loads(new)
        self.assertEqual(decoded[0][:22], [0] * 22)
        self.assertEqual(decoded[0][-2:], [1, 2])
        self.assertEqual(decoded[3], 7)
        self.assertEqual(new[54:55], data[54:55])

    def test_shared_trim_is_one_value_across_files(self):
        # S appears once in each file. f1 needs S=1 to keep 7 in place; f2
        # signs the value before S, so the same S=1 is applied there too.
        f2 = b"\x82\x08" + b"\x58\x18" + b"\x00" * 24
        result = backfill(
            [Catalog("f1", sample_catalog()),
             Catalog("f2", f2)],
            appends=[Append("f1", [0], values=[1, 2])],
            ranges=[SignedRange("f1", 54, 1, 7),
                    SignedRange("f2", 1, 1, 8)],
            reservations=[
                Reservation("R", 1, [ReservationOccurrence("f1", 24, 4)]),
                Reservation("S", 1,
                            [ReservationOccurrence("f1", 28, 26),
                             ReservationOccurrence("f2", 2, 26)]),
            ])
        self.assertTrue(result.published)
        self.assertEqual([(t.reservation_id, t.amount)
                          for t in result.trims], [("R", 1), ("S", 1)])
        self.assertEqual(loads(result.files["f2"]), [8, b"\x00" * 23])
        self.assertEqual(result.files["f2"][1:2], b"\x08")


class TestBackfillCli(unittest.TestCase):
    def test_round_trip_job(self):
        import json
        import os
        import tempfile
        from cbor.backfill_cli import main

        data = sample_catalog()
        job = {
            "catalogs": [{"file_id": "f1", "data": data.hex()}],
            "appends": [{"file_id": "f1", "path": [0], "values": [1, 2]}],
            "signed_ranges": [{"file_id": "f1", "offset": 54, "length": 1}],
            "reservations": [
                {"reservation_id": "R", "max_trim": 1,
                 "occurrences": [{"file_id": "f1", "offset": 24, "length": 4}]},
                {"reservation_id": "S", "max_trim": 1,
                 "occurrences": [{"file_id": "f1", "offset": 28,
                                  "length": 26}]},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            job_path = os.path.join(tmp, "job.json")
            with open(job_path, "w") as fp:
                json.dump(job, fp)
            out_dir = os.path.join(tmp, "out")
            os.mkdir(out_dir)
            self.assertEqual(main([job_path, "--output-dir", out_dir]), 0)
            with open(os.path.join(out_dir, "f1.cbor"), "rb") as fp:
                published = fp.read()
            self.assertEqual(published[54:55], b"\x07")
            self.assertEqual(loads(published)[0][-2:], [1, 2])
            self.assertEqual(loads(published)[3], 7)

    def test_cli_rejects_with_nonzero_status(self):
        import json
        import os
        import tempfile
        from cbor.backfill_cli import main

        job = {
            "catalogs": [{"file_id": "f1",
                          "data": sample_catalog().hex()}],
            "appends": [{"file_id": "f1", "path": [0], "value": 1}],
            "signed_ranges": [{"file_id": "f1", "offset": 54, "length": 1}],
            "reservations": [
                {"reservation_id": "R", "max_trim": 0,
                 "occurrences": [{"file_id": "f1", "offset": 24, "length": 4}]},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            job_path = os.path.join(tmp, "job.json")
            with open(job_path, "w") as fp:
                json.dump(job, fp)
            self.assertEqual(main([job_path]), 1)


class TestBackfillRejectionDetails(unittest.TestCase):
    def test_rejected_batch_keeps_original_values_and_reports_scope(self):
        result = backfill(
            [Catalog("f1", sample_catalog()),
             Catalog("f2", second_catalog())],
            appends=[Append("f1", [0], values=[1, 2])],
            ranges=[SignedRange("f1", 54, 1, 7),
                    SignedRange("f2", 27, 1, 8)],
            reservations=sample_reservations(
                ReservationOccurrence("f1", 28, 26),
                ReservationOccurrence("f2", 1, 26)))
        self.assertFalse(result.published)
        self.assertEqual(result.files, {})
        self.assertEqual(result.reason,
                         "no shared trim assignment satisfies all references")
        self.assertEqual(result.reservation_ids, ["S"])
        self.assertEqual(
            sorted((r.file_id, r.offset, r.length) for r in result.references),
            [("f1", 54, 1), ("f2", 27, 1)])

    def test_trim_beyond_approved_budget_is_rejected(self):
        result = backfill(
            [Catalog("f1", sample_catalog())],
            appends=[Append("f1", [0], values=[1, 2])],
            ranges=[SignedRange("f1", 54, 1, 7)],
            reservations=[
                Reservation("R", 0, [ReservationOccurrence("f1", 24, 4)]),
                Reservation("S", 0, [ReservationOccurrence("f1", 28, 26)]),
            ])
        self.assertFalse(result.published)
        self.assertEqual(result.reason,
                         "signed reference cannot stay in place")

    def test_two_values_need_two_space_sources(self):
        result = backfill(
            [Catalog("f1", sample_catalog())],
            appends=[Append("f1", [0], values=[1, 2])],
            ranges=[SignedRange("f1", 54, 1, 7)],
            reservations=[
                Reservation("R", 1, [ReservationOccurrence("f1", 24, 4)]),
                Reservation("S", 0, [ReservationOccurrence("f1", 28, 26)]),
            ])
        self.assertFalse(result.published)

    def test_duplicate_reservation_number_is_input_error(self):
        from cbor.backfill import Reservation
        with self.assertRaises(BackfillError):
            backfill(
                [Catalog("f1", sample_catalog())],
                reservations=[
                    Reservation("R", 1, []),
                    Reservation("R", 1, []),
                ])

    def test_reservation_twice_in_one_file_is_input_error(self):
        with self.assertRaises(BackfillError):
            backfill(
                [Catalog("f1", sample_catalog())],
                reservations=[Reservation("R", 1, [
                    ReservationOccurrence("f1", 24, 4),
                    ReservationOccurrence("f1", 28, 26),
                ])])
