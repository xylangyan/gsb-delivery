#!python
# -*- coding: utf-8 -*-
"""Offline backfill of late records into CBOR catalogs.

Public entry point: :func:`backfill`.

Inputs are original catalog bytes, append requests, signed byte ranges and
approved numbered zero-tail reservations.  The function returns a
:class:`BackfillResult`: on success it carries the complete new bytes of
every original file and the chosen trim list; on failure nothing is
published and the affected signed references and reservation numbers are
reported.

Original values, their order and all untouched content bytes are preserved.
Only requested array headers/appended values and requested reservation byte
strings are rewritten, always with this library's shortest header.  Only
definite-length arrays and byte strings are handled.
"""

from __future__ import absolute_import

from .cbor import _encode_type_num, dumps, loads

_UINT_WIDTHS = {24: 1, 25: 2, 26: 4, 27: 8}
_MAX_DEPTH = 100


class BackfillError(Exception):
    """Malformed input, as opposed to a well-formed but rejected batch."""


class RawCBOR(object):
    """A legal CBOR value supplied by the caller as its encoded bytes."""

    def __init__(self, data):
        self.data = bytes(data)


class Catalog(object):
    """An original catalog: opaque file number plus raw CBOR bytes."""

    def __init__(self, file_id, data):
        self.file_id = file_id
        self.data = bytes(data)


class Append(object):
    """Append values to the array at ``path`` in ``file_id``.

    ``path`` is a sequence of array indexes and/or map keys from the root.
    """

    def __init__(self, file_id, path, values=None, value=None):
        self.file_id = file_id
        self.path = tuple(path)
        if values is None:
            values = () if value is None else (value,)
        self.values = list(values)


class SignedRange(object):
    """A signed reference: file number, byte start and byte length."""

    def __init__(self, file_id, offset, length, value=None):
        self.file_id = file_id
        self.offset = int(offset)
        self.length = int(length)
        self.value = value


class ReservationOccurrence(object):
    """One copy of a numbered reservation byte string."""

    def __init__(self, file_id, offset, length):
        self.file_id = file_id
        self.offset = int(offset)
        self.length = int(length)


class Reservation(object):
    """A reservation number, its approved trim budget and its copies."""

    def __init__(self, reservation_id, max_trim, occurrences):
        self.reservation_id = reservation_id
        self.max_trim = int(max_trim)
        self.occurrences = list(occurrences)


class TrimDecision(object):
    def __init__(self, reservation_id, amount):
        self.reservation_id = reservation_id
        self.amount = amount

    def __repr__(self):
        return "TrimDecision({0!r}, {1!r})".format(
            self.reservation_id, self.amount)

    def as_dict(self):
        return {"reservation_id": self.reservation_id, "trim": self.amount}


class ReferenceFailure(object):
    """A signed reference that could not be preserved."""

    def __init__(self, file_id, offset, length, reason):
        self.file_id = file_id
        self.offset = offset
        self.length = length
        self.reason = reason

    def as_dict(self):
        return {
            "file_id": self.file_id,
            "offset": self.offset,
            "length": self.length,
            "reason": self.reason,
        }


class BackfillResult(object):
    """Outcome of one batch.

    ``files`` maps every original file number to its complete new bytes.  On
    rejection ``files`` is empty, ``references`` lists the affected signed
    references and ``reservation_ids`` the affected reservation numbers.
    """

    def __init__(self, published, files=None, trims=None, references=None,
                 reservation_ids=None, reason=None, plans=None):
        self.published = bool(published)
        self.files = dict(files or {})
        self.trims = list(trims or [])
        self.references = list(references or [])
        self.reservation_ids = list(reservation_ids or [])
        self.reason = reason
        self.plans = list(plans or [])

    def __bool__(self):
        return self.published

    __nonzero__ = __bool__

    def as_dict(self):
        return {
            "published": self.published,
            "trims": [t.as_dict() for t in self.trims],
            "references": [r.as_dict() for r in self.references],
            "reservation_ids": self.reservation_ids,
            "reason": self.reason,
        }


class _Node(object):
    """A parsed CBOR value with its exact byte span in the original."""

    __slots__ = ("major", "start", "header_end", "end", "length",
                 "children", "map_items", "aux")

    def __init__(self, major, start, header_end, end, length=None,
                 children=None, map_items=None, aux=None):
        self.major = major
        self.start = start
        self.header_end = header_end
        self.end = end
        self.length = length
        self.children = children
        self.map_items = map_items
        self.aux = aux


