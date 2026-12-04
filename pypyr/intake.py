"""Source-scoped intake ledger with auditable, revocable context writes.

The regular pypyr context steps (pypyr.steps.append, pypyr.steps.set and
pypyr.steps.contextmerge) mutate context without remembering who changed what.
A long-running intake process that registers attachment paths on behalf of a
source (e.g. an inbound mail number) needs two extra guarantees:

- On failure, only the paths registered *by that run* are taken back, even
  when another parallel check wrote to the same key in the meantime.
- Every write is auditable afterwards by source id, the actually formatted
  key and the pipeline that performed the write.

This module keeps an append-only ledger inside the context itself, under
:data:`LEDGER_KEY`. The ledger never overwrites the business context: a
revocation replays the inverse of the recorded operations one by one and,
where a later independent run replaced the same binding, leaves that binding
alone and reports a conflict instead of clobbering it.

Only the current first-version key shapes are supported: Mapping, list and
plain formatted keys. Nested hierarchy inside a Mapping merge is walked, but a
nested container that another run swapped out is reported as a conflict.
"""
from collections.abc import Mapping
from copy import deepcopy
import logging

from pypyr.errors import IntakeConflictError

logger = logging.getLogger(__name__)

#: Context key under which the ledger list lives.
LEDGER_KEY = '_intakeLedger'

#: Sentinel for "key did not exist", distinct from a stored None value.
_MISSING = object()


# region ledger plumbing
def _get_ledger(context):
    """Return the ledger list, creating an empty one on first use."""
    ledger = context.get(LEDGER_KEY, None)
    if ledger is None:
        ledger = []
        context[LEDGER_KEY] = ledger
    return ledger


def _resolve_pipeline(context, pipeline):
    """Resolve the calling pipeline name, defaulting to the active scope."""
    if pipeline:
        return pipeline

    if context.is_in_pipeline_scope:
        return context.current_pipeline.name

    return None


def _type_name(value):
    """Return a stable type label for audit records."""
    if value is _MISSING:
        return 'missing'
    return type(value).__name__


def _repr_truncated(value, limit=120):
    """Return a bounded repr so a huge list doesn't flood the audit trail."""
    if value is _MISSING:
        return 'missing'
    text = repr(value)
    if len(text) > limit:
        return text[:limit - 3] + '...'
    return text


def _new_entry(ledger, source, pipeline, kind, op, path, target,
               created, before):
    """Build a ledger entry with a monotonically increasing id."""
    entry = {
        'id': len(ledger) + 1,
        'source': source,
        'pipeline': pipeline,
        'kind': kind,
        'op': op,
        'path': list(path),
        'key': path[0],
        'targetId': id(target) if target is not _MISSING else None,
        'created': created,
        'beforeType': _type_name(before),
        'beforeRepr': _repr_truncated(before),
        'afterType': None,
        'afterRepr': None,
        'status': 'active',
        'conflict': None,
    }
    return entry


def _walk_path(context, path):
    """Walk a formatted key path.

    Returns the parent container and the leaf key, or (None, None) when an
    intermediate container is missing or no longer a Mapping.
    """
    parent = context
    for key in path[:-1]:
        value = parent.get(key, _MISSING)
        if value is _MISSING or not isinstance(value, Mapping):
            return None, None
        parent = value
    return parent, path[-1]


# endregion ledger plumbing

# region tracked writes
def track_append(context, source, key, add_me, pipeline=None, unpack=False):
    """Append to a context list and record the append in the ledger.

    The key is formatted against the context *now*, so the audit trail stores
    the key that was actually written, not the formatting expression. When the
    key does not exist yet, a new list is created and the entry remembers that
    it owns the binding.

    Args:
        context (pypyr.context.Context): Mutable pipeline context.
        source (str): Source/intake number scoping this write.
        key (str): Target key, may contain formatting expressions such as
            '{bucket}'.
        add_me (any): Item or items to append.
        pipeline (str): Optional. Name of the calling pipeline. Defaults to
            the currently active pipeline scope.
        unpack (bool): If True, extend with each item in add_me individually.

    Returns:
        dict: The ledger entry that was recorded.
    """
    ledger = _get_ledger(context)
    pipeline = _resolve_pipeline(context, pipeline)
    formatted_key = context.get_formatted_value(key)
    path = [formatted_key]

    existing = context.get(formatted_key, _MISSING)
    created = existing is _MISSING or existing is None

    if created:
        target = []
        context[formatted_key] = target
        snapshot = []
    else:
        target = existing
        snapshot = list(target)

    items = list(add_me) if unpack else [add_me]
    target.extend(items)

    entry = _new_entry(ledger, source, pipeline, 'append',
                       'extend' if unpack else 'append',
                       path, target, created, snapshot)
    entry['items'] = list(items)
    entry['snapshot'] = snapshot
    entry['afterType'] = _type_name(target)
    entry['afterRepr'] = _repr_truncated(target)
    ledger.append(entry)

    logger.debug("intake %s appended %d item(s) to key %r via %s",
                 source, len(items), formatted_key, pipeline)
    return entry


