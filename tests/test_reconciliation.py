import os
from decimal import Decimal

import pytest

from edi_835_parser import parse, reconcile_adjustments
from edi_835_parser.reconciliation.manifest import Locator, load_summaries
from edi_835_parser.reconciliation.models import (
	STATUS_AMBIGUOUS,
	STATUS_HELD,
	STATUS_INDEPENDENT,
	STATUS_POSTED,
	STATUS_SUMMARY,
	STATUS_UNCOVERED,
)
from edi_835_parser.reconciliation.scanner import parse_cas_groups

current_path = os.path.dirname(os.path.abspath(__file__))
fixture_path = current_path + '/test_edi_835_files/reconciliation'
sample_835 = fixture_path + '/sample_835.txt'
summary_v1 = fixture_path + '/summary_v1.csv'
summary_v2 = fixture_path + '/summary_v2.csv'


def line_by_locator(result, segment_index, group_index=1):
	matches = [
		line
		for line in result.lines
		if line.segment_index == segment_index and line.group_index == group_index
	]
	assert len(matches) == 1
	return matches[0]


def test_scanner_indexes_claim_and_service_levels():
	groups = parse_cas_groups(sample_835)

	claim_groups = [group for group in groups if group.level == 'claim']
	service_groups = [group for group in groups if group.level == 'service']

	assert [(group.segment_index, group.group_index) for group in claim_groups] == [
		(11, 1), (12, 1), (13, 1), (14, 1)
	]
	assert all(group.quantity is None for group in groups)
	assert all(group.claim_index == 0 for group in groups)

	# a and b are the two groups of one CAS segment
	first_service_cas = [group for group in service_groups if group.segment_index == 16]
	assert [(group.group_index, group.amount, group.service_index) for group in first_service_cas] == [
		(1, 2, 0), (2, 2, 0)
	]
	# service index advances per SVC and resets per claim
	assert [group.service_index for group in service_groups] == [0, 0, 1, 2, 3, 4, 5]


def test_scanner_counts_non_empty_segments_and_optional_quantity(tmp_path):
	path = tmp_path / 'multi_group.txt'
	path.write_text(
		'ISA*x~\n\n'
		'~   ~'
		'CLP*CLAIM*1*10*5~\n'
		'CAS*CO*45*1.5*2*PR*2*3~\n'
		'SVC*HC:1*10*8~'
		'CAS*CO*45*0.1**CO*45*0.2~'
		'SE*3*1~'
	)
	groups = parse_cas_groups(str(path))

	assert [(group.segment_index, group.group_index) for group in groups] == [
		(3, 1), (3, 2), (5, 1), (5, 2)
	]
	assert groups[0].level == 'claim'
	assert groups[0].quantity == 2
	assert groups[1].quantity is None
	assert groups[2].level == 'service'
	assert groups[2].quantity is None
	assert groups[3].service_index == 0


def test_manifest_loads_grouped_rows_and_json(tmp_path):
	csv_path = tmp_path / 'sheet.csv'
	csv_path.write_text(
		'summary_segment,summary_group,amount,candidate_segment,candidate_group\n'
		'11,1,4.00,16,1\n'
		'11,1,,16,2\n'
		'12,1,,18,1\n'
	)
	summaries = load_summaries(str(csv_path))
	assert [summary.locator for summary in summaries] == [Locator(11, 1), Locator(12, 1)]
	assert summaries[0].amount.__float__() == 4.0
	assert summaries[1].amount is None
	assert summaries[0].candidates == [Locator(16, 1), Locator(16, 2)]

	json_path = tmp_path / 'sheet.json'
	json_path.write_text(
		'[{"segment": 11, "group": 1, "candidates": [{"segment": 16, "group": 1}]}]'
	)
	json_summaries = load_summaries(str(json_path))
	assert json_summaries[0].locator == Locator(11, 1)
	assert json_summaries[0].candidates == [Locator(16, 1)]


