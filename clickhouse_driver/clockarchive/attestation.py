"""Clock-archive attestation over native-block datetime provenance.

The driver's ordinary read path already turns ``DateTime64`` ticks into
display datetimes. This module works one level up, on the *source* evidence
the optional provenance entry point exposes:

* the original integer tick and its precision (scale);
* the timezone basis actually applied;
* a stable cross-block correlation id for one physical measurement;
* the per-archive original record id.

Attestation never trusts the local display string for ordering or pairing.
Around a DST fallback two distinct instants render as the same wall time
(``02:30`` twice, once ``+02:00`` once ``+01:00``), so displays are only used
to delimit a query window (start inclusive, end exclusive). All real
comparisons use ticks normalized to one granularity.

Design rules required by the spec:

* each device handoff is monotonic on its own, by original tick;
* pairing is by correlation id plus the exact instant after both scales are
  folded to a common granularity;
* readings sharing a tick but carrying distinct original ids are attested
  one by one, never merged in parallel;
* insufficient precision or timezone evidence leaves a pair *pending*;
* a real ``NULL`` (underlying slot may be the plain integer ``0``) has no
  tick and cannot be attested;
* a same-day column-definition erratum reopens a new attestation version,
  reprocesses only affected blocks, never rewrites an issued version, and
  exposes which pairings/order actually changed.
"""

from datetime import datetime


# Verdict statuses.
MATCH = 'match'
MISMATCH = 'mismatch'
PENDING = 'pending'
UNPAIRED = 'unpaired'
NULL_READING = 'null'


def normalize_tick(tick, scale, common_scale):
    """Fold ``tick`` stored at ``scale`` down to ``common_scale``.

    ``common_scale`` must be no finer than ``scale`` (i.e.
    ``common_scale <= scale``). Returns the tick at the coarser granularity,
    truncating any sub-portion. The caller checks :func:`has_exact_repr` when
    it needs the instant to survive the fold without loss.
    """
    if scale < common_scale:
        raise ValueError(
            'common_scale %r is finer than source scale %r'
            % (common_scale, scale)
        )
    return tick // (10 ** (scale - common_scale))


def has_exact_repr(tick, scale, common_scale):
    """True if truncating to ``common_scale`` loses no fraction."""
    if scale <= common_scale:
        return True
    return tick % (10 ** (scale - common_scale)) == 0


def display_text(value, scale):
    """Canonical ClickHouse-style wall text for a (naive) display value."""
    if value is None:
        return None
    base = value.strftime('%Y-%m-%d %H:%M:%S')
    if scale <= 0:
        return base
    width = scale if scale <= 6 else 6
    fraction = '{:06d}'.format(value.microsecond)[:width]
    return '{}.{}'.format(base, fraction)


class ClockReading(object):
    """One archived clock cell plus the evidence needed to attest it."""

    __slots__ = (
        'block_id', 'row_index', 'device', 'correlation_id',
        'original_id', 'tick', 'scale', 'tz_name', 'display', 'is_null',
    )

    def __init__(self, block_id, row_index, device, correlation_id,
                 original_id, tick, scale, tz_name, display, is_null=False):
        self.block_id = block_id
        self.row_index = row_index
        self.device = device
        self.correlation_id = correlation_id
        self.original_id = original_id
        # Raw integer as stored; None only for a real NULL.
        self.tick = tick
        self.scale = scale
        self.tz_name = tz_name
        # Naive wall-time display used solely for query-window filtering.
        self.display = display
        self.is_null = is_null

    def has_evidence(self):
        # Precision and a timezone basis are both required to trust the
        # absolute-instant comparison.
        return (
            not self.is_null
            and self.tick is not None
            and isinstance(self.scale, int)
            and self.scale >= 0
            and bool(self.tz_name)
        )

    def __repr__(self):
        return (
            'ClockReading(device={!r}, corr={!r}, orig={!r}, tick={!r}, '
            'scale={!r}, tz={!r}, null={!r})'
        ).format(
            self.device, self.correlation_id, self.original_id, self.tick,
            self.scale, self.tz_name, self.is_null,
        )


