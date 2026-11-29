# Copyright (c) 2013, Mahmoud Hashemi
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are
# met:
#
#    * Redistributions of source code must retain the above copyright
#      notice, this list of conditions and the following disclaimer.
#
#    * Redistributions in binary form must reproduce the above
#      copyright notice, this list of conditions and the following
#      disclaimer in the documentation and/or other materials provided
#      with the distribution.
#
#    * The names of the contributors may not be used to endorse or
#      promote products derived from this software without specific
#      prior written permission.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS
# "AS IS" AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT
# LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR
# A PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT
# OWNER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL,
# SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT
# LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE,
# DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY
# THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT
# (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
# OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.

"""``reconutils`` contains the handoff layer for store-name
reconciliation.

Rows are permanent: a :class:`PermanentRowID` is a ``(source, number)``
pair which survives process restarts. Groups are temporary. A
:class:`GroupRegistry` gives those temporary group objects small IDs
from a :class:`~boltons.cacheutils.MinIDMap`, and can snapshot or
restore that ID space without changing how ``MinIDMap`` itself is used.

The reconciliation primitives sit on top of that registry:

  * :class:`MergeOrder` approves joining two same-store rows.
  * :class:`SplitOrder` separates two explicitly enumerated sides of a
    group, suspending every approved merge that crosses the cut.
  * :class:`ReconciliationLedger` is the durable authority over the
    current grouping, the delivered reports, and the delivery
    receipts. Every signing, retraction, and delivery is incremental
    and idempotent.

A daily report is stored as a base report plus a small set of changed
groups. Querying follows that chain, so a delivery touching a few
groups does not copy the other fifty thousand. Reports which were only
previewed are never visible, and retrying a request after reopening the
ledger returns the original receipt instead of adding a second report.

>>> a, b, c = (PermanentRowID('store-1', i) for i in 'abc')
>>> ledger = ReconciliationLedger()
>>> _ = ledger.approve_merge('m1', a, b, store='store-1')
>>> _ = ledger.approve_merge('m2', b, c, store='store-1')
>>> [[row.number for row in group] for group in ledger.groups()]
[['a', 'b', 'c']]
"""

import itertools
import json
import os
import tempfile

from .cacheutils import MinIDMap


__all__ = ['PermanentRowID', 'RowID', 'GroupRegistry', 'MergeOrder',
           'SplitOrder', 'DeliveryReceipt', 'Receipt', 'DailyReport',
           'Preview', 'ReconciliationLedger', 'Reconciler',
           'ReconciliationError', 'UnknownReportError',
           'UnknownOrderError', 'UnknownGroupError', 'OrderConflictError']


class ReconciliationError(ValueError):
    "Base class for reconciliation errors."


class UnknownReportError(KeyError, ReconciliationError):
    "Raised when a report number is not known."


class UnknownOrderError(KeyError, ReconciliationError):
    "Raised when an order number is not known."


class UnknownGroupError(KeyError, ReconciliationError):
    "Raised when a group ID is not known."


class OrderConflictError(ReconciliationError):
    "Raised when an order would duplicate or invalidate existing state."


class PermanentRowID(tuple):
    """A permanent row identifier, ``(source, number)``.

    Both halves are preserved exactly as supplied, so a row printed on
    an old report can still be looked up after a restart.

    ``store`` is optional grouping metadata: two rows belong to the same
    store when their ``store`` attributes match. It is not part of the
    row's identity, so two rows with the same source and number remain
    equal regardless of how the store is spelled.

    >>> row = PermanentRowID('store-7', 42)
    >>> row.source, row.number
    ('store-7', 42)
    >>> PermanentRowID('src', 1, store='store-7').store
    'store-7'
    """

    def __new__(cls, source, number=None, store=None):
        if number is None:
            try:
                source, number = source
            except (TypeError, ValueError):
                raise TypeError('expected (source, number), not %r'
                                % (source,))
        if not isinstance(source, str):
            raise TypeError('source must be a string, not %r' % (source,))
        self = tuple.__new__(cls, (source, number))
        self.store = store
        return self

    @property
    def source(self):
        return self[0]

    @property
    def number(self):
        return self[1]

    @property
    def row_number(self):
        return self[1]

    @property
    def permanent_number(self):
        return self[1]

    def __reduce__(self):
        return (self.__class__, (self[0], self[1], self.store))

    def __repr__(self):
        if self.store is None:
            return 'PermanentRowID(%r, %r)' % (self[0], self[1])
        return 'PermanentRowID(%r, %r, store=%r)' % (
            self[0], self[1], self.store)


RowID = PermanentRowID


def _row_key(row):
    if isinstance(row, PermanentRowID):
        return row
    if (isinstance(row, tuple) and len(row) == 2
            and isinstance(row[0], str)):
        return PermanentRowID(row[0], row[1])
    try:
        hash(row)
    except TypeError:
        raise TypeError('row must be hashable, not %r' % (row,))
    return row


def _row_set(rows):
    ret = []
    seen = set()
    for row in rows:
        key = _row_key(row)
        if key in seen:
            raise ValueError('duplicate row: %r' % (key,))
        seen.add(key)
        ret.append(key)
    return tuple(ret)


def _sort_key(row):
    if isinstance(row, PermanentRowID):
        number = row.number
        if isinstance(number, (int, float, str)):
            return (row.source, 0, number)
        return (row.source, 1, repr(number))
    if isinstance(row, tuple):
        try:
            return ('tuple', tuple(_sort_key(part) for part in row))
        except Exception:
            return ('tuple', repr(row))
    if isinstance(row, (int, float, str)):
        return (type(row).__name__, row)
    return (type(row).__name__, repr(row))


def _sort_rows(rows):
    try:
        return tuple(sorted(rows))
    except TypeError:
        return tuple(sorted(rows, key=_sort_key))


def _sort_groups(groups):
    return sorted(groups, key=lambda group: tuple(_sort_key(row)
                                                  for row in group))


def _encode_row(row):
    if isinstance(row, PermanentRowID):
        return ['id', row.source, row.number, row.store]
    if isinstance(row, tuple):
        return ['tuple', [_encode_row(part) for part in row]]
    if isinstance(row, (str, int, float, bool)) or row is None:
        return ['lit', row]
    raise TypeError('cannot persist row of type %r' % (type(row).__name__,))


def _decode_row(data):
    kind = data[0]
    if kind == 'id':
        store = data[3] if len(data) > 3 else None
        return PermanentRowID(data[1], data[2], store=store)
    if kind == 'tuple':
        return tuple(_decode_row(part) for part in data[1])
    if kind == 'lit':
        return data[1]
    raise ValueError('unknown encoded row: %r' % (data,))


def _encode_rows(rows):
    return [_encode_row(row) for row in rows]


def _decode_rows(rows):
    return tuple(_decode_row(row) for row in rows)


