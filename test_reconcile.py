# -*- coding: utf-8 -*-
"""
Tests for the precision-preserving warehouse reconciliation engine.

Run with the project virtualenv::

    .venv/bin/python -m unittest test_reconcile -v

or directly::

    .venv/bin/python test_reconcile.py

The canonical Jia/Yi narrative, the conflicting delivery ticket, the leap-February
month-end/cross-month window and the ambiguous overlapping-sign case are all
covered through the shipped EDN example files (which also exercise the raw
``#inst`` source-position loader).
"""
from __future__ import absolute_import, print_function

import datetime as dt
import json
import os
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import edn_format
from edn_format.reconcile import (
    Admission,
    Case,
    DateSpan,
    DayDomain,
    InvalidPreciseDate,
    Receipt,
    ScopeFilter,
    Sign,
    SourceLocation,
    WorkOrder,
    item_possible_segments,
    parse_precise_date,
    reconcile_case,
    report_to_jsonable,
    verify_witness,
    work_order_bounds,
)
from edn_format.edn_source import (
    extract_inst_literals,
    load_case_dir,
    load_case_text,
)

EXAMPLES = os.path.join(HERE, "examples")


def ord_(year, month, day):
    return dt.date(year, month, day).toordinal()


def day_span(start, end):
    return DayDomain.of_span(DateSpan(ord_(*start), ord_(*end)))


def make_receipt(receipt_id, source_id, raw, kind="original", venue="V1",
                 location=None):
    precise = parse_precise_date(raw)
    return Receipt(
        receipt_id=receipt_id, source_id=source_id, raw_date=raw,
        precise=precise,
        location=location or SourceLocation("batch.edn", 1, 1, 0),
        venue=venue, kind=kind, source_file="batch.edn")


def make_sign(sign_id, window, source_ids=None, quantity=1, venues=None):
    return Sign(
        sign_id=sign_id, window=day_span(*window),
        scope=ScopeFilter(
            source_ids=frozenset(source_ids) if source_ids else None,
            venues=frozenset(venues) if venues else None),
        quantity=quantity)


def load_example(name):
    return load_case_dir(os.path.join(EXAMPLES, name))


class DatePrecisionTests(unittest.TestCase):

    def test_three_legal_forms_keep_precision_ranges(self):
        self.assertEqual(parse_precise_date("2024").precision.value, "year")
        self.assertEqual(parse_precise_date("2024").end_date, dt.date(2024, 12, 31))
        month = parse_precise_date("2024-01")
        self.assertEqual(month.precision.value, "month")
        self.assertEqual(month.start_date, dt.date(2024, 1, 1))
        self.assertEqual(month.end_date, dt.date(2024, 1, 31))
        day = parse_precise_date("2024-01-02")
        self.assertEqual(day.precision.value, "day")
        self.assertEqual(day.start_date, dt.date(2024, 1, 2))

    def test_leap_year_month_ends(self):
        self.assertEqual(parse_precise_date("2024-02").end_date, dt.date(2024, 2, 29))
        self.assertEqual(parse_precise_date("2023-02").end_date, dt.date(2023, 2, 28))
        self.assertEqual(parse_precise_date("2000-02").end_date, dt.date(2000, 2, 29))
        self.assertEqual(parse_precise_date("1900-02").end_date, dt.date(1900, 2, 28))
        parse_precise_date("2024-02-29")  # leap day is legal

    def test_illegal_forms_rejected(self):
        bad = [
            "2023-02-29",   # common year leap day
            "1900-02-29",   # century not divisible by 400
            "2024-13-01",   # month out of range
            "2024-00-01",
            "2024-01-00",   # day zero
            "2024-01-32",
            "24-01-01",     # not four digits
            "2024-2-1",     # components not two digits
            "20240101",     # no separators
            "2024/01/01",
            "0000",         # no Gregorian year zero
            "2024-01-01T00:00:00Z",  # full inst not one of the three forms
            "nope",
        ]
        for raw in bad:
            with self.assertRaises(InvalidPreciseDate, msg=raw):
                parse_precise_date(raw)

    def test_span_intersection_and_merge(self):
        jan = DateSpan(ord_(2024, 1, 1), ord_(2024, 1, 31))
        window = DateSpan(ord_(2024, 1, 1), ord_(2024, 1, 2))
        hit = jan.intersection(window)
        self.assertEqual((hit.start_ord, hit.end_ord),
                         (ord_(2024, 1, 1), ord_(2024, 1, 2)))
        domain = DayDomain.of_spans([
            DateSpan(ord_(2024, 2, 28), ord_(2024, 2, 28)),
            DateSpan(ord_(2024, 2, 29), ord_(2024, 3, 1)),
        ])
        self.assertEqual(len(domain.spans), 1)  # adjacent spans merge
        self.assertEqual(domain.spans[0].end_date, dt.date(2024, 3, 1))


