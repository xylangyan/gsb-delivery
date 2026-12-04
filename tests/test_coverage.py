import math
import os
import unittest
from xml.etree import ElementTree as ET

# Add relative pygcode to path
from testutils import add_pygcode_to_path
add_pygcode_to_path()

# Units under test
from pygcode.coverage import (
    ArcPath,
    CoverageError,
    CoverageEvent,
    CoverageReader,
    CoverageReport,
    Interval,
    LinePath,
    Window,
    intersect_intervals,
    merge_intervals,
    write_svg,
)


_this_path = os.path.dirname(os.path.abspath(__file__))
_examples_dir = os.path.join(_this_path, '..', 'examples', 'coverage')

PI = math.pi
PI_2 = math.pi / 2.0
TOL = 1e-9

RIGHT = Window('right', 0, -1, 1, 1)
UPPER = Window('upper', -1, 0, 1, 1)
QUAD = Window('quad', 0, 0, 1, 1)


def assert_near(testcase, actual, expected, tol=TOL):
    testcase.assertLess(abs(actual - expected), tol,
                        "%.15g != %.15g" % (actual, expected))


class ReaderTests(unittest.TestCase):
    def test_g3_geometry_absolute_endpoint_relative_center(self):
        move = CoverageReader(start=(1, 0)).read_text("G3 X0 Y1 I-1 J0")[0]
        self.assertEqual(move.gcode_word, 'G3')
        self.assertEqual(move.start, (1.0, 0.0))
        self.assertEqual(move.end, (0.0, 1.0))
        self.assertEqual(move.center, (0.0, 0.0))
        assert_near(self, move.length, PI_2)
        self.assertEqual(move.direction, 1)
        self.assertTrue(move.geometry.is_ccw)

    def test_g2_clockwise_three_quarter_arc(self):
        move = CoverageReader(start=(1, 0)).read_text("G2 X0 Y1 I-1 J0")[0]
        self.assertEqual(move.gcode_word, 'G2')
        self.assertEqual(move.center, (0.0, 0.0))
        assert_near(self, move.length, 3 * PI_2)
        self.assertEqual(move.direction, -1)

    def test_incremental_endpoint_absolute_center_is_same_arc(self):
        move = CoverageReader(start=(1, 0)).read_text(
            "G91 G3 X-1 Y1 G90.1 I0 J0")[0]
        self.assertEqual(move.start, (1.0, 0.0))
        self.assertEqual(move.end, (0.0, 1.0))
        self.assertEqual(move.center, (0.0, 0.0))
        assert_near(self, move.length, PI_2)
        self.assertIn('Incremental', move.distance_mode)
        self.assertIn('Absolute', move.arc_distance_mode)

    def test_modes_on_separate_lines(self):
        move = CoverageReader(start=(1, 0)).read_text(
            "G91\nG90.1\nG3 X-1 Y1 I0 J0")[0]
        self.assertEqual(move.end, (0.0, 1.0))
        self.assertEqual(move.center, (0.0, 0.0))
        assert_near(self, move.length, PI_2)

    def test_incremental_omitted_axis_has_zero_delta(self):
        move = CoverageReader(start=(2, 3)).read_text("G91 G1 X1")[0]
        self.assertEqual(move.end, (3.0, 3.0))
        assert_near(self, move.length, 1.0)
        # CCW semicircle (1,0) -> (-1,0) about (0,0); Y word omitted
        arc = CoverageReader(start=(1, 0)).read_text(
            "G91 G3 X-2 I-1 J0")[0]
        self.assertEqual(arc.end, (-1.0, 0.0))
        self.assertEqual(arc.center, (0.0, 0.0))
        assert_near(self, arc.length, PI)

    def test_endpoints_agree_with_pygcode_machine(self):
        # The coverage reader's end positions must match the library's own
        # virtual-machine interpretation of the same records.
        from pygcode import Machine, Line
        program = [
            "G0 X2 Y0",
            "G1 X2 Y2",
            "G91 G3 X-2 Y0 I-1 J0",
            "G90 G1 X0 Y2",
        ]
        moves = CoverageReader(start=(0, 0)).read_text('\n'.join(program))
        machine = Machine()
        for (text, move) in zip(program, moves):
            machine.process_block(Line(text).block)
            assert_near(self, machine.pos.X, move.end[0], tol=1e-12)
            assert_near(self, machine.pos.Y, move.end[1], tol=1e-12)

    def test_linear_and_rapid_moves_and_modal_continuation(self):
        moves = CoverageReader(start=(0, 0)).read_text(
            "G0 X3 Y0\nG1 X3 Y4\nY0\n")
        self.assertEqual([m.gcode_word for m in moves], ['G0', 'G1', 'G1'])
        assert_near(self, moves[0].length, 3.0)
        assert_near(self, moves[1].length, 4.0)
        assert_near(self, moves[2].length, 4.0)
        self.assertEqual(moves[2].start, (3.0, 4.0))
        self.assertEqual(moves[2].end, (3.0, 0.0))
        for move in moves:
            self.assertIsInstance(move.geometry, LinePath)
            self.assertIsNone(move.center)

    def test_line_numbers_and_raw_text_kept(self):
        moves = CoverageReader().read_text(
            "(a comment)\n\nG0 X1 Y0\nG1 X1 Y1 ; trailing\n")
        self.assertEqual([m.line_no for m in moves], [3, 4])
        self.assertIn('G0', moves[0].raw_text)
        self.assertIn('G1', moves[1].raw_text)

    def test_example_files(self):
        for filename in (
            'g3_arc.gcode',
            'g2_arc.gcode',
            'g3_relative_end_absolute_center.gcode',
        ):
            moves = CoverageReader(start=(1, 0)).read_file(
                os.path.join(_examples_dir, filename))
            self.assertEqual(len(moves), 1, filename)
            self.assertEqual(moves[0].end, (0.0, 1.0), filename)

    def test_unsupported_motions_rejected(self):
        with self.assertRaises(CoverageError):
            CoverageReader(start=(1, 0)).read_text("G2 X0 Y1 I-1 J0 R1")
        with self.assertRaises(CoverageError):
            CoverageReader(start=(1, 0)).read_text("G3 X1 Y0 I0 J0")
        with self.assertRaises(CoverageError):
            CoverageReader(start=(1, 0)).read_text("G3 X0 Y1 I-2 J0")
        with self.assertRaises(CoverageError):
            CoverageReader().read_text("G18\nG2 X1 Y0 I1 J0")
        with self.assertRaises(CoverageError):
            CoverageReader().read_text("G1 X1 Z1")


