import unittest

import singer
from singer import corrections


KEY_PROPERTIES = ["id"]
SCHEMA_V1 = {
    "type": "object",
    "properties": {
        "id": {"type": "integer"},
        "name": {"type": ["string", "null"]},
        "phone": {"type": ["string", "null"]},
    },
}
SCHEMA_V2 = {
    "type": "object",
    "properties": {
        "id": {"type": "integer"},
        "name": {"type": ["string", "null"]},
    },
}


class TestCorrectionLifecycle(unittest.TestCase):
    """Same record number across an initial row, a partial patch and a clear."""

    def setUp(self):
        self.ingestor = singer.CorrectionIngestor(
            "customers", SCHEMA_V1, KEY_PROPERTIES, previous_schema=SCHEMA_V1)

    def test_full_then_partial_keeps_absent_value(self):
        self.ingestor.handle(singer.FULL_RECORD,
                             {"id": 1, "name": "Ada", "phone": "010-1"})
        plan = self.ingestor.handle(singer.PARTIAL,
                                    {"id": 1, "name": "Ada Lovelace"})

        self.assertEqual(plan["scope"], singer.PARTIAL)
        self.assertEqual(plan["preserved"], ["phone"])
        self.assertEqual(
            self.ingestor.current_row({"id": 1}),
            {"id": 1, "name": "Ada Lovelace", "phone": "010-1"})

    def test_explicit_null_is_clearing_evidence(self):
        self.ingestor.handle(singer.FULL_RECORD,
                             {"id": 1, "name": "Ada", "phone": "010-1"})
        self.ingestor.handle(singer.PARTIAL, {"id": 1, "name": "Ada Lovelace"})
        plan = self.ingestor.handle(singer.FULL_RECORD,
                                    {"id": 1, "name": "Ada Lovelace", "phone": None})

        self.assertEqual(plan["explicit_nulls"], ["phone"])
        self.assertIsNone(self.ingestor.current_row({"id": 1})["phone"])
        events = self.ingestor.clearing_events({"id": 1})
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event"], "explicit_null")
        self.assertEqual(events[0]["field"], "phone")

    def test_retired_column_leaves_live_row_but_history_stays_queryable(self):
        self.ingestor.handle(singer.FULL_RECORD,
                             {"id": 1, "name": "Ada", "phone": "010-1"})
        self.ingestor.handle(singer.PARTIAL, {"id": 1, "name": "Ada Lovelace"})
        self.ingestor.handle(singer.FULL_RECORD,
                             {"id": 1, "name": "Ada Lovelace", "phone": None})

        self.ingestor.apply_schema(SCHEMA_V2, previous_schema=SCHEMA_V1)

        self.assertEqual(self.ingestor.retired, {"phone"})
        self.assertEqual(self.ingestor.live_fields, ["id", "name"])
        self.assertEqual(self.ingestor.current_row({"id": 1}),
                         {"id": 1, "name": "Ada Lovelace"})

        archive = self.ingestor.message_archive({"id": 1})
        self.assertEqual(len(archive), 3)
        self.assertEqual(archive[0]["record"]["phone"], "010-1")
        self.assertIsNone(archive[2]["record"]["phone"])
        self.assertEqual(
            self.ingestor.clearing_events({"id": 1})[0]["field"], "phone")

    def test_partial_after_retirement_does_not_revive_column(self):
        self.ingestor.handle(singer.FULL_RECORD,
                             {"id": 1, "name": "Ada", "phone": "010-1"})
        self.ingestor.apply_schema(SCHEMA_V2, previous_schema=SCHEMA_V1)
        self.ingestor.handle(singer.PARTIAL, {"id": 1, "name": "Renamed"})

        self.assertNotIn("phone", self.ingestor.current_row({"id": 1}))


