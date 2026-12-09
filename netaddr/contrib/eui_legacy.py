"""
Reconciliation support for legacy 8-byte EUI ticket archives.

Background
----------

Old counter ("shift") devices only kept an 8-byte ticket value, but a shift
may have produced that value with one of two netaddr EUI conventions:

* ``plain``    -- :meth:`netaddr.EUI.eui64` for 48-bit originals, identity
  for native 64-bit originals;
* ``modified`` -- :meth:`netaddr.EUI.modified_eui64` (the RFC 4291 u-bit
  inversion) for 48-bit originals, u-bit inversion for native 64-bit
  originals.

A 48-bit original and a native 64-bit original can therefore land on the
same legacy 8 bytes, and repeated readings of the same original produce
duplicate legacy records. Per shift the evidence is always explainable;
once same-value records are considered together, constraints from different
shifts can contradict each other, so a single signable new-shift rule may
not exist.

The archive stores a million tickets in columnar :mod:`array` columns (well
under 96 MiB of extra resident memory) and hands out short-lived
:class:`LegacyReceipt` views, while every explanation can be re-opened and
re-verified against the live :mod:`netaddr` library.
"""

from array import array
from bisect import bisect_left

from netaddr import EUI

PLAIN = 'plain'
MODIFIED = 'modified'
RULES = (PLAIN, MODIFIED)
_RULE_CODES = (0, 1, 2)
_RULE_BY_CODE = {0: None, 1: PLAIN, 2: MODIFIED}
_RULE_CODE = {None: 0, PLAIN: 1, MODIFIED: 2}

#: Difference between the two conventions: the EUI u-bit, byte 1 bit 1.
UBIT_MASK = 0x0200000000000000

#: Marker inserted between OUI and EI when an EUI-48 becomes an EUI-64.
FFFE = 0xFFFE
FFFE_MASK = 0x000000FFFF000000

EUI48_MAX = (1 << 48) - 1
EUI64_MAX = (1 << 64) - 1
_PENDING = (1 << 64) - 1
_NO_SHELF = -1
_SIGNED_OFFSET = 1 << 63

__all__ = (
    'PLAIN',
    'MODIFIED',
    'RULES',
    'UBIT_MASK',
    'FFFE',
    'FFFE_MASK',
    'EUI48_MAX',
    'EUI64_MAX',
    'EuiLegacyError',
    'KeyClashError',
    'LegacyReceipt',
    'Explanation',
    'CounterShift',
    'LegacyArchive',
    'LegacyArchiveBuilder',
    'ReconcileReport',
    'AcceptanceReport',
    'convert',
    'verify_output',
    'invert_legacy',
)


def _radix_sort_ids(column):
    """
    Stable LSD radix sort of row ids by one 64-bit column.

    Pure :mod:`array` storage (no Python-int key list), four 16-bit
    passes covering all 64 bits. Signed columns are shifted so their order
    matches unsigned radix order. Returns a compact ``'I'`` array of row
    indices.
    """
    size = len(column)
    if size == 0:
        return array('I')
    signed = column.typecode == 'q'
    order = array('I', range(size))
    tmp = array('I', bytes(4 * size))
    digit_bits = 16
    radix = 1 << digit_bits
    mask = radix - 1
    for shift in (0, digit_bits, digit_bits * 2, digit_bits * 3):
        counts = array('I', bytes(4 * radix))
        for idx in order:
            key = column[idx]
            if signed:
                key = (key + _SIGNED_OFFSET) & EUI64_MAX
            counts[(key >> shift) & mask] += 1
        total = 0
        for bucket in range(radix):
            step = counts[bucket]
            counts[bucket] = total
            total += step
        for idx in order:
            key = column[idx]
            if signed:
                key = (key + _SIGNED_OFFSET) & EUI64_MAX
            digit = (key >> shift) & mask
            tmp[counts[digit]] = idx
            counts[digit] += 1
        order, tmp = tmp, order
    return order


class _CompactKeyMap(object):
    """
    Open-addressing hash map of 64-bit keys to one row id, in raw arrays.

    Unlike a Python ``set``/``dict`` it stores no boxed ints, so a table
    for a million keys stays around a dozen MiB. Used for the retained
    distinct-origin maps and for transient distinct-output counting; it
    resizes itself to keep the load factor near 0.7.
    """

    _EMPTY = 0xFFFFFFFF
    _MAX_LOAD = 0.7

    def __init__(self, expected):
        capacity = 8
        # Keep the load factor at or below ~0.7 to bound probe lengths.
        while capacity < int(expected / self._MAX_LOAD) + 1:
            capacity <<= 1
        self._capacity = capacity
        self._mask = capacity - 1
        self._keys = array('Q', bytes(8 * capacity))
        self._rows = array('I', [self._EMPTY]) * capacity
        self.distinct = 0

    @staticmethod
    def _mix(key):
        # splitmix64 finaliser: good avalanche for patterned EUI values.
        key = (key + 0x9E3779B97F4A7C15) & EUI64_MAX
        key = ((key ^ (key >> 30)) * 0xBF58476D1CE4E5B9) & EUI64_MAX
        key = ((key ^ (key >> 27)) * 0x94D049BB133111EB) & EUI64_MAX
        return key ^ (key >> 31)

    def _resize(self, new_capacity):
        old_keys = self._keys
        old_rows = self._rows
        self._capacity = new_capacity
        self._mask = new_capacity - 1
        self._keys = array('Q', bytes(8 * new_capacity))
        self._rows = array('I', [self._EMPTY]) * new_capacity
        for slot, owner in enumerate(old_rows):
            if owner != self._EMPTY:
                self._insert_existing(old_keys[slot], owner)

    def _insert_existing(self, key, row_id):
        slot = self._mix(key) & self._mask
        keys = self._keys
        rows = self._rows
        while True:
            if rows[slot] == self._EMPTY:
                keys[slot] = key
                rows[slot] = row_id
                return
            slot = (slot + 1) & self._mask

    def insert(self, key, row_id):
        """
        Record ``key`` owned by ``row_id``.

        :return: the row id already owning the key, or ``None`` for a new
            key. The distinct-key counter only advances for new keys.
        """
        if (self.distinct + 1) > self._capacity * self._MAX_LOAD:
            self._resize(self._capacity << 1)
        slot = self._mix(key) & self._mask
        keys = self._keys
        rows = self._rows
        while True:
            owner = rows[slot]
            if owner == self._EMPTY:
                keys[slot] = key
                rows[slot] = row_id
                self.distinct += 1
                return None
            if keys[slot] == key:
                return owner
            slot = (slot + 1) & self._mask

    def contains(self, key):
        slot = self._mix(key) & self._mask
        keys = self._keys
        rows = self._rows
        while True:
            if rows[slot] == self._EMPTY:
                return False
            if keys[slot] == key:
                return True
            slot = (slot + 1) & self._mask

    def resident_bytes(self):
        import sys

        return sys.getsizeof(self._keys) + sys.getsizeof(self._rows)


