# -*- coding: utf-8 -*-
"""
    phpdiff
    ~~~~~~~

    Streaming, offset-aware inspection and auditable diffing of PHP
    serialized archives.

    The regular `phpserialize.loads` collapses every PHP array into a
    plain dict: duplicate keys are lost, integer and string forms of
    the same key are merged, physical order is gone and no byte
    positions survive.  This module keeps all of that.  It scans a
    serialized archive without disturbing the normal reader and
    records, for every array ("vehicle") inside one top-level PHP
    container:

    - the *physical items* in stream order, each with absolute byte
      spans (key span, value span, total span) that point back into
      the original archive,
    - the *effective business items* (PHP last-write-wins semantics),
    - *typed keys*, so `i:0;` and `s:1:"0";` are visible as two typed
      aliases of the same business key `0`,
    - a sha1 digest per item so every statement in a diff can be
      re-verified against the original bytes.

    Scanning is incremental: items are delivered one by one as they
    complete, inner arrays are "sealed" with their full byte span even
    while the enclosing container is still incomplete, and a truncated
    trailing item is reported as `INCOMPLETE` without blocking the
    arrays that already finished.  The scanner only buffers the
    in-flight item chain; bodies of superseded duplicate entries are
    dropped (their span and digest remain as evidence).

    On top of the scanner sits an auditable diff.  It distinguishes
    four states that a naive dict comparison conflates:

    - `moved`: an effective item left one array and appeared in
      another with the same business key and content (a move always
      links exactly one source item to at most one destination),
    - `added` / `removed` / `changed`: genuine business changes;
      changes keep the original key bytes as evidence,
    - `repositioned`: same business content, only the physical
      position or the typed key form changed,
    - duplicates: physical entries shadowed by a later entry with the
      same business key,
    - `incomplete`: the array's tail has not been received yet.

    A move is `CONFIRMED` only when both involved arrays are sealed in
    both archives; otherwise it stays `PENDING` and the old source
    item remains queryable.  `ArchiveDiff.apply` rebuilds an archive
    splicing the *original* item bytes of confirmed moves into the
    target array; pending moves are left untouched and independent
    arrays are delivered unchanged.

    Usage:

    >>> import phpdiff
    >>> old = b'a:2:{i:0;a:2:{i:0;i:1;i:1;i:2;}i:1;a:1:{i:0;i:9;}}'
    >>> new = b'a:2:{i:0;a:1:{i:0;i:1;}i:1;a:2:{i:0;i:9;i:1;i:2;}}'
    >>> diff = phpdiff.diff_archives(old, new)
    >>> diff.moves[0].status
    'confirmed'
    >>> diff.apply() == new
    True
"""
import hashlib
import re
from collections import OrderedDict

try:
    unicode
except NameError:
    unicode = str

__all__ = ('TypedKey', 'PhysicalItem', 'ContainerRecord', 'IncompleteItem',
           'ArchiveScanner', 'ArchiveScan', 'scan', 'Change', 'Move',
           'ArrayDiff', 'ArchiveDiff', 'diff_scans', 'diff_archives',
           'ITEM', 'SEALED', 'INCOMPLETE', 'CONFIRMED', 'PENDING',
           'BODY_DROPPED')

ITEM = 'item'
SEALED = 'sealed'
INCOMPLETE = 'incomplete'

CONFIRMED = 'confirmed'
PENDING = 'pending'

_int_key_re = re.compile(br'^(0|-?[1-9][0-9]*)$')
_INT64_MIN = -9223372036854775808
_INT64_MAX = 9223372036854775807


class _NeedMore(Exception):
    pass


class _DroppedBody(object):
    def __repr__(self):
        return '<body dropped>'


BODY_DROPPED = _DroppedBody()


def _php_business_key(raw):
    if isinstance(raw, unicode):
        raw = raw.encode('utf-8')
    if _int_key_re.match(raw):
        num = int(raw)
        if _INT64_MIN <= num <= _INT64_MAX:
            return num
    return raw


