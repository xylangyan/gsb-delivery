"""Whole-document settlement of provisional acceptance coupons.

This module implements a small settlement layer that sits on top of
datatest's validation and acceptance machinery.  Validation still
produces :class:`ValidationError` differences in the usual way.  The
objects in this module then reconcile those differences against a
limited set of coupons ("批条") and decide which documents can be
released in full.

A document is released only when *all* of its current differences can
be covered at the same time.  If even one difference remains uncovered,
the document is returned in full and none of its differences consume a
coupon.  The allocator first maximizes the number of fully released
documents, then uses document priority to break ties, and finally uses
coupon order to choose among equivalent assignments.
"""

from __future__ import absolute_import

__all__ = [
    'Coupon',
    'CouponBook',
    'DocumentDifference',
    'DifferenceRecord',
    'SettlementBook',
    'SettlementLedger',
    'SettlementPreview',
    'SettlementReceipt',
    'Allocation',
    'Issuance',
    'Withdrawal',
    'WithdrawalResult',
    'ReturnedDocument',
    'DEFAULT_COUPONS',
    'make_default_coupons',
    'settle',
    'preview_settlement',
    'settle_differences',
]

from collections import OrderedDict
from ._compatibility.collections.abc import Mapping
from ._utils import nonstringiter


# ----------------------------------------------------------------------
# Normalization helpers.
# ----------------------------------------------------------------------

_EAST_NAMES = frozenset([
    'east', 'e', 'east warehouse', 'east_warehouse', 'east-warehouse',
    '东', '东仓', '东仓库', '東', '東倉', '東倉庫', 'east仓', '东区',
])

_WEST_NAMES = frozenset([
    'west', 'w', 'west warehouse', 'west_warehouse', 'west-warehouse',
    '西', '西仓', '西仓库', '西倉', '西倉庫', 'west仓', '西区',
])

_DEVIATION_NAMES = frozenset([
    'deviation', 'dev', 'measurement', 'measure', 'quantity', 'qty',
    'amount', 'value', 'measurement_deviation', 'measurement-deviation',
    '计量', '计量偏差', '计量误差', '偏差', '数量偏差', '数值偏差',
])

_MISSING_NAMES = frozenset([
    'missing', 'missing_field', 'missing-field', 'missing field',
    'absent', 'empty', 'null', 'none', '缺字段', '缺项', '缺失',
    '字段缺失', '字段缺失项', '缺值',
])

_EXTRA_NAMES = frozenset([
    'extra', 'unexpected', '多余', '多余字段', '多出',
])

_INVALID_NAMES = frozenset([
    'invalid', 'error', 'bad', '无效', '错误', '校验失败',
])


def _clean_name(value):
    """Return a lower-case, trimmed name for matching aliases."""
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    return value.strip().lower()


def normalize_warehouse(value):
    """Normalize a warehouse name to ``'east'`` or ``'west'``.

    Unknown names are returned as trimmed strings.  ``None`` is allowed
    and acts as a wildcard in coupon allowances.
    """
    if value is None:
        return None
    text = _clean_name(value)
    if text in _EAST_NAMES or text.startswith('east') or text.startswith('东'):
        return 'east'
    if text in _WEST_NAMES or text.startswith('west') or text.startswith('西'):
        return 'west'
    return text


def normalize_kind(value):
    """Normalize a difference/check kind.

    Known aliases are mapped to ``'deviation'``, ``'missing'``,
    ``'extra'``, or ``'invalid'``.  Unknown values are returned as
    trimmed strings.
    """
    if value is None:
        return None

    # Datatest difference classes and instances can be used directly.
    if isinstance(value, type):
        return normalize_kind(value.__name__)
    if hasattr(value, 'args') and value.__class__.__module__.startswith(
            'datatest'):
        return normalize_kind(value.__class__.__name__)

    text = _clean_name(value)
    if text in _DEVIATION_NAMES or 'deviation' in text or '偏差' in text:
        return 'deviation'
    if text in _MISSING_NAMES or 'missing' in text or '缺' in text:
        return 'missing'
    if text in _EXTRA_NAMES or 'extra' in text or '多余' in text:
        return 'extra'
    if text in _INVALID_NAMES or 'invalid' in text or '无效' in text:
        return 'invalid'
    return text


def _kind_from_difference(difference):
    """Infer a canonical kind from a difference object's class name."""
    if difference is None:
        return None
    cls_name = difference.__class__.__name__
    return normalize_kind(cls_name)


def _first(mapping, names, default=None):
    """Return the first present value from *mapping* using *names*."""
    for name in names:
        if name in mapping and mapping[name] is not None:
            return mapping[name]
    return default