class EdnSourceTests(unittest.TestCase):

    def test_extract_inst_positions_and_raw(self):
        text = '{:date #inst "2024-01"}'
        literals = extract_inst_literals(text, "x.edn")
        self.assertEqual(len(literals), 1)
        lit = literals[0]
        self.assertEqual(lit.raw, "2024-01")
        self.assertEqual(lit.line, 1)
        self.assertEqual(lit.column, text.index("#inst") + 1)
        self.assertIsNotNone(lit.precise)
        self.assertIsNone(lit.error)

    def test_invalid_inst_recorded_not_fatal(self):
        case = load_case_text(
            '{:name "bad" :receipts [{:receipt-id "R1" :source-id "X" '
            ':date #inst "2023-02-29"}]}', "bad.edn")
        self.assertEqual(case.receipts, [])
        self.assertTrue(any(issue.code == "bad-inst" for issue in case.issues))
        self.assertIn("2023-02-29", case.issues[0].raw)

    def test_legacy_loads_still_fills_first_day(self):
        # The old reading path is unchanged and is explicitly NOT the evidence.
        self.assertEqual(edn_format.loads('#inst "2024"'), dt.date(2024, 1, 1))
        self.assertEqual(edn_format.loads('#inst "2024-01"'), dt.date(2024, 1, 1))
        self.assertEqual(edn_format.loads('#inst "2024-01-01"'), dt.date(2024, 1, 1))

    def test_example_files_have_positions_and_raw_strings(self):
        case = load_example("jia_yi_ok")
        by_id = {r.receipt_id: r for r in case.receipts}
        self.assertEqual(by_id["R-JIA-Y"].raw_date, "2024")
        self.assertEqual(by_id["R-JIA-M"].raw_date, "2024-01")
        self.assertEqual(by_id["R-YI-D"].raw_date, "2024-01-01")
        for receipt in case.receipts:
            self.assertIsNotNone(receipt.location)
            self.assertTrue(receipt.location.ref().endswith(
                "%d:%d" % (receipt.location.line, receipt.location.column)))
            self.assertIn("case.edn", receipt.location.file)