class TypedKey(object):
    """A PHP array key with its physical type preserved.  `typecode` is
    'i' or 's'; `value` is an int or a string.  Two typed keys can be
    aliases of the same business key (e.g. `i:0;` and `s:1:"0";`).
    """
    __slots__ = ('typecode', 'value')

    def __init__(self, typecode, value):
        self.typecode = typecode
        self.value = value

    @property
    def business(self):
        """The canonical PHP array key (numeric strings become ints)."""
        if self.typecode == 'i':
            return self.value
        return _php_business_key(self.value)

    def alias_of(self, other):
        return (isinstance(other, TypedKey) and self != other and
                self.business == other.business)

    def __eq__(self, other):
        return (isinstance(other, TypedKey) and
                self.typecode == other.typecode and
                self.value == other.value)

    def __ne__(self, other):
        return not self.__eq__(other)

    def __hash__(self):
        return hash((self.typecode, self.value))

    def __repr__(self):
        return '<TypedKey %s:%r>' % (self.typecode, self.value)


class PhysicalItem(object):
    """One physical key/value entry of a serialized array.  `span`,
    `key_span` and `value_span` are absolute (start, end) offsets into
    the original archive; `digest` is the sha1 hexdigest of the exact
    item bytes.  `value` holds the decoded scalar, the child
    `ContainerRecord`, or `BODY_DROPPED` once a later entry with the
    same business key superseded this one.
    """
    __slots__ = ('container', 'index', 'key', 'span', 'key_span',
                 'value_span', 'value', 'child', 'digest', 'superseded')

    def __init__(self, container, index, key, span, key_span, value_span,
                 value, child, digest):
        self.container = container
        self.index = index
        self.key = key
        self.span = span
        self.key_span = key_span
        self.value_span = value_span
        self.value = value
        self.child = child
        self.digest = digest
        self.superseded = False

    @property
    def business_key(self):
        return self.key.business

    def bytes(self, source):
        return source[self.span[0]:self.span[1]]

    def key_bytes(self, source):
        return source[self.key_span[0]:self.key_span[1]]

    def value_bytes(self, source):
        return source[self.value_span[0]:self.value_span[1]]

    def __repr__(self):
        return '<PhysicalItem %r at %d>' % (self.key, self.span[0])


class ContainerRecord(object):
    """A scanned PHP array or object.  `sealed` becomes True once the
    closing brace was parsed; at that point `span` is the complete
    physical boundary, even if the enclosing container is still
    incomplete.
    """
    __slots__ = ('kind', 'name', 'path', 'start', 'declared_count',
                 'count_span', 'parent', 'sealed', 'span', 'items',
                 'key_item', '_effective')

    def __init__(self, kind, name, path, start, declared_count,
                 count_span, parent):
        self.kind = kind
        self.name = name
        self.path = path
        self.start = start
        self.declared_count = declared_count
        self.count_span = count_span
        self.parent = parent
        self.sealed = False
        self.span = None
        self.items = []
        self.key_item = None
        self._effective = OrderedDict()

    @property
    def physical_items(self):
        return list(self.items)

    def effective_items(self):
        """Business view: business key -> last winning PhysicalItem."""
        return OrderedDict(self._effective)

    def duplicates(self):
        """Physical items shadowed by a later entry with the same key."""
        return [item for item in self.items if item.superseded]

    @property
    def complete(self):
        return self.sealed

    def bytes(self, source):
        return source[self.span[0]:self.span[1]]

    def __repr__(self):
        return '<ContainerRecord %s %r sealed=%r>' % (
            self.kind, self.path, self.sealed)


class IncompleteItem(object):
    """Marker for a truncated trailing item.  `offset` is where the
    unconsumed data starts, `partial` the received bytes of the
    in-flight item chain, `containers` the still unsealed arrays.
    """
    __slots__ = ('offset', 'partial', 'containers')

    def __init__(self, offset, partial, containers):
        self.offset = offset
        self.partial = partial
        self.containers = containers

    def __repr__(self):
        return '<IncompleteItem at %d (%d bytes)>' % (
            self.offset, len(self.partial))