class TestMergeSemantics(unittest.TestCase):
    def test_absent_key_keeps_stored_value(self):
        merged = corrections.merge_partial(
            {"id": 1, "name": "Ada", "phone": "010-1"},
            {"id": 1, "name": "Ada Lovelace"})
        self.assertEqual(merged["phone"], "010-1")

    def test_present_null_overwrites_stored_value(self):
        merged = corrections.merge_partial(
            {"id": 1, "name": "Ada", "phone": "010-1"},
            {"id": 1, "phone": None})
        self.assertIsNone(merged["phone"])

    def test_full_record_missing_live_field_conflicts(self):
        with self.assertRaises(singer.CorrectionConflict) as caught:
            singer.interpret_correction(
                {"id": 1, "name": "Ada"},
                singer.FULL_RECORD,
                SCHEMA_V1,
                KEY_PROPERTIES,
                stream="customers")
        self.assertEqual(caught.exception.conflicts, ["phone"])
        self.assertEqual(caught.exception.key, {"id": 1})

    def test_partial_carrying_unknown_field_conflicts(self):
        with self.assertRaises(singer.CorrectionConflict) as caught:
            singer.interpret_correction(
                {"id": 1, "ghost": "x"},
                singer.PARTIAL,
                SCHEMA_V2,
                KEY_PROPERTIES,
                stream="customers")
        self.assertEqual(caught.exception.conflicts, ["ghost"])

    def test_partial_with_only_known_fields_is_accepted(self):
        plan = singer.interpret_correction(
            {"id": 1, "name": "Ada"},
            singer.PARTIAL,
            SCHEMA_V1,
            KEY_PROPERTIES,
            stream="customers")
        self.assertEqual(plan["preserved"], ["phone"])


class TestBatchQuarantine(unittest.TestCase):
    def _batch(self, bad_position):
        good_partial = (singer.PARTIAL, {"id": 2, "name": "Grace"})
        bad_full = (singer.FULL_RECORD, {"id": 1, "name": "Ada"})
        good_full = (singer.FULL_RECORD,
                     {"id": 3, "name": "Lin", "phone": "010-3"})
        messages = [good_partial, good_full]
        messages.insert(bad_position, bad_full)
        return messages

    def test_bad_record_quarantined_others_still_produced(self):
        for position in (0, 1, 2):
            with self.subTest(position=position):
                plans, quarantined = singer.interpret_batch(
                    self._batch(position),
                    SCHEMA_V1,
                    KEY_PROPERTIES,
                    stream="customers")
                self.assertEqual(len(plans), 2)
                self.assertEqual(len(quarantined), 1)
                self.assertEqual(quarantined[0].key, {"id": 1})
                produced_keys = {plan["key"]["id"] for plan in plans}
                self.assertEqual(produced_keys, {2, 3})

    def test_ingestor_quarantine_leaves_stored_row_untouched(self):
        ingestor = singer.CorrectionIngestor("customers", SCHEMA_V1, KEY_PROPERTIES)
        ingestor.handle(singer.FULL_RECORD,
                        {"id": 1, "name": "Ada", "phone": "010-1"})
        plan = ingestor.handle(singer.FULL_RECORD, {"id": 1, "name": "Ada 2"})

        self.assertIsNone(plan)
        self.assertEqual(len(ingestor.quarantine), 1)
        self.assertEqual(ingestor.current_row({"id": 1})["phone"], "010-1")

    def test_dict_shaped_messages_supported(self):
        plans, quarantined = singer.interpret_batch(
            [{"scope": singer.PARTIAL, "record": {"id": 2, "name": "Grace"}}],
            SCHEMA_V1,
            KEY_PROPERTIES,
            stream="customers")
        self.assertEqual(len(plans), 1)
        self.assertEqual(quarantined, [])


class TestFieldTableHelpers(unittest.TestCase):
    def test_schema_fields(self):
        self.assertEqual(corrections.schema_fields(SCHEMA_V1),
                         {"id", "name", "phone"})
        self.assertEqual(corrections.schema_fields(None), set())

    def test_retired_fields(self):
        self.assertEqual(
            corrections.retired_fields(SCHEMA_V1, SCHEMA_V2), {"phone"})

    def test_missing_key_property_raises(self):
        with self.assertRaises(singer.CorrectionError):
            singer.interpret_correction(
                {"name": "Ada"}, singer.PARTIAL, SCHEMA_V1, KEY_PROPERTIES)


if __name__ == "__main__":
    unittest.main()