class _CompactKeyOnlySet(object):
    """
    Keys-only open-addressing set of 64-bit values in raw arrays.

    Membership and distinct counting without storing a row id: a packed
    keys array plus one occupancy byte per slot. Roughly 9 bytes/slot
    versus 12 for :class:`_CompactKeyMap`, used for the retained per-width
    distinct-origin sets. Resizes to keep load near 0.7.
    """

    _MAX_LOAD = 0.7

    def __init__(self, expected):
        capacity = 8
        while capacity < int(expected / self._MAX_LOAD) + 1:
            capacity <<= 1
        self._capacity = capacity
        self._mask = capacity - 1
        self._keys = array('Q', bytes(8 * capacity))
        self._used = bytearray(capacity)
        self.distinct = 0

    @staticmethod
    def _mix(key):
        return _CompactKeyMap._mix(key)

    def _rehash(self, new_capacity):
        old_keys = self._keys
        old_used = self._used
        self._capacity = new_capacity
        self._mask = new_capacity - 1
        self._keys = array('Q', bytes(8 * new_capacity))
        self._used = bytearray(new_capacity)
        for slot, occupied in enumerate(old_used):
            if occupied:
                self._insert_existing(old_keys[slot])

    def _insert_existing(self, key):
        slot = self._mix(key) & self._mask
        keys = self._keys
        used = self._used
        while used[slot]:
            slot = (slot + 1) & self._mask
        keys[slot] = key
        used[slot] = 1

    def add(self, key):
        """Add ``key``; return True only when it was not already present."""
        if (self.distinct + 1) > self._capacity * self._MAX_LOAD:
            self._rehash(self._capacity << 1)
        slot = self._mix(key) & self._mask
        keys = self._keys
        used = self._used
        while used[slot]:
            if keys[slot] == key:
                return False
            slot = (slot + 1) & self._mask
        keys[slot] = key
        used[slot] = 1
        self.distinct += 1
        return True

    def __contains__(self, key):
        slot = self._mix(key) & self._mask
        keys = self._keys
        used = self._used
        while used[slot]:
            if keys[slot] == key:
                return True
            slot = (slot + 1) & self._mask
        return False

    def resident_bytes(self):
        import sys

        return sys.getsizeof(self._keys) + sys.getsizeof(self._used)


class _CompactValueSet(object):
    """Membership-only 64-bit set backed by :class:`_CompactKeyMap`."""

    __slots__ = ('_map',)

    def __init__(self, values):
        self._map = _CompactKeyMap(len(values))
        for pos, value in enumerate(values):
            self._map.insert(value, pos)

    def __contains__(self, value):
        return self._map.contains(value)

    def __len__(self):
        return self._map.distinct


# Flag byte layout.
_F_CONFIRMED = 0x01
_F_EXTERNAL = 0x02
_SC_UNKNOWN = 0 << 2
_SC_TRUE = 1 << 2
_SC_FALSE = 2 << 2
_SC_MASK = 0x0C
_RULE_SHIFT = 4


class EuiLegacyError(Exception):
    """Base class for legacy archive reconciliation failures."""


class KeyClashError(EuiLegacyError):
    """Two distinct confirmed originals would share one new 8-byte key."""

    def __init__(self, message, left, right, new_value):
        super(KeyClashError, self).__init__(message)
        self.left = left
        self.right = right
        self.new_value = new_value


def _check_width(origin_width, value):
    if origin_width == 48:
        if not 0 <= value <= EUI48_MAX:
            raise ValueError('48-bit original outside range: %#x' % value)
    elif origin_width == 64:
        if not 0 <= value <= EUI64_MAX:
            raise ValueError('64-bit original outside range: %#x' % value)
    else:
        raise ValueError('origin width must be 48 or 64, got %r' % origin_width)


def convert(rule, origin_width, value):
    """
    Return the 8-byte unsigned integer produced by ``rule`` for an original.

    Mirrors :meth:`netaddr.EUI.eui64` / :meth:`netaddr.EUI.modified_eui64`
    using integer arithmetic so bulk archives stay cheap. Use
    :func:`verify_output` to check the result against the real library.
    """
    if rule not in RULES:
        raise ValueError('unknown rule %r, expected one of %r' % (rule, RULES))
    _check_width(origin_width, value)
    if origin_width == 48:
        first_three = value >> 24
        last_three = value & 0xFFFFFF
        result = (first_three << 40) | 0xFFFE000000 | last_three
    else:
        result = value
    if rule == MODIFIED:
        result ^= UBIT_MASK
    return result


def verify_output(rule, origin_width, value):
    """
    Recompute the 8 output bytes with the real :mod:`netaddr` library.

    :return: the packed 8-byte :class:`bytes` netaddr would emit.
    :raises EuiLegacyError: if the library result disagrees with
        :func:`convert`, proving the local arithmetic is out of step.
    """
    expected = convert(rule, origin_width, value)
    eui = EUI(value, version=origin_width)
    if rule == PLAIN:
        actual = int(eui.eui64())
    else:
        actual = int(eui.modified_eui64())
    if actual != expected:
        raise EuiLegacyError(
            'netaddr mismatch for %r: local=%#018x library=%#018x'
            % ((rule, origin_width, value), expected, actual)
        )
    return expected.to_bytes(8, 'big')


def invert_legacy(legacy_value, rule):
    """
    Return every plausible ``(origin_width, origin_value)`` for a legacy
    8-byte value under ``rule``.

    A value with the ``FF-FE`` middle marker is invertible to a 48-bit
    original. Every 64-bit value is also a legitimate native EUI-64
    original, so collisions between the two widths are reported rather than
    hidden.
    """
    if not 0 <= legacy_value <= EUI64_MAX:
        raise ValueError('legacy value outside 64-bit range: %#x' % legacy_value)
    value = legacy_value ^ UBIT_MASK if rule == MODIFIED else legacy_value
    candidates = [(64, value)]
    if (value & FFFE_MASK) >> 24 == FFFE:
        eui48 = ((value >> 40) << 24) | (value & 0xFFFFFF)
        candidates.append((48, eui48))
    return tuple(candidates)


