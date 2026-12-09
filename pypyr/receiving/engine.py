"""Receiving engine: receipts, attempts, withdrawals, consolidation and
versioned history.

The engine is the public entry point for pipelines and API callers. It keeps
the stable identity lookup (work order + step), keeps attempt state apart from
settled state, and publishes ledgers only after every consolidation gate
passes.
"""
from __future__ import annotations
import json
from pathlib import Path

from pypyr.receiving.errors import ReceivingError, SpecError
from pypyr.receiving.evaluation import (build_account,
                                        evaluate,
                                        merge_closure,
                                        publish,
                                        revision_view)
from pypyr.receiving.ledger import DownstreamLedger
from pypyr.receiving.model import Receipt
from pypyr.receiving.spec import WorkOrderSpec
from pypyr.receiving.store import ReceiptStore

READINESS_FILE = 'readiness.jsonl'
ACCOUNT_FILE = 'accounts.jsonl'
LEDGER_FILE = 'downstream.jsonl'


def _same_ledger(first, second):
    """True when two published ledger records describe the same account."""
    if first.get('fields') != second.get('fields'):
        return False
    if first.get('branch_receipts') != second.get('branch_receipts'):
        return False
    return first.get('consolidated_branches', []) == \
        second.get('consolidated_branches', [])


def _account_from_json(payload):
    """Rehydrate a published Account from its persisted ledger record."""
    from pypyr.receiving.evaluation import Account, FieldValue

    return Account(
        work_order=payload['work_order'],
        revision=payload['revision'],
        fields=payload['fields'],
        field_sources={
            field: FieldValue(field=source['field'],
                              branch=source['branch'],
                              receipt_id=source['receipt_id'],
                              presence=source['presence'],
                              value=source['value'])
            for field, source in payload['field_sources'].items()
        },
        branch_receipts=payload['branch_receipts'],
        consolidated_branches=payload.get('consolidated_branches'))


def receipt_from_mapping(mapping):
    """Build a Receipt from a mapping, requiring explicit identity keys."""
    if not isinstance(mapping, dict):
        raise SpecError('receipt input must be a mapping.')

    allowed = {
        'receipt_id', 'receiptId', 'work_order', 'workOrder', 'step',
        'kind', 'branch', 'outcome', 'fields', 'material', 'revision',
        'actor', 'source', 'swallowed',
    }
    unknown = set(mapping) - allowed
    if unknown:
        raise SpecError(f'receipt input has unknown keys {sorted(unknown)}.')

    def pick(*names, default=None):
        for name in names:
            if name in mapping:
                return mapping[name]
        return default

    receipt_id = pick('receipt_id', 'receiptId')
    work_order = pick('work_order', 'workOrder')
    step = pick('step')

    return Receipt(receipt_id=receipt_id,
                   work_order=work_order,
                   step=step,
                   kind=pick('kind', default='completion'),
                   branch=pick('branch', default='main'),
                   outcome=pick('outcome'),
                   fields=pick('fields', default={}),
                   material=pick('material'),
                   revision=pick('revision', default=1),
                   actor=pick('actor'),
                   source=pick('source'),
                   swallowed=pick('swallowed', default=False))


