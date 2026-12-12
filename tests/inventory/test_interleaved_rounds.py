"""Regression sample: the incident receipt separately delivered before recovery.

Round A's C discrepancy is already delivered to the on-duty side while the
whole round A receipt is still outstanding. The duplicate round A receipt does
not cause a second withdrawal or correction, and the original errors and the
delivered sheet remain inspectable.

Round B's C order is R12 then R11; the new receipt corrects R11 from S11 to
S21 while B still times out. The recovered current list and the current
discrepancy sheet share the same version.
"""

from __future__ import annotations

from .model import (
    ACCEPTANCE_ROUND_A,
    ACCEPTANCE_ROUND_B,
    C_ORIGINAL,
    ROUND_A_ERRORS,
    ROUND_B_POSITIONS,
    Disposition,
    apply_rounds,
    build_round_a_discrepancy,
    positions_of,
)


def describe_round_a_acceptance():
    def accepts_the_two_c_lines_in_positions_zero_and_one():
        positions = positions_of(ACCEPTANCE_ROUND_A, "A-RUN-001")
        assert positions == {"R11": 0, "R12": 1}

    def identifies_the_lines_before_casting_them_to_list_indexes():
        # The receipt returns only SKUs, so line numbers come from the round's
        # acceptance list, not from the returned list positions.
        original_sku_by_line = {item.line_no: item.sku for item in C_ORIGINAL}
        positions = positions_of(ACCEPTANCE_ROUND_A, "A-RUN-001")
        assert {
            position: original_sku_by_line[line_no]
            for line_no, position in positions.items()
        } == {0: "S11", 1: "S12"}


def describe_round_a_discrepancy():
    def confirms_a_is_a_withdrawal():
        sheet = build_round_a_discrepancy()
        response = sheet.by_alias("A")
        assert response.disposition is Disposition.WITHDRAWAL_CONFIRMED
        assert response.complete is True
        assert response.rows == ()

    def keeps_b_and_marks_the_whole_column_incomplete():
        sheet = build_round_a_discrepancy()
        response = sheet.by_alias("B")
        assert response.disposition is Disposition.RETAINED_INCOMPLETE
        assert response.complete is False
        assert response.rows == ()

    def itemizes_c_with_replenishment_and_a_note_correction():
        sheet = build_round_a_discrepancy()
        rows = sheet.rows_for("C")
        assert [row.line_no for row in rows] == ["R11", "R12"]
        assert rows[0].change == "pending_replenishment"
        assert rows[1].field_name == "note"
        assert rows[1].before == "手工核对"
        assert rows[1].after is None

    def keeps_the_alias_and_index_pairs_inspectable():
        for error in ROUND_A_ERRORS:
            assert error.alias in {"B", "C"}
            assert error.index == 0
            assert error.field_name == "sku"

    def differs_from_the_legacy_all_withdrawn_sheet():
        sheet = build_round_a_discrepancy()
        assert sheet.by_alias("A").disposition is Disposition.WITHDRAWAL_CONFIRMED
        assert sheet.by_alias("B").disposition is Disposition.RETAINED_INCOMPLETE
        assert sheet.by_alias("C").disposition is Disposition.ITEMIZED


def describe_interleaved_rounds():
    def keeps_round_a_errors_replayable():
        state, round_a_record, _delivered, _b_record, _b_sheet = apply_rounds()
        assert state.receipts["A-RUN-001"] is round_a_record
        assert round_a_record.errors == ROUND_A_ERRORS

    def delivers_round_a_c_before_the_whole_receipt_is_submitted():
        state, round_a_record, delivered, _b_record, _b_sheet = apply_rounds()
        assert round_a_record.submitted is False
        assert delivered in state.sent_sheets

    def round_b_accepts_r12_first_and_r11_second():
        assert positions_of(ACCEPTANCE_ROUND_B, "B-RUN-002") == {"R12": 0, "R11": 1}
        assert ROUND_B_POSITIONS == (0, 1)

    def corrections_round_b_r11_from_s11_to_s21():
        state, _a_record, _delivered, b_record, b_sheet = apply_rounds()
        assert state.current_c["R11"].sku == "S21"
        assert b_sheet.rows_for("C")[0].before == "S11"
        assert b_sheet.rows_for("C")[0].after == "S21"
        assert b_record.published_list is not None

    def keeps_b_original_valid_goods_on_timeout():
        _state, _a_record, _delivered, b_record, b_sheet = apply_rounds()
        assert b_record.published_list is not None
        assert b_record.published_list["B"] is None
        assert b_sheet.by_alias("B").disposition is Disposition.RETAINED_INCOMPLETE

    def publishes_list_and_sheet_at_the_same_version():
        state, _a_record, _delivered, _b_record, b_sheet = apply_rounds()
        assert state.version == 2
        assert b_sheet.version == 2
        assert state.current_sheet is b_sheet

    def duplicate_round_a_receipt_is_a_no_op():
        state = apply_rounds()[0]
        duplicate = state.receipts["A-RUN-001"]
        before_version = state.version
        before_withdrawals = state.withdrawal_confirmations
        before_corrections = state.corrections
        assert state.record_round_a(duplicate, build_round_a_discrepancy()) is False
        assert state.version == before_version
        assert state.withdrawal_confirmations == before_withdrawals
        assert state.corrections == before_corrections

    def duplicate_round_a_receipt_keeps_the_sent_sheet_and_error_record():
        state = apply_rounds()[0]
        assert state.sent_sheets
        assert state.receipts["A-RUN-001"].errors == ROUND_A_ERRORS
        delivered = state.sent_sheets[0]
        assert delivered.by_alias("C").disposition is Disposition.ITEMIZED