def _encode_flags(receipt):
    flags = 0
    if receipt.origin_width is not None:
        flags |= _F_CONFIRMED
    if receipt.external_ref:
        flags |= _F_EXTERNAL
    if receipt.same_content is True:
        flags |= _SC_TRUE
    elif receipt.same_content is False:
        flags |= _SC_FALSE
    flags |= _RULE_CODE[receipt.rule] << _RULE_SHIFT
    return flags


class LegacyReceipt(object):
    """
    One historical ticket: the legacy 8-byte value plus everything still
    known about the original behind it.

    Objects built directly with the constructor are plain input records.
    Receipts returned from a :class:`LegacyArchive` are lightweight views
    over the archive's compact columns; they expose the same read-only
    properties and reflect later :meth:`LegacyArchive.confirm_origin` calls.

    :param shift_id: counter shift that signed the receipt.
    :param seq: per-shift sequence number, the shift-local ticket index.
    :param legacy_value: the 8-byte value the old device recorded.
    :param shelf: authorised shelf (rack) recorded on the ticket.
    :param origin_width: ``48``, ``64`` or ``None`` when the width is still
        to be verified.
    :param origin_value: the original identifier, or ``None`` if pending.
    :param occurrence: occurrence number of this original within the shift.
    :param same_content: whether the two physical readings were identical,
        ``None`` if the ticket does not record it.
    :param rule: the convention :data:`PLAIN` / :data:`MODIFIED` if the
        ticket itself pins one down, otherwise ``None``.
    :param external_ref: ``True`` when the ticket number is already quoted
        outside the archive; its 8 bytes must be preserved verbatim.
    """

    __slots__ = (
        '_shift_id',
        '_seq',
        '_legacy_value',
        '_shelf',
        '_origin_width',
        '_origin_value',
        '_occurrence',
        '_same_content',
        '_rule',
        '_external_ref',
        '_archive',
        '_idx',
    )

    def __init__(
        self,
        shift_id,
        seq,
        legacy_value,
        shelf=None,
        origin_width=None,
        origin_value=None,
        occurrence=1,
        same_content=None,
        rule=None,
        external_ref=False,
    ):
        if rule is not None and rule not in RULES:
            raise ValueError('unknown rule %r' % (rule,))
        if not 0 <= legacy_value <= EUI64_MAX:
            raise ValueError('legacy value outside 64-bit range')
        if (origin_width is None) != (origin_value is None):
            raise ValueError('origin width and value must be set together')
        if origin_width is not None:
            _check_width(origin_width, origin_value)
        # Underscore fields are only used by free-standing input records;
        # archive views read columns through the properties below.
        self._shift_id = shift_id
        self._seq = seq
        self._legacy_value = legacy_value
        self._shelf = shelf
        self._origin_width = origin_width
        self._origin_value = origin_value
        self._occurrence = occurrence
        self._same_content = same_content
        self._rule = rule
        self._external_ref = external_ref
        self._archive = None
        self._idx = None

    @classmethod
    def _bind(cls, archive, idx):
        view = cls.__new__(cls)
        view._archive = archive
        view._idx = idx
        return view

    @property
    def key(self):
        """Stable identity of the ticket itself."""
        return self.shift_id, self.seq

    @property
    def origin_confirmed(self):
        return self.origin_width is not None

    @property
    def origin_id(self):
        """
        Identity of the confirmed original, or ``None`` while pending.

        Occurrence is deliberately excluded: repeated occurrences of one
        original naturally share its output bytes, whereas two different
        width/value identities must never share a new key.
        """
        if not self.origin_confirmed:
            return None
        return self.origin_width, self.origin_value

    def output(self, rule):
        """The 8 output bytes this receipt's original gets under ``rule``."""
        if not self.origin_confirmed:
            raise EuiLegacyError('receipt %s origin is pending' % (self.key,))
        return convert(rule, self.origin_width, self.origin_value)

    def packed_legacy(self):
        return self.legacy_value.to_bytes(8, 'big')

    def __eq__(self, other):
        return isinstance(other, LegacyReceipt) and other.key == self.key

    def __hash__(self):
        return hash(self.key)

    def __repr__(self):
        return 'LegacyReceipt(%r, %r, %#018x)' % (self.shift_id, self.seq, self.legacy_value)


# Property wiring for archive-bound views: each attribute reads its column.
def _column_property(name, column):
    def getter(self):
        archive = self._archive
        if archive is None:
            return getattr(self, '_' + name)
        return column(archive)[self._idx]

    return property(getter)


def _shift_getter(self):
    if self._archive is None:
        return self._shift_id
    return self._archive._shift_names[self._archive._shift[self._idx]]


def _shelf_getter(self):
    if self._archive is None:
        return self._shelf
    code = self._archive._shelf[self._idx]
    return None if code == _NO_SHELF else self._archive._shelf_names[code]


def _width_getter(self):
    if self._archive is None:
        return self._origin_width
    if not (self._archive._flags[self._idx] & _F_CONFIRMED):
        return None
    return 48 if self._archive._width48[self._idx] else 64


def _origin_getter(self):
    if self._archive is None:
        return self._origin_value
    value = self._archive._origin[self._idx]
    return None if value == _PENDING else value


def _occurrence_getter(self):
    if self._archive is None:
        return self._occurrence
    return self._archive._occurrence[self._idx]


def _same_content_getter(self):
    if self._archive is None:
        return self._same_content
    bits = self._archive._flags[self._idx] & _SC_MASK
    if bits == _SC_TRUE:
        return True
    if bits == _SC_FALSE:
        return False
    return None


def _rule_getter(self):
    if self._archive is None:
        return self._rule
    code = self._archive._flags[self._idx] >> _RULE_SHIFT
    return _RULE_BY_CODE[code]


def _external_getter(self):
    if self._archive is None:
        return self._external_ref
    return bool(self._archive._flags[self._idx] & _F_EXTERNAL)


LegacyReceipt.shift_id = property(_shift_getter)
LegacyReceipt.shelf = property(_shelf_getter)
LegacyReceipt.origin_width = property(_width_getter)
LegacyReceipt.origin_value = property(_origin_getter)
LegacyReceipt.occurrence = property(_occurrence_getter)
LegacyReceipt.same_content = property(_same_content_getter)
LegacyReceipt.rule = property(_rule_getter)
LegacyReceipt.external_ref = property(_external_getter)
LegacyReceipt.legacy_value = _column_property('legacy_value', lambda archive: archive._legacy)
LegacyReceipt.seq = _column_property('seq', lambda archive: archive._seq)


