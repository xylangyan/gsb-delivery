"""Build the real small packages shipped as acceptance examples.

Run with ``python -m tests.acceptance`` (or ``python tests/acceptance.py``).
The script writes packages under ``examples/dual-reader`` and prints the
plan report.  Every emitted package is reopened by the source-contract reader
and by the untouched legacy reader before it is returned.
"""
import json
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from edi_835_parser import packaging as pk  # noqa: E402

OUT = os.path.join(BASE, 'examples', 'dual-reader')


def _seg(identifier, *values):
	return pk.Segment(identifier, tuple(
		pk.Token(tuple(value) if isinstance(value, tuple) else (value,),
				 isinstance(value, tuple))
		for value in values))


def _volume(name, claims):
	header = (
		_seg('ST', '835', '000001'),
		_seg('BPR', 'I', '10.00', 'C', 'CHK'),
		_seg('TRN', '1', 'ACCEPT001', 'ACCEPT002'),
		_seg('DTM', '405', '20260101'),
		_seg('N1', 'PR', 'ACCEPTANCE PAYER'),
		_seg('N1', 'PE', 'ACCEPTANCE PROVIDER'),
	)
	isa = ('ISA', '00', '', '00', '', 'ZZ', 'ACCEPTOR       ', 'ZZ', 'SUBMITTER      ',
		   '260101', '1200', '^', '00501', '000000001', '0', 'T', ':')
	occurrences = []
	for icn, marker, body in claims:
		block = (_seg('CLP', marker, '1', '10.00', '10.00', '0', '12', icn, '11'),) + tuple(body)
		occurrences.append(pk.Occurrence(icn, name, block, header, isa, pk.claim_digest(block)))
	return pk.Volume(name, occurrences)


def _service(composite, modifier='59430', reference='R0001', charge='10.00', paid='10.00'):
	code = tuple(composite) if isinstance(composite, tuple) else (composite, modifier)
	return [
		_seg('SVC', code, charge, paid, '', '1', 'HC:59430'),
		_seg('DTM', '472', '20251201'),
		_seg('REF', '6R', reference),
	]


def main():
	# Volume A: two claims under a star contract, including a three-part
	# service identifier.
	volume_a = _volume('volume-a', [
		('ICN-A1', 'ACCT-A1', _service(('HC', '59430'), reference='R-A1')),
		('ICN-A2', 'ACCT-A2', _service(('HC', 'AUTH', '59430'), reference='R-A2')),
	])

	# Volume B: republishes ICN-A1 with identical bytes, then adds a claim
	# whose reference contains '*'.  A star contract would split that value
	# on the source reader, so the package moves to a pipe contract.
	volume_b = _volume('volume-b', [
		('ICN-A1', 'ACCT-A1', _service(('HC', '59430'), reference='R-A1')),
		('ICN-B1', 'ACCT-B1', _service(('HC', '59430'), reference='R-B1*C')),
		('ICN-B2', 'ACCT-B2', _service(('HC', '59430'), reference='R-B2:SUFFIX')),
	])

	ledger_a = pk.SignatureLedger()
	plan_a = pk.plan_packages([volume_a])
	for path in pk.emit_packages(plan_a, OUT, prefix='volume-a'):
		with open(path, 'rb') as handle:
			ledger_a.publish(handle.read(), 'volume-a')

	plan_b = pk.plan_packages([volume_b], signed=ledger_a)
	report_b = {
		'complete': plan_b.complete,
		'packages': plan_b.package_count,
		'duplicates': plan_b.duplicates,
		'already_signed': plan_b.already_signed,
		'blockers': [str(item) for item in plan_b.blockers],
	}
	paths = pk.emit_packages(plan_b, OUT, prefix='volume-b')

	report = {
		'volume-a': {'packages': plan_a.package_count,
					 'claims': len(plan_a.occurrences),
					 'empty_components': plan_a.surplus_components,
					 'empty_fields': plan_a.surplus_fields},
		'volume-b': report_b,
		'files': sorted(name for name in os.listdir(OUT) if name != 'acceptance.json'),
	}
	all_paths = [path for path in paths if path]
	with open(os.path.join(OUT, 'acceptance.json'), 'w') as handle:
		json.dump(report, handle, indent=2, sort_keys=True)
	print(json.dumps(report, indent=2, sort_keys=True))
	return 0


if __name__ == '__main__':
	sys.exit(main())