class ArchiveScanner(object):
    """Incremental scanner for one PHP serialized value.  Feed chunks
    with `feed`; each call returns a list of events:

    - `(ITEM, item, data)`: a physical item completed; `data` is a
      copy of its exact bytes, delivered independently of any content
      that has not been received yet,
    - `(SEALED, record)`: an array/object closed; its byte span is
      final even if the enclosing container is still open,
    - `(INCOMPLETE, info)`: emitted by `close` when a truncated
      trailing item remains.

    Only the in-flight item chain is buffered (`buffered` bytes);
    completed items are dropped from the buffer, and superseded
    duplicate entries lose their decoded body (span and digest stay).
    """

    def __init__(self, charset='utf-8', errors='strict',
                 decode_strings=False):
        self.charset = charset
        self.errors = errors
        self.decode_strings = decode_strings
        self._buf = bytearray()
        self._pos = 0
        self._base = 0
        self._stack = []
        self._top_seen = False
        self._finished = False
        self._closed = False
        self.top = None
        self.containers = []

    @property
    def buffered(self):
        return len(self._buf)

    def feed(self, chunk):
        if self._closed:
            raise ValueError('scanner is closed')
        if chunk:
            if isinstance(chunk, unicode):
                chunk = chunk.encode(self.charset, self.errors)
            self._buf += chunk
        events = []
        try:
            self._pump(events)
        except _NeedMore:
            pass
        self._collect()
        return events

    def close(self):
        events = []
        if not self._finished and not self._closed:
            if self._buf or self._stack or not self._top_seen:
                events.append((INCOMPLETE, IncompleteItem(
                    self._base + self._pos, bytes(self._buf),
                    [ctx['record'] for ctx in self._stack])))
        self._closed = True
        return events

    def _collect(self):
        if self._stack and self._stack[0]['key_span'] is not None:
            retain = self._stack[0]['key_span'][0]
        else:
            retain = self._base + self._pos
        drop = retain - self._base
        if drop > 0:
            del self._buf[:drop]
            self._base += drop
            self._pos -= drop

    def _need(self, pos, count):
        if pos + count > len(self._buf):
            raise _NeedMore

    def _expect(self, pos, token):
        self._need(pos, len(token))
        got = bytes(self._buf[pos:pos + len(token)])
        if got != token:
            raise ValueError('failed expectation, expected %r got %r'
                             % (token, got))
        return pos + len(token)

    def _read_until(self, pos, delim):
        idx = self._buf.find(delim, pos)
        if idx < 0:
            raise _NeedMore
        return bytes(self._buf[pos:idx]), idx + 1

    def _parse_string(self, pos):
        self._expect(pos, b's:')
        lenraw, pos = self._read_until(pos + 2, b':')
        length = int(lenraw)
        pos = self._expect(pos, b'"')
        self._need(pos, length)
        data = bytes(self._buf[pos:pos + length])
        pos += length
        pos = self._expect(pos, b'";')
        if self.decode_strings:
            data = data.decode(self.charset, self.errors)
        return data, pos

    def _parse_key(self, pos):
        self._need(pos, 1)
        t = bytes(self._buf[pos:pos + 1]).lower()
        if t == b'i':
            self._expect(pos + 1, b':')
            data, pos = self._read_until(pos + 2, b';')
            return 'i', int(data), pos
        if t == b's':
            data, pos = self._parse_string(pos)
            return 's', data, pos
        raise ValueError('unexpected key opcode %r' % t)

    def _parse_value(self, pos):
        self._need(pos, 1)
        t = bytes(self._buf[pos:pos + 1]).lower()
        if t == b'n':
            self._expect(pos + 1, b';')
            return ('scalar', None, pos + 2)
        if t in (b'i', b'd', b'b'):
            self._expect(pos + 1, b':')
            data, end = self._read_until(pos + 2, b';')
            if t == b'i':
                return ('scalar', int(data), end)
            if t == b'd':
                return ('scalar', float(data), end)
            return ('scalar', int(data) != 0, end)
        if t == b's':
            data, end = self._parse_string(pos)
            return ('scalar', data, end)
        if t == b'a':
            self._expect(pos + 1, b':')
            cnt, end = self._read_until(pos + 2, b':')
            count_span = (self._base + pos + 2, self._base + end - 1)
            end = self._expect(end, b'{')
            return ('container', 'a', None, int(cnt), count_span, end)
        if t == b'o':
            self._expect(pos + 1, b':')
            nl, end = self._read_until(pos + 2, b':')
            name_length = int(nl)
            end = self._expect(end, b'"')
            self._need(end, name_length)
            name = bytes(self._buf[end:end + name_length])
            end += name_length
            end = self._expect(end, b'":')
            cnt, end = self._read_until(end, b':')
            end = self._expect(end, b'{')
            if self.decode_strings:
                name = name.decode(self.charset, self.errors)
            return ('container', 'O', name, int(cnt), None, end)
        raise ValueError('unexpected opcode %r' % t)

    def _open_container(self, parsed, start, parent, path):
        _, kind, name, count, count_span, _ = parsed
        record = ContainerRecord(kind, name, path, self._base + start,
                                 count, count_span, parent)
        self.containers.append(record)
        self._stack.append({'record': record, 'expecting_key': True,
                            'key': None, 'key_span': None, 'values': 0})
        return record

    def _complete_value(self, value, vstart, vend, events, child):
        if not self._stack:
            self._finished = True
            return
        ctx = self._stack[-1]
        record = ctx['record']
        key_span = ctx['key_span']
        raw = bytes(self._buf[key_span[0] - self._base:
                              vend - self._base])
        item = PhysicalItem(record, len(record.items), ctx['key'],
                            (key_span[0], vend), key_span,
                            (vstart, vend), value, child,
                            hashlib.sha1(raw).hexdigest())
        business = ctx['key'].business
        previous = record._effective.get(business)
        if previous is not None:
            previous.superseded = True
            if previous.child is None:
                previous.value = BODY_DROPPED
        record._effective[business] = item
        record.items.append(item)
        if child is not None:
            child.key_item = item
        ctx['key'] = None
        ctx['key_span'] = None
        ctx['expecting_key'] = True
        ctx['values'] += 1
        events.append((ITEM, item, raw))

    def _pump(self, events):
        while not self._finished:
            if not self._stack:
                if self._top_seen:
                    self._finished = True
                    break
                parsed = self._parse_value(self._pos)
                if parsed[0] == 'scalar':
                    self._pos = parsed[2]
                    self.top = parsed[1]
                    self._finished = True
                else:
                    self.top = self._open_container(
                        parsed, self._pos, None, ())
                    self._pos = parsed[5]
                self._top_seen = True
                continue
            ctx = self._stack[-1]
            record = ctx['record']
            if ctx['values'] >= record.declared_count:
                self._expect(self._pos, b'}')
                record.span = (record.start, self._base + self._pos + 1)
                record.sealed = True
                self._pos += 1
                self._stack.pop()
                events.append((SEALED, record))
                self._complete_value(record, record.start, record.span[1],
                                     events, record)
                continue
            if ctx['expecting_key']:
                start = self._pos
                typecode, value, end = self._parse_key(start)
                ctx['key'] = TypedKey(typecode, value)
                ctx['key_span'] = (self._base + start, self._base + end)
                ctx['expecting_key'] = False
                self._pos = end
                continue
            start = self._pos
            parsed = self._parse_value(start)
            if parsed[0] == 'scalar':
                self._complete_value(parsed[1], self._base + start,
                                     self._base + parsed[2], events, None)
                self._pos = parsed[2]
            else:
                path = record.path + (ctx['key'].business,)
                self._open_container(parsed, start, record, path)
                self._pos = parsed[5]


