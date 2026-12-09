"""Append-only local journal for formal receipts.

The store keeps durable receipts on disk and projects bounded in-memory
indexes:
- by receipt id, for idempotent resubmission checks;
- by a content fingerprint independent of receipt id and write time;
- by (work order, step, branch, revision), for branch lookup.

Formal completion, skip and withdrawal records share one journal so their
order is unambiguous. A separate `attempts` journal records try-level
history that must not settle a step.

Memory rule: per identity only the latest formal record and the most recent
`live_attempt_per_identity` distinct attempts are kept hot. Peak memory is
therefore bounded by the count of active identities, not by the length of the
retry history.
"""
from __future__ import annotations
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import threading

from pypyr.receiving.errors import (DuplicateReceipt,
                                    ReceivingError,
                                    SpecError)
from pypyr.receiving.model import Receipt

logger = logging.getLogger(__name__)

RECEIPT_FILE = 'receipts.jsonl'
ATTEMPT_FILE = 'attempts.jsonl'

# With a fixed number of active pieces, peak memory must not grow with old
# attempts. The hot store keeps only this many distinct attempts per
# (work order, step, branch, revision).
DEFAULT_LIVE_ATTEMPT_LIMIT = 8


def _json_line(payload):
    """Encode payload as one physical JSON line."""
    return json.dumps(payload,
                      sort_keys=True,
                      separators=(',', ':'),
                      ensure_ascii=False,
                      allow_nan=False)


class StepEvidence:
    """Bounded live evidence for one (work order, step, branch, revision).

    Attributes:
        work_order, step, branch, revision: identity.
        completion: latest completion Receipt, or None.
        skip: latest skip Receipt, or None.
        attempts: up to `live_attempt_limit` latest attempt Receipts.
        attempt_count: total attempts recorded for this identity.
        swallowed_count: total attempts whose failure was swallowed.
        group_withdrawn_seq: seq of the newest withdrawal covering this
            branch and revision, or 0.
    """

    __slots__ = ['work_order', 'step', 'branch', 'revision', 'completion',
                 'skip', 'attempts', 'attempt_count', 'swallowed_count',
                 'group_withdrawn_seq']

    def __init__(self, work_order, step, branch, revision):
        """Initialize empty evidence."""
        self.work_order = work_order
        self.step = step
        self.branch = branch
        self.revision = revision
        self.completion = None
        self.skip = None
        self.attempts = []
        self.attempt_count = 0
        self.swallowed_count = 0
        self.group_withdrawn_seq = 0

    @property
    def is_done(self):
        """True only when the newest formal record is a live completion.

        A skip written after a completion retires that completion, so a
        completed piece later deliberately skipped is not still reported done.
        """
        if self.completion is None:
            return False
        if self.completion.seq <= self.group_withdrawn_seq:
            return False
        if self.skip is not None and self.skip.seq > self.completion.seq:
            return False
        return True

    @property
    def is_skipped(self):
        """True when the newest formal record is a live skip."""
        if self.skip is None or self.skip.seq <= self.group_withdrawn_seq:
            return False
        if self.completion is not None and self.completion.seq > self.skip.seq:
            return False
        return True

    def effective_completion(self):
        """Return the completion that settles this step, or None."""
        return self.completion if self.is_done else None

    def push_attempt(self, receipt, limit):
        """Record one attempt, keeping only the newest `limit` distinct."""
        self.attempt_count += 1
        if receipt.swallowed:
            self.swallowed_count += 1
        self.attempts.append(receipt)
        if limit and len(self.attempts) > limit:
            # Evict old attempts from the hot index only; the attempts
            # journal keeps the historical line on disk.
            del self.attempts[:-limit]

    def to_json(self):
        """Serialize evidence for reports."""
        return {
            'work_order': self.work_order,
            'step': self.step,
            'branch': self.branch,
            'revision': self.revision,
            'completion': (
                self.completion.to_json() if self.completion else None),
            'skip': self.skip.to_json() if self.skip else None,
            'attempts': [attempt.to_json() for attempt in self.attempts],
            'attempt_count': self.attempt_count,
            'swallowed_count': self.swallowed_count,
            'group_withdrawn_seq': self.group_withdrawn_seq,
        }


