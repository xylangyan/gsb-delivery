import gc

import pytest

from boltons.cacheutils import MinIDMap
from boltons.reconutils import (PermanentRowID, RowID, GroupRegistry,
                                MergeOrder, SplitOrder, ReconciliationLedger,
                                Reconciler, DeliveryReceipt, DailyReport,
                                Preview, ReconciliationError,
                                UnknownReportError, UnknownOrderError,
                                UnknownGroupError, OrderConflictError)


class LiveGroup:
    "Stand-in for the process-local group objects being reconciled."
    def __init__(self, name, rows):
        self.name = name
        self.rows = tuple(rows)

    def __repr__(self):
        return 'LiveGroup(%r, %d rows)' % (self.name, len(self.rows))


def make_rows(*letters, source='store-1'):
    return tuple(PermanentRowID(source, letter) for letter in letters)


def numbers(group):
    return [row.number for row in group]


def group_numbers(report):
    return [numbers(report.members(gid)) for gid in report.group_ids()]


def test_permanent_row_id():
    row = PermanentRowID('source-a', 7)
    assert row == ('source-a', 7)
    assert row.source == 'source-a'
    assert row.number == 7 == row.row_number
    assert RowID('source-a', 7) == row
    assert PermanentRowID(('source-a', 7)) == row

    with pytest.raises(TypeError):
        PermanentRowID(7, 7)
    with pytest.raises(TypeError):
        PermanentRowID('source-a')


def test_min_id_map_still_works():
    map_ = MinIDMap()

    class Group:
        pass

    first = Group()
    assert map_.get(first) == 0
    assert map_.get(first) == 0

    map_.drop(first)
    second = Group()
    assert map_.get(second) == 0
    assert first not in map_
    assert second in map_

    map_.drop(second)
    gc.collect()
    assert len(map_) == 0


def test_min_id_map_snapshot_round_trip():
    map_ = MinIDMap()

    class Group:
        pass

    groups = [Group() for _ in range(3)]
    assert [map_.get(group) for group in groups] == [0, 1, 2]
    map_.drop(groups[1])

    items = list(map_.iteritems())
    capacity = map_.capacity
    restored = MinIDMap()
    restored.restore(items, capacity=capacity)
    assert restored.capacity == capacity
    assert restored.get(groups[0]) == 0
    assert restored.get(groups[2]) == 2

    replacement = Group()
    assert restored.get(replacement) == 1


def test_min_id_map_restore_without_reuse():
    restored = MinIDMap()

    class Group:
        pass

    group = Group()
    restored.restore([(group, 5)], capacity=9, reuse_free=False)
    assert restored.get(group) == 5
    fresh = Group()
    assert restored.get(fresh) == 9


def test_group_registry_snapshot():
    registry = GroupRegistry()
    first = LiveGroup('first', make_rows('a'))
    second = LiveGroup('second', make_rows('b'))
    assert registry.assign(first) == 0
    assert registry.assign(second) == 1
    assert registry.lookup(0) is first

    registry.release(first)
    assert registry.lookup(0) is None
    snapshot = registry.snapshot()
    restored = GroupRegistry()
    restored.restore(snapshot)
    assert restored.lookup(1) is second
    assert restored.assign(first) == 0

    with pytest.raises(TypeError):
        registry.lookup('0')


def test_merge_order_validation():
    a, b = make_rows('a', 'b')
    order = MergeOrder('m1', (a, b), store='store-1')
    assert order.rows == (a, b)
    assert order.store == 'store-1'
    assert order.valid

    with pytest.raises(ValueError):
        MergeOrder('m2', (a, a), store='store-1')
    with pytest.raises(TypeError):
        MergeOrder('m3', (a, b), store=object())


def test_split_order_crosses():
    a, b, c = make_rows('a', 'b', 'c')
    split = SplitOrder('s1', (a, b), (c,), report_number=1)
    assert split.crosses((a, b, c))
    assert split.crosses((b, c))
    assert not split.crosses((a, b))
    with pytest.raises(ValueError):
        SplitOrder('s2', (a,), (a,), report_number=1)