class G3CoverageTests(unittest.TestCase):
    def setUp(self):
        moves = CoverageReader(start=(1, 0)).read_text("G3 X0 Y1 I-1 J0")
        self.report = CoverageReport(moves, [RIGHT, UPPER, QUAD])

    def test_window_accounts(self):
        assert_near(self, self.report.window_length('right'), PI_2)
        assert_near(self, self.report.window_length('upper'), PI_2)
        assert_near(self, self.report.window_length('quad'), PI_2)
        self.assertEqual(self.report.window_contacts('right'), 0)
        assert_near(self, self.report.total_length, PI_2)

    def test_overlap_and_union(self):
        assert_near(self, self.report.overlap('right', 'upper')[0], PI_2)
        assert_near(self, self.report.union_length('right', 'upper'), PI_2)
        assert_near(
            self, self.report.union_length('right', 'upper', 'quad'), PI_2)

    def test_events_follow_forward_direction(self):
        events = self.report.events(0, 'right')
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].kind, CoverageEvent.ENTER)
        assert_near(self, events[0].s, 0.0)
        self.assertEqual(events[0].point, (1.0, 0.0))


class G2CoverageTests(unittest.TestCase):
    def setUp(self):
        moves = CoverageReader(start=(1, 0)).read_text("G2 X0 Y1 I-1 J0")
        self.report = CoverageReport(moves, [RIGHT, UPPER, QUAD])

    def test_window_accounts(self):
        assert_near(self, self.report.total_length, 3 * PI_2)
        assert_near(self, self.report.window_length('right'), PI_2)
        assert_near(self, self.report.window_length('upper'), PI_2)
        self.assertEqual(self.report.window_contacts('right'), 1)
        self.assertEqual(self.report.window_contacts('upper'), 1)

    def test_overlap_is_isolated_contact(self):
        length, contacts = self.report.overlap('right', 'upper')
        assert_near(self, length, 0.0)
        self.assertEqual(contacts, 2)  # both shared boundary endpoints
        assert_near(self, self.report.union_length('right', 'upper'), PI)

    def test_first_quadrant_only_hits_endpoints(self):
        assert_near(self, self.report.window_length('quad'), 0.0)
        self.assertEqual(self.report.window_contacts('quad'), 2)
        intervals = self.report.move_intervals(0, 'quad')
        self.assertTrue(all(iv.is_contact for iv in intervals))
        contact_intervals = sorted(
            self.report.move_intervals(0, 'quad'),
            key=lambda iv: iv.start)
        contact_points = [
            self.report.moves[0].geometry.point_at(iv.start)
            for iv in contact_intervals]
        assert_near(self, contact_points[0][0], 1.0)
        assert_near(self, contact_points[0][1], 0.0)
        assert_near(self, contact_points[1][0], 0.0)
        assert_near(self, contact_points[1][1], 1.0)

    def test_entry_exit_and_contact_events(self):
        kinds = [e.kind for e in self.report.events(0, 'right')]
        self.assertEqual(kinds, [
            CoverageEvent.ENTER, CoverageEvent.EXIT, CoverageEvent.CONTACT])
        events = self.report.events(0, 'right')
        assert_near(self, events[0].s, 0.0)
        assert_near(self, events[1].s, PI_2)
        assert_near(self, events[2].s, 3 * PI_2)
        # exit point is the bottom of the right window
        assert_near(self, events[1].point[1], -1.0)