class ReceivingEngine:
    """Orchestrate receipts and work-order consolidation.

    Attributes:
        root: directory holding the journals and versioned reports.
        store: ReceiptStore for durable formal records.
        spec: WorkOrderSpec of approved work orders.
    """

    def __init__(self, root, spec=None, live_attempt_limit=None):
        """Create an engine rooted at `root`."""
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

        if isinstance(spec, WorkOrderSpec):
            self.spec = spec
        elif spec:
            self.spec = WorkOrderSpec.from_dict(spec)
        else:
            self.spec = WorkOrderSpec()

        self.spec_path = self.root.joinpath('work_orders.json')

        if not self.spec.work_orders and self.spec_path.exists():
            with self.spec_path.open('r', encoding='utf-8') as file:
                self.spec = WorkOrderSpec.from_dict(json.load(file))

        if live_attempt_limit is None:
            self.store = ReceiptStore(self.root)
        else:
            self.store = ReceiptStore(self.root,
                                      live_attempt_limit=live_attempt_limit)

        self.readiness_path = self.root.joinpath(READINESS_FILE)
        self.accounts_path = self.root.joinpath(ACCOUNT_FILE)
        self.ledgers_path = self.root.joinpath(LEDGER_FILE)

    # region spec
    def define_work_order(self, work_order, definition):
        """Add or replace one approved work order definition and persist it."""
        self.spec.add(work_order, definition)
        return self.spec.get(work_order)

    def load_spec_from_file(self, path):
        """Load and keep a work order spec from JSON or YAML."""
        self.spec = WorkOrderSpec.from_file(path)
        return self.spec

    def save_spec(self):
        """Persist the current spec under the engine root."""
        with self.spec_path.open('w', encoding='utf-8') as file:
            json.dump(self.spec.to_json(), file, indent=2, sort_keys=True)
            file.write('\n')

    # endregion spec

    # region receipts
    def receive(self, mapping=None, **kwargs):
        """Record a formal receipt by stable work order and step identity.

        Args:
            mapping: dict receipt input. Either this or keyword args.
            **kwargs: shortcut arguments (work_order, step, receipt_id, etc).

        Returns:
            Receipt: stored record. A duplicate formal receipt returns the
            existing record, never applying it twice.

        Raises:
            DuplicateReceipt: the id exists with different formal content.
            SpecError: missing identity or invalid field type.
        """
        if mapping is not None and kwargs:
            raise SpecError('provide either a receipt mapping or keyword '
                            'arguments, not both.')

        if mapping is not None:
            receipt = receipt_from_mapping(mapping)
        else:
            receipt = receipt_from_mapping(kwargs)

        if receipt.kind == 'attempt':
            return self.store.record_attempt(receipt)
        return self.store.append(receipt)

    def attempt(self, **kwargs):
        """Record a try that cannot settle a step."""
        kwargs.setdefault('kind', 'attempt')
        return self.receive(**kwargs)

    def skip(self, **kwargs):
        """Record a deliberate skip. The step stays not done."""
        kwargs.setdefault('kind', 'skip')
        return self.receive(**kwargs)

    def withdraw_group(self, work_order, group_id, receipt_id=None,
                       revision=1, actor=None, source=None):
        """Retire one approved branch group without touching others."""
        return self.store.append(
            Receipt(
                receipt_id=(receipt_id
                            or f'withdraw:{work_order}:{group_id}:'
                               f'{revision}'),
                work_order=work_order,
                step=group_id,
                kind='withdrawal',
                branch=group_id,
                revision=revision,
                actor=actor,
                source=source,
                outcome=f'withdrawn group {group_id}'))

    # endregion receipts

    # region consolidation
    def work_order_def(self, work_order):
        """Return the approved definition for a work order."""
        return self.spec.get(work_order)

    def readiness(self, work_order, revision=None, previous_account=None):
        """Evaluate a work order revision without publishing."""
        return evaluate(self.spec.get(work_order), self.store,
                        revision=revision,
                        previous=previous_account)

    def publish(self, work_order, revision=None, previous_account=None):
        """Publish a consolidated ledger when the gates allow it."""
        work_order_def = self.spec.get(work_order)
        account = publish(work_order_def, self.store, revision=revision,
                          previous_account=previous_account)
        self._record_account(account)
        return account

    def _published_account_before(self, work_order, revision):
        """Rebuild the published Account immediately before a revision."""
        latest = self.latest_account(work_order, before_revision=revision)
        if latest is None:
            return None
        return _account_from_json(latest)

    def _record_account(self, account):
        """Append the published ledger once per work order revision.

        Re-publishing an unchanged revision is a no-op. Publishing different
        content for an already published revision is refused, because a
        changed consolidation belongs to a new formal revision, not a rewrite
        of history.
        """
        payload = account.to_json()
        existing = self.account_for(account.work_order, account.revision)
        if existing is not None:
            if _same_ledger(existing, payload):
                return
            raise ReceivingError(
                f"work order {account.work_order} revision "
                f"{account.revision} already published different content; "
                "a changed consolidation must use a new revision.")
        write_jsonl(self.accounts_path, payload)

    def accounts(self, work_order=None):
        """Return published ledgers, optionally filtered by work order."""
        rows = read_jsonl(self.accounts_path)
        if work_order is None:
            return rows
        return [row for row in rows if row.get('work_order') == work_order]

    def account_for(self, work_order, revision):
        """Return the published ledger for a revision, or None."""
        for row in self.accounts(work_order):
            if row.get('revision') == revision:
                return row
        return None

    def latest_account(self, work_order, before_revision=None):
        """Return the latest published ledger before a revision, or None."""
        candidates = [row for row in self.accounts(work_order)
                      if before_revision is None
                      or row.get('revision', 0) < before_revision]
        if not candidates:
            return None
        return max(candidates, key=lambda row: row['revision'])

    def record_readiness(self, readiness):
        """Append the full readiness snapshot for audit."""
        payload = readiness.to_json()
        payload['blocking'] = (
            str(readiness.error) if readiness.error else None)
        write_jsonl(self.readiness_path, payload)
        return payload

    def readiness_history(self, work_order=None):
        """Return recorded readiness snapshots."""
        rows = read_jsonl(self.readiness_path)
        if work_order is None:
            return rows
        return [row for row in rows if row.get('work_order') == work_order]

    def revision(self, work_order, revision):
        """Return the historical view of one revision."""
        return revision_view(self.spec.get(work_order), self.store, revision)

    def revisions(self, work_order):
        """Return every formal revision of a work order."""
        return self.store.revisions(work_order)

    def closure(self, work_order, revision, previous_revision=None,
                previous_account=None):
        """Return the consolidation closure for a revision.

        Only ledgers that actually reference this work order revision are
        listed as affected. Independent ledgers never appear.
        """
        account = self.build_account(work_order, revision)
        previous = previous_account
        if previous is None and previous_revision is not None:
            previous = self.build_account(work_order, previous_revision)
        closure = merge_closure(account, previous)
        closure['affected_ledgers'] = sorted(
            ledger.ledger_id for ledger in self.ledgers()
            if ledger.references(work_order, revision))
        return closure

    def build_account(self, work_order, revision, previous_account=None):
        """Evaluate and build a ledger without persisting it."""
        readiness = self.readiness(work_order, revision=revision,
                                   previous_account=previous_account)
        if not readiness.publishable:
            raise readiness.error
        return build_account(self.spec.get(work_order), readiness, self.store)

    def backfill(self, work_order, revision, previous_revision=None,
                 previous_account=None):
        """Complete a missing consolidation and report exactly what it changed.

        Only runs when the revision now passes every gate. The returned
        closure names the fields that differ and the downstream ledgers that
        actually reference this work order revision; independent ledgers are
        not listed.

        Raises:
            PublishBlocked: gates still fail; nothing is written.
        """
        account = self.publish(work_order, revision=revision,
                               previous_account=previous_account)
        if previous_account is None:
            if previous_revision is not None:
                previous_account = self.build_account(work_order,
                                                      previous_revision)
            else:
                previous_account = self._published_account_before(
                    work_order, revision)
        closure = merge_closure(account, previous_account)
        closure['affected_ledgers'] = sorted(
            ledger.ledger_id for ledger in self.ledgers()
            if ledger.references(work_order, revision))
        return closure

    # endregion consolidation

    # region downstream ledgers
    def reference_ledger(self, ledger_id, work_order, revision=-1,
                         fields=None):
        """Record a downstream ledger entry that references a work order."""
        entry = DownstreamLedger(ledger_id=ledger_id,
                                 work_order=work_order,
                                 revision=revision,
                                 fields=fields)
        write_jsonl(self.ledgers_path, entry.to_json())
        return entry

    def ledgers(self, ledger_id=None):
        """Return downstream ledger entries, optionally by ledger id."""
        rows = read_jsonl(self.ledgers_path)
        entries = []
        for row in rows:
            try:
                entries.append(DownstreamLedger.from_json(row))
            except ReceivingError:
                raise
        if ledger_id is None:
            return entries
        return [entry for entry in entries
                if entry.ledger_id == ledger_id]

    # endregion downstream ledgers


def write_jsonl(path, payload):
    """Append one JSON object as a physical line."""
    encoded = json.dumps(payload,
                         sort_keys=True,
                         separators=(',', ':'),
                         ensure_ascii=False,
                         allow_nan=False)
    path = Path(path)
    with path.open('a', encoding='utf-8') as file:
        file.write(encoded)
        file.write('\n')
        file.flush()


def read_jsonl(path):
    """Read all JSON objects from a journal, tolerating an absent file."""
    path = Path(path)
    if not path.exists():
        return []
    rows = []
    with path.open('r', encoding='utf-8') as file:
        for line in file:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows
