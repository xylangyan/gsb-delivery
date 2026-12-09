"""Consolidate receipts for one work order and gate ledger publishing.

Only live, approved branch evidence counts. Withdrawing one branch group never
touches independent groups. Field equality compares JSON type and value; a
missing field and an explicit JSON null remain distinct.
"""
from __future__ import annotations
import copy

from pypyr.receiving.errors import PublishBlocked
from pypyr.receiving.model import (NULL_VALUE,
                                   PLAIN_VALUE,
                                   _normalized_json,
                                   field_presence,
                                   json_equal)

STATE_DONE = 'done'
STATE_PENDING = 'pending'
STATE_SKIPPED = 'skipped'


class StepStatus:
    """Consolidated status for one stable (work order, step) identity.

    Attributes:
        work_order: stable work order.
        step: stable step.
        state: 'done' only when a live completion receipt exists; otherwise
            'pending', or 'skipped' for a deliberate skip.
        branches: branches with live evidence for this step.
        completion_receipts: live completion receipts per branch.
        attempt_count: attempts recorded, including evicted hot.
        swallowed_attempts: attempts whose failure was swallowed.
        source: provenance of the newest settling completion.
    """

    __slots__ = ['work_order', 'step', 'state', 'branches',
                 'completion_receipts', 'attempt_count',
                 'swallowed_attempts', 'source']

    def __init__(self, work_order, step):
        """Initialize a pending step status."""
        self.work_order = work_order
        self.step = step
        self.state = STATE_PENDING
        self.branches = []
        self.completion_receipts = {}
        self.attempt_count = 0
        self.swallowed_attempts = 0
        self.source = None

    @property
    def is_done(self):
        """True when the step has a live completion receipt."""
        return self.state == STATE_DONE

    def to_json(self):
        """Serialize consolidated status."""
        return {
            'work_order': self.work_order,
            'step': self.step,
            'state': self.state,
            'branches': list(self.branches),
            'completion_receipts': {
                branch: receipt.to_json()
                for branch, receipt in self.completion_receipts.items()
            },
            'attempt_count': self.attempt_count,
            'swallowed_attempts': self.swallowed_attempts,
            'source': self.source,
        }


class FieldValue:
    """A present approved field from one branch.

    Attributes:
        field: field name.
        branch: approving branch.
        receipt_id: receipt that supplied the value.
        presence: 'value' or 'null'.
        value: typed JSON value; None when presence == 'null'.
    """

    __slots__ = ['field', 'branch', 'receipt_id', 'presence', 'value']

    def __init__(self, field, branch, receipt_id, presence, value=None):
        """Initialize a present field value."""
        self.field = field
        self.branch = branch
        self.receipt_id = receipt_id
        self.presence = presence
        self.value = copy.deepcopy(value)

    @property
    def is_null(self):
        """True when the branch explicitly supplied JSON null."""
        return self.presence == NULL_VALUE

    def to_json(self):
        """Serialize field evidence, preserving null semantics."""
        return {
            'field': self.field,
            'branch': self.branch,
            'receipt_id': self.receipt_id,
            'presence': self.presence,
            'value': None if self.is_null else copy.deepcopy(self.value),
        }


class FieldConflict:
    """Two or more approving branches disagree on one field's JSON value.

    Attributes:
        field: conflicted field.
        values: FieldValue list, one per present branch.
        previous: previous formal version's FieldValue for the field, if any.
    """

    __slots__ = ['field', 'values', 'previous']

    def __init__(self, field, values, previous=None):
        """Initialize a conflict record."""
        self.field = field
        self.values = values
        self.previous = previous

    def to_json(self):
        """Serialize both sides and the old formal version."""
        return {
            'field': self.field,
            'values': [value.to_json() for value in self.values],
            'previous': self.previous.to_json() if self.previous else None,
        }


