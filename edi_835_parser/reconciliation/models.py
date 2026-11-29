from dataclasses import dataclass, field
from decimal import Decimal
from typing import List, Optional

from edi_835_parser.reconciliation.manifest import Locator

STATUS_INDEPENDENT = 'independent'
STATUS_POSTED = 'posted'
STATUS_AMBIGUOUS = 'ambiguous'
STATUS_UNCOVERED = 'uncovered'
STATUS_SUMMARY = 'summary'
STATUS_HELD = 'held'


@dataclass
class AdjustmentLine:
	"""One CAS group, flattened for the finance ledger."""

	segment_index: int
	group_index: int
	level: str
	claim_index: int
	service_index: Optional[int]
	group_code: str
	reason_code: str
	amount: Decimal
	quantity: Optional[int]
	raw_segment: str
	status: Optional[str] = None
	bookable: bool = False
	component_id: Optional[int] = None
	possible_summaries: List[Locator] = field(default_factory=list)
	may_be_uncovered: bool = False
	summary_locator: Optional[Locator] = None

	@property
	def locator(self) -> Locator:
		return Locator(self.segment_index, self.group_index)


@dataclass
class VoucherEntry:
	summary: Locator
	summary_amount: Decimal
	service: Locator
	service_amount: Decimal
	group_code: str
	reason_code: str
	service_segment: str


@dataclass
class AllocationVoucher:
	"""A concrete, simultaneously feasible allocation for one component."""

	component_id: int
	entries: List[VoucherEntry]
	uncovered_services: List[Locator]

	def to_dataframe(self):
		import pandas as pd

		return pd.DataFrame(
			{
				'component_id': self.component_id,
				'summary_segment': entry.summary.segment_index,
				'summary_group': entry.summary.group_index,
				'summary_amount': entry.summary_amount,
				'service_segment': entry.service.segment_index,
				'service_group': entry.service.group_index,
				'service_amount': entry.service_amount,
				'group_code': entry.group_code,
				'reason_code': entry.reason_code,
			}
			for entry in self.entries
		)


@dataclass
class HeldItem:
	locator: Locator
	raw_segment: str


@dataclass
class HeldReport:
	component_id: int
	summaries: List[HeldItem]
	service_items: List[HeldItem]
	reason: str

	def to_dataframe(self):
		import pandas as pd

		rows = []
		for item in self.summaries:
			rows.append(
				{
					'component_id': self.component_id,
					'kind': 'summary',
					'segment_index': item.locator.segment_index,
					'group_index': item.locator.group_index,
					'raw_segment': item.raw_segment,
					'reason': self.reason,
				}
			)
		for item in self.service_items:
			rows.append(
				{
					'component_id': self.component_id,
					'kind': 'service',
					'segment_index': item.locator.segment_index,
					'group_index': item.locator.group_index,
					'raw_segment': item.raw_segment,
					'reason': self.reason,
				}
			)
		return pd.DataFrame(rows)
