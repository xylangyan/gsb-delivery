"""Unit tests for the dual-reader packaging layer."""
import json
import os
import random
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from edi_835_parser import packaging as pk  # noqa: E402


def seg(identifier, *values):
	return pk.Segment(identifier, tuple(
		pk.Token(tuple(value) if isinstance(value, tuple) else (value,),
				 isinstance(value, tuple))
		for value in values))


def volume(name, claims, header=None, isa=None):
	header = header or (
		seg('ST', '835', '0001'),
		seg('BPR', 'I', '10.00', 'C', 'CHK'),
		seg('TRN', '1', '1', '2'),
	)
	isa = isa or ('ISA', '00', '', '00', '', 'ZZ', 'SENDER', 'ZZ', 'RECEIVER',
				  '260101', '1200', '^', '00501', '000000001', '0', 'T', ':')
	occurrences = []
	for icn, body in claims:
		block = (seg('CLP', f'P-{icn}', '1', '10.00', '10.00', '0', '12', icn, '11'),) + tuple(body)
		occurrences.append(pk.Occurrence(icn, name, block, header, isa, pk.claim_digest(block)))
	return pk.Volume(name, occurrences)


def service(code='HC', qualifier='59430', charge='10.00', paid='10.00', units='1',
			second='HC:59430'):
	if isinstance(code, tuple):
		composite = code
	else:
		composite = (code, qualifier)
	return seg('SVC', composite, charge, paid, '', units, second)


def reopen_legacy(path):
	sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
	import legacy_oracle
	with open(path) as handle:
		text = handle.read()
	return [legacy_oracle.project(part) for part in text.split('~') if part.strip()]


def test_allowance_defaults_are_per_segment():
	policy = pk.normalise_allowance(None)
	assert pk.allowance_for(policy, 'REF') == pk.Allowance(1, 0)
	assert pk.allowance_for(policy, 'SVC') == pk.Allowance(0, 1)
	assert pk.allowance_for(policy, 'CLP') == pk.Allowance(0, 0)


def test_literal_component_in_modifier_uses_intrinsic_separator():
	body = [seg('SVC', ('HC', '1:2'), '10.00', '10.00', '', '1', ('HC', '1'))]
	occurrence = volume('v', [('1', body)]).occurrences[0]
	options = {str(choice): body_extras for choice, _, body_extras in
			   pk.occurrence_options(occurrence, pk.normalise_allowance(None))}
	star_hat = [choice for choice, _, _ in pk.occurrence_options(
		occurrence, pk.normalise_allowance(None)) if choice.element == '*' and
		choice.component == '^']
	assert star_hat
	assert all(item.total() == 0 for item in options[str(star_hat[0])])


def test_literal_pipe_in_reference_forces_star_with_no_padding():
	body = [service(), seg('REF', '6R', 'A|B')]
	occurrence = volume('v', [('1', body)]).occurrences[0]
	choices = {str(choice) for choice, _, _ in
			   pk.occurrence_options(occurrence, pk.normalise_allowance(None))}
	assert all(choice.startswith("element='*'") for choice in choices)
	assert len(choices) == 4


def test_literal_star_reference_keeps_pipe_contract_with_no_padding():
	body = [service(), seg('REF', '6R', 'A*')]
	occurrence = volume('v', [('1', body)]).occurrences[0]
	options = [item for item in pk.occurrence_options(occurrence,
													  pk.normalise_allowance(None))
			   if item[0].element == '|']
	assert options
	for _, header_extras, body_extras in options:
		assert sum(item.total() for item in body_extras) == 0


def test_unreadable_literal_blocks_and_reports_real_legacy_read():
	body = [service(), seg('REF', '6R', 'A*B|C')]
	occurrence = volume('v', [('1', body)]).occurrences[0]
	assert pk.occurrence_options(occurrence, pk.normalise_allowance(None)) == []
	blocker = pk.explain_blocker(occurrence, pk.normalise_allowance(None))
	assert blocker.identifier == 'REF'
	assert blocker.legacy_fields == ('REF', '6R', 'A', 'B|C')
	assert 'legacy read produced' in str(blocker)


def test_extra_component_is_counted_only_on_svc():
	# the modifier 'A>B' contains '>' so under a '<' contract the legacy
	# component guess would otherwise land on '>' and needs one trailing
	# component before the composite keeps pointing at '<'.
	body = [seg('SVC', ('HC', 'A>B'), '10.00', '10.00', '', '1', ('HC', '1'))]
	occurrence = volume('v', [('1', body)]).occurrences[0]
	options = list(pk.occurrence_options(occurrence, pk.normalise_allowance(None)))
	table = {choice: body_extras for choice, _, body_extras in options}
	svc_extras = table[pk.DelimiterChoice('*', '^')][1]
	assert svc_extras.components == 0

	extras = table[pk.DelimiterChoice('*', '<')][1]
	assert extras.components == 1
	rendered = pk.render_segment(occurrence.segments[1],
								 pk.DelimiterChoice('*', '<'),
								 pk.Extras(fields=0, components=1))
	assert rendered == 'SVC*HC<A>B<*10.00*10.00**1*HC<1'


def test_minimum_packages_one_per_contract():
	colon = volume('colon', [('C1', [service(qualifier='A:B')])])
	star = volume('star', [('S1', [service(), seg('REF', '6R', 'A*B')])])
	plan = pk.plan_packages([colon, star])
	assert plan.complete
	assert plan.package_count == 1
	for package in plan.packages:
		assert len(package.occurrences) == 2