def test_worked_scenario():
    a, b, c, d, e = make_rows('a', 'b', 'c', 'd', 'e')
    registry = GroupRegistry()
    ledger = Reconciler(registry=registry)

    ledger.approve_merge('a-b', a, b, store='store-1')
    ledger.approve_merge('b-c', b, c, store='store-1')
    first = ledger.deliver([LiveGroup('abc', (a, b, c))], request_key='first')
    assert group_numbers(ledger.query_report(first.report_number)) == [
        ['a', 'b', 'c']]

    ledger.approve_split('jia', (a, b), (c,), first.report_number)
    ab_live = LiveGroup('ab', (a, b))
    c_live = LiveGroup('c', (c,))
    jia = ledger.deliver([ab_live, c_live],
                         base_report=first.report_number, request_key='jia')
    assert group_numbers(ledger.query_report(jia.report_number)) == [
        ['a', 'b'], ['c']]

    ledger.approve_split('yi', (b,), (a, c), first.report_number)
    b_live = LiveGroup('b', (b,))
    a_live = LiveGroup('a', (a,))
    c2_live = LiveGroup('c2', (c,))
    yi = ledger.deliver([a_live, b_live, c2_live],
                        base_report=first.report_number, request_key='yi')
    assert group_numbers(ledger.query_report(yi.report_number)) == [
        ['a'], ['b'], ['c']]

    # The delivered report records {b}'s small ID without pinning the
    # live object. Release it; the number is now available, and an
    # unrelated new store may take it.
    b_group_id = registry.assign(b_live)
    registry.release(b_live)
    assert b_group_id in registry.map.free
    newcomers = []
    while registry.map.free:
        new_store = LiveGroup('e%d' % len(newcomers), (e,))
        newcomers.append(new_store)
        registry.assign(new_store)
        if registry.lookup(b_group_id) is new_store:
            break
    else:
        raise AssertionError('released ID was never reused')
    assert registry.lookup(b_group_id) is new_store
    ledger.track((e,))

    ledger.approve_merge('c-d', c, d, store='store-1')
    assert [numbers(group) for group in ledger.groups()] == [
        ['a'], ['b'], ['c', 'd'], ['e']]

    ledger.retract('jia')
    assert [numbers(group) for group in ledger.groups()] == [
        ['a'], ['b'], ['c', 'd'], ['e']]

    ledger.retract('a-b')
    assert [numbers(group) for group in ledger.groups()] == [
        ['a'], ['b'], ['c', 'd'], ['e']]

    ledger.retract('yi')
    assert [numbers(group) for group in ledger.groups()] == [
        ['a'], ['b', 'c', 'd'], ['e']]

    # History still points at the group as delivered, not at the new
    # occupant of the reused small ID.
    assert numbers(ledger.query_group(yi.report_number, b_group_id)) == ['b']
    jia_report = ledger.query_report(jia.report_number)
    c_group_id = jia_report.groups_containing(c)[0]
    assert numbers(ledger.query_group(jia.report_number, c_group_id)) == ['c']
    # The reused ID now belongs to e, but the old report is unaffected.
    assert registry.lookup(b_group_id) is new_store


def test_merge_order_needs_no_active_split():
    a, b, c = make_rows('a', 'b', 'c')
    ledger = ReconciliationLedger()
    ledger.approve_merge('a-b', a, b, store='store-1')
    ledger.approve_merge('b-c', b, c, store='store-1')
    report = ledger.deliver([LiveGroup('abc', (a, b, c))])
    ledger.approve_split('split', (a,), (b, c), report.report_number)

    # A merge crossing an active split is approved but has no effect.
    ledger.approve_merge('a-b-2', a, b, store='store-1')
    assert [numbers(group) for group in ledger.groups()] == [
        ['a'], ['b', 'c']]

    ledger.retract('split')
    assert [numbers(group) for group in ledger.groups()] == [
        ['a', 'b', 'c']]

    # Retracting the merge removes it from the current grouping.
    ledger.retract('a-b-2')
    ledger.retract('a-b')
    assert [numbers(group) for group in ledger.groups()] == [
        ['a'], ['b', 'c']]


