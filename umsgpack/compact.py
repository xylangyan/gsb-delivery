"""
Seal-constrained float width planning and compact MessagePack rewriting.

This module shrinks MessagePack data by rewriting double-precision floats
(``\\xcb`` + 8 bytes) as single-precision floats (``\\xca`` + 4 bytes) when it
is safe to do so. A float is only narrowed when:

* its single-precision rounding stays finite, and
* every named group ("seal") that contains it still totals the exact value
  computed from the original finite floats.

Individual floats may be sealed as well (including signed zeros), which keeps
them at their original width. Floats whose single-precision rounding is no
longer finite (overflow, or a non-finite input) can never be narrowed, so a
message whose single-precision output would stop being finite is never
produced.

Only the precision of floating-point values changes: record ranges, ordering,
and every other field (integers, strings, maps, ...) are re-emitted byte for
byte. Group totals are evaluated on the true values of the original finite
floats with :func:`math.fsum`, so they are independent of floating-point
accumulation order.

Planning keeps only one candidate assignment in memory at a time, so the
temporary working set stays proportional to the number of floats in the
message and does not grow with the number of candidate assignments explored.
The output remains standard MessagePack and is read back with the ordinary
:func:`umsgpack.unpackb` function.
"""

import io
import math
import struct
from collections import namedtuple

from umsgpack import packb

__all__ = [
    "CompactPlan",
    "IncompatiblePackException",
    "UnsatisfiableSealException",
    "plan_compaction",
    "rewrite_compact",
    "compact",
    "compactb",
]


# Packed width of each float format, including the one-byte format code.
_FLOAT_WIDTHS = {b"\xca": 5, b"\xcb": 9}

_FLOAT_CODES = (b"\xca", b"\xcb")

_FloatRecord = namedtuple("_FloatRecord", ["offset", "width", "value"])


class IncompatiblePackException(Exception):
    """Raised when packed data cannot be scanned, planned, or rewritten."""


class UnsatisfiableSealException(Exception):
    """Raised when no float width assignment satisfies every seal."""


class CompactPlan(object):
    """
    A reusable single/double width assignment for a MessagePack message.

    A plan records the position of every float in a message and the narrowest
    safe width for each one. Build plans with :func:`plan_compaction` and apply
    them with :func:`compact` or :func:`rewrite_compact`. Plans are immutable
    and may be reused across messages that share the same layout; the
    per-message state of a large batch stays one entry per float regardless of
    how many candidate assignments were considered while planning.
    """

    def __init__(self, float_records, single_mask, original_size):
        self._float_records = tuple(float_records)
        self._single_mask = tuple(bool(flag) for flag in single_mask)
        self._original_size = original_size
        self._compact_size = original_size - 4 * sum(self._single_mask)

    @property
    def float_count(self):
        """Number of floating-point values in the message."""
        return len(self._float_records)

    @property
    def single_count(self):
        """Number of floats written at single precision by the plan."""
        return sum(self._single_mask)

    @property
    def original_size(self):
        """Size in bytes of the original message."""
        return self._original_size

    @property
    def compact_size(self):
        """Size in bytes of the message produced by :meth:`rewrite`."""
        return self._compact_size

    @property
    def saved_bytes(self):
        """Bytes removed by applying the plan."""
        return self._original_size - self._compact_size

    def is_single(self, index):
        """Return whether the float at ``index`` is narrowed to single width."""
        return self._single_mask[index]

    def width(self, index):
        """Return the packed width (format code included) of float ``index``."""
        if self._single_mask[index]:
            return 5
        return self._float_records[index].width

    def float_values(self):
        """Return the true original float values, in message order."""
        return [record.value for record in self._float_records]

    def group_total(self, indices):
        """
        Return the exact total of the group named by float ``indices``.

        The total is computed from the true values of the original finite
        floats with :func:`math.fsum`.
        """
        return math.fsum(self._float_records[i].value for i in indices)

    def rewrite(self, data):
        """Apply this plan to ``data``; equivalent to :func:`rewrite_compact`."""
        return rewrite_compact(data, self)

    def __len__(self):
        return len(self._float_records)

    def __repr__(self):
        return ("CompactPlan(float_count={:d}, single_count={:d}, "
                "saved_bytes={:d})").format(
                    self.float_count, self.single_count, self.saved_bytes)