def _encode_groups(groups):
    return [[gid, _encode_rows(rows)] for gid, rows in groups]


def _decode_groups(groups):
    return [(gid, _decode_rows(rows)) for gid, rows in groups]


class _Group:
    """A weakref-able wrapper for bare row groups.

    Callers with real group objects should pass those objects; this
    wrapper is only used when a delivery hands over plain rows.
    """

    def __init__(self, rows):
        self.rows = tuple(rows)

    def __iter__(self):
        return iter(self.rows)

    def __repr__(self):
        return '_Group(%r)' % (self.rows,)


class GroupRegistry:
    """Assigns small integer IDs to live group objects.

    This is a :class:`~boltons.cacheutils.MinIDMap` with durable
    snapshots:

      * :meth:`snapshot` captures the assigned IDs as plain data.
      * :meth:`restore` rebuilds the ID space, including IDs which were
        released but not yet handed to a new object.
      * :meth:`lookup` resolves an ID back to the current object, or
        ``None`` when nothing holds it.

    A released ID can be reused by a new object. Delivery receipts
    never depend on this registry for historical groups; the ledger
    records the membership itself.
    """

    def __init__(self, map=None):
        self.map = MinIDMap() if map is None else map

    def assign(self, group):
        "Return the ID for *group*, assigning the smallest free one."
        return self.map.get(group)

    get = assign
    id_for = assign
    add = assign

    def release(self, group):
        "Release *group*'s ID for reuse. Raises :exc:`KeyError` if absent."
        self.map.drop(group)

    drop = release
    forget = release

    def lookup(self, group_id):
        "Return the live object currently holding *group_id*, or ``None``."
        if isinstance(group_id, bool) or not isinstance(group_id, int):
            raise TypeError('group ID must be an integer, not %r'
                            % (group_id,))
        for obj, nxt in self.map.iteritems():
            if nxt == group_id:
                return obj
        return None

    def snapshot(self):
        "Return a JSON-safe ``{'capacity': int, 'items': [...]}`` dict."
        return {'capacity': self.map.capacity,
                'items': [(group, nxt) for group, nxt in self.map.iteritems()]}

    def restore(self, snapshot):
        "Restore a snapshot produced by :meth:`snapshot`."
        self.map.restore(snapshot.get('items', ()),
                         capacity=snapshot.get('capacity'))

    def capacity(self):
        return self.map.capacity

    def reserve(self, next_id):
        "Reserve the ID range below *next_id* so it is never reused."
        self.map.reserve(next_id)

    def __contains__(self, group):
        return group in self.map

    def __len__(self):
        return len(self.map)

    def __iter__(self):
        return iter(self.map)

    def __repr__(self):
        return '%s(%d groups)' % (self.__class__.__name__, len(self))


class MergeOrder:
    """An approved instruction to join two same-store rows.

    ``rows`` is exactly two distinct rows. ``store`` names the store
    both rows belong to; when omitted it is read from rows exposing a
    ``store`` attribute.

    A merge order is a durable credential. Split orders may suspend it,
    and retracting it removes its effect from the current grouping
    without rewriting delivered reports. It only joins rows when it is
    itself still valid and no active split order suspends it.
    """

    def __init__(self, number, rows, store=None, valid=True):
        rows = _row_set(rows)
        if len(rows) != 2:
            raise ValueError('a merge order joins exactly two rows')
        if store is None:
            store_a = getattr(rows[0], 'store', None)
            store_b = getattr(rows[1], 'store', None)
            if store_a is not None and store_b is not None:
                if store_a != store_b:
                    raise OrderConflictError(
                        'merge rows belong to different stores: %r, %r'
                        % (store_a, store_b))
                store = store_a
            else:
                store = store_a if store_a is not None else store_b
        if store is not None and not isinstance(store, str):
            raise TypeError('store must be a string, not %r' % (store,))
        self.number = number
        self.rows = rows
        self.store = store
        self.valid = bool(valid)

    @property
    def row_a(self):
        return self.rows[0]

    @property
    def row_b(self):
        return self.rows[1]

    @property
    def active(self):
        return self.valid

    @classmethod
    def approve(cls, number, row_a, row_b, store=None):
        return cls(number, (row_a, row_b), store)

    def __repr__(self):
        return '%s(%r, %r, store=%r, valid=%r)' % (
            self.__class__.__name__, self.number, self.rows,
            self.store, self.valid)


class SplitOrder:
    """An approved instruction to separate two sides of a group.

    ``left`` and ``right`` explicitly enumerate every permanent row on
    each side. They must be disjoint, and together they must make up
    exactly one group in ``report_number``. The two sides may already
    live in different current groups; signing is still allowed.

    While this order is active it suspends every approved merge whose
    two rows fall on opposite sides, including merges already suspended
    by another split order. Retracting it releases only its own
    suspensions; a merge stays suspended as long as any active split
    crosses it.
    """

    def __init__(self, number, left, right, report_number, valid=True):
        left = _row_set(left)
        right = _row_set(right)
        if not left or not right:
            raise ValueError('both split sides must have at least one row')
        overlap = set(left) & set(right)
        if overlap:
            raise ValueError('rows appear on both sides: %r'
                             % (_sort_rows(overlap),))
        self.number = number
        self.left = left
        self.right = right
        self.report_number = report_number
        self.valid = bool(valid)
        self.suspended = set()

    @property
    def left_rows(self):
        return self.left

    @property
    def right_rows(self):
        return self.right

    def sides(self):
        return self.left, self.right

    def crosses(self, rows):
        "Return True when *rows* has members on both sides."
        left = set(self.left)
        has_left = any(row in left for row in rows)
        if not has_left:
            return False
        right = set(self.right)
        return any(row in right for row in rows)

    def __repr__(self):
        return '%s(%r, left=%r, right=%r, report=%r, valid=%r)' % (
            self.__class__.__name__, self.number, self.left, self.right,
            self.report_number, self.valid)


class Receipt:
    """The immutable acknowledgement of one mutation.

    ``kind`` is ``'delivery'``, ``'merge'``, ``'split'``, or
    ``'retract'``. Delivery receipts carry the report number and the
    groups changed by that delivery. Those IDs are plain data and stay
    meaningful after the originating group objects are released and
    their small IDs reused.

    ``rows_for(group_id)`` resolves the group through the receipt or,
    for unchanged groups, through the delivered report.
    """

    def __init__(self, kind, key, order_number=None, report_number=None,
                 groups=(), effective=True, ledger=None):
        self.kind = kind
        self.key = key
        self.order_number = order_number
        self.report_number = report_number
        self.groups = tuple((gid, tuple(rows)) for gid, rows in groups)
        self.effective = bool(effective)
        self._ledger = ledger

    def rows_for(self, group_id):
        "Return the rows behind *group_id* for this delivery."
        for gid, rows in self.groups:
            if gid == group_id:
                return rows
        if self._ledger is not None and self.report_number is not None:
            return self._ledger.query_group(self.report_number, group_id)
        raise UnknownGroupError(group_id)

    members = rows_for
    group_rows = rows_for

    def group_ids(self):
        ids = [gid for gid, _rows in self.groups]
        if self._ledger is not None and self.report_number is not None:
            try:
                report_ids = self._ledger.query_report(
                    self.report_number).group_ids()
            except UnknownReportError:
                report_ids = []
            for gid in report_ids:
                if gid not in ids:
                    ids.append(gid)
        return ids

    def __repr__(self):
        return '%s(kind=%r, key=%r, report=%r, order=%r)' % (
            self.__class__.__name__, self.kind, self.key,
            self.report_number, self.order_number)