class JiaYiCanonicalTests(unittest.TestCase):
    """The exact worked example from the task statement."""

    def setUp(self):
        self.case = load_example("jia_yi_ok")
        self.report = reconcile_case(self.case)

    def test_three_rows_two_items_duplicate_counted_once(self):
        self.assertEqual(len(self.case.receipts), 3)
        self.assertEqual(self.report.item_count, 2)
        self.assertEqual(self.report.receipt_count, 3)
        self.assertEqual(self.report.duplicate_original_count, 1)
        sources = {item.source_id for item in self.report.items}
        self.assertEqual(sources, {"JIA", "YI"})

    def test_legacy_three_rows_all_read_jan_first_but_engine_does_not(self):
        legacy_dates = [
            edn_format.loads('#inst "2024"'),
            edn_format.loads('#inst "2024-01"'),
            edn_format.loads('#inst "2024-01-01"'),
        ]
        self.assertEqual(legacy_dates, [dt.date(2024, 1, 1)] * 3)
        jia = next(i for i in self.report.items if i.source_id == "JIA")
        yi = next(i for i in self.report.items if i.source_id == "YI")
        self.assertEqual(jia.state, "confirmed-day")
        self.assertEqual(jia.confirmed_day, "2024-01-02")
        self.assertEqual(yi.confirmed_day, "2024-01-01")

    def test_january_total_is_two_and_supplement_not_extra(self):
        wo = next(q for q in self.report.queries if q.query_id == "WO-JAN")
        self.assertEqual((wo.min_count, wo.max_count), (2, 2))
        self.assertTrue(wo.exact)
        # The two daily signs each recompute to one under the unique witness.
        self.assertTrue(self.report.feasible)
        witness = self.report.witnesses[0]
        self.assertEqual(witness.assignments["JIA"].day, "2024-01-02")
        self.assertEqual(witness.assignments["YI"].day, "2024-01-01")
        self.assertEqual(witness.sign_counts, {"S-D1": 1, "S-D2": 1})
        self.assertTrue(witness.all_satisfied)

    def test_witness_reads_back_raw_entries_and_recomputes_signs(self):
        for witness in self.report.witnesses:
            checks, problems = verify_witness(self.case, witness)
            self.assertEqual(problems, [])
            self.assertTrue(all(check.satisfied for check in checks))
            jia_assignment = witness.assignments["JIA"]
            raw = {entry["raw_date"] for entry in jia_assignment.supporting_receipts}
            self.assertEqual(raw, {"2024", "2024-01"})
            for entry in jia_assignment.supporting_receipts:
                self.assertIsNotNone(entry["location"])

    def test_json_report_serializable(self):
        payload = report_to_jsonable(self.report)
        text = json.dumps(payload, ensure_ascii=False)
        decoded = json.loads(text)
        self.assertTrue(decoded["feasible"])
        self.assertEqual(decoded["item_count"], 2)


class ConflictTicketTests(unittest.TestCase):

    def setUp(self):
        self.case = load_example("jia_yi_conflict")
        self.report = reconcile_case(self.case)

    def test_ticket_makes_case_infeasible(self):
        self.assertFalse(self.report.feasible)
        self.assertIsNotNone(self.report.conflict)

    def test_conflict_names_impossible_dates_and_signs(self):
        conflict = self.report.conflict
        explanation = conflict.explanation_zh
        self.assertIn("JIA", explanation)
        self.assertIn("YI", explanation)
        self.assertIn('#inst "2024-01-01"', explanation)
        core_refs = {(member.kind, member.ref_id) for member in conflict.core}
        self.assertIn(("receipt", "R-JIA-TICKET"), core_refs)
        self.assertIn(("receipt", "R-YI-D"), core_refs)
        core_sign_ids = {ref for kind, ref in core_refs if kind == "sign"}
        self.assertTrue({"S-D1", "S-D2"} & core_sign_ids)
        violation_signs = {v.sign_id: v for v in conflict.bound_violations}
        self.assertIn("S-D1", violation_signs)
        self.assertIn("S-D2", violation_signs)
        violation = violation_signs["S-D1"]
        self.assertEqual(violation.expected, 1)
        self.assertEqual(violation.must_count, 2)
        self.assertEqual(violation.can_count, 2)
        violation_d2 = violation_signs["S-D2"]
        self.assertEqual(violation_d2.must_count, 0)
        self.assertEqual(violation_d2.can_count, 0)

    def test_cli_run_conflict_returns_exit_code_one(self):
        import contextlib
        import io
        import warehouse_reconcile
        with contextlib.redirect_stdout(io.StringIO()):
            code = warehouse_reconcile.main(
                ["run", os.path.join(EXAMPLES, "jia_yi_conflict"), "--json"])
        self.assertEqual(code, 1)


