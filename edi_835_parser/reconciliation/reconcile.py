from dataclasses import dataclass
from decimal import Decimal
from typing import List, Optional

import pandas as pd

from edi_835_parser.reconciliation.engine import ReconciliationEngine
from edi_835_parser.reconciliation.manifest import Locator, load_summaries
from edi_835_parser.reconciliation.models import (
	AdjustmentLine,
	AllocationVoucher,
	HeldItem,
	HeldReport,
	STATUS_HELD,
	STATUS_INDEPENDENT,
	STATUS_SUMMARY,
)
from edi_835_parser.reconciliation.scanner import CasGroup, parse_cas_groups


@dataclass
class ReconciliationResult:
	lines: List[AdjustmentLine]
	held_reports: List[HeldReport]
	file_path: str
	summary_path: str
	_engine: ReconciliationEngine

	def bookable_amount(self) -> Decimal:
		return sum((line.amount for line in self.lines if line.bookable), Decimal('0'))

	def to_dataframe(self) -> pd.DataFrame:
		rows = [
			{
				'segment_index': line.segment_index,
				'group_index': line.group_index,
				'level': line.level,
				'claim_index': line.claim_index,
				'service_index': line.service_index,
				'group_code': line.group_code,
				'reason_code': line.reason_code,
				'amount': line.amount,
				'quantity': line.quantity,
				'status': line.status,
				'bookable': line.bookable,
				'component_id': line.component_id,
				'possible_summaries': _format_locators(line.possible_summaries),
				'may_be_uncovered': line.may_be_uncovered,
				'summary_of': _format_locators(
					[line.summary_locator] if line.summary_locator else []
				),
				'raw_segment': line.raw_segment,
			}
			for line in self.lines
		]
		return pd.DataFrame(rows)

	def held_to_dataframe(self) -> pd.DataFrame:
		frames = [report.to_dataframe() for report in self.held_reports]
		if not frames:
			return pd.DataFrame(
				columns=['component_id', 'kind', 'segment_index', 'group_index', 'reason']
			)
		return pd.concat(frames, ignore_index=True)

	def allocation_voucher(self, component_id: int) -> AllocationVoucher:
		"""One simultaneously feasible allocation for a whole component."""
		for component in self._engine.components:
			if component.component_id == component_id:
				if not component.feasible:
					raise ValueError(
						f'component {component_id} is held and has no feasible allocation'
					)
				return self._engine.default_voucher(component)
		raise ValueError(f'component {component_id} not found')

	def witness(
		self,
		segment_index: int,
		group_index: int,
		summary_segment: Optional[int] = None,
		summary_group: Optional[int] = None,
	) -> AllocationVoucher:
		"""Voucher for one possible destination of a service adjustment.

		Pass a summary locator to prove the item can be covered by that summary;
		omit it to prove the item can remain uncovered. Only that component is
		solved, so the call returns as soon as one allocation is found.
		"""
		item = Locator(int(segment_index), int(group_index))
		component = self._engine.component_by_item.get(item)
		if component is None:
			raise ValueError(
				f'CAS segment {item.segment_index} group {item.group_index} '
				f'is not a candidate of any summary'
			)
		if not component.feasible:
			raise ValueError(
				f'CAS segment {item.segment_index} group {item.group_index} is held '
				f'pending review of component {component.component_id}'
			)

		if summary_segment is None and summary_group is None:
			summary_locator = None
		elif summary_segment is None or summary_group is None:
			raise ValueError('summary_segment and summary_group must be provided together')
		else:
			summary_locator = Locator(int(summary_segment), int(summary_group))
			if item not in self._engine.candidates.get(summary_locator, []):
				raise ValueError(
					f'summary segment {summary_locator.segment_index} group '
					f'{summary_locator.group_index} does not list CAS segment '
					f'{item.segment_index} group {item.group_index} as a candidate'
				)

		voucher = self._engine.witness(component, item, summary_locator)
		if voucher is None:
			if summary_locator is None:
				message = (
					f'CAS segment {item.segment_index} group {item.group_index} is covered '
					f'in every feasible allocation'
				)
			else:
				message = (
					f'CAS segment {item.segment_index} group {item.group_index} cannot be '
					f'covered by summary segment {summary_locator.segment_index} group '
					f'{summary_locator.group_index} in any feasible allocation'
				)
			raise ValueError(message)
		return voucher


def reconcile_adjustments(file_path: str, summary_path: str) -> ReconciliationResult:
	"""Reconcile 835 CAS adjustments against a payer summary sheet.

	The standard :func:`edi_835_parser.parse` output is unchanged; this is an
	optional entry point that re-reads the raw 835 to capture claim-level CAS
	groups and every group inside a multi-group CAS segment.
	"""
	groups = parse_cas_groups(file_path)
	summaries = load_summaries(summary_path)

	engine = ReconciliationEngine(groups, summaries)
	engine.run()

	lines = [_build_line(group, engine) for group in groups]
	held_reports = _build_held_reports(engine)

	return ReconciliationResult(
		lines=lines,
		held_reports=held_reports,
		file_path=file_path,
		summary_path=summary_path,
		_engine=engine,
	)


def _build_line(group: CasGroup, engine: ReconciliationEngine) -> AdjustmentLine:
	locator = Locator(group.segment_index, group.group_index)
	line = AdjustmentLine(
		segment_index=group.segment_index,
		group_index=group.group_index,
		level=group.level,
		claim_index=group.claim_index,
		service_index=group.service_index,
		group_code=group.group_code,
		reason_code=group.reason_code,
		amount=group.amount,
		quantity=group.quantity,
		raw_segment=group.raw_segment,
	)

	if group.level == 'claim' and locator in engine.summary_by_locator:
		line.status = STATUS_SUMMARY
		line.bookable = False
		component = engine.component_by_summary.get(locator)
		line.component_id = component.component_id if component else None
		line.summary_locator = locator
		return line

	component = engine.component_by_item.get(locator)
	if component is None:
		line.status = STATUS_INDEPENDENT
		line.bookable = True
		return line

	line.component_id = component.component_id
	if not component.feasible:
		line.status = STATUS_HELD
		line.bookable = False
		line.possible_summaries = list(component.summaries)
		return line

	status, destinations, may_be_uncovered = engine.classify(component, locator)
	line.status = status
	line.bookable = True
	line.possible_summaries = destinations
	line.may_be_uncovered = may_be_uncovered
	return line


def _build_held_reports(engine: ReconciliationEngine) -> List[HeldReport]:
	reports = []
	for component in engine.components:
		if component.feasible:
			continue
		summary_items = [
			HeldItem(
				locator=locator,
				raw_segment=engine.group_by_locator[locator].raw_segment,
			)
			for locator in component.summaries
		]
		service_items = [
			HeldItem(
				locator=locator,
				raw_segment=engine.group_by_locator[locator].raw_segment,
			)
			for locator in component.items
		]
		reports.append(
			HeldReport(
				component_id=component.component_id,
				summaries=summary_items,
				service_items=service_items,
				reason=component.reason or 'linked summaries cannot be satisfied at the same time',
			)
		)
	return reports


def _format_locators(locators: List[Locator]) -> str:
	return ';'.join(
		f'{locator.segment_index}:{locator.group_index}' for locator in locators
	)
