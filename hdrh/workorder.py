'''
Grouped, signed correction work orders for HdrHistogram.

A work order bundles several signed corrections (positive re-recordings and
negative withdrawals of previously misreported counts) against one histogram.
Each correction is bucketed with the histogram's own current configuration and
the whole order is validated on the *net* count of every actual target bucket:
a bucket may transiently leave the counter range while the order is replayed as
long as a later correction in the same order brings it back, but the final
count of every bucket must stay within the range of the histogram counter
word size (zero included).

A rejected order never mutates the histogram and never reaches the encoder, so
a counter wrap can never be hidden behind an adjusted ``total_count``.

Accepted orders are recorded in a per-histogram ledger keyed by ticket so a
signed ticket can be replayed idempotently and the original line items can be
traced back from the bucket results.
'''
from collections import OrderedDict
from collections import namedtuple
import sys

WorkOrderItem = namedtuple('WorkOrderItem', ['order', 'ticket', 'value', 'delta'])

BucketResult = namedtuple('BucketResult',
                          ['counts_index', 'lowest_value', 'highest_value',
                           'base_count', 'net_delta', 'final_count',
                           'values', 'tickets', 'items'])

BucketViolation = namedtuple('BucketViolation',
                             ['counts_index', 'lowest_value', 'highest_value',
                              'base_count', 'net_delta', 'final_count',
                              'reason', 'items'])


class WorkOrderRejectedException(Exception):
    '''Raised when a work order cannot be applied to a histogram.

    The :class:`WorkOrderResult` describing the rejection (base counts, line
    items and the per-bucket out-of-bound reason) is attached as ``result``.
    '''
    def __init__(self, message, result=None):
        super(WorkOrderRejectedException, self).__init__(message)
        self.result = result


class WorkOrderResult():
    '''Outcome of validating (and possibly applying) one work order.'''
    def __init__(self, ticket, items, bucket_results, violations,
                 total_count_before, total_count_after, applied):
        self.ticket = ticket
        self.items = items
        self.bucket_results = bucket_results
        self.violations = violations
        self.total_count_before = total_count_before
        self.total_count_after = total_count_after
        self.net_total = total_count_after - total_count_before
        self.accepted = not violations
        self.applied = applied

    def non_empty_buckets(self):
        return [bucket for bucket in self.bucket_results
                if bucket.final_count or bucket.net_delta]


def _work_order_ledger(histogram):
    ledger = getattr(histogram, '_work_order_ledger', None)
    if ledger is None:
        ledger = OrderedDict()
        histogram._work_order_ledger = ledger
    return ledger


def get_work_order_result(histogram, ticket):
    '''Return the stored result of an already accepted ticket, or None.'''
    return _work_order_ledger(histogram).get(ticket)


def has_work_order(histogram, ticket):
    return ticket in _work_order_ledger(histogram)


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _normalize_item(raw_item, default_ticket, position):
    if isinstance(raw_item, WorkOrderItem):
        value, delta, item_ticket = raw_item.value, raw_item.delta, raw_item.ticket
    elif isinstance(raw_item, dict):
        value = raw_item['value']
        delta = raw_item['delta']
        item_ticket = raw_item.get('ticket', default_ticket)
    elif isinstance(raw_item, (tuple, list)):
        if len(raw_item) == 2:
            value, delta = raw_item
            item_ticket = default_ticket
        elif len(raw_item) == 3:
            value, delta, item_ticket = raw_item
        else:
            raise ValueError('Work order item must be (value, delta) or '
                             '(value, delta, ticket): %r' % (raw_item,))
    else:
        raise ValueError('Unsupported work order item: %r' % (raw_item,))
    if not _is_int(value):
        raise ValueError('Work order value must be an integer: %r' % (value,))
    if not _is_int(delta) or delta == 0:
        raise ValueError('Work order delta must be a non-zero integer: %r' % (delta,))
    if item_ticket is None:
        item_ticket = default_ticket
    return WorkOrderItem(position, item_ticket, value, delta)


def _normalize_items(raw_items, default_ticket):
    return [_normalize_item(raw_item, default_ticket, position)
            for position, raw_item in enumerate(raw_items)]


def _counter_limit(histogram):
    return (1 << (histogram.word_size * 8)) - 1