def test_split_suspends_nested_credentials():
    a, b, c, d = make_rows('a', 'b', 'c', 'd')
    ledger = ReconciliationLedger()
    for number, left, right in (('a-b', a, b), ('b-c', b, c), ('c-d', c, d)):
        ledger.approve_merge(number, left, right, store='store-1')
    report = ledger.deliver([LiveGroup('abcd', (a, b, c, d))])
    assert [numbers(group) for group in ledger.groups()] == [
        ['a', 'b', 'c', 'd']]

    first = ledger.approve_split('first', (a,), (b, c, d),
                                 report.report_number)
    assert first.suspended == {'a-b'}

    # A second split also suspends the merge already suspended by the
    # first one, because it crosses the cut as well.
    second = ledger.approve_split('second', (a, b), (c, d),
                                  report.report_number)
    assert second.suspended == {'b-c'}

    ledger.retract('first')
    assert [numbers(group) for group in ledger.groups()] == [
        ['a', 'b'], ['c', 'd']]

    ledger.retract('second')
    assert [numbers(group) for group in ledger.groups()] == [
        ['a', 'b', 'c', 'd']]


def test_split_can_be_signed_after_sides_diverged():
    a, b, c = make_rows('a', 'b', 'c')
    ledger = ReconciliationLedger()
    ledger.approve_merge('a-b', a, b, store='store-1')
    ledger.approve_merge('b-c', b, c, store='store-1')
    report = ledger.deliver([LiveGroup('abc', (a, b, c))])

    ledger.approve_split('first', (a,), (b, c), report.report_number)
    assert [numbers(group) for group in ledger.groups()] == [
        ['a'], ['b', 'c']]

    # b and c have diverged from a, but the old report still lets an
    # approver sign a split that names the two sides explicitly.
    ledger.approve_split('second', (a, b), (c,), report.report_number)
    assert [numbers(group) for group in ledger.groups()] == [
        ['a'], ['b'], ['c']]


def test_split_sides_must_match_one_delivered_group():
    a, b, c = make_rows('a', 'b', 'c')
    ledger = ReconciliationLedger()
    report = ledger.deliver([LiveGroup('ab', (a, b)), LiveGroup('c', (c,))])

    with pytest.raises(OrderConflictError):
        ledger.approve_split('bad', (a,), (c,), report.report_number)
    with pytest.raises(UnknownReportError):
        ledger.approve_split('missing', (a,), (b,), 99)


def test_group_registry_reserve_prevents_historical_id_reuse():
    registry = GroupRegistry()
    first = LiveGroup('g0', make_rows('a'))
    assert registry.assign(first) == 0
    registry.release(first)
    # After a restart the ledger reserves the whole historical range.
    registry.reserve(7)
    assert registry.assign(LiveGroup('g7', make_rows('b'))) == 7
    assert 0 not in registry.map.free


def test_merge_requires_same_store():
    a = PermanentRowID('src-1', 'a', store='store-1')
    b = PermanentRowID('src-2', 'b', store='store-2')
    c = PermanentRowID('src-3', 'c', store='store-1')

    with pytest.raises(OrderConflictError):
        MergeOrder('x', (a, b))

    ledger = ReconciliationLedger()
    ledger.approve_merge('a-c', a, c, store='store-1')
    with pytest.raises(OrderConflictError):
        ledger.approve_merge('b-c', b, c, store='store-2')
    with pytest.raises(OrderConflictError):
        ledger.approve_merge('b-c-2', b, c, store='store-1')

    order = MergeOrder('y', (a, c))
    assert order.store == 'store-1'
    assert order.row_a == a and order.row_b == c