def test_v1_bookable_amount_and_line_statuses():
	result = reconcile_adjustments(sample_835, summary_v1)

	assert result.bookable_amount().__float__() == 22.00

	# claim-level summaries are provenance only; the unlisted claim CAS is independent
	assert line_by_locator(result, 11).status == STATUS_SUMMARY
	assert line_by_locator(result, 12).status == STATUS_SUMMARY
	assert line_by_locator(result, 13).status == STATUS_SUMMARY
	assert not line_by_locator(result, 11).bookable
	independent_claim = line_by_locator(result, 14)
	assert independent_claim.status == STATUS_INDEPENDENT
	assert independent_claim.bookable

	# a can only go to C, e can only go to B
	a = line_by_locator(result, 16)
	assert a.status == STATUS_POSTED
	assert a.possible_summaries == [Locator(13, 1)]
	assert not a.may_be_uncovered

	e = line_by_locator(result, 22)
	assert e.status == STATUS_POSTED
	assert e.possible_summaries == [Locator(12, 1)]

	# b, c, d each have two feasible destinations
	for segment_index in (16, 18, 20):
		group_index = 2 if segment_index == 16 else 1
		line = line_by_locator(result, segment_index, group_index)
		assert line.status == STATUS_AMBIGUOUS
		assert line.possible_summaries == [Locator(11, 1), Locator(12, 1)]
		assert not line.may_be_uncovered

	# f, g are never candidates and keep their own booking provenance
	assert line_by_locator(result, 24).status == STATUS_INDEPENDENT
	assert line_by_locator(result, 26).status == STATUS_INDEPENDENT
	assert result.held_reports == []


def test_witness_proves_one_simultaneous_allocation_per_query():
	result = reconcile_adjustments(sample_835, summary_v1)

	voucher = result.witness(16, 1, 13, 1)
	covered = []
	by_summary = {}
	for entry in voucher.entries:
		covered.append(entry.service)
		assert entry.service_segment.startswith('CAS')
		by_summary.setdefault(entry.summary, []).append(entry)
	# every service appears once and every summary is fully and exactly funded
	assert len(covered) == len(set(covered))
	for summary_locator, entries in by_summary.items():
		assert sum((entry.service_amount for entry in entries), Decimal('0')) \
			== entries[0].summary_amount

	# ambiguous b has vouchers for both destinations
	assert result.witness(16, 2, 11, 1) is not None
	assert result.witness(16, 2, 12, 1) is not None

	# b is always covered, so an uncovered voucher does not exist
	with pytest.raises(ValueError):
		result.witness(16, 2)

	# one voucher for the whole component is available without naming an item
	component_voucher = result.allocation_voucher(0)
	assert {entry.summary for entry in component_voucher.entries} == {
		Locator(11, 1), Locator(12, 1), Locator(13, 1)
	}


def test_item_that_may_remain_uncovered(tmp_path):
	edi_path = tmp_path / 'uncovered.txt'
	edi_path.write_text(
		'CLP*CLAIM*1*10*5~'
		'CAS*CO*45*4~'
		'SVC*HC:1*10*8~CAS*CO*45*2~'
		'SVC*HC:2*10*8~CAS*CO*45*2~'
		'SVC*HC:3*10*8~CAS*CO*45*2~'
		'SE*4*1~'
	)
	sheet_path = tmp_path / 'sheet.csv'
	sheet_path.write_text(
		'summary_segment,summary_group,candidate_segment,candidate_group\n'
		'2,1,4,1\n'
		'2,1,6,1\n'
		'2,1,8,1\n'
	)
	result = reconcile_adjustments(str(edi_path), str(sheet_path))
	first = line_by_locator(result, 4)
	assert first.status == STATUS_UNCOVERED
	assert first.possible_summaries == [Locator(2, 1)]
	assert first.may_be_uncovered

	covered_voucher = result.witness(4, 1, 2, 1)
	assert Locator(4, 1) in [entry.service for entry in covered_voucher.entries]

	uncovered_voucher = result.witness(4, 1)
	assert Locator(4, 1) in uncovered_voucher.uncovered_services
	assert Locator(4, 1) not in [entry.service for entry in uncovered_voucher.entries]


def test_v2_holds_conflicting_component_and_books_the_rest():
	result = reconcile_adjustments(sample_835, summary_v2)

	assert result.bookable_amount().__float__() == 11.00
	assert len(result.held_reports) == 1
	report = result.held_reports[0]

	assert [item.locator for item in report.summaries] == [
		Locator(11, 1), Locator(12, 1), Locator(13, 1)
	]
	held_services = [item.locator for item in report.service_items]
	assert held_services == [
		Locator(16, 1), Locator(16, 2), Locator(18, 1), Locator(20, 1), Locator(24, 1)
	]
	assert all(item.raw_segment.startswith('CAS') for item in report.service_items)

	for locator in held_services:
		line = line_by_locator(result, locator.segment_index, locator.group_index)
		assert line.status == STATUS_HELD
		assert not line.bookable

	# e, g and the independent claim-level adjustment still book
	assert line_by_locator(result, 22).status == STATUS_INDEPENDENT
	assert line_by_locator(result, 26).status == STATUS_INDEPENDENT
	assert line_by_locator(result, 14).status == STATUS_INDEPENDENT

	with pytest.raises(ValueError):
		result.witness(16, 1, 13, 1)
	with pytest.raises(ValueError):
		result.allocation_voucher(0)