class ContactTests(unittest.TestCase):
    def test_arc_tangent_to_boundary_is_zero_length_contact(self):
        # unit circle centred (0,-1): top of the circle touches y=0 once
        move = CoverageReader(start=(1, -1)).read_text(
            "G3 X-1 Y-1 I-1 J0")[0]
        report = CoverageReport([move], [Window('top', -2, 0, 2, 2)])
        assert_near(self, report.window_length('top'), 0.0)
        self.assertEqual(report.window_contacts('top'), 1)
        contact = report.move_intervals(0, 'top')[0]
        self.assertTrue(contact.is_contact)
        point = move.geometry.point_at(contact.start)
        assert_near(self, point[0], 0.0)
        assert_near(self, point[1], 0.0)

    def test_line_corner_contact(self):
        move = CoverageReader(start=(0, 0)).read_text("G1 X1 Y1")[0]
        report = CoverageReport([move], [Window('g', 1, 1, 2, 2)])
        assert_near(self, report.window_length('g'), 0.0)
        self.assertEqual(report.window_contacts('g'), 1)
        self.assertEqual(
            report.events(0, 'g')[0].kind, CoverageEvent.CONTACT)

    def test_line_on_boundary_is_fully_covered(self):
        move = CoverageReader(start=(-1, 1)).read_text("G1 X1 Y1")[0]
        report = CoverageReport([move], [Window('g', -1, 1, 1, 2)])
        assert_near(self, report.window_length('g'), 2.0)
        self.assertEqual(report.window_contacts('g'), 0)

    def test_zero_length_move_inside_window(self):
        move = CoverageReader(start=(1, 1)).read_text("G1 X1 Y1")[0]
        self.assertEqual(move.length, 0.0)
        report = CoverageReport([move], [Window('w', 0, 0, 1, 1)])
        self.assertEqual(report.window_contacts('w'), 1)
        assert_near(self, report.window_length('w'), 0.0)


