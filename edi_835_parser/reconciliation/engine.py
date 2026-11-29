from dataclasses import dataclass, field
from decimal import Decimal
from typing import Dict, FrozenSet, List, Optional, Tuple

from edi_835_parser.reconciliation.manifest import Locator, Summary
from edi_835_parser.reconciliation.models import (
	AllocationVoucher,
	STATUS_AMBIGUOUS,
	STATUS_INDEPENDENT,
	STATUS_POSTED,
	STATUS_UNCOVERED,
	VoucherEntry,
)
from edi_835_parser.reconciliation.scanner import CasGroup


@dataclass
class Component:
	component_id: int
	summaries: List[Locator]
	items: List[Locator]
	feasible: bool = True
	reason: Optional[str] = None
	unsatisfiable: List[Locator] = field(default_factory=list)


class ReconciliationEngine:
	"""Backtracking allocation engine.

	Each summary must be filled by a disjoint subset of its candidate service
	groups whose decimal amounts add up exactly to the summary amount. Summaries
	that share candidates are solved together as one component; summaries with
	no candidates in common are independent. Feasibility, item classification
	and allocation vouchers are all produced on demand with memoized depth-first
	search, so a single query never waits for every possible allocation.
	"""

	def __init__(self, groups: List[CasGroup], summaries: List[Summary]):
		self.groups = groups
		self.group_by_locator: Dict[Locator, CasGroup] = {
			Locator(group.segment_index, group.group_index): group for group in groups
		}
		self.summaries = summaries
		self.summary_by_locator: Dict[Locator, Summary] = {
			summary.locator: summary for summary in summaries
		}
		self.candidates: Dict[Locator, List[Locator]] = {}
		self.components: List[Component] = []
		self.component_by_summary: Dict[Locator, Component] = {}
		self.component_by_item: Dict[Locator, Component] = {}
		self._witness_cache: Dict[Tuple[Locator, Optional[Locator]], Optional[AllocationVoucher]] = {}

	def run(self) -> None:
		self._validate_and_build_candidates()
		self._build_components()
		for component in self.components:
			for summary_locator in component.summaries:
				target = self._summary_amount(summary_locator)
				if not any(
					True
					for _ in _iter_subsets(
						self.candidates[summary_locator], target, self.group_by_locator
					)
				):
					component.feasible = False
					component.unsatisfiable.append(summary_locator)
			if component.feasible:
				allocation = self._find_allocation(
					component.summaries, forced=None, forbidden=frozenset()
				)
				if allocation is None:
					component.feasible = False
					component.reason = (
						'linked summaries cannot be satisfied at the same time'
					)
			else:
				named = ', '.join(
					f'segment {locator.segment_index} group {locator.group_index}'
					for locator in component.unsatisfiable
				)
				component.reason = (
					f'no candidate combination reaches the summary amount: {named}'
				)

	def _validate_and_build_candidates(self) -> None:
		for summary in self.summaries:
			claim_group = self.group_by_locator.get(summary.locator)
			if claim_group is None:
				raise ValueError(
					f'summary CAS segment {summary.locator.segment_index} group '
					f'{summary.locator.group_index} is not present in the 835'
				)
			if claim_group.level != 'claim':
				raise ValueError(
					f'summary CAS segment {summary.locator.segment_index} group '
					f'{summary.locator.group_index} is not a claim-level adjustment'
				)

			validated = []
			for candidate in summary.candidates:
				service_group = self.group_by_locator.get(candidate)
				if service_group is None:
					raise ValueError(
						f'candidate CAS segment {candidate.segment_index} group '
						f'{candidate.group_index} is not present in the 835'
					)
				if service_group.level != 'service':
					raise ValueError(
						f'candidate CAS segment {candidate.segment_index} group '
						f'{candidate.group_index} is not a service-level adjustment'
					)
				if service_group.claim_index != claim_group.claim_index:
					raise ValueError(
						f'candidate CAS segment {candidate.segment_index} group '
						f'{candidate.group_index} is outside the CLP of summary '
						f'segment {summary.locator.segment_index}'
					)
				if (
					service_group.group_code != claim_group.group_code
					or service_group.reason_code != claim_group.reason_code
				):
					raise ValueError(
						f'candidate CAS segment {candidate.segment_index} group '
						f'{candidate.group_index} codes {service_group.group_code}/'
						f'{service_group.reason_code} do not match summary codes '
						f'{claim_group.group_code}/{claim_group.reason_code}'
					)
				if candidate not in validated:
					validated.append(candidate)
			self.candidates[summary.locator] = validated

	def _build_components(self) -> None:
		parent = {summary.locator: summary.locator for summary in self.summaries}

		def find(node):
			while parent[node] != node:
				parent[node] = parent[parent[node]]
				node = parent[node]
			return node

		def union(left, right):
			root_left, root_right = find(left), find(right)
			if root_left != root_right:
				parent[root_right] = root_left

		candidate_owners: Dict[Locator, List[Locator]] = {}
		for summary in self.summaries:
			for candidate in self.candidates[summary.locator]:
				candidate_owners.setdefault(candidate, []).append(summary.locator)
		for owners in candidate_owners.values():
			for owner in owners[1:]:
				union(owners[0], owner)

		grouped: Dict[Locator, Component] = {}
		for summary in self.summaries:
			root = find(summary.locator)
			component = grouped.get(root)
			if component is None:
				component = Component(component_id=len(grouped), summaries=[], items=[])
				grouped[root] = component
			component.summaries.append(summary.locator)

		for component in grouped.values():
			items = []
			for summary_locator in component.summaries:
				self.component_by_summary[summary_locator] = component
				for candidate in self.candidates[summary_locator]:
					if candidate not in items:
						items.append(candidate)
			component.items = items
			for item in items:
				self.component_by_item[item] = component
			self.components.append(component)

	def _summary_amount(self, summary_locator: Locator) -> Decimal:
		summary = self.summary_by_locator[summary_locator]
		if summary.amount is not None:
			return summary.amount
		return self.group_by_locator[summary_locator].amount

	def _find_allocation(
		self,
		summary_locators: List[Locator],
		forced: Optional[Tuple[Locator, Locator]],
		forbidden: FrozenSet[Locator],
	) -> Optional[Dict[Locator, FrozenSet[Locator]]]:
		ordered = sorted(summary_locators, key=lambda locator: len(self.candidates[locator]))

		if forced is not None:
			item, owner = forced
			if owner not in ordered or item not in self.candidates[owner]:
				return None

		assignment: Dict[Locator, FrozenSet[Locator]] = {}
		failed = set()

		def recurse(index: int, used: FrozenSet[Locator]) -> bool:
			if index == len(ordered):
				return True
			state = (index, used)
			if state in failed:
				return False

			summary_locator = ordered[index]
			target = self._summary_amount(summary_locator)
			available = [
				item
				for item in self.candidates[summary_locator]
				if item not in used and item not in forbidden
			]
			for solution in _iter_subsets(available, target, self.group_by_locator):
				if forced is not None:
					item, owner = forced
					if owner == summary_locator and item not in solution:
						continue
					if owner != summary_locator and item in solution:
						continue
				assignment[summary_locator] = frozenset(solution)
				if recurse(index + 1, used | frozenset(solution)):
					return True
				del assignment[summary_locator]

			failed.add(state)
			return False

		if recurse(0, frozenset()):
			return dict(assignment)
		return None

	def classify(
		self, component: Component, item: Locator
	) -> Tuple[str, List[Locator], bool]:
		"""Return (status, feasible summary destinations, may stay uncovered)."""
		destinations = []
		for summary_locator in component.summaries:
			if item not in self.candidates[summary_locator]:
				continue
			assignment = self._find_allocation(
				component.summaries, forced=(item, summary_locator), forbidden=frozenset()
			)
			if assignment is not None:
				self._witness_cache[(item, summary_locator)] = self._build_voucher(
					component, assignment
				)
				destinations.append(summary_locator)
			else:
				self._witness_cache[(item, summary_locator)] = None

		uncovered_assignment = self._find_allocation(
			component.summaries, forced=None, forbidden=frozenset({item})
		)
		may_be_uncovered = uncovered_assignment is not None
		if may_be_uncovered:
			self._witness_cache[(item, None)] = self._build_voucher(
				component, uncovered_assignment
			)
		else:
			self._witness_cache[(item, None)] = None

		if may_be_uncovered:
			status = STATUS_UNCOVERED
		elif len(destinations) > 1:
			status = STATUS_AMBIGUOUS
		elif len(destinations) == 1:
			status = STATUS_POSTED
		else:
			status = STATUS_INDEPENDENT
		return status, destinations, may_be_uncovered

	def witness(
		self, component: Component, item: Locator, summary_locator: Optional[Locator]
	) -> Optional[AllocationVoucher]:
		key = (item, summary_locator)
		if key in self._witness_cache:
			return self._witness_cache[key]
		if summary_locator is None:
			assignment = self._find_allocation(
				component.summaries, forced=None, forbidden=frozenset({item})
			)
		else:
			assignment = self._find_allocation(
				component.summaries,
				forced=(item, summary_locator),
				forbidden=frozenset(),
			)
		voucher = self._build_voucher(component, assignment) if assignment is not None else None
		self._witness_cache[key] = voucher
		return voucher

	def default_voucher(self, component: Component) -> AllocationVoucher:
		assignment = self._find_allocation(
			component.summaries, forced=None, forbidden=frozenset()
		)
		return self._build_voucher(component, assignment)

	def _build_voucher(
		self, component: Component, assignment: Dict[Locator, FrozenSet[Locator]]
	) -> AllocationVoucher:
		entries = []
		covered = set()
		for summary_locator in component.summaries:
			for service_locator in sorted(
				assignment[summary_locator],
				key=lambda locator: (locator.segment_index, locator.group_index),
			):
				service_group = self.group_by_locator[service_locator]
				entries.append(
					VoucherEntry(
						summary=summary_locator,
						summary_amount=self._summary_amount(summary_locator),
						service=service_locator,
						service_amount=service_group.amount,
						group_code=service_group.group_code,
						reason_code=service_group.reason_code,
						service_segment=service_group.raw_segment,
					)
				)
				covered.add(service_locator)
		uncovered = [locator for locator in component.items if locator not in covered]
		return AllocationVoucher(
			component_id=component.component_id,
			entries=entries,
			uncovered_services=uncovered,
		)


def _iter_subsets(
	items: List[Locator], target: Decimal, groups: Dict[Locator, CasGroup]
):
	"""Lazily yield every distinct-item subset (list of locators) summing to target."""
	ordered = sorted(
		items, key=lambda locator: (groups[locator].amount, locator.segment_index, locator.group_index)
	)
	chosen: List[Locator] = []

	def recurse(index: int, remaining: Decimal):
		if remaining == 0:
			yield list(chosen)
			return
		if index == len(ordered):
			return
		for cursor in range(index, len(ordered)):
			locator = ordered[cursor]
			amount = groups[locator].amount
			if amount > remaining:
				break
			chosen.append(locator)
			yield from recurse(cursor + 1, remaining - amount)
			chosen.pop()

	yield from recurse(0, target)