class ArchiveScan(object):
    """Result of `scan`: the parsed `top` value, all `containers` in
    creation order, the emitted `events` and any `incomplete_items`.
    `source` is the original archive bytes, so every item stays
    traceable via its spans.
    """

    def __init__(self, source, scanner, events):
        self.source = source
        self.top = scanner.top
        self.containers = scanner.containers
        self.events = events
        self.incomplete_items = [e[1] for e in events
                                 if e[0] == INCOMPLETE]

    @property
    def complete(self):
        return not self.incomplete_items

    @property
    def sealed_containers(self):
        return [c for c in self.containers if c.sealed]

    def vehicle_map(self):
        return OrderedDict((c.path, c) for c in self.containers)


def scan(data, charset='utf-8', errors='strict', decode_strings=False):
    """Scan one serialized archive in a single shot.  A truncated tail
    does not block the arrays that already completed; they are
    reported sealed and the remainder as `incomplete_items`."""
    if isinstance(data, unicode):
        data = data.encode(charset, errors)
    scanner = ArchiveScanner(charset, errors, decode_strings)
    events = scanner.feed(data)
    events.extend(scanner.close())
    return ArchiveScan(data, scanner, events)


def _signature(item):
    child = item.child
    if child is not None:
        entries = [(key, _signature(sub)) for key, sub in
                   child.effective_items().items()]
        entries.sort(key=lambda entry: repr(entry[0]))
        return ('c', tuple(entries))
    if item.value is BODY_DROPPED:
        return ('x', item.digest)
    return ('v', item.value)


def _check_item(item, source):
    return (hashlib.sha1(item.bytes(source)).hexdigest()
            == item.digest)


class Change(object):
    """A genuine business change: the effective value of a key was
    replaced.  The old item keeps the original key bytes as evidence.
    """
    __slots__ = ('old_item', 'new_item')

    def __init__(self, old_item, new_item):
        self.old_item = old_item
        self.new_item = new_item

    def old_key_evidence(self, source):
        return self.old_item.key_bytes(source), self.old_item.digest

    def __repr__(self):
        return '<Change %r>' % (self.old_item.key,)


