"""Compile labelled CIDR rules into per-receiver label tables.

A :class:`NetworkRule` records an original rule number, a CIDR, the source
that supplied it and the label of a downstream receiver.  A
:class:`LabelTable` stores those rules.  Each :class:`LabelReceiver` fixes the
set of rules it makes available (by rule number or by source), and the
compiler answers, for every address covered by that set, which rule wins and
which label applies.

Selection is longest-prefix first, in the address family that results after
folding IPv4-mapped IPv6 addresses into IPv4.  Only addresses inside the
IPv4-mapped block (``::ffff:0:0/96``) are folded; every other IPv6 address and
prefix keeps its IPv6 identity, including notations such as ``::192.0.2.3``.
An IPv6 network that spans the mapped block and ordinary IPv6 space is split
into the part that folds to IPv4 and the remaining IPv6 part.

Ties between equally specific rules are resolved by the declared sign-off
order (the earliest sign-off wins by default).  Labels are exposed as the
smallest lossless CIDR table per contiguous same-label region, while a
separate evidence view keeps the winning rule for every original address.
Adjacent regions that share a label but come from different rules therefore
remain distinguishable when tracing an address back to its rule.

Everything is arithmetic over integer ranges: no address is enumerated and
no real network is contacted.  Receiver state is versioned.  Approving or
revoking a rule only recomputes the ranges covered by the rules whose
availability changed; :meth:`LabelReceiver.diff` compares two snapshots over
an optional small range and only looks at the compiled intervals that
intersect it.

Example::

    from netaddr import LabelTable, NetworkRule

    rules = [
        NetworkRule('M', '192.0.2.0/29', 'feed', 'M'),
        NetworkRule('N', '192.0.2.2/31', 'feed', 'N'),
        NetworkRule('Q', '::ffff:192.0.2.3/128', 'feed', 'Q'),
    ]
    table = LabelTable(rules)
    receiver = table.receiver('A', allowed=['M', 'N', 'Q'])
    receiver.label_table()
    # [(IPNetwork('192.0.2.0/31'), 'M'),
    #  (IPNetwork('192.0.2.2/32'), 'N'),
    #  (IPNetwork('192.0.2.3/32'), 'Q'),
    #  (IPNetwork('192.0.2.4/30'), 'M')]

    receiver.revoke('Q')
    receiver.label_table()
    # [(IPNetwork('192.0.2.0/31'), 'M'),
    #  (IPNetwork('192.0.2.2/31'), 'N'),
    #  (IPNetwork('192.0.2.4/30'), 'M')]

    receiver.evidence()
    # [EvidenceSegment('192.0.2.0/31', label='M', rule='M'),
    #  EvidenceSegment('192.0.2.2/31', label='N', rule='N'),
    #  EvidenceSegment('192.0.2.4/30', label='M', rule='M')]

"""

import heapq

from netaddr.core import AddrFormatError
from netaddr.ip import (
    IPAddress,
    IPNetwork,
    cidr_merge,
    iprange_to_cidrs,
)

IPV4_MAPPED_NETWORK = IPNetwork('::ffff:0:0/96')
IPV4_MAPPED_FIRST = IPV4_MAPPED_NETWORK.first
IPV4_MAPPED_LAST = IPV4_MAPPED_NETWORK.last

__all__ = [
    'NetworkRule',
    'Rule',
    'FoldedPart',
    'LabelTable',
    'LabelReceiver',
    'LabelSnapshot',
    'LabelHit',
    'EvidenceSegment',
    'LabelChange',
    'LabelDiff',
    'fold_network',
    'split_network',
    'normalize_address',
    'compile_label_table',
]


def fold_network(network):
    """Fold an IPv4-mapped IPv6 network into its IPv4 equivalent.

    Networks outside ``::ffff:0:0/96`` are returned unchanged.  A network that
    merely contains the mapped block with a shorter prefix cannot be folded as
    a whole; use :func:`split_network` for that case.
    """
    network = network if isinstance(network, IPNetwork) else IPNetwork(network)
    if network.version == 4:
        return IPNetwork(network)
    first, last = network.first, network.last
    if (
        first >= IPV4_MAPPED_FIRST
        and last <= IPV4_MAPPED_LAST
        and network.prefixlen >= 96
    ):
        return IPNetwork(
            (first - IPV4_MAPPED_FIRST, network.prefixlen - 96), version=4
        )
    return IPNetwork(network)


def split_network(network):
    """Split a network into folded IPv4 and ordinary IPv6 parts.

    A single CIDR either lies wholly inside the mapped block (then it folds to
    one IPv4 network), is disjoint from it (then it stays one IPv6 network),
    or spans the whole mapped block.  The spanning case yields exactly two
    parts: an IPv4 ``0.0.0.0/0`` for the mapped addresses and the original
    IPv6 network for everything else.  Mapped addresses are always looked up
    in IPv4, so the IPv6 part is never consulted for them; keeping the
    original prefix makes the split lossless without fragmenting the
    surrounding IPv6 space.
    """
    network = network if isinstance(network, IPNetwork) else IPNetwork(network)
    if network.version == 4:
        return [IPNetwork(network)]

    first, last = network.first, network.last
    if first >= IPV4_MAPPED_FIRST and last <= IPV4_MAPPED_LAST:
        return [fold_network(network)]

    if last < IPV4_MAPPED_FIRST or first > IPV4_MAPPED_LAST:
        return [IPNetwork(network)]

    return [IPNetwork('0.0.0.0/0'), IPNetwork(network)]


