from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


@dataclass(frozen=True)
class ByteRange:
	"""A half-open byte interval, ``[start, end)``."""

	start: int
	end: int

	def __post_init__(self):
		if self.start < 0:
			raise ValueError('byte range start must not be negative')
		if self.end < self.start:
			raise ValueError('byte range end must not be smaller than start')

	def __len__(self) -> int:
		return self.end - self.start

	def __contains__(self, offset: int) -> bool:
		return self.start <= offset < self.end

	def intersects(self, other: 'ByteRange') -> bool:
		return self.start < other.end and other.start < self.end

	def as_tuple(self) -> Tuple[int, int]:
		return self.start, self.end


@dataclass(frozen=True)
class DisputedSpan:
	"""Two equal-length readings of one span of the original archive.

	``start`` and ``end`` are byte offsets in the original file.  Each
	reading must be exactly ``end - start`` bytes long.
	"""

	start: int
	end: int
	readings: Tuple[bytes, ...]
	label: Optional[str] = None

	def __post_init__(self):
		if len(self.readings) < 2:
			raise ValueError('a disputed span needs at least two readings')

		normalised = tuple(_as_bytes(reading) for reading in self.readings)
		length = self.end - self.start
		for index, reading in enumerate(normalised):
			if len(reading) != length:
				raise ValueError(
					f'reading {index} of span {self.range} is {len(reading)} bytes, '
					f'expected {length}'
				)
		object.__setattr__(self, 'readings', normalised)

	@property
	def range(self) -> ByteRange:
		return ByteRange(self.start, self.end)

	def reading(self, index: int) -> bytes:
		return self.readings[index]


@dataclass(frozen=True)
class ConfirmedSpan:
	"""An archivist confirmation of the bytes in one span."""

	start: int
	end: int
	reading: bytes
	label: Optional[str] = None

	def __post_init__(self):
		object.__setattr__(self, 'reading', _as_bytes(self.reading))
		if len(self.reading) != self.end - self.start:
			raise ValueError(
				f'confirmed reading of span {(self.start, self.end)} is '
				f'{len(self.reading)} bytes, expected {self.end - self.start}'
			)

	@property
	def range(self) -> ByteRange:
		return ByteRange(self.start, self.end)


@dataclass(frozen=True)
class SegmentRef:
	"""An original segment and its half-open byte range.

	The range includes the terminating ``~`` but not the line break that
	precedes the segment.
	"""

	identifier: str
	raw: str
	start: int
	end: int

	@property
	def range(self) -> Tuple[int, int]:
		return self.start, self.end

	def __len__(self) -> int:
		return self.end - self.start

	def to_dict(self) -> Dict[str, Any]:
		return {
			'identifier': self.identifier,
			'raw': self.raw,
			'start': self.start,
			'end': self.end,
		}


@dataclass(frozen=True)
class ClpEntry:
	"""One CLP segment in a posted transaction."""

	clp01: Optional[str]
	clp04: Optional[str]
	segment: SegmentRef

	@property
	def claim_id(self) -> Optional[str]:
		return self.clp01

	@property
	def paid_amount(self) -> Optional[str]:
		return self.clp04

	def to_dict(self) -> Dict[str, Any]:
		return {
			'clp01': self.clp01,
			'clp04': self.clp04,
			'segment': self.segment.to_dict(),
		}


@dataclass(frozen=True)
class Receipt:
	"""A transaction that can be posted without qualification."""

	group_control: Optional[str]
	st_start: int
	st_control: Optional[str]
	st_range: Tuple[int, int]
	se_range: Tuple[int, int]
	payer: Optional[str]
	payer_segment: Optional[SegmentRef]
	bpr02: Optional[str]
	bpr_segment: Optional[SegmentRef]
	clps: Tuple[ClpEntry, ...] = field(default_factory=tuple)
	segments: Tuple[SegmentRef, ...] = field(default_factory=tuple)

	@property
	def transaction_range(self) -> Tuple[int, int]:
		"""The original ``ST`` through ``SE`` byte range, inclusive of both."""
		return self.st_range[0], self.se_range[1]

	@property
	def amount(self) -> Optional[float]:
		if self.bpr02 is None:
			return None
		return float(self.bpr02)

	@property
	def clp01s(self) -> Tuple[Optional[str], ...]:
		return tuple(clp.clp01 for clp in self.clps)

	@property
	def clp04s(self) -> Tuple[Optional[str], ...]:
		return tuple(clp.clp04 for clp in self.clps)

	def signature(self) -> Tuple[Any, ...]:
		"""Everything that must be identical in every legal spelling."""
		return (
			self.group_control,
			self.st_start,
			self.st_control,
			self.st_range,
			self.se_range,
			self.payer,
			self.payer_segment,
			self.bpr02,
			self.bpr_segment,
			self.clps,
			self.segments,
		)

	def to_dict(self, include_segments: bool = True) -> Dict[str, Any]:
		data = {
			'group_control': self.group_control,
			'st_start': self.st_start,
			'st_control': self.st_control,
			'st_range': self.st_range,
			'se_range': self.se_range,
			'payer': self.payer,
			'payer_segment': self.payer_segment.to_dict() if self.payer_segment else None,
			'bpr02': self.bpr02,
			'bpr_segment': self.bpr_segment.to_dict() if self.bpr_segment else None,
			'clps': [clp.to_dict() for clp in self.clps],
		}
		if include_segments:
			data['segments'] = [segment.to_dict() for segment in self.segments]

		return data


