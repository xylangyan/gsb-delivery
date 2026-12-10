# coding: utf-8

# Copyright 2014-2025 Álvaro Justen <https://github.com/turicas/rows/>
#    This program is free software: you can redistribute it and/or modify it under the terms of the GNU Lesser General
#    Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option)
#    any later version.
#    This program is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the implied
#    warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU Lesser General Public License for
#    more details.
#    You should have received a copy of the GNU Lesser General Public License along with this program.  If not, see
#    <http://www.gnu.org/licenses/>.

from __future__ import unicode_literals

import unittest

from rows.rowfile import (
    APPEARANCE,
    REWEIGH,
    TAG,
    AllowedNumber,
    Origin,
    Page,
    ReopenResult,
    RowFile,
    SignedIdentity,
    SignedSlip,
    SourceRow,
    reopen,
    restore,
    withdraw,
)


def rows_for(page, sheet, values):
    """Build a page of rows with distinct occurrence numbers."""
    result = []
    for line, value in enumerate(values, start=1):
        result.append(
            SourceRow(
                sheet=sheet,
                page=page,
                line=line,
                number="{}-{:02d}".format(page, line),
                entry_key=value.get("entry_key"),
                batch=value.get("batch"),
                values=None if value.get("values") is None else value["values"],
                signature=value.get("signature"),
            )
        )
    return Page(sheet=sheet, number=page, rows=result)


def identity(sheet, page, line):
    return SignedIdentity(sheet=sheet, page=page, line=line, number="{}-{:02d}".format(page, line))