def normalize_address(address):
    """Return the canonical family form used by label tables.

    Only IPv4-mapped IPv6 addresses are folded to IPv4; all other addresses
    keep their original family.
    """
    ip = address if isinstance(address, IPAddress) else IPAddress(address)
    if ip.version == 6 and ip.is_ipv4_mapped():
        return ip.ipv4()
    return ip


def normalize_network(network):
    """Fold a mapped network for querying; other IPv6 networks stay IPv6."""
    return fold_network(network)


def compile_label_table(rules, receiver=None, sources=None, allow=None, deny=None):
    """Compile rules once and return a receiver's label table.

    When ``receiver`` is omitted the whole rule set is made available.  The
    result is a list of ``(IPNetwork, label)`` pairs, exactly like
    :meth:`LabelReceiver.label_table`.
    """
    table = LabelTable(rules)
    if receiver is None:
        receiver = 'compiled'
    compiled = table.receiver(receiver, sources=sources, allow=allow, deny=deny)
    return compiled.label_table()


class FoldedPart(object):
    """One address-family part of a rule after mapped-block splitting."""

    __slots__ = ('network', 'first', 'last', 'prefixlen', 'version', 'rule')

    def __init__(self, network, rule=None):
        self.network = IPNetwork(network)
        self.first = self.network.first
        self.last = self.network.last
        self.prefixlen = self.network.prefixlen
        self.version = self.network.version
        self.rule = rule

    @property
    def cidr(self):
        return str(self.network)

    def __repr__(self):
        return 'FoldedPart(%r, rule=%r)' % (self.network, self.rule)


class NetworkRule(object):
    """A received network rule.

    :param number: original rule number, unique within a table.
    :param cidr: the rule's CIDR, as text or an ``IPNetwork``.
    :param source: the source that supplied the rule.
    :param label: the downstream receiver label carried by the rule.
    :param signoff: optional declared sign-off order.  Lower values win ties;
        when omitted, declaration order in the table is used.
    """

    __slots__ = (
        'number',
        'source',
        'label',
        'signoff',
        'order',
        '_network',
        '_parts',
        '_cidr_text',
    )

    def __init__(self, number, cidr, source, label, signoff=None):
        if signoff is not None and not isinstance(signoff, int):
            raise TypeError('signoff must be an int or None, not %r' % (signoff,))
        self.number = number
        self.source = source
        self.label = label
        self.signoff = signoff
        self.order = 0
        try:
            network = cidr if isinstance(cidr, IPNetwork) else IPNetwork(cidr)
        except AddrFormatError as exc:
            raise AddrFormatError(
                'invalid CIDR %r in rule %r: %s' % (cidr, number, exc)
            )
        self._network = network.cidr
        self._cidr_text = str(self._network)
        self._parts = None

    def _set_order(self, order):
        self.order = order

    @property
    def rule_id(self):
        return self.number

    @property
    def id(self):
        return self.number

    @property
    def original_number(self):
        return self.number

    @property
    def network(self):
        return IPNetwork(self._network)

    @property
    def ip_network(self):
        return IPNetwork(self._network)

    @property
    def cidr(self):
        return self._cidr_text

    @property
    def prefixlen(self):
        return self._network.prefixlen

    @property
    def version(self):
        return self._network.version

    @property
    def parts(self):
        if self._parts is None:
            self._parts = [
                FoldedPart(net, rule=self) for net in split_network(self._network)
            ]
        return tuple(self._parts)

    @property
    def signoff_key(self):
        return self.signoff if self.signoff is not None else self.order

    @property
    def identity(self):
        return (
            self.number,
            self._cidr_text,
            self.source,
            self.label,
            self.signoff,
        )

    def fold(self):
        """Return the rule's networks after mapped-block folding and splitting."""
        return [part.network for part in self.parts]

    def replaced(self, **changes):
        """Return a copy of this rule with selected attributes changed."""
        values = {
            'number': self.number,
            'cidr': self._cidr_text,
            'source': self.source,
            'label': self.label,
            'signoff': self.signoff,
        }
        values.update(changes)
        return NetworkRule(**values)

    def __repr__(self):
        return 'NetworkRule(%r, %r, %r, %r, signoff=%r)' % (
            self.number,
            self._cidr_text,
            self.source,
            self.label,
            self.signoff,
        )

    def __eq__(self, other):
        if not isinstance(other, NetworkRule):
            return NotImplemented
        return self.identity == other.identity

    def __ne__(self, other):
        result = self.__eq__(other)
        if result is NotImplemented:
            return result
        return not result

    def __hash__(self):
        return hash(self.identity)


Rule = NetworkRule