@dataclass(frozen=True)
class PendingOutcome:
	"""One possible state of a transaction in a legal group spelling."""

	present: bool
	receipt: Optional[Receipt] = None
	summary: str = ''
	differing_fields: Tuple[str, ...] = field(default_factory=tuple)
	bad_terminator: Optional['BadTerminator'] = None

	@property
	def withheld(self) -> bool:
		"""True when the transaction is present but cannot be paid."""
		return self.present and self.receipt is None

	def to_dict(self) -> Dict[str, Any]:
		return {
			'present': self.present,
			'receipt': self.receipt.to_dict() if self.receipt else None,
			'summary': self.summary,
			'differing_fields': list(self.differing_fields),
			'bad_terminator': (
				self.bad_terminator.to_dict() if self.bad_terminator else None
			),
		}


@dataclass(frozen=True)
class PendingTransaction:
	"""A transaction that occurs in at least one legal spelling but not
	identically in every legal spelling."""

	st_start: Optional[int]
	candidate_starts: Tuple[int, ...]
	st_controls: Tuple[Optional[str], ...]
	disputed_spans: Tuple[ByteRange, ...]
	outcomes: Tuple[PendingOutcome, ...]
	reason: str

	def to_dict(self) -> Dict[str, Any]:
		return {
			'st_start': self.st_start,
			'candidate_starts': list(self.candidate_starts),
			'st_controls': list(self.st_controls),
			'disputed_spans': [span.as_tuple() for span in self.disputed_spans],
			'outcomes': [outcome.to_dict() for outcome in self.outcomes],
			'reason': self.reason,
		}


@dataclass(frozen=True)
class BadTerminator:
	"""A transaction whose SE control number or SE segment count is wrong."""

	st_start: int
	st_control: Optional[str]
	transaction_range: Tuple[int, int]
	se_start: Optional[int]
	se_end: Optional[int]
	se_raw: Optional[str]
	se_control: Optional[str]
	expected_control: Optional[str]
	segment_count: Optional[int]
	se01: Optional[int]
	bpr02: Optional[str]
	reason: str

	def to_dict(self) -> Dict[str, Any]:
		return {
			'st_start': self.st_start,
			'st_control': self.st_control,
			'transaction_range': self.transaction_range,
			'se_start': self.se_start,
			'se_end': self.se_end,
			'se_raw': self.se_raw,
			'se_control': self.se_control,
			'expected_control': self.expected_control,
			'segment_count': self.segment_count,
			'se01': self.se01,
			'bpr02': self.bpr02,
			'reason': self.reason,
		}


@dataclass(frozen=True)
class ConstraintConflict:
	"""An original-segment constraint that cannot be satisfied together
	with the other constraints in a group."""

	code: str
	message: str
	spans: Tuple[ByteRange, ...] = field(default_factory=tuple)
	expected: Optional[Any] = None
	actual: Optional[Any] = None

	def to_dict(self) -> Dict[str, Any]:
		return {
			'code': self.code,
			'message': self.message,
			'spans': [span.as_tuple() for span in self.spans],
			'expected': self.expected,
			'actual': self.actual,
		}


