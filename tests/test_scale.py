"""Memory-bound and revision-audit tests."""
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

sys.path.insert(0, os.path.join(BASE, 'tests'))
from test_packaging import seg, service, volume  # noqa: E402

sys.path.insert(0, BASE)
from edi_835_parser import packaging as pk  # noqa: E402


def large_volume(claims=600):
	items = []
	for index in range(claims):
		if index % 11 == 0 and index > 40:
			# Republish an earlier occurrence byte-for-byte under the same ICN.
			base = index - 3
			items.append((f'NEW{base:04d}', [
				seg('SVC', ('HC', f'NEW{base:04d}'), '10.00', '10.00', '', '1', 'HC:59430'),
				seg('REF', '6R', f'R{base:04d}'),
			]))
		else:
			items.append((f'NEW{index:04d}', [
				seg('SVC', ('HC', f'NEW{index:04d}'), '10.00', '10.00', '', '1', 'HC:59430'),
				seg('REF', '6R', f'R{index:04d}'),
			]))
	return volume('scale', items)


def test_peak_memory_stays_under_96_mib(tmp_path):
	vol = large_volume(600)
	plan = pk.plan_packages([vol])
	data = pk.build_package(plan.packages[0], control=1)
	path = tmp_path / 'scale.835'
	path.write_bytes(data)

	from memory_probe import measure
	result = measure(BASE, str(path))
	extra = result['peak_bytes'] - result['baseline_bytes']
	assert extra / 1024 ** 2 <= 96, f'extra peak memory was {extra / 1024 ** 2:.1f} MiB'
	assert result['complete']
	assert result['claims'] >= 500


def test_hundreds_of_interleaved_claims_and_duplicates():
	vol = large_volume(420)
	plan = pk.plan_packages([vol])
	assert plan.complete
	assert plan.package_count >= 1
	assert len(plan.duplicates) >= 10
	assert len(plan.occurrences) == len(vol.occurrences) - len(plan.duplicates)
	for package in plan.packages:
		data = pk.build_package(package, control=1)
		assert pk.verify_dual(data).ok
		assert pk.verify_claims(data, package.occurrences).ok


def test_revision_audit_identifies_exact_signature_set():
	ledger = pk.SignatureLedger()
	with_extra = volume('revision', [('R1', [seg('SVC', ('HC', 'A>B'), '10.00', '10.00',
												  '', '1', ('HC', '1'))])])
	plain = volume('revision', [('R2', [service()])])

	occurrence = with_extra.occurrences[0]
	options = [item for item in pk.occurrence_options(occurrence, pk.normalise_allowance(
		{'SVC': pk.Allowance(0, 1)})) if item[0] == pk.DelimiterChoice('*', '<')]
	choice, header_extras, body_extras = options[0]
	needs_component = pk.PackagePlan(choice, [occurrence], occurrence.header,
									 header_extras, [body_extras])
	first = pk.build_package(needs_component, control=1)
	second = pk.build_package(pk.plan_packages([plain]).packages[0], control=2)
	ledger.publish(first, 'revision', allowance={'SVC': pk.Allowance(0, 1)})
	ledger.publish(second, 'revision', allowance={'SVC': pk.Allowance(0, 1)})

	report = ledger.revise('revision', {'SVC': pk.Allowance(0, 0)})
	assert len(report.entries) == 2
	valid = {entry.key for entry in report.entries if entry.valid}
	invalid = {entry.key for entry in report.entries if not entry.valid}
	assert invalid
	for signature in ledger.signatures():
		assert signature.key in valid | invalid
	assert len(valid | invalid) == len(ledger)