class LeapFebruaryTests(unittest.TestCase):

    def setUp(self):
        self.case = load_example("leap_feb")
        self.report = reconcile_case(self.case)

    def test_leap_month_end_and_cross_month_window(self):
        self.assertTrue(self.report.feasible)
        bing = next(i for i in self.report.items if i.source_id == "BING")
        ding = next(i for i in self.report.items if i.source_id == "DING")
        self.assertEqual(bing.confirmed_day, "2024-02-28")
        self.assertEqual(ding.confirmed_day, "2024-02-29")
        by_id = {q.query_id: q for q in self.report.queries}
        self.assertEqual((by_id["WO-FEB-LEAP"].min_count,
                          by_id["WO-FEB-LEAP"].max_count), (2, 2))
        self.assertEqual((by_id["WO-MAR-1"].min_count,
                          by_id["WO-MAR-1"].max_count), (0, 0))
        self.assertEqual((by_id["WO-CROSS"].min_count,
                          by_id["WO-CROSS"].max_count), (2, 2))
        witness = self.report.witnesses[0]
        self.assertEqual(witness.sign_counts["S-F29"], 1)
        self.assertEqual(witness.sign_counts["S-CROSS"], 2)
        checks, problems = verify_witness(self.case, witness)
        self.assertEqual(problems, [])
        self.assertTrue(all(c.satisfied for c in checks))


class AmbiguousWitnessTests(unittest.TestCase):

    def setUp(self):
        self.case = load_example("ambiguous")
        self.report = reconcile_case(self.case)

    def test_two_distinct_witnesses_for_pending_item(self):
        self.assertTrue(self.report.feasible)
        self.assertEqual(len(self.report.witnesses), 2)
        days = [w.assignments["JIA"].day for w in self.report.witnesses]
        self.assertEqual(sorted(days), ["2024-01-02", "2024-01-03"])
        jia = next(i for i in self.report.items if i.source_id == "JIA")
        self.assertEqual(jia.state, "pending")
        self.assertEqual(jia.possible_segments, [["2024-01-02", "2024-01-03"]])
        yi = next(i for i in self.report.items if i.source_id == "YI")
        self.assertEqual(yi.confirmed_day, "2024-01-01")
        for witness in self.report.witnesses:
            checks, problems = verify_witness(self.case, witness)
            self.assertEqual(problems, [])
            self.assertTrue(all(c.satisfied for c in checks))

    def test_work_order_min_max_bounds(self):
        by_id = {q.query_id: q for q in self.report.queries}
        d2 = by_id["WO-D2"]
        self.assertEqual((d2.min_count, d2.max_count), (0, 1))
        self.assertTrue(d2.exact)
        self.assertEqual(by_id["WO-23"].min_count, 1)
        self.assertEqual(by_id["WO-23"].max_count, 1)
        self.assertEqual(by_id["WO-ALL"].min_count, 2)
        self.assertEqual(by_id["WO-ALL"].max_count, 2)

    def test_same_item_uses_one_global_date_per_witness(self):
        # Each witness is one complete arrangement; no item is assigned two days.
        for witness in self.report.witnesses:
            for source_id, assignment in witness.assignments.items():
                parsed = dt.date.fromisoformat(assignment.day)
                self.assertIsInstance(parsed, dt.date)
                self.assertEqual(len(assignment.supporting_receipts),
                                 sum(1 for r in self.case.receipts
                                     if r.source_id == source_id))