def _read_argument(data, pos, info):
    if info <= 23:
        return info, pos
    width = _UINT_WIDTHS.get(info)
    if width is None:
        raise BackfillError("indefinite-length CBOR is not supported")
    end = pos + width
    if end > len(data):
        raise BackfillError("truncated CBOR argument")
    return int.from_bytes(data[pos:end], "big"), end


def _parse_node(data, pos, depth=0):
    if depth > _MAX_DEPTH:
        raise BackfillError("CBOR nesting is too deep")
    if pos >= len(data):
        raise BackfillError("truncated CBOR value")

    initial = data[pos]
    major = initial >> 5
    info = initial & 0x1F
    start = pos
    pos += 1

    if major in (0, 1):
        aux, pos = _read_argument(data, pos, info)
        return _Node(major, start, pos, pos, aux=aux)

    if major in (2, 3):
        length, pos = _read_argument(data, pos, info)
        end = pos + length
        if end > len(data):
            raise BackfillError("truncated CBOR string")
        return _Node(major, start, pos, end, length=length)

    if major == 4:
        length, pos = _read_argument(data, pos, info)
        header_end = pos
        children = []
        for _ in range(length):
            child = _parse_node(data, pos, depth + 1)
            children.append(child)
            pos = child.end
        return _Node(major, start, header_end, pos, length=length,
                     children=children)

    if major == 5:
        length, pos = _read_argument(data, pos, info)
        header_end = pos
        items = []
        for _ in range(length):
            key = _parse_node(data, pos, depth + 1)
            pos = key.end
            value = _parse_node(data, pos, depth + 1)
            pos = value.end
            items.append((key, value))
        return _Node(major, start, header_end, pos, length=length,
                     map_items=items)

    if major == 6:
        tag, pos = _read_argument(data, pos, info)
        header_end = pos
        child = _parse_node(data, pos, depth + 1)
        return _Node(major, start, header_end, child.end,
                     children=[child], aux=tag)

    if major == 7:
        if info <= 23:
            return _Node(major, start, pos, pos, aux=info)
        if info == 24:
            end = pos + 1
        elif info == 25:
            end = pos + 2
        elif info == 26:
            end = pos + 4
        elif info == 27:
            end = pos + 8
        else:
            raise BackfillError("unsupported CBOR simple value")
        if end > len(data):
            raise BackfillError("truncated CBOR simple value")
        return _Node(major, start, end, end, aux=info)

    raise BackfillError("unknown CBOR major type")


def _parse_exact(data):
    node = _parse_node(data, 0)
    if node.end != len(data):
        raise BackfillError("trailing bytes after CBOR value")
    return node


def _key_matches(data, key_node, wanted):
    if key_node.major == 3:
        try:
            return data[key_node.header_end:key_node.end].decode(
                "utf8") == wanted
        except UnicodeDecodeError:
            return False
    if key_node.major in (0, 1):
        return loads(data[key_node.start:key_node.end]) == wanted
    return False


def _resolve_path(data, root, path):
    node = root
    for part in path:
        if node.major == 4:
            if isinstance(part, bool) or not isinstance(part, int):
                raise BackfillError("array path component must be an integer")
            if part < 0 or part >= len(node.children):
                raise BackfillError("array path index out of range")
            node = node.children[part]
        elif node.major == 5:
            found = None
            for key, value in node.map_items:
                if _key_matches(data, key, part):
                    found = value
                    break
            if found is None:
                raise BackfillError("map path key not found")
            node = found
        elif node.major == 6 and len(node.children) == 1:
            node = node.children[0]
        else:
            raise BackfillError("path does not lead to a container")
    return node


def _header(major, length):
    return _encode_type_num(major << 5, length)


def _render(value):
    if isinstance(value, RawCBOR):
        blob = b"" + value.data
        _parse_exact(blob)
        return blob
    return dumps(value)




def _make_catalogs(catalogs):
    if isinstance(catalogs, dict):
        return [Catalog(fid, data) for fid, data in catalogs.items()]
    out = []
    for item in catalogs:
        if isinstance(item, Catalog):
            out.append(item)
        elif isinstance(item, dict):
            out.append(Catalog(item["file_id"], item["data"]))
        elif isinstance(item, (tuple, list)) and len(item) == 2:
            out.append(Catalog(item[0], item[1]))
        else:
            raise BackfillError("bad catalog entry: {0!r}".format(item))
    return out