class Move(object):
    """One item relocated between two arrays.  `item` is the original
    physical entry in `source`, `new_item` its counterpart in the new
    archive's `target` array.  `status` is CONFIRMED only when both
    arrays are sealed in both archives, otherwise PENDING.
    """
    __slots__ = ('key', 'item', 'source', 'target', 'new_item', 'status')

    def __init__(self, key, item, source, target, new_item, status):
        self.key = key
        self.item = item
        self.source = source
        self.target = target
        self.new_item = new_item
        self.status = status

    @property
    def confirmed(self):
        return self.status == CONFIRMED

    def __repr__(self):
        return '<Move %r %r -> %r (%s)>' % (
            self.key, self.source.path, self.target.path, self.status)


class ArrayDiff(object):
    """Per-array diff between two matched container records."""

    def __init__(self, path, old, new):
        self.path = path
        self.old = old
        self.new = new
        self.added = []
        self.removed = []
        self.changed = []
        self.repositioned = []
        self.moved_in = []
        self.moved_out = []
        self.duplicate_changes = []

    @property
    def incomplete(self):
        return not (self.old.sealed and self.new.sealed)

    @property
    def has_changes(self):
        return bool(self.added or self.removed or self.changed or
                    self.repositioned or self.moved_in or
                    self.moved_out or self.duplicate_changes)

    def __repr__(self):
        return '<ArrayDiff %r>' % (self.path,)


def _diff_duplicates(old_rec, new_rec):
    remaining = list(old_rec.duplicates())
    result = []
    for new_item in new_rec.duplicates():
        match = None
        for old_item in remaining:
            if (old_item.key.business == new_item.key.business and
                    _signature(old_item) == _signature(new_item)):
                match = old_item
                break
        if match is not None:
            remaining.remove(match)
            result.append(('kept', match, new_item))
        else:
            result.append(('new', None, new_item))
    for old_item in remaining:
        result.append(('dropped', old_item, None))
    return result


class ArchiveDiff(object):
    """Auditable difference between two scanned archives.  All item
    references carry spans and digests, so `verify` can re-check every
    statement against the original bytes."""

    def __init__(self, old_scan, new_scan, arrays, moves,
                 added_vehicles, removed_vehicles):
        self.old_scan = old_scan
        self.new_scan = new_scan
        self.arrays = arrays
        self.moves = moves
        self.added_vehicles = added_vehicles
        self.removed_vehicles = removed_vehicles
        self.scalar_change = None
        if not (isinstance(old_scan.top, ContainerRecord) and
                isinstance(new_scan.top, ContainerRecord)):
            if old_scan.top != new_scan.top:
                self.scalar_change = (old_scan.top, new_scan.top)

    @property
    def confirmed_moves(self):
        return [m for m in self.moves if m.status == CONFIRMED]

    @property
    def pending_moves(self):
        return [m for m in self.moves if m.status == PENDING]

    @property
    def incomplete(self):
        return any(d.incomplete for d in self.arrays)

    def array_diff(self, path):
        for d in self.arrays:
            if d.path == path:
                return d

    def verify(self, old_source=None, new_source=None):
        """Re-check every item digest referenced by this diff against
        the original archives.  Returns True when all evidence holds.
        """
        if old_source is None:
            old_source = self.old_scan.source
        if new_source is None:
            new_source = self.new_scan.source
        ok = True
        for d in self.arrays:
            for item in d.added:
                ok &= _check_item(item, new_source)
            for item in d.removed:
                ok &= _check_item(item, old_source)
            for change in d.changed:
                ok &= _check_item(change.old_item, old_source)
                ok &= _check_item(change.new_item, new_source)
            for old_item, new_item in d.repositioned:
                ok &= _check_item(old_item, old_source)
                ok &= _check_item(new_item, new_source)
            for _, old_item, new_item in d.duplicate_changes:
                if old_item is not None:
                    ok &= _check_item(old_item, old_source)
                if new_item is not None:
                    ok &= _check_item(new_item, new_source)
        for mv in self.moves:
            ok &= _check_item(mv.item, old_source)
            ok &= _check_item(mv.new_item, new_source)
        return bool(ok)

    def apply(self, old_source=None):
        """Rebuild the old archive with every confirmed move spliced
        in: the original item bytes are relocated into the target
        array and the entry counts are fixed up.  Pending moves are
        left untouched; independent arrays are copied verbatim.
        """
        if old_source is None:
            old_source = self.old_scan.source
        top = self.old_scan.top
        if not isinstance(top, ContainerRecord):
            return old_source
        confirmed = self.confirmed_moves
        if not confirmed:
            return old_source
        removals = {}
        additions = {}
        affected = set()
        for mv in confirmed:
            removals.setdefault(id(mv.source), set()).add(mv.item.index)
            additions.setdefault(id(mv.target), []).append(mv)
            for record in (mv.source, mv.target):
                while record is not None and id(record) not in affected:
                    affected.add(id(record))
                    record = record.parent

        def rebuild(record):
            if id(record) not in affected:
                return record.bytes(old_source)
            rems = removals.get(id(record), set())
            adds = additions.get(id(record), [])
            out = []
            for item in record.items:
                if item.index in rems:
                    continue
                child = item.child
                if child is not None and id(child) in affected:
                    out.append(item.key_bytes(old_source))
                    out.append(rebuild(child))
                else:
                    out.append(item.bytes(old_source))
            for mv in adds:
                out.append(mv.item.bytes(old_source))
            count = len(record.items) - len(rems) + len(adds)
            if record.kind == 'O':
                name = record.name
                if isinstance(name, unicode):
                    name = name.encode('utf-8')
                header = b'O:%d:"%s":%d:{' % (len(name), name, count)
            else:
                header = b'a:%d:{' % count
            return header + b''.join(out) + b'}'

        return rebuild(top)