class Explanation(object):
    """
    A re-openable explanation of one legacy value: every receipt sharing it,
    every plausible original under each rule, and the output bytes.
    """

    __slots__ = ('legacy_value', 'receipts', 'candidates', 'outputs')

    def __init__(self, legacy_value, receipts):
        self.legacy_value = legacy_value
        self.receipts = tuple(receipts)
        self.candidates = {rule: invert_legacy(legacy_value, rule) for rule in RULES}
        self.outputs = {
            rule: convert(rule, width, value)
            for rule in RULES
            for width, value in self.candidates[rule]
        }

    def verify(self):
        """Check every candidate's output bytes against the netaddr library."""
        for rule in RULES:
            for width, value in self.candidates[rule]:
                verify_output(rule, width, value)
        return True

    def __repr__(self):
        return 'Explanation(%#018x, receipts=%d)' % (self.legacy_value, len(self.receipts))


class CounterShift(object):
    """
    A new shift signing one fixed rule over a batch of legacy tickets.

    Do not construct directly; use :meth:`LegacyArchive.countersign`, which
    enforces the no-clash and external-anchor constraints. Only compact row
    id arrays are retained; the signed 8-byte values are read back from the
    archive's cached output column for :attr:`rule`, so no per-shift value
    copy is held.
    """

    __slots__ = ('shift_id', 'rule', '_row_ids', '_pending_ids', '_anchor_ids')

    def __init__(self, shift_id, rule, row_ids, pending_ids, anchor_ids):
        self.shift_id = shift_id
        self.rule = rule
        # Compact row ids of every confirmed ticket in this shift.
        self._row_ids = row_ids
        # Row ids whose origin is still pending verification.
        self._pending_ids = pending_ids
        # Row ids whose external reference anchors the legacy bytes.
        self._anchor_ids = anchor_ids

    def value_at(self, archive, row_id):
        """Signed 8-byte value for one archive row, via the output column."""
        return archive._output_column(self.rule)[row_id]

    @property
    def shared_setting(self):
        return self.shift_id, self.rule

    @property
    def signed_count(self):
        return len(self._row_ids)

    def packed(self, archive, receipt_key):
        """The signed packed 8 bytes for one ticket key."""
        row_id = archive._id_for_key(receipt_key)
        return self.value_at(archive, row_id).to_bytes(8, 'big')

    def pending_keys(self, archive):
        return [LegacyReceipt._bind(archive, idx).key for idx in self._pending_ids]

    def external_anchors(self, archive):
        """Ticket key -> externally referenced legacy bytes."""
        return {
            LegacyReceipt._bind(archive, idx).key: archive._legacy[idx].to_bytes(8, 'big')
            for idx in self._anchor_ids
        }

    def verify_with_library(self, archive):
        """
        Recompute every signed output with the real netaddr library and
        compare the packed 8 bytes against this counter-shift's values.
        """
        for row_id in self._row_ids:
            receipt = LegacyReceipt._bind(archive, row_id)
            packed = verify_output(self.rule, receipt.origin_width, receipt.origin_value)
            if packed != self.value_at(archive, row_id).to_bytes(8, 'big'):
                raise EuiLegacyError('library verification failed for %r' % (receipt.key,))
        return True

    def __repr__(self):
        return 'CounterShift(%r, %r, signed=%d, pending=%d)' % (
            self.shift_id,
            self.rule,
            len(self._row_ids),
            len(self._pending_ids),
        )


class LegacyArchiveBuilder(object):
    """
    Streaming builder that writes tickets straight into compact columns.

    Use this for million-row feeds: passing a list of
    :class:`LegacyReceipt` objects to :class:`LegacyArchive` would hold the
    whole object graph in memory, whereas the builder only keeps one row
    alive at a time.
    """

    def __init__(self):
        self._shift_codes = {}
        self._shift_names = {}
        self._shelf_codes = {}
        self._shelf_names = {}
        self._legacy = array('Q')
        self._origin = array('Q')
        # Per-shift ticket index: non-negative and bounded for million-row
        # archives, so an unsigned 32-bit column is sufficient (8 -> 4 bytes).
        self._seq = array('I')
        self._shift = array('I')
        self._shelf = array('i')
        # Occurrence number of one original within a shift fits 16 bits.
        self._occurrence = array('H')
        self._width48 = array('b')
        self._flags = array('B')

    def _code_for(self, codes, names, value):
        code = codes.get(value)
        if code is None:
            code = len(codes)
            codes[value] = code
            names[code] = value
        return code

    def add(self, receipt):
        """Append one :class:`LegacyReceipt`; the object can then be dropped."""
        idx = len(self._legacy)
        self._legacy.append(receipt.legacy_value)
        self._origin.append(receipt.origin_value if receipt.origin_confirmed else _PENDING)
        self._seq.append(receipt.seq)
        shift_code = self._code_for(self._shift_codes, self._shift_names, receipt.shift_id)
        self._shift.append(shift_code)
        if receipt.shelf is None:
            self._shelf.append(_NO_SHELF)
        else:
            self._shelf.append(self._code_for(self._shelf_codes, self._shelf_names, receipt.shelf))
        self._occurrence.append(receipt.occurrence)
        self._width48.append(1 if receipt.origin_width == 48 else 0)
        self._flags.append(_encode_flags(receipt))
        return idx

    def build(self):
        """Finalise indices and return the immutable :class:`LegacyArchive`."""
        archive = LegacyArchive.__new__(LegacyArchive)
        archive._legacy = self._legacy
        archive._origin = self._origin
        archive._seq = self._seq
        archive._shift = self._shift
        archive._shelf = self._shelf
        archive._occurrence = self._occurrence
        archive._width48 = self._width48
        archive._flags = self._flags
        archive._shift_names = self._shift_names
        archive._shift_codes = self._shift_codes
        archive._shelf_names = self._shelf_names
        archive._shelf_codes = self._shelf_codes
        archive._size = len(self._legacy)
        archive._finalise_indices()
        return archive