def _rule_from(value, order=None):
    if isinstance(value, NetworkRule):
        rule = value.replaced()
    elif isinstance(value, dict):
        number = value.get('number', value.get('rule_id', value.get('id')))
        cidr = value.get('cidr', value.get('network'))
        source = value.get('source')
        label = value.get('label', value.get('receiver_label'))
        signoff = value.get('signoff', value.get('signoff_order'))
        rule = NetworkRule(number, cidr, source, label, signoff)
    elif isinstance(value, (tuple, list)):
        if len(value) == 4:
            rule = NetworkRule(*value)
        elif len(value) == 5:
            rule = NetworkRule(*value)
        else:
            raise ValueError('rule tuples must have 4 or 5 items: %r' % (value,))
    else:
        raise TypeError('cannot create a rule from %r' % (value,))
    if order is not None and rule.order == 0:
        rule._set_order(order)
    return rule


def _iprange_to_cidrs(first, last, version):
    start = IPAddress(first, version=version)
    stop = IPAddress(last, version=version)
    return iprange_to_cidrs(start, stop)


# -----------------------------------------------------------------------------
#   Interval helpers.  Everything below works on integer bounds only.
# -----------------------------------------------------------------------------
def _merge_intervals(intervals):
    """Merge overlapping or touching (first, last) intervals."""
    if not intervals:
        return []
    intervals = sorted(intervals)
    merged = [list(intervals[0])]
    for first, last in intervals[1:]:
        if first <= merged[-1][1] + 1:
            if last > merged[-1][1]:
                merged[-1][1] = last
        else:
            merged.append([first, last])
    return [(first, last) for first, last in merged]


def _subtract_intervals(first, last, cuts):
    """Return the pieces of [first, last] not covered by sorted, disjoint cuts."""
    pieces = []
    cursor = first
    for cut_first, cut_last in cuts:
        if cut_last < cursor:
            continue
        if cut_first > last:
            break
        if cut_first > cursor:
            pieces.append((cursor, cut_first - 1))
        if cut_last + 1 > cursor:
            cursor = cut_last + 1
        if cursor > last:
            break
    if cursor <= last:
        pieces.append((cursor, last))
    return pieces


def _segments_for_family(segments, version):
    return [seg for seg in segments if seg.version == version]


def _find_segment(segments, value):
    """Binary search a sorted segment list for the segment covering value."""
    low, high = 0, len(segments)
    while low < high:
        mid = (low + high) // 2
        seg = segments[mid]
        if value < seg.first:
            high = mid
        elif value > seg.last:
            low = mid + 1
        else:
            return seg
    return None


def _cidrs_for_interval(first, last, version):
    return _iprange_to_cidrs(first, last, version)


def _folded_cidr_for(rule, first, last):
    for part in rule.parts:
        if part.first <= first and part.last >= last:
            return str(part.network)
    return rule.cidr


class _Segment(object):
    """A closed integer interval all won by one rule."""

    __slots__ = ('version', 'first', 'last', 'rule')

    def __init__(self, version, first, last, rule):
        self.version = version
        self.first = first
        self.last = last
        self.rule = rule

    @property
    def number(self):
        return self.rule.number

    @property
    def label(self):
        return self.rule.label

    @property
    def key(self):
        return self.rule.number

    def __repr__(self):
        return '_Segment(%d, %d, %d, rule=%r)' % (
            self.version,
            self.first,
            self.last,
            self.number,
        )


class _Candidate(object):
    __slots__ = ('rule', 'part', 'specificity', 'key', 'cid')

    def __init__(self, rule, part, cid):
        self.rule = rule
        self.part = part
        self.specificity = part.prefixlen
        self.key = (-self.specificity, rule.signoff_key, rule.order, cid)
        self.cid = cid


def _candidates(allowed_rules, version, first, last):
    """Return candidates whose folded part intersects [first, last]."""
    candidates = []
    cid = 0
    for rule in allowed_rules:
        for part in rule.parts:
            if part.version != version:
                continue
            if part.last < first or part.first > last:
                continue
            candidates.append(_Candidate(rule, part, cid))
            cid += 1
    return candidates


def _sweep(candidates, version, first, last):
    """Resolve winners over [first, last] for a family without enumerating."""
    if not candidates:
        return []

    events = {}
    for candidate in candidates:
        part = candidate.part
        start = part.first if part.first > first else first
        stop = part.last if part.last < last else last
        if start > stop:
            continue
        events.setdefault(start, []).append((1, candidate))
        events.setdefault(stop + 1, []).append((-1, candidate))

    positions = sorted(set(events) | {first, last + 1})
    active = set()
    heap = []
    segments = []

    for position, next_position in zip(positions, positions[1:]):
        for direction, candidate in events.get(position, ()):
            if direction == 1:
                active.add(candidate.cid)
                heapq.heappush(heap, candidate.key)
            else:
                active.discard(candidate.cid)

        while heap and heap[0][3] not in active:
            heapq.heappop(heap)

        if not heap or next_position <= position:
            continue

        _, _, _, winner_cid = heap[0]
        winner = None
        for candidate in candidates:
            if candidate.cid == winner_cid:
                winner = candidate
                break
        if winner is None:
            continue

        piece_last = next_position - 1
        if (
            segments
            and segments[-1].rule.identity == winner.rule.identity
            and segments[-1].last + 1 == position
        ):
            segments[-1].last = piece_last
        else:
            segments.append(
                _Segment(version, position, piece_last, winner.rule)
            )

    return segments


