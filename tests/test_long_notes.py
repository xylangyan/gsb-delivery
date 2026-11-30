"""Tests for opt-in lossless long notes in single xlsx cells."""

import io
import os
from collections import OrderedDict
from unittest import TestCase

import openpyxl

from pyexcel_xlsx.long_notes import (
    CONTINUATION_HEADER,
    CONTINUATION_SHEET_BASENAME,
    COMPACT_MARKER,
    ISSUE_DUPLICATE,
    ISSUE_INTEGRITY,
    ISSUE_MISPLACED,
    ISSUE_MISSING,
    LongNoteBinding,
    LongNoteWriteError,
    LongNoteWriter,
    describe_issue,
    is_marker,
    parse_marker,
    read_long_notes,
    split_text,
    utf16_length,
    write_long_notes,
    write_long_note_stream,
)

EMOJI = "\U0001F600"
LIMIT = 21
SHARED_NOTE = (
    "pump " + EMOJI + " inspection: " + "seal ok; " * 5 + "END\n  kept  "
)
NEARLY_IDENTICAL = SHARED_NOTE[:-1] + "X"
EXACT_LIMIT = "E" * LIMIT
EQUAL_NOTE = "=" + "device=on; " * 3
EDGE_NOTE = "A" * 19 + EMOJI + "B" * 4

COLUMNS = [
    ("id", "id"),
    ("business_row", "business_row"),
    ("asset", "asset"),
    ("note", "note"),
    ("second_note", "second_note"),
]
TEXT_COLUMNS = ["note", "second_note"]


def _copyable_row(values):
    """Copy cell values so openpyxl does not link cells by formula."""
    return [value for value in values]


def records_for(prefix, edge=EDGE_NOTE):
    def records():
        yield OrderedDict(
            [
                ("id", prefix + "1"),
                ("business_row", 101),
                ("asset", "pump"),
                ("note", SHARED_NOTE),
                ("second_note", EQUAL_NOTE),
            ]
        )
        yield OrderedDict(
            [
                ("id", prefix + "2"),
                ("business_row", 202),
                ("asset", "valve"),
                ("note", NEARLY_IDENTICAL),
                ("second_note", EXACT_LIMIT),
            ]
        )
        yield OrderedDict(
            [
                ("id", prefix + "3"),
                ("business_row", 303),
                ("asset", "tank"),
                ("note", edge),
                ("second_note", "short"),
            ]
        )

    return records()


def write_book(destination, limit=LIMIT):
    writer = LongNoteWriter(destination, cell_limit=limit)
    writer.add_sheet(
        "Detail A", records_for("A"), TEXT_COLUMNS, columns=COLUMNS
    )
    writer.add_sheet(
        "Detail B", records_for("B"), TEXT_COLUMNS, columns=COLUMNS
    )
    return writer.close()