def test_two_packages_when_contracts_cannot_meet():
	left = volume('left', [('L1', [seg('SVC', ('HC', 'A*B'), '10.00', '10.00', '', '1',
									 ('HC', '1'))])])
	right = volume('right', [('R1', [seg('SVC', ('HC', 'A|B'), '10.00', '10.00', '', '1',
									  ('HC', '1'))])])
	plan = pk.plan_packages([left, right])
	assert plan.complete
	assert plan.package_count >= 2


def test_tiebreak_prefers_fewer_components_then_fewer_fields():
	policy = pk.normalise_allowance({'SVC': pk.Allowance(0, 2),
									 'REF': pk.Allowance(2, 0)})
	# P1 can only stay on the legacy reader with a '^' composite by adding
	# one empty component; P2 can only stay on it with '*' by adding one
	# empty element.  A single package carrying both costs 1 component + 1
	# field, which is the unique minimum.
	first = [seg('SVC', ('HC', 'A:B:C'), '10.00', '10.00', '', '1', 'HC:1')]
	second = [seg('SVC', ('HC', '59430'), '10.00', '10.00', '', '1', 'HC:1'),
			  seg('REF', '6R', 'X|Y|Z')]
	vol = volume('tie', [('P1', first), ('P2', second)])
	plan = pk.plan_packages([vol], allowance=policy)
	assert plan.package_count == 1
	assert plan.surplus_components == 1
	assert plan.surplus_fields == 1

	# With no component licence the first claim is genuinely blocked and
	# must be reported rather than padded.
	strict = pk.plan_packages([vol], allowance={'SVC': pk.Allowance(0, 0),
												'REF': pk.Allowance(2, 0)})
	assert not strict.complete
	assert strict.blockers


def test_duplicate_icn_identical_content_is_merged_without_new_package():
	body = [service(), seg('REF', '6R', 'R1')]
	vol = volume('v', [('D1', body), ('D1', body)])
	plan = pk.plan_packages([vol])
	assert plan.complete
	assert len(plan.duplicates) == 1
	assert plan.package_count == 1
	assert len(plan.occurrences) == 1


def test_duplicate_icn_different_content_blocks():
	vol = volume('v', [('D1', [service()]), ('D1', [service(paid='5.00')])])
	plan = pk.plan_packages([vol])
	assert not plan.complete
	assert plan.blockers


def test_signed_conflict_never_republishes_away():
	ledger = pk.SignatureLedger()
	vol = volume('v', [('S1', [service()])])
	plan = pk.plan_packages([vol])
	data = pk.build_package(plan.packages[0], control=1)
	ledger.publish(data, 'v', allowance=None)
	changed = volume('changed', [('S1', [service(paid='5.00')])])
	second = pk.plan_packages([changed], signed=ledger)
	assert not second.complete
	changed_data = pk.build_package(pk.plan_packages([changed]).packages[0], control=2)
	with pytest.raises(pk.SignatureConflict):
		ledger.publish(changed_data, 'v')
	assert len(ledger) == 1


def test_revision_audit_keeps_valid_and_flags_excess():
	ledger = pk.SignatureLedger()
	vol = volume('v', [('S1', [seg('SVC', ('HC', 'A>B'), '10.00', '10.00', '', '1',
								 ('HC', '1'))])])
	occurrence = vol.occurrences[0]
	options = [item for item in pk.occurrence_options(occurrence, pk.normalise_allowance(
		{'SVC': pk.Allowance(0, 1)})) if item[0] == pk.DelimiterChoice('*', '<')]
	assert options
	choice, header_extras, body_extras = options[0]
	package = pk.PackagePlan(choice, [occurrence], occurrence.header,
							 header_extras, [body_extras])
	data = pk.build_package(package, control=1)
	ledger.publish(data, 'v', allowance={'SVC': pk.Allowance(0, 1)})
	report = ledger.revise('v', {'SVC': pk.Allowance(0, 0)})
	assert len(report.entries) == 1
	assert not report.entries[0].valid


def test_emitted_package_reopens_under_both_readers(tmp_path):
	vol = pk.read_volume(os.path.join(os.path.dirname(os.path.abspath(__file__)),
									 'test_edi_835_files', 'united_healthcare_legacy_sample.txt'))
	plan = pk.plan_packages([vol])
	paths = pk.emit_packages(plan, str(tmp_path), prefix='u')
	assert len(paths) == 1
	manifest = json.load(open(os.path.join(str(tmp_path), 'u-manifest.json')))
	assert manifest['packages'][0]['claims'] == 2
	legacy = reopen_legacy(paths[0])
	assert any(record[0] == 'SVC' for record in legacy)


def test_cross_volume_duplicate_matches_signed_bytes(tmp_path):
	ledger = pk.SignatureLedger()
	body = [service(), seg('REF', '6R', 'R1')]
	first = volume('one', [('P1', body)])
	data = pk.build_package(pk.plan_packages([first]).packages[0], control=1)
	signature = ledger.publish(data, 'one')
	second = volume('two', [('P1', body)])
	plan = pk.plan_packages([second], signed=ledger)
	assert plan.complete or plan.already_signed
	assert plan.already_signed
	assert plan.already_signed[0]['signature'] == signature.key
	assert plan.package_count == 0


def test_many_claims_plan_is_stable_and_compact():
	rng = random.Random(7)
	claims = []
	for index in range(300):
		body = [service(qualifier=f'{index:04d}'),
				seg('REF', '6R', f'R{index:04d}')]
		claims.append((f'ICN{index:04d}', body))
	claims.append(claims[10])
	vol = volume('many', claims)
	plan = pk.plan_packages([vol])
	assert plan.complete
	assert len(plan.duplicates) >= 1
	assert plan.package_count >= 1