class ReceiptStore:
    """Durable receipt journal with bounded in-memory formal indexes.

    Attributes:
        root: directory containing `receipts.jsonl` and `attempts.jsonl`.
        live_attempt_limit: max distinct attempts kept hot per identity.
        next_seq: next journal sequence number.
    """

    def __init__(self, root, live_attempt_limit=DEFAULT_LIVE_ATTEMPT_LIMIT):
        """Open or create the journal under root."""
        if isinstance(live_attempt_limit, bool) or not isinstance(
                live_attempt_limit, int):
            raise SpecError('live_attempt_limit must be an integer.')
        if live_attempt_limit < 0:
            raise SpecError('live_attempt_limit must be >= 0.')

        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.live_attempt_limit = live_attempt_limit
        self._lock = threading.RLock()

        self.receipts_path = self.root.joinpath(RECEIPT_FILE)
        self.attempts_path = self.root.joinpath(ATTEMPT_FILE)

        self._by_id = {}
        self._by_fingerprint = {}
        self._evidence = {}
        self._withdrawals = {}
        self._attempt_history_count = 0
        self.next_seq = 1

        self._load()

    # region journal io
    def _load(self):
        """Replay both journals into bounded in-memory indexes."""
        self._load_formal_journal()
        self._load_attempt_journal()

    def _load_formal_journal(self):
        """Replay the formal journal."""
        if not self.receipts_path.exists():
            return

        with self.receipts_path.open('r', encoding='utf-8') as file:
            for line_number, line in enumerate(file, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError as err:
                    raise ReceivingError(
                        f"{self.receipts_path}:{line_number}: malformed "
                        f"journal line: {err}") from err
                try:
                    receipt = Receipt.from_json(payload)
                    self._replay(receipt)
                except (ReceivingError, SpecError) as err:
                    raise ReceivingError(
                        f"{self.receipts_path}:{line_number}: corrupt "
                        f"receipt: {err}") from err

        logger.debug("replayed %d formal records from %s", len(self._by_id),
                     self.receipts_path)

    def _load_attempt_journal(self):
        """Stream the attempt journal into bounded hot evidence.

        Every attempt line advances the sequence counter and the per-identity
        attempt count. Only the newest `live_attempt_limit` records per
        identity stay in memory, and no attempt enters the global id map, so
        peak memory does not grow with attempt history.
        """
        if not self.attempts_path.exists():
            return

        with self.attempts_path.open('r', encoding='utf-8') as file:
            for line_number, line in enumerate(file, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError as err:
                    raise ReceivingError(
                        f"{self.attempts_path}:{line_number}: malformed "
                        f"journal line: {err}") from err
                try:
                    receipt = Receipt.from_json(payload)
                    receipt.validate()
                except (ReceivingError, SpecError) as err:
                    raise ReceivingError(
                        f"{self.attempts_path}:{line_number}: corrupt "
                        f"attempt: {err}") from err

                self.next_seq = max(self.next_seq, receipt.seq + 1)
                evidence = self._evidence_for(receipt.work_order,
                                              receipt.step,
                                              receipt.branch,
                                              receipt.revision)
                evidence.push_attempt(receipt, self.live_attempt_limit)
                self._attempt_history_count += 1

    def _append_line(self, path, payload):
        """Append one JSON line and fsync it before returning."""
        encoded = _json_line(payload)
        with path.open('a', encoding='utf-8') as file:
            file.write(encoded)
            file.write('\n')
            file.flush()
            # Durability first: an acknowledged receipt must survive a
            # restart even if the caller dies before outer confirmation.
            os.fsync(file.fileno())

    # endregion journal io

    # region projections
    def _evidence_for(self, work_order, step, branch, revision):
        """Get or create bounded evidence for one identity."""
        key = (work_order, step, branch, revision)
        evidence = self._evidence.get(key)
        if evidence is None:
            evidence = StepEvidence(work_order, step, branch, revision)
            self._evidence[key] = evidence
        return evidence

    def _replay(self, receipt):
        """Apply a replayed formal record without duplicate checks."""
        receipt.validate()
        self.next_seq = max(self.next_seq, receipt.seq + 1)
        self._by_id[receipt.receipt_id] = receipt
        self._by_fingerprint.setdefault(receipt.fingerprint, receipt)
        self._index(receipt)

    def _index(self, receipt):
        """Index a formal record by identity and sequence."""
        if receipt.kind == 'withdrawal':
            key = (receipt.work_order, receipt.branch, receipt.revision)
            prior = self._withdrawals.get(key)
            if prior is None or prior.seq <= receipt.seq:
                self._withdrawals[key] = receipt
            return

        evidence = self._evidence_for(receipt.work_order,
                                      receipt.step,
                                      receipt.branch,
                                      receipt.revision)
        if receipt.kind == 'completion':
            if evidence.completion is None or evidence.completion.seq < \
                    receipt.seq:
                evidence.completion = receipt
        elif receipt.kind == 'skip':
            if evidence.skip is None or evidence.skip.seq < receipt.seq:
                evidence.skip = receipt
        elif receipt.kind == 'attempt':
            evidence.push_attempt(receipt, self.live_attempt_limit)
            self._attempt_history_count += 1

    def _check_duplicate(self, receipt):
        """Return the existing identical receipt, or raise on a clash."""
        existing = self._by_id.get(receipt.receipt_id)
        if existing is not None:
            if existing.fingerprint == receipt.fingerprint:
                return existing
            raise DuplicateReceipt(
                f"receipt id {receipt.receipt_id!r} already exists with "
                "different formal content.")

        matched = self._by_fingerprint.get(receipt.fingerprint)
        if matched is not None:
            raise DuplicateReceipt(
                f"receipt {receipt.receipt_id!r} repeats formal content of "
                f"receipt {matched.receipt_id!r} under a new id; treat as "
                "already applied.")
        return None

    # endregion projections

    # region public api
    def append(self, receipt):
        """Durably append one formal record.

        Duplicate formal content is rejected, never applied twice, so replaying
        a pipeline step cannot double-process a work order.

        Args:
            receipt: Receipt. Validated on append.

        Returns:
            Receipt: the stored receipt, with assigned seq and write time.

        Raises:
            DuplicateReceipt: receipt identity or formal content repeats.
            SpecError: invalid receipt.
        """
        if receipt.kind == 'attempt':
            raise SpecError('route attempts through record_attempt().')

        with self._lock:
            existing = self._check_duplicate(receipt)
            if existing is not None:
                return existing

            receipt.validate()
            receipt.seq = self.next_seq
            if receipt.written_at is None:
                receipt.written_at = datetime.now(timezone.utc).isoformat()
            receipt.digest_value = receipt.fingerprint

            try:
                self._append_line(self.receipts_path, receipt.to_json())
            except OSError as err:
                raise ReceivingError(
                    f"could not persist receipt {receipt.receipt_id!r}: "
                    f"{err}") from err

            self.next_seq += 1
            self._by_id[receipt.receipt_id] = receipt
            self._by_fingerprint[receipt.fingerprint] = receipt
            self._index(receipt)
            return receipt

    def record_attempt(self, receipt):
        """Append one attempt record.

        Attempts are try-level history: they never settle a step. A step is
        done only when a completion receipt exists for its stable identity.

        Attempts are deliberately kept out of the global id/fingerprint maps.
        Only the bounded hot attempts per identity are remembered in memory,
        so a growing attempt history does not grow peak memory while the
        number of active pieces stays the same.

        Args:
            receipt: Receipt with kind='attempt'.

        Returns:
            Receipt: the stored attempt.

        Raises:
            DuplicateReceipt: an identical hot attempt repeats under a new id.
            SpecError: invalid attempt.
        """
        if receipt.kind != 'attempt':
            raise SpecError('the attempt journal accepts kind="attempt" only.')

        with self._lock:
            receipt.validate()

            hot = self._evidence.get((receipt.work_order, receipt.step,
                                      receipt.branch, receipt.revision))
            if hot is not None:
                for existing in hot.attempts:
                    if existing.receipt_id == receipt.receipt_id:
                        if existing.fingerprint == receipt.fingerprint:
                            return existing
                        raise DuplicateReceipt(
                            f"attempt id {receipt.receipt_id!r} already "
                            "exists with different content.")

            receipt.seq = self.next_seq
            if receipt.written_at is None:
                receipt.written_at = datetime.now(timezone.utc).isoformat()
            receipt.digest_value = receipt.fingerprint

            try:
                self._append_line(self.attempts_path, receipt.to_json())
            except OSError as err:
                raise ReceivingError(
                    f"could not persist attempt {receipt.receipt_id!r}: "
                    f"{err}") from err

            self.next_seq += 1
            evidence = self._evidence_for(receipt.work_order,
                                          receipt.step,
                                          receipt.branch,
                                          receipt.revision)
            evidence.push_attempt(receipt, self.live_attempt_limit)
            self._attempt_history_count += 1
            return receipt

    def get_receipt(self, receipt_id):
        """Return receipt by id or None."""
        return self._by_id.get(receipt_id)

    def evidence(self, work_order, step, branch, revision):
        """Return live evidence for one identity.

        The result resolves the group withdrawal covering this branch up to
        this revision.
        """
        key = (work_order, step, branch, revision)
        evidence = self._evidence.get(key)
        if evidence is None:
            evidence = StepEvidence(work_order, step, branch, revision)
        evidence.group_withdrawn_seq = self.group_withdrawn_seq(
            work_order, branch, revision)
        return evidence

    def group_withdrawn_seq(self, work_order, group, revision):
        """Newest withdrawal seq for group at or before revision."""
        highest = 0
        for (wo, group_id, record_revision), receipt in \
                self._withdrawals.items():
            if wo == work_order and group_id == group and \
                    record_revision <= revision and receipt.seq > highest:
                highest = receipt.seq
        return highest

    def revisions(self, work_order):
        """Return formal revisions that have records."""
        revisions = {key[3] for key in self._evidence if key[0] == work_order}
        revisions.update(revision for wo, _group, revision in
                         self._withdrawals if wo == work_order)
        return sorted(revisions)

    def evidence_for_order(self, work_order, revision=None):
        """Return (key, evidence) pairs for one work order."""
        return [
            (key, evidence)
            for key, evidence in self._evidence.items()
            if key[0] == work_order
            and (revision is None or key[3] == revision)
        ]

    def group_withdrawal_records(self, work_order):
        """Return all withdrawal records for one work order, by seq."""
        return sorted(
            (receipt for (wo, _group, _revision), receipt in
             self._withdrawals.items() if wo == work_order),
            key=lambda receipt: receipt.seq)

    def attempts_for_identity(self, work_order, step, branch, revision):
        """Return hot attempt records for one identity."""
        evidence = self._evidence.get((work_order, step, branch, revision))
        return list(evidence.attempts) if evidence else []

    @property
    def attempt_history_count(self):
        """Total attempts ever recorded, including evicted from hot."""
        return self._attempt_history_count

    @property
    def hot_attempt_count(self):
        """Attempts currently retained in hot indexes."""
        return sum(len(evidence.attempts) for evidence in
                   self._evidence.values())

    @property
    def hot_identity_count(self):
        """Identities currently retained in hot indexes."""
        return len(self._evidence)

    def receipt_ids(self):
        """All receipt ids known to the journal, in journal order."""
        return list(self._by_id)

    # endregion public api