class LongNoteRoundTripTest(TestCase):
    def setUp(self):
        self.path = os.path.abspath("long-notes-test.xlsx")
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        if os.path.exists(self.path):
            os.unlink(self.path)

    def _assert_complete(self, report):
        self.assertTrue(report.ok, [describe_issue(x) for x in report.issues])
        self.assertEqual(len(report.results), 8)
        for note in report.results:
            self.assertTrue(note.ok)
            for length in note.segment_lengths:
                self.assertLessEqual(length, LIMIT)
                self.assertGreater(length, 0)
        sheet_a = report["Detail A"]
        sheet_b = report["Detail B"]
        note_a1 = sheet_a.note_at(101, "note")
        note_a2 = sheet_a.note_at(202, "note")
        note_b1 = sheet_b.note_at(101, "note")
        note_b2 = sheet_b.note_at(202, "note")
        self.assertEqual(note_a1.value, SHARED_NOTE)
        self.assertEqual(note_a2.value, NEARLY_IDENTICAL)
        self.assertEqual(note_b1.value, SHARED_NOTE)
        self.assertEqual(note_b2.value, NEARLY_IDENTICAL)
        self.assertNotEqual(note_a1.value, note_a2.value)
        self.assertNotEqual(note_a1.cell_id, note_b1.cell_id)
        self.assertEqual(
            sheet_a.note_at(101, "second_note").value, EQUAL_NOTE
        )
        self.assertIsNone(sheet_a.note_at(202, "second_note"))
        self.assertEqual(sheet_a.rows[0][3], SHARED_NOTE)
        self.assertEqual(sheet_a.rows[1][3], NEARLY_IDENTICAL)
        self.assertEqual(sheet_a.rows[1][4], EXACT_LIMIT)
        for sheet in (sheet_a, sheet_b):
            edge = sheet.note_at(303, "note")
            self.assertIsNotNone(edge)
            self.assertEqual(edge.value, EDGE_NOTE)
            self.assertEqual(edge.segment_lengths, [19 + 2, 4])
            self.assertEqual(
                "".join(
                    segment.text for segment in edge.segments
                ),
                EDGE_NOTE,
            )

    def test_path_round_trip_and_stored_types(self):
        continuation = write_book(self.path)
        self.assertEqual(continuation, CONTINUATION_SHEET_BASENAME)
        report = read_long_notes(self.path)
        self._assert_complete(report)

        book = openpyxl.load_workbook(self.path)
        self.addCleanup(book.close)
        self.assertIn(continuation, book.sheetnames)
        self.assertEqual(book[continuation].sheet_state, "hidden")
        detail = book["Detail A"]
        expected_text = {"note", "second_note"}
        for row in detail.iter_rows(min_row=2):
            for column_number in (4, 5):
                cell = row[column_number - 1]
                if cell.value is not None:
                    self.assertEqual(cell.data_type, "s")
                    self.assertIn(
                        detail.cell(row=1, column=column_number).value,
                        expected_text,
                    )
        self.assertEqual(detail["E3"].value, EXACT_LIMIT)
        self.assertFalse(is_marker(detail["E3"].value))
        self.assertEqual(detail["E2"].value, COMPACT_MARKER)
        self.assertEqual(detail["D2"].value, COMPACT_MARKER)
        self.assertEqual(detail["D2"].data_type, "s")
        self.assertEqual(len(detail["D2"].value), 1)
        for row in book[continuation].iter_rows(min_row=2):
            if row[13].value is None:
                continue
            self.assertEqual(row[13].data_type, "s")
            self.assertEqual(row[9].value, utf16_length(row[13].value))
            self.assertLessEqual(row[9].value, LIMIT)
            note = report.note(row[2].value, row[4].value, row[5].value)
            self.assertIsNotNone(note)
            self.assertTrue(note.ok)

    def test_memory_round_trip(self):
        stream = io.BytesIO()
        write_book(stream)
        report = read_long_notes(stream.getvalue())
        self._assert_complete(report)

    def test_generator_is_traversed_once(self):
        counter = {"next": 0}

        def records():
            for item in records_for("G"):
                counter["next"] += 1
                yield item

        write_long_notes(
            self.path,
            "Detail A",
            records(),
            TEXT_COLUMNS,
            columns=COLUMNS,
            cell_limit=LIMIT,
        )
        self.assertEqual(counter["next"], 3)
        report = read_long_notes(self.path)
        self.assertTrue(report.ok)
        self.assertEqual(
            report["Detail A"].note_at(101, "note").value, SHARED_NOTE
        )
        self.assertEqual(
            report["Detail A"].note_at(303, "note").value, EDGE_NOTE
        )

    def test_stream_records_name_their_own_sheet(self):
        seen = {"next": 0}

        def records():
            for sheet_name, prefix in (("Detail A", "A"), ("Detail B", "B")):
                for item in records_for(prefix):
                    seen["next"] += 1
                    item["sheet_name"] = sheet_name
                    yield item

        stream = io.BytesIO()
        continuation = write_long_note_stream(
            stream,
            records(),
            TEXT_COLUMNS,
            COLUMNS,
            cell_limit=LIMIT,
        )
        self.assertEqual(seen["next"], 6)
        report = read_long_notes(stream.getvalue())
        self._assert_complete(report)
        self.assertEqual(continuation, CONTINUATION_SHEET_BASENAME)

    def test_stream_requires_contiguous_sheets(self):
        def records():
            yield {
                "sheet_name": "A",
                "business_row": 1,
                "note": "x" * 30,
            }
            yield {
                "sheet_name": "B",
                "business_row": 1,
                "note": "y" * 30,
            }
            yield {
                "sheet_name": "A",
                "business_row": 2,
                "note": "z" * 30,
            }

        with self.assertRaises(LongNoteWriteError):
            write_long_note_stream(
                io.BytesIO(),
                records(),
                ["note"],
                ["sheet_name", "business_row", "note"],
                cell_limit=10,
            )

    def test_custom_business_row_header(self):
        def records():
            yield {"编号": "not-a-number", "备注": SHARED_NOTE}

        writer = LongNoteWriter(self.path, cell_limit=LIMIT)
        writer.add_sheet(
            "巡检",
            records(),
            ["备注"],
            columns=["编号", "备注"],
            business_row_key=None,
        )
        writer.close()
        report = read_long_notes(
            self.path,
            sheet_name="巡检",
            business_row_header="编号",
        )
        note = report["巡检"].notes[0]
        self.assertEqual(note.value, SHARED_NOTE)

    def test_identical_notes_have_distinct_sources(self):
        write_book(self.path)
        report = read_long_notes(self.path)
        first = report.note("Detail A", 101, "note")
        second = report.note("Detail B", 101, "note")
        self.assertEqual(first.value, second.value)
        self.assertNotEqual(first.cell_id, second.cell_id)
        self.assertNotEqual(first.binding, second.binding)
        self.assertEqual(first.segment_lengths, second.segment_lengths)

    def test_physical_reorder_is_irrelevant(self):
        continuation = write_book(self.path)
        book = openpyxl.load_workbook(self.path)
        sheet = book[continuation]
        rows = [list(row) for row in sheet.iter_rows(values_only=True)]
        header, data = rows[0], rows[1:]
        book.remove(sheet)
        reordered = book.create_sheet(continuation)
        reordered.sheet_state = "hidden"
        reordered.append(header)
        for row in reversed(data):
            reordered.append(row)
        book.save(self.path)
        book.close()
        report = read_long_notes(self.path)
        self._assert_complete(report)

    def test_missing_segment_is_not_filled_from_another_cell(self):
        continuation = write_book(self.path)
        self._remove_segment(
            continuation, "Detail A", 101, 4, segment_index=1
        )
        report = read_long_notes(self.path)
        self.assertFalse(report.ok)
        damaged = report.note("Detail A", 101, "note")
        self.assertFalse(damaged.ok)
        self.assertTrue(
            any(issue.reason == ISSUE_MISSING for issue in damaged.issues)
        )
        self.assertEqual(damaged.value, None)
        other = report.note("Detail B", 101, "note")
        self.assertTrue(other.ok)
        self.assertEqual(other.value, SHARED_NOTE)
        self.assertEqual(
            report.note("Detail A", 202, "note").value, NEARLY_IDENTICAL
        )
        self.assertEqual(
            report["Detail A"].rows[0][1], 101
        )
        self.assertEqual(
            report["Detail A"].rows[1][3], NEARLY_IDENTICAL
        )
        self.assertEqual(
            report["Detail A"].rows[0][3], COMPACT_MARKER
        )

    def test_duplicate_segment_is_rejected(self):
        continuation = write_book(self.path)
        book = openpyxl.load_workbook(self.path)
        sheet = book[continuation]
        physical = self._find_physical_row(
            sheet, "Detail A", 202, 4, 1
        )
        values = [cell.value for cell in sheet[physical]]
        target = _copyable_row(values)
        sheet.append(target)
        book.save(self.path)
        book.close()
        report = read_long_notes(self.path)
        damaged = report.note("Detail A", 202, "note")
        self.assertFalse(damaged.ok)
        self.assertTrue(
            any(issue.reason == ISSUE_DUPLICATE for issue in damaged.issues)
        )
        self.assertIsNone(damaged.value)
        self.assertTrue(report.note("Detail B", 202, "note").ok)

    def test_corrupt_integrity_check_is_detected(self):
        continuation = write_book(self.path)
        book = openpyxl.load_workbook(self.path)
        sheet = book[continuation]
        physical = self._find_physical_row(
            sheet, "Detail A", 101, 5, 1
        )
        sheet.cell(row=physical, column=14).value = "tampered"
        book.save(self.path)
        book.close()
        report = read_long_notes(self.path)
        damaged = report.note("Detail A", 101, "second_note")
        self.assertFalse(damaged.ok)
        self.assertTrue(
            any(issue.reason == ISSUE_INTEGRITY for issue in damaged.issues)
        )
        self.assertTrue(report.note("Detail B", 101, "second_note").ok)

    def test_misplaced_segment_names_wrong_cell(self):
        continuation = write_book(self.path)
        book = openpyxl.load_workbook(self.path)
        sheet = book[continuation]
        source = self._find_physical_row(
            sheet, "Detail A", 101, 4, 3
        )
        target = self._find_physical_row(
            sheet, "Detail A", 202, 4, 3
        )
        sheet.cell(row=target, column=14).value = sheet.cell(
            row=source, column=14
        ).value
        sheet.cell(row=target, column=12).value = sheet.cell(
            row=source, column=12
        ).value
        sheet.cell(row=target, column=10).value = sheet.cell(
            row=source, column=10
        ).value
        book.save(self.path)
        book.close()
        report = read_long_notes(self.path)
        damaged = report.note("Detail A", 202, "note")
        self.assertFalse(damaged.ok)
        self.assertTrue(
            any(issue.reason == ISSUE_MISPLACED for issue in damaged.issues)
        )
        self.assertTrue(report.note("Detail A", 101, "note").ok)
        self.assertTrue(report.note("Detail B", 202, "note").ok)

    def test_continuation_name_does_not_shadow_existing_sheet(self):
        taken = CONTINUATION_SHEET_BASENAME
        writer = LongNoteWriter(self.path, cell_limit=LIMIT)
        writer.add_sheet(
            taken,
            records_for("C"),
            TEXT_COLUMNS,
            columns=COLUMNS,
        )
        continuation = writer.close()
        self.assertNotEqual(continuation, taken)
        self.assertTrue(continuation.startswith(taken))
        report = read_long_notes(self.path)
        self.assertIn(taken, report)
        note = report[taken].note_at(101, "note")
        self.assertIsNotNone(note)
        self.assertEqual(note.value, SHARED_NOTE)
        book = openpyxl.load_workbook(self.path)
        self.addCleanup(book.close)
        self.assertIn(taken, book.sheetnames)
        self.assertIn(continuation, book.sheetnames)
        self.assertEqual(book[taken].sheet_state, "visible")

    def _find_physical_row(
        self, sheet, sheet_name, row, column, index
    ):
        for physical, values in enumerate(
            sheet.iter_rows(values_only=True), 1
        ):
            if values[0] == "format":
                continue
            if (
                values[2] == sheet_name
                and values[4] == row
                and values[5] == column
                and values[7] == index
            ):
                return physical
        self.fail("continuation row not found")

    def _remove_segment(
        self, continuation, sheet_name, row, column, segment_index
    ):
        book = openpyxl.load_workbook(self.path)
        sheet = book[continuation]
        physical = self._find_physical_row(
            sheet, sheet_name, row, column, segment_index
        )
        sheet.delete_rows(physical)
        book.save(self.path)
        book.close()