def _build_result(histogram, items):
    '''Aggregate the normalized items per actual bucket and validate nets.

    Only the final per-bucket count is checked against the counter range, so a
    mid-order overflow or underflow cancelled by a later item is accepted.
    '''
    grouped = OrderedDict()
    for item in items:
        if item.value < 0:
            raise WorkOrderRejectedException(
                'Work order value %d is outside the tracked range' % item.value)
        counts_index = histogram._counts_index_for(item.value)  # pylint: disable=protected-access
        if counts_index < 0 or counts_index >= histogram.counts_len:
            raise WorkOrderRejectedException(
                'Work order value %d is outside the tracked range' % item.value)
        grouped.setdefault(counts_index, []).append(item)

    bucket_results = []
    violations = []
    net_total = 0
    limit = _counter_limit(histogram)
    for counts_index, bucket_items in grouped.items():
        base_count = histogram.get_count_at_index(counts_index)
        net_delta = sum(item.delta for item in bucket_items)
        final_count = base_count + net_delta
        net_total += net_delta
        lowest_value = histogram.get_value_from_index(counts_index)
        highest_value = histogram.get_highest_equivalent_value(lowest_value)
        reason = None
        if final_count < 0:
            reason = ('negative count: final bucket count %d is below 0 '
                      '(base %d, net delta %d)' %
                      (final_count, base_count, net_delta))
        elif final_count > limit:
            reason = ('counter overflow: final bucket count %d exceeds the '
                      '%d-byte counter limit %d (base %d, net delta %d)' %
                      (final_count, histogram.word_size, limit,
                       base_count, net_delta))
        bucket = BucketResult(counts_index, lowest_value, highest_value,
                              base_count, net_delta, final_count,
                              [item.value for item in bucket_items],
                              sorted(set(item.ticket for item in bucket_items)),
                              list(bucket_items))
        bucket_results.append(bucket)
        if reason:
            violations.append(BucketViolation(counts_index, lowest_value,
                                              highest_value, base_count,
                                              net_delta, final_count, reason,
                                              list(bucket_items)))

    total_before = histogram.get_total_count()
    return WorkOrderResult(None, list(items), bucket_results, violations,
                           total_before, total_before + net_total, False)


def _refresh_extrema(histogram):
    min_index = -1
    max_index = -1
    for index in range(histogram.counts_len):
        if histogram.get_count_at_index(index):
            if min_index < 0:
                min_index = index
            max_index = index
    if max_index < 0:
        histogram.min_value = sys.maxsize
        histogram.max_value = 0
    else:
        histogram.min_value = histogram.get_value_from_index(min_index)
        histogram.max_value = histogram.get_highest_equivalent_value(
            histogram.get_value_from_index(max_index))


def _apply_result(histogram, result):
    # Assign the validated final count directly: no intermediate value is ever
    # written, so the ctypes counter cannot wrap during replay of the order.
    for bucket in result.bucket_results:
        histogram.counts[bucket.counts_index] = bucket.final_count
    histogram.total_count = result.total_count_after
    _refresh_extrema(histogram)
    result.applied = True


def submit_work_order(histogram, items, ticket=None):
    '''Validate and apply a signed correction work order to a histogram.

    Args:
        histogram: the target HdrHistogram, whose configuration is used to
            bucket every correction value
        items: ordered corrections, each one of:
            ``(value, delta)``, ``(value, delta, ticket)``,
            ``{'value', 'delta', 'ticket'?}`` or a :class:`WorkOrderItem`.
            Positive delta re-records counts, negative delta withdraws them.
        ticket: optional ticket id for the whole order, used for idempotent
            replay. Re-submitting a known ticket returns the stored result
            without touching the histogram again.

    Returns:
        the accepted :class:`WorkOrderResult`

    Raises:
        WorkOrderRejectedException: if any bucket ends below zero or above the
            counter word size limit, or if a value is outside the tracked
            range. The histogram is left untouched and nothing is encoded.
    '''
    lock = getattr(histogram, '_work_order_lock', None)
    if lock is None:
        return _submit_work_order(histogram, items, ticket)
    # reentrant: callers such as multi-station migrations may already hold it
    with lock:
        return _submit_work_order(histogram, items, ticket)


def _submit_work_order(histogram, items, ticket):
    if ticket is not None and has_work_order(histogram, ticket):
        return get_work_order_result(histogram, ticket)

    normalized = _normalize_items(items, ticket)
    result = _build_result(histogram, normalized)
    result.ticket = ticket
    if result.violations:
        message = '; '.join(violation.reason for violation in result.violations)
        raise WorkOrderRejectedException(message, result)

    _apply_result(histogram, result)
    if ticket is not None:
        _work_order_ledger(histogram)[ticket] = result
    return result
