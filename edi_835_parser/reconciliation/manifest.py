import csv
import json
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import List, Optional


@dataclass(frozen=True)
class Locator:
	"""Position of one CAS group: 1-based non-empty segment number and group number."""

	segment_index: int
	group_index: int

	@classmethod
	def parse(cls, segment_index, group_index) -> 'Locator':
		return cls(int(segment_index), int(group_index))


@dataclass
class Summary:
	"""One claim-level adjustment the payer reports as a rolled-up summary.

	``amount`` may be omitted from the sheet; the amount on the 835 group is
	then used. Candidates are the service-level CAS group locators the payer
	allows this summary to cover.
	"""

	locator: Locator
	candidates: List[Locator] = field(default_factory=list)
	amount: Optional[Decimal] = None


def load_summaries(path: str) -> List[Summary]:
	if path.lower().endswith('.json'):
		return _load_json(path)
	return _load_csv(path)


def _load_csv(path: str) -> List[Summary]:
	with open(path, newline='') as f:
		rows = list(csv.DictReader(f))

	indexed = {}
	order = []
	for row in rows:
		locator = Locator.parse(row['summary_segment'], row['summary_group'])
		amount_text = (row.get('amount') or '').strip()
		amount = _parse_optional_amount(amount_text, locator)

		if locator not in indexed:
			indexed[locator] = Summary(locator=locator, amount=amount)
			order.append(locator)
		elif amount is not None:
			indexed[locator].amount = amount

		candidate_segment = (row.get('candidate_segment') or '').strip()
		candidate_group = (row.get('candidate_group') or '').strip()
		if candidate_segment or candidate_group:
			candidate = Locator.parse(candidate_segment, candidate_group)
			if candidate not in indexed[locator].candidates:
				indexed[locator].candidates.append(candidate)

	return [indexed[locator] for locator in order]


def _load_json(path: str) -> List[Summary]:
	with open(path) as f:
		payload = json.load(f)

	summaries = []
	for entry in payload:
		locator = Locator.parse(entry['segment'], entry['group'])
		amount = _parse_optional_amount(str(entry.get('amount', '') or ''), locator)
		candidates = [
			Locator.parse(candidate['segment'], candidate['group'])
			for candidate in entry.get('candidates', [])
		]
		summaries.append(Summary(locator=locator, candidates=candidates, amount=amount))
	return summaries


def _parse_optional_amount(value: str, locator: Locator) -> Optional[Decimal]:
	if value == '':
		return None
	try:
		return Decimal(value)
	except InvalidOperation:
		raise ValueError(
			f'invalid summary amount {value!r} for CAS segment {locator.segment_index} '
			f'group {locator.group_index}'
		)