@dataclass
class GroupResult:
	"""Reconciliation result for one GS/GE functional group."""

	control_number: Optional[str]
	byte_range: Tuple[int, int]
	has_disputes: bool
	receipts: List[Receipt] = field(default_factory=list)
	pending: List[PendingTransaction] = field(default_factory=list)
	bad_terminators: List[BadTerminator] = field(default_factory=list)
	constraints: List[ConstraintConflict] = field(default_factory=list)

	@property
	def start(self) -> int:
		return self.byte_range[0]

	@property
	def end(self) -> int:
		return self.byte_range[1]

	@property
	def status(self) -> str:
		if self.constraints and not self.receipts:
			return 'unresolved'
		if self.pending or self.bad_terminators:
			return 'partial' if self.receipts else 'pending'
		if self.receipts:
			return 'posted'
		return 'empty'

	@property
	def resolved(self) -> bool:
		return self.status == 'posted'

	def to_dict(self) -> Dict[str, Any]:
		return {
			'control_number': self.control_number,
			'byte_range': self.byte_range,
			'has_disputes': self.has_disputes,
			'status': self.status,
			'receipts': [receipt.to_dict() for receipt in self.receipts],
			'pending': [item.to_dict() for item in self.pending],
			'bad_terminators': [item.to_dict() for item in self.bad_terminators],
			'constraints': [item.to_dict() for item in self.constraints],
		}


@dataclass
class Reconciliation:
	"""The result of reconciling an archive with disputed byte spans."""

	path: str
	disputes: List[DisputedSpan]
	confirmations: Tuple[ConfirmedSpan, ...]
	groups: List[GroupResult]
	_archive: Optional[bytes] = None

	@property
	def receipts(self) -> List[Receipt]:
		return [receipt for group in self.groups for receipt in group.receipts]

	@property
	def pending(self) -> List[PendingTransaction]:
		return [item for group in self.groups for item in group.pending]

	@property
	def bad_terminators(self) -> List[BadTerminator]:
		return [item for group in self.groups for item in group.bad_terminators]

	@property
	def constraints(self) -> List[ConstraintConflict]:
		return [item for group in self.groups for item in group.constraints]

	@property
	def unresolved(self) -> bool:
		return any(group.status == 'unresolved' for group in self.groups)

	def group(self, control_number: str) -> GroupResult:
		matches = [group for group in self.groups if group.control_number == control_number]
		if len(matches) != 1:
			raise KeyError(f'expected one group with control number {control_number!r}')
		return matches[0]

	def count_claims(self) -> int:
		return sum(len(receipt.clps) for receipt in self.receipts)

	def sum_payments(self) -> float:
		return round(sum(receipt.amount or 0 for receipt in self.receipts), 2)

	def confirm(self, confirmations) -> 'Reconciliation':
		"""Re-run the reconciliation with additional archivist confirmations."""
		from edi_835_parser.reconciliation.engine import reconcile

		source = self._archive if self._archive is not None else self.path
		return reconcile(source, self.disputes, confirmations=confirmations, previous=self)

	def to_dataframe(self):
		"""One row per CLP segment of each posted receipt."""
		import pandas as pd

		rows = []
		for receipt in self.receipts:
			clps = receipt.clps or (None,)
			for clp in clps:
				rows.append({
					'group_control': receipt.group_control,
					'st_start': receipt.st_start,
					'st_control': receipt.st_control,
					'payer': receipt.payer,
					'bpr02': receipt.bpr02,
					'clp01': clp.clp01 if clp else None,
					'clp04': clp.clp04 if clp else None,
					'st_start_byte': receipt.st_range[0],
					'se_end_byte': receipt.se_range[1],
				})

		return pd.DataFrame(rows)

	def to_dict(self) -> Dict[str, Any]:
		return {
			'path': self.path,
			'disputes': [
				{
					'start': span.start,
					'end': span.end,
					'readings': [reading.decode('ascii') for reading in span.readings],
					'label': span.label,
				}
				for span in self.disputes
			],
			'confirmations': [
				{'start': item.start, 'end': item.end, 'reading': item.reading.decode('ascii')}
				for item in self.confirmations
			],
			'groups': [group.to_dict() for group in self.groups],
		}

	def __repr__(self) -> str:
		return (
			f'Reconciliation(path={self.path!r}, groups={len(self.groups)}, '
			f'receipts={len(self.receipts)}, pending={len(self.pending)}, '
			f'bad_terminators={len(self.bad_terminators)})'
		)


def _as_bytes(value) -> bytes:
	if isinstance(value, bytes):
		return value
	if isinstance(value, bytearray):
		return bytes(value)
	if isinstance(value, str):
		return value.encode('ascii')
	raise TypeError(f'expected bytes or str, got {type(value)!r}')
