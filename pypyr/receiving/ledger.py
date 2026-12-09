"""Downstream ledgers that reference work-order consolidations.

A downstream ledger is a stored account of its own (for example a duty book)
that references one or more work-order revisions. A consolidation fix affects
only ledgers that actually reference the fixed work order revision.
"""
from __future__ import annotations
import copy

from pypyr.receiving.errors import ReceivingError, SpecError


class DownstreamLedger:
    """A ledger entry that references a work-order consolidation.

    Attributes:
        ledger_id: stable ledger identity.
        work_order: work order whose published revision this entry carries.
        revision: referenced revision. -1 means "follow the latest".
        fields: ledger-owned typed JSON values, independent of the work order.
    """

    __slots__ = ['ledger_id', 'work_order', 'revision', 'fields']

    def __init__(self, ledger_id, work_order, revision=-1, fields=None):
        """Initialize a downstream ledger reference."""
        if not isinstance(ledger_id, str) or not ledger_id:
            raise SpecError('ledger_id must be a non-empty string.')
        if not isinstance(work_order, str) or not work_order:
            raise SpecError('ledger work_order must be a non-empty string.')
        if isinstance(revision, bool) or not isinstance(revision, int):
            raise SpecError('ledger revision must be an integer.')
        self.ledger_id = ledger_id
        self.work_order = work_order
        self.revision = revision
        self.fields = copy.deepcopy(fields or {})

    def references(self, work_order, revision):
        """True when this ledger entry depends on that revision.

        A pinned revision references only itself. A follow-latest entry
        references every published revision of its work order.
        """
        if self.work_order != work_order:
            return False
        if self.revision == -1:
            return True
        return self.revision == revision

    def to_json(self):
        """Serialize the ledger reference."""
        return {
            'ledger_id': self.ledger_id,
            'work_order': self.work_order,
            'revision': self.revision,
            'fields': copy.deepcopy(self.fields),
        }

    @classmethod
    def from_json(cls, payload):
        """Rehydrate a ledger reference."""
        try:
            return cls(ledger_id=payload['ledger_id'],
                       work_order=payload['work_order'],
                       revision=payload.get('revision', -1),
                       fields=payload.get('fields') or {})
        except KeyError as err:
            raise ReceivingError(
                f"downstream ledger entry is missing {err}.") from err
