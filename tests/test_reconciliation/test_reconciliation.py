import pandas as pd
import pytest

from edi_835_parser import parse, reconcile
from edi_835_parser.reconciliation import DisputedSpan
from tests.test_reconciliation.fixtures import (
	b_without_0103,
	build_archive,
	first_group,
	seg,
	CRLF,
)


def test_verified_group_with_bad_se_is_reported_separately():
	text, _ = build_archive()
	result = reconcile(text)
	group = result.group('1')

	assert group.status == 'partial'
	assert [receipt.st_control for receipt in group.receipts] == ['0002']
	assert [item.st_control for item in group.bad_terminators] == ['0001']

	bad = group.bad_terminators[0]
	assert bad.se_control == '0001'
	assert bad.segment_count == 5
	assert bad.se01 == 8
	assert bad.bpr02 == '40.00'
	assert bad.transaction_range[0] == text.index('ST*835*0001')
	assert bad.transaction_range[1] == text.index('ST*835*0002')
	assert bad.se_start == text.index('SE*8*0001')
	assert group.constraints == []


def test_second_group_posts_only_the_undisputed_claim():
	text, spans = build_archive()
	result = reconcile(text, disputes=[spans['A'], spans['B']])
	group = result.group('2')

	assert [receipt.st_control for receipt in group.receipts] == ['0100']
	assert [item.st_controls for item in group.pending] == [
		('0101',),
		('0102',),
		('0103',),
	]
	assert group.status == 'partial'

	receipt_0100 = group.receipts[0]
	assert receipt_0100.bpr02 == '10.00'
	assert receipt_0100.payer == 'PAYER ONE'
	assert receipt_0100.clp01s == ('C100',)
	assert receipt_0100.st_range[0] < receipt_0100.se_range[0]


def test_pending_reports_differing_original_spans_and_outcomes():
	text, spans = build_archive()
	result = reconcile(text, disputes=[spans['A'], spans['B']])
	pending = {item.st_start: item for item in result.group('2').pending}

	item_0101 = pending[text.index('ST*835*0101')]
	assert item_0101.st_controls == ('0101',)
	assert {span.as_tuple() for span in item_0101.disputed_spans} == {
		(spans['A'][0], spans['A'][1]),
		(spans['B'][0], spans['B'][1]),
	}
	assert all(outcome.differing_fields for outcome in item_0101.outcomes)
	assert all(outcome.present for outcome in item_0101.outcomes)
	assert {outcome.receipt.se_range for outcome in item_0101.outcomes if outcome.receipt} == {
		(spans['A'][0], spans['A'][0] + len('SE*5*0101~')),
		(spans['B'][0], spans['B'][0] + len('SE*5*0101~')),
	}

	item_0102 = next(item for item in pending.values() if item.st_controls == ('0102',))
	assert {outcome.present for outcome in item_0102.outcomes} == {True, False}

	item_0103 = pending[text.index('ST*835*0103')]
	assert {outcome.present for outcome in item_0103.outcomes} == {True, False}


def test_confirmation_posts_0101_and_0102_and_drops_0103():
	text, spans = build_archive()
	first = reconcile(text, disputes=[spans['A'], spans['B']])

	a_start = spans['A'][0]
	a2 = spans['A'][3]
	confirmed = first.confirm([(a_start, a_start + len(a2), a2)])
	group = confirmed.group('2')

	assert group.status == 'posted'
	assert [(receipt.st_control, receipt.bpr02, receipt.clp01s) for receipt in group.receipts] == [
		('0100', '10.00', ('C100',)),
		('0101', '30.00', ('C101',)),
		('0102', '70.00', ('C102',)),
	]
	assert group.pending == []

	receipt_0101 = group.receipts[1]
	assert receipt_0101.payer == 'PAYER ONE'
	assert receipt_0101.st_range == (
		text.index('ST*835*0101'),
		text.index('ST*835*0101') + len('ST*835*0101~'),
	)
	assert receipt_0101.se_range == (
		spans['A'][0],
		spans['A'][0] + len('SE*5*0101~'),
	)

	receipt_0102 = group.receipts[2]
	assert spans['A'][0] <= receipt_0102.st_start < spans['A'][1]
	assert receipt_0102.se_range[1] > receipt_0102.se_range[0]


def test_confirmation_does_not_retroactively_change_0100():
	text, spans = build_archive()
	first = reconcile(text, disputes=[spans['A'], spans['B']])
	before = first.group('2').receipts[0]

	a_start = spans['A'][0]
	a2 = spans['A'][3]
	after = first.confirm([(a_start, a_start + len(a2), a2)]).group('2').receipts[0]

	assert before.signature() == after.signature()