def track_set(context, source, key, value, pipeline=None, op='set'):
    """Bind a context key to a value and record the binding in the ledger.

    A binding remembers both the previous value reference and the id of the
    newly installed value, so revocation can tell a still-valid binding apart
    from a later independent replacement.

    Args:
        context (pypyr.context.Context): Mutable pipeline context.
        source (str): Source/intake number scoping this write.
        key (str): Target key, may contain formatting expressions.
        value (any): Value to bind.
        pipeline (str): Optional. Name of the calling pipeline.
        op (str): Operational label, 'set' or 'merge' for audit purposes.

    Returns:
        dict: The ledger entry that was recorded.
    """
    ledger = _get_ledger(context)
    pipeline = _resolve_pipeline(context, pipeline)
    formatted_key = context.get_formatted_value(key)
    path = [formatted_key]

    before = context.get(formatted_key, _MISSING)
    created = before is _MISSING

    context[formatted_key] = value

    entry = _new_entry(ledger, source, pipeline, 'bind', op, path,
                       value, created, before)
    entry['beforeVal'] = before
    entry['afterType'] = _type_name(value)
    entry['afterRepr'] = _repr_truncated(value)
    ledger.append(entry)

    logger.debug("intake %s bound key %r via %s (op=%s)",
                 source, formatted_key, pipeline, op)
    return entry


def track_merge(context, source, merge_me, pipeline=None):
    """Merge a Mapping into context while recording every overwrite.

    Mirrors Context.merge semantics for the supported first-version types:
    nested Mappings recurse, lists extend/add, everything else overwrites.
    Keys are formatted as they are visited, so the ledger keeps the actual
    formatted key paths.

    Args:
        context (pypyr.context.Context): Mutable pipeline context.
        source (str): Source/intake number scoping this write.
        merge_me (Mapping): The mapping to merge.
        pipeline (str): Optional. Name of the calling pipeline.

    Returns:
        list[dict]: All ledger entries recorded by this merge.
    """
    ledger = _get_ledger(context)
    pipeline = _resolve_pipeline(context, pipeline)
    recorded = []

    def merge_recurse(current, raw_node, path):
        """Walk one level of the raw merge mapping.

        current is the live context container at path; raw_node is the still
        unformatted source mapping. Keys and leaf values are formatted only
        when they are applied, mirroring Context.merge.
        """
        for raw_key, raw_value in raw_node.items():
            key = context.get_formatted_value(raw_key)
            child_path = path + [key]
            existing = current.get(key, _MISSING)

            if isinstance(raw_value, Mapping):
                if existing is not _MISSING and isinstance(existing, Mapping):
                    merge_recurse(existing, raw_value, child_path)
                    continue

                value = context.get_formatted_value(raw_value)
                entry = _bind_merge(current, key, value, child_path,
                                    existing, source, pipeline, ledger)
            elif isinstance(raw_value, list):
                value = context.get_formatted_value(raw_value)
                if existing is not _MISSING and isinstance(existing, list):
                    snapshot = list(existing)
                    existing.extend(value)
                    entry = _new_entry(ledger, source, pipeline,
                                       'append', 'merge', child_path,
                                       existing, False, snapshot)
                    entry['items'] = list(value)
                    entry['snapshot'] = snapshot
                    entry['afterType'] = _type_name(existing)
                    entry['afterRepr'] = _repr_truncated(existing)
                    ledger.append(entry)
                else:
                    entry = _bind_merge(current, key, list(value),
                                        child_path, existing,
                                        source, pipeline, ledger)
            else:
                value = context.get_formatted_value(raw_value)
                entry = _bind_merge(current, key, value, child_path,
                                    existing, source, pipeline, ledger)

            recorded.append(entry)

    merge_recurse(context, merge_me, [])
    logger.debug("intake %s merged %d tracked change(s) via %s",
                 source, len(recorded), pipeline)
    return recorded


def _bind_merge(current, key, value, path, existing, source, pipeline,
                ledger):
    """Record and apply an overwrite binding discovered during a merge."""
    entry = _new_entry(ledger, source, pipeline, 'bind', 'merge', path,
                       value, existing is _MISSING, existing)
    entry['beforeVal'] = existing
    entry['afterType'] = _type_name(value)
    entry['afterRepr'] = _repr_truncated(value)
    current[key] = value
    ledger.append(entry)
    return entry


# endregion tracked writes