class ReopenTestCase(unittest.TestCase):
    def test_duplicate_appearance_and_weight_uses_distinct_origins(self):
        tag = rows_for("T1", TAG, [{"entry_key": "A", "batch": "b1", "values": {"tag": "A"}}])
        appearance = rows_for(
            "L1",
            APPEARANCE,
            [
                {"entry_key": "A", "batch": "b1", "values": {"color": "blue", "weight": 10}},
                {"entry_key": "A", "batch": "b1", "values": {"color": "blue", "weight": 10}},
            ],
        )
        reweigh = rows_for(
            "W1",
            REWEIGH,
            [
                {"entry_key": "A", "batch": "b1", "values": {"weight": 10}},
                {"entry_key": "A", "batch": "b1", "values": {"weight": 10}},
            ],
        )
        slip = SignedSlip(
            entry_key="A",
            batch="b1",
            identities=[identity(TAG, "T1", 1), identity(APPEARANCE, "L1", 2), identity(REWEIGH, "W1", 2)],
            signature="SIGN-A",
        )
        result = reopen([tag, appearance, reweigh], slips=[slip])

        assert len(result.records) == 1
        assert len(result.pending) == 0
        record = result.records[0]
        assert record.entry_key == "A"
        assert record.signature == "SIGN-A"
        assert [origin.sheet for origin in record.origins] == [TAG, APPEARANCE, REWEIGH]
        assert record.number_for(TAG) == "T1-01"
        assert record.number_for(APPEARANCE) == "L1-02"
        assert record.number_for(REWEIGH) == "W1-02"

    def test_explicit_page_numbers_are_required_not_summary_order(self):
        tag = rows_for("T1", TAG, [{"entry_key": "A", "batch": "b1"}])
        appearance = rows_for(
            "L1",
            APPEARANCE,
            [{"entry_key": "A", "batch": "b1"}, {"entry_key": "A", "batch": "b1"}],
        )
        reweigh = rows_for("W1", REWEIGH, [{"entry_key": "A", "batch": "b1"}])
        # If reopened from the summary page, the second appearance line may be
        # mistaken for the first.  The signed original numbers must be used.
        slip = SignedSlip("A", [identity(TAG, "T1", 1), identity(APPEARANCE, "L1", 2), identity(REWEIGH, "W1", 1)])
        result = reopen([tag, appearance, reweigh], slips=[slip])
        assert result.records[0].line_for(APPEARANCE) == 2
        assert result.records[0].number_for(APPEARANCE) == "L1-02"

    def test_same_reweigh_number_cannot_be_used_for_two_batches(self):
        tag = rows_for(
            "T1",
            TAG,
            [{"entry_key": "A", "batch": "b1"}, {"entry_key": "B", "batch": "b2"}],
        )
        appearance = rows_for(
            "L1",
            APPEARANCE,
            [{"entry_key": "A", "batch": "b1"}, {"entry_key": "B", "batch": "b2"}],
        )
        # One physical reweigh occurrence is declared on two slips.
        reweigh = rows_for("W1", REWEIGH, [{"entry_key": "A", "batch": "b1"}])
        slip_a = SignedSlip(
            "A",
            [identity(TAG, "T1", 1), identity(APPEARANCE, "L1", 1), identity(REWEIGH, "W1", 1)],
            batch="b1",
        )
        slip_b = SignedSlip(
            "B",
            [identity(TAG, "T1", 2), identity(APPEARANCE, "L1", 2), identity(REWEIGH, "W1", 1)],
            batch="b2",
        )
        result = reopen([tag, appearance, reweigh], slips=[slip_a, slip_b])

        # Neither batch can be confirmed automatically: both depend on the
        # same physical reweigh occurrence, so the ambiguity must not be
        # resolved in one batch's favour.
        assert len(result.records) == 0
        assert len(result.conflicts) == 2
        assert {item.entry_key for item in result.conflicts} == {"A", "B"}
        for conflict in result.conflicts:
            assert any(origin.sheet == REWEIGH for origin in conflict.origins)

    def test_missing_number_uses_unique_allowlist_candidate(self):
        tag = rows_for("T1", TAG, [{"entry_key": "A", "batch": "b1"}])
        appearance = rows_for("L1", APPEARANCE, [{"entry_key": "A", "batch": "b1"}])
        reweigh_page = Page(sheet=REWEIGH, number="W1")
        reweigh_page.add(
            SourceRow(
                sheet=REWEIGH,
                page="W1",
                line=1,
                number=None,
                entry_key="A",
                batch="b1",
                values={"weight": 12},
            )
        )
        allow = [AllowedNumber(REWEIGH, "W1-01", page="W1", line=1, batch="b1", entry_key="A")]
        slip = SignedSlip(
            "A",
            [
                identity(TAG, "T1", 1),
                identity(APPEARANCE, "L1", 1),
                SignedIdentity(REWEIGH, page="W1", line=1, number=None),
            ],
            batch="b1",
        )
        result = reopen([tag, appearance, reweigh_page], slips=[slip], allowlist=allow)
        assert len(result.records) == 1
        record = result.records[0]
        assert record.number_for(REWEIGH) == "W1-01"
        assert len(result.missing_originals) == 1
        assert result.missing_originals[0].candidates == ("W1-01",)

    def test_ambiguous_allowlist_candidates_are_pending(self):
        tag = rows_for("T1", TAG, [{"entry_key": "A"}])
        reweigh_page = Page(sheet=REWEIGH, number="W1")
        reweigh_page.add(SourceRow(sheet=REWEIGH, page="W1", line=1, number=None, entry_key="A"))
        allow = [
            AllowedNumber(REWEIGH, "W1-01", page="W1", line=1, entry_key="A"),
            AllowedNumber(REWEIGH, "W1-02", page="W1", line=1, entry_key="A"),
        ]
        result = reopen([tag, reweigh_page], allowlist=allow)
        assert len(result.records) == 0
        assert len(result.missing_originals) == 1
        assert set(result.missing_originals[0].candidates) == {"W1-01", "W1-02"}

    def test_multiple_legal_combinations_are_pending_not_chosen(self):
        tag = rows_for("T1", TAG, [{"entry_key": "A"}, {"entry_key": "A"}])
        appearance = rows_for("L1", APPEARANCE, [{"entry_key": "A"}, {"entry_key": "A"}])
        reweigh = rows_for("W1", REWEIGH, [{"entry_key": "A"}])
        # Two tag lines can legally match the same appearance and reweigh,
        # because the signed slip only fixes the appearance/reweigh numbers.
        slip = SignedSlip(
            "A",
            [
                SignedIdentity(TAG, page="T1", line=None, number=None),
                identity(APPEARANCE, "L1", 1),
                identity(REWEIGH, "W1", 1),
            ],
        )
        result = reopen([tag, appearance, reweigh], slips=[slip])
        assert len(result.records) == 0
        assert len(result.pending) >= 2
        alternatives = result.pending
        assert all(isinstance(item, object) for item in alternatives)
        assert {item.origins[0].line for item in alternatives} == {1, 2}
        assert not any(record.status == "confirmed" for record in result.records)

    def test_common_result_does_not_choose_non_common_result(self):
        tag = rows_for("T1", TAG, [{"entry_key": "A"}])
        appearance = rows_for("L1", APPEARANCE, [{"entry_key": "A"}, {"entry_key": "A"}])
        reweigh = rows_for(
            "W1",
            REWEIGH,
            [{"entry_key": "A", "values": {"weight": 10}}, {"entry_key": "A", "values": {"weight": 11}}],
        )
        # Appearance line 1 is common; reweigh differs between alternatives.
        slip = SignedSlip(
            "A",
            [
                identity(TAG, "T1", 1),
                identity(APPEARANCE, "L1", 1),
                SignedIdentity(REWEIGH, page="W1", line=None, number=None),
            ],
        )
        result = reopen([tag, appearance, reweigh], slips=[slip])
        assert len(result.records) == 0
        rows_pending = [alternative for alternative in result.pending if alternative.origins]
        assert len(rows_pending) >= 2

    def test_existing_record_reused_with_signature(self):
        tag = rows_for("T1", TAG, [{"entry_key": "A"}])
        appearance = rows_for("L1", APPEARANCE, [{"entry_key": "A"}])
        reweigh = rows_for("W1", REWEIGH, [{"entry_key": "A"}])
        existing = {
            "entry_key": "A",
            "identities": [identity(TAG, "T1", 1), identity(APPEARANCE, "L1", 1), identity(REWEIGH, "W1", 1)],
            "signature": "FORMAL-OLD",
            "identity": "old-signed-record",
        }
        result = reopen([tag, appearance, reweigh], existing=[existing])
        assert len(result.records) == 1
        assert result.records[0].signature == "FORMAL-OLD"
        assert result.records[0].identity == "old-signed-record"

    def test_existing_record_is_not_restored_from_a_summary_copy(self):
        tag = rows_for("T1", TAG, [{"entry_key": "A"}])
        appearance = rows_for("L1", APPEARANCE, [{"entry_key": "A"}])
        reweigh = rows_for("W1", REWEIGH, [{"entry_key": "A"}])
        existing = {
            "entry_key": "A",
            "identities": [identity(TAG, "T1", 1), identity(APPEARANCE, "L1", 2), identity(REWEIGH, "W1", 1)],
            "signature": "FORMAL-OLD",
        }
        # The retained appearance page has only line 1, while the summary copy
        # referred to line 2.  It cannot be treated as the same physical row.
        result = reopen([tag, appearance, reweigh], existing=[existing])
        assert len(result.records) == 0
        assert len(result.unsatisfied) == 1


