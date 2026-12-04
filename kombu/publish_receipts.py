"""Optional per-message receipts for :class:`kombu.Producer`.

A receipt is created for every real message accepted by a tracked batch.  It
has a positional ticket, so two publications with byte-identical bodies are
still independent.  Receipt state only moves forward::

    buffered -> confirmed
    buffered -> uncertain
    buffered -> cancelled

``uncertain`` may later be resolved to ``confirmed`` when the transport
supplies definitive new evidence.  Aborting a batch leaves submitted receipts
untouched and cancels only messages that were never handed off.
"""

from __future__ import annotations

from enum import Enum
from itertools import count
from typing import NamedTuple

__all__ = (
    'PublishState',
    'BatchEvidence',
    'PublishReceipt',
    'BatchSubmission',
    'apply_flush_evidence',
)


class PublishState(str, Enum):
    """Lifecycle of one real message accepted by a tracked batch."""

    #: Held locally; the transport has not executed this message yet.
    BUFFERED = 'buffered'
    #: The transport accepted the message and its receipt is definite.
    CONFIRMED = 'confirmed'
    #: The message reached the transport, but its receipt is unknown.
    UNCERTAIN = 'uncertain'
    #: Cancelled before it was ever handed to the transport.
    CANCELLED = 'cancelled'

    def __str__(self):
        return self.value


class BatchEvidence(str, Enum):
    """Definitive evidence a transport can provide for one flush attempt."""

    CONFIRMED = 'confirmed'
    UNCERTAIN = 'uncertain'
    REJECTED = 'rejected'

    def __str__(self):
        return self.value


class BatchSubmission(NamedTuple):
    """One message handed to the transport during a flush."""

    receipt: PublishReceipt
    evidence: BatchEvidence | None = None
    result: object = None


class PublishReceipt:
    """Receipt for one real message accepted inside a tracked batch.

    Receipts never share a ticket, even when their serialized bodies are
    identical.  :attr:`state` only changes when the producer or transport
    supplies evidence.
    """

    _tickets = count(1)

    def __init__(self, body, routing_key=None, exchange=None, properties=None,
                 headers=None):
        self.ticket = next(self._tickets)
        self.body = body
        self.routing_key = routing_key
        self.exchange = exchange
        self.properties = dict(properties or {})
        self.headers = dict(headers or {})
        self._state = PublishState.BUFFERED
        self._evidence = None
        self._result = None
        self._attempts = 0
        self._attempt_open = False
        self._attempt_index = None

    @property
    def id(self):
        """Alias for :attr:`ticket`."""
        return self.ticket

    @property
    def number(self):
        """Alias for :attr:`ticket`."""
        return self.ticket

    @property
    def state(self):
        return self._state

    @property
    def status(self):
        """Alias for :attr:`state`."""
        return self._state

    @property
    def evidence(self):
        return self._evidence

    @property
    def result(self):
        return self._result

    @property
    def attempts(self):
        """Number of flush attempts that included this receipt."""
        return self._attempts

    @property
    def is_buffered(self):
        return self._state is PublishState.BUFFERED

    @property
    def is_confirmed(self):
        return self._state is PublishState.CONFIRMED

    @property
    def is_uncertain(self):
        return self._state is PublishState.UNCERTAIN

    @property
    def is_cancelled(self):
        return self._state is PublishState.CANCELLED

    @property
    def was_submitted(self):
        return self._state in (
            PublishState.CONFIRMED,
            PublishState.UNCERTAIN,
        )

    def _begin_attempt(self):
        if self._state is not PublishState.BUFFERED:
            raise RuntimeError(
                f'Publish receipt {self.ticket} is not buffered',
            )
        if not self._attempt_open:
            self._attempt_open = True
            self._attempts += 1

    def _resolve(self, evidence, result=None):
        self._attempt_open = False
        evidence = coerce_evidence(evidence)
        self._evidence = evidence
        self._result = result
        if evidence is BatchEvidence.CONFIRMED:
            self._state = PublishState.CONFIRMED
        elif evidence is BatchEvidence.REJECTED:
            self._state = PublishState.CANCELLED
        else:
            self._state = PublishState.UNCERTAIN

    def resolve(self, evidence, result=None):
        """Apply definitive evidence to this receipt."""
        evidence = coerce_evidence(evidence)
        if evidence is None:
            raise ValueError('evidence must be definitive')
        self._resolve(evidence, result)

    def confirm(self, result=None):
        """Supply proof that this message was accepted."""
        if self._state not in (
                PublishState.BUFFERED,
                PublishState.UNCERTAIN):
            raise RuntimeError(
                f'Publish receipt {self.ticket} is not pending',
            )
        self._resolve(BatchEvidence.CONFIRMED, result)

    def reject(self, result=None):
        """Supply proof that this message was not accepted."""
        if self._state not in (
                PublishState.BUFFERED,
                PublishState.UNCERTAIN):
            raise RuntimeError(
                f'Publish receipt {self.ticket} is not pending',
            )
        self._resolve(BatchEvidence.REJECTED, result)

    def cancel(self, result=None):
        """Cancel a message that was never handed to the transport."""
        if self._state is not PublishState.BUFFERED:
            raise RuntimeError(
                f'Publish receipt {self.ticket} was already submitted',
            )
        self._resolve(BatchEvidence.REJECTED, result)

    def _cancel_if_buffered(self):
        if self._state is PublishState.BUFFERED:
            self._resolve(BatchEvidence.REJECTED)

    def _reopen(self):
        if self._state is not PublishState.CANCELLED:
            raise RuntimeError(
                f'Publish receipt {self.ticket} was submitted',
            )
        self._state = PublishState.BUFFERED
        self._evidence = None
        self._result = None
        self._attempt_open = False

    def __repr__(self):
        return (
            f'<PublishReceipt: {self.ticket} {self._state.value} '
            f'{self.routing_key!r}>'
        )