DeliveryReceipt = Receipt


class DailyReport:
    """An immutable, queryable view of one delivered daily report.

    A report stores only its own delta: changed groups and removed
    group IDs, relative to its base report. :meth:`members` and
    :meth:`groups_containing` walk that chain. Ten edits to one group
    therefore do not duplicate the other fifty thousand groups.
    """

    def __init__(self, number, base=None, version=0, changes=None,
                 removed=(), ledger=None):
        self.number = number
        self.base = base
        self.version = version
        self.changes = {gid: tuple(rows)
                        for gid, rows in (changes or {}).items()}
        self.removed = frozenset(removed)
        self._ledger = ledger
        self._members_cache = {}
        self._row_cache = {}

    def _base_report(self):
        if self.base is None or self._ledger is None:
            return None
        try:
            return self._ledger.query_report(self.base)
        except UnknownReportError:
            return None

    def _change_index(self):
        index = self._row_cache.get('index')
        if index is None:
            index = {}
            for gid, rows in self.changes.items():
                for row in rows:
                    index.setdefault(row, set()).add(gid)
            self._row_cache['index'] = index
        return index

    def members(self, group_id):
        "Return the rows in *group_id* for this report."
        cached = self._members_cache.get(group_id, _MISSING)
        if cached is not _MISSING:
            return cached
        node = self
        while node is not None:
            if group_id in node.changes:
                rows = node.changes[group_id]
                self._members_cache[group_id] = rows
                return rows
            if group_id in node.removed:
                raise UnknownGroupError(group_id)
            node = node._base_report()
        raise UnknownGroupError(group_id)

    def _chain(self):
        chain = []
        node = self
        while node is not None:
            chain.append(node)
            node = node._base_report()
        chain.reverse()
        return chain

    def groups_containing(self, row):
        "Return the group IDs in this report containing *row*."
        row = _row_key(row)
        candidates = set()
        for node in self._chain():
            candidates.difference_update(node.removed)
            candidates.update(node._change_index().get(row, ()))
            # A later change for a group replaces its earlier
            # membership, so a group which changed here but no longer
            # holds the row stops matching. Only current candidates
            # need checking.
            for gid in tuple(candidates):
                if gid in node.changes and row not in node.changes[gid]:
                    candidates.discard(gid)
        return sorted(candidates)

    def group_ids(self):
        "Return all group IDs present in this report."
        ids = set()
        for node in self._chain():
            ids.difference_update(node.removed)
            ids.update(node.changes)
        return sorted(ids)

    def items(self):
        "Yield ``(group_id, rows)`` pairs for the whole report."
        for gid in self.group_ids():
            yield gid, self.members(gid)

    @property
    def groups(self):
        "A mapping of group ID to rows for the whole report."
        return dict(self.items())

    @property
    def row_index(self):
        "A mapping of row to group IDs for the whole report."
        index = {}
        for gid, rows in self.items():
            for row in rows:
                index.setdefault(row, []).append(gid)
        return index

    def __len__(self):
        return len(self.group_ids())

    def __contains__(self, group_id):
        try:
            self.members(group_id)
        except UnknownGroupError:
            return False
        return True

    def __repr__(self):
        return '%s(%r, %d groups)' % (
            self.__class__.__name__, self.number, len(self))


_MISSING = object()


_preview_counter = itertools.count(1)


class Preview:
    """A candidate report which has not been delivered.

    Preview objects are deliberately not registered with the ledger.
    ``query_report`` cannot find them. Each one carries its own request
    key, so delivering the same preview twice returns the same receipt
    instead of creating a second report.
    """

    def __init__(self, groups, base_report=None, version=0, key=None):
        self.groups = tuple(groups)
        self.base_report = base_report
        self.version = version
        if key is None:
            key = 'preview:%d' % (next(_preview_counter),)
        self.key = key

    @property
    def report_number(self):
        return None

    def __repr__(self):
        return '%s(%d groups, base=%r)' % (
            self.__class__.__name__, len(self.groups), self.base_report)