class RowFileTestCase(unittest.TestCase):
    def build_rows(self):
        return (
            rows_for("T1", TAG, [{"entry_key": "A", "batch": "b1"}]),
            rows_for("L1", APPEARANCE, [{"entry_key": "A", "batch": "b1"}]),
            rows_for("W1", REWEIGH, [{"entry_key": "A", "batch": "b1"}]),
        )

    def test_incremental_confirmation_and_withdraw_only_true_record(self):
        tag, appearance, reweigh = self.build_rows()
        rowfile = RowFile()
        for page in (tag, appearance, reweigh):
            rowfile.add_page(page)
        slip_a = rowfile.add_slip(
            SignedSlip(
                "A",
                [identity(TAG, "T1", 1), identity(APPEARANCE, "L1", 1), identity(REWEIGH, "W1", 1)],
                batch="b1",
                signature="SIGN-A",
            )
        )
        result = rowfile.reconcile()
        assert len(result.records) == 1

        # Add a second, unrelated confirmed area.
        tag_b = rows_for("T2", TAG, [{"entry_key": "B", "batch": "b2"}])
        appearance_b = rows_for("L2", APPEARANCE, [{"entry_key": "B", "batch": "b2"}])
        reweigh_b = rows_for("W2", REWEIGH, [{"entry_key": "B", "batch": "b2"}])
        for page in (tag_b, appearance_b, reweigh_b):
            rowfile.add_page(page)
        slip_b = rowfile.add_slip(
            SignedSlip(
                "B",
                [identity(TAG, "T2", 1), identity(APPEARANCE, "L2", 1), identity(REWEIGH, "W2", 1)],
                batch="b2",
                signature="SIGN-B",
            )
        )
        result = rowfile.reconcile()
        assert set(record.entry_key for record in rowfile.all_records()) == {"A", "B"}
        assert rowfile.working_set_size == 0

        removed = rowfile.withdraw(slip_a)
        assert [record.entry_key for record in removed] == ["A"]
        remaining = rowfile.all_records()
        assert [record.entry_key for record in remaining] == ["B"]
        assert remaining[0].signature == "SIGN-B"

    def test_withdraw_with_tampered_old_identity_does_nothing(self):
        tag, appearance, reweigh = self.build_rows()
        rowfile = RowFile()
        for page in (tag, appearance, reweigh):
            rowfile.add_page(page)
        slip = rowfile.add_slip(
            SignedSlip("A", [identity(TAG, "T1", 1), identity(APPEARANCE, "L1", 1), identity(REWEIGH, "W1", 1)])
        )
        rowfile.reconcile()
        tampered = SignedSlip("A", [identity(TAG, "T1", 1), identity(APPEARANCE, "L1", 2), identity(REWEIGH, "W1", 1)])
        removed = rowfile.withdraw(tampered)
        assert removed == []
        assert len(rowfile.records()) == 1