def _field(item, name, default=None):
    if isinstance(item, dict):
        return item.get(name, default)
    return getattr(item, name, default)


def _make_appends(appends):
    out = []
    for item in appends or ():
        if not isinstance(item, Append):
            path = _field(item, "path")
            if path is None:
                raise BackfillError("append is missing a target path")
            item = Append(_field(item, "file_id"), path,
                          values=_field(item, "values"),
                          value=_field(item, "value"))
        out.append(item)
    return out


def _make_ranges(ranges):
    out = []
    for item in ranges or ():
        if not isinstance(item, SignedRange):
            item = SignedRange(_field(item, "file_id"),
                               _field(item, "offset"),
                               _field(item, "length"),
                               _field(item, "value"))
        out.append(item)
    return out


def _make_reservations(reservations):
    out = []
    seen = set()
    for item in reservations or ():
        if not isinstance(item, Reservation):
            occurrences = []
            for occ in _field(item, "occurrences", ()) or ():
                if not isinstance(occ, ReservationOccurrence):
                    occ = ReservationOccurrence(_field(occ, "file_id"),
                                                _field(occ, "offset"),
                                                _field(occ, "length"))
                occurrences.append(occ)
            item = Reservation(
                _field(item, "reservation_id", _field(item, "id")),
                _field(item, "max_trim"), occurrences)
        if item.reservation_id in seen:
            raise BackfillError(
                "duplicate reservation number {0!r}".format(
                    item.reservation_id))
        seen.add(item.reservation_id)
        out.append(item)
    return out


class _Occurrence(object):
    """One validated reservation copy in one catalog."""

    __slots__ = ("rid", "file_id", "offset", "length", "end",
                 "old_header_len", "payload_len", "zeros", "body")

    def __init__(self, rid, occurrence, node, data):
        self.rid = rid
        self.file_id = occurrence.file_id
        self.offset = occurrence.offset
        self.length = occurrence.length
        self.end = occurrence.offset + occurrence.length
        self.old_header_len = node.header_end - node.start
        self.body = data[occurrence.offset + node.header_end:
                         occurrence.offset + node.end]
        self.payload_len = len(self.body)
        zeros = 0
        while zeros < self.payload_len and self.body[-1 - zeros] == 0:
            zeros += 1
        self.zeros = zeros

    def shifts(self, trim):
        """Bytes this copy loses from everything that follows it."""
        if trim == 0:
            return 0
        keep = self.payload_len - trim
        return trim + self.old_header_len - len(_header(2, keep))

    def replacement(self, trim):
        """Exact bytes replacing this copy after trimming ``trim`` zeros."""
        if trim == 0:
            return None
        keep = self.payload_len - trim
        return _header(2, keep) + self.body[:keep]


class _Anchor(object):
    """A signed range and the movement its start must absorb."""

    __slots__ = ("rng", "original", "required", "members")

    def __init__(self, rng, original):
        self.rng = rng
        self.original = original
        self.required = 0
        self.members = []

    @property
    def start(self):
        return self.rng.offset

    @property
    def end(self):
        return self.rng.offset + self.rng.length


class _File(object):
    def __init__(self, catalog):
        self.catalog = catalog
        self.file_id = catalog.file_id
        self.data = catalog.data
        self.root = None
        self.ops = []
        self.fixed_events = []
        self.anchors = []
        self.occurrences = []
        self.faults = []


def _overlaps_op(start, end, anchor):
    a = anchor.start
    b = anchor.end
    if start == end:
        return a < start <= b
    return max(start, a) < min(end, b)



