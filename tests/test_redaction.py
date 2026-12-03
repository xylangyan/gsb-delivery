#!/usr/bin/env python

import io
import os
from struct import pack

from fitparse import (
    FitFile, License, Receipt, RedactionEngine, RedactionPlanner,
    SummaryRequest,
)
from fitparse.records import Crc

import unittest


def testfile(filename):
    return os.path.join(os.path.dirname(os.path.realpath(__file__)),
                        'files', filename)


# Base type identifiers used while hand-building definitions.
ENUM = 0x00
UINT8 = 0x02
UINT16 = 0x84
UINT32 = 0x86

SESSION_MESG_NUM = 18
SPORT_FIELD = 5


def definition_message(local_mesg_num, global_mesg_num, field_defs,
                       endian='<'):
    message = pack('B', 0x40 | local_mesg_num)
    message += pack('xB', 1 if endian == '>' else 0)
    message += pack(endian + 'HB', global_mesg_num, len(field_defs))
    for def_num, size, base_type in field_defs:
        message += pack('3B', def_num, size, base_type)
    return message


def data_message(local_mesg_num, values, fmts, endian='<'):
    message = pack('B', local_mesg_num)
    for value, fmt in zip(values, fmts):
        message += pack(endian + fmt, value)
    return message


def wrap_fit(payload):
    header = pack('<2BHI4s', 12, 16, 152, len(payload), b'.FIT')
    return header + payload + pack('<H', Crc.calculate(header + payload))


def build_source_file():
    # file_id reuses local message 0, then local 0 is redefined for session A.
    file_id_def = definition_message(0, 0, [
        (1, 2, UINT16),  # manufacturer
        (0, 1, ENUM),    # type
    ])
    file_id_data = data_message(0, [1, 4], ['H', 'B'])

    session_fields = [
        (2, 4, UINT32),  # timestamp
        (5, 1, ENUM),    # sport
        (10, 4, UINT32),  # total_cycles / total_strides
        (18, 1, UINT8),  # avg_cadence / avg_running_cadence
    ]
    session_a_def = definition_message(0, SESSION_MESG_NUM, session_fields)
    # sport=1 (running), field 10 holds 120, field 18 holds 80.
    session_a_data = data_message(
        0, [1000000000, 1, 120, 80], ['I', 'B', 'I', 'B'])

    # Local 0 gets redefined again; session B is encoded big endian.
    session_b_def = definition_message(
        0, SESSION_MESG_NUM, session_fields, endian='>')
    session_b_data = data_message(
        0, [1000000100, 1, 120, 80], ['I', 'B', 'I', 'B'], endian='>')

    return wrap_fit(
        file_id_def + file_id_data
        + session_a_def + session_a_data
        + session_b_def + session_b_data
    )