class LegacyArchive(object):
    """
    Columnar in-memory archive of legacy tickets.

    Input :class:`LegacyReceipt` objects are validated once, then copied
    into compact :mod:`array` columns:

    * 8 bytes legacy value + 8 bytes origin value,
    * 4 bytes each for shift, shelf, occurrence and sequence,
    * 1 flag byte (confirmation, external anchor, reading equality, rule).

    A million rows therefore occupy roughly 40 MiB of column storage plus
    the sorted value/shift/shelf indices, staying inside the 96 MiB
    resident budget. All lookups are logarithmic or hit a direct index.
    For large feeds prefer :class:`LegacyArchiveBuilder` to avoid holding
    the input object graph at all.
    """

    def __init__(self, receipts):
        builder = LegacyArchiveBuilder()
        for receipt in receipts:
            builder.add(receipt)
        built = builder.build()
        self.__dict__.update(built.__dict__)

    def _finalise_indices(self):
        """Build shift, value and shelf indices from the raw columns."""
        size = self._size
        if size == 0:
            self._shift_pos = {}
            self._value_keys = array('Q')
            self._value_ids = array('I')
            self._shelf_index = {}
            self._confirmed_48_count = 0
            self._confirmed_64_count = 0
            self._origin_set_48 = _CompactKeyOnlySet(0)
            self._origin_set_64 = _CompactKeyOnlySet(0)
            self._distinct_48 = 0
            self._distinct_64 = 0
            return

        # Stable radix sort by seq, then partition by shift: within every
        # shift bucket positions stay seq-sorted, and adjacent equal seqs
        # reveal duplicate ticket keys. Only compact arrays are allocated.
        seq_order = _radix_sort_ids(self._seq)
        shift_pos = {}
        buckets = {}
        for idx in seq_order:
            code = self._shift[idx]
            buckets.setdefault(code, array('I')).append(idx)
        del seq_order
        for code, positions in buckets.items():
            previous = None
            for idx in positions:
                seq = self._seq[idx]
                if seq == previous:
                    raise ValueError('duplicate receipt key %r' % ((self._shift_names[code], seq),))
                previous = seq
            shift_pos[code] = positions
        self._shift_pos = shift_pos

        value_order = _radix_sort_ids(self._legacy)
        self._value_keys = array('Q', (self._legacy[idx] for idx in value_order))
        self._value_ids = value_order

        shelf_index = {}
        for idx in range(size):
            code = self._shelf[idx]
            if code != _NO_SHELF:
                shelf_index.setdefault(code, array('I')).append(idx)
        self._shelf_index = shelf_index

        confirmed_48 = 0
        confirmed_64 = 0
        for idx in range(size):
            if self._flags[idx] & _F_CONFIRMED:
                if self._width48[idx]:
                    confirmed_48 += 1
                else:
                    confirmed_64 += 1
        # Compact sets sized to the actual confirmed counts keep distinct
        # origin counting off the Python object heap and bound the peak.
        distinct_48_set = _CompactKeyOnlySet(confirmed_48)
        distinct_64_set = _CompactKeyOnlySet(confirmed_64)
        for idx in range(size):
            if self._flags[idx] & _F_CONFIRMED:
                if self._width48[idx]:
                    distinct_48_set.add(self._origin[idx])
                else:
                    distinct_64_set.add(self._origin[idx])
        self._confirmed_48_count = confirmed_48
        self._confirmed_64_count = confirmed_64
        # Retain the compact distinct-origin sets so later confirmations are
        # O(1) and the distinct key count stays exact. Within one width the
        # conversion is injective, so distinct origins equal distinct output
        # keys (before any cross-width overlap).
        self._origin_set_48 = distinct_48_set
        self._origin_set_64 = distinct_64_set
        self._distinct_48 = distinct_48_set.distinct
        self._distinct_64 = distinct_64_set.distinct

    # -- basic access -----------------------------------------------------

    def __len__(self):
        return self._size

    def __iter__(self):
        for idx in range(self._size):
            yield LegacyReceipt._bind(self, idx)

    @property
    def shift_ids(self):
        return tuple(self._shift_names[code] for code in sorted(self._shift_names))

    def _shift_code(self, shift_id):
        try:
            return self._shift_codes[shift_id]
        except KeyError:
            raise KeyError(shift_id)

    def _id_for_key(self, key):
        shift_id, wanted_seq = key
        try:
            code = self._shift_code(shift_id)
            positions = self._shift_pos[code]
        except KeyError:
            raise KeyError(key)
        lo, hi = 0, len(positions)
        while lo < hi:
            mid = (lo + hi) // 2
            if self._seq[positions[mid]] < wanted_seq:
                lo = mid + 1
            else:
                hi = mid
        if lo == len(positions) or self._seq[positions[lo]] != wanted_seq:
            raise KeyError(key)
        return positions[lo]

    def receipt(self, key):
        """Return the live view for a ``(shift_id, seq)`` ticket key."""
        return LegacyReceipt._bind(self, self._id_for_key(key))

    def shift_receipts(self, shift_id):
        try:
            positions = self._shift_pos[self._shift_code(shift_id)]
        except KeyError:
            return []
        return [LegacyReceipt._bind(self, idx) for idx in positions]

    def _find_value_range(self, legacy_value):
        keys = self._value_keys
        start = bisect_left(keys, legacy_value)
        end = start
        while end < len(keys) and keys[end] == legacy_value:
            end += 1
        return start, end

    def receipts_for_value(self, legacy_value):
        """All receipts (any shift) carrying this legacy 8-byte value."""
        start, end = self._find_value_range(legacy_value)
        return [LegacyReceipt._bind(self, self._value_ids[idx]) for idx in range(start, end)]

    def shelf_query(self, shelves):
        """
        Return receipts authorised on any of the named shelves.

        Uses the shelf index directly: no full-archive scan.
        """
        if isinstance(shelves, str) or not hasattr(shelves, '__iter__'):
            shelves = (shelves,)
        wanted = set()
        for shelf in shelves:
            code = self._shelf_codes.get(shelf)
            if code is not None:
                wanted.add(code)
        result = []
        for code in wanted:
            result.extend(LegacyReceipt._bind(self, idx) for idx in self._shelf_index.get(code, ()))
        return result

    # -- explanation ------------------------------------------------------

    def explain(self, legacy_value):
        """Return a re-openable :class:`Explanation` for a legacy value."""
        return Explanation(legacy_value, self.receipts_for_value(legacy_value))

    def same_value_groups(self):
        """Receipt groups that share one legacy 8-byte value."""
        groups = []
        keys = self._value_keys
        idx = 0
        while idx < len(keys):
            end = idx + 1
            while end < len(keys) and keys[end] == keys[idx]:
                end += 1
            if end - idx > 1:
                groups.append(
                    [LegacyReceipt._bind(self, self._value_ids[pos]) for pos in range(idx, end)]
                )
            idx = end
        return groups

    def reading_consistency(self):
        """
        Check tickets recording two distinct physical readings.

        A ticket whose two readings differed cannot share a confirmed origin
        with another receipt carrying the same legacy value. Returns the
        offending receipt pairs; an empty list means everything is
        consistent.
        """
        problems = []
        for group in self.same_value_groups():
            confirmed = [receipt for receipt in group if receipt.origin_confirmed]
            for pos, left in enumerate(confirmed):
                for right in confirmed[pos + 1 :]:
                    if left.origin_id == right.origin_id:
                        if left.same_content is False or right.same_content is False:
                            problems.append((left, right))
        return problems

    def verify_all(self):
        """
        Recompute every confirmed output with netaddr. Returns the number of
        verified (receipt, rule) pairs.
        """
        checked = 0
        for idx in range(self._size):
            if not (self._flags[idx] & _F_CONFIRMED):
                continue
            width = 48 if self._width48[idx] else 64
            for rule in RULES:
                verify_output(rule, width, self._origin[idx])
                checked += 1
        return checked

    def confirm_origin(self, receipt_key, origin_width, origin_value, occurrence=1):
        """
        Re-sign a pending receipt with a now-verified original identity.

        :raises EuiLegacyError: if no convention can reproduce the legacy
            8 bytes from the named origin, or if the receipt pins a rule
            whose output does not match the legacy value.
        """
        _check_width(origin_width, origin_value)
        idx = self._id_for_key(receipt_key)
        if self._flags[idx] & _F_CONFIRMED:
            raise EuiLegacyError('receipt %r already has a confirmed origin' % (receipt_key,))
        outputs = {rule: convert(rule, origin_width, origin_value) for rule in RULES}
        legacy_value = self._legacy[idx]
        if legacy_value not in outputs.values():
            raise EuiLegacyError(
                'origin (%d, %#x) never reproduces legacy value %#018x'
                % (origin_width, origin_value, legacy_value)
            )
        rule = _RULE_BY_CODE[self._flags[idx] >> _RULE_SHIFT]
        if rule is not None and outputs[rule] != legacy_value:
            raise EuiLegacyError(
                'pinned rule %r on %r does not reproduce the legacy value' % (rule, receipt_key)
            )
        self._origin[idx] = origin_value
        self._width48[idx] = 1 if origin_width == 48 else 0
        self._occurrence[idx] = occurrence
        self._flags[idx] |= _F_CONFIRMED
        is_48 = origin_width == 48
        if is_48:
            self._confirmed_48_count += 1
            origin_map = self._origin_set_48
        else:
            self._confirmed_64_count += 1
            origin_map = self._origin_set_64
        # O(1) first-occurrence check via the retained compact origin set.
        if origin_value not in origin_map:
            origin_map.add(origin_value)
            if is_48:
                self._distinct_48 += 1
            else:
                self._distinct_64 += 1
        # Keep any cached output columns consistent for this one row instead
        # of rebuilding the whole million-row columns.
        cache = self.__dict__.get('_output_cache')
        if cache:
            for rule in RULES:
                column = cache.get(rule)
                if column is not None:
                    column[idx] = outputs[rule]

    # -- per-shift feasibility -------------------------------------------

    def _shift_constraints(self, shift_id):
        """Return (pinned rule or None, pin conflict, infeasible rule set)."""
        positions = self._shift_pos[self._shift_code(shift_id)]
        pinned = None
        pin_conflict = False
        infeasible = set()
        seen_outputs = {}
        for idx in positions:
            rule_code = self._flags[idx] >> _RULE_SHIFT
            if rule_code:
                ticket_rule = _RULE_BY_CODE[rule_code]
                if pinned is not None and pinned != ticket_rule:
                    pin_conflict = True
                pinned = pinned or ticket_rule
            if self._flags[idx] & _F_CONFIRMED:
                width = 48 if self._width48[idx] else 64
                value = self._origin[idx]
                for rule in RULES:
                    new_value = convert(rule, width, value)
                    owner = seen_outputs.setdefault((rule, new_value), (width, value))
                    if owner != (width, value):
                        infeasible.add(rule)
                if self._flags[idx] & _F_EXTERNAL:
                    for rule in RULES:
                        if convert(rule, width, value) != self._legacy[idx]:
                            infeasible.add(rule)
        return pinned, pin_conflict, infeasible

    def feasible_rules(self, shift_id):
        """
        Rules this shift could sign on its own evidence.

        A rule is infeasible if it breaks an external anchor, forces two
        distinct confirmed originals onto one key, or contradicts a rule the
        tickets pin down. Tickets pinning both rules leave the shift with no
        signable rule at all.
        """
        pinned, pin_conflict, infeasible = self._shift_constraints(shift_id)
        if pin_conflict:
            return set()
        feasible = set(RULES) - infeasible
        if pinned is not None:
            feasible &= {pinned}
        return feasible

    # -- global reconciliation -------------------------------------------

    def reconcile(self):
        """
        Evaluate every rule combination across shifts.

        :return: :class:`ReconcileReport` describing feasible rules per
            shift, whether one shared rule exists, the first blocking
            counterexample when no combination is signable, and the split of
            confirmed versus pending originals.
        """
        per_shift = {shift_id: self.feasible_rules(shift_id) for shift_id in self.shift_ids}
        shared = set(RULES)
        for rules in per_shift.values():
            shared &= rules
        counterexample = self._first_counterexample(per_shift)
        confirmed_ids = array('I')
        pending_ids = array('I')
        for idx in range(self._size):
            if self._flags[idx] & _F_CONFIRMED:
                confirmed_ids.append(idx)
            else:
                pending_ids.append(idx)
        return ReconcileReport(self, per_shift, shared, counterexample, confirmed_ids, pending_ids)

    def _first_counterexample(self, per_shift):
        confirmed_ids = array(
            'I', (idx for idx in range(self._size) if self._flags[idx] & _F_CONFIRMED)
        )
        for rule in RULES:
            if any(rule not in rules for rules in per_shift.values()):
                continue
            clash, _distinct = self._clash_scan(rule, confirmed_ids)
            if clash is not None:
                left_row, right_row, new_value = clash
                return {
                    'kind': 'cross_shift_key_clash',
                    'rule': rule,
                    'left': LegacyReceipt._bind(self, left_row),
                    'right': LegacyReceipt._bind(self, right_row),
                    'new_value': new_value,
                }
        pinned = {}
        for idx in range(self._size):
            code = self._flags[idx] >> _RULE_SHIFT
            if code:
                pinned.setdefault(self._shift_names[self._shift[idx]], _RULE_BY_CODE[code])
        rules_seen = set(pinned.values())
        if len(rules_seen) > 1:
            first = next(iter(rules_seen))
            return {
                'kind': 'pinned_rule_conflict',
                'left_rule': first,
                'right_rule': next(iter(rules_seen - {first})),
                'shifts': pinned,
            }
        return None

    # -- counter-signing --------------------------------------------------

    def _origin_id(self, row_id):
        return (48 if self._width48[row_id] else 64, self._origin[row_id])

    def _output_column(self, rule):
        """
        Lazily built, cached column of 8-byte outputs for one convention.

        Only confirmed rows carry meaningful values; pending rows hold 0.
        The column is a compact ``'Q'`` array (8 bytes/row) so signing,
        clash checks and post-correction re-runs read outputs directly
        instead of recomputing every conversion.
        """
        cache = self.__dict__.setdefault('_output_cache', {})
        column = cache.get(rule)
        if column is not None:
            return column
        column = array('Q', bytes(8 * self._size))
        width48 = self._width48
        origin = self._origin
        flags = self._flags
        modified = rule == MODIFIED
        ubit = UBIT_MASK
        fffe = 0xFFFE000000
        confirmed = _F_CONFIRMED
        for row_id in range(self._size):
            if flags[row_id] & confirmed:
                value = origin[row_id]
                if width48[row_id]:
                    value = ((value >> 24) << 40) | fffe | (value & 0xFFFFFF)
                if modified:
                    value ^= ubit
                column[row_id] = value
        cache[rule] = column
        return column

    def _clash_scan_values(self, row_ids, new_values):
        """
        Distinct-origin clash scan over explicit output values.

        Works for a single convention or mixed ones because the outputs are
        already materialised. Backed by a compact open-addressing hash table
        of raw :mod:`array` slots (no per-key Python int objects), so the
        transient footprint stays close to 16 bytes per row even at full
        load. Returns ``(clash_or_None, distinct_output_count)`` where a
        clash is ``(left_row, right_row, new_value)``.
        """
        size = len(new_values)
        if size == 0:
            return None, 0
        table = _CompactKeyMap(size)
        width48 = self._width48
        origin = self._origin
        for pos in range(size):
            row_id = row_ids[pos]
            value = new_values[pos]
            existing = table.insert(value, row_id)
            if existing is not None:
                existing_origin = (48 if width48[existing] else 64, origin[existing])
                current_origin = (48 if width48[row_id] else 64, origin[row_id])
                if existing_origin != current_origin:
                    return (existing, row_id, value), table.distinct
        return None, table.distinct

    def _clash_scan(self, rule, row_ids):
        """
        Structural distinct-origin clash scan in O(n).

        Under one convention both widths are injective, so a distinct-origin
        clash can only happen across widths: a native 64-bit original whose
        output equals some 48-derived EUI-64. A single-width subset is
        therefore clash-free in O(n) with no hash table; mixed-width subsets
        (the rare case) probe only the minority width's outputs. Returns
        ``(clash_or_None, distinct_count)`` with a clash as
        ``(left_row, right_row, new_value)``.
        """
        # Global single-width archives (the common case) need no per-row
        # work at all for the *clash* check: every subset inherits the
        # injective, clash-free property of that one width. Distinct-key
        # counting is left to the caller because duplicate occurrences may
        # legitimately share one output value.
        if self._confirmed_64_count == 0 or self._confirmed_48_count == 0:
            return None, None

        count_48 = 0
        count_64 = 0
        width48 = self._width48
        for row_id in row_ids:
            if width48[row_id]:
                count_48 += 1
            else:
                count_64 += 1
        if not count_48 or not count_64:
            return None, None

        rows_48 = array('I')
        rows_64 = array('I')
        for row_id in row_ids:
            (rows_48 if width48[row_id] else rows_64).append(row_id)

        # Probe the minority width to keep the transient table small.
        if count_48 <= count_64:
            minor, major, minor_is_48 = rows_48, rows_64, True
        else:
            minor, major, minor_is_48 = rows_64, rows_48, False
        outputs = self._output_column(rule)
        minor_outputs = self._output_set(rule, minor, outputs)
        for row_id in major:
            value = outputs[row_id]
            if value in minor_outputs:
                other = self._row_for_output(minor, value, outputs)
                left, right = (other, row_id) if minor_is_48 else (row_id, other)
                return (left, right, value), None
        return None, None

    def _output_set(self, rule, row_ids, outputs):
        """Output values for rows; a compact set for large minorities."""
        if len(row_ids) > 200_000:
            values = array('Q', (outputs[row_id] for row_id in row_ids))
            return _CompactValueSet(values)
        return {outputs[row_id] for row_id in row_ids}

    def _distinct_output_count(self, rule, row_ids):
        """
        Number of distinct 8-byte output values over ``row_ids``.

        Duplicate occurrences of one original collapse to one key. When
        ``row_ids`` covers every confirmed row the count is read from
        build-time cached per-width distinct-origin counts; otherwise it is
        computed over just the named subset with a compact hash structure.
        """
        confirmed_count = self._confirmed_48_count + self._confirmed_64_count
        if len(row_ids) == confirmed_count:
            # Clash checks already proved no cross-width output overlap, so
            # the distinct key count is the sum of distinct origins.
            return self._distinct_48 + self._distinct_64
        outputs = self._output_column(rule)
        table = _CompactKeyMap(len(row_ids))
        for row_id in row_ids:
            table.insert(outputs[row_id], row_id)
        return table.distinct

    def _row_for_output(self, row_ids, value, outputs):
        for row_id in row_ids:
            if outputs[row_id] == value:
                return row_id
        return row_ids[0]

    def countersign(self, shift_id, rule, receipt_keys=None):
        """
        Sign a new shift with one fixed rule over the named legacy tickets.

        :param receipt_keys: tickets explicitly handed to this shift by the
            work order; defaults to every ticket of the legacy shift.
        :raises KeyClashError: if distinct confirmed originals collide.
        :raises EuiLegacyError: if an external anchor cannot be preserved.
        """
        if rule not in RULES:
            raise ValueError('unknown rule %r' % (rule,))
        if receipt_keys is None:
            positions = self._shift_pos[self._shift_code(shift_id)]
            target_ids = array('I', positions)
        else:
            target_ids = array('I', (self._id_for_key(key) for key in receipt_keys))
        flags = self._flags
        legacy = self._legacy
        outputs = self._output_column(rule)
        row_ids = array('I')
        pending_ids = array('I')
        anchor_ids = array('I')
        # One partition pass: split confirmed/pending rows and check anchors.
        for row_id in target_ids:
            if not (flags[row_id] & _F_CONFIRMED):
                pending_ids.append(row_id)
                continue
            if (flags[row_id] & _F_EXTERNAL) and outputs[row_id] != legacy[row_id]:
                receipt = LegacyReceipt._bind(self, row_id)
                raise EuiLegacyError(
                    'external anchor on %r cannot be preserved under %r' % (receipt.key, rule)
                )
            row_ids.append(row_id)
            if flags[row_id] & _F_EXTERNAL:
                anchor_ids.append(row_id)
        clash, _distinct = self._clash_scan(rule, row_ids)
        if clash is not None:
            left_row, right_row, new_value = clash
            left = LegacyReceipt._bind(self, left_row)
            right = LegacyReceipt._bind(self, right_row)
            raise KeyClashError(
                'new key %#018x joins distinct originals %r and %r'
                % (new_value, left.key, right.key),
                left,
                right,
                new_value,
            )
        return CounterShift(shift_id, rule, row_ids, pending_ids, anchor_ids)

    def accept(self, counter_shifts):
        """
        Accept a set of :class:`CounterShift` objects as the new-shift plan.

        Anchor preservation and per-shift key distinctness were already
        enforced by :meth:`countersign`; here the signed arrays are joined
        with C-level array concatenation, coverage is checked once, and a
        single global distinct-origin clash scan runs across every shift.
        Returns a report with confirmed/pending counts and the shared rule
        setting when one exists.
        """
        if not counter_shifts:
            raise EuiLegacyError('no counter shifts to accept')
        # Join the compact row id arrays with C-level extend; signed values
        # stay in the archive's output columns and are read on demand.
        all_row_ids = array('I')
        for counter in counter_shifts:
            all_row_ids.extend(counter._row_ids)

        # One tight pass for duplicate coverage (work orders may overlap).
        covered = bytearray(self._size)
        for row_id in all_row_ids:
            if covered[row_id]:
                raise EuiLegacyError(
                    'receipt %r signed twice' % (LegacyReceipt._bind(self, row_id).key,)
                )
            covered[row_id] = 1

        missing = array('I')
        for row_id in range(self._size):
            if (self._flags[row_id] & _F_CONFIRMED) and not covered[row_id]:
                missing.append(row_id)
        if len(missing):
            raise EuiLegacyError(
                'work order incomplete, first missing %r'
                % (LegacyReceipt._bind(self, missing[0]).key,)
            )

        rules = {counter.rule for counter in counter_shifts}
        if len(rules) == 1:
            rule = next(iter(rules))
            clash, _ = self._clash_scan(rule, all_row_ids)
            if clash is None:
                # No distinct-origin clash; count keys exactly so repeated
                # occurrences of one original collapse to a single key.
                distinct = self._distinct_output_count(rule, all_row_ids)
        else:
            # Mixed conventions: materialise each shift's values once.
            all_values = array('Q')
            for counter in counter_shifts:
                column = self._output_column(counter.rule)
                all_values.extend(column[row_id] for row_id in counter._row_ids)
            clash, distinct = self._clash_scan_values(all_row_ids, all_values)
        if clash is not None:
            left_row, right_row, new_value = clash
            left = LegacyReceipt._bind(self, left_row)
            right = LegacyReceipt._bind(self, right_row)
            raise KeyClashError(
                'acceptance clash on %#018x: %r vs %r' % (new_value, left.key, right.key),
                left,
                right,
                new_value,
            )

        pending_ids = array(
            'I', (idx for idx in range(self._size) if not (self._flags[idx] & _F_CONFIRMED))
        )
        return AcceptanceReport(
            counter_shifts=counter_shifts,
            archive=self,
            signed_ids=all_row_ids,
            pending_ids=pending_ids,
            shared_rule=next(iter(rules)) if len(rules) == 1 else None,
            key_count=distinct,
        )

    # -- housekeeping -----------------------------------------------------

    def resident_bytes(self):
        """Extra resident memory used by the columns and all indices."""
        import sys

        total = 0
        for column in (
            self._legacy,
            self._origin,
            self._seq,
            self._shift,
            self._shelf,
            self._occurrence,
            self._width48,
            self._flags,
            self._value_keys,
            self._value_ids,
        ):
            total += sys.getsizeof(column)
        for column in self.__dict__.get('_output_cache', {}).values():
            total += sys.getsizeof(column)
        for origin_map in (self._origin_set_48, self._origin_set_64):
            total += origin_map.resident_bytes()
        for container in (self._shift_pos, self._shelf_index):
            total += sys.getsizeof(container)
            for value in container.values():
                total += sys.getsizeof(value)
        return total