def _build_file(catalog, file_appends, ranges, reservations):
    f = _File(catalog)
    f.root = _parse_exact(catalog.data)
    data = catalog.data

    grouped = {}
    for sequence, app in enumerate(file_appends):
        node = _resolve_path(data, f.root, app.path)
        if node.major != 4:
            raise BackfillError(
                "append target {0!r} is not an array".format(app.path))
        key = (node.start, node.end)
        if key not in grouped:
            grouped[key] = {"node": node, "values": [],
                            "depth": len(app.path), "sequence": sequence}
        group = grouped[key]
        group["depth"] = min(group["depth"], len(app.path))
        group["sequence"] = min(group["sequence"], sequence)
        for value in app.values:
            group["values"].append(_render(value))

    for group in grouped.values():
        node = group["node"]
        count = len(group["values"])
        new_header = _header(4, node.length + count)
        old_header_len = node.header_end - node.start
        if count and new_header != data[node.start:node.header_end]:
            f.ops.append((node.start, node.header_end, new_header,
                          group["depth"], group["sequence"]))
            f.fixed_events.append(
                (node.header_end,
                 len(new_header) - (node.header_end - node.start)))
        if count:
            blob = b"".join(group["values"])
            f.ops.append((node.end, node.end, blob,
                          group["depth"], group["sequence"]))
            f.fixed_events.append((node.end, len(blob)))

    for rng in ranges:
        if rng.offset < 0 or rng.length < 0:
            raise BackfillError("negative signed range")
        end = rng.offset + rng.length
        if end > len(data):
            raise BackfillError("signed range outside catalog")
        try:
            node = _parse_exact(data[rng.offset:end])
        except BackfillError:
            # A signed fragment need not be a standalone CBOR value, but its
            # bytes still must stay exactly where they are.
            node = None
        original = data[rng.offset:end]
        if rng.value is not None:
            try:
                decoded = loads(original)
            except Exception:
                raise BackfillError("signed value does not decode")
            if decoded != rng.value:
                raise BackfillError("signed value does not match its bytes")
        f.anchors.append(_Anchor(rng, original))

    for res in reservations:
        for occurrence in res.occurrences:
            if occurrence.file_id != f.file_id:
                continue
            if occurrence.offset < 0 or occurrence.length < 0:
                raise BackfillError("negative reservation range")
            end = occurrence.offset + occurrence.length
            if end > len(data):
                raise BackfillError("reservation range outside catalog")
            try:
                node = _parse_exact(data[occurrence.offset:end])
            except BackfillError:
                node = None
            if node is not None and node.major == 2:
                f.occurrences.append(
                    _Occurrence(res.reservation_id, occurrence, node, data))
                continue
            # A declared copy that cannot be read as one byte string still
            # constrains the shared trim value: it may not be rewritten.
            f.occurrences.append(_Occurrence(
                res.reservation_id, occurrence,
                _Node(2, occurrence.offset, occurrence.offset,
                      occurrence.offset, length=0), data))

    for anchor in f.anchors:
        anchor.required = sum(delta for pos, delta in f.fixed_events
                              if pos <= anchor.start)
        anchor.members = [occ for occ in f.occurrences
                          if occ.end <= anchor.start]

    # Every changed byte range must stay out of every signed range, and a
    # rewritten header may not sit at a signed range's start.
    for start, end, blob, depth, sequence in f.ops:
        for anchor in f.anchors:
            if _overlaps_op(start, end, anchor):
                f.faults.append((anchor, None))
            elif start != end and anchor.start == start:
                f.faults.append((anchor, None))
    for occ in f.occurrences:
        for anchor in f.anchors:
            if _overlaps_op(occ.offset, occ.end, anchor):
                f.faults.append((anchor, occ.rid))
        for other in f.occurrences:
            if other is occ:
                continue
            if max(occ.offset, other.offset) < min(occ.end, other.end):
                f.faults.append((None, occ.rid))
    return f


def _render_file(data, ops):
    """Splice edits into ``data`` without touching any unedited byte."""
    replacements = {}
    insertions = {}
    for start, end, blob, depth, sequence in ops:
        if start == end:
            insertions.setdefault(start, []).append((-depth, sequence, blob))
        else:
            if start > end:
                raise BackfillError("inverted edit range")
            if start in replacements:
                raise BackfillError("overlapping edits")
            replacements[start] = (end, blob)

    ordered = sorted(replacements.items())
    for index in range(1, len(ordered)):
        prev_start, (prev_end, _blob) = ordered[index - 1]
        start, (_end, _blob2) = ordered[index]
        if start < prev_end:
            raise BackfillError("overlapping edits")

    for pos in insertions:
        for start, (end, _blob) in replacements.items():
            if start < pos < end:
                raise BackfillError("insertion inside a replaced range")

    points = sorted(set(replacements) | set(insertions) | {len(data)})
    out = []
    pos = 0
    for point in points:
        if point > pos:
            out.append(data[pos:point])
        if point in insertions:
            for depth, sequence, blob in sorted(insertions[point]):
                out.append(blob)
        if point in replacements:
            end, blob = replacements[point]
            out.append(blob)
            pos = end
        else:
            pos = point
    if len(data) > pos:
        out.append(data[pos:])
    return b"".join(out)