class DirectApiTests(unittest.TestCase):

    def _two_day_case(self, with_ticket=False):
        receipts = [
            make_receipt("R-JIA-Y", "JIA", "2024"),
            make_receipt("R-JIA-M", "JIA", "2024-01", kind="supplement"),
            make_receipt("R-YI-D", "YI", "2024-01-01"),
        ]
        if with_ticket:
            receipts.append(make_receipt("R-JIA-T", "JIA", "2024-01-01",
                                         kind="delivery-ticket"))
        admission = Admission(
            windows=day_span((2024, 1, 1), (2024, 1, 2)),
            venues=frozenset({"V1"}),
            source_ids=frozenset({"JIA", "YI"}))
        signs = [
            make_sign("S1", ((2024, 1, 1), (2024, 1, 1)), ["JIA", "YI"], 1),
            make_sign("S2", ((2024, 1, 2), (2024, 1, 2)), ["JIA", "YI"], 1),
        ]
        return Case(name="direct", receipts=receipts, signs=signs,
                    admission=admission)

    def test_item_possible_segments_query(self):
        case = self._two_day_case()
        segments = item_possible_segments(case, "JIA")
        self.assertEqual([s.iso_pair() for s in segments],
                         [["2024-01-02", "2024-01-02"]])
        segments_yi = item_possible_segments(case, "YI")
        self.assertEqual([s.iso_pair() for s in segments_yi],
                         [["2024-01-01", "2024-01-01"]])
        self.assertEqual(item_possible_segments(case, "NOPE"), [])

    def test_work_order_bounds_api(self):
        case = self._two_day_case()
        wo = WorkOrder("WO", day_span((2024, 1, 1), (2024, 1, 2)),
                       ScopeFilter(source_ids=frozenset({"JIA", "YI"})))
        self.assertEqual(work_order_bounds(case, wo), (2, 2, True))

    def test_conflict_api_returns_none_bounds(self):
        case = self._two_day_case(with_ticket=True)
        wo = WorkOrder("WO", day_span((2024, 1, 1), (2024, 1, 2)),
                       ScopeFilter(source_ids=frozenset({"JIA", "YI"})))
        self.assertIsNone(work_order_bounds(case, wo))
        report = reconcile_case(case)
        self.assertFalse(report.feasible)
        self.assertTrue(report.conflict.core)

    def test_year_only_evidence_is_whole_year_not_first_day(self):
        # No admission window/sign constraints: a year-only slip leaves the
        # whole year as the admissible range, never just 2024-01-01.
        case = Case(name="year-only",
                    receipts=[make_receipt("R1", "A", "2024")])
        segments = item_possible_segments(case, "A")
        self.assertEqual(len(segments), 1)
        self.assertEqual(segments[0].start_date, dt.date(2024, 1, 1))
        self.assertEqual(segments[0].end_date, dt.date(2024, 12, 31))

    def test_coarse_precision_two_witnesses_bracket_the_range(self):
        # A single year-only item with no signs still gets two complete
        # arrangements at the segment's first and last day, both valid against
        # the raw precision range (the start day is a witness choice, not a
        # first-day default).
        case = Case(name="coarse", receipts=[make_receipt("R1", "A", "2024")])
        report = reconcile_case(case)
        self.assertTrue(report.feasible)
        self.assertEqual(len(report.witnesses), 2)
        days = sorted(witness.assignments["A"].day for witness in report.witnesses)
        self.assertEqual(days, ["2024-01-01", "2024-12-31"])
        pending = [entry for entry in report.pending if entry["source_id"] == "A"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["possible_day_count"], 366)
        for witness in report.witnesses:
            checks, problems = verify_witness(case, witness)
            self.assertEqual(problems, [])
            self.assertTrue(all(check.satisfied for check in checks))

    def test_disjoint_admission_windows_yield_multiple_segments(self):
        admission = Admission(windows=DayDomain.of_spans([
            DateSpan(ord_(2024, 1, 1), ord_(2024, 1, 1)),
            DateSpan(ord_(2024, 1, 3), ord_(2024, 1, 3)),
        ]))
        case = Case(name="disjoint",
                    receipts=[make_receipt("R1", "A", "2024")],
                    admission=admission)
        segments = item_possible_segments(case, "A")
        self.assertEqual(
            [span.iso_pair() for span in segments],
            [["2024-01-01", "2024-01-01"], ["2024-01-03", "2024-01-03"]])
        report = reconcile_case(case)
        self.assertEqual(
            sorted(w.assignments["A"].day for w in report.witnesses),
            ["2024-01-01", "2024-01-03"])

    def test_venue_filter_and_cross_month_window(self):
        receipts = [
            make_receipt("R1", "A", "2024-02", venue="WAREHOUSE-B"),
            make_receipt("R2", "B", "2024-02-29", venue="WAREHOUSE-B"),
        ]
        admission = Admission(windows=day_span((2024, 2, 28), (2024, 3, 2)),
                              venues=frozenset({"WAREHOUSE-B"}))
        signs = [make_sign("SV", ((2024, 2, 28), (2024, 3, 2)),
                           venues=["WAREHOUSE-B"], quantity=2)]
        case = Case(name="venue", receipts=receipts, signs=signs,
                    admission=admission)
        report = reconcile_case(case)
        self.assertTrue(report.feasible)
        self.assertEqual(report.witnesses[0].sign_counts["SV"], 2)