class Readiness:
    """Result of evaluating a work order revision for publish.

    Attributes:
        work_order: stable work order.
        revision: formal revision under evaluation.
        publishable: True only when every gate passes.
        steps: dict step -> StepStatus.
        missing_receipts: dict branch -> outstanding receipt entries.
        missing_fields: dict field -> branches lacking an approved value.
        null_fields: dict field -> branches presenting an explicit null.
        fields: dict field -> winning FieldValue when publishable.
        conflicts: dict field -> FieldConflict.
        unapproved_branches: branches with evidence but not approved.
        withdrawn_groups: group ids retired at this revision.
        error: PublishBlocked when not publishable.
    """

    __slots__ = ['work_order', 'revision', 'publishable', 'steps',
                 'missing_receipts', 'missing_fields', 'null_fields',
                 'fields', 'conflicts', 'unapproved_branches',
                 'withdrawn_groups', 'error']

    def __init__(self, work_order, revision):
        """Initialize an unpublishable readiness result."""
        self.work_order = work_order
        self.revision = revision
        self.publishable = False
        self.steps = {}
        self.missing_receipts = {}
        self.missing_fields = {}
        self.null_fields = {}
        self.fields = {}
        self.conflicts = {}
        self.unapproved_branches = []
        self.withdrawn_groups = []
        self.error = None

    @property
    def done_steps(self):
        """Steps whose state is done."""
        return [status for status in self.steps.values() if status.is_done]

    @property
    def pending_steps(self):
        """Steps whose state is pending."""
        return [status for status in self.steps.values()
                if status.state == STATE_PENDING]

    def to_json(self):
        """Serialize the full readiness result."""
        return {
            'work_order': self.work_order,
            'revision': self.revision,
            'publishable': self.publishable,
            'steps': {step: status.to_json()
                      for step, status in self.steps.items()},
            'missing_receipts': {
                branch: list(steps)
                for branch, steps in self.missing_receipts.items()
            },
            'missing_fields': {
                field: sorted(branches)
                for field, branches in self.missing_fields.items()
            },
            'null_fields': {
                field: sorted(branches)
                for field, branches in self.null_fields.items()
            },
            'fields': {field: value.to_json()
                       for field, value in self.fields.items()},
            'conflicts': {field: conflict.to_json()
                          for field, conflict in self.conflicts.items()},
            'unapproved_branches': sorted(self.unapproved_branches),
            'withdrawn_groups': list(self.withdrawn_groups),
        }


class Account:
    """A published ledger for one work order revision.

    Attributes:
        work_order: stable work order.
        revision: published revision.
        fields: consolidated typed field values.
        field_sources: field -> winning FieldValue.
        branch_receipts: branch -> step -> completion receipt id.
        consolidated_branches: live branches that contributed.
    """

    __slots__ = ['work_order', 'revision', 'fields', 'field_sources',
                 'branch_receipts', 'consolidated_branches']

    def __init__(self, work_order, revision, fields=None, field_sources=None,
                 branch_receipts=None, consolidated_branches=None):
        """Initialize a published ledger."""
        self.work_order = work_order
        self.revision = revision
        self.fields = copy.deepcopy(fields or {})
        self.field_sources = dict(field_sources or {})
        self.branch_receipts = copy.deepcopy(branch_receipts or {})
        self.consolidated_branches = list(consolidated_branches or [])

    def to_json(self):
        """Serialize the published ledger."""
        return {
            'work_order': self.work_order,
            'revision': self.revision,
            'fields': copy.deepcopy(self.fields),
            'field_sources': {
                field: source.to_json()
                for field, source in self.field_sources.items()
            },
            'branch_receipts': copy.deepcopy(self.branch_receipts),
            'consolidated_branches': list(self.consolidated_branches),
        }


class RevisionView:
    """What one historic revision looked like in its own journal records.

    Attributes:
        work_order: stable work order.
        revision: formal revision.
        steps: dict step -> StepStatus at this revision.
        fields: dict field -> winning FieldValue, when it published.
        compliance: per-step done/skipped/attempt/swallowed observations.
        sources: receipt and withdrawal sources contributing to the revision.
    """

    __slots__ = ['work_order', 'revision', 'steps', 'fields', 'compliance',
                 'sources']

    def __init__(self, work_order, revision):
        """Initialize an empty revision view."""
        self.work_order = work_order
        self.revision = revision
        self.steps = {}
        self.fields = {}
        self.compliance = []
        self.sources = []

    def to_json(self):
        """Serialize the historical revision view."""
        return {
            'work_order': self.work_order,
            'revision': self.revision,
            'steps': {step: status.to_json()
                      for step, status in self.steps.items()},
            'fields': {field: value.to_json()
                       for field, value in self.fields.items()},
            'compliance': list(self.compliance),
            'sources': list(self.sources),
        }