def _normalize_segments(segments):
    """Sort and coalesce touching segments won by the same rule."""
    ordered = sorted(segments, key=lambda seg: (seg.version, seg.first))
    merged = []
    for segment in ordered:
        if (
            merged
            and merged[-1].version == segment.version
            and merged[-1].last + 1 == segment.first
            and merged[-1].rule.identity == segment.rule.identity
        ):
            merged[-1].last = segment.last
        else:
            merged.append(segment)
    return tuple(merged)


def _subtract_segments(segments, regions):
    """Remove affected regions from existing segments, keeping the rest."""
    kept = []
    for segment in segments:
        cuts = regions.get(segment.version)
        if not cuts:
            kept.append(_Segment(segment.version, segment.first, segment.last, segment.rule))
            continue
        for first, last in _subtract_intervals(segment.first, segment.last, cuts):
            kept.append(_Segment(segment.version, first, last, segment.rule))
    return kept


def _affected_regions(parts):
    by_family = {4: [], 6: []}
    for part in parts:
        by_family[part.version].append((part.first, part.last))
    return {version: _merge_intervals(values) for version, values in by_family.items()}


def _recompute(allowed_rules, old_segments, affected):
    """Recompute only affected regions, then coalesce with untouched pieces."""
    kept = _subtract_segments(old_segments, affected)
    fresh = []
    for version, regions in affected.items():
        if not regions:
            continue
        for region_first, region_last in regions:
            candidates = _candidates(allowed_rules, version, region_first, region_last)
            fresh.extend(_sweep(candidates, version, region_first, region_last))
    return _normalize_segments(kept + fresh)


def _compile(allowed_rules):
    segments = []
    for version in (4, 6):
        parts = [
            part
            for rule in allowed_rules
            for part in rule.parts
            if part.version == version
        ]
        if not parts:
            continue
        first = min(part.first for part in parts)
        last = max(part.last for part in parts)
        candidates = _candidates(allowed_rules, version, first, last)
        segments.extend(_sweep(candidates, version, first, last))
    return _normalize_segments(segments)


# -----------------------------------------------------------------------------
#   Output objects.
# -----------------------------------------------------------------------------
class LabelHit(object):
    """The result of a single address lookup."""

    __slots__ = ('address', 'label', 'rule', 'segment')

    def __init__(self, address, segment):
        self.address = address
        self.segment = segment
        self.label = segment.label if segment is not None else None
        self.rule = segment.rule if segment is not None else None

    @property
    def covered(self):
        return self.segment is not None

    @property
    def rule_number(self):
        return self.rule.number if self.rule is not None else None

    @property
    def source(self):
        return self.rule.source if self.rule is not None else None

    @property
    def cidr(self):
        return self.rule.cidr if self.rule is not None else None

    def as_tuple(self):
        return (self.label, self.rule_number)

    def __bool__(self):
        return self.segment is not None

    def __eq__(self, other):
        if isinstance(other, LabelHit):
            return self.as_tuple() == other.as_tuple()
        if isinstance(other, tuple):
            return self.as_tuple() == other
        return self.label == other

    def __ne__(self, other):
        result = self.__eq__(other)
        if result is NotImplemented:
            return result
        return not result

    def __repr__(self):
        return 'LabelHit(%r, label=%r, rule=%r)' % (
            str(self.address),
            self.label,
            self.rule_number,
        )


class EvidenceSegment(object):
    """One concrete CIDR row pointing back to the original rule.

    Iterating an evidence row yields ``(network, label, rule_number)`` so it
    can also be unpacked like a tuple.
    """

    __slots__ = (
        'network',
        'label',
        'rule_number',
        'number',
        'source',
        'rule_cidr',
        'folded_cidr',
        'signoff',
        'rule',
        'first',
        'last',
        'version',
    )

    def __init__(self, network, segment):
        self.network = IPNetwork(network)
        self.first = self.network.first
        self.last = self.network.last
        self.version = self.network.version
        self.rule = segment.rule
        self.label = segment.rule.label
        self.rule_number = segment.rule.number
        self.number = self.rule_number
        self.source = segment.rule.source
        self.rule_cidr = segment.rule.cidr
        self.folded_cidr = _folded_cidr_for(segment.rule, segment.first, segment.last)
        self.signoff = segment.rule.signoff

    @property
    def part_cidr(self):
        return self.folded_cidr

    @property
    def cidr(self):
        return str(self.network)

    def as_tuple(self):
        return (self.network, self.label, self.rule_number)

    def __iter__(self):
        return iter(self.as_tuple())

    def __len__(self):
        return 3

    def __getitem__(self, index):
        return self.as_tuple()[index]

    def __eq__(self, other):
        if isinstance(other, EvidenceSegment):
            return self.as_tuple() == other.as_tuple()
        if isinstance(other, tuple):
            return self.as_tuple() == other
        return NotImplemented

    __hash__ = None

    def __repr__(self):
        return 'EvidenceSegment(%r, label=%r, rule=%r)' % (
            str(self.network),
            self.label,
            self.rule_number,
        )