def _read(fp, length):
    """Read exactly ``length`` bytes, turning truncation into a pack error."""
    if length == 0:
        return b""
    data = fp.read(length)
    if len(data) < length:
        raise IncompatiblePackException(
            "truncated packed object while scanning for floats")
    return data


def _to_single(value):
    """Round a float to its single-precision value, or ``None`` if non-finite."""
    if not math.isfinite(value):
        return None
    try:
        packed = struct.pack(">f", value)
    except (OverflowError, ValueError):
        return None
    rounded = struct.unpack(">f", packed)[0]
    if not math.isfinite(rounded):
        return None
    return rounded


def _scan(fp, records):
    """Recursively walk one MessagePack object, recording every float span."""
    code = _read(fp, 1)
    ordinal = ord(code)

    if code in _FLOAT_CODES:
        width = _FLOAT_WIDTHS[code]
        payload = _read(fp, width - 1)
        value = struct.unpack(">f" if code == b"\xca" else ">d", payload)[0]
        records.append(_FloatRecord(fp.tell() - width, width, value))
    elif code == b"\xc1":
        raise IncompatiblePackException(
            "reserved code 0xc1 cannot be compacted")
    elif code in (b"\xc0", b"\xc2", b"\xc3"):
        pass
    elif (ordinal & 0x80) == 0x00 or (ordinal & 0xe0) == 0xe0:
        pass  # Positive or negative fixint
    elif code in (b"\xcc", b"\xd0"):
        _read(fp, 1)
    elif code in (b"\xcd", b"\xd1"):
        _read(fp, 2)
    elif code in (b"\xce", b"\xd2"):
        _read(fp, 4)
    elif code in (b"\xcf", b"\xd3"):
        _read(fp, 8)
    elif (ordinal & 0xe0) == 0xa0:
        _read(fp, ordinal & 0x1f)  # Fixstr
    elif code == b"\xd9":
        _read(fp, struct.unpack("B", _read(fp, 1))[0])
    elif code == b"\xda":
        _read(fp, struct.unpack(">H", _read(fp, 2))[0])
    elif code == b"\xdb":
        _read(fp, struct.unpack(">I", _read(fp, 4))[0])
    elif code == b"\xc4":
        _read(fp, struct.unpack("B", _read(fp, 1))[0])
    elif code == b"\xc5":
        _read(fp, struct.unpack(">H", _read(fp, 2))[0])
    elif code == b"\xc6":
        _read(fp, struct.unpack(">I", _read(fp, 4))[0])
    elif code == b"\xd4":
        _read(fp, 2)   # Fixext 1: 1-byte type + 1-byte data
    elif code == b"\xd5":
        _read(fp, 3)
    elif code == b"\xd6":
        _read(fp, 5)
    elif code == b"\xd7":
        _read(fp, 9)
    elif code == b"\xd8":
        _read(fp, 17)
    elif code == b"\xc7":
        length = struct.unpack("B", _read(fp, 1))[0]
        _read(fp, 1 + length)
    elif code == b"\xc8":
        length = struct.unpack(">H", _read(fp, 2))[0]
        _read(fp, 1 + length)
    elif code == b"\xc9":
        length = struct.unpack(">I", _read(fp, 4))[0]
        _read(fp, 1 + length)
    elif (ordinal & 0xf0) == 0x90:  # Fixarray
        for _ in range(ordinal & 0x0f):
            _scan(fp, records)
    elif code == b"\xdc":
        length = struct.unpack(">H", _read(fp, 2))[0]
        for _ in range(length):
            _scan(fp, records)
    elif code == b"\xdd":
        length = struct.unpack(">I", _read(fp, 4))[0]
        for _ in range(length):
            _scan(fp, records)
    elif (ordinal & 0xf0) == 0x80:  # Fixmap
        for _ in range(ordinal & 0x0f):
            _scan(fp, records)
            _scan(fp, records)
    elif code == b"\xde":
        length = struct.unpack(">H", _read(fp, 2))[0]
        for _ in range(length):
            _scan(fp, records)
            _scan(fp, records)
    elif code == b"\xdf":
        length = struct.unpack(">I", _read(fp, 4))[0]
        for _ in range(length):
            _scan(fp, records)
            _scan(fp, records)
    else:
        raise IncompatiblePackException(
            "unrecognized messagepack code 0x{:02x}".format(ordinal))