def _resolved_groups(work_order_def, store, work_order, revision):
    """Return (live branch names, retired group ids) at a revision."""
    retired_groups = set()
    withdrawn_branches = set()
    for group_id in work_order_def.withdrawal_groups:
        if store.group_withdrawn_seq(work_order, group_id, revision):
            retired_groups.add(group_id)
            withdrawn_branches.update(
                work_order_def.withdrawal_groups[group_id])

    live = [branch for branch in work_order_def.branches
            if branch not in withdrawn_branches]
    return live, sorted(retired_groups)


def _collect_steps(work_order_def, store, work_order, revision, live):
    """Build StepStatus for every stable step the live branches require."""
    statuses = {}
    for branch in live:
        for step in work_order_def.branches[branch].required_receipts:
            if step not in statuses:
                statuses[step] = StepStatus(work_order, step)

    for step, status in statuses.items():
        live_completions = {}
        skipped = False
        for branch in live:
            branch_def = work_order_def.branches[branch]
            if step not in branch_def.required_receipts:
                continue
            evidence = store.evidence(work_order, step, branch, revision)
            if evidence.is_done:
                live_completions[branch] = evidence.effective_completion()
                status.branches.append(branch)
            elif evidence.is_skipped:
                skipped = True
                status.branches.append(branch)
            status.attempt_count += evidence.attempt_count
            status.swallowed_attempts += evidence.swallowed_count

        status.completion_receipts = live_completions
        if live_completions:
            status.state = STATE_DONE
            sourced = [(receipt.seq, receipt.source)
                       for receipt in live_completions.values()
                       if receipt.source]
            status.source = max(sourced)[1] if sourced else None
        elif skipped:
            status.state = STATE_SKIPPED
        else:
            status.state = STATE_PENDING
    return statuses


def _collect_fields(work_order_def, store, work_order, revision, live,
                    statuses):
    """Collect per-branch field values for this revision."""
    values_by_field = {}
    missing_fields = {}

    for branch in live:
        branch_def = work_order_def.branches[branch]
        supplied = {}
        for step in branch_def.required_receipts:
            if step not in statuses:
                continue
            completion = statuses[step].completion_receipts.get(branch)
            if completion is None:
                continue
            for field, value in completion.fields.items():
                if field not in branch_def.fields:
                    # Branches only carry fields the spec approves for them.
                    continue
                # The same branch carrying a field on more than one receipt
                # must agree with itself; keep the conflicting evidence.
                supplied.setdefault(field, []).append(
                    (completion.receipt_id, value))

        for field in branch_def.fields:
            receipts = supplied.get(field)
            if not receipts:
                missing_fields.setdefault(field, []).append(branch)
                continue
            signatures = {_normalized_json(value) for _receipt_id, value
                          in receipts}
            if len(signatures) > 1:
                # one branch, several formal receipts, disagreeing values
                for receipt_id, value in receipts:
                    presence, actual = field_presence({field: value}, field)
                    values_by_field.setdefault(field, []).append(
                        FieldValue(field=field, branch=branch,
                                   receipt_id=receipt_id, presence=presence,
                                   value=actual))
                continue
            receipt_id, value = receipts[0]
            presence, actual = field_presence({field: value}, field)
            values_by_field.setdefault(field, []).append(
                FieldValue(field=field, branch=branch,
                           receipt_id=receipt_id, presence=presence,
                           value=actual))

    return values_by_field, missing_fields