class SplitTextTest(TestCase):
    def test_split_never_breaks_surrogate_pairs(self):
        text = "a" + EMOJI * 10 + "z"
        chunks = split_text(text, 3)
        self.assertEqual("".join(chunks), text)
        for chunk in chunks:
            self.assertLessEqual(utf16_length(chunk), 3)
            self.assertNotIn("\ud83d", chunk)
            self.assertNotIn("\ude00", chunk)

    def test_exact_limit_is_not_split(self):
        self.assertEqual(split_text(EXACT_LIMIT, LIMIT), [EXACT_LIMIT])

    def test_prefix_padding_newline_and_equal_survive(self):
        text = "=" + "  x\n" * 10
        self.assertEqual("".join(split_text(text, 4)), text)


class CompatibilityTest(TestCase):
    def test_ordinary_workbook_is_unchanged(self):
        from pyexcel_xlsx import get_data, save_data

        path = os.path.abspath("ordinary.xlsx")
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))
        data = [["a", "b"], [1, 2]]
        save_data(path, {"Sheet1": data})
        report = read_long_notes(path)
        self.assertTrue(report.ok)
        self.assertEqual(
            report["Sheet1"].header, ["a", "b"]
        )
        self.assertEqual(report["Sheet1"].rows, [[1, 2]])
        self.assertEqual(get_data(path)["Sheet1"], data)

    def test_literal_marker_shapes_in_an_old_workbook(self):
        path = os.path.abspath("old-workbook.xlsx")
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))
        book = openpyxl.Workbook()
        sheet = book.active
        sheet.title = "Old"
        sheet.append(["code", "note"])
        sheet.append([1, COMPACT_MARKER])
        sheet.append([2, "[[pyexcel-xlsx-long-note:1:abc]]"])
        sheet.append([3, EXACT_LIMIT])
        book.save(path)
        book.close()
        report = read_long_notes(path)
        self.assertTrue(report.ok)
        self.assertEqual(
            report["Old"].rows,
            [
                [1, COMPACT_MARKER],
                [2, "[[pyexcel-xlsx-long-note:1:abc]]"],
                [3, EXACT_LIMIT],
            ],
        )