def _check_layout(old, new, f, trims):
    """Re-read every signed range at its original file/start/length."""
    failures = []
    for anchor in f.anchors:
        start = anchor.start
        end = anchor.end
        if end > len(new):
            failures.append((anchor, "range outside new file"))
            continue
        moved = new[start:end]
        if moved != anchor.original:
            failures.append((anchor, "signed range changed"))
    return failures



def _reservation_slices(f, trims):
    """Yield (occurrence, replacement) for every copy being trimmed."""
    for occ in f.occurrences:
        trim = trims.get(occ.rid, 0)
        if trim:
            yield occ, occ.replacement(trim)


def _solve(files, reservations, trim_order):
    """Pick one trim per reservation id shared by all its copies.

    Objective: fewest zeros trimmed in total, then lexicographically smallest
    trim sequence in reservation input order.
    """
    occurrences = {}
    for f in files:
        for occ in f.occurrences:
            occurrences.setdefault(occ.rid, []).append(occ)

    limits = {}
    for res in reservations:
        rid = res.reservation_id
        if res.max_trim < 0:
            raise BackfillError("negative trim allowance")
        limit = res.max_trim
        for occ in occurrences.get(rid, ()):
            limit = min(limit, occ.zeros)
        limits[rid] = limit

    constraints = []
    involved = set()
    for f in files:
        for anchor in f.anchors:
            coeffs = {}
            for occ in anchor.members:
                coeffs.setdefault(occ.rid, []).append(occ)
            constraints.append((anchor, coeffs))
            involved.update(coeffs)

    if trim_order:
        universe = 1
        for rid in trim_order:
            universe *= limits[rid] + 1
        if universe > 10000000:
            raise BackfillError(
                "trim search space is too large ({0})".format(universe))

    best = [None]

    def consider(assignment):
        total = sum(assignment.get(rid, 0) for rid in trim_order)
        seq = tuple(assignment.get(rid, 0) for rid in trim_order)
        if best[0] is not None:
            best_total, best_seq, _ = best[0]
            if (total, seq) > (best_total, best_seq):
                return
        best[0] = (total, seq, dict(assignment))

    def recurse(index, assignment):
        if index == len(constraints):
            for f in files:
                for anchor in f.anchors:
                    if sum(occ.shifts(assignment.get(occ.rid, 0))
                           for occ in anchor.members) != anchor.required:
                        return
            consider(assignment)
            return

        anchor, coeffs = constraints[index]
        if not anchor.members:
            if anchor.required == 0:
                recurse(index + 1, assignment)
            return

        rids = list(coeffs)
        ordering = sorted(rids, key=lambda r: trim_order.index(r))

        minimum = 0
        maximum = 0
        for rid in ordering:
            if rid in assignment:
                amount = sum(occ.shifts(assignment[rid])
                             for occ in coeffs[rid])
                minimum += amount
                maximum += amount
            else:
                minimum += sum(occ.shifts(0) for occ in coeffs[rid])
                maximum += sum(occ.shifts(limits[rid]) for occ in coeffs[rid])
        if anchor.required < minimum or anchor.required > maximum:
            return

        def place(pos, working, subtotal):
            if subtotal > anchor.required:
                return
            if pos == len(ordering):
                if subtotal == anchor.required:
                    recurse(index + 1, working)
                return
            rid = ordering[pos]
            if rid in assignment:
                amount = sum(occ.shifts(assignment[rid])
                             for occ in coeffs[rid])
                place(pos + 1, working, subtotal + amount)
                return
            for trim in range(limits[rid] + 1):
                amount = sum(occ.shifts(trim) for occ in coeffs[rid])
                trial = dict(working)
                trial[rid] = trim
                place(pos + 1, trial, subtotal + amount)

        place(0, dict(assignment), 0)

    recurse(0, {})
    if best[0] is None:
        return None, None
    total, seq, assignment = best[0]
    for res in reservations:
        assignment.setdefault(res.reservation_id, 0)
    return assignment, tuple(seq)