class LabelChange(object):
    """A difference between two snapshots over one contiguous range."""

    __slots__ = (
        'version',
        'first',
        'last',
        '_cidrs',
        '_cidrs_span',
        'old_segment',
        'new_segment',
    )

    def __init__(self, version, first, last, old_segment, new_segment):
        self.version = version
        self.first = first
        self.last = last
        self._cidrs = None
        self._cidrs_span = None
        self.old_segment = old_segment
        self.new_segment = new_segment

    @property
    def cidrs(self):
        span = (self.first, self.last)
        if self._cidrs is None or self._cidrs_span != span:
            self._cidrs = _iprange_to_cidrs(self.first, self.last, self.version)
            self._cidrs_span = span
        return self._cidrs

    @property
    def old_label(self):
        return self.old_segment.label if self.old_segment is not None else None

    @property
    def new_label(self):
        return self.new_segment.label if self.new_segment is not None else None

    @property
    def old_rule_number(self):
        return self.old_segment.rule.number if self.old_segment is not None else None

    @property
    def new_rule_number(self):
        return self.new_segment.rule.number if self.new_segment is not None else None

    @property
    def old_rule(self):
        return self.old_segment.rule if self.old_segment is not None else None

    @property
    def new_rule(self):
        return self.new_segment.rule if self.new_segment is not None else None

    @property
    def old_identity(self):
        return self.old_segment.rule.identity if self.old_segment is not None else None

    @property
    def new_identity(self):
        return self.new_segment.rule.identity if self.new_segment is not None else None

    @property
    def old_value(self):
        return (
            (self.old_identity, self.old_label)
            if self.old_segment is not None
            else None
        )

    @property
    def new_value(self):
        return (
            (self.new_identity, self.new_label)
            if self.new_segment is not None
            else None
        )

    @property
    def changed_labels(self):
        return self.old_label != self.new_label

    @property
    def network(self):
        return self.cidrs[0] if len(self.cidrs) == 1 else None

    @property
    def changed(self):
        return True

    def __repr__(self):
        return 'LabelChange(%r, %r -> %r)' % (
            str(self.cidrs[0]) if len(self.cidrs) == 1 else list(map(str, self.cidrs)),
            self.old_label,
            self.new_label,
        )


class LabelDiff(object):
    """An iterable collection of :class:`LabelChange` objects."""

    __slots__ = ('changes', 'old_version', 'new_version')

    def __init__(self, changes, old_version, new_version):
        self.changes = list(changes)
        self.old_version = old_version
        self.new_version = new_version

    @property
    def unchanged(self):
        return not self.changes

    def __iter__(self):
        return iter(self.changes)

    def __len__(self):
        return len(self.changes)

    def __bool__(self):
        return bool(self.changes)

    def __repr__(self):
        return 'LabelDiff(v%d -> v%d, %d change(s))' % (
            self.old_version,
            self.new_version,
            len(self.changes),
        )


# -----------------------------------------------------------------------------
#   Compilation outputs shared by snapshots.
# -----------------------------------------------------------------------------
def _scope_domains(network=None):
    """Return ``(version, first, last)`` output domains.

    A spanning network is represented by its two lossless parts: the IPv4
    ``0.0.0.0/0`` fold of the mapped block and the original IPv6 prefix.
    Mapped addresses always resolve through IPv4 (lookups normalize them),
    so the IPv6 part needs no fragmentation around the /96 hole.
    """
    if network is None:
        return [
            (4, 0, (1 << 32) - 1),
            (6, 0, (1 << 128) - 1),
        ]
    return [
        (part.version, part.first, part.last) for part in split_network(network)
    ]


def _segments_in_scope(segments, network=None):
    scoped = []
    for version, first, last in _scope_domains(network):
        scoped.extend(
            _Segment(
                version,
                max(seg.first, first),
                min(seg.last, last),
                seg.rule,
            )
            for seg in _segments_for_family(segments, version)
            if seg.last >= first and seg.first <= last
        )
    return tuple(sorted(scoped, key=lambda seg: (seg.version, seg.first)))


def _build_label_table(segments, network=None, include_unlabeled=False):
    scoped = _segments_in_scope(segments, network)
    groups = {}
    for segment in scoped:
        groups.setdefault(segment.label, []).append(
            _cidrs_for_interval(segment.first, segment.last, segment.version)
        )

    rows = []
    for label, cidrs in groups.items():
        flattened = [cidr for group in cidrs for cidr in group]
        rows.extend((IPNetwork(cidr), label) for cidr in cidr_merge(flattened))

    if include_unlabeled:
        for cidr in _unlabeled(segments, network):
            rows.append((IPNetwork(cidr), None))

    rows.sort(
        key=lambda item: (
            item[0].version,
            item[0].first,
            '' if item[1] is None else str(item[1]),
        )
    )
    return rows