class RedactionTestCase(unittest.TestCase):

    def setUp(self):
        self.source = build_source_file()
        self.engine = RedactionEngine(io.BytesIO(self.source))
        self.planner = RedactionPlanner(self.engine)
        # Data message ordinal 0 is file_id, the sessions follow.
        self.session_a = 1
        self.session_b = 2

        # One license group: codes are registered as 1, 2, 11. Summary B's
        # hard receipt independently excludes 2, which the conflict report
        # must make visible rather than hiding it in a second license object.
        self.license = License(
            label='group-license', mesg_num=SESSION_MESG_NUM,
            field_def_num=SPORT_FIELD, allowed_codes=(1, 2, 11))

        self.receipt_jia = Receipt(
            label='jia-batch-total-strides',
            mode=Receipt.VALUES_KEY, key='total_strides', value=120)
        self.receipt_yi_batch = Receipt(
            label='yi-batch-avg-cadence',
            mode=Receipt.VALUES_KEY, key='avg_cadence', value=80)
        self.receipt_yi_units = Receipt(
            label='yi-get-avg-cadence-units',
            mode=Receipt.NAME, key='avg_cadence', units='rpm')
        self.receipt_b_running = Receipt(
            label='b-hard-running-column',
            mode=Receipt.VALUES_KEY, key='avg_running_cadence', value=80)

        self.request_a = SummaryRequest(
            label='summary-a', record_index=self.session_a,
            license=self.license,
            receipts=(self.receipt_jia, self.receipt_yi_batch,
                      self.receipt_yi_units))
        self.request_b = SummaryRequest(
            label='summary-b', record_index=self.session_b,
            license=self.license,
            receipts=(self.receipt_b_running,))

    def test_framing_pairs_records_and_handles_redefinition_endian(self):
        records = self.engine.records
        self.assertEqual([record.mesg_num for record in records],
                         [0, SESSION_MESG_NUM, SESSION_MESG_NUM])
        self.assertEqual(records[self.session_a].endian, '<')
        self.assertEqual(records[self.session_b].endian, '>')

        # Field 10 and 18 keep their payload positions in both definitions.
        for record in records[1:]:
            offset_10, size_10 = record.field_offset(10)
            offset_18, size_18 = record.field_offset(18)
            self.assertEqual((size_10, size_18), (4, 1))
            # Field 18 directly follows the four-byte field 10.
            self.assertEqual(offset_18, offset_10 + 4)

    def test_source_evidence_distinguishes_subfield_from_parent_alias(self):
        evidence = {item.name: item for item in
                    self.engine.evidence(self.session_a)}

        # The effective column is the running subfield, not the parent field.
        running = evidence['avg_running_cadence']
        self.assertEqual(running.parent_name, 'avg_cadence')
        self.assertEqual(running.field_type, 'subfield')
        self.assertEqual(running.units, 'strides/min')
        self.assertEqual(running.value, 80)
        self.assertEqual(running.raw_value, 80)
        self.assertEqual(running.def_num, 18)
        self.assertIsNotNone(running.field_offset)

        strides = evidence['total_strides']
        self.assertEqual(strides.parent_name, 'total_cycles')
        self.assertEqual(strides.units, 'strides')
        self.assertEqual(strides.value, 120)
        self.assertEqual(strides.raw_value, 120)

        # get() reaches the same FieldData through the parent alias, but the
        # batch column name stays the subfield name.
        message = self.engine.message(self.session_a)
        via_parent = message.get('avg_cadence')
        self.assertEqual(via_parent.name, 'avg_running_cadence')
        self.assertEqual(via_parent.units, 'strides/min')
        self.assertNotIn('avg_cadence', message.get_values())
        self.assertEqual(message.get_values()['avg_running_cadence'], 80)

        # The original field number resolves to the activated subfield too.
        self.assertIs(message.get(18), via_parent)

    def test_code_one_only_passes_jia_and_code_two_only_passes_yi(self):
        def passes(record_index, code, receipt):
            return self.engine.evaluate_receipt(
                record_index, code, receipt).passed

        # Code 1: total_strides batch column exists, avg_cadence does not.
        self.assertTrue(passes(self.session_a, 1, self.receipt_jia))
        self.assertFalse(passes(self.session_a, 1, self.receipt_yi_batch))
        self.assertFalse(passes(self.session_a, 1, self.receipt_yi_units))

        # Code 2: real batch column flips to avg_cadence with rpm units.
        self.assertFalse(passes(self.session_a, 2, self.receipt_jia))
        self.assertTrue(passes(self.session_a, 2, self.receipt_yi_batch))
        self.assertTrue(passes(self.session_a, 2, self.receipt_yi_units))

        # Code 11 (walking): both ports can be served on one summary.
        self.assertTrue(passes(self.session_a, 11, self.receipt_jia))
        self.assertTrue(passes(self.session_a, 11, self.receipt_yi_batch))
        self.assertTrue(passes(self.session_a, 11, self.receipt_yi_units))

    def test_separate_summaries_each_have_a_minimal_plan(self):
        plans = self.planner.plan_separate([self.request_a, self.request_b])

        plan_a, plan_b = plans
        self.assertTrue(plan_a.feasible)
        self.assertEqual(plan_a.assignments, {self.session_a: 11})
        self.assertEqual(plan_a.changed_count, 1)
        result_a = plan_a.summary_results[0]
        self.assertEqual(result_a.original_code, 1)
        self.assertEqual(result_a.approved_code, 11)
        self.assertTrue(result_a.changed)
        self.assertTrue(all(item.passed for item in result_a.receipt_results))

        self.assertTrue(plan_b.feasible)
        self.assertEqual(plan_b.assignments, {self.session_b: 1})
        self.assertEqual(plan_b.changed_count, 0)
        result_b = plan_b.summary_results[0]
        self.assertEqual(result_b.original_code, 1)
        self.assertEqual(result_b.approved_code, 1)
        self.assertFalse(result_b.changed)

    def test_shared_group_code_is_infeasible_and_reports_exclusion(self):
        plan = self.planner.plan_group([self.request_a, self.request_b])
        self.assertFalse(plan.feasible)
        self.assertEqual(plan.assignments, {})

        conflict = plan.conflict
        self.assertEqual(len(conflict), 2)
        by_label = {item['label']: item for item in conflict}

        a_detail = by_label['summary-a']
        receipt_codes = {
            item['receipt']['label']: item['satisfying_codes']
            for item in a_detail['receipts']
        }
        self.assertEqual(
            receipt_codes['jia-batch-total-strides'], (1, 11))
        self.assertEqual(
            receipt_codes['yi-batch-avg-cadence'], (2, 11))
        self.assertEqual(
            receipt_codes['yi-get-avg-cadence-units'], (2, 11))

        b_detail = by_label['summary-b']
        self.assertEqual(
            b_detail['receipts'][0]['satisfying_codes'], (1,))

        # No single code appears in every receipt's satisfying set.
        all_sets = [
            set(item['satisfying_codes'])
            for detail in conflict for item in detail['receipts']
        ]
        self.assertEqual(set.intersection(*all_sets), set())

    def test_rendered_file_validates_through_original_entry_point(self):
        plan_a = self.planner.plan_summary(self.request_a)
        rendered = self.engine.render(plan_a.assignments)

        # Default constructor keeps CRC verification enabled.
        reopened = FitFile(io.BytesIO(rendered))
        reopened.parse()
        message = reopened.messages[self.session_a]
        self.assertEqual(message.get_value('sport'), 'walking')
        self.assertEqual(message.get('sport').raw_value, 11)
        self.assertEqual(message.get_values()['total_strides'], 120)
        self.assertEqual(message.get_values()['avg_cadence'], 80)
        self.assertEqual(message.get('avg_cadence').units, 'rpm')

        # Payload numbers are untouched and never unit-converted.
        self.assertEqual(message.get_raw_value('total_strides'), 120)
        self.assertEqual(message.get_raw_value('avg_cadence'), 80)

    def test_only_sport_bytes_and_crc_change(self):
        plan = self.planner.plan_separate([self.request_a, self.request_b])
        assignments = {}
        for item in plan:
            assignments.update(item.assignments)
        rendered = self.engine.render(assignments)
        self.assertEqual(len(rendered), len(self.source))

        sport_offsets = {
            item.field_offset
            for subplan in plan for item in subplan.summary_results
        }
        crc_bytes = {
            byte_offset
            for span in self.engine.spans
            for byte_offset in (span.crc_offset, span.crc_offset + 1)
        }
        ignored = sport_offsets | crc_bytes
        differences = {
            index for index, (old, new)
            in enumerate(zip(self.source, rendered)) if old != new
        }
        self.assertTrue(differences)
        self.assertTrue(differences <= ignored)

        # Summary A's sport byte becomes walking (11); summary B keeps code 1.
        record_a = self.engine.records[self.session_a]
        sport_a = record_a.payload_offset + record_a.field_offset(SPORT_FIELD)[0]
        record_b = self.engine.records[self.session_b]
        sport_b = record_b.payload_offset + record_b.field_offset(SPORT_FIELD)[0]
        self.assertEqual(rendered[sport_a], 11)
        self.assertEqual(rendered[sport_b], 1)

    def test_render_without_assignments_is_byte_identical(self):
        self.assertEqual(self.engine.render({}), self.source)
        self.assertEqual(self.engine.source_bytes, self.source)

    def test_variants_are_memoized_without_copying_each_candidate(self):
        first = self.engine.variant(self.session_a, 11)
        second = self.engine.variant(self.session_a, 11)
        self.assertIs(first, second)
        # Trying codes never mutates the retained source message bytes.
        self.engine.variant(self.session_a, 2)
        self.engine.variant(self.session_a, 11)
        self.assertEqual(self.engine.source_bytes, self.source)

    def test_name_only_and_absence_receipts_need_no_value_check(self):
        name_only = Receipt(
            label='name-only', mode=Receipt.NAME, key='total_strides',
            name='total_strides')
        self.assertTrue(self.engine.evaluate_receipt(
            self.session_a, 1, name_only).passed)

        absence = Receipt(
            label='avg-cadence-must-be-absent',
            mode=Receipt.VALUES_KEY, key='avg_cadence',
            require_present=False)
        self.assertTrue(self.engine.evaluate_receipt(
            self.session_a, 1, absence).passed)
        self.assertFalse(self.engine.evaluate_receipt(
            self.session_a, 2, absence).passed)

    def test_field_number_port_reads_original_position(self):
        by_number = Receipt(
            label='field-10-by-number', mode=Receipt.FIELD_NUMBER, key=10,
            value=120, name='total_strides')
        self.assertTrue(self.engine.evaluate_receipt(
            self.session_a, 1, by_number).passed)
        result = self.engine.evaluate_receipt(
            self.session_a, 2, by_number)
        self.assertFalse(result.passed)

    def test_values_receipt_carries_column_position_and_units(self):
        result = self.engine.evaluate_receipt(
            self.session_a, 11, self.receipt_jia)
        self.assertTrue(result.passed)
        column = result.observed['column']
        record = self.engine.records[self.session_a]
        offset_10, size_10 = record.field_offset(10)
        self.assertEqual(column['name'], 'total_strides')
        self.assertEqual(column['def_num'], 10)
        self.assertEqual(column['units'], 'strides')
        self.assertEqual(column['field_offset'], offset_10)
        self.assertEqual(column['field_size'], size_10)
        self.assertEqual(column['header_offset'], record.header_offset)

        # An absent column reports no column evidence, only absence.
        absent = self.engine.evaluate_receipt(
            self.session_a, 2, self.receipt_jia)
        self.assertFalse(absent.passed)
        self.assertNotIn('column', absent.observed)

    def test_ties_break_toward_earlier_licensed_code(self):
        # This receipt passes for codes 2 and 11 but not the original 1, so
        # both candidates cost exactly one change; 2 wins by license order.
        request = SummaryRequest(
            label='tie', record_index=self.session_a,
            license=self.license,
            receipts=(Receipt(
                label='avg-cadence-column', mode=Receipt.VALUES_KEY,
                key='avg_cadence', require_present=True),))
        plan = self.planner.plan_summary(request)
        self.assertTrue(plan.feasible)
        self.assertEqual(plan.assignments[self.session_a], 2)
        self.assertEqual(plan.changed_count, 1)

    def test_chained_file_patches_the_right_span_crc(self):
        chained = self.source + self.source
        engine = RedactionEngine(io.BytesIO(chained))
        self.assertEqual(len(engine.spans), 2)

        plan = RedactionPlanner(engine).plan_summary(SummaryRequest(
            label='second-span-session', record_index=self.session_b + 3,
            license=self.license,
            receipts=(self.receipt_b_running,)))
        self.assertTrue(plan.feasible)
        rendered = engine.render(plan.assignments)

        # First span stays byte identical, second span revalidates on reopen.
        first_span = engine.spans[0]
        self.assertEqual(
            rendered[first_span.start:first_span.end],
            chained[first_span.start:first_span.end])
        FitFile(io.BytesIO(rendered)).parse()

    def test_real_activity_file_redaction(self):
        with open(testfile('garmin-fenix-5-run.fit'), 'rb') as handle:
            source = handle.read()
        engine = RedactionEngine(io.BytesIO(source))

        session_index = next(
            index for index, record in enumerate(engine.records)
            if record.mesg_num == SESSION_MESG_NUM)
        self.assertEqual(
            engine.original_field_raw_value(session_index, SPORT_FIELD), 1)

        request = SummaryRequest(
            label='real-session', record_index=session_index,
            license=self.license,
            receipts=(
                Receipt(label='strides', mode=Receipt.VALUES_KEY,
                        key='total_strides', value=78),
                Receipt(label='cadence', mode=Receipt.VALUES_KEY,
                        key='avg_cadence', value=83),
            ))
        plan = RedactionPlanner(engine).plan_summary(request)
        self.assertTrue(plan.feasible)
        self.assertEqual(plan.assignments[session_index], 11)

        rendered = engine.render(plan.assignments)
        differences = [
            index for index, (old, new)
            in enumerate(zip(source, rendered)) if old != new
        ]
        # One sport byte plus the two CRC bytes, nothing else.
        self.assertEqual(len(differences), 3)
        self.assertEqual(len(rendered), len(source))

        reopened = FitFile(io.BytesIO(rendered))
        reopened.parse()
        message = reopened.messages[session_index]
        self.assertEqual(message.get_value('sport'), 'walking')
        self.assertEqual(message.get_values()['total_strides'], 78)
        self.assertEqual(message.get_values()['avg_cadence'], 83)
        self.assertEqual(message.get('avg_cadence').units, 'rpm')

    def test_developer_fields_and_compressed_headers_frame_cleanly(self):
        # This file carries developer field definitions; the run file below
        # uses compressed timestamp headers. Both must frame without payload
        # copies and survive an identity render.
        with open(testfile('developer-types-sample.fit'), 'rb') as handle:
            dev_source = handle.read()
        dev_engine = RedactionEngine(io.BytesIO(dev_source))
        self.assertTrue(any(
            definition.dev_field_defs
            for definition in dev_engine._definitions))
        self.assertEqual(dev_engine.render({}), dev_source)

        with open(testfile('compressed-speed-distance.fit'), 'rb') as handle:
            run_source = handle.read()
        run_engine = RedactionEngine(io.BytesIO(run_source))
        self.assertTrue(any(
            run_source[record.header_offset] & 0x80
            for record in run_engine.records))
        self.assertEqual(run_engine.render({}), run_source)

        # Patching a session inside a compressed-timestamp stream still moves
        # exactly the sport byte and recomputes the CRC.
        session_index = next(
            index for index, record in enumerate(run_engine.records)
            if record.mesg_num == SESSION_MESG_NUM)
        original = run_engine.original_field_raw_value(
            session_index, SPORT_FIELD)
        target = 11 if original != 11 else 2
        rendered = run_engine.render({session_index: target})
        differences = [
            index for index, (old, new)
            in enumerate(zip(run_source, rendered)) if old != new
        ]
        self.assertEqual(len(differences), 3)
        FitFile(io.BytesIO(rendered)).parse()


if __name__ == '__main__':
    unittest.main()