def _reject(files, reservations, anchors, rids, reason):
    seen = set()
    failures = []
    for anchor in anchors:
        key = (anchor.rng.file_id, anchor.rng.offset, anchor.rng.length)
        if key in seen:
            continue
        seen.add(key)
        failures.append(ReferenceFailure(
            anchor.rng.file_id, anchor.rng.offset, anchor.rng.length, reason))
    ids = []
    for rid in rids:
        if rid not in ids:
            ids.append(rid)
    return BackfillResult(False, references=failures,
                          reservation_ids=ids, reason=reason)


def _capacity(f, assignment_limits):
    for anchor in f.anchors:
        capacity = sum(occ.shifts(assignment_limits.get(occ.rid, 0))
                       for occ in anchor.members)
        if capacity < anchor.required:
            return False
        if not anchor.members and anchor.required != 0:
            return False
    return True


def _local_feasible(f, limits):
    """Enumerate per-file feasible trim values for each involved reservation.

    Returns {rid: set(values)}; only rids that affect an anchor are included.
    """
    involved = []
    for anchor in f.anchors:
        for occ in anchor.members:
            if occ.rid not in involved:
                involved.append(occ.rid)
    product = 1
    for rid in involved:
        product *= limits[rid] + 1
    if product > 200000:
        return None

    feasible = dict((rid, set()) for rid in involved)
    values = [0] * len(involved)

    def walk(index):
        if index == len(involved):
            for anchor in f.anchors:
                shift = sum(occ.shifts(values[involved.index(occ.rid)])
                            for occ in anchor.members)
                if shift != anchor.required:
                    return
            for pos, rid in enumerate(involved):
                feasible[rid].add(values[pos])
            return
        for trim in range(limits[involved[index]] + 1):
            values[index] = trim
            walk(index + 1)

    walk(0)
    return feasible


def _diagnose(files, reservations, limits):
    """Identify references/reservation ids broken by cross-file sharing."""
    observations = {}
    internally_bad = []
    for f in files:
        options = _local_feasible(f, limits)
        if options is None:
            continue
        if not options and any(a.required != 0 for a in f.anchors):
            internally_bad.extend(f.anchors)
        for rid, vals in options.items():
            observations.setdefault(rid, []).append((f, vals))

    affected_rids = []
    affected_anchors = []
    for res in reservations:
        rid = res.reservation_id
        sets = [vals for f, vals in observations.get(rid, ())]
        if not sets:
            continue
        common = set.intersection(*sets)
        if not common:
            affected_rids.append(rid)
            for f, vals in observations.get(rid, ()):
                for anchor in f.anchors:
                    if any(occ.rid == rid for occ in anchor.members):
                        affected_anchors.append(anchor)

    for anchor in internally_bad:
        if anchor not in affected_anchors:
            affected_anchors.append(anchor)

    if not affected_anchors:
        for f in files:
            affected_anchors.extend(f.anchors)
        affected_rids = [r.reservation_id for r in reservations]
    return affected_anchors, affected_rids