class PairVerdict(object):
    """Outcome of attesting a single reading against its cross-device peer."""

    __slots__ = (
        'key', 'correlation_id', 'original_id', 'device', 'status',
        'common_scale', 'normalized_tick', 'peer_original_ids', 'detail',
    )

    def __init__(self, correlation_id, original_id, device, status,
                 common_scale=None, normalized_tick=None,
                 peer_original_ids=None, detail=''):
        self.correlation_id = correlation_id
        self.original_id = original_id
        self.device = device
        self.status = status
        self.common_scale = common_scale
        self.normalized_tick = normalized_tick
        self.peer_original_ids = tuple(peer_original_ids or ())
        self.detail = detail
        # Stable identity: one physical measurement, one device, one archived
        # original record. Distinct original ids never collapse together.
        self.key = (correlation_id, device, original_id)

    def __eq__(self, other):
        if not isinstance(other, PairVerdict):
            return NotImplemented
        return (
            self.key == other.key
            and self.status == other.status
            and self.common_scale == other.common_scale
            and self.normalized_tick == other.normalized_tick
            and self.peer_original_ids == other.peer_original_ids
        )

    def __ne__(self, other):
        result = self.__eq__(other)
        if result is NotImplemented:
            return result
        return not result

    def __repr__(self):
        return 'PairVerdict(key={!r}, status={!r}, detail={!r})'.format(
            self.key, self.status, self.detail,
        )


class OrderViolation(object):
    __slots__ = ('device', 'first', 'second', 'detail')

    def __init__(self, device, first, second, detail):
        self.device = device
        self.first = first
        self.second = second
        self.detail = detail

    def __eq__(self, other):
        if not isinstance(other, OrderViolation):
            return NotImplemented
        return (
            self.device == other.device
            and self.first == other.first
            and self.second == other.second
            and self.detail == other.detail
        )

    def __repr__(self):
        return 'OrderViolation(device={!r}, {} -> {})'.format(
            self.device, self.first, self.second,
        )


class AttestationVersion(object):
    """Immutable snapshot of one attestation run."""

    def __init__(self, number, verdicts, order_by_device, violations,
                 erratum_ids, reprocessed_block_ids, window):
        self.number = number
        # Stable key -> verdict.
        self.verdicts = {v.key: v for v in verdicts}
        self.verdict_order = tuple(v.key for v in verdicts)
        self.order_by_device = order_by_device
        self.violations = tuple(violations)
        self.erratum_ids = tuple(erratum_ids)
        self.reprocessed_block_ids = frozenset(reprocessed_block_ids)
        self.window = window

    def verdict_list(self):
        return [self.verdicts[key] for key in self.verdict_order]

    def statuses(self):
        return {key: v.status for key, v in self.verdicts.items()}


class ColumnDefinitionErratum(object):
    """A same-day correction to one block's clock column definition.

    Only the interpretation (precision/timezone basis) changes; raw ticks on
    the wire are immutable.
    """

    def __init__(self, erratum_id, block_id, corrected_scale,
                 corrected_tz_name, note=''):
        self.erratum_id = erratum_id
        self.block_id = block_id
        self.corrected_scale = corrected_scale
        self.corrected_tz_name = corrected_tz_name
        self.note = note


class _BlockArchive(object):
    def __init__(self, block_id, readings):
        self.block_id = block_id
        # Readings keep their raw tick; scale/tz evidence is read live so an
        # erratum takes effect without re-reading the block bytes.
        self.readings = tuple(readings)
        # Effective readings from the previous attestation. Clean blocks
        # reuse these instead of being reprocessed.
        self.cached_readings = None


def _naive_wall(value):
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.replace(tzinfo=None)
    return value


def in_display_window(reading, start_wall, end_wall):
    """Window on local display text: start inclusive, end exclusive.

    Ambiguous wall times (the repeated hour during a DST fallback) are both
    in scope; the window never disambiguates by display.
    """
    wall = _naive_wall(reading.display)
    if wall is None:
        return False
    if start_wall is not None and wall < start_wall:
        return False
    if end_wall is not None and not wall < end_wall:
        return False
    return True