def evaluate(work_order_def, store, revision=None, previous=None):
    """Evaluate one work order revision for publish readiness.

    Args:
        work_order_def: WorkOrderDef.
        store: ReceiptStore.
        revision: formal revision to evaluate. Defaults to the max seen.
        previous: previous Account, used to surface the old formal value of a
            conflicted field.

    Returns:
        Readiness. Always returned; when not publishable, `error` carries a
        PublishBlocked with the same readiness attached.
    """
    work_order = work_order_def.work_order
    if revision is None:
        revisions = store.revisions(work_order)
        revision = max(revisions) if revisions else 1

    result = Readiness(work_order, revision)
    live, retired = _resolved_groups(work_order_def, store, work_order,
                                     revision)
    result.withdrawn_groups = retired

    statuses = _collect_steps(work_order_def, store, work_order, revision,
                              live)
    result.steps = statuses

    # Every live branch needs every required receipt as a live completion.
    for branch in live:
        missing = []
        for step in work_order_def.branches[branch].required_receipts:
            evidence = store.evidence(work_order, step, branch, revision)
            if not evidence.is_done:
                missing.append({
                    'step': step,
                    'state': 'skipped' if evidence.is_skipped else 'missing',
                })
        if missing:
            result.missing_receipts[branch] = missing

    # One formal receipt id cannot settle two different branches.
    seen_ids = {}
    for branch in live:
        for step in work_order_def.branches[branch].required_receipts:
            evidence = store.evidence(work_order, step, branch, revision)
            if not evidence.is_done:
                continue
            receipt_id = evidence.effective_completion().receipt_id
            seen_ids.setdefault(receipt_id, []).append(branch)
    for receipt_id, branches in seen_ids.items():
        if len(branches) < 2:
            continue
        for branch in branches[1:]:
            result.missing_receipts.setdefault(branch, []).append({
                'step': '*',
                'state': f'duplicate receipt {receipt_id} '
                         f'already used by {branches[0]}',
            })

    (
        values_by_field,
        missing_fields
    ) = _collect_fields(work_order_def, store, work_order, revision, live,
                        statuses)

    # A required field must be approved by every live branch that the spec
    # requires it from. A branch that does not approve it cannot publish.
    for field in work_order_def.required_fields:
        approvers = [branch for branch in live
                     if field in work_order_def.branches[branch].fields]
        for branch in live:
            if branch not in approvers:
                missing_fields.setdefault(field, []).append(branch)

    result.missing_fields = {
        field: sorted(branches)
        for field, branches in sorted(missing_fields.items())
    }

    # An explicit null is present but is not a value the ledger can publish
    # unless the spec allows that field to be nullable for that branch.
    null_fields = {}
    for field, values in values_by_field.items():
        for value in values:
            if value.is_null:
                branch_def = work_order_def.branches[value.branch]
                if field not in branch_def.nullable_fields:
                    null_fields.setdefault(field, []).append(value.branch)
    result.null_fields = {
        field: sorted(branches)
        for field, branches in sorted(null_fields.items())
    }

    # Conflict: any two present typed JSON values differ. A null and a
    # value conflict; two nulls agree. Missing is handled above, never here.
    previous_sources = previous.field_sources if previous else {}
    for field, values in sorted(values_by_field.items()):
        signatures = set()
        for value in values:
            if value.is_null:
                signatures.add((NULL_VALUE, 'null'))
            else:
                signatures.add((PLAIN_VALUE, _normalized_json(value.value)))
        if len(signatures) > 1:
            result.conflicts[field] = FieldConflict(
                field=field,
                values=values,
                previous=previous_sources.get(field))

    # Unapproved branches with evidence never publish but are surfaced.
    unapproved = set()
    for key, _evidence in store.evidence_for_order(work_order, revision):
        if key[2] not in work_order_def.branches:
            unapproved.add(key[2])
    result.unapproved_branches = sorted(unapproved)

    blocking = []
    if result.missing_receipts:
        blocking.append('missing_receipts')
    if result.missing_fields:
        blocking.append('missing_fields')
    if result.null_fields:
        blocking.append('null_fields')
    if result.conflicts:
        blocking.append('conflicts')

    if not blocking:
        for field, values in values_by_field.items():
            result.fields[field] = values[0]
        result.publishable = True
        return result

    result.error = PublishBlocked(
        f"work order {work_order} revision {revision} cannot publish: "
        f"{', '.join(blocking)}.", readiness=result)
    return result