def test_retraction_only_touches_current_grouping():
    a, b, c = make_rows('a', 'b', 'c')
    ledger = ReconciliationLedger()
    ledger.approve_merge('a-b', a, b, store='store-1')
    ledger.approve_merge('b-c', b, c, store='store-1')
    report = ledger.deliver([LiveGroup('abc', (a, b, c))])

    ledger.retract('a-b')
    assert [numbers(group) for group in ledger.groups()] == [
        ['a'], ['b', 'c']]
    assert group_numbers(ledger.query_report(report.report_number)) == [
        ['a', 'b', 'c']]


def test_retraction_is_idempotent_after_restart(tmp_path):
    a, b, c = make_rows('a', 'b', 'c')
    path = tmp_path / 'ledger.json'
    ledger = ReconciliationLedger(str(path))
    ledger.approve_merge('a-b', a, b, store='store-1')
    ledger.approve_merge('b-c', b, c, store='store-1')
    report = ledger.deliver([LiveGroup('abc', (a, b, c))])
    ledger.approve_split('split', (a,), (b, c), report.report_number)

    first = ledger.retract('split', request_key='withdraw-split')
    assert first.effective
    assert first.kind == 'retract'
    assert path.exists()

    reopened = ReconciliationLedger(str(path))
    again = reopened.retract('split', request_key='withdraw-split')
    assert again.kind == first.kind
    assert again.order_number == first.order_number
    assert again.effective
    assert reopened.report_numbers() == [report.report_number]


def test_preview_is_invisible_and_does_not_duplicate(tmp_path):
    a, b, c = make_rows('a', 'b', 'c')
    path = tmp_path / 'ledger.json'
    ledger = ReconciliationLedger(str(path))
    base = ledger.deliver([LiveGroup('ab', (a, b)), LiveGroup('c', (c,))])

    preview = ledger.preview([LiveGroup('a', (a,)), LiveGroup('b', (b,)),
                              LiveGroup('c', (c,))],
                             base_report=base.report_number)
    assert isinstance(preview, Preview)
    assert preview.report_number is None
    with pytest.raises(UnknownReportError):
        ledger.query_report(base.report_number + 1)

    reopened = ReconciliationLedger(str(path))
    receipt = reopened.deliver(preview, request_key='deliver-preview')
    assert receipt.report_number == base.report_number + 1
    assert reopened.report_numbers() == [base.report_number,
                                        receipt.report_number]

    # Retrying the same request, including after another reopen, cannot
    # add another report.
    reopened = ReconciliationLedger(str(path))
    again = reopened.deliver(preview, request_key='deliver-preview')
    assert again.report_number == receipt.report_number
    assert reopened.report_numbers() == [base.report_number,
                                        receipt.report_number]

    # A preview has its own stable key even without an explicit one.
    third = reopened.preview([LiveGroup('abc', (a, b, c))],
                             base_report=base.report_number)
    one = reopened.deliver(third)
    two = reopened.deliver(third)
    assert one.report_number == two.report_number


def test_receipt_keeps_reused_id_pointing_at_old_group(tmp_path):
    a, b = make_rows('a', 'b')
    registry = GroupRegistry()
    ledger = ReconciliationLedger(registry=registry)
    live_a = LiveGroup('a', (a,))
    live_b = LiveGroup('b', (b,))
    receipt = ledger.deliver([live_a, live_b])
    b_group_id = registry.assign(live_b)
    assert receipt.rows_for(b_group_id) == (b,)

    registry.release(live_b)
    new_group = LiveGroup('new', make_rows('z', source='store-9'))
    assert registry.assign(new_group) == b_group_id
    assert receipt.rows_for(b_group_id) == (b,)
    assert numbers(ledger.query_group(receipt.report_number, b_group_id)) == [
        'b']