def _scan_floats(data):
    """Scan one packed object and return its float records in message order."""
    fp = io.BytesIO(data)
    records = []
    _scan(fp, records)
    if fp.tell() != len(data):
        raise IncompatiblePackException(
            "trailing bytes after packed object; compaction expects one object")
    return records


def _normalize_index_groups(groups, count):
    """Validate seal groups and return them as tuples of unique float indices."""
    normalized = []
    for group in groups:
        if isinstance(group, int):
            raise TypeError("seal groups must be iterables of float indices")
        indices = []
        for index in group:
            if isinstance(index, bool) or not isinstance(index, int):
                raise TypeError("float indices must be integers")
            if not 0 <= index < count:
                raise ValueError(
                    "float index {:d} is out of range (0 to {:d})".format(
                        index, count - 1))
            if index not in indices:
                indices.append(index)
        normalized.append(tuple(indices))
    return normalized


def _normalize_locked(locked, count):
    """Validate individually sealed float indices."""
    if isinstance(locked, int):
        locked = (locked,)
    normalized = []
    for index in locked:
        if isinstance(index, bool) or not isinstance(index, int):
            raise TypeError("locked float indices must be integers")
        if not 0 <= index < count:
            raise ValueError(
                "float index {:d} is out of range (0 to {:d})".format(
                    index, count - 1))
        if index not in normalized:
            normalized.append(index)
    return frozenset(normalized)


def plan_compaction(data, groups=(), locked=()):
    """
    Plan the narrowest safe float widths for a packed MessagePack message.

    Args:
        data (bytes): serialized MessagePack object
        groups (iterable): seals, each an iterable of float indices whose
            exact :func:`math.fsum` total must survive compaction; groups may
            overlap and name the same float more than once
        locked (iterable): float indices sealed individually, including signed
            zeros; locked floats keep their original width

    Returns:
        CompactPlan: the shortest feasible width assignment. When several
        assignments save the same number of bytes, the earliest floats keep
        their original (double) width.

    Raises:
        IncompatiblePackException: ``data`` is not one self-contained packed
            object
        UnsatisfiableSealException: no width assignment satisfies every seal
        TypeError/ValueError: an index or the input type is invalid
    """
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError("packed data must be type 'bytes' or 'bytearray'")
    data = bytes(data)

    records = _scan_floats(data)
    count = len(records)

    groups = _normalize_index_groups(groups, count)
    locked = _normalize_locked(locked, count)

    values = [record.value for record in records]
    single_values = [_to_single(value) for value in values]
    narrowable = [
        record.width == 9
        and index not in locked
        and single_values[index] is not None
        for index, record in enumerate(records)
    ]

    # Exact totals of every named group, computed from the true original
    # values of the finite floats.
    group_totals = [math.fsum(values[i] for i in group) for group in groups]
    if any(not math.isfinite(total) for total in group_totals):
        raise UnsatisfiableSealException(
            "a seal contains a non-finite float; its total cannot be audited")

    # A seal is fully decided once its highest-indexed member has been chosen;
    # check it immediately so a violation prunes the search as early as
    # possible.
    due = [[] for _ in range(count)]
    for group_index, group in enumerate(groups):
        if group:
            due[max(group)].append(group_index)

    remaining_narrowable = [0] * (count + 1)
    for index in range(count - 1, -1, -1):
        remaining_narrowable[index] = (
            remaining_narrowable[index + 1] + (1 if narrowable[index] else 0))

    def satisfied(mask, group_index):
        group = groups[group_index]
        total = math.fsum(
            single_values[index] if mask[index] else values[index]
            for index in group)
        return total == group_totals[group_index]

    # Phase 1: find the maximum number of floats that can be narrowed while
    # satisfying every seal. Single precision is tried first, so a high score
    # is reached early and prunes most of the remaining tree. Only one mask is
    # ever held, so working memory stays one entry per float.
    max_singles = -1
    phase1_mask = [False] * count

    def search_max(index, score):
        nonlocal max_singles

        for group_index in due[index - 1] if index > 0 else ():
            if not satisfied(phase1_mask, group_index):
                return

        if index == count:
            if score > max_singles:
                max_singles = score
            return

        # Even narrowing every remaining float cannot beat the best score.
        if score + remaining_narrowable[index] <= max_singles:
            return

        if narrowable[index]:
            phase1_mask[index] = True
            search_max(index + 1, score + 1)
            phase1_mask[index] = False
        search_max(index + 1, score)

    search_max(0, 0)

    if max_singles < 0:
        raise UnsatisfiableSealException(
            "seal totals cannot be matched by any float width assignment")

    # Phase 2: among the feasible assignments narrowing exactly max_singles
    # floats, keep the earliest floats at their original (double) width.
    # Double precision is tried first, so the first complete assignment is the
    # lexicographically smallest mask: False (original width) wins at the
    # earliest differing index.
    best_mask = [False] * count

    def search_lex(index, chosen):
        for group_index in due[index - 1] if index > 0 else ():
            if not satisfied(best_mask, group_index):
                return False

        if index == count:
            return chosen == max_singles
        if chosen > max_singles:
            return False
        # Not enough remaining narrowable floats left to reach the budget.
        if chosen + remaining_narrowable[index] < max_singles:
            return False

        # Prefer keeping this float at its original width, when the exact
        # budget can still be met.
        if search_lex(index + 1, chosen):
            return True
        if narrowable[index]:
            best_mask[index] = True
            if search_lex(index + 1, chosen + 1):
                return True
            best_mask[index] = False
        return False

    if not search_lex(0, 0):
        raise UnsatisfiableSealException(
            "seal totals cannot be matched by any float width assignment")

    return CompactPlan(records, best_mask, len(data))


