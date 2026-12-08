from edi_835_parser.transaction_set.transaction_set import TransactionSet

import legacy_oracle


def _reopen(path):
	return TransactionSet.build(path)


def test_legacy_split_segment_is_unchanged():
	import edi_835_parser.segments.utilities as utilities

	assert utilities.split_segment('N3*BOX') == legacy_oracle.split_segment('N3*BOX')
	assert utilities.split_segment('N3|BOX') == legacy_oracle.split_segment('N3|BOX')
	assert utilities.split_segment('REF*6R*A|B') == legacy_oracle.split_segment('REF*6R*A|B')


def test_legacy_component_guess_is_unchanged():
	import edi_835_parser.elements.utilities as utilities

	for composite in ('HC:1', 'HC^1', 'HC>A:B', 'HC<A:B'):
		counts = {char: composite.count(char) for char in '^:><'}
		assert utilities._identify_delim(composite) == max(counts, key=counts.get)


def test_samples_unchanged_under_legacy_reader():
	import os
	base = os.path.dirname(os.path.abspath(__file__))
	for name in ('blue_cross_nc_sample.txt', 'emedny_sample.txt',
				 'united_healthcare_legacy_sample.txt'):
		path = os.path.join(base, 'test_edi_835_files', name)
		ts = _reopen(path)
		with open(path) as handle:
			text = handle.read()
		raw = [part for part in text.split('~') if part.strip()]
		for claim in ts.claims:
			for service in claim.services:
				assert service.service.segment in raw


def test_strict_reopens_samples_same_content():
	import os
	from edi_835_parser import parse, parse_strict

	base = os.path.dirname(os.path.abspath(__file__))
	path = os.path.join(base, 'test_edi_835_files')
	legacy = parse(path)
	strict = parse_strict(path)

	assert len(legacy) == len(strict) == 3
	for left, right in zip(legacy, strict):
		assert len(left.claims) == len(right.claims)
		for a, b in zip(left.claims, right.claims):
			assert a.claim.icn == b.claim.icn
			assert a.claim.charge_amount == b.claim.charge_amount
			assert a.claim.paid_amount == b.claim.paid_amount
			assert len(a.services) == len(b.services)
			for sa, sb in zip(a.services, b.services):
				assert sa.service.code == sb.service.code
				assert sa.service.modifier == sb.service.modifier
				assert sa.service.charge_amount == sb.service.charge_amount
				assert sa.service.paid_amount == sb.service.paid_amount
				assert [(x.qualifier.code, x.value) for x in sa.references] == \
					[(x.qualifier.code, x.value) for x in sb.references]