def test_decimal_amounts_are_checked_exactly(tmp_path):
	edi_path = tmp_path / 'decimal.txt'
	edi_path.write_text(
		'CLP*CLAIM*1*10*5~'
		'CAS*CO*45*0.3~'
		'SVC*HC:1*10*8~CAS*CO*45*0.1~'
		'SVC*HC:2*10*8~CAS*CO*45*0.2~'
		'SE*3*1~'
	)
	sheet_path = tmp_path / 'sheet.csv'
	sheet_path.write_text(
		'summary_segment,summary_group,candidate_segment,candidate_group\n'
		'2,1,4,1\n'
		'2,1,6,1\n'
	)
	result = reconcile_adjustments(str(edi_path), str(sheet_path))
	assert result.bookable_amount() == Decimal('0.3')
	assert line_by_locator(result, 4).status == STATUS_POSTED


def test_separate_claims_are_independent_components(tmp_path):
	edi_path = tmp_path / 'two_claims.txt'
	edi_path.write_text(
		'CLP*CLAIM1*1*10*5~'
		'CAS*CO*45*2~'
		'SVC*HC:1*10*8~CAS*CO*45*2~'
		'CLP*CLAIM2*1*10*5~'
		'CAS*CO*45*99~'
		'SVC*HC:2*10*8~CAS*CO*45*2~'
		'SE*5*1~'
	)
	sheet_path = tmp_path / 'sheet.csv'
	sheet_path.write_text(
		'summary_segment,summary_group,candidate_segment,candidate_group\n'
		'2,1,4,1\n'
		'6,1,8,1\n'
	)
	result = reconcile_adjustments(str(edi_path), str(sheet_path))
	assert len(result.held_reports) == 1
	held = result.held_reports[0]
	assert [item.locator for item in held.summaries] == [Locator(6, 1)]
	assert [item.locator for item in held.service_items] == [Locator(8, 1)]
	# the other claim still books independently
	assert line_by_locator(result, 4).status == STATUS_POSTED
	assert result.bookable_amount() == Decimal('2')


def test_rejects_candidate_outside_claim_or_with_mismatched_codes(tmp_path):
	edi_path = tmp_path / 'invalid.txt'
	edi_path.write_text(
		'CLP*CLAIM1*1*10*5~'
		'CAS*CO*45*2~'
		'SVC*HC:1*10*8~CAS*PR*45*2~'
		'CLP*CLAIM2*1*10*5~'
		'CAS*CO*45*2~'
		'SVC*HC:2*10*8~CAS*CO*45*2~'
		'SE*6*1~'
	)

	cross_claim = tmp_path / 'cross_claim.csv'
	cross_claim.write_text(
		'summary_segment,summary_group,candidate_segment,candidate_group\n'
		'2,1,8,1\n'
	)
	with pytest.raises(ValueError, match='outside the CLP'):
		reconcile_adjustments(str(edi_path), str(cross_claim))

	mismatched_codes = tmp_path / 'bad_codes.csv'
	mismatched_codes.write_text(
		'summary_segment,summary_group,candidate_segment,candidate_group\n'
		'2,1,4,1\n'
	)
	with pytest.raises(ValueError, match='do not match summary codes'):
		reconcile_adjustments(str(edi_path), str(mismatched_codes))

	unknown = tmp_path / 'unknown.csv'
	unknown.write_text(
		'summary_segment,summary_group,candidate_segment,candidate_group\n'
		'99,1,4,1\n'
	)
	with pytest.raises(ValueError, match='not present in the 835'):
		reconcile_adjustments(str(edi_path), str(unknown))


def test_dataframe_output_includes_provenance_columns():
	result = reconcile_adjustments(sample_835, summary_v1)
	frame = result.to_dataframe()
	assert set(frame.columns) >= {
		'segment_index', 'group_index', 'level', 'group_code', 'reason_code',
		'amount', 'quantity', 'status', 'bookable', 'possible_summaries',
		'may_be_uncovered', 'raw_segment',
	}
	assert frame['amount'].sum().__float__() == 32.0

	held = reconcile_adjustments(sample_835, summary_v2)
	held_frame = held.held_to_dataframe()
	assert set(held_frame['kind']) == {'summary', 'service'}
	assert len(held_frame) == 8


def test_legacy_parse_output_is_unchanged():
	transaction_sets = parse(sample_835)
	frame = transaction_sets.to_dataframe()
	assert list(frame['icn']) == ['ICN1'] * 6
	assert frame['adj_0_amount'].tolist() == [2.0, 2.0, 2.0, 2.0, 3.0, 7.0]