def _string_key(value):
    """Make a stable, hashable key while preserving display text."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return str(value)


_DOCUMENT_NAMES = (
    'document_no', 'document', 'doc_no', 'doc', 'order_no', 'order',
    'order_number', 'original_no', 'original_document_no', 'bill_no',
    'bill', 'source_no', '原单号', '单据号', '货单号', '单号',
)

_REVISION_NAMES = (
    'revision_no', 'revision', 'rev_no', 'rev', 'source_revision_no',
    'source_revision', 'source_revision_id', 'revision_id', '源修订号',
    '修订号', '版本号',
)

_ITEM_NAMES = (
    'item_no', 'item', 'check_no', 'check_item_no', 'validation_item_no',
    'validation_item', 'check_item', 'check_id', 'rule_no', 'rule_id',
    '校验项编号', '校验项', '项目编号', '校验编号',
)

_WAREHOUSE_NAMES = (
    'warehouse', 'storehouse', 'depot', 'market', 'warehouse_no',
    'warehouse_id', '仓库', '仓库编号', '仓号',
)

_KIND_NAMES = (
    'kind', 'type', 'category', 'difference_type', 'check_type',
    'check_kind', 'validation_type', '校验项类型', '差异类型', '类型',
)

_VALUE_NAMES = ('value', 'val', '数值', '值')

_DIFFERENCE_NAMES = ('diff', 'difference', 'validation_difference', '差异')

_OCCURRENCE_NAMES = (
    'occurrence', 'occurrence_no', 'ordinal', 'repeat', 'duplicate_no',
    'index', '序号',
)

_SEQUENCE_NAMES = ('sequence', 'seq', 'order_index')

_METADATA_NAMES = ('metadata', 'meta', 'extra')

_ALL_FIELD_NAMES = frozenset(
    _DOCUMENT_NAMES + _REVISION_NAMES + _ITEM_NAMES + _WAREHOUSE_NAMES
    + _KIND_NAMES + _VALUE_NAMES + _DIFFERENCE_NAMES + _OCCURRENCE_NAMES
    + _SEQUENCE_NAMES + _METADATA_NAMES
)


def _row_is_difference(row):
    """Return True if *row* looks like a single difference record."""
    keys = set(row.keys())
    if keys & set(_DIFFERENCE_NAMES):
        return True
    return bool(keys & set(_ITEM_NAMES)) and bool(
        keys & (set(_DOCUMENT_NAMES) | set(_WAREHOUSE_NAMES)))


def _is_grouped_mapping(mapping):
    """Return True for a ``{document: [rows]}`` style mapping."""
    if not isinstance(mapping, Mapping) or _row_is_difference(mapping):
        return False
    if set(mapping.keys()) & set(_ALL_FIELD_NAMES):
        return False
    for value in mapping.values():
        if not nonstringiter(value):
            return False
        for row in value:
            if not (isinstance(row, Mapping)
                    or isinstance(row, DocumentDifference)):
                return False
    return True


# ----------------------------------------------------------------------
# Difference records.
# ----------------------------------------------------------------------

class DocumentDifference(object):
    """A single imported difference and its document coordinates.

    A difference is identified by warehouse, original document number,
    source revision number, validation item number, and occurrence.  The
    occurrence field keeps two differences separate even when they have
    equal values.
    """

    __slots__ = (
        '_warehouse', '_document_no', '_revision_no', '_item_no',
        '_kind', '_value', '_difference', '_occurrence', '_sequence',
        '_metadata',
    )

    def __init__(self, warehouse=None, document_no=None, revision_no=None,
                 item_no=None, kind=None, value=None, difference=None,
                 occurrence=None, sequence=None, metadata=None, **kwargs):
        if isinstance(warehouse, Mapping) and not kwargs:
            kwargs = dict(warehouse)
            warehouse = None

        if kwargs:
            # Accept common import-side spellings without making callers
            # remember the canonical argument names used here.
            warehouse = _first(kwargs, _WAREHOUSE_NAMES, warehouse)
            document_no = _first(kwargs, _DOCUMENT_NAMES, document_no)
            revision_no = _first(kwargs, _REVISION_NAMES, revision_no)
            item_no = _first(kwargs, _ITEM_NAMES, item_no)
            kind = _first(kwargs, _KIND_NAMES, kind)
            value = _first(kwargs, _VALUE_NAMES, value)
            difference = _first(kwargs, _DIFFERENCE_NAMES, difference)
            occurrence = _first(kwargs, _OCCURRENCE_NAMES, occurrence)
            sequence = _first(kwargs, _SEQUENCE_NAMES, sequence)
            metadata = _first(kwargs, _METADATA_NAMES, metadata)
            # Keep unknown extras accessible instead of silently dropping.
            if metadata is None:
                metadata = {
                    k: v for k, v in kwargs.items()
                    if k not in _ALL_FIELD_NAMES
                } or None

        inferred_kind = _kind_from_difference(difference)
        if kind is None:
            kind = inferred_kind
        kind = normalize_kind(kind)

        if value is None and difference is not None:
            value = getattr(difference, 'args', None)
            if value is not None and len(value) == 1:
                value = value[0]

        self._warehouse = normalize_warehouse(warehouse)
        self._document_no = _string_key(document_no)
        self._revision_no = _string_key(revision_no)
        self._item_no = _string_key(item_no)
        self._kind = kind
        self._value = value
        self._difference = difference
        self._occurrence = occurrence
        self._sequence = sequence
        self._metadata = metadata

    # Read-only attributes.
    @property
    def warehouse(self):
        return self._warehouse

    @property
    def storehouse(self):
        return self._warehouse

    @property
    def document_no(self):
        return self._document_no

    @property
    def doc_no(self):
        return self._document_no

    @property
    def order_no(self):
        return self._document_no

    @property
    def original_no(self):
        return self._document_no

    @property
    def revision_no(self):
        return self._revision_no

    @property
    def revision(self):
        return self._revision_no

    @property
    def item_no(self):
        return self._item_no

    @property
    def item(self):
        return self._item_no

    @property
    def check_no(self):
        return self._item_no

    @property
    def kind(self):
        return self._kind

    @property
    def type(self):
        return self._kind

    @property
    def value(self):
        return self._value

    @property
    def difference(self):
        return self._difference

    @property
    def diff(self):
        return self._difference

    @property
    def occurrence(self):
        return self._occurrence

    @property
    def sequence(self):
        return self._sequence

    @property
    def metadata(self):
        return self._metadata

    @property
    def document_key(self):
        """Return the (warehouse, document number) identity."""
        return (self._warehouse, self._document_no)

    @property
    def key(self):
        """Return the per-revision identity used for reconciliation."""
        return (self._item_no, self._occurrence)

    def to_dict(self):
        return {
            'warehouse': self._warehouse,
            'document_no': self._document_no,
            'revision_no': self._revision_no,
            'item_no': self._item_no,
            'kind': self._kind,
            'value': self._value,
            'occurrence': self._occurrence,
            'difference': self._difference,
        }

    def _asdict(self):
        return self.to_dict()

    def __getitem__(self, name):
        try:
            return getattr(self, name)
        except AttributeError:
            raise KeyError(name)

    def __eq__(self, other):
        if not isinstance(other, DocumentDifference):
            return NotImplemented
        return (self._warehouse, self._document_no, self._revision_no,
                self._item_no, self._kind, self._value, self._occurrence) == \
               (other._warehouse, other._document_no, other._revision_no,
                other._item_no, other._kind, other._value, other._occurrence)

    def __ne__(self, other):
        result = self.__eq__(other)
        if result is NotImplemented:
            return result
        return not result

    def __hash__(self):
        return hash((self._warehouse, self._document_no, self._revision_no,
                     self._item_no, self._kind, self._value,
                     self._occurrence))

    def __repr__(self):
        return (
            'DocumentDifference(warehouse={0!r}, document_no={1!r}, '
            'revision_no={2!r}, item_no={3!r}, kind={4!r})'
        ).format(self._warehouse, self._document_no, self._revision_no,
                 self._item_no, self._kind)


# Friendly aliases used by callers with different vocabulary.
DifferenceRecord = DocumentDifference


# ----------------------------------------------------------------------
# Coupons.
# ----------------------------------------------------------------------

def _looks_like_pair(value):
    return (nonstringiter(value) and not isinstance(value, Mapping)
            and len(value) == 2)


def _looks_like_allowance_pair(value):
    """Return True for a (warehouse, kind) allowance pair.

    Unlike coupon specifications, allowance pairs contain two scalar
    coordinates.  A tuple containing nested allowance specifications is
    therefore *not* a single pair.
    """
    if not _looks_like_pair(value):
        return False
    return not any(nonstringiter(x) and not isinstance(x, str)
                   for x in value)


def _normalize_allowance(item):
    """Return an allowance predicate from one user-supplied allowance.

    Allowed forms include ``('east', 'deviation')``, ``'east:deviation'``,
    ``{'warehouse': 'east', 'kind': 'deviation'}``, or a callable taking a
    :class:`DocumentDifference` and returning a truthy value.
    """
    if callable(item):
        return item

    if isinstance(item, str):
        text = item.strip()
        if not text:
            return lambda diff: False
        if ':' in text:
            warehouse, kind = text.split(':', 1)
            return _make_pair_allowance(warehouse, kind)
        if '/' in text and len(text.split('/', 1)) == 2:
            warehouse, kind = text.split('/', 1)
            return _make_pair_allowance(warehouse, kind)
        # A single token can be a warehouse or a kind.
        text_clean = _clean_name(text)
        if text_clean in _EAST_NAMES or text_clean in _WEST_NAMES \
                or text_clean.startswith(('east', 'west', '东', '西')):
            return _make_pair_allowance(text, None)
        return _make_pair_allowance(None, text)

    if isinstance(item, Mapping):
        warehouse = _first(item, (
            'warehouse', 'storehouse', 'depot', '仓库',
        ), None)
        kind = _first(item, ('kind', 'type', 'category', '类型'), None)
        return _make_pair_allowance(warehouse, kind)

    if _looks_like_pair(item):
        return _make_pair_allowance(item[0], item[1])

    if nonstringiter(item):
        allowances = [_normalize_allowance(x) for x in item]
        return lambda diff: any(fn(diff) for fn in allowances)

    raise TypeError('unsupported coupon allowance: {0!r}'.format(item))


def _make_pair_allowance(warehouse, kind):
    warehouse = normalize_warehouse(warehouse)
    kind = normalize_kind(kind)

    def matches(diff):
        if warehouse is not None and diff.warehouse != warehouse:
            return False
        if kind is not None and diff.kind != kind:
            return False
        return True

    return matches


class Coupon(object):
    """A one-slot waiver coupon.

    ``Q`` covers one East-warehouse measurement deviation, ``G`` covers
    either one East-warehouse measurement deviation or one West-warehouse
    missing field, and ``R`` covers one East-warehouse missing field by
    default.
    """

    def __init__(self, code, allowances=None, capacity=1, msg=None,
                 warehouse=None, kind=None, kinds=None, warehouses=None,
                 predicate=None, **kwargs):
        if code is None:
            code = kwargs.pop('name', None)
        if code is None:
            raise ValueError('coupon code is required')

        if allowances is None:
            if warehouse is not None or kind is not None \
                    or kinds is not None or warehouses is not None \
                    or predicate is not None:
                allowances = []
                if predicate is not None:
                    allowances.append(predicate)
                if kind is not None:
                    if warehouse is not None or warehouses is not None:
                        whs = warehouses if warehouses is not None else [warehouse]
                        if not nonstringiter(whs) or isinstance(whs, str):
                            whs = [whs]
                        for wh in whs:
                            allowances.append((wh, kind))
                    else:
                        allowances.append((None, kind))
                elif kinds is not None:
                    if not nonstringiter(kinds) or isinstance(kinds, str):
                        kinds = [kinds]
                    whs = warehouses if warehouses is not None else [warehouse]
                    if whs is None:
                        whs = [None]
                    if not nonstringiter(whs) or isinstance(whs, str):
                        whs = [whs]
                    for wh in whs:
                        for k in kinds:
                            allowances.append((wh, k))
                elif warehouses is not None:
                    whs = warehouses
                    if not nonstringiter(whs) or isinstance(whs, str):
                        whs = [whs]
                    for wh in whs:
                        allowances.append((wh, None))
            else:
                allowances = None  # Resolve below using built-in specs.

        self.code = _string_key(code)
        self.capacity = int(capacity)
        if self.capacity < 0:
            raise ValueError('capacity must not be negative')
        self.msg = msg

        if allowances is None:
            # Use built-in behavior for the standard coupon codes; other
            # codes without an explicit allowance match every difference.
            spec = dict(DEFAULT_COUPONS).get(self.code)
            if spec is not None:
                allowances = spec
            else:
                allowances = [lambda diff: True]

        # Normalize a single pair/string/mapping/callable into a list, but
        # keep an iterable of multiple allowance specifications intact.
        if not nonstringiter(allowances) or isinstance(allowances, str) \
                or isinstance(allowances, Mapping) \
                or callable(allowances):
            allowances = [allowances]
        elif _looks_like_allowance_pair(allowances):
            allowances = [allowances]
        else:
            allowances = list(allowances)

        self._allowances = tuple(_normalize_allowance(x) for x in allowances)
        self._predicate = predicate

    def matches(self, difference):
        """Return True if this coupon can cover *difference*."""
        if self._predicate is not None:
            return bool(self._predicate(difference))
        return any(fn(difference) for fn in self._allowances)

    def __repr__(self):
        return 'Coupon({0!r}, capacity={1!r})'.format(self.code, self.capacity)

    def __eq__(self, other):
        if not isinstance(other, Coupon):
            return NotImplemented
        return self.code == other.code and self.capacity == other.capacity

    def __ne__(self, other):
        result = self.__eq__(other)
        return result if result is NotImplemented else not result

    def __hash__(self):
        return hash((self.code, self.capacity))

    def to_dict(self):
        return {'code': self.code, 'capacity': self.capacity}


# Built-in coupon order is significant: Q is tried before G, and both
# before R.  Ordering is used as the final tie-breaker.
DEFAULT_COUPONS = OrderedDict([
    ('Q', [('east', 'deviation')]),
    ('G', [('east', 'deviation'), ('west', 'missing')]),
    ('R', [('east', 'missing')]),
])


def make_default_coupons():
    """Return a fresh list of the standard Q/G/R coupons."""
    return [Coupon(code, allowances=specs)
            for code, specs in DEFAULT_COUPONS.items()]


def _normalize_coupons(coupons):
    """Return an ordered list of Coupon objects."""
    if coupons is None:
        return make_default_coupons()

    if isinstance(coupons, Mapping):
        result = []
        for code, spec in coupons.items():
            if isinstance(spec, Coupon):
                result.append(spec)
            elif spec is None:
                result.append(Coupon(code))
            elif isinstance(spec, int):
                result.append(Coupon(code, capacity=spec))
            else:
                result.append(Coupon(code, allowances=spec))
        return result

    if isinstance(coupons, Coupon):
        coupons = [coupons]

    if not nonstringiter(coupons):
        raise TypeError('coupons must be a mapping or iterable')

    result = []
    for item in coupons:
        if isinstance(item, Coupon):
            result.append(item)
        elif isinstance(item, str):
            # If the code has a built-in spec, use it.  Otherwise a bare
            # string is a generic single-slot coupon.
            result.append(Coupon(item))
        elif isinstance(item, Mapping):
            data = dict(item)
            code = _first(data, ('code', 'name', 'id'), None)
            if code is None:
                raise ValueError('coupon mapping requires a code')
            data.pop('code', None)
            data.pop('name', None)
            data.pop('id', None)
            result.append(Coupon(code, **data))
        elif _looks_like_pair(item):
            result.append(Coupon(item[0], allowances=[item[1]]))
        else:
            raise TypeError('unsupported coupon: {0!r}'.format(item))
    return result


# ----------------------------------------------------------------------
# Allocation and receipt objects.
# ----------------------------------------------------------------------

class Allocation(object):
    """One difference matched to one coupon."""

    __slots__ = ('difference', 'coupon', 'status', 'issuance_id',
                 'withdrawal_id')

    def __init__(self, difference, coupon, status='proposed',
                 issuance_id=None, withdrawal_id=None):
        self.difference = difference
        self.coupon = coupon
        self.status = status
        self.issuance_id = issuance_id
        self.withdrawal_id = withdrawal_id

    @property
    def coupon_code(self):
        return self.coupon if isinstance(self.coupon, str) else self.coupon.code

    @property
    def coupon_obj(self):
        return None if isinstance(self.coupon, str) else self.coupon

    @property
    def document_no(self):
        return self.difference.document_no

    @property
    def warehouse(self):
        return self.difference.warehouse

    @property
    def revision_no(self):
        return self.difference.revision_no

    @property
    def item_no(self):
        return self.difference.item_no

    @property
    def kind(self):
        return self.difference.kind

    @property
    def value(self):
        return self.difference.value

    @property
    def difference_id(self):
        return (self.difference.warehouse, self.difference.document_no,
                self.difference.revision_no, self.difference.item_no,
                self.difference.occurrence)

    def to_dict(self):
        return {
            'warehouse': self.warehouse,
            'document_no': self.document_no,
            'revision_no': self.revision_no,
            'item_no': self.item_no,
            'kind': self.kind,
            'value': self.value,
            'coupon': self.coupon_code,
            'status': self.status,
            'issuance_id': self.issuance_id,
            'withdrawal_id': self.withdrawal_id,
        }

    def __getitem__(self, name):
        try:
            return getattr(self, name)
        except AttributeError:
            raise KeyError(name)

    def __repr__(self):
        return (
            'Allocation({0!r}, coupon={1!r}, status={2!r})'
        ).format(self.difference, self.coupon_code, self.status)


class Issuance(Allocation):
    """A confirmed allocation (an issued coupon)."""

    __slots__ = ('withdrawn', 'withdrawn_at', 'notification_id',
                 'confirmed')

    def __init__(self, difference, coupon, status='confirmed',
                 issuance_id=None, withdrawn=False, withdrawn_at=None,
                 notification_id=None, withdrawal_id=None, confirmed=True):
        super(Issuance, self).__init__(
            difference, coupon, status=status, issuance_id=issuance_id,
            withdrawal_id=withdrawal_id,
        )
        self.withdrawn = withdrawn
        self.withdrawn_at = withdrawn_at
        self.notification_id = notification_id
        self.confirmed = confirmed

    @property
    def active(self):
        return self.confirmed and not self.withdrawn

    def to_dict(self):
        data = super(Issuance, self).to_dict()
        data.update({
            'withdrawn': self.withdrawn,
            'withdrawn_at': self.withdrawn_at,
            'notification_id': self.notification_id,
            'active': self.active,
        })
        return data

    def __repr__(self):
        return (
            'Issuance({0!r}, coupon={1!r}, withdrawn={2!r})'
        ).format(self.difference, self.coupon_code, self.withdrawn)


class Withdrawal(object):
    """Record of a withdrawn historical issuance."""

    __slots__ = ('issuance', 'notification_id', 'changed')

    def __init__(self, issuance, notification_id=None, changed=True):
        self.issuance = issuance
        self.notification_id = notification_id
        self.changed = changed

    @property
    def document_no(self):
        return self.issuance.document_no

    @property
    def warehouse(self):
        return self.issuance.warehouse

    @property
    def revision_no(self):
        return self.issuance.revision_no

    @property
    def item_no(self):
        return self.issuance.item_no

    @property
    def coupon_code(self):
        return self.issuance.coupon_code

    @property
    def coupon(self):
        return self.issuance.coupon_code

    def to_dict(self):
        return {
            'warehouse': self.warehouse,
            'document_no': self.document_no,
            'revision_no': self.revision_no,
            'item_no': self.item_no,
            'coupon': self.coupon_code,
            'notification_id': self.notification_id,
            'changed': self.changed,
        }

    def __repr__(self):
        return (
            'Withdrawal({0!r}, revision_no={1!r}, coupon={2!r})'
        ).format(self.document_no, self.revision_no, self.coupon_code)


class WithdrawalResult(object):
    """Result returned by :meth:`SettlementBook.withdraw`."""

    def __init__(self, withdrawals, changed, notification_id=None):
        self.withdrawals = list(withdrawals)
        self.changed = bool(changed)
        self.notification_id = notification_id

    @property
    def issuance(self):
        if self.withdrawals:
            return self.withdrawals[0].issuance
        return None

    def __iter__(self):
        return iter(self.withdrawals)

    def __len__(self):
        return len(self.withdrawals)

    def __bool__(self):
        return self.changed

    __nonzero__ = __bool__

    def __repr__(self):
        return 'WithdrawalResult(changed={0!r}, count={1})'.format(
            self.changed, len(self.withdrawals))


class ReturnedDocument(object):
    """A whole document that could not be released."""

    __slots__ = ('warehouse', 'document_no', 'revision_no', 'differences',
                 'reason')

    def __init__(self, warehouse, document_no, revision_no, differences,
                 reason=None):
        self.warehouse = warehouse
        self.document_no = document_no
        self.revision_no = revision_no
        self.differences = list(differences)
        self.reason = reason

    @property
    def document_key(self):
        return (self.warehouse, self.document_no)

    @property
    def pending(self):
        return self.differences

    @property
    def count(self):
        return len(self.differences)

    def to_dict(self):
        return {
            'warehouse': self.warehouse,
            'document_no': self.document_no,
            'revision_no': self.revision_no,
            'reason': self.reason,
            'differences': [x.to_dict() for x in self.differences],
        }

    def __iter__(self):
        return iter(self.differences)

    def __len__(self):
        return len(self.differences)

    def __repr__(self):
        return 'ReturnedDocument({0!r}, {1!r}, {2} difference(s))'.format(
            self.warehouse, self.document_no, len(self.differences))


class _FindableList(list):
    """List with a few convenient lookup methods."""

    def find(self, **criteria):
        aliases = {
            'doc': 'document_no', 'order_no': 'document_no',
            'original_no': 'document_no', 'rev': 'revision_no',
            'item': 'item_no', 'check_no': 'item_no',
            'coupon': 'coupon_code', 'notice': 'notification_id',
        }
        result = []
        for item in self:
            ok = True
            for key, value in criteria.items():
                key = aliases.get(key, key)
                if key in ('coupon', 'coupon_code'):
                    actual = getattr(item, 'coupon_code', None)
                else:
                    actual = getattr(item, key, None)
                if actual != value:
                    ok = False
                    break
            if ok:
                result.append(item)
        return result

    def for_document(self, document_no, warehouse=None):
        result = []
        for item in self:
            if getattr(item, 'document_no', None) != document_no:
                continue
            if warehouse is not None and getattr(item, 'warehouse', None) != \
                    normalize_warehouse(warehouse):
                continue
            result.append(item)
        return result

    def for_coupon(self, coupon):
        return [x for x in self if getattr(x, 'coupon_code', None) == coupon]


class SettlementReceipt(object):
    """A queryable settlement receipt.

    The receipt exposes confirmed issuances, preview proposals, all
    withdrawals, released documents, and returned documents together
    with every original difference that still needs handling.
    """

    def __init__(self, allocations=None, issuances=None, withdrawals=None,
                 returned=None, released=None, unused_coupons=None,
                 preview=None, confirmed=None):
        self._allocations = _FindableList(allocations or [])
        self.issuances = _FindableList(issuances or [])
        self.withdrawals = _FindableList(withdrawals or [])
        self.returned = _FindableList(returned or [])
        self.released = _FindableList(released or [])
        self.unused_coupons = list(unused_coupons or [])
        self.preview = preview
        self.confirmed = confirmed

    @property
    def allocations(self):
        """Effective allocations (confirmed plus current proposals)."""
        return self._allocations

    @property
    def proposed(self):
        return _FindableList(
            [x for x in self._allocations if x.status == 'proposed'])

    @property
    def active_issuances(self):
        return _FindableList([x for x in self.issuances if x.active])

    @property
    def returned_documents(self):
        return self.returned

    @property
    def returned_differences(self):
        result = _FindableList()
        for document in self.returned:
            result.extend(document.differences)
        return result

    @property
    def available_coupons(self):
        return list(self.unused_coupons)

    def find_allocation(self, document_no=None, revision_no=None,
                        item_no=None, coupon=None, warehouse=None,
                        status=None, **aliases):
        document_no = _first(aliases, ('doc', 'doc_no', 'order_no',
                                       'original_no'), document_no)
        revision_no = _first(aliases, ('rev', 'revision'), revision_no)
        item_no = _first(aliases, ('item', 'check_no'), item_no)
        coupon = _first(aliases, ('coupon_code',), coupon)
        status = _first(aliases, ('state',), status)
        result = []
        for item in self._allocations:
            if document_no is not None and item.document_no != document_no:
                continue
            if revision_no is not None and item.revision_no != revision_no:
                continue
            if item_no is not None and item.item_no != item_no:
                continue
            if warehouse is not None and \
                    item.warehouse != normalize_warehouse(warehouse):
                continue
            if coupon is not None and item.coupon_code != coupon:
                continue
            if status is not None and item.status != status:
                continue
            result.append(item)
        return _FindableList(result)

    def find_issuance(self, document_no=None, revision_no=None,
                      item_no=None, coupon=None, warehouse=None,
                      active=None, **aliases):
        document_no = _first(aliases, ('doc', 'doc_no', 'order_no',
                                       'original_no'), document_no)
        revision_no = _first(aliases, ('rev', 'revision'), revision_no)
        item_no = _first(aliases, ('item', 'check_no'), item_no)
        coupon = _first(aliases, ('coupon_code',), coupon)
        result = self.find_allocation(
            document_no=document_no, revision_no=revision_no,
            item_no=item_no, coupon=coupon, warehouse=warehouse,
        )
        result = _FindableList([x for x in result
                                if isinstance(x, Issuance)])
        if active is not None:
            result = _FindableList([x for x in result
                                    if x.active == bool(active)])
        return result

    def find_withdrawal(self, document_no=None, revision_no=None,
                        coupon=None, notification_id=None, **aliases):
        document_no = _first(aliases, ('doc', 'doc_no', 'order_no',
                                       'original_no'), document_no)
        revision_no = _first(aliases, ('rev', 'revision'), revision_no)
        coupon = _first(aliases, ('coupon_code',), coupon)
        notification_id = _first(aliases, ('notice', 'notice_id'),
                                 notification_id)
        result = []
        for item in self.withdrawals:
            if document_no is not None and item.document_no != document_no:
                continue
            if revision_no is not None and item.revision_no != revision_no:
                continue
            if coupon is not None and item.coupon_code != coupon:
                continue
            if notification_id is not None and \
                    item.notification_id != notification_id:
                continue
            result.append(item)
        return _FindableList(result)

    def for_document(self, document_no, warehouse=None):
        allocations = self._allocations.for_document(document_no, warehouse)
        return {
            'allocations': allocations,
            'issuances': self.issuances.for_document(document_no, warehouse),
            'withdrawals': _FindableList(
                [x for x in self.withdrawals
                 if x.document_no == document_no and
                 (warehouse is None or x.warehouse == normalize_warehouse(warehouse))]),
            'returned': _FindableList(
                [x for x in self.returned
                 if x.document_no == document_no and
                 (warehouse is None or x.warehouse == normalize_warehouse(warehouse))]),
        }

    def to_dict(self):
        return {
            'allocations': [x.to_dict() for x in self._allocations],
            'issuances': [x.to_dict() for x in self.issuances],
            'withdrawals': [x.to_dict() for x in self.withdrawals],
            'returned': [x.to_dict() for x in self.returned],
            'released': [x for x in self.released],
            'unused_coupons': list(self.unused_coupons),
        }

    def __getitem__(self, name):
        try:
            return getattr(self, name)
        except AttributeError:
            raise KeyError(name)

    def __repr__(self):
        return (
            'SettlementReceipt(allocations={0}, issuances={1}, '
            'withdrawals={2}, returned={3})'
        ).format(len(self._allocations), len(self.issuances),
                 len(self.withdrawals), len(self.returned))


class SettlementPreview(object):
    """A non-destructive preview of a whole-document settlement.

    Previewing consumes no coupons.  Call :meth:`confirm` (or
    :meth:`SettlementBook.confirm`) to turn the proposed allocations
    into actual issuances.
    """

    def __init__(self, book, allocations, released, returned,
                 unused_coupons, priority_order=None):
        self.book = book
        self.allocations = _FindableList(allocations)
        self.released = _FindableList(released)
        self.returned = _FindableList(returned)
        self.unused_coupons = list(unused_coupons)
        self.priority_order = list(priority_order or [])
        self.complete_documents = _FindableList()
        self.confirmed = False
        self._receipt = None

    @property
    def released_documents(self):
        return self.released

    @property
    def returned_documents(self):
        return self.returned

    @property
    def returned_differences(self):
        result = _FindableList()
        for document in self.returned:
            result.extend(document.differences)
        return result

    @property
    def released_count(self):
        return len(self.released)

    @property
    def release_count(self):
        return len(self.released)

    @property
    def allocations_for(self):
        return self.allocations

    @property
    def receipt(self):
        if self._receipt is None:
            self._receipt = self.book.receipt(preview=self)
        return self._receipt

    def confirm(self):
        """Confirm this preview and return a settlement receipt."""
        return self.book.confirm(self)

    # Useful aliases.
    commit = confirm
    apply = confirm

    def to_dict(self):
        return {
            'allocations': [x.to_dict() for x in self.allocations],
            'released': list(self.released),
            'returned': [x.to_dict() for x in self.returned],
            'unused_coupons': list(self.unused_coupons),
            'confirmed': self.confirmed,
        }

    def __repr__(self):
        return (
            'SettlementPreview(released={0}, returned={1}, allocations={2})'
        ).format(len(self.released), len(self.returned),
                 len(self.allocations))


# ----------------------------------------------------------------------
# Internal document storage.
# ----------------------------------------------------------------------

class _DocumentState(object):
    def __init__(self, warehouse, document_no, sequence):
        self.warehouse = warehouse
        self.document_no = document_no
        self.sequence = sequence
        self.revisions = OrderedDict()
        self.current_revision = None
        self.import_count = 0

    @property
    def key(self):
        return (self.warehouse, self.document_no)

    def current_records(self):
        if self.current_revision is None:
            return []
        return list(self.revisions.get(self.current_revision, {}).values())


# ----------------------------------------------------------------------
# Main settlement ledger.
# ----------------------------------------------------------------------

class SettlementBook(object):
    """Stateful ledger for provisional, whole-document settlements.

    Parameters
    ----------
    coupons : iterable or mapping, optional
        Coupon objects, coupon codes, or a mapping of code to allowance
        specification.  Defaults to the Q/G/R coupons used by the
        business process.
    priorities : iterable, optional
        Initial pending-document priority order.
    coupon_order : iterable, optional
        Explicit coupon code order.  If omitted, the order of *coupons*
        is used.
    """

    def __init__(self, coupons=None, priorities=None, coupon_order=None,
                 **kwargs):
        if 'coupon_order' in kwargs:
            coupon_order = kwargs.pop('coupon_order')
        if kwargs:
            priorities = kwargs.pop('priority_order', priorities)
            # Silently accept and ignore unknown options only if they are
            # clearly aliases for the documented ones.
            for alias in ('priority', 'order'):
                if alias in kwargs:
                    priorities = kwargs.pop(alias)
        self.coupons = _normalize_coupons(coupons)
        self._priority_order = []
        self.set_priorities(priorities or [])
        self._coupon_order = None
        if coupon_order is not None:
            self.set_coupon_order(coupon_order)

        self._documents = OrderedDict()
        self._issuances = OrderedDict()
        self._withdrawals = _FindableList()
        self._withdrawal_ids = set()
        self._last_preview = None
        self._next_sequence = 0
        self._next_issuance = 0

    # ------------------------------------------------------------------
    # Document and difference import.
    # ------------------------------------------------------------------
    def _get_document(self, warehouse, document_no, create=True):
        warehouse = normalize_warehouse(warehouse)
        document_no = _string_key(document_no)
        key = (warehouse, document_no)
        document = self._documents.get(key)
        if document is None and create:
            self._next_sequence += 1
            document = _DocumentState(warehouse, document_no,
                                      self._next_sequence)
            self._documents[key] = document
        return document

    def _next_difference_sequence(self):
        self._next_sequence += 1
        return self._next_sequence

    @staticmethod
    def _coerce_arguments(difference, kwargs):
        if difference is None:
            if not kwargs:
                raise TypeError('a difference or difference fields are required')
            return dict(kwargs)

        if isinstance(difference, DocumentDifference):
            data = difference.to_dict()
            data.update(kwargs)
            return data

        # NamedTuple, row objects, and other attribute-style records.
        try:
            from .validation import ValidationError
        except ImportError:  # pragma: no cover
            ValidationError = ()
        if hasattr(difference, '_fields') or (
                not isinstance(difference, Mapping)
                and not isinstance(difference, str)
                and not isinstance(difference, bytes)
                and not isinstance(difference, tuple)
                and hasattr(difference, '__dict__')
                and not hasattr(difference, 'args')):
            data = {}
            for name in _ALL_FIELD_NAMES:
                if hasattr(difference, name):
                    data[name] = getattr(difference, name)
            data.update(kwargs)
            if data:
                return data

        if isinstance(difference, Mapping):
            data = dict(difference)
            data.update(kwargs)
            return data

        # A raw datatest difference can be imported when the remaining
        # document coordinates are supplied as keyword arguments.
        data = dict(kwargs)
        data['difference'] = difference
        return data

    def import_difference(self, difference=None, **kwargs):
        """Import one difference and return its record.

        ``difference`` may be a :class:`DocumentDifference`, a mapping,
        or a raw datatest difference object accompanied by keyword
        coordinates such as ``warehouse='east'``, ``document_no='E17'``,
        ``revision_no='r1'``, and ``item_no='amount'``.
        """
        data = self._coerce_arguments(difference, kwargs)
        record = DocumentDifference(**data)

        if record.document_no is None:
            raise ValueError('document number is required')
        if record.warehouse is None:
            raise ValueError('warehouse is required')

        document = self._get_document(record.warehouse, record.document_no)
        if record.revision_no is None:
            revision_no = document.current_revision
        else:
            revision_no = record.revision_no

        if revision_no is None:
            revision_no = ''

        if revision_no != document.current_revision:
            document.current_revision = revision_no
            document.revisions.setdefault(revision_no, OrderedDict())

        bucket = document.revisions.setdefault(revision_no, OrderedDict())

        # Each call to import_difference() represents one imported
        # difference.  Two differences in the same revision must be
        # reconciled separately even when their values are equal, so the
        # occurrence number is derived from position within the bucket.
        # Idempotency for whole revisions is handled by import_revision().
        if record.occurrence is None:
            occurrence = 0
            used = set(x.occurrence for x in bucket.values()
                       if x.item_no == record.item_no)
            while occurrence in used:
                occurrence += 1
        else:
            occurrence = record.occurrence

        record._occurrence = occurrence
        record._sequence = self._next_difference_sequence()
        key = (record.item_no, occurrence)
        bucket[key] = record
        document.import_count += 1
        self._last_preview = None
        return record

    def import_differences(self, differences, **kwargs):
        """Import an iterable of differences in order.

        This accepts a single difference mapping, a sequence of
        difference mappings, grouped mappings, and :class:`ValidationError`
        instances.  When a :class:`ValidationError` is given, its
        differences are imported in order; document coordinates must be
        supplied as keyword arguments or carried by a mapping.
        """
        # Unwrap ValidationError and similar exception objects.
        if hasattr(differences, 'differences') and not isinstance(
                differences, Mapping):
            differences = differences.differences

        if isinstance(differences, Mapping):
            if _is_grouped_mapping(differences):
                result = []
                for document_no, rows in differences.items():
                    merged_kwargs = dict(kwargs)
                    if nonstringiter(document_no) and not isinstance(
                            document_no, str):
                        if len(document_no) == 2:
                            merged_kwargs.setdefault(
                                'warehouse', document_no[0])
                            document_no = document_no[1]
                    merged_kwargs.setdefault('document_no', document_no)
                    result.extend(self.import_differences(rows, **merged_kwargs))
                return result
            if _row_is_difference(differences):
                return [self.import_difference(differences, **kwargs)]
            # Otherwise treat it as an iterable of rows.
            differences = list(differences.values())

        result = []
        for item in differences:
            data = dict(kwargs)
            if not isinstance(item, Mapping) and not isinstance(
                    item, DocumentDifference):
                result.append(self.import_difference(item, **data))
            elif isinstance(item, Mapping):
                if _is_grouped_mapping(item):
                    result.extend(self.import_differences(item, **data))
                    continue
                merged = dict(item)
                merged.update(data)
                result.append(self.import_difference(merged))
            else:
                result.append(self.import_difference(item, **data))
        return result

    add_difference = import_difference
    add = import_difference
    ingest = import_difference
    submit = import_difference
    add_differences = import_differences
    ingest_differences = import_differences

    def import_revision(self, document_no=None, revision_no=None,
                        differences=None, warehouse=None, **kwargs):
        """Import a source revision as the complete set of its differences.

        Importing a revision does not withdraw any old issuance.  A
        coupon already issued for an earlier revision remains held until
        an explicit :meth:`withdraw` call.
        """
        # Support a batch-first call style: import_revision([...]).
        if (document_no is not None and revision_no is None
                and differences is None and warehouse is None
                and not kwargs and nonstringiter(document_no)
                and not isinstance(document_no, Mapping)):
            differences, document_no = document_no, None

        # Support a single mapping argument and a batch-first call style.
        if isinstance(document_no, Mapping):
            data = dict(document_no)
            data.update(kwargs)
            document_no = _first(data, _DOCUMENT_NAMES, document_no)
            revision_no = _first(data, _REVISION_NAMES, revision_no)
            warehouse = _first(data, _WAREHOUSE_NAMES, warehouse)
            differences = _first(data, ('differences', 'records', 'items'),
                                 differences)
            kwargs = {}

        if document_no is None and revision_no is None and differences is not None:
            # Called as import_revision([...])--the rows carry their own
            # coordinates and may include empty revisions.
            rows = list(differences)
            grouped = OrderedDict()
            for row in rows:
                if not isinstance(row, Mapping) and not isinstance(
                        row, DocumentDifference):
                    raise TypeError(
                        'batch revision rows must be mappings, got {0!r}'.
                        format(row.__class__.__name__))
                data = row.to_dict() if isinstance(row, DocumentDifference) \
                    else dict(row)
                key = (normalize_warehouse(data.get('warehouse')),
                       _string_key(data.get('document_no')),
                       _string_key(data.get('revision_no')))
                grouped.setdefault(key, []).append(dict(data))
            result = []
            for (wh, doc_no, rev), group in grouped.items():
                result.extend(self.import_revision(
                    document_no=doc_no, revision_no=rev,
                    differences=group, warehouse=wh,
                ))
            return result

        if document_no is None:
            raise ValueError('document number is required')
        if warehouse is None and differences:
            first = differences[0]
            if isinstance(first, DocumentDifference):
                warehouse = first.warehouse
            elif isinstance(first, Mapping):
                warehouse = _first(first, ('warehouse', '仓库'), None)

        if warehouse is None:
            # If the document was already seen, reuse its warehouse so
            # that importing a new revision requires only the number.
            matches = [d for d in self._documents.values()
                       if d.document_no == _string_key(document_no)]
            if len(matches) == 1:
                warehouse = matches[0].warehouse
        if warehouse is None:
            raise ValueError('warehouse is required')

        document = self._get_document(warehouse, document_no)
        if revision_no is None:
            revision_no = _first(kwargs, ('revision_no', 'revision', 'rev'),
                                 None)
        if revision_no is None:
            revision_no = document.current_revision or ''
        revision_no = _string_key(revision_no)

        rows = differences or []
        if not nonstringiter(rows):
            rows = [rows]

        normalized = []
        for row in rows:
            if isinstance(row, DocumentDifference):
                data = row.to_dict()
                data.update({
                    'warehouse': data.get('warehouse') or document.warehouse,
                    'document_no': data.get('document_no') or document.document_no,
                    'revision_no': data.get('revision_no') or revision_no,
                })
            elif isinstance(row, Mapping):
                data = dict(row)
                data.setdefault('warehouse', document.warehouse)
                data.setdefault('document_no', document.document_no)
                data.setdefault('revision_no', revision_no)
            else:
                data = {
                    'warehouse': document.warehouse,
                    'document_no': document.document_no,
                    'revision_no': revision_no,
                    'difference': row,
                }
            data['warehouse'] = document.warehouse
            data['document_no'] = document.document_no
            data['revision_no'] = revision_no
            normalized.append(data)

        # Determine whether this revision is already known.  Re-importing
        # an existing revision must be idempotent.
        existed = revision_no in document.revisions
        if existed:
            old = document.revisions[revision_no]
            old_fingerprint = self._fingerprint_records(old.values())
            new_fingerprint = self._fingerprint_inputs(normalized)
            if old_fingerprint == new_fingerprint:
                # No change to the revision contents.  Still avoid making
                # an old revision current again unless it already is.
                self._last_preview = None
                return list(old.values())

        bucket = OrderedDict()
        occurrence_counts = {}
        for data in normalized:
            record = DocumentDifference(**data)
            # The item number alone identifies a check.  Equal values in
            # the same item are separate occurrences and must be counted
            # independently; different items are always separate keys.
            occurrence = occurrence_counts.get(record.item_no, 0)
            occurrence_counts[record.item_no] = occurrence + 1
            record._occurrence = occurrence
            record._sequence = self._next_difference_sequence()
            key = (record.item_no, occurrence)
            bucket[key] = record

        document.revisions[revision_no] = bucket
        if not existed or document.current_revision is None:
            document.current_revision = revision_no
        document.import_count += 1
        self._last_preview = None
        return list(bucket.values())

    add_revision = import_revision
    load_revision = import_revision
    replace_revision = import_revision

    @staticmethod
    def _fingerprint_records(records):
        result = []
        for record in records:
            result.append((
                record.warehouse, record.document_no, record.revision_no,
                record.item_no, record.kind, record.value,
            ))
        return tuple(result)

    @staticmethod
    def _fingerprint_inputs(rows):
        result = []
        for row in rows:
            record = DocumentDifference(**row)
            result.append((
                record.warehouse, record.document_no, record.revision_no,
                record.item_no, record.kind, record.value,
            ))
        return tuple(result)

    def remove_difference(self, document_no, revision_no=None, item_no=None,
                          warehouse=None, occurrence=None):
        """Remove current differences matching the given coordinates."""
        if warehouse is not None:
            document = self._get_document(warehouse, document_no, create=False)
        else:
            matches = [d for d in self._documents.values()
                       if d.document_no == document_no]
            document = matches[0] if len(matches) == 1 else None
        if document is None:
            return 0
        revision_no = revision_no or document.current_revision
        bucket = document.revisions.get(revision_no, {})
        keys = []
        for key, record in bucket.items():
            if item_no is not None and record.item_no != item_no:
                continue
            if occurrence is not None and record.occurrence != occurrence:
                continue
            keys.append(key)
        for key in keys:
            del bucket[key]
        if keys:
            self._last_preview = None
        return len(keys)

    # ------------------------------------------------------------------
    # Priority and coupon ordering.
    # ------------------------------------------------------------------
    def set_priorities(self, priorities):
        """Set the pending-document priority order."""
        if priorities is None:
            self._priority_order = []
            return self
        if isinstance(priorities, Mapping):
            # Mapping of document -> rank; lower rank is more urgent.
            priorities = sorted(priorities.items(),
                                key=lambda x: x[1])
        self._priority_order = list(priorities)
        return self

    set_priority_order = set_priorities
    set_priority = set_priorities
    prioritize = set_priorities

    def add_priority(self, *documents):
        for doc in documents:
            if nonstringiter(doc) and not isinstance(doc, Mapping):
                self._priority_order.extend(doc)
            else:
                self._priority_order.append(doc)
        return self

    def set_coupon_order(self, coupon_order):
        """Set the final tie-break order for coupon codes."""
        if isinstance(coupon_order, Mapping):
            coupon_order = sorted(coupon_order.items(), key=lambda x: x[1])
            coupon_order = [x[0] for x in coupon_order]
        self._coupon_order = [_string_key(x) for x in coupon_order]
        return self

    def _ordered_coupons(self):
        coupons = list(self.coupons)
        if not self._coupon_order:
            return coupons
        rank = dict((code, i) for i, code in enumerate(self._coupon_order))
        return sorted(coupons, key=lambda c: (
            rank.get(c.code, len(rank)), coupons.index(c)))

    @staticmethod
    def _priority_entry_key(entry):
        """Return (exact_key, document_text) for one priority entry."""
        if isinstance(entry, Mapping):
            warehouse = _first(entry, (
                'warehouse', 'storehouse', 'depot', '仓库'), None)
            document_no = _first(entry, (
                'document_no', 'document', 'doc_no', 'order_no', '原单号'),
                None)
            return (normalize_warehouse(warehouse), _string_key(document_no)), \
                _string_key(document_no)

        if nonstringiter(entry) and not isinstance(entry, str):
            values = list(entry)
            if len(values) >= 2:
                # Treat two-item entries as (warehouse, document_no).
                warehouse = normalize_warehouse(values[0])
                document_no = _string_key(values[1])
                return (warehouse, document_no), document_no

        document_no = _string_key(entry)
        return None, document_no

    def _priority_rank(self, document):
        exact = {}
        by_number = {}
        for index, entry in enumerate(self._priority_order):
            exact_key, document_no = self._priority_entry_key(entry)
            if exact_key is not None and exact_key not in exact:
                exact[exact_key] = index
            if document_no is not None and document_no not in by_number:
                by_number[document_no] = index
        if document.key in exact:
            return (exact[document.key], document.sequence)
        if document.document_no in by_number:
            return (by_number[document.document_no], document.sequence)
        return (len(self._priority_order) + document.sequence, document.sequence)

    # ------------------------------------------------------------------
    # Preview and confirmation.
    # ------------------------------------------------------------------
    def _active_issuances(self):
        return [x for x in self._issuances.values() if x.active]

    def _issuance_key(self, issuance):
        diff = issuance.difference
        return (diff.warehouse, diff.document_no, diff.revision_no,
                diff.item_no, diff.occurrence)

    def _prepare_preview(self):
        """Build candidate documents, covered records, and coupon tokens."""
        active = self._active_issuances()
        covered = set()
        used_capacity = {}
        for issuance in active:
            diff = issuance.difference
            key = (diff.warehouse, diff.document_no, diff.revision_no,
                   diff.item_no, diff.occurrence)
            covered.add(key)
            used_capacity[issuance.coupon_code] = \
                used_capacity.get(issuance.coupon_code, 0) + 1

        candidates = []
        already_released = []
        for document in self._documents.values():
            records = document.current_records()
            # A revision with no differences has passed validation.  It is
            # complete whether or not an old revision still holds a coupon.
            all_covered = all(
                (record.warehouse, record.document_no, record.revision_no,
                 record.item_no, record.occurrence) in covered
                for record in records
            )
            if all_covered:
                already_released.append(document)
                continue

            remaining = [
                record for record in records
                if (record.warehouse, record.document_no, record.revision_no,
                    record.item_no, record.occurrence) not in covered
            ]
            candidates.append((document, records, remaining))

        candidates.sort(key=lambda item: self._priority_rank(item[0]))

        coupons = self._ordered_coupons()
        tokens = []
        for coupon in coupons:
            capacity = coupon.capacity
            used = used_capacity.get(coupon.code, 0)
            for slot in range(max(0, capacity - used)):
                tokens.append((coupon, slot))

        return candidates, already_released, tokens, used_capacity

    def preview(self, priorities=None, coupon_order=None):
        """Pre-review the current pending documents without confirming."""
        if priorities is not None:
            self.set_priorities(priorities)
        if coupon_order is not None:
            self.set_coupon_order(coupon_order)

        candidates, already_released, tokens, used_capacity = \
            self._prepare_preview()

        token_index = dict((token, i) for i, token in enumerate(tokens))
        docs = [item[0] for item in candidates]
        all_records = [item[1] for item in candidates]
        remaining_records = [item[2] for item in candidates]
        n = len(docs)

        best = {
            'key': None,
            'flags': None,
            'allocations': None,
            'remaining': None,
        }

        def assignment_key(flags, allocations):
            pass_bits = tuple(0 if flag else 1 for flag in flags)
            alloc_bits = []
            for index, flag in enumerate(flags):
                if not flag:
                    continue
                by_record = allocations[index]
                for record in remaining_records[index]:
                    token = by_record[id(record)]
                    alloc_bits.append(token_index[token])
            return (-sum(1 for flag in flags if flag), pass_bits,
                    tuple(alloc_bits))

        def save_solution(flags, allocations, available):
            key = assignment_key(flags, allocations)
            if best['key'] is None or key < best['key']:
                best['key'] = key
                best['flags'] = tuple(flags)
                best['allocations'] = [dict(x) for x in allocations]
                best['remaining'] = list(available)

        def match_records(records, available):
            """Yield (mapping record-id -> token, remaining tokens)."""
            if not records:
                yield {}, list(available)
                return
            record = records[0]
            rest = records[1:]
            for index, token in enumerate(available):
                coupon = token[0]
                if not coupon.matches(record):
                    continue
                next_available = available[:index] + available[index + 1:]
                for mapping, remaining in match_records(rest, next_available):
                    mapping = dict(mapping)
                    mapping[id(record)] = token
                    yield mapping, remaining

        def search(index, available, flags, allocations, released_count):
            if index == n:
                save_solution(flags, allocations, available)
                return

            # Upper-bound prune.  The saved score's first component is
            # negative count, so this comparison is straightforward.
            if best['key'] is not None:
                max_possible = released_count + (n - index)
                if max_possible < -best['key'][0]:
                    return

            document = docs[index]
            records = remaining_records[index]

            # Try releasing the document first.  This does not affect the
            # objective (which is compared explicitly), but it makes the
            # search deterministic and easy to follow.
            if len(records) <= len(available):
                for mapping, remaining in match_records(records, available):
                    flags.append(True)
                    allocations.append(mapping)
                    search(index + 1, remaining, flags, allocations,
                           released_count + 1)
                    allocations.pop()
                    flags.pop()

            # Otherwise return the whole document and consume nothing.
            flags.append(False)
            allocations.append({})
            search(index + 1, available, flags, allocations, released_count)
            allocations.pop()
            flags.pop()

        if n:
            search(0, list(tokens), [], [], 0)

        if best['flags'] is None:
            flags = [False] * n
            allocations = [{} for _ in range(n)]
            remaining_tokens = list(tokens)
        else:
            flags = list(best['flags'])
            allocations = best['allocations']
            remaining_tokens = best['remaining']

        allocations_out = _FindableList()
        released = _FindableList()
        returned = _FindableList()

        for index, document in enumerate(docs):
            if flags[index]:
                released.append(document.document_no)
                for record in remaining_records[index]:
                    token = allocations[index][id(record)]
                    allocations_out.append(Allocation(
                        record, token[0].code, status='proposed'))
            else:
                # A whole-document return preserves every original
                # difference, including one still held by an old issuance.
                returned.append(ReturnedDocument(
                    document.warehouse, document.document_no,
                    document.current_revision, all_records[index],
                    reason='one or more differences remain uncovered',
                ))

        unused = [token[0].code for token in remaining_tokens]
        preview = SettlementPreview(
            self, allocations_out, released, returned, unused,
            priority_order=self._priority_order,
        )
        # Documents completed in an earlier settlement remain complete,
        # but they are not "newly released" in this preview.
        preview.complete_documents = _FindableList(
            [d.document_no for d in already_released])
        self._last_preview = preview
        return preview

    settle = preview
    review = preview
    pre_review = preview
    prereview = preview
    preflight = preview
    run = preview
    evaluate = preview

    def confirm(self, preview=None, receipt_id=None):
        """Confirm a preview and turn proposed allocations into issuances.

        Confirming the same preview twice is idempotent: an issuance that
        already exists for the same difference and coupon is not created
        again.
        """
        if preview is None:
            preview = self._last_preview
        if preview is None:
            preview = self.preview()
        elif not isinstance(preview, SettlementPreview):
            raise TypeError('expected SettlementPreview, got {0!r}'.format(
                preview.__class__.__name__))

        # Never issue more than a coupon's capacity.  A stale preview can
        # propose a coupon that has since been taken by another confirmed
        # preview; in that case the document must go back, not overdraw
        # the coupon.
        used = {}
        for issuance in self._issuances.values():
            if issuance.active:
                used[issuance.coupon_code] = \
                    used.get(issuance.coupon_code, 0) + 1

        allowed_allocations = []
        overdraw_documents = set()
        for allocation in preview.allocations:
            record = allocation.difference
            code = allocation.coupon_code
            capacity = None
            for coupon in self.coupons:
                if coupon.code == code:
                    capacity = coupon.capacity
                    break
            already = used.get(code, 0)
            if capacity is not None and already >= capacity:
                overdraw_documents.add(
                    (record.warehouse, record.document_no))
                continue
            used[code] = already + 1
            allowed_allocations.append(allocation)

        if overdraw_documents:
            # Move every allocation belonging to an overdrawn document
            # back to the returned pile.
            preview.allocations = _FindableList(
                [x for x in preview.allocations
                 if (x.difference.warehouse, x.difference.document_no)
                 not in overdraw_documents])
            returned_keys = set(x.document_key for x in preview.returned)
            for warehouse, document_no in overdraw_documents:
                preview.released = _FindableList(
                    [x for x in preview.released if x != document_no])
                if (warehouse, document_no) in returned_keys:
                    continue
                document = self._documents.get((warehouse, document_no))
                if document is None:
                    continue
                preview.returned.append(ReturnedDocument(
                    warehouse, document_no, document.current_revision,
                    document.current_records(),
                    reason='coupon capacity already used by another preview',
                ))

        for allocation in allowed_allocations:
            record = allocation.difference
            existing = None
            for issuance in self._issuances.values():
                if issuance.active and self._issuance_key(issuance) == \
                        (record.warehouse, record.document_no,
                         record.revision_no, record.item_no,
                         record.occurrence):
                    existing = issuance
                    break
            if existing is not None:
                continue

            self._next_issuance += 1
            issuance_id = receipt_id or 'issuance-{0}'.format(self._next_issuance)
            # Keep IDs unique even when a caller supplies a receipt_id.
            if issuance_id in self._issuances:
                suffix = 1
                base = issuance_id
                while issuance_id in self._issuances:
                    suffix += 1
                    issuance_id = '{0}-{1}'.format(base, suffix)

            issuance = Issuance(
                record, allocation.coupon_code, status='confirmed',
                issuance_id=issuance_id,
            )
            self._issuances[issuance_id] = issuance

        preview.confirmed = True
        self._last_preview = preview
        preview._receipt = None
        return self.receipt(preview=preview)

    commit = confirm
    apply = confirm
    accept = confirm

    def withdraw(self, document_no=None, revision_no=None, coupon=None,
                 issuance=None, issuance_id=None, notification_id=None,
                 warehouse=None, item_no=None, **kwargs):
        """Withdraw an old issuance and release its coupon slot.

        Re-sending the same withdrawal (identified by *notification_id*
        or by the same already-withdrawn issuance) is a no-op.
        """
        if isinstance(document_no, Issuance):
            issuance = document_no
            document_no = None
        elif isinstance(document_no, Mapping):
            data = dict(document_no)
            data.update(kwargs)
            document_no = _first(data, ('document_no', 'document', 'doc_no',
                                        'order_no', '原单号'), None)
            revision_no = _first(data, ('revision_no', 'revision', 'rev',
                                        '源修订号'), revision_no)
            coupon = _first(data, ('coupon', 'coupon_code', '批条'), coupon)
            issuance_id = _first(data, ('issuance_id', 'id'), issuance_id)
            notification_id = _first(data, (
                'notification_id', 'notice_id', 'withdrawal_id', 'cancel_id',
                '撤回通知号',
            ), notification_id)
            warehouse = _first(data, ('warehouse', '仓库'), warehouse)
            item_no = _first(data, ('item_no', 'item', '校验项编号'), item_no)

        if notification_id is not None and notification_id in self._withdrawal_ids:
            existing = [x for x in self._withdrawals
                        if x.notification_id == notification_id]
            return WithdrawalResult(existing, False, notification_id)

        document_no = _string_key(document_no)
        revision_no = _string_key(revision_no)
        coupon = _string_key(coupon)
        item_no = _string_key(item_no)
        warehouse = normalize_warehouse(warehouse) if warehouse is not None else None

        targets = []
        if issuance is not None:
            if not isinstance(issuance, Issuance):
                raise TypeError('expected Issuance, got {0!r}'.format(
                    issuance.__class__.__name__))
            targets = [issuance]
        elif issuance_id is not None:
            found = self._issuances.get(issuance_id)
            if found is not None:
                targets = [found]
        else:
            for candidate in self._issuances.values():
                if candidate.document_no != document_no:
                    continue
                if revision_no is not None and \
                        candidate.revision_no != revision_no:
                    continue
                if warehouse is not None and candidate.warehouse != warehouse:
                    continue
                if item_no is not None and candidate.item_no != item_no:
                    continue
                if coupon is not None and candidate.coupon_code != coupon:
                    continue
                targets.append(candidate)

        withdrawals = []
        changed = False
        for target in targets:
            if not target.active:
                continue
            target.withdrawn = True
            target.status = 'withdrawn'
            target.withdrawal_id = notification_id
            target.notification_id = notification_id
            withdrawal = Withdrawal(target, notification_id, changed=True)
            self._withdrawals.append(withdrawal)
            withdrawals.append(withdrawal)
            changed = True

        if notification_id is not None:
            self._withdrawal_ids.add(notification_id)

        if changed:
            self._last_preview = None

        return WithdrawalResult(withdrawals, changed, notification_id)

    revoke = withdraw
    withdraw_issuance = withdraw
    withdraw_exemption = withdraw
    cancel = withdraw

    # ------------------------------------------------------------------
    # Receipts and queries.
    # ------------------------------------------------------------------
    def receipt(self, preview=None):
        """Return a queryable receipt for the current settled state.

        Passing a preview includes that preview's proposals and returned
        documents.  Passing ``False`` (or ``None`` with no preview on
        record) returns only confirmed state.
        """
        if preview is None:
            preview = self._last_preview
        elif preview is False:
            preview = None

        effective = _FindableList()
        for issuance in self._issuances.values():
            effective.append(issuance)

        if preview is not None:
            # Proposed allocations are shown alongside confirmed ones,
            # but only when the same difference is not already covered.
            covered = set()
            for issuance in self._issuances.values():
                if issuance.active:
                    covered.add(self._issuance_key(issuance))
            for allocation in preview.allocations:
                diff = allocation.difference
                key = (diff.warehouse, diff.document_no, diff.revision_no,
                       diff.item_no, diff.occurrence)
                if key in covered:
                    continue
                effective.append(Allocation(
                    diff, allocation.coupon_code, status='proposed',
                    issuance_id=allocation.issuance_id,
                ))

        if preview is not None:
            returned = _FindableList(preview.returned)
            released = _FindableList(preview.released)
            unused = list(preview.unused_coupons)
        else:
            candidates, already, tokens, used = self._prepare_preview()
            returned = _FindableList()
            released = _FindableList([d.document_no for d in already])
            for document, records, remaining in candidates:
                if remaining:
                    returned.append(ReturnedDocument(
                        document.warehouse, document.document_no,
                        document.current_revision, records,
                        reason='not yet pre-reviewed',
                    ))
                else:
                    released.append(document.document_no)
            unused = [token[0].code for token in tokens]

        return SettlementReceipt(
            allocations=effective,
            issuances=list(self._issuances.values()),
            withdrawals=list(self._withdrawals),
            returned=returned,
            released=released,
            unused_coupons=unused,
            preview=preview,
            confirmed=preview.confirmed if preview is not None else None,
        )

    get_receipt = receipt
    report = receipt

    # Book-level import of a captured validation error.
    def settle_error(self, validation_error, **kwargs):
        """Import the differences of a ``ValidationError`` and preview."""
        self.import_differences(validation_error, **kwargs)
        return self.preview()

    import_error = settle_error

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, tb):
        if exc_type is None:
            return False
        from .validation import ValidationError
        if not issubclass(exc_type, ValidationError):
            return False
        # Do not swallow validation errors implicitly: callers must
        # explicitly import them so document coordinates are recorded.
        return False

    def documents(self):
        """Return the current document numbers in import order."""
        return [d.document_no for d in self._documents.values()]

    @property
    def priorities(self):
        return list(self._priority_order)

    @property
    def priority_order(self):
        return list(self._priority_order)

    @property
    def issuances(self):
        return list(self._issuances.values())

    @property
    def withdrawals(self):
        return list(self._withdrawals)

    def __repr__(self):
        return 'SettlementBook(documents={0}, coupons={1})'.format(
            len(self._documents), [c.code for c in self.coupons])


# ----------------------------------------------------------------------
# Compatibility aliases and convenience functions.
# ----------------------------------------------------------------------

SettlementLedger = SettlementBook
WaiverBook = SettlementBook
WaiverLedger = SettlementBook
ExemptionBook = SettlementBook
ExemptionLedger = SettlementBook
CouponBook = SettlementBook
BatchSettlement = SettlementBook
TemporaryExemptionBook = SettlementBook

Settlement = SettlementPreview
Preview = SettlementPreview
Receipt = SettlementReceipt
Waiver = Issuance
CouponAllocation = Allocation


def settle(differences, priorities=None, coupons=None, coupon_order=None,
           **kwargs):
    """One-shot settlement preview for *differences*.

    Returns a :class:`SettlementPreview`.  The objects are intentionally
    the same as those used by :class:`SettlementBook`, so callers can
    ``confirm()`` the preview if a stateful ledger is desired later.
    """
    book = SettlementBook(coupons=coupons, priorities=priorities,
                          coupon_order=coupon_order, **kwargs)
    if differences is not None:
        if isinstance(differences, Mapping) and \
                _first(differences, ('differences', 'records', 'items'),
                       None) is not None:
            # An envelope with a top-level document coordinate and a
            # list of differences.
            envelope_kwargs = dict((k, v) for k, v in differences.items()
                                   if k in _ALL_FIELD_NAMES)
            envelope_kwargs.update(kwargs)
            records = _first(differences, ('differences', 'records', 'items'))
            book.import_differences(records, **envelope_kwargs)
        elif nonstringiter(differences) or isinstance(differences, Mapping):
            book.import_differences(differences)
        else:
            book.import_difference(differences)
    return book.preview()


def settle_validation(validation_error, **kwargs):
    """Settle the differences from a :class:`ValidationError`.

    Document coordinates are supplied as keyword arguments::

        with SettlementBook() as book:
            try:
                validate(data, requirement)
            except ValidationError as error:
                preview = book.settle_error(
                    error,
                    warehouse='east',
                    document_no='E17',
                    revision_no='r1',
                    item_no='amount',
                )
    """
    return settle(validation_error, **kwargs)


settle_error = settle_validation


def preview_settlement(differences, priorities=None, coupons=None,
                       coupon_order=None, **kwargs):
    """Alias for :func:`settle`."""
    return settle(differences, priorities=priorities, coupons=coupons,
                  coupon_order=coupon_order, **kwargs)


settle_differences = settle
preview_differences = settle