class RepeatedVisitTests(unittest.TestCase):
    def test_each_passage_reported_separately(self):
        moves = CoverageReader(start=(1, 0)).read_text(
            "G3 X0 Y1 I-1 J0\nG3 X1 Y0 I0 J-1\n")
        report = CoverageReport(moves, [RIGHT])

        first = report.move_intervals(0, 'right')
        second = report.move_intervals(1, 'right')
        assert_near(self, first[0].length, PI_2)
        regular = [iv for iv in second if not iv.is_contact]
        self.assertEqual(len(regular), 1)
        assert_near(self, regular[0].length, PI_2)

        # aggregate keeps both passages separate, so coverage is 2 * pi/2
        assert_near(self, report.window_length('right'), PI)
        self.assertEqual(report.window_contacts('right'), 1)

        first_events = report.events(0, 'right')
        second_events = report.events(1, 'right')
        self.assertEqual([e.kind for e in first_events], [CoverageEvent.ENTER])
        self.assertEqual(
            [e.kind for e in second_events],
            [CoverageEvent.CONTACT, CoverageEvent.ENTER])


class IntervalTests(unittest.TestCase):
    def test_merge_union(self):
        merged = merge_intervals([
            Interval(0, 1), Interval(0.5, 2), Interval(3, 3), Interval(5, 6)])
        regular = [iv for iv in merged if not iv.is_contact]
        self.assertEqual([(iv.start, iv.end) for iv in regular], [(0, 2), (5, 6)])
        self.assertEqual([iv.start for iv in merged if iv.is_contact], [3])

    def test_contact_absorbed_by_span(self):
        merged = merge_intervals([Interval(1, 1), Interval(0, 2)])
        self.assertEqual(len(merged), 1)
        self.assertFalse(merged[0].is_contact)

    def test_intersection_span_and_contact(self):
        shared = intersect_intervals(
            [Interval(0, 2)], [Interval(2, 2), Interval(3, 4)])
        self.assertEqual(len(shared), 1)
        self.assertTrue(shared[0].is_contact)
        assert_near(self, shared[0].start, 2.0)

    def test_intersection_overlapping_spans(self):
        shared = intersect_intervals(
            [Interval(0, 3), Interval(5, 7)],
            [Interval(2, 6)])
        self.assertEqual(
            [(iv.start, iv.end) for iv in shared], [(2, 3), (5, 6)])


class AnalyticPrecisionTests(unittest.TestCase):
    def test_coverage_independent_of_drawing_tessellation(self):
        # A coarse drawing error must never change the analytic account.
        move = CoverageReader(start=(1, 0)).read_text(
            "G2 X0 Y1 I-1 J0")[0]
        coarse = move.geometry.polyline(max_error=0.5)
        fine = move.geometry.polyline(max_error=1e-6)
        self.assertNotEqual(len(coarse), len(fine))

        report = CoverageReport([move], [RIGHT, UPPER])
        assert_near(self, report.window_length('right'), PI_2)
        assert_near(self, report.window_length('upper'), PI_2)
        assert_near(self, report.total_length, 3 * PI_2)

    def test_arc_point_at_is_exact_circle(self):
        move = CoverageReader(start=(1, 0)).read_text(
            "G3 X0 Y1 I-1 J0")[0]
        arc = move.geometry
        self.assertIsInstance(arc, ArcPath)
        for fraction in (0.0, 0.25, 0.5, 0.75, 1.0):
            point = arc.point_at(fraction * arc.length)
            assert_near(self, math.hypot(point[0], point[1]), 1.0, tol=1e-12)


class SvgTests(unittest.TestCase):
    def test_svg_map_is_well_formed(self):
        moves = CoverageReader(start=(1, 0)).read_text("G2 X0 Y1 I-1 J0")
        report = CoverageReport(moves, [RIGHT, UPPER, QUAD])
        svg_path = os.path.join(_this_path, '.coverage_test.svg')
        try:
            write_svg(report, svg_path)
            root = ET.parse(svg_path).getroot()
            self.assertEqual(root.tag.split('}')[-1], 'svg')
            # windows, path polylines and contact markers are all drawn
            elements = list(root.iter())
            self.assertTrue(any(el.tag.endswith('rect') for el in elements))
            self.assertTrue(any(el.tag.endswith('polyline') for el in elements))
            self.assertTrue(any(el.tag.endswith('circle') for el in elements))
        finally:
            if os.path.exists(svg_path):
                os.remove(svg_path)


if __name__ == '__main__':
    unittest.main()
