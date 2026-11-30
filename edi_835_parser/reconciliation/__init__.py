"""Reconcile an 835 archive whose two gateways disagree on some byte spans.

The normal parser entry point is unchanged::

	from edi_835_parser import parse
	data = parse(path).to_dataframe()

For an archive with disputed byte ranges use :func:`reconcile`::

	from edi_835_parser import reconcile

	result = reconcile(
		path,
		disputes=[(start, end, reading_a, reading_b), ...],
	)
	for receipt in result.receipts:
		print(receipt.st_control, receipt.bpr02, receipt.clp01s)

Each disputed span is half-open, ``[start, end)``.  Both readings must be
exactly ``end - start`` bytes.  Spans must not overlap; the rest of the
archive is taken as verified.  Groups are posted only when the segment
stream can be read from GS to GE with matching ST/SE control numbers, valid
SE segment counts, and a consistent GE01 transaction count.
"""

from edi_835_parser.reconciliation.engine import reconcile
from edi_835_parser.reconciliation.model import (
	BadTerminator,
	ByteRange,
	ClpEntry,
	ConfirmedSpan,
	ConstraintConflict,
	DisputedSpan,
	GroupResult,
	PendingOutcome,
	PendingTransaction,
	Receipt,
	Reconciliation,
	SegmentRef,
)

reconcile_spans = reconcile
parse_disputed = reconcile
parse_reconciled = reconcile

__all__ = [
	'reconcile',
	'reconcile_spans',
	'parse_disputed',
	'parse_reconciled',
	'Reconciliation',
	'GroupResult',
	'Receipt',
	'ClpEntry',
	'PendingTransaction',
	'PendingOutcome',
	'BadTerminator',
	'ConstraintConflict',
	'DisputedSpan',
	'ConfirmedSpan',
	'ByteRange',
	'SegmentRef',
]