def rewrite_compact(data, plan):
    """
    Apply a :class:`CompactPlan` to a packed message and return the compact bytes.

    Narrowed doubles are rewritten as single-precision floats; every other byte
    of the message, including non-narrowable and non-finite floats, is copied
    unchanged. The result is standard MessagePack and reads back with the
    ordinary unpacking functions.

    Args:
        data (bytes): serialized MessagePack object with the same layout and
            length as the message the plan was built from
        plan (CompactPlan): plan returned by :func:`plan_compaction`

    Returns:
        bytes: the rewritten message

    Raises:
        IncompatiblePackException: ``data`` does not match the plan's layout
    """
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError("packed data must be type 'bytes' or 'bytearray'")
    if not isinstance(plan, CompactPlan):
        raise TypeError("plan must be a CompactPlan instance")
    data = bytes(data)
    if len(data) != plan.original_size:
        raise IncompatiblePackException(
            "data length {:d} does not match plan length {:d}".format(
                len(data), plan.original_size))

    out = io.BytesIO()
    cursor = 0
    for index, record in enumerate(plan._float_records):
        out.write(data[cursor:record.offset])
        if plan.is_single(index):
            out.write(b"\xca" + struct.pack(">f", record.value))
        else:
            out.write(data[record.offset:record.offset + record.width])
        cursor = record.offset + record.width
    out.write(data[cursor:])

    result = out.getvalue()
    if len(result) != plan.compact_size:
        raise IncompatiblePackException(
            "rewritten size {:d} does not match planned size {:d}".format(
                len(result), plan.compact_size))
    return result


def compact(data, groups=(), locked=()):
    """
    Plan and apply compaction in one call.

    Args:
        data (bytes): serialized MessagePack object
        groups (iterable): seals as accepted by :func:`plan_compaction`
        locked (iterable): individually sealed float indices

    Returns:
        tuple: ``(compact_data, plan)`` where ``compact_data`` is the rewritten
        message and ``plan`` is the applied :class:`CompactPlan`
    """
    plan = plan_compaction(data, groups, locked)
    return rewrite_compact(data, plan), plan


def compactb(obj, groups=(), locked=(), **options):
    """
    Pack ``obj`` and compact the result in one call.

    This is the compaction counterpart of :func:`umsgpack.packb`; ``options``
    are forwarded to the packing function (e.g. ``force_float_precision``).

    Returns:
        tuple: ``(compact_data, plan)``
    """
    return compact(packb(obj, **options), groups, locked)