class InputShapeCompatibilityTestCase(unittest.TestCase):
    def test_flat_mapping_slip_and_rows_table_input(self):
        import rows

        fields = {name: rows.fields.TextField for name in ("sheet", "page", "line", "number", "entry_key", "batch")}
        table = rows.Table(fields=fields)
        table.append(
            {
                "sheet": TAG,
                "page": "T1",
                "line": "1",
                "number": "T1-01",
                "entry_key": "A",
                "batch": "b1",
            }
        )
        appearance = rows_for("L1", APPEARANCE, [{"entry_key": "A", "batch": "b1"}])
        reweigh = rows_for("W1", REWEIGH, [{"entry_key": "A", "batch": "b1"}])
        slip = {
            "entry_key": "A",
            "batch": "b1",
            "signature": "SIGN-A",
            "tag_number": "T1-01",
            "appearance_number": "L1-01",
            "reweigh_number": "W1-01",
        }
        result = reopen(rows=[table[0]] + [], pages=[appearance, reweigh], slips=[slip])
        assert len(result.records) == 1
        record = result.records[0]
        assert record.entry_key == "A"
        assert record.signature == "SIGN-A"
        assert record.number_for(TAG) == "T1-01"
        assert record.number_for(APPEARANCE) == "L1-01"
        assert record.number_for(REWEIGH) == "W1-01"

    def test_original_number_is_global_even_when_line_moves(self):
        # Same physical original number appears in two page fragments.  It
        # cannot be confirmed twice, even though the row order differs.
        page_a = Page(TAG, "T1", [{"line": 1, "number": "X-1", "entry_key": "A", "batch": "b1"}])
        page_b = Page(TAG, "T2", [{"line": 7, "number": "X-1", "entry_key": "B", "batch": "b2"}])
        appearance_a = rows_for("L1", APPEARANCE, [{"entry_key": "A", "batch": "b1"}])
        appearance_b = rows_for("L2", APPEARANCE, [{"entry_key": "B", "batch": "b2"}])
        reweigh_a = rows_for("W1", REWEIGH, [{"entry_key": "A", "batch": "b1"}])
        reweigh_b = rows_for("W2", REWEIGH, [{"entry_key": "B", "batch": "b2"}])
        slip_a = {
            "entry_key": "A",
            "batch": "b1",
            "tag_number": "X-1",
            "appearance_number": "L1-01",
            "reweigh_number": "W1-01",
        }
        slip_b = {
            "entry_key": "B",
            "batch": "b2",
            "tag_line": 7,
            "appearance_number": "L2-01",
            "reweigh_number": "W2-01",
        }
        result = reopen(
            [page_a, page_b, appearance_a, appearance_b, reweigh_a, reweigh_b],
            slips=[slip_a, slip_b],
        )
        assert len(result.records) == 0
        assert len(result.conflicts) == 2
        for conflict in result.conflicts:
            assert any(origin.sheet == TAG and origin.number == "X-1" for origin in conflict.origins)

    def test_pending_case_exposes_common_and_non_common_parts(self):
        tag = rows_for("T1", TAG, [{"entry_key": "A"}])
        appearance = rows_for("L1", APPEARANCE, [{"entry_key": "A"}, {"entry_key": "A"}])
        reweigh = rows_for("W1", REWEIGH, [{"entry_key": "A"}, {"entry_key": "A"}])
        slip = SignedSlip(
            "A",
            [
                identity(TAG, "T1", 1),
                SignedIdentity(APPEARANCE, page="L1", line=None, number=None),
                SignedIdentity(REWEIGH, page="W1", line=None, number=None),
            ],
        )
        result = reopen([tag, appearance, reweigh], slips=[slip])
        assert result.pending_cases
        case = result.pending_cases[0]
        assert case.common
        assert case.common[0].sheet == TAG
        assert len(case.alternatives) == 4
        assert len(case.non_common) == 4
        for non_common in case.non_common:
            assert all(origin.sheet != TAG for origin in non_common)


    def test_unsigned_sheet_is_unsatisfied_not_filled_in(self):
        tag = rows_for("T1", TAG, [{"entry_key": "A"}])
        appearance = rows_for("L1", APPEARANCE, [{"entry_key": "A"}])
        reweigh = rows_for("W1", REWEIGH, [{"entry_key": "A"}])
        slip = SignedSlip("A", [identity(TAG, "T1", 1), identity(APPEARANCE, "L1", 1)], batch="b1")
        result = reopen([tag, appearance, reweigh], slips=[slip])
        assert len(result.records) == 0
        assert len(result.pending) == 0
        assert len(result.unsatisfied) == 1
        unsatisfied = result.unsatisfied[0]
        assert unsatisfied.kind == "slip"
        assert unsatisfied.details["missing_sheets"] == [REWEIGH]
        assert unsatisfied.origins
        assert all(origin.sheet != REWEIGH for origin in unsatisfied.origins)