class ClockArchiveAttestor(object):
    """Holds archived blocks and issues immutable attestation versions."""

    def __init__(self):
        self._blocks = {}
        self._errata = []
        self._dirty = set()
        self._versions = []

    # -- ingestion --------------------------------------------------------

    def add_block(self, block_id, readings):
        if block_id in self._blocks:
            raise ValueError('block {!r} already registered'.format(block_id))
        block = _BlockArchive(block_id, readings)
        self._blocks[block_id] = block
        self._dirty.add(block_id)
        return block_id

    def apply_erratum(self, erratum):
        if erratum.block_id not in self._blocks:
            raise KeyError(
                'erratum targets unknown block {!r}'.format(erratum.block_id)
            )
        for existing in self._errata:
            if existing.erratum_id == erratum.erratum_id:
                raise ValueError(
                    'erratum {!r} already applied'.format(erratum.erratum_id)
                )
        self._errata.append(erratum)
        self._dirty.add(erratum.block_id)

    def _current_definition(self, block_id):
        # Latest erratum targeting the block wins.
        definition = None
        for erratum in self._errata:
            if erratum.block_id == block_id:
                definition = erratum
        return definition

    def _effective_reading(self, reading):
        erratum = self._current_definition(reading.block_id)
        if erratum is None:
            return reading
        return ClockReading(
            block_id=reading.block_id,
            row_index=reading.row_index,
            device=reading.device,
            correlation_id=reading.correlation_id,
            original_id=reading.original_id,
            tick=reading.tick,
            scale=erratum.corrected_scale,
            tz_name=erratum.corrected_tz_name,
            display=reading.display,
            is_null=reading.is_null,
        )

    # -- attestation ------------------------------------------------------

    def attest(self, window=None):
        """Run a new attestation and append an immutable version.

        ``window`` is an optional ``(start_wall, end_wall)`` of naive
        datetimes; readings outside it are excluded before pairing/ordering.
        """
        reprocessed = frozenset(self._dirty)
        effective = {}
        for block_id, block in self._blocks.items():
            if block_id in self._dirty or block.cached_readings is None:
                # New block or one whose column definition was corrected:
                # reinterpret its readings from the immutable raw ticks.
                block.cached_readings = [
                    self._effective_reading(r) for r in block.readings
                ]
            # Clean blocks reuse the cached interpretation: their archive is
            # neither re-read nor reprocessed.
            effective[block_id] = block.cached_readings

        all_readings = [
            reading
            for readings in effective.values()
            for reading in readings
        ]
        if window is not None:
            start_wall, end_wall = window
            all_readings = [
                r for r in all_readings
                if in_display_window(r, start_wall, end_wall)
            ]

        order_by_device, violations = self._check_monotonic(all_readings)
        verdicts = self._pair(all_readings)

        self._dirty.clear()
        version = AttestationVersion(
            number=len(self._versions) + 1,
            verdicts=verdicts,
            order_by_device=order_by_device,
            violations=violations,
            erratum_ids=[e.erratum_id for e in self._errata],
            reprocessed_block_ids=reprocessed,
            window=window,
        )
        self._versions.append(version)
        return version

    def _check_monotonic(self, readings):
        by_device = {}
        for reading in readings:
            by_device.setdefault(reading.device, []).append(reading)

        order_by_device = {}
        violations = []
        for device, device_readings in by_device.items():
            # Arrival order: archived block handoff then in-block row.
            ordered = sorted(
                device_readings,
                key=lambda r: (r.block_id, r.row_index),
            )
            # A device archives one scale; use the finest it provides so the
            # ticks are mutually comparable without losing resolution.
            scales = {r.scale for r in ordered if r.has_evidence()}
            device_scale = max(scales) if scales else None

            sequence = []
            previous = None
            for reading in ordered:
                if reading.has_evidence():
                    normalized = normalize_tick(
                        reading.tick, reading.scale, device_scale
                    )
                else:
                    normalized = None
                sequence.append((reading.original_id, normalized))
                if (
                    previous is not None
                    and previous[1] is not None
                    and normalized is not None
                    and normalized < previous[1]
                ):
                    violations.append(OrderViolation(
                        device=device,
                        first=previous[0],
                        second=reading.original_id,
                        detail=(
                            'tick {} precedes {} but is larger'
                        ).format(previous[1], normalized),
                    ))
                if normalized is not None:
                    previous = (reading.original_id, normalized)
            order_by_device[device] = tuple(sequence)
        return order_by_device, violations

    def _pair(self, readings):
        groups = {}
        for reading in readings:
            groups.setdefault(reading.correlation_id, []).append(reading)

        verdicts = []
        for correlation_id in sorted(groups, key=_none_aware_key):
            group = groups[correlation_id]
            devices = {r.device for r in group}
            by_device = {}
            for reading in group:
                by_device.setdefault(reading.device, []).append(reading)

            for reading in sorted(group, key=lambda r: (
                r.device, r.block_id, r.row_index,
                _none_aware_key(r.original_id),
            )):
                verdicts.append(
                    self._verdict_for(reading, by_device, devices)
                )
        return verdicts

    def _verdict_for(self, reading, by_device, devices):
        if reading.is_null or reading.tick is None:
            return PairVerdict(
                reading.correlation_id, reading.original_id, reading.device,
                NULL_READING, detail='real NULL carries no source tick',
            )

        if not reading.has_evidence():
            return PairVerdict(
                reading.correlation_id, reading.original_id, reading.device,
                PENDING,
                detail='insufficient precision or timezone evidence',
            )

        peer_device = _other_device(reading.device, devices)
        if peer_device is None:
            return PairVerdict(
                reading.correlation_id, reading.original_id, reading.device,
                UNPAIRED,
                detail='no reading from another device shares correlation id',
            )

        all_peers = by_device.get(peer_device, [])
        # Real NULL peers carry no tick and cannot pair; they are attested
        # independently and must not hold up the non-null readings.
        peers = [
            p for p in all_peers
            if not p.is_null and p.tick is not None
        ]
        if not peers:
            return PairVerdict(
                reading.correlation_id, reading.original_id, reading.device,
                UNPAIRED,
                peer_original_ids=[p.original_id for p in all_peers],
                detail='every peer for correlation id is NULL',
            )

        if any(not p.has_evidence() for p in peers):
            pending = PairVerdict(
                reading.correlation_id, reading.original_id, reading.device,
                PENDING,
                detail='peer lacks precision or timezone evidence',
            )
            pending.peer_original_ids = tuple(
                p.original_id for p in peers
            )
            return pending

        common_scale = min([reading.scale] + [p.scale for p in peers])
        normalized = normalize_tick(reading.tick, reading.scale, common_scale)
        exact = has_exact_repr(reading.tick, reading.scale, common_scale)

        matches = []
        for peer in peers:
            peer_normalized = normalize_tick(
                peer.tick, peer.scale, common_scale
            )
            peer_exact = has_exact_repr(
                peer.tick, peer.scale, common_scale
            )
            if (
                exact and peer_exact
                and normalized == peer_normalized
            ):
                matches.append(peer)

        if not matches:
            peer_ticks = sorted(
                normalize_tick(p.tick, p.scale, common_scale) for p in peers
            )
            return PairVerdict(
                reading.correlation_id, reading.original_id, reading.device,
                MISMATCH, common_scale=common_scale,
                normalized_tick=normalized,
                peer_original_ids=[p.original_id for p in peers],
                detail='no exact peer instant at scale {}; peers={}'.format(
                    common_scale, peer_ticks
                ),
            )

        # Each original id gets its own verdict even when ticks coincide.
        return PairVerdict(
            reading.correlation_id, reading.original_id, reading.device,
            MATCH, common_scale=common_scale, normalized_tick=normalized,
            peer_original_ids=[p.original_id for p in matches],
            detail='exact instant at scale {}'.format(common_scale),
        )

    # -- version diffing --------------------------------------------------

    @property
    def versions(self):
        return tuple(self._versions)

    def diff_versions(self, old_number, new_number):
        old = self._require_version(old_number)
        new = self._require_version(new_number)

        old_statuses = old.statuses()
        new_statuses = new.statuses()
        changed_pairings = []
        for key in sorted(set(old_statuses) | set(new_statuses),
                          key=_none_aware_key):
            before = old_statuses.get(key)
            after = new_statuses.get(key)
            if before != after:
                changed_pairings.append((key, before, after))

        changed_order = {}
        for device in sorted(set(old.order_by_device) |
                             set(new.order_by_device)):
            if old.order_by_device.get(device) != \
                    new.order_by_device.get(device):
                changed_order[device] = (
                    old.order_by_device.get(device),
                    new.order_by_device.get(device),
                )

        return {
            'changed_pairings': changed_pairings,
            'changed_order': changed_order,
            'reprocessed_block_ids': new.reprocessed_block_ids,
            'new_errata': tuple(
                eid for eid in new.erratum_ids
                if eid not in old.erratum_ids
            ),
        }

    def _require_version(self, number):
        for version in self._versions:
            if version.number == number:
                return version
        raise KeyError('unknown attestation version {}'.format(number))


def _other_device(device, devices):
    others = [candidate for candidate in devices if candidate != device]
    if len(others) == 1:
        return others[0]
    if not others:
        return None
    # More than two devices: pairing relationship is ambiguous.
    return None


def _none_aware_key(value):
    return (value is None, value)