def test_if_b_never_contained_0103_ge_count_forces_0101_and_0102():
	b1 = b_without_0103()
	text, spans = build_archive(second_b1=b1)
	assert len(b1) == len(spans['A'][2])

	result = reconcile(text, disputes=[spans['A'], spans['B']])
	group = result.group('2')

	assert group.status == 'posted'
	assert [receipt.st_control for receipt in group.receipts] == ['0100', '0101', '0102']
	assert group.pending == []
	assert result.sum_payments() == 135.0


def test_ge_count_conflict_when_no_spelling_can_match():
	text, spans = build_archive(second_b1=b_without_0103())
	# Claim 0103 exists nowhere, but this GE claims four transactions.
	text = text.replace('GE*3*2~', 'GE*4*2~')
	offset = text.index('GE*4*2~')

	result = reconcile(text, disputes=[spans['A'], spans['B']])
	group = result.group('2')

	assert group.status == 'unresolved'
	assert group.receipts == []
	assert group.constraints
	constraint = group.constraints[0]
	assert constraint.code == 'ge_count'
	assert constraint.expected == 4
	assert offset - 2 < group.byte_range[1]


def test_disputed_claim_amount_is_withheld():
	text, spans = build_archive()
	result = reconcile(text, disputes=[spans['A'], spans['B']])

	assert result.sum_payments() == 35.0
	assert result.count_claims() == 2

	for receipt in result.receipts:
		assert receipt.bpr02 is not None
		assert receipt.bpr_segment is not None
		assert receipt.payer_segment is not None


def test_receipt_carries_original_segments_and_ranges():
	text, spans = build_archive()
	result = reconcile(text, disputes=[spans['A'], spans['B']])
	receipt = result.group('2').receipts[0]

	assert [segment.identifier for segment in receipt.segments] == ['ST', 'BPR', 'N1', 'CLP', 'SE']
	for segment in receipt.segments:
		assert text[segment.start:segment.end] == segment.raw
		assert segment.raw.endswith('~')
	assert text[receipt.st_range[0]:receipt.st_range[1]] == 'ST*835*0100~'
	assert text[receipt.se_range[0]:receipt.se_range[1]] == 'SE*5*0100~'


def test_to_dataframe_lists_every_clp_including_claim_only_clps():
	text, spans = build_archive()
	receipt = reconcile(text, disputes=[spans['A'], spans['B']]).group('2').receipts[0]

	assert isinstance(receipt.clps[0].clp01, str)
	assert receipt.clp04s == ('10.00',)

	result = reconcile(text, disputes=[spans['A'], spans['B']])
	data = result.to_dataframe()
	assert set(data['st_control']) == {'0002', '0100'}


def test_disputed_span_inside_a_segment_and_crlf_or_lf_between_segments():
	text = first_group()
	# Claim 0001's payer name is 'PAYER ONE'; give two equal-length readings.
	start = text.index('PAYER ONE')
	a = 'PAYER ONE'
	b = 'PAYER TWO'
	end = start + len(a)
	assert len(a) == len(b)

	result = reconcile(text, disputes=[(start, end, a, b)])
	group = result.group('1')

	assert [receipt.st_control for receipt in group.receipts] == ['0002']
	assert [item.st_control for item in group.bad_terminators] == ['0001']
	assert group.bad_terminators[0].se_raw == 'SE*8*0001~'


def test_parse_dataframe_is_unchanged():
	path = 'tests/test_edi_835_files/blue_cross_nc_sample.txt'
	frame = parse(path).to_dataframe()
	assert isinstance(frame, pd.DataFrame)
	assert frame['paid_amount'].sum() == 1922.86


def test_overlapping_disputes_are_rejected():
	with pytest.raises(ValueError):
		reconcile(first_group(), disputes=[
			(10, 20, 'a' * 10, 'b' * 10),
			(19, 29, 'a' * 10, 'b' * 10),
		])


def test_disputed_span_must_fit_in_archive():
	with pytest.raises(ValueError):
		reconcile(first_group(), disputes=[(0, 10, 'a' * 10, 'b' * 10), (100000, 100010, 'a' * 10, 'b' * 10)])


def test_more_than_forty_disputes_posts_consistent_claims_quickly():
	claims = []
	for index in range(40):
		control = f'{index:04d}'
		amount = f'{index + 1}.00'
		claims.append(
			seg('ST', '835', control) + CRLF
			+ seg('BPR', 'I', amount, 'C', 'ACH') + CRLF
			+ seg('N1', 'PR', 'PAYER') + CRLF
			+ seg('CLP', f'C{index}', '1', amount, amount) + CRLF
			+ seg('SE', '5', control) + CRLF
		)

	text = (
		seg('GS', 'HP', 'S', 'R', '20260101', '1200', '1', 'X', '005010X221A1') + CRLF
		+ ''.join(claims)
		+ seg('GE', '40', '1') + CRLF
	)

	disputes = []
	for index in range(40):
		se = seg('SE', '5', f'{index:04d}')
		start = text.index(se)
		wrong = seg('SE', '5', '9999')
		disputes.append((start, start + len(se), se, wrong))

	result = reconcile(text, disputes=disputes)

	# Each claim's SE differs only in its control number, and both readings
	# are structurally valid.  The run must complete quickly and post all
	# 40 transactions without expanding the whole-group product.
	assert len(result.group('1').receipts) == 40
	assert result.group('1').pending == []