class WithdrawIdentityTestCase(unittest.TestCase):
    def test_withdraw_rejects_changed_original_number_without_token(self):
        pages = (
            rows_for("T1", TAG, [{"entry_key": "A", "batch": "b1"}]),
            rows_for("L1", APPEARANCE, [{"entry_key": "A", "batch": "b1"}]),
            rows_for("W1", REWEIGH, [{"entry_key": "A", "batch": "b1"}]),
        )
        slip = SignedSlip(
            "A",
            [identity(TAG, "T1", 1), identity(APPEARANCE, "L1", 1), identity(REWEIGH, "W1", 1)],
            batch="b1",
            signature="S",
        )
        result = reopen(pages, slips=[slip])
        assert len(result.records) == 1
        forged = SignedSlip(
            "A",
            [
                SignedIdentity(TAG, "T1", 1, "totally-different"),
                identity(APPEARANCE, "L1", 1),
                identity(REWEIGH, "W1", 1),
            ],
            batch="b1",
            signature="S",
        )
        removed = withdraw(result, forged)
        assert removed == []
        assert len(result.records) == 1
        removed = withdraw(result, slip)
        assert [record.entry_key for record in removed] == ["A"]
        assert result.records == []


class RestoreTestCase(unittest.TestCase):
    def test_restore_uses_real_pages_and_keeps_signature(self):
        tag = rows_for("T1", TAG, [{"entry_key": "A"}])
        appearance = rows_for("L1", APPEARANCE, [{"entry_key": "A"}])
        reweigh = rows_for("W1", REWEIGH, [{"entry_key": "A"}])
        record = {
            "entry_key": "A",
            "identity": "old-approved",
            "signature": "FORMAL",
            "identities": [
                identity(TAG, "T1", 1),
                identity(APPEARANCE, "L1", 1),
                identity(REWEIGH, "W1", 1),
            ],
        }
        result = restore([tag, appearance, reweigh], records=[record])
        assert len(result.records) == 1
        restored = result.records[0]
        assert restored.signature == "FORMAL"
        assert restored.identity == "old-approved"
        assert restored.number_for(APPEARANCE) == "L1-01"

    def test_restore_refuses_summary_page_line_that_does_not_exist(self):
        tag = rows_for("T1", TAG, [{"entry_key": "A"}])
        appearance = rows_for("L1", APPEARANCE, [{"entry_key": "A"}])
        reweigh = rows_for("W1", REWEIGH, [{"entry_key": "A"}])
        record = {
            "entry_key": "A",
            "signature": "FORMAL",
            "identities": [
                identity(TAG, "T1", 1),
                identity(APPEARANCE, "L1", 2),
                identity(REWEIGH, "W1", 1),
            ],
        }
        result = restore([tag, appearance, reweigh], records=[record])
        assert len(result.records) == 0
        assert len(result.unsatisfied) == 1


