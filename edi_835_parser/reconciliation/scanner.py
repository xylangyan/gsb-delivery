from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import List, Optional


@dataclass(frozen=True)
class CasGroup:
	"""One (group code, reason code, amount, quantity) tuple inside a CAS segment."""

	segment_index: int
	group_index: int
	group_code: str
	reason_code: str
	amount: Decimal
	quantity: Optional[int]
	level: str
	claim_index: int
	service_index: Optional[int]
	raw_segment: str


def _split_elements(segment: str) -> List[str]:
	"""Split on the element separator used by the batch (``*`` here)."""
	asterisk_count = segment.count('*')
	pipe_count = segment.count('|')
	separator = '*' if asterisk_count >= pipe_count else '|'
	return segment.split(separator)


def _parse_amount(value: str) -> Decimal:
	try:
		return Decimal(value)
	except InvalidOperation:
		raise ValueError(f'invalid adjustment amount {value!r}')


def _parse_quantity(value: str) -> Optional[int]:
	if value == '':
		return None
	return int(value)


def parse_cas_groups(path: str) -> List[CasGroup]:
	"""Scan an 835 file and return every CAS group with its ledger location.

	Segment numbers count only non-empty (non-blank) segments from 1 in the
	order they appear in the file. Group numbers count the CAS groups inside
	one segment from 1. A CAS before the first SVC of a CLP is claim level;
	CAS after an SVC belongs to that service line until the next SVC, CLP or SE.
	"""
	with open(path) as f:
		text = f.read()

	raw_segments = text.split('~')
	segments = [segment.strip() for segment in raw_segments if segment.strip()]

	groups: List[CasGroup] = []
	claim_index = -1
	service_index: Optional[int] = None
	level = None
	seen_any_claim = False

	for segment_index, segment in enumerate(segments, start=1):
		elements = _split_elements(segment)
		identifier = elements[0]

		if identifier == 'CLP':
			claim_index += 1
			service_index = None
			level = 'claim'
			seen_any_claim = True
			continue

		if identifier == 'SVC':
			service_index = 0 if service_index is None else service_index + 1
			level = 'service'
			continue

		if identifier in ('SE', 'GE', 'IEA'):
			service_index = None
			level = None
			continue

		if identifier != 'CAS':
			continue

		if not seen_any_claim or claim_index < 0:
			raise ValueError(
				f'CAS segment {segment_index} appears outside of a CLP loop'
			)

		group_level = level if level in ('claim', 'service') else 'claim'
		for group_index, group in enumerate(_iter_cas_groups(elements), start=1):
			group_code, reason_code, amount_text, quantity_text = group
			groups.append(
				CasGroup(
					segment_index=segment_index,
					group_index=group_index,
					group_code=group_code,
					reason_code=reason_code,
					amount=_parse_amount(amount_text),
					quantity=_parse_quantity(quantity_text),
					level=group_level,
					claim_index=claim_index,
					service_index=service_index if group_level == 'service' else None,
					raw_segment=segment,
				)
			)

	return groups


def _iter_cas_groups(elements: List[str]):
	"""Yield ``(group code, reason code, amount, quantity)`` tuples from a CAS.

	A CAS carries up to six adjustment groups; each occupies four elements and
	any group is allowed to stop after the amount, leaving the quantity blank.
	"""
	position = 1
	while position + 2 < len(elements):
		group_code = elements[position]
		reason_code = elements[position + 1]
		amount_text = elements[position + 2]
		if group_code == '' or reason_code == '' or amount_text == '':
			break
		quantity_text = elements[position + 3] if position + 3 < len(elements) else ''
		yield group_code, reason_code, amount_text, quantity_text
		position += 4