def diff_scans(old_scan, new_scan):
    """Diff two `ArchiveScan` results.  Arrays are matched by their
    business-key path inside the shared top-level container."""
    old_map = old_scan.vehicle_map()
    new_map = new_scan.vehicle_map()
    arrays = []
    removals = []
    additions = []
    for path, old_rec in old_map.items():
        new_rec = new_map.get(path)
        if new_rec is None:
            continue
        d = ArrayDiff(path, old_rec, new_rec)
        arrays.append(d)
        old_eff = old_rec.effective_items()
        new_eff = new_rec.effective_items()
        for business, old_item in old_eff.items():
            new_item = new_eff.get(business)
            if new_item is None:
                removals.append((path, business, old_item, d))
            elif _signature(old_item) != _signature(new_item):
                d.changed.append(Change(old_item, new_item))
            elif (old_item.index != new_item.index or
                    old_item.key != new_item.key):
                d.repositioned.append((old_item, new_item))
        for business, new_item in new_eff.items():
            if business not in old_eff:
                additions.append((path, business, new_item, d))
        d.duplicate_changes = _diff_duplicates(old_rec, new_rec)
    moves = []
    used_removals = set()
    for apath, business, new_item, adiff in additions:
        match = None
        for idx, (rpath, rbusiness, old_item, rdiff) in \
                enumerate(removals):
            if (idx in used_removals or rbusiness != business or
                    rpath == apath):
                continue
            if _signature(old_item) == _signature(new_item):
                match = idx
                break
        if match is None:
            adiff.added.append(new_item)
            continue
        used_removals.add(match)
        rpath, _, old_item, rdiff = removals[match]
        sealed = (old_map[rpath].sealed and old_map[apath].sealed and
                  new_map[rpath].sealed and new_map[apath].sealed)
        mv = Move(business, old_item, old_map[rpath], old_map[apath],
                  new_item, CONFIRMED if sealed else PENDING)
        moves.append(mv)
        rdiff.moved_out.append(mv)
        adiff.moved_in.append(mv)
    for idx, (rpath, business, old_item, rdiff) in enumerate(removals):
        if idx not in used_removals:
            rdiff.removed.append(old_item)
    added_vehicles = [rec for path, rec in new_map.items()
                      if path not in old_map]
    removed_vehicles = [rec for path, rec in old_map.items()
                        if path not in new_map]
    return ArchiveDiff(old_scan, new_scan, arrays, moves,
                       added_vehicles, removed_vehicles)


def diff_archives(old, new, charset='utf-8', errors='strict',
                  decode_strings=False):
    """Scan and diff two serialized archives (bytes or ArchiveScan)."""
    if not isinstance(old, ArchiveScan):
        old = scan(old, charset, errors, decode_strings)
    if not isinstance(new, ArchiveScan):
        new = scan(new, charset, errors, decode_strings)
    return diff_scans(old, new)
