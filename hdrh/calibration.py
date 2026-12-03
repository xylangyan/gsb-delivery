'''
Multi-station calibration migrations between HdrHistogram instances.

A migration order moves registered observations from a source station
histogram to a target station histogram. The two stations may use different
significant figures or counter word sizes, and several legal source values may
quantize into the same target bucket.

The exit on the source and the entry on the target belong to a single
traceable order: both legs are validated against the *current* counts of their
own station before either leg is committed, so a source-legal order whose
target bucket would overflow is rejected as a whole rather than performing the
exit only. Concurrent submissions are serialized on the target station so the
second order cannot validate against pre-first-commit counts.
'''
from collections import namedtuple

from hdrh.workorder import WorkOrderRejectedException
from hdrh.workorder import _build_result  # pylint: disable=protected-access
from hdrh.workorder import _normalize_items  # pylint: disable=protected-access
from hdrh.workorder import get_work_order_result
from hdrh.workorder import has_work_order
from hdrh.workorder import submit_work_order


class MigrationRejectedException(WorkOrderRejectedException):
    '''Raised when either leg of a migration order fails validation.

    ``source_result`` and ``target_result`` carry the per-bucket base counts,
    line items and final out-of-bound reasons computed with each station's own
    configuration. Neither histogram is modified.
    '''
    def __init__(self, message, source_result=None, target_result=None):
        super(MigrationRejectedException, self).__init__(message)
        self.source_result = source_result
        self.target_result = target_result


MigrationResult = namedtuple('MigrationResult',
                             ['ticket', 'source_result', 'target_result'])


def _validate_leg(histogram, items):
    return _build_result(histogram, items)


def submit_migration(source, target, mappings, ticket=None):
    '''Move registered observations from one station histogram to another.

    Args:
        source: the station histogram losing the observations
        target: the station histogram receiving them
        mappings: ordered migration entries, each one of:
            ``(source_value, target_value, count)``,
            ``(source_value, target_value, count, ticket)`` or a dict with the
            same keys. Source and target values are bucketed independently on
            each station, so several source values may land in one target
            bucket.
        ticket: optional id making the whole migration idempotent and
            traceable as one order on both stations.

    Returns:
        MigrationResult with the accepted source and target WorkOrderResult

    Raises:
        MigrationRejectedException: if either leg ends with a bucket below
            zero or above that station's counter limit. Neither station is
            modified and nothing is encoded.
    '''
    if ticket is not None:
        if has_work_order(source, ticket) != has_work_order(target, ticket):
            raise RuntimeError(
                'Migration ticket %r is only recorded on one station' % ticket)
        if has_work_order(source, ticket):
            return MigrationResult(ticket,
                                   get_work_order_result(source, ticket),
                                   get_work_order_result(target, ticket))

    source_items = []
    target_items = []
    for mapping in mappings:
        source_value, target_value, count, item_ticket = _split_mapping(
            mapping, ticket)
        source_items.append((source_value, -count, item_ticket))
        target_items.append((target_value, count, item_ticket))

    source_items = _normalize_items(source_items, ticket)
    target_items = _normalize_items(target_items, ticket)

    # Validate both legs against the currently committed counts of their own
    # station while holding both station locks, then commit inside the same
    # critical section so no other order can interleave between validation
    # and application.
    first_lock, second_lock = _ordered_locks(source, target)
    with first_lock:
        with second_lock:
            source_result = _validate_leg(source, source_items)
            target_result = _validate_leg(target, target_items)
            source_result.ticket = ticket
            target_result.ticket = ticket
            violations = (source_result.violations or []) + \
                (target_result.violations or [])
            if violations:
                message = '; '.join(violation.reason for violation in violations)
                raise MigrationRejectedException(message, source_result,
                                                  target_result)
            applied_source = submit_work_order(source, source_items, ticket)
            applied_target = submit_work_order(target, target_items, ticket)

    return MigrationResult(ticket, applied_source, applied_target)


def _split_mapping(mapping, default_ticket):
    if isinstance(mapping, dict):
        source_value = mapping['source_value']
        target_value = mapping['target_value']
        count = mapping['count']
        item_ticket = mapping.get('ticket', default_ticket)
    elif isinstance(mapping, (tuple, list)):
        if len(mapping) == 3:
            source_value, target_value, count = mapping
            item_ticket = default_ticket
        elif len(mapping) == 4:
            source_value, target_value, count, item_ticket = mapping
        else:
            raise ValueError(
                'Migration mapping must be (source_value, target_value, '
                'count) or (source_value, target_value, count, ticket): %r'
                % (mapping,))
    else:
        raise ValueError('Unsupported migration mapping: %r' % (mapping,))
    if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
        raise ValueError(
            'Migration count must be a positive integer: %r' % (count,))
    if item_ticket is None:
        item_ticket = default_ticket
    return source_value, target_value, count, item_ticket


def _ordered_locks(source, target):
    source_lock = getattr(source, '_work_order_lock', None)
    target_lock = getattr(target, '_work_order_lock', None)
    if source_lock is None or target_lock is None:
        raise RuntimeError('Migration stations must be HdrHistogram instances')
    if id(source_lock) < id(target_lock):
        return source_lock, target_lock
    return target_lock, source_lock