def _build_evidence(segments, network=None):
    rows = []
    for segment in _segments_in_scope(segments, network):
        rows.extend(
            EvidenceSegment(cidr, segment)
            for cidr in _cidrs_for_interval(segment.first, segment.last, segment.version)
        )
    rows.sort(key=lambda row: (row.version, row.first))
    return rows


def _lookup(segments, address):
    ip = normalize_address(address)
    coverage = _segments_for_family(segments, ip.version)
    coverage.sort(key=lambda seg: seg.first)
    return LabelHit(ip, _find_segment(coverage, int(ip)))


def _covered_intervals(segments, version, first, last):
    intervals = [
        (max(seg.first, first), min(seg.last, last))
        for seg in _segments_for_family(segments, version)
        if seg.last >= first and seg.first <= last
    ]
    return _merge_intervals(intervals)


def _unlabeled(segments, network=None):
    rows = []
    for version, first, last in _scope_domains(network):
        covered = _covered_intervals(segments, version, first, last)
        gaps = _subtract_intervals(first, last, covered)
        rows.extend(
            cidr for gap_first, gap_last in gaps
            for cidr in _cidrs_for_interval(gap_first, gap_last, version)
        )
    rows.sort(key=lambda cidr: (cidr.version, cidr.first))
    return rows


def _compute_diff(old_segments, new_segments, old_version, new_version, network=None):
    old_scope = _segments_in_scope(old_segments, network)
    new_scope = _segments_in_scope(new_segments, network)

    domains = _scope_domains(network)
    versions = sorted({version for version, _, _ in domains})
    changes = []

    for version in versions:
        old_family = sorted(
            _segments_for_family(old_scope, version), key=lambda seg: seg.first
        )
        new_family = sorted(
            _segments_for_family(new_scope, version), key=lambda seg: seg.first
        )
        version_domains = [
            (first, last) for version_, first, last in domains if version_ == version
        ]

        pending = None
        for domain_first, domain_last in version_domains:
            positions = {domain_first, domain_last + 1}
            for seg in old_family + new_family:
                if seg.last < domain_first or seg.first > domain_last:
                    continue
                positions.add(max(seg.first, domain_first))
                positions.add(min(seg.last, domain_last) + 1)

            for position, next_position in zip(sorted(positions), sorted(positions)[1:]):
                piece_last = next_position - 1
                old_segment = _find_segment(old_family, position)
                new_segment = _find_segment(new_family, position)
                old_key = old_segment.rule.identity if old_segment is not None else None
                new_key = new_segment.rule.identity if new_segment is not None else None
                old_value = (
                    (old_key, old_segment.label) if old_segment is not None else None
                )
                new_value = (
                    (new_key, new_segment.label) if new_segment is not None else None
                )
                if old_value == new_value:
                    if pending is not None:
                        changes.append(pending)
                        pending = None
                    continue
                if (
                    pending is not None
                    and pending.version == version
                    and pending.last + 1 == position
                    and pending.old_value == old_value
                    and pending.new_value == new_value
                ):
                    pending.last = piece_last
                else:
                    if pending is not None:
                        changes.append(pending)
                    pending = LabelChange(
                        version, position, piece_last, old_segment, new_segment
                    )
        if pending is not None:
            changes.append(pending)

    changes.sort(key=lambda change: (change.version, change.first))
    return LabelDiff(changes, old_version, new_version)


class LabelSnapshot(object):
    """An immutable compiled state of one receiver at a given version."""

    __slots__ = ('name', 'version', 'rule_numbers', '_segments', '_rules')

    def __init__(self, name, version, segments, rule_numbers, rules):
        self.name = name
        self.version = version
        self.rule_numbers = tuple(rule_numbers)
        self._segments = tuple(segments)
        self._rules = dict(rules)

    @property
    def segments(self):
        return tuple(self._segments)

    @property
    def rules(self):
        return tuple(self._rules[number] for number in self.rule_numbers)

    def label_table(self, network=None, include_unlabeled=False):
        """Return ``(IPNetwork, label)`` rows covering the allowed space."""
        return _build_label_table(
            self._segments, network=network, include_unlabeled=include_unlabeled
        )

    def evidence(self, network=None):
        """Return per-CIDR rows carrying label and original rule identity."""
        return _build_evidence(self._segments, network=network)

    provenance = evidence

    def lookup(self, address):
        """Return a :class:`LabelHit`; uncovered addresses have ``label=None``."""
        return _lookup(self._segments, address)

    def label_of(self, address):
        return self.lookup(address).label

    def rule_of(self, address):
        return self.lookup(address).rule_number

    def unlabeled(self, network=None):
        """Return CIDRs in ``network`` (or both whole families) with no label."""
        return _unlabeled(self._segments, network=network)

    def diff(self, other, network=None):
        """Compare this snapshot (old) with ``other`` (new).

        Only compiled segments intersecting ``network`` are examined; no
        address is enumerated and unrelated regions are never recompiled.
        """
        if not isinstance(other, LabelSnapshot):
            raise TypeError('other must be a LabelSnapshot')
        return _compute_diff(
            self._segments,
            other._segments,
            self.version,
            other.version,
            network=network,
        )

    def __repr__(self):
        return 'LabelSnapshot(name=%r, version=%d, rules=%r)' % (
            self.name,
            self.version,
            self.rule_numbers,
        )