class MissingOriginalResolutionTestCase(unittest.TestCase):
    def test_signed_number_restored_from_allowlist_when_row_omits_it(self):
        pages = [
            Page(TAG, "T1", [{"line": 1, "number": None, "entry_key": "A", "batch": "b1"}]),
            Page(APPEARANCE, "L1", [{"line": 1, "number": "a1", "entry_key": "A", "batch": "b1"}]),
            Page(REWEIGH, "W1", [{"line": 1, "number": "w1", "entry_key": "A", "batch": "b1"}]),
        ]
        slip = SignedSlip(
            "A",
            [
                SignedIdentity(TAG, page="T1", line=1, number="t1"),
                SignedIdentity(APPEARANCE, "L1", 1, "a1"),
                SignedIdentity(REWEIGH, "W1", 1, "w1"),
            ],
            batch="b1",
            signature="S",
        )
        allowlist = [AllowedNumber(TAG, "t1", page="T1", line=1, entry_key="A", batch="b1")]
        result = reopen(pages, slips=[slip], allowlist=allowlist)
        assert len(result.records) == 1
        assert result.records[0].number_for(TAG) == "t1"

    def test_ambiguous_allowlist_candidates_remain_pending(self):
        pages = [
            Page(TAG, "T1", [{"line": 1, "number": None, "entry_key": "A", "batch": "b1"}]),
            Page(APPEARANCE, "L1", [{"line": 1, "number": "a1", "entry_key": "A", "batch": "b1"}]),
            Page(REWEIGH, "W1", [{"line": 1, "number": "w1", "entry_key": "A", "batch": "b1"}]),
        ]
        slip = SignedSlip(
            "A",
            [
                SignedIdentity(TAG, page="T1", line=1, number=None),
                SignedIdentity(APPEARANCE, "L1", 1, "a1"),
                SignedIdentity(REWEIGH, "W1", 1, "w1"),
            ],
            batch="b1",
        )
        allowlist = [
            AllowedNumber(TAG, "t1", page="T1", line=1, entry_key="A", batch="b1"),
            AllowedNumber(TAG, "t9", page="T1", line=1, entry_key="A", batch="b1"),
        ]
        result = reopen(pages, slips=[slip], allowlist=allowlist)
        assert len(result.records) == 0
        assert result.pending_cases
        numbers = {
            alternative.origins[0].number
            for alternative in result.pending
            if alternative.origins[0].sheet == TAG
        }
        assert numbers == {"t1", "t9"}
        assert result.missing_originals[0].candidates == ("t1", "t9")