_CONFIRMED_NAMES = {
    'accepted', 'confirmed', 'ok', 'sent', 'success', 'successful',
}
_UNCERTAIN_NAMES = {
    'ambiguous', 'pending', 'unknown', 'uncertain', 'unconfirmed',
}
_REJECTED_NAMES = {
    'cancelled', 'canceled', 'failed', 'rejected', 'unsent', 'unsubmitted',
}


def coerce_evidence(value):
    """Best-effort conversion of a transport result into evidence.

    Unknown values intentionally return ``None``: callers must not turn an
    unproven outcome into a successful receipt.
    """
    if isinstance(value, BatchEvidence):
        return value
    if isinstance(value, PublishState):
        if value is PublishState.CONFIRMED:
            return BatchEvidence.CONFIRMED
        if value is PublishState.UNCERTAIN:
            return BatchEvidence.UNCERTAIN
        if value is PublishState.CANCELLED:
            return BatchEvidence.REJECTED
        return None
    if value is True:
        return BatchEvidence.CONFIRMED
    if value is False:
        return BatchEvidence.REJECTED
    if value is None:
        return None

    evidence = getattr(value, 'evidence', value)
    if isinstance(evidence, BatchEvidence):
        return evidence
    if evidence is not None:
        status = getattr(evidence, 'status', evidence)
        if status is not evidence:
            return coerce_evidence(status)

    name = getattr(evidence, 'value', evidence)
    if isinstance(name, str):
        name = name.lower()
        if name in _CONFIRMED_NAMES:
            return BatchEvidence.CONFIRMED
        if name in _UNCERTAIN_NAMES:
            return BatchEvidence.UNCERTAIN
        if name in _REJECTED_NAMES:
            return BatchEvidence.REJECTED
    return None