class ReconciliationLedger:
    """Durable authority over orders, groupings, reports, and receipts.

    Use :meth:`approve_merge`, :meth:`approve_split`, :meth:`retract`,
    and :meth:`deliver` to mutate. Use :meth:`query_report` and
    :meth:`query_group` to read delivered reports, and :meth:`groups`
    to inspect the current grouping.

    Every mutation is idempotent by request key. A retried retraction
    or delivery returns the original receipt, even after the ledger is
    reopened from disk. Previewed reports stay invisible, and a retried
    delivery can never add a second report.

    Reports are incremental: each delivery records only the groups it
    changed relative to its base report. The other groups are read
    through the report chain. Approvals and retractions update only the
    rows and merge credentials they touch.
    """

    def __init__(self, path=None, registry=None):
        self.path = path
        self.registry = GroupRegistry() if registry is None else registry
        self._merges = {}
        self._row_merges = {}
        self._splits = {}
        self._reports = {}
        self._receipts = {}
        self._requests = {}
        self._known_rows = set()
        self._row_stores = {}
        self._adj = {}
        self._journal = []
        self._version = 0
        self._next_report = 1
        self._issued_gids = set()
        self._plain_groups = {}
        self._log_path = None
        if path is not None:
            self._log_path = path + '.log'
            if os.path.exists(path) or os.path.exists(self._log_path):
                self.load()
            else:
                self.save()

    # -- persistence -------------------------------------------------

    def to_dict(self):
        "Return a JSON-safe snapshot of all durable state."
        reports = []
        for report in self._reports.values():
            reports.append({
                'number': _encode_row(report.number),
                'base': (None if report.base is None
                         else _encode_row(report.base)),
                'version': report.version,
                'changes': _encode_groups(report.changes.items()),
                'removed': sorted(report.removed),
            })
        receipts = []
        for receipt in self._receipts.values():
            receipts.append({
                'kind': receipt.kind,
                'key': receipt.key,
                'order_number': (None if receipt.order_number is None
                                 else _encode_row(receipt.order_number)),
                'report_number': (None if receipt.report_number is None
                                  else _encode_row(receipt.report_number)),
                'groups': _encode_groups(receipt.groups),
                'effective': receipt.effective,
            })
        merges = [{'number': _encode_row(m.number),
                   'rows': _encode_rows(m.rows),
                   'store': m.store,
                   'valid': m.valid}
                  for m in self._merges.values()]
        splits = [{'number': _encode_row(s.number),
                   'left': _encode_rows(s.left),
                   'right': _encode_rows(s.right),
                   'report_number': _encode_row(s.report_number),
                   'valid': s.valid,
                   'suspended': [_encode_row(num)
                                 for num in s.suspended]}
                  for s in self._splits.values()]
        return {
            'version': 1,
            'seq': self._version,
            'next_report': self._next_report,
            'known_rows': _encode_rows(sorted(self._known_rows,
                                              key=_sort_key)),
            'row_stores': [[_encode_row(row), store]
                           for row, store in self._row_stores.items()],
            'merges': merges,
            'splits': splits,
            'reports': reports,
            'receipts': receipts,
            'requests': list(self._requests),
            'issued_gids': sorted(self._issued_gids),
            'journal': [[seq, _encode_rows(rows)]
                        for seq, rows in self._journal],
        }

    def save(self, path=None):
        """Write a full snapshot atomically to *path*.

        The snapshot also rewrites the append-only log. Delivery,
        signing, and retraction normally append a single record to the
        log instead, so a snapshot is only needed when handing the
        ledger over or compacting it.
        """
        path = path or self.path
        if path is None:
            raise ValueError('no path configured for this ledger')
        payload = self.to_dict()
        dpath = os.path.dirname(os.path.abspath(path)) or '.'
        fd, tmp_path = tempfile.mkstemp(prefix='.recon-', dir=dpath)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(payload, f, ensure_ascii=False, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, path)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        self.path = path
        self._log_path = path + '.log'
        try:
            os.unlink(self._log_path)
        except FileNotFoundError:
            pass
        return path

    compact = save
    snapshot = save

    @classmethod
    def open(cls, path, registry=None):
        "Open a ledger stored at *path*."
        return cls(path, registry=registry)

    from_path = open

    def load(self, path=None):
        """Load durable state from *path* plus its append-only log.

        A snapshot written by :meth:`save` is optional; a log-only
        directory is enough to reopen the ledger after a restart.
        """
        path = path or self.path
        if path is None:
            raise ValueError('no path configured for this ledger')
        self.path = path
        self._log_path = path + '.log'
        self._reset_state()
        if os.path.exists(path):
            with open(path, encoding='utf-8') as f:
                self._apply_record(json.load(f), 'snapshot')
        if os.path.exists(self._log_path):
            with open(self._log_path, encoding='utf-8') as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except ValueError:
                        # A torn trailing write is ignored; the next
                        # successful append continues the log.
                        continue
                    self._apply_record(record, record.get('op'))
        self._adopt_existing_ids()
        self._rebuild_adjacency()

    def _reset_state(self):
        self._merges = {}
        self._row_merges = {}
        self._splits = {}
        self._reports = {}
        self._receipts = {}
        self._requests = {}
        self._known_rows = set()
        self._row_stores = {}
        self._adj = {}
        self._journal = []
        self._version = 0
        self._next_report = 1
        self._issued_gids = set()
        self._plain_groups = {}

    def _apply_record(self, data, op):
        if op in (None, 'snapshot'):
            self._apply_snapshot(data)
        elif op == 'merge':
            row_a, row_b = (_decode_row(row) for row in data['rows'])
            store = data.get('store')
            order = MergeOrder(_decode_row(data['number']), (row_a, row_b),
                               store, data.get('valid', True))
            if order.store is None:
                order.store = data.get('store')
            if order.store is not None:
                for row in order.rows:
                    self._row_stores[row] = order.store
            self._merges[order.number] = order
            for row in order.rows:
                self._row_merges.setdefault(row, set()).add(order.number)
            self._replay_touch(order.rows)
            self._apply_receipt_record(data.get('receipt'))
        elif op == 'split':
            order = SplitOrder(_decode_row(data['number']),
                               [_decode_row(row) for row in data['left']],
                               [_decode_row(row) for row in data['right']],
                               _decode_row(data['report_number']))
            order.suspended = {_decode_row(num)
                               for num in data.get('suspended', ())}
            self._splits[order.number] = order
            affected = set(order.left) | set(order.right)
            for number in order.suspended:
                merge = self._merges.get(number)
                if merge is not None:
                    affected.update(merge.rows)
            self._replay_touch(affected)
            self._apply_receipt_record(data.get('receipt'))
        elif op == 'retract':
            number = _decode_row(data['number'])
            recorded = data.get('rows')
            merge = self._merges.get(number)
            if merge is not None:
                merge.valid = False
                rows = (merge.rows if recorded is None
                        else _decode_rows(recorded))
                self._replay_touch(rows)
            else:
                split = self._splits.get(number)
                if split is not None:
                    split.valid = False
                    if recorded is None:
                        affected = set(split.left) | set(split.right)
                        for merge_number in split.suspended:
                            merge = self._merges.get(merge_number)
                            if merge is not None:
                                affected.update(merge.rows)
                    else:
                        affected = set(_decode_rows(recorded))
                    split.suspended = set()
                    self._replay_touch(affected)
            self._apply_receipt_record(data.get('receipt'))
        elif op == 'report':
            initial = data.get('initial')
            initial = (dict(_decode_groups(initial))
                       if initial is not None else None)
            report = DailyReport(
                _decode_row(data['number']),
                None if data.get('base') is None else _decode_row(data['base']),
                data.get('version', 0),
                dict(_decode_groups(data.get('changes', ()))),
                data.get('removed', ()),
                ledger=self)
            if initial is not None:
                report.changes = initial
            self._reports[report.number] = report
            for _gid, rows in report.changes.items():
                for row in rows:
                    self._known_rows.add(row)
                    self._adj.setdefault(row, set())
            self._next_report = max(self._next_report, report.number + 1)
            self._apply_receipt_record(data.get('receipt'))
        elif op == 'receipt':
            receipt = Receipt(
                data['kind'], data['key'],
                None if data.get('order_number') is None
                else _decode_row(data['order_number']),
                None if data.get('report_number') is None
                else _decode_row(data['report_number']),
                _decode_groups(data.get('groups', ())),
                data.get('effective', True), ledger=self)
            self._receipts[receipt.key] = receipt
            self._requests[receipt.key] = receipt
        elif op == 'track':
            self._replay_touch(_decode_rows(data['rows']))
        elif op == 'release_gid':
            self._issued_gids.discard(data['group_id'])

    def _apply_receipt_record(self, data):
        if not data:
            return
        receipt = Receipt(
            data['kind'], data['key'],
            None if data.get('order_number') is None
            else _decode_row(data['order_number']),
            None if data.get('report_number') is None
            else _decode_row(data['report_number']),
            _decode_groups(data.get('groups', ())),
            data.get('effective', True), ledger=self)
        self._receipts[receipt.key] = receipt
        self._requests[receipt.key] = receipt

    def _replay_touch(self, rows):
        rows = frozenset(_row_key(row) for row in rows)
        if not rows:
            return
        self._version += 1
        self._journal.append((self._version, rows))
        self._known_rows.update(rows)
        for row in rows:
            self._adj.setdefault(row, set())

    def _apply_snapshot(self, data):
        self._version = data.get('seq', 0)
        self._next_report = data.get('next_report', 1)
        self._issued_gids = set(data.get('issued_gids', ()))
        for row in data.get('known_rows', ()):
            self._known_rows.add(_decode_row(row))
        for row, store in data.get('row_stores', ()):
            self._row_stores[_decode_row(row)] = store
        for item in data.get('merges', ()):
            order = MergeOrder(_decode_row(item['number']),
                               [_decode_row(row) for row in item['rows']],
                               item.get('store'), item.get('valid', True))
            self._merges[order.number] = order
            for row in order.rows:
                self._row_merges.setdefault(row, set()).add(order.number)
        for item in data.get('splits', ()):
            order = SplitOrder(_decode_row(item['number']),
                               [_decode_row(row) for row in item['left']],
                               [_decode_row(row) for row in item['right']],
                               _decode_row(item['report_number']),
                               item.get('valid', True))
            order.suspended = {_decode_row(num)
                               for num in item.get('suspended', ())}
            self._splits[order.number] = order
        for item in data.get('reports', ()):
            report = DailyReport(
                _decode_row(item['number']),
                None if item.get('base') is None
                else _decode_row(item['base']),
                item.get('version', 0),
                dict(_decode_groups(item.get('changes', ()))),
                item.get('removed', ()),
                ledger=self)
            self._reports[report.number] = report
            for _gid, rows in report.changes.items():
                for row in rows:
                    self._known_rows.add(row)
                    self._adj.setdefault(row, set())
        for item in data.get('receipts', ()):
            receipt = Receipt(
                item['kind'], item['key'],
                None if item.get('order_number') is None
                else _decode_row(item['order_number']),
                None if item.get('report_number') is None
                else _decode_row(item['report_number']),
                _decode_groups(item.get('groups', ())),
                item.get('effective', True), ledger=self)
            self._receipts[receipt.key] = receipt
        for key in data.get('requests', ()):
            if key in self._receipts:
                self._requests[key] = self._receipts[key]
        self._journal = [(seq, frozenset(_decode_rows(rows)))
                         for seq, rows in data.get('journal', ())]
        self._rebuild_adjacency()

    def _adopt_existing_ids(self):
        used = set(self._issued_gids)
        for report in self._reports.values():
            used.update(report.changes)
        for receipt in self._receipts.values():
            used.update(gid for gid, _rows in receipt.groups)
        self._issued_gids = used
        if used:
            self.registry.reserve(max(used) + 1)

    def _append(self, record):
        if self._log_path is None:
            return
        dpath = os.path.dirname(os.path.abspath(self._log_path)) or '.'
        if not os.path.isdir(dpath):
            os.makedirs(dpath, exist_ok=True)
        with open(self._log_path, 'a', encoding='utf-8') as f:
            f.write(json.dumps(record, ensure_ascii=False,
                               sort_keys=True))
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())

    def _receipt_record(self, receipt):
        return {
            'op': 'receipt',
            'kind': receipt.kind,
            'key': receipt.key,
            'order_number': (None if receipt.order_number is None
                             else _encode_row(receipt.order_number)),
            'report_number': (None if receipt.report_number is None
                              else _encode_row(receipt.report_number)),
            'groups': _encode_groups(receipt.groups),
            'effective': receipt.effective,
        }

    # -- journal and adjacency --------------------------------------

    def _touch(self, rows):
        rows = frozenset(_row_key(row) for row in rows)
        if not rows:
            return
        self._version += 1
        self._journal.append((self._version, rows))
        self._known_rows.update(rows)
        for row in rows:
            self._adj.setdefault(row, set())

    def _rows_since(self, version):
        rows = set()
        for seq, changed in reversed(self._journal):
            if seq <= version:
                break
            rows.update(changed)
        return rows

    def _active_splits(self):
        return [split for split in self._splits.values() if split.valid]

    def _is_crossed(self, merge, splits=None):
        if splits is None:
            splits = self._active_splits()
        return any(split.crosses(merge.rows) for split in splits)

    def _merge_active(self, merge, splits=None):
        return merge.valid and not self._is_crossed(merge, splits)

    def _add_edge(self, merge):
        a, b = merge.rows
        self._adj.setdefault(a, set()).add(b)
        self._adj.setdefault(b, set()).add(a)

    def _remove_edge(self, merge):
        a, b = merge.rows
        self._adj.get(a, set()).discard(b)
        self._adj.get(b, set()).discard(a)

    def _rebuild_adjacency(self):
        """Recompute the effective merge graph from stored state.

        This runs only on load, never on individual approvals.
        """
        splits = self._active_splits()
        self._adj = {row: set() for row in self._known_rows}
        self._row_merges = {}
        for merge in self._merges.values():
            for row in merge.rows:
                self._row_merges.setdefault(row, set()).add(merge.number)
            if self._merge_active(merge, splits):
                self._add_edge(merge)

    # -- order signing ----------------------------------------------

    def approve_merge(self, number, row_a, row_b, store=None,
                      request_key=None):
        """Approve merge order *number* joining two same-store rows.

        *store* names the store both rows belong to. It can be omitted
        when rows expose a ``store`` attribute. Retrying the same
        still-valid approval is a no-op; reusing the number for
        different rows raises :class:`OrderConflictError`.
        """
        row_a, row_b = _row_key(row_a), _row_key(row_b)
        if row_a == row_b:
            raise ValueError('a merge order needs two distinct rows')
        existing = self._merges.get(number)
        if existing is not None:
            if not existing.valid:
                raise OrderConflictError(
                    'merge order %r has been retracted' % (number,))
            if existing.rows != (row_a, row_b):
                raise OrderConflictError(
                    'merge order %r already exists with different rows'
                    % (number,))
            if store is not None and existing.store != store:
                raise OrderConflictError(
                    'merge order %r already exists with store %r'
                    % (number, existing.store))
            if request_key is not None and request_key not in self._requests:
                self._store_request(
                    request_key,
                    Receipt('merge', request_key, order_number=number,
                            effective=True, ledger=self))
            return existing
        order = MergeOrder(number, (row_a, row_b), store)
        attr_stores = {getattr(row, 'store', None) for row in order.rows}
        attr_stores.discard(None)
        if len(attr_stores) > 1:
            raise OrderConflictError(
                'merge rows belong to different stores: %r'
                % (sorted(attr_stores),))
        if order.store is not None and attr_stores \
                and order.store not in attr_stores:
            raise OrderConflictError(
                'merge order store %r does not match rows in %r'
                % (order.store, sorted(attr_stores)))
        if order.store is None and attr_stores:
            order.store = next(iter(attr_stores))
        if order.store is None:
            for row in order.rows:
                self._known_rows.add(row)
                self._adj.setdefault(row, set())
            order.store = self._store_for(order.rows)
        for row in order.rows:
            stored = self._row_stores.get(row)
            if stored is not None and order.store is not None \
                    and stored != order.store:
                raise OrderConflictError(
                    'row %r belongs to store %r, not %r'
                    % (row, stored, order.store))
        if order.store is not None:
            for row in order.rows:
                self._row_stores[row] = order.store
        self._merges[number] = order
        for row in order.rows:
            self._row_merges.setdefault(row, set()).add(number)
        self._touch(order.rows)
        if self._merge_active(order):
            self._add_edge(order)
        key = request_key or 'merge:%s' % (number,)
        receipt = self._store_request(
            key, Receipt('merge', key, order_number=number,
                         effective=True, ledger=self))
        self._append({'op': 'merge',
                      'number': _encode_row(order.number),
                      'rows': _encode_rows(order.rows),
                      'store': order.store,
                      'valid': order.valid,
                      'receipt': self._receipt_record(receipt)})
        return order

    sign_merge = approve_merge
    new_merge = approve_merge
    add_merge = approve_merge

    def _store_for(self, rows):
        stores = {self._row_stores[row] for row in rows
                  if row in self._row_stores}
        if len(stores) > 1:
            raise OrderConflictError(
                'merge rows belong to different stores: %r'
                % (sorted(stores),))
        if stores:
            return next(iter(stores))
        return None

    def approve_split(self, number, left, right, report_number,
                      request_key=None):
        """Approve split order *number*, separating *left* from *right*.

        Both sides must jointly make up exactly one group in
        ``report_number``. The two sides may already be in different
        current groups. While active, the order suspends every approved
        merge crossing the cut, including merges already suspended by
        another split order.
        """
        left, right = _row_set(left), _row_set(right)
        if set(left) & set(right):
            raise ValueError('split sides must be disjoint')
        existing = self._splits.get(number)
        if existing is not None:
            if not existing.valid:
                raise OrderConflictError(
                    'split order %r has been retracted' % (number,))
            if (existing.left != left or existing.right != right
                    or existing.report_number != report_number):
                raise OrderConflictError(
                    'split order %r already exists with different sides'
                    % (number,))
            if request_key is not None and request_key not in self._requests:
                self._store_request(
                    request_key,
                    Receipt('split', request_key, order_number=number,
                            effective=True, ledger=self))
            return existing
        self._validate_split_sides(left, right, report_number)
        order = SplitOrder(number, left, right, report_number)
        crossing = self._crossing_merges(order)
        order.suspended = set(crossing)
        self._splits[number] = order
        for merge_number in crossing:
            merge = self._merges[merge_number]
            self._remove_edge(merge)
        affected = set(left) | set(right)
        for merge_number in crossing:
            affected.update(self._merges[merge_number].rows)
        self._touch(affected)
        key = request_key or 'split:%s' % (number,)
        receipt = self._store_request(
            key, Receipt('split', key, order_number=number,
                         effective=True, ledger=self))
        self._append({'op': 'split',
                      'number': _encode_row(order.number),
                      'left': _encode_rows(order.left),
                      'right': _encode_rows(order.right),
                      'report_number': _encode_row(order.report_number),
                      'suspended': [_encode_row(num)
                                    for num in sorted(order.suspended,
                                                      key=_sort_key)],
                      'receipt': self._receipt_record(receipt)})
        return order

    sign_split = approve_split
    new_split = approve_split
    add_split = approve_split

    def _crossing_merges(self, split):
        # Only merges incident to a row on either side can cross the
        # cut, so a split never scans unrelated credentials.
        numbers = set()
        for row in split.left:
            numbers.update(self._row_merges.get(row, ()))
        for row in split.right:
            numbers.update(self._row_merges.get(row, ()))
        return {number for number in numbers
                if number in self._merges
                and self._merges[number].valid
                and split.crosses(self._merges[number].rows)}

    def _validate_split_sides(self, left, right, report_number):
        report = self._reports.get(report_number)
        if report is None:
            raise UnknownReportError(report_number)
        group_ids = set()
        for row in left:
            gids = report.groups_containing(row)
            if not gids:
                raise OrderConflictError(
                    'row %r is not in report %r' % (row, report_number))
            group_ids.update(gids)
        for row in right:
            gids = report.groups_containing(row)
            if not gids:
                raise OrderConflictError(
                    'row %r is not in report %r' % (row, report_number))
            group_ids.update(gids)
        if len(group_ids) != 1:
            raise OrderConflictError(
                'split sides are not in the same group in report %r'
                % (report_number,))
        group_id = next(iter(group_ids))
        if set(report.members(group_id)) != set(left) | set(right):
            raise OrderConflictError(
                'split sides do not cover the whole group in report %r'
                % (report_number,))

    def retract(self, number, request_key=None):
        """Retract merge or split order *number*.

        Retracting an active split releases only the suspensions that
        split created. Retracting a merge makes it unavailable for
        future unions. Retraction only changes the current grouping;
        delivered reports keep returning exactly what they contained.

        The retraction is journaled before returning. Repeating the
        request -- even after reopening the ledger -- returns the same
        effective receipt.
        """
        key = request_key or 'retract:%s' % (number,)
        existing = self._requests.get(key)
        if existing is not None:
            return existing
        merge = self._merges.get(number)
        if merge is not None:
            merge.valid = False
            self._remove_edge(merge)
            self._touch(merge.rows)
            receipt = self._store_request(
                key, Receipt('retract', key, order_number=number,
                             effective=True, ledger=self))
            self._append({'op': 'retract',
                          'number': _encode_row(number),
                          'rows': _encode_rows(sorted(merge.rows,
                                                      key=_sort_key)),
                          'receipt': self._receipt_record(receipt)})
            return receipt
        split = self._splits.get(number)
        if split is None:
            raise UnknownOrderError(number)
        affected = set(split.left) | set(split.right)
        was_active = split.valid
        # A merge may have been approved after this split was signed,
        # so recompute the crossing set rather than trusting only the
        # credentials recorded at signing time.
        candidates = set(split.suspended)
        if was_active:
            candidates.update(self._crossing_merges(split))
        split.valid = False
        for merge_number in candidates:
            merge = self._merges.get(merge_number)
            if merge is None:
                continue
            affected.update(merge.rows)
            if merge.valid and not self._is_crossed(merge):
                self._add_edge(merge)
        split.suspended = set()
        self._touch(affected)
        receipt = self._store_request(
            key, Receipt('retract', key, order_number=number,
                         effective=True, ledger=self))
        self._append({'op': 'retract', 'number': _encode_row(number),
                      'rows': _encode_rows(sorted(affected, key=_sort_key)),
                      'receipt': self._receipt_record(receipt)})
        return receipt

    withdraw = retract
    cancel = retract
    retract_order = retract

    def _store_request(self, key, receipt):
        self._requests[key] = receipt
        self._receipts[key] = receipt
        return receipt

    def order(self, number):
        "Return the merge or split order numbered *number*."
        try:
            return self._merges[number]
        except KeyError:
            pass
        try:
            return self._splits[number]
        except KeyError:
            raise UnknownOrderError(number) from None

    def merge(self, number):
        try:
            return self._merges[number]
        except KeyError:
            raise UnknownOrderError(number) from None

    def split(self, number):
        try:
            return self._splits[number]
        except KeyError:
            raise UnknownOrderError(number) from None

    # -- grouping --------------------------------------------------

    def _walk_group(self, row, seen):
        stack = [row]
        members = []
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            members.append(cur)
            stack.extend(self._adj.get(cur, ()))
        return _sort_rows(members)

    def groups(self):
        """Return the current grouping.

        A group is formed by approved merge orders which are still
        valid and not suspended by any active split order. Rows not
        joined by an effective merge are returned as singleton groups.
        """
        seen = set()
        groups = []
        for row in self._known_rows:
            if row in seen:
                continue
            groups.append(self._walk_group(row, seen))
        return _sort_groups(groups)

    current_groups = groups
    get_groups = groups

    def group_of(self, row):
        "Return the current group containing *row*, or ``None``."
        row = _row_key(row)
        if row not in self._known_rows:
            return None
        return self._walk_group(row, set())

    group = group_of

    def groups_for(self, rows):
        """Return the current groups of *rows*.

        Only the supplied rows are inspected, so this stays cheap when
        a delivery touches a handful of rows out of fifty thousand.
        """
        seen = set()
        groups = []
        for row in rows:
            row = _row_key(row)
            if row in seen or row not in self._known_rows:
                continue
            groups.append(self._walk_group(row, seen))
        return groups

    def track(self, rows):
        "Make *rows* known to the ledger as current-period rows."
        rows = [_row_key(row) for row in rows]
        added = [row for row in rows if row not in self._known_rows]
        self._known_rows.update(added)
        for row in added:
            self._adj.setdefault(row, set())
        if added:
            self._touch(added)
            self._append({'op': 'track',
                          'rows': _encode_rows(sorted(added, key=_sort_key))})
        return tuple(rows)

    add_rows = track
    observe = track

    # -- report querying -------------------------------------------

    def query_report(self, report_number):
        "Return the delivered :class:`DailyReport` numbered *report_number*."
        try:
            return self._reports[report_number]
        except KeyError:
            raise UnknownReportError(report_number) from None

    report = query_report
    get_report = query_report

    def query_group(self, report_number, group_id):
        "Return the rows in *group_id* as delivered in *report_number*."
        return self.query_report(report_number).members(group_id)

    query_rows = query_group
    rows_for = query_group
    group_rows = query_group

    def report_numbers(self):
        return sorted(self._reports)

    def merge_orders(self):
        "Return the known merge orders, ordered by number."
        return [self._merges[key] for key in sorted(self._merges, key=_sort_key)]

    def split_orders(self):
        "Return the known split orders, ordered by number."
        return [self._splits[key] for key in sorted(self._splits, key=_sort_key)]

    def suspended_merges(self, split_number):
        "Return the merge order numbers an active split suspends."
        split = self.split(split_number)
        if not split.valid:
            return set()
        return set(split.suspended)

    def receipt(self, request_key):
        "Return the receipt for *request_key*, or ``None``."
        return self._requests.get(request_key)

    # -- delivery --------------------------------------------------

    def preview(self, groups=None, base_report=None, registry=None):
        """Prepare an undelivered report.

        Previewing allocates no report number, creates no receipt, and
        leaves nothing queryable. Pass the result to :meth:`deliver`;
        since the preview carries a stable key, delivering it twice
        returns the same receipt rather than a second report.
        """
        base_number = self._base_number(base_report)
        base_version = (self.query_report(base_number).version
                        if base_number is not None else self._version)
        normalized = []
        if groups is not None:
            normalized = self._normalize_groups(groups, registry=registry)
        return Preview(normalized, base_number, base_version)

    preview_report = preview
    dry_run = preview
    simulate = preview

    def deliver(self, groups=None, base_report=None, request_key=None,
                registry=None, report_number=None):
        """Deliver a daily report and return its delivery :class:`Receipt`.

        *groups* is an iterable of current groups. Each item may be a
        live group object (anything with a ``rows`` attribute), a
        ``(group_id, rows)`` pair, or a bare iterable of rows. Live
        objects receive IDs through *registry* (or ``self.registry``).

        With *base_report*, supply the groups that changed. Every row
        of a base group touched by the delivery must appear somewhere
        in it, otherwise :exc:`ValueError` is raised, so a partial list
        cannot silently drop rows. Base groups untouched by the
        delivery are not examined or copied into the new report.

        *request_key* makes delivery idempotent. Repeating it after a
        restart returns the original receipt and never creates a second
        report. A preview that is never delivered remains invisible.
        """
        if request_key is not None:
            existing = self._requests.get(request_key)
            if existing is not None:
                if existing.kind != 'delivery':
                    raise OrderConflictError(
                        'request key %r already used for %s'
                        % (request_key, existing.kind))
                return existing
        preview = groups if isinstance(groups, Preview) else None
        if preview is not None:
            if request_key is None:
                request_key = preview.key
                existing = self._requests.get(request_key)
                if existing is not None:
                    return existing
            base_number = preview.base_report
            supplied = self._allocate_groups(preview.groups, registry=registry)
        else:
            base_number = self._base_number(base_report)
            supplied = ([] if groups is None else
                        self._allocate_groups(
                            self._normalize_groups(groups, registry=registry),
                            registry=registry))
        if base_number is None:
            if not supplied:
                raise ValueError('an initial report needs at least one group')
            self._learn_rows(row for _gid, rows in supplied for row in rows)
            changes = {gid: rows for gid, rows in supplied}
            number = self._allocate_report_number(report_number)
            report = DailyReport(number, None, self._version,
                                 changes=changes, ledger=self)
            self._reports[number] = report
            receipt_groups = supplied
        else:
            base = self.query_report(base_number)
            supplied, stale = self._complete_groups(base, supplied,
                                                    registry=registry)
            self._learn_rows(row for _gid, rows in supplied for row in rows)
            changes, removed = self._make_delta(base, supplied, stale)
            number = self._allocate_report_number(report_number)
            report = DailyReport(number, base_number, self._version,
                                 changes=changes, removed=removed,
                                 ledger=self)
            self._reports[number] = report
            receipt_groups = list(changes.items())
        key = request_key or 'report:%s' % (number,)
        receipt = Receipt('delivery', key, report_number=number,
                          groups=receipt_groups, ledger=self)
        self._store_request(key, receipt)
        # A single appended record holds both the report delta and its
        # receipt, so a small edit never rewrites the rest of the daily
        # report and a crash cannot leave one without the other.
        self._append({
            'op': 'report',
            'number': _encode_row(report.number),
            'base': (None if report.base is None
                     else _encode_row(report.base)),
            'version': report.version,
            'changes': _encode_groups(report.changes.items()),
            'removed': sorted(report.removed),
            'receipt': self._receipt_record(receipt),
        })
        return receipt

    deliver_report = deliver
    deliver_daily_report = deliver
    publish = deliver

    def _base_number(self, base_report):
        if base_report is None:
            return None
        if isinstance(base_report, DailyReport):
            return base_report.number
        if isinstance(base_report, Receipt):
            if base_report.report_number is None:
                raise ValueError('receipt has no report number')
            return base_report.report_number
        if isinstance(base_report, Preview):
            return base_report.base_report
        return base_report

    def _allocate_report_number(self, report_number):
        if report_number is None:
            number = self._next_report
            self._next_report += 1
            return number
        if report_number in self._reports:
            raise OrderConflictError(
                'report %r has already been delivered' % (report_number,))
        if isinstance(report_number, int) and report_number >= self._next_report:
            self._next_report = report_number + 1
        return report_number

    def _normalize_groups(self, groups, registry=None):
        if hasattr(groups, 'items'):
            groups = list(groups.items())
        ret = []
        for item in groups:
            ret.append(self._split_group_item(item, registry=registry))
        return ret

    def _split_group_item(self, item, registry=None):
        gid = None
        group_obj = None
        if hasattr(item, 'rows'):
            group_obj, rows = item, tuple(item.rows)
        elif (isinstance(item, tuple) and len(item) == 2
              and isinstance(item[0], int)
              and not isinstance(item[0], bool)):
            gid, rows = item[0], tuple(item[1])
        else:
            rows = tuple(item)
        rows = _row_set(rows)
        if not rows:
            raise ValueError('a group must contain at least one row')
        return (gid, rows, group_obj)

    def _allocate_groups(self, groups, registry=None):
        from_registry = self.registry if registry is None else registry
        ret = []
        seen = set()
        for gid, rows, group_obj in groups:
            if gid is None:
                if group_obj is None:
                    group_obj = self._plain_group(rows)
                gid = from_registry.assign(group_obj)
                self._issued_gids.add(gid)
            if isinstance(gid, bool) or not isinstance(gid, int):
                raise TypeError('group ID must be an integer, not %r'
                                % (gid,))
            if gid < 0:
                raise ValueError('group ID must be non-negative')
            if gid in seen:
                raise ValueError('duplicate group ID: %r' % (gid,))
            seen.add(gid)
            self._issued_gids.add(gid)
            self.registry.reserve(gid + 1)
            ret.append((gid, rows))
        return ret

    def _plain_group(self, rows):
        # Keep one strong wrapper per distinct plain-row group so its
        # small ID stays stable across deliveries in this process.
        key = frozenset(rows)
        wrapper = self._plain_groups.get(key)
        if wrapper is None:
            wrapper = _Group(rows)
            self._plain_groups[key] = wrapper
        return wrapper

    def release_group_id(self, group_id):
        "Release *group_id* through the ledger's registry for reuse."
        if isinstance(group_id, bool) or not isinstance(group_id, int):
            raise TypeError('group ID must be an integer, not %r'
                            % (group_id,))
        if group_id < 0:
            raise ValueError('group ID must be non-negative')
        group = self.registry.lookup(group_id)
        if group is None:
            raise UnknownGroupError(group_id)
        self.registry.release(group)
        self._issued_gids.discard(group_id)
        self._append({'op': 'release_gid', 'group_id': group_id})

    release = release_group_id

    def _complete_groups(self, base, supplied, registry=None):
        """Validate an incremental delivery against its base report.

        Only the base groups touched by the supplied rows are examined.
        Every row of such a group must be present somewhere in the
        delivery, so a partial list cannot silently drop rows. Groups
        untouched by the delivery are never visited.

        Returns ``(groups, stale_gids)`` where *stale_gids* are the base
        group IDs the delivery replaces.
        """
        stale = set()
        supplied_rows = set()
        for _gid, rows in supplied:
            supplied_rows.update(rows)
        for row in supplied_rows:
            stale.update(base.groups_containing(row))
        for row in self._rows_since(base.version):
            stale.update(base.groups_containing(row))
        for gid in stale:
            missing = set(base.members(gid)) - supplied_rows
            if missing:
                raise ValueError(
                    'delivery leaves rows %r of group %r unaccounted for'
                    % (_sort_rows(missing), gid))
        return supplied, stale

    def _groups_for_rows(self, rows):
        seen = set()
        groups = []
        for row in rows:
            row = _row_key(row)
            if row in seen or row not in self._known_rows:
                continue
            groups.append(self._walk_group(row, seen))
        return groups

    def _learn_rows(self, rows):
        # Rows delivered in a report are part of that report's version,
        # not a later change, so this does not advance the journal.
        for row in rows:
            row = _row_key(row)
            if row not in self._known_rows:
                self._known_rows.add(row)
                self._adj.setdefault(row, set())

    def _make_delta(self, base, supplied, stale=None):
        old_gids = set() if stale is None else set(stale)
        if stale is None:
            for _gid, rows in supplied:
                for row in rows:
                    old_gids.update(base.groups_containing(row))
        changes = {}
        # An unchanged group may keep its old ID, which keeps receipts
        # and IDs stable across no-op redeliveries.
        by_rows = {}
        for old_gid in sorted(old_gids):
            by_rows.setdefault(frozenset(base.members(old_gid)),
                               old_gid)
        for gid, rows in supplied:
            key = frozenset(rows)
            reused = by_rows.get(key)
            if reused is not None:
                old_gids.discard(reused)
                if frozenset(base.members(reused)) == key:
                    # Unchanged: it is already present in the chain.
                    continue
                changes[reused] = rows
                continue
            changes[gid] = rows
        removed = old_gids - set(changes)
        return changes, removed


Reconciler = ReconciliationLedger