class TablesAndAliasesTestCase(unittest.TestCase):
    def test_three_rows_tables_reconcile(self):
        import rows

        fields = {
            "sheet": rows.fields.TextField,
            "line": rows.fields.IntegerField,
            "number": rows.fields.TextField,
            "entry_key": rows.fields.TextField,
            "batch": rows.fields.TextField,
        }
        tables = []
        for sheet, number in ((TAG, "t1"), (APPEARANCE, "a1"), (REWEIGH, "w1")):
            table = rows.Table(fields=fields)
            table.append({"sheet": sheet, "line": 1, "number": number, "entry_key": "A", "batch": "b1"})
            tables.append(table)
        result = reopen(
            tables=tables,
            slips=[
                {
                    "entry_key": "A",
                    "batch": "b1",
                    "signature": "S",
                    "tag_number": "t1",
                    "appearance_number": "a1",
                    "reweigh_number": "w1",
                }
            ],
        )
        assert len(result.records) == 1
        assert result.records[0].signature == "S"

    def test_aliases_point_at_same_behaviour(self):
        import rows.rowfile as rowfile

        assert rowfile.reconcile is rowfile.reopen
        assert rowfile.reopen_pages is rowfile.reopen
        assert rowfile.restore_records is rowfile.restore
        assert rowfile.Occurrence is rowfile.Origin


class OriginalNumberAuthorityTestCase(unittest.TestCase):
    def test_page_line_copy_mismatch_resolves_by_original_number(self):
        # The retained page was copied with a different layout.  The original
        # number is still the physical identity and must resolve to the row.
        tag = Page(TAG, "T9", [{"line": 4, "number": "t1", "entry_key": "A", "batch": "b1"}])
        appearance = Page(APPEARANCE, "L9", [{"line": 3, "number": "a1", "entry_key": "A", "batch": "b1"}])
        reweigh = Page(REWEIGH, "W9", [{"line": 5, "number": "w1", "entry_key": "A", "batch": "b1"}])
        slip = SignedSlip(
            "A",
            [
                SignedIdentity(TAG, page="T1", line=1, number="t1"),
                SignedIdentity(APPEARANCE, page="L1", line=1, number="a1"),
                SignedIdentity(REWEIGH, page="W1", line=1, number="w1"),
            ],
            batch="b1",
            signature="S",
        )
        result = reopen([tag, appearance, reweigh], slips=[slip])
        assert len(result.records) == 1
        record = result.records[0]
        assert record.origin_for(TAG).page == "T9"
        assert record.origin_for(TAG).line == 4
        assert record.number_for(TAG) == "t1"


class SameBatchIncrementalTestCase(unittest.TestCase):
    def test_two_same_batch_items_are_both_confirmed_incrementally(self):
        pages_a = (
            rows_for("T1", TAG, [{"entry_key": "A", "batch": "b1"}]),
            rows_for("L1", APPEARANCE, [{"entry_key": "A", "batch": "b1"}]),
            rows_for("W1", REWEIGH, [{"entry_key": "A", "batch": "b1"}]),
        )
        pages_b = (
            rows_for("T2", TAG, [{"entry_key": "A", "batch": "b1"}]),
            rows_for("L2", APPEARANCE, [{"entry_key": "A", "batch": "b1"}]),
            rows_for("W2", REWEIGH, [{"entry_key": "A", "batch": "b1"}]),
        )
        rowfile = RowFile()
        for page in pages_a:
            rowfile.add_page(page)
        slip_a = rowfile.add_slip(
            SignedSlip(
                "A",
                [identity(TAG, "T1", 1), identity(APPEARANCE, "L1", 1), identity(REWEIGH, "W1", 1)],
                batch="b1",
                signature="SIGN-1",
            )
        )
        rowfile.reconcile()
        assert len(rowfile.records()) == 1

        for page in pages_b:
            rowfile.add_page(page)
        rowfile.add_slip(
            SignedSlip(
                "A",
                [identity(TAG, "T2", 1), identity(APPEARANCE, "L2", 1), identity(REWEIGH, "W2", 1)],
                batch="b1",
                signature="SIGN-2",
            )
        )
        rowfile.reconcile()
        assert len(rowfile.records()) == 1
        assert rowfile.records()[0].signature == "SIGN-2"
        assert len(rowfile.all_records()) == 2


if __name__ == "__main__":
    unittest.main()