class ReconcileReport(object):
    """Outcome of :meth:`LegacyArchive.reconcile`."""

    __slots__ = (
        '_archive',
        'per_shift_rules',
        'shared_rules',
        'counterexample',
        '_confirmed_ids',
        '_pending_ids',
    )

    def __init__(
        self, archive, per_shift_rules, shared_rules, counterexample, confirmed_ids, pending_ids
    ):
        self._archive = archive
        self.per_shift_rules = dict(per_shift_rules)
        self.shared_rules = frozenset(shared_rules)
        self.counterexample = counterexample
        self._confirmed_ids = confirmed_ids
        self._pending_ids = pending_ids

    @property
    def confirmed_count(self):
        return len(self._confirmed_ids)

    @property
    def pending_count(self):
        return len(self._pending_ids)

    def confirmed_receipts(self):
        """Live views of receipts whose original identity is confirmed."""
        return [LegacyReceipt._bind(self._archive, idx) for idx in self._confirmed_ids]

    def pending_receipts(self):
        """Live views of receipts still awaiting origin verification."""
        return [LegacyReceipt._bind(self._archive, idx) for idx in self._pending_ids]

    @property
    def feasible(self):
        return bool(self.shared_rules) and self.counterexample is None

    @property
    def shared_rule(self):
        return next(iter(self.shared_rules)) if len(self.shared_rules) == 1 else None

    def __repr__(self):
        return 'ReconcileReport(feasible=%r, shared=%r, per_shift=%r)' % (
            self.feasible,
            set(self.shared_rules),
            {k: sorted(v) for k, v in self.per_shift_rules.items()},
        )


class AcceptanceReport(object):
    """Outcome of :meth:`LegacyArchive.accept`."""

    __slots__ = (
        'counter_shifts',
        '_archive',
        '_signed_ids',
        '_pending_ids',
        'shared_rule',
        'key_count',
    )

    def __init__(self, counter_shifts, archive, signed_ids, pending_ids, shared_rule, key_count):
        self.counter_shifts = tuple(counter_shifts)
        self._archive = archive
        self._signed_ids = signed_ids
        self._pending_ids = pending_ids
        self.shared_rule = shared_rule
        self.key_count = key_count

    @property
    def confirmed_count(self):
        return len(self._signed_ids)

    @property
    def pending_count(self):
        return len(self._pending_ids)

    def pending_receipts(self):
        return [LegacyReceipt._bind(self._archive, idx) for idx in self._pending_ids]

    def __repr__(self):
        return 'AcceptanceReport(shared_rule=%r, keys=%d, pending=%d)' % (
            self.shared_rule,
            self.key_count,
            len(self._pending_ids),
        )