def build_account(work_order_def, readiness, store):
    """Turn a publishable readiness result into a published ledger."""
    if not readiness.publishable:
        raise PublishBlocked(
            f"work order {readiness.work_order} revision "
            f"{readiness.revision} is not publishable.",
            readiness=readiness)

    fields = {field: copy.deepcopy(value.value)
              for field, value in readiness.fields.items()}

    branch_receipts = {}
    live, _retired = _resolved_groups(work_order_def, store,
                                      readiness.work_order,
                                      readiness.revision)
    for branch in live:
        branch_receipts[branch] = {
            step: store.evidence(readiness.work_order, step, branch,
                                 readiness.revision).effective_completion()
            .receipt_id
            for step in work_order_def.branches[branch].required_receipts
            if store.evidence(readiness.work_order, step, branch,
                              readiness.revision).is_done
        }

    return Account(work_order=readiness.work_order,
                   revision=readiness.revision,
                   fields=fields,
                   field_sources=readiness.fields,
                   branch_receipts=branch_receipts,
                   consolidated_branches=list(live))


def publish(work_order_def, store, revision=None, previous_account=None,
            account_writer=None):
    """Publish one work order revision only if every gate passes.

    Args:
        work_order_def: WorkOrderDef.
        store: ReceiptStore.
        revision: revision to publish. Defaults to the max seen.
        previous_account: prior revision Account, for conflicts and diffs.
        account_writer: optional callable(Account), run after the gate passes.

    Returns:
        Account.

    Raises:
        PublishBlocked: gates failed; nothing was written.
    """
    readiness = evaluate(work_order_def, store, revision=revision,
                         previous=previous_account)
    if not readiness.publishable:
        raise readiness.error

    account = build_account(work_order_def, readiness, store)
    if account_writer is not None:
        account_writer(account)
    return account


def revision_view(work_order_def, store, revision):
    """Describe one historical revision from its own formal records.

    Settlement, skips, withdrawals, swallowed failures and sources are read as
    they stood at that revision; later revisions never rewrite this view.
    """
    view = RevisionView(work_order_def.work_order, revision)
    work_order = work_order_def.work_order
    live, retired = _resolved_groups(work_order_def, store, work_order,
                                     revision)
    statuses = _collect_steps(work_order_def, store, work_order, revision,
                              live)
    view.steps = statuses

    for step, status in statuses.items():
        view.compliance.append({
            'step': step,
            'state': status.state,
            'attempts': status.attempt_count,
            'swallowed_attempts': status.swallowed_attempts,
        })
    for group in retired:
        view.compliance.append({'withdrawn_group': group})

    readiness = evaluate(work_order_def, store, revision=revision)
    view.fields = copy.deepcopy(readiness.fields) if \
        readiness.publishable else {}

    sources = set()
    for _key, evidence in store.evidence_for_order(work_order, revision):
        effective = evidence.effective_completion()
        if effective and effective.source:
            sources.add(effective.source)
        if evidence.skip and evidence.is_skipped and evidence.skip.source:
            sources.add(evidence.skip.source)
    for record in store.group_withdrawal_records(work_order):
        if record.revision <= revision and record.source:
            sources.add(record.source)
    view.sources = sorted(sources)
    return view


def merge_closure(account, previous_account=None):
    """Describe what a consolidation change actually affects.

    Only the consolidated ledger and ledgers that really reference this work
    order revision are affected.

    Args:
        account: published Account.
        previous_account: prior revision Account or None.

    Returns:
        dict with affected work order/revision, changed fields and branches.
    """
    changed_fields = []
    if previous_account is not None:
        all_fields = set(account.fields) | set(previous_account.fields)
        for field in sorted(all_fields):
            old_present = field in previous_account.fields
            new_present = field in account.fields
            if old_present != new_present:
                changed_fields.append(field)
            elif old_present and not json_equal(
                    previous_account.fields[field], account.fields[field]):
                changed_fields.append(field)
    else:
        changed_fields = sorted(account.fields)

    return {
        'work_order': account.work_order,
        'revision': account.revision,
        'affected_branches': list(account.consolidated_branches),
        'changed_fields': changed_fields,
        'ledgers': [],
    }