class SeparateSectionFilesTests(unittest.TestCase):

    def test_load_directory_with_four_files(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "receipts.edn"), "w", encoding="utf-8") as fh:
                fh.write('[{:receipt-id "R1" :source-id "A" :date #inst "2024-05"}]')
            with open(os.path.join(tmp, "policy.edn"), "w", encoding="utf-8") as fh:
                fh.write('{:windows [[#inst "2024-05-01" #inst "2024-05-31"]]'
                         ' :source-ids #{"A"}}')
            with open(os.path.join(tmp, "signs.edn"), "w", encoding="utf-8") as fh:
                fh.write('[{:sign-id "S1" :window [#inst "2024-05-10" '
                         '#inst "2024-05-10"] :filter {:sources ["A"]} :quantity 1}]')
            case = load_case_dir(tmp)
            self.assertEqual(len(case.receipts), 1)
            self.assertEqual(case.receipts[0].raw_date, "2024-05")
            self.assertIsNotNone(case.admission)
            self.assertEqual(len(case.signs), 1)
            report = reconcile_case(case)
            self.assertTrue(report.feasible)
            self.assertEqual(report.items[0].confirmed_day, "2024-05-10")


class ScalePerformanceTests(unittest.TestCase):
    """Repeated ranges + combination filters: compressed segments, not item-day rows."""

    def test_large_repeated_range_case_is_fast_and_consistent(self):
        n_items = 450  # divisible by 3
        decads = [
            DateSpan(ord_(2024, 3, 1), ord_(2024, 3, 10)),
            DateSpan(ord_(2024, 3, 11), ord_(2024, 3, 20)),
            DateSpan(ord_(2024, 3, 21), ord_(2024, 3, 31)),
        ]
        month = DayDomain((DateSpan(ord_(2024, 3, 1), ord_(2024, 3, 31)),))
        admission = Admission(
            windows=DayDomain(decads), venues=frozenset({"V"}),
            source_ids=frozenset("I%04d" % i for i in range(n_items)))
        receipts = [
            Receipt("R%04d" % i, "I%04d" % i, "2024-03",
                    parse_precise_date("2024-03"), None, "V", "original")
            for i in range(n_items)
        ]
        signs = [
            Sign("S%d" % k, DayDomain((span,)),
                 ScopeFilter(venues=frozenset({"V"})), n_items // 3)
            for k, span in enumerate(decads)
        ]
        for group in range(6):
            ids = frozenset("I%04d" % i for i in range(group * 70, (group + 1) * 70))
            signs.append(Sign("G%d" % group, month,
                              ScopeFilter(source_ids=ids), len(ids)))
        work_order = WorkOrder(
            "WO-DECAD0", DayDomain((decads[0],)),
            ScopeFilter(venues=frozenset({"V"})))
        case = Case(name="scale", receipts=receipts, signs=signs,
                     work_orders=[work_order], admission=admission)

        started = time.time()
        report = reconcile_case(case)
        elapsed = time.time() - started
        self.assertLess(elapsed, 30.0, "scale reconcile took %.1fs" % elapsed)
        self.assertTrue(report.feasible)
        self.assertEqual(len(report.witnesses), 2)
        for witness in report.witnesses:
            checks, problems = verify_witness(case, witness)
            self.assertEqual(problems, [])
            self.assertTrue(all(c.satisfied for c in checks))
        query = report.queries[0]
        self.assertEqual((query.min_count, query.max_count),
                         (n_items // 3, n_items // 3))
        self.assertTrue(query.exact)
        # The compressed timeline has only a handful of atomic segments.
        from edn_format.reconcile import compile_model
        model = compile_model(case)
        self.assertLessEqual(len(model.segments), 6)


class CliDemoTests(unittest.TestCase):

    def test_demo_json_subcommand(self):
        import contextlib
        import io
        import warehouse_reconcile
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = warehouse_reconcile.main(
                ["demo", "--json", "--scenario", "jia_yi_ok"])
        self.assertEqual(code, 0)
        payload = json.loads(buffer.getvalue())
        self.assertIn("jia_yi_ok", payload)
        self.assertTrue(payload["jia_yi_ok"]["feasible"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