class LabelReceiver(object):
    """A receiver's approved rule set and its compiled label state."""

    def __init__(
        self,
        table,
        name,
        sources=None,
        allow=None,
        deny=None,
        allowed=None,
    ):
        self.table = table
        self.name = name
        if isinstance(sources, str):
            sources = [sources]
        self.sources = tuple(sources) if sources is not None else None
        if allowed is not None:
            if allow is not None:
                raise TypeError('pass either allow or allowed, not both')
            allow = allowed
        if isinstance(allow, (str, int)):
            allow = [allow]
        if isinstance(deny, (str, int)):
            deny = [deny]

        if sources is None and allow is None:
            base = {rule.number for rule in table.rules}
        elif sources is None:
            base = set()
        else:
            unknown = set(sources) - set(table.sources)
            if unknown:
                raise KeyError('unknown source(s): %r' % (sorted(unknown),))
            base = {rule.number for rule in table.rules_for_sources(sources)}

        if allow is not None:
            for number in allow:
                if table.get(number) is None:
                    raise KeyError('unknown rule number: %r' % (number,))
                base.add(number)
        if deny is not None:
            for number in deny:
                base.discard(number)

        self._allowed = set(base)
        self._version = 0
        self._history = {}
        self._rule_refs = {
            rule.number: rule for rule in self.table.rules if rule.number in self._allowed
        }
        self._segments = _compile(self.allowed_rules)
        self._history[0] = self._make_snapshot(0)

    # -- rule set -----------------------------------------------------------
    @property
    def allowed_numbers(self):
        return tuple(
            rule.number for rule in self.table.rules if rule.number in self._allowed
        )

    @property
    def allowed(self):
        """The receiver's available :class:`NetworkRule` objects."""
        return self.allowed_rules

    @property
    def allowed_rules(self):
        return [rule for rule in self.table.rules if rule.number in self._allowed]

    def permits(self, number):
        return number in self._allowed

    def approve(self, *numbers):
        """Make rules available to this receiver; returns ``self``."""
        if len(numbers) == 1 and isinstance(numbers[0], (list, tuple, set, frozenset)):
            numbers = tuple(numbers[0])
        additions = []
        allowed_after = set(self._allowed)
        for number in numbers:
            rule = self.table.get(number)
            if rule is None:
                raise KeyError('unknown rule number: %r' % (number,))
            if number not in allowed_after:
                allowed_after.add(number)
                additions.append(rule)
        if not additions:
            return self
        self._apply(
            allowed_after,
            changed_parts=[part for rule in additions for part in rule.parts],
        )
        return self

    def revoke(self, *numbers):
        """Remove rules from this receiver's available set; returns ``self``."""
        if len(numbers) == 1 and isinstance(numbers[0], (list, tuple, set, frozenset)):
            numbers = tuple(numbers[0])
        removals = []
        allowed_after = set(self._allowed)
        for number in numbers:
            rule = self.table.get(number)
            if rule is None and number not in self._allowed:
                continue
            if number in allowed_after:
                allowed_after.discard(number)
                if rule is not None:
                    removals.append(rule)
        if not removals:
            return self
        self._apply(
            allowed_after,
            changed_parts=[part for rule in removals for part in rule.parts],
        )
        return self

    def set_allowed(self, numbers):
        """Replace the whole available rule set in one incremental update."""
        target = set(numbers)
        for number in target:
            if self.table.get(number) is None:
                raise KeyError('unknown rule number: %r' % (number,))
        changed = []
        for number in target ^ self._allowed:
            rule = self.table.get(number)
            if rule is not None:
                changed.extend(rule.parts)
        if target == self._allowed:
            return self
        self._apply(target, changed_parts=changed)
        return self

    def _apply(self, allowed_after, changed_parts):
        self._history[self._version] = self._make_snapshot(self._version)
        old_segments = self._segments
        self._allowed = set(allowed_after)
        self._rule_refs = {
            number: self._rule_refs.get(number) or self.table.get(number)
            for number in self._allowed
        }
        affected = _affected_regions(changed_parts)
        self._segments = _recompute(self.allowed_rules, old_segments, affected)
        self._version += 1

    def _refresh_rules(self, old_rules, new_rules):
        """Recompile affected coverage after rules changed in place."""
        changed = [part for rule in old_rules + new_rules for part in rule.parts]
        if not changed:
            return
        overrides = {rule.number: rule for rule in old_rules}
        self._history[self._version] = self._make_snapshot(
            self._version, overrides=overrides
        )
        old_segments = self._segments
        affected = _affected_regions(changed)
        self._segments = _recompute(self.allowed_rules, old_segments, affected)
        self._version += 1

    # -- snapshots and outputs ---------------------------------------------
    @property
    def version(self):
        return self._version

    revision = version

    def _make_snapshot(self, version, overrides=None):
        rules = {}
        for number in self._allowed:
            if overrides is not None and number in overrides:
                rules[number] = overrides[number]
            else:
                rules[number] = self.table.get(number) or self._rule_refs[number]
        return LabelSnapshot(
            self.name,
            version,
            self._segments,
            self.allowed_numbers,
            rules,
        )

    def snapshot(self, version=None):
        """Return a :class:`LabelSnapshot`, current or from history."""
        if version is None or version == self._version:
            return self._make_snapshot(self._version)
        try:
            return self._history[version]
        except KeyError:
            raise KeyError('no snapshot for version %r' % (version,))

    def label_table(self, network=None, include_unlabeled=False):
        return self.snapshot().label_table(
            network=network, include_unlabeled=include_unlabeled
        )

    def evidence(self, network=None):
        return self.snapshot().evidence(network=network)

    provenance = evidence

    def lookup(self, address):
        return self.snapshot().lookup(address)

    def label_of(self, address):
        return self.snapshot().label_of(address)

    def rule_of(self, address):
        return self.snapshot().rule_of(address)

    def unlabeled(self, network=None):
        return self.snapshot().unlabeled(network=network)

    def diff(self, old=0, new=None, network=None):
        """Diff a historical and/or current version over an optional range."""
        if isinstance(old, LabelSnapshot):
            old_snapshot = old
        else:
            old_snapshot = self.snapshot(old)
        if new is None:
            new_snapshot = self.snapshot()
        elif isinstance(new, LabelSnapshot):
            new_snapshot = new
        else:
            new_snapshot = self.snapshot(new)
        return old_snapshot.diff(new_snapshot, network=network)

    def __repr__(self):
        return 'LabelReceiver(name=%r, version=%d, rules=%r)' % (
            self.name,
            self._version,
            self.allowed_numbers,
        )