def apply_flush_evidence(receipts, result):
    """Apply per-attempt evidence to receipts included in a flush.

    ``result`` may be ``None`` (a successful flush with no structured
    evidence, which confirms the given receipts), a mapping keyed by receipt
    or ticket, or an iterable of :class:`BatchSubmission`, ``(receipt,
    evidence[, result])`` tuples, mappings, or evidence values in attempt
    order.

    Transport objects that expose an ``attempts`` sequence are matched to
    receipts using the receipt's stored ``_attempt_index``.  This keeps
    publications that triggered an earlier automatic flush aligned with the
    commands actually executed.

    When an explicit result covers fewer receipts than the flush, the
    uncovered receipts become ``uncertain`` instead of being optimistically
    confirmed.  Submitted receipts are never re-confirmed from older
    evidence.
    """
    receipts = list(receipts)
    if result is None:
        for receipt in receipts:
            if receipt.is_buffered:
                receipt._resolve(BatchEvidence.CONFIRMED)
        return

    attempts = getattr(result, 'attempts', None)
    if attempts is not None:
        _apply_attempts(receipts, attempts)
        return

    entries = _normalize_entries(result, receipts)
    covered = set()
    for key, evidence, value in entries:
        receipt = _find_receipt(key, receipts)
        if receipt is None or not receipt.is_buffered:
            continue
        covered.add(id(receipt))
        receipt._resolve(evidence, value)

    for receipt in receipts:
        if id(receipt) not in covered and receipt.is_buffered:
            receipt._resolve(None)


def _apply_attempts(receipts, attempts):
    """Match positional publication attempts to receipt attempts."""
    by_index = {}
    unindexed = []
    for receipt in receipts:
        index = getattr(receipt, '_attempt_index', None)
        if index is None:
            unindexed.append(receipt)
        else:
            by_index.setdefault(index, []).append(receipt)

    covered = set()
    for index, attempt in enumerate(attempts):
        matched = by_index.get(index, [])
        if not matched and index < len(unindexed):
            matched = [unindexed[index]]
        evidence = coerce_evidence(
            getattr(attempt, 'evidence', attempt),
        )
        value = getattr(attempt, 'result', attempt)
        for receipt in matched:
            if receipt.is_buffered:
                covered.add(id(receipt))
                receipt._resolve(evidence, value)

    for receipt in receipts:
        if id(receipt) not in covered and receipt.is_buffered:
            receipt._resolve(None)


def _find_receipt(key, receipts):
    if isinstance(key, PublishReceipt):
        for receipt in receipts:
            if receipt is key:
                return receipt
        return None
    if isinstance(key, int):
        for receipt in receipts:
            if receipt.ticket == key:
                return receipt
        return None
    if isinstance(key, str):
        try:
            number = int(key)
        except ValueError:
            return None
        return _find_receipt(number, receipts)
    return None


def _normalize_entries(result, receipts):
    if isinstance(result, dict):
        return [
            (*_mapping_entry(key, value),)
            for key, value in result.items()
        ]

    if not isinstance(result, (list, tuple)):
        result = [result]

    entries = []
    for index, item in enumerate(result):
        entry = _sequence_entry(item, index, receipts)
        entries.append(entry)
    return entries


def _mapping_entry(key, item):
    if isinstance(item, BatchSubmission):
        return key, item.evidence, item.result
    if isinstance(item, dict):
        evidence = item.get(
            'evidence',
            item.get('state', item.get('status', item.get('outcome'))),
        )
        return key, coerce_evidence(evidence), item.get('result')
    return key, coerce_evidence(item), item


def _sequence_entry(item, index, receipts):
    default = receipts[index] if index < len(receipts) else None

    if isinstance(item, BatchSubmission):
        return item.receipt, item.evidence, item.result
    if isinstance(item, PublishReceipt):
        return item, None, item.result
    if isinstance(item, dict):
        key = item.get('receipt', item.get('ticket', item.get('id')))
        evidence = item.get(
            'evidence',
            item.get('state', item.get('status', item.get('outcome'))),
        )
        return (
            default if key is None else key,
            coerce_evidence(evidence),
            item.get('result'),
        )
    if isinstance(item, (tuple, list)) and len(item) >= 2:
        key = item[0]
        if isinstance(key, (PublishReceipt, int, str)):
            return (
                key,
                coerce_evidence(item[1]),
                item[2] if len(item) > 2 else None,
            )

    attached = getattr(item, 'receipt', None)
    if attached is not None:
        return attached, coerce_evidence(item), getattr(item, 'result', item)
    return default, coerce_evidence(item), item