def test_two_reports_are_independent():
    a, b, c = make_rows('a', 'b', 'c')
    ledger = ReconciliationLedger()
    ledger.approve_merge('a-b', a, b, store='store-1')
    first = ledger.deliver([LiveGroup('ab', (a, b)), LiveGroup('c', (c,))])

    ledger.approve_merge('b-c', b, c, store='store-1')
    second = ledger.deliver([LiveGroup('abc', (a, b, c))],
                            base_report=first.report_number)

    first_report = ledger.query_report(first.report_number)
    second_report = ledger.query_report(second.report_number)
    assert group_numbers(first_report) == [['a', 'b'], ['c']]
    assert group_numbers(second_report) == [['a', 'b', 'c']]

    del first_report
    gc.collect()
    assert group_numbers(ledger.query_report(first.report_number)) == [
        ['a', 'b'], ['c']]


def test_reopen_reserves_historical_ids(tmp_path):
    a, b, c = make_rows('a', 'b', 'c')
    path = tmp_path / 'ledger.json'
    ledger = ReconciliationLedger(str(path))
    first = ledger.deliver([LiveGroup('ab', (a, b)), LiveGroup('c', (c,))])
    historical = set(ledger.query_report(first.report_number).group_ids())

    fresh_registry = GroupRegistry()
    reopened = ReconciliationLedger(str(path), registry=fresh_registry)
    second = reopened.deliver([LiveGroup('abc', (a, b, c))],
                              base_report=first.report_number)

    report = reopened.query_report(second.report_number)
    merged_ids = [gid for gid in report.group_ids()
                  if report.members(gid) == (a, b, c)]
    assert merged_ids
    # The new merged group must not reuse an ID which meant something
    # else in the earlier report.
    assert not (set(merged_ids) & historical)
    assert numbers(reopened.query_group(second.report_number,
                                        merged_ids[0])) == ['a', 'b', 'c']
    assert numbers(reopened.query_group(first.report_number, 1)) == ['c']


def test_incremental_delivery_does_not_copy_other_groups():
    rows = tuple(PermanentRowID('store-1', idx) for idx in range(100))
    ledger = ReconciliationLedger()
    base = ledger.deliver([(idx, (row,)) for idx, row in enumerate(rows)])

    changed = ledger.approve_merge('m', rows[0], rows[1], store='store-1')
    assert changed
    edit = ledger.deliver([(0, ledger.group_of(rows[0]))],
                          base_report=base.report_number)
    report = ledger.query_report(edit.report_number)
    assert len(report.changes) == 1
    assert report.changes[0] == (rows[0], rows[1])
    # Untouched base groups come straight from the chain.
    assert report.members(50) == (rows[50],)
    assert report.members(99) == (rows[99],)


def test_partial_delivery_rejects_dropped_rows():
    a, b, c = make_rows('a', 'b', 'c')
    ledger = ReconciliationLedger()
    ledger.approve_merge('b-c', b, c, store='store-1')
    base = ledger.deliver([LiveGroup('abc', (a, b, c))])

    # Supplying only {a} would silently drop {b, c}, so it is rejected.
    ledger.approve_split('split', (a,), (b, c), base.report_number)
    with pytest.raises(ValueError):
        ledger.deliver([LiveGroup('a', (a,))],
                       base_report=base.report_number)

    # Supplying both groups of the new split is accepted.
    edit = ledger.deliver([LiveGroup('a', (a,)), LiveGroup('bc', (b, c))],
                          base_report=base.report_number)
    report = ledger.query_report(edit.report_number)
    assert group_numbers(report) == [['a'], ['b', 'c']]


def test_errors_are_reconciliation_errors():
    assert issubclass(UnknownReportError, ReconciliationError)
    assert issubclass(UnknownOrderError, ReconciliationError)
    assert issubclass(UnknownGroupError, ReconciliationError)
    assert issubclass(OrderConflictError, ReconciliationError)

    ledger = ReconciliationLedger()
    with pytest.raises(UnknownOrderError):
        ledger.retract('nope')
    with pytest.raises(UnknownReportError):
        ledger.query_report(1)
    a, b = make_rows('a', 'b')
    receipt = ledger.deliver([LiveGroup('ab', (a, b))])
    with pytest.raises(UnknownGroupError):
        ledger.query_group(receipt.report_number, 99)