class LabelTable(object):
    """A rule repository and the receivers whose labels it compiles."""

    def __init__(self, rules=()):
        self._rules = []
        self._by_number = {}
        self._receivers = {}
        for item in rules:
            self.add_rule(item)
    # -- rules -------------------------------------------------------------
    def add_rule(self, rule, *args):
        if args:
            rule = NetworkRule(rule, *args)
        else:
            rule = _rule_from(rule)
        if rule.number in self._by_number:
            raise ValueError('duplicate rule number: %r' % (rule.number,))
        rule._set_order(len(self._rules) + 1)
        self._rules.append(rule)
        self._by_number[rule.number] = rule
        return rule

    add = add_rule

    def get(self, number):
        return self._by_number.get(number)

    def remove_rule(self, number):
        rule = self._by_number.pop(number, None)
        if rule is None:
            return None
        self._rules.remove(rule)
        for receiver in self._receivers.values():
            if receiver.permits(number):
                receiver._apply(
                    set(receiver._allowed) - {number},
                    changed_parts=rule.parts,
                )
        return rule

    remove = remove_rule

    def replace_rule(self, number, cidr=None, source=None, label=None, signoff=None):
        """Replace a rule's fields while preserving its original number."""
        old = self._by_number.get(number)
        if old is None:
            raise KeyError('unknown rule number: %r' % (number,))
        new = old.replaced(
            cidr=old.cidr if cidr is None else cidr,
            source=old.source if source is None else source,
            label=old.label if label is None else label,
            signoff=old.signoff if signoff is None else signoff,
        )
        new._set_order(old.order)
        index = self._rules.index(old)
        self._rules[index] = new
        self._by_number[number] = new
        for receiver in self._receivers.values():
            if receiver.permits(number):
                receiver._refresh_rules([old], [new])
        return new

    @property
    def rules(self):
        return tuple(self._rules)

    def __iter__(self):
        return iter(self._rules)

    def __len__(self):
        return len(self._rules)

    @property
    def sources(self):
        return tuple(sorted({rule.source for rule in self._rules}))

    def rules_for_source(self, source):
        return [rule for rule in self._rules if rule.source == source]

    def rules_for_sources(self, sources):
        selected = set(sources)
        return [rule for rule in self._rules if rule.source in selected]

    # -- receivers ----------------------------------------------------------
    @property
    def receivers(self):
        return dict(self._receivers)

    def receiver(self, name, sources=None, allow=None, deny=None, rules=None, allowed=None):
        if name in self._receivers:
            if any(
                value is not None for value in (sources, allow, deny, rules, allowed)
            ):
                raise ValueError('receiver %r already exists' % (name,))
            return self._receivers[name]
        if rules is not None and allow is None:
            allow = rules
        receiver = LabelReceiver(
            self, name, sources=sources, allow=allow, deny=deny, allowed=allowed
        )
        self._receivers[name] = receiver
        return receiver

    def get_receiver(self, name):
        return self._receivers.get(name)

    def __repr__(self):
        return 'LabelTable(%d rule(s), %d receiver(s))' % (
            len(self._rules),
            len(self._receivers),
        )