# region revocation
def revoke(context, source, raise_on_conflict=True):
    """Revoke every still-active ledger entry belonging to a source.

    Entries are replayed in reverse order. An append is undone by removing
    exactly that run's slice from the live list; a binding is undone only when
    the installed value is still the object recorded in the entry. Where a
    later, independent run replaced the same binding, the business context is
    left untouched and the entry is marked 'conflict' rather than being
    clobbered. Revoked and conflict entries stay in the ledger so the whole
    take/revoke history stays auditable by source id.

    Args:
        context (pypyr.context.Context): Mutable pipeline context.
        source (str): Source/intake number whose writes are revoked.
        raise_on_conflict (bool): If True, raise IntakeConflictError after
            revoking everything that could still be revoked. If False, just
            return the result with the conflicts listed.

    Returns:
        dict: {'source', 'revoked', 'conflicts'}. 'revoked' holds copies of
        the revoked entries; 'conflicts' describes entries left untouched.

    Raises:
        IntakeConflictError: When at least one entry could not be revoked and
            raise_on_conflict is True.
    """
    ledger = _get_ledger(context)
    entries = [entry for entry in ledger
               if entry['source'] == source and entry['status'] == 'active']
    revoked = []
    conflicts = []

    for entry in reversed(entries):
        if entry['kind'] == 'append':
            outcome = _revoke_append(context, entry)
        else:
            outcome = _revoke_bind(context, entry)

        if outcome is None:
            entry['status'] = 'revoked'
            revoked.append(_public_entry(entry))
        else:
            logger.warning("intake %s revocation conflict at %s: %s",
                           source, entry['path'], outcome['reason'])
            entry['status'] = 'conflict'
            entry['conflict'] = outcome
            conflicts.append(outcome)

    result = {'source': source,
              'revoked': revoked,
              'conflicts': conflicts}

    if conflicts and raise_on_conflict:
        raise IntakeConflictError(source, conflicts, revoked)

    logger.info("intake %s revoked %d entry/entries, %d conflict(s)",
                source, len(revoked), len(conflicts))
    return result


def _revoke_append(context, entry):
    """Undo one append entry. Return a conflict dict or None on success."""
    parent, leaf = _walk_path(context, entry['path'])
    if parent is None:
        return _conflict(entry, 'binding-replaced',
                         'the container no longer exists or is not a Mapping')

    current = parent.get(leaf, _MISSING)
    if current is _MISSING:
        return _conflict(entry, 'binding-removed',
                         'the target key was removed after registration')

    if not isinstance(current, list) or id(current) != entry['targetId']:
        return _conflict(entry, 'binding-replaced',
                         'the target list was replaced by another run')

    snapshot = entry['snapshot']
    if list(current[:len(snapshot)]) != snapshot:
        return _conflict(entry, 'list-content-changed',
                         'items preceding this registration were modified')

    start = len(snapshot)
    stop = start + len(entry['items'])
    if list(current[start:stop]) != entry['items']:
        return _conflict(entry, 'list-content-changed',
                         'the registered items moved or changed')

    del current[start:stop]

    if entry['created'] and not current:
        del parent[leaf]

    return None


def _revoke_bind(context, entry):
    """Undo one binding entry. Return a conflict dict or None on success."""
    parent, leaf = _walk_path(context, entry['path'])
    if parent is None:
        return _conflict(entry, 'binding-replaced',
                         'the container no longer exists or is not a Mapping')

    current = parent.get(leaf, _MISSING)
    before = entry['beforeVal']

    if current is _MISSING:
        if entry['created']:
            # someone already removed a binding this run had created.
            return None
        return _conflict(entry, 'binding-removed',
                         'the binding was removed after registration')

    if id(current) != entry['targetId']:
        return _conflict(entry, 'binding-replaced',
                         'a later independent run rebound this key')

    if entry['created']:
        del parent[leaf]
    else:
        parent[leaf] = before

    return None


def _conflict(entry, reason, detail):
    """Build a serializable conflict description."""
    return {'path': entry['path'],
            'source': entry['source'],
            'pipeline': entry['pipeline'],
            'op': entry['op'],
            'reason': reason,
            'detail': detail}


# endregion revocation

# region audit
def get_ledger(context, source=None):
    """Return a deep-copied, read-only view of ledger entries.

    Args:
        context (pypyr.context.Context): Pipeline context holding the ledger.
        source (str): Optional. Filter the view to one source/intake number.

    Returns:
        list[dict]: Copies of ledger entries, oldest first. Internal live
        object references (beforeVal) are stripped from the public view.
    """
    ledger = context.get(LEDGER_KEY, [])
    entries = ledger if source is None else [
        entry for entry in ledger if entry['source'] == source]

    return [_public_entry(entry) for entry in entries]


def get_sources(context):
    """Return the distinct source ids currently in the ledger, in order."""
    seen = []
    for entry in context.get(LEDGER_KEY, []):
        source = entry['source']
        if source not in seen:
            seen.append(source)
    return seen


def _public_entry(entry):
    """Return a serializable copy of an entry without live references."""
    view = deepcopy(entry)
    view.pop('beforeVal', None)
    return view


# endregion audit