def backfill(catalogs, appends=(), ranges=(), reservations=()):
    """Apply one all-or-nothing backfill batch.

    Args:
        catalogs: sequence of :class:`Catalog`, ``(file_id, data)`` pairs or
            ``{"file_id": ..., "data": ...}`` dicts.
        appends: sequence of :class:`Append` or dicts with ``file_id``,
            ``path`` and ``values`` (or ``value``).
        ranges: sequence of :class:`SignedRange` or dicts with ``file_id``,
            ``offset`` and ``length``.
        reservations: sequence of :class:`Reservation` or dicts with
            ``reservation_id``, ``max_trim`` and ``occurrences``.

    Returns:
        :class:`BackfillResult`.  A well-formed but unsatisfiable batch
        returns ``published=False`` with the affected references and
        reservation numbers; malformed bytes raise :class:`BackfillError`.
    """
    catalog_list = _make_catalogs(catalogs)
    append_list = _make_appends(appends)
    range_list = _make_ranges(ranges)
    res_list = _make_reservations(reservations)

    ids = [c.file_id for c in catalog_list]
    if len(set(ids)) != len(ids):
        raise BackfillError("duplicate catalog file number")

    for rng in range_list:
        if rng.file_id not in ids:
            raise BackfillError(
                "signed range refers to unknown file {0!r}".format(
                    rng.file_id))
    for occ_res in res_list:
        seen_files = set()
        for occ in occ_res.occurrences:
            if occ.file_id not in ids:
                raise BackfillError(
                    "reservation {0!r} refers to unknown file {1!r}".format(
                        occ_res.reservation_id, occ.file_id))
            if occ.file_id in seen_files:
                raise BackfillError(
                    "reservation {0!r} occurs twice in file {1!r}".format(
                        occ_res.reservation_id, occ.file_id))
            seen_files.add(occ.file_id)
    for app in append_list:
        if app.file_id not in ids:
            raise BackfillError(
                "append refers to unknown file {0!r}".format(app.file_id))

    by_file = dict((fid, []) for fid in ids)
    for app in append_list:
        by_file[app.file_id].append(app)
    ranges_by_file = dict((fid, []) for fid in ids)
    for rng in range_list:
        ranges_by_file[rng.file_id].append(rng)

    files = []
    for catalog in catalog_list:
        files.append(_build_file(catalog,
                                 by_file[catalog.file_id],
                                 ranges_by_file[catalog.file_id],
                                 res_list))

    faults = [(anchor, rid) for f in files for anchor, rid in f.faults]
    if faults:
        affected = [a for a, rid in faults if a is not None]
        rids = []
        for anchor, rid in faults:
            if rid is not None and rid not in rids:
                rids.append(rid)
        if not affected:
            raise BackfillError("reservation copies overlap each other")
        seen = set()
        failures = []
        for anchor in affected:
            key = (anchor.rng.file_id, anchor.rng.offset, anchor.rng.length)
            if key in seen:
                continue
            seen.add(key)
            failures.append(ReferenceFailure(
                key[0], key[1], key[2], "signed range overlaps an edit"))
        return BackfillResult(False, references=failures,
                              reservation_ids=rids,
                              reason="signed range overlaps an edit")

    occurrences = {}
    for f in files:
        for occ in f.occurrences:
            occurrences.setdefault(occ.rid, []).append(occ)

    limits = {}
    for res in res_list:
        rid = res.reservation_id
        if res.max_trim < 0:
            raise BackfillError(
                "negative trim allowance for reservation {0!r}".format(rid))
        limit = res.max_trim
        for occ in occurrences.get(rid, ()):
            limit = min(limit, occ.zeros)
        limits[rid] = limit

    trim_order = [res.reservation_id for res in res_list]
    for f in files:
        if not _capacity(f, limits):
            anchors, rids = _diagnose(files, res_list, limits)
            return _reject(files, res_list, anchors, rids,
                           "signed reference cannot stay in place")

    assignment, _seq = _solve(files, res_list, trim_order)
    if assignment is None:
        anchors, rids = _diagnose(files, res_list, limits)
        return _reject(files, res_list, anchors, rids,
                       "no shared trim assignment satisfies all references")

    rendered = {}
    failures = []
    for f in files:
        ops = list(f.ops)
        for occ in f.occurrences:
            trim = assignment[occ.rid]
            if trim:
                ops.append((occ.offset, occ.end, occ.replacement(trim),
                            0, occ.offset))
        try:
            new_data = _render_file(f.data, ops)
            _parse_exact(new_data)
        except BackfillError as exc:
            return BackfillResult(
                False,
                references=[ReferenceFailure(
                    a.rng.file_id, a.rng.offset, a.rng.length,
                    str(exc)) for a in f.anchors],
                reservation_ids=[r.reservation_id for r in res_list],
                reason=str(exc))
        bad = _check_layout(f.data, new_data, f, assignment)
        if bad:
            for anchor, reason in bad:
                failures.append(ReferenceFailure(
                    anchor.rng.file_id, anchor.rng.offset,
                    anchor.rng.length, reason))
        rendered[f.file_id] = new_data

    if failures:
        return BackfillResult(
            False,
            references=failures,
            reservation_ids=[r.reservation_id for r in res_list],
            reason="a signed range no longer reads the same bytes")

    trims = []
    for res in res_list:
        rid = res.reservation_id
        amount = assignment.get(rid, 0)
        for occ in occurrences.get(rid, ()):
            if occ.zeros < amount:
                return BackfillResult(
                    False,
                    references=[],
                    reservation_ids=[rid],
                    reason="trim exceeds available zeros")
        trims.append(TrimDecision(rid, amount))

    return BackfillResult(True, files=rendered, trims=trims)