def test_receipt_with_no_clp_is_still_posted():
	text = (
		seg('GS', 'HP', 'S', 'R', '20260101', '1200', '1', 'X', '005010X221A1') + CRLF
		+ seg('ST', '835', '0300') + CRLF
		+ seg('BPR', 'I', '5.00', 'C', 'ACH') + CRLF
		+ seg('N1', 'PR', 'PAYER') + CRLF
		+ seg('SE', '4', '0300') + CRLF
		+ seg('GE', '1', '1') + CRLF
	)

	result = reconcile(text)
	group = result.group('1')

	assert group.status == 'posted'
	assert len(group.receipts) == 1
	receipt = group.receipts[0]
	assert receipt.bpr02 == '5.00'
	assert receipt.clps == ()
	assert receipt.clp01s == ()
	assert group.constraints == []


def test_bad_se_without_following_st_is_bounded_by_group_end():
	text = (
		seg('GS', 'HP', 'S', 'R', '20260101', '1200', '1', 'X', '005010X221A1') + CRLF
		+ seg('ST', '835', '0400') + CRLF
		+ seg('BPR', 'I', '5.00', 'C', 'ACH') + CRLF
		+ seg('SE', '9', '0400') + CRLF
		+ seg('GE', '1', '1') + CRLF
	)

	result = reconcile(text)
	group = result.group('1')

	assert group.status == 'pending'
	assert group.receipts == []
	assert len(group.bad_terminators) == 1
	bad = group.bad_terminators[0]
	assert bad.st_control == '0400'
	assert bad.se_raw == 'SE*9*0400~'
	assert bad.segment_count == 3
	assert bad.se01 == 9
	assert bad.transaction_range[0] == text.index('ST*835*0400')
	# The range ends after the bad SE; the group end is the next verified
	# boundary and contributes no bytes to the transaction.
	assert bad.transaction_range[1] == text.index('SE*9*0400~') + len('SE*9*0400~')


def test_claim_only_clps_are_each_listed():
	text = (
		seg('GS', 'HP', 'S', 'R', '20260101', '1200', '1', 'X', '005010X221A1') + CRLF
		+ seg('ST', '835', '0200') + CRLF
		+ seg('BPR', 'I', '100.00', 'C', 'ACH') + CRLF
		+ seg('N1', 'PR', 'PAYER') + CRLF
		+ seg('CLP', 'A', '1', '40.00', '40.00') + CRLF
		+ seg('CLP', 'B', '1', '30.00', '30.00') + CRLF
		+ seg('CLP', 'C', '1', '30.00', '30.00') + CRLF
		+ seg('SE', '7', '0200') + CRLF
		+ seg('GE', '1', '1') + CRLF
	)

	result = reconcile(text)
	receipt = result.group('1').receipts[0]

	assert receipt.clp01s == ('A', 'B', 'C')
	assert receipt.clp04s == ('40.00', '30.00', '30.00')
	assert result.count_claims() == 3
	assert result.sum_payments() == 100.0
	assert len(result.to_dataframe()) == 3


def test_pending_lists_absent_and_different_return_differences():
	text, spans = build_archive()
	result = reconcile(text, disputes=[spans['A'], spans['B']])
	pending = {item.st_controls: item for item in result.group('2').pending}

	item_0102 = pending[('0102',)]
	present = [outcome for outcome in item_0102.outcomes if outcome.present]
	absent = [outcome for outcome in item_0102.outcomes if not outcome.present]
	assert len(present) == 1
	assert len(absent) == 1
	assert present[0].receipt.bpr02 == '70.00'
	assert present[0].receipt.clp01s == ('C102',)
	assert 'presence' in present[0].differing_fields
	assert 'presence' in absent[0].differing_fields
	assert 'transaction would be absent' in absent[0].summary


def test_dispute_span_can_cross_a_segment_boundary():
	text, spans = build_archive()
	# The A reading starts mid-CLP and includes the SE plus the next ST.
	first = reconcile(text, disputes=[spans['A'], spans['B']])
	assert first.group('2').pending

	start, end, reading_a, reading_b = spans['A']
	# Trim the span by one byte at each end: it still cuts inside CLP/ST.
	trimmed = (start + 1, end - 1, reading_a[1:-1], reading_b[1:-1])
	second = reconcile(text, disputes=[trimmed, spans['B']])
	assert second.group('2').receipts[0].st_control == '0100'
