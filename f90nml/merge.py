"""Merge work orders against archived namelist versions.

A run plan is a namelist which may reuse the same group name for repeated
schedules, and the duty desk may have issued several versions of it.  This
module provides a merge entry point for work orders which were registered
against any of the issued versions.

Each archived version keeps its original text and the identity of every
group occurrence.  Occurrences carried over from a parent version keep
their identity, while groups added or moved between versions are recorded
with an explicit origin.  The zero-based occurrence index of a repeated
group name always follows the order in which the groups are actually read
from the archived text by the standard parser.

A work order may modify variables of one occurrence, remove one entire
occurrence, or insert a new group before an actual occurrence.  Work
orders whose edits genuinely conflict can still be merged when their
approval order is known; otherwise the conflicting work orders are left
for review, the merge fails, and the base version remains in effect.
"""
from __future__ import print_function

import os
from collections import namedtuple
try:
    from StringIO import StringIO   # Python 2.x
except ImportError:
    from io import StringIO         # Python 3.x
try:
    from collections import OrderedDict
except ImportError:
    from ordereddict import OrderedDict
try:
    basestring          # Python 2.x
except NameError:
    basestring = str    # Python 3.x

from f90nml import scanner
from f90nml.namelist import Namelist
from f90nml.parser import Parser


#: A single group occurrence of an archived version.  ``uid`` is the
#: identity of the occurrence, ``group`` its (lowercase) group name,
#: ``index`` its zero-based index among the groups of the same name as
#: read from the version text, and ``start``/``end`` the character
#: offsets of the group within the archived text.
Occurrence = namedtuple('Occurrence', ['uid', 'group', 'index',
                                       'start', 'end'])


class SetOp(object):
    """Modify variables of one occurrence of a repeated group.

    ``group`` and ``index`` identify the target occurrence within the
    version the work order is registered against, ``variable`` the
    namelist variable to modify, and ``value`` its new value.
    """

    kind = 'set'

    def __init__(self, group, index, variable, value):
        self.group = group.lower()
        self.index = int(index)
        self.variable = variable
        self.value = value


class RemoveOp(object):
    """Remove one entire occurrence of a repeated group.

    ``group`` and ``index`` identify the occurrence within the version
    the work order is registered against.  The removed range is exactly
    the text of that occurrence.
    """

    kind = 'remove'

    def __init__(self, group, index):
        self.group = group.lower()
        self.index = int(index)


class InsertOp(object):
    """Insert a new group before an actual occurrence.

    ``group`` and ``index`` identify the anchor occurrence within the
    version the work order is registered against; the new group is
    inserted immediately before it.  The inserted group is named ``name``
    (default: the anchor group name) and is defined either verbatim as
    ``text`` or as a dict of variables via ``nml``.
    """

    kind = 'insert'

    def __init__(self, group, index, text=None, nml=None, name=None):
        self.group = group.lower()
        self.index = int(index)
        self.text = text
        self.nml = nml
        self.name = name.lower() if name is not None else None


class WorkOrder(object):
    """A work order: operations registered against one issued version.

    ``version`` is the archived version the editor saw when registering
    the operations; only occurrences actually present in that version are
    recognised.  ``approval`` is an optional rank denoting the approval
    order of the work order; conflicting operations are resolved in
    favour of the work order with the higher (later) approval rank.
    """

    def __init__(self, version, ops=(), oid=None, author=None,
                 approval=None):
        self.version = version
        self.ops = list(ops)
        self.oid = oid
        self.author = author
        self.approval = approval


class MergeResult(object):
    """Result of a merge: the merged namelist and its change receipt.

    When the merge fails (conflicting or inapplicable work orders), the
    result is falsy, ``text`` is ``None``, and the base version remains
    in effect.  The receipt always records the applied, superseded, held
    and conflicting work orders.
    """

    def __init__(self, ok, text, receipt):
        self.ok = ok
        self.text = text
        self.receipt = receipt

    def __bool__(self):
        return self.ok

    __nonzero__ = __bool__

    @property
    def applied(self):
        """Work order operations applied by the merge."""
        return self.receipt.get('applied', [])

    @property
    def superseded(self):
        """Work order operations overridden by the approval order."""
        return self.receipt.get('superseded', [])

    @property
    def held(self):
        """Work orders left for review because they could not apply."""
        return self.receipt.get('held', [])

    @property
    def conflicts(self):
        """Conflicting work orders left for review."""
        return self.receipt.get('conflicts', [])

    @property
    def provenance(self):
        """Origin of each group occurrence of the merged document."""
        return self.receipt.get('provenance', [])

    def namelist(self):
        """Return the merged document as a ``Namelist``.

        The merged text is parsed with the standard parser, exactly as
        ``f90nml.read`` would return it.
        """
        if self.text is None:
            raise ValueError('Merge failed; the base version remains in '
                             'effect.')
        return Parser().reads(self.text)

    def write(self, nml_path, force=False):
        """Write the merged namelist to a file readable by ``f90nml.read``."""
        if self.text is None:
            raise ValueError('Merge failed; the base version remains in '
                             'effect.')
        if not force and os.path.isfile(nml_path):
            raise IOError('File {0} already exists.'.format(nml_path))
        with open(nml_path, 'w') as nml_file:
            nml_file.write(self.text)


_GroupSpan = namedtuple('_GroupSpan', ['group', 'start', 'end'])


def _significant(lexeme):
    """Return False for whitespace and comment lexemes."""
    stripped = lexeme.strip()
    return bool(stripped) and stripped[0] not in scanner.comment_tokens


def _group_spans(text):
    """Return the spans of all namelist groups in `text`, in read order.

    The scan follows the token rules of the standard parser, so the
    reported order matches the order in which ``f90nml.read`` returns the
    groups.  Comments and strings are tokenised by the same scanner, so
    group-like text inside them is never mistaken for a group boundary.
    """
    tokens = []
    pos = 0
    for lexeme in scanner.scan(text):
        if _significant(lexeme):
            tokens.append((lexeme, pos))
        pos += len(lexeme)

    spans = []
    i = 0
    while i < len(tokens):
        tok, start = tokens[i]
        if tok not in ('&', '$'):
            i += 1
            continue

        # Group header: the next significant token is the group name
        if i + 1 >= len(tokens):
            raise ValueError('End-of-file after namelist group token '
                             "'{0}'.".format(tok))
        name = tokens[i + 1][0]
        if name.lower() == 'end' or name in ('&', '$', '/'):
            # Stray terminator outside of a group; ignore it
            i += 1
            continue
        group = name.lower()

        # Locate the group terminator
        j = i + 2
        end = None
        while j < len(tokens):
            tok_j, start_j = tokens[j]
            if tok_j == '/':
                end = start_j + 1
                break
            elif tok_j in ('&', '$'):
                nxt = tokens[j + 1][0].lower() if j + 1 < len(tokens) else None
                if nxt is None or nxt in ('end', '&', '$'):
                    end = start_j + 1
                    if nxt == 'end':
                        end = tokens[j + 1][1] + len(tokens[j + 1][0])
                        j += 1
                    break
                raise ValueError(
                    "f90nml: error: Namelist group '{0}{1}' was not closed "
                    'before the start of a new group or EOF.'
                    ''.format(tok, name))
            j += 1

        if end is None:
            raise ValueError('End-of-file before end of namelist group: '
                             "'{0}'".format(name))

        spans.append(_GroupSpan(group, start, end))
        i = j + 1

    return spans


def _render_insert(op):
    """Return the ``(text, group name)`` of the group an InsertOp adds."""
    name = (op.name or op.group).lower()

    if op.text is not None and op.nml is not None:
        raise ValueError('Insert operation accepts either text or nml, '
                         'not both.')

    if op.text is not None:
        text = op.text
        spans = _group_spans(text)
        if len(spans) != 1 or spans[0].group != name:
            raise ValueError("Insert text must contain exactly one "
                             "'{0}' group.".format(name))
        if not text.endswith('\n'):
            text += '\n'
        return text, name

    if op.nml is not None:
        nml = Namelist()
        nml[name] = op.nml
        return str(nml) + '\n', name

    raise ValueError('Insert operation requires text or nml content.')


def _patch_group(text, group, variables):
    """Apply a variable patch to the text of a single namelist group.

    The standard patch machinery is used, so the group keeps its original
    formatting and comments, and only the patched variables are rewritten.
    """
    # The patch writer only emits the group terminator once further input
    # follows it, so a newline is appended for the patch and removed from
    # the output afterwards.
    out = StringIO()
    Parser().read(StringIO(text + '\n'), {group: dict(variables)}, out)
    patched = out.getvalue()
    if patched.endswith('\n'):
        patched = patched[:-1]
    return patched


class _Version(object):
    """An archived namelist version: original text and group identities."""

    def __init__(self, vid, text, parent=None, receipt=None):
        self.vid = vid
        self.text = text
        self.parent = parent
        self.receipt = receipt
        self.occurrences = []
        self._by_uid = {}
        self._by_group = {}

    def add(self, occ):
        self.occurrences.append(occ)
        self._by_uid[occ.uid] = occ
        self._by_group.setdefault(occ.group, []).append(occ)

    def find(self, group, index):
        """Return the occurrence of `group` at zero-based `index`."""
        occs = self._by_group.get(group.lower())
        if occs is None:
            return None
        try:
            found = 0 <= index < len(occs)
        except TypeError:
            return None
        return occs[index] if found else None


class MergeArchive(object):
    """Archive of issued namelist versions and their group identities.

    Every registered version keeps its original text and the identity of
    each group occurrence.  Groups carried over from a parent version
    keep their identity; groups added or moved between versions are
    recorded with an explicit origin, either through the receipt of the
    merge which produced the version or through an explicit provenance
    list.
    """

    def __init__(self):
        self._versions = OrderedDict()

    def __contains__(self, version):
        return version in self._versions

    def _get(self, version):
        try:
            return self._versions[version]
        except KeyError:
            raise ValueError("Unknown version '{0}'.".format(version))

    def versions(self):
        """Return the registered version identifiers."""
        return list(self._versions)

    def text(self, version):
        """Return the archived original text of a version."""
        return self._get(version).text

    def occurrences(self, version):
        """Return the group occurrences of a version, in read order."""
        return list(self._get(version).occurrences)

    def uid(self, version, group, index):
        """Return the identity of an occurrence, or None if absent.

        ``index`` is the zero-based index of the occurrence among the
        groups of the same name, in the order actually read from the
        archived version text.
        """
        occ = self._get(version).find(group, index)
        return occ.uid if occ is not None else None

    def register(self, text=None, version=None, parent=None,
                 provenance=None, receipt=None, path=None):
        """Archive a namelist version and return its identifier.

        ``text`` is the original namelist content (or a file object);
        alternatively ``path`` points to the namelist file.  When the
        version derives from a registered ``parent`` version, ``receipt``
        (of the merge which produced it) or an explicit ``provenance``
        list records the origin of each group occurrence; a provenance
        entry is either ``None`` (a new group), an identity, or a
        ``(group, index)`` occurrence of the parent version.  Without
        either, every occurrence is registered with a new identity.
        """
        if path is not None:
            with open(path) as nml_file:
                text = nml_file.read()
        elif hasattr(text, 'read'):
            text = text.read()
        if not isinstance(text, basestring):
            raise TypeError('Version text must be a string or file object.')

        if version is None:
            version = 'v{0}'.format(len(self._versions) + 1)
        if version in self._versions:
            raise ValueError("Version '{0}' is already registered."
                             ''.format(version))
        if parent is not None and parent not in self._versions:
            raise ValueError("Unknown parent version '{0}'."
                             ''.format(parent))

        spans = _group_spans(text)
        uids = self._provenance_uids(version, parent, spans,
                                     provenance, receipt)

        ver = _Version(version, text, parent=parent, receipt=receipt)
        counts = {}
        for span, uid in zip(spans, uids):
            index = counts.get(span.group, 0)
            counts[span.group] = index + 1
            if uid is None:
                uid = '{0}::{1}[{2}]'.format(version, span.group, index)
            occ = Occurrence(uid, span.group, index, span.start, span.end)
            if uid in ver._by_uid:
                raise ValueError("Duplicate group identity '{0}'."
                                 ''.format(uid))
            ver.add(occ)

        self._versions[version] = ver
        return version

    def _provenance_uids(self, version, parent, spans, provenance, receipt):
        if receipt is not None:
            prov = receipt.get('provenance') if hasattr(receipt, 'get') \
                else None
            if prov is None:
                raise ValueError('Merge receipt has no provenance record.')
            if [p['group'] for p in prov] != [s.group for s in spans]:
                raise ValueError('Merge receipt does not match the version '
                                 'text.')
            return [p['uid'] for p in prov]

        if provenance is not None:
            if len(provenance) != len(spans):
                raise ValueError('Provenance must cover every group '
                                 'occurrence.')
            uids = []
            for entry in provenance:
                if entry is None or isinstance(entry, basestring):
                    uids.append(entry)
                else:
                    if parent is None:
                        raise ValueError('Provenance references require a '
                                         'parent version.')
                    group, index = entry
                    uid = self.uid(parent, group, index)
                    if uid is None:
                        raise ValueError(
                            "Unknown provenance source '{0}[{1}]'."
                            ''.format(group, index))
                    uids.append(uid)
            return uids

        return [None] * len(spans)

    def responsibility(self, version, group=None, index=None, uid=None):
        """Return the work orders responsible for modifying an occurrence.

        The occurrence may be identified by its original identity ``uid``
        or by its group name and zero-based ``index`` as read in
        ``version``.  Without either, every modification recorded for the
        version is returned.
        """
        ver = self._get(version)
        if uid is None and group is not None:
            occ = ver.find(group, index)
            if occ is None:
                raise ValueError("No occurrence '{0}[{1}]' in version "
                                 "'{2}'.".format(group, index, version))
            uid = occ.uid
        if ver.receipt is None:
            return []
        applied = ver.receipt.get('applied', [])
        if uid is None:
            return list(applied)
        return [entry for entry in applied if entry.get('uid') == uid]

    def merge(self, base, orders, version=None, out_path=None):
        """Merge work orders against a base version.

        Every work order is resolved against the archived version it was
        registered against; only occurrences actually present in that
        version are recognised.  The merged namelist preserves the text
        of untouched groups and any comments between groups, and can be
        read back with ``f90nml.read``.

        If ``version`` is given and the merge succeeds, the merged
        document is registered as a new version derived from ``base``.
        If ``out_path`` is given and the merge succeeds, the merged
        document is also written to that file.

        Returns a ``MergeResult``.  If work orders conflict and no
        approval order resolves the conflict, the merge fails: the
        result is falsy, its ``text`` is ``None``, the conflicting work
        orders are listed in the receipt for review, and the base
        version remains in effect.
        """
        if base not in self._versions:
            raise ValueError("Unknown base version '{0}'.".format(base))
        if isinstance(orders, WorkOrder):
            orders = [orders]
        orders = list(orders)
        for order in orders:
            if not isinstance(order, WorkOrder):
                raise TypeError('Merge orders must be WorkOrder objects.')
        bver = self._versions[base]

        # Assign the work order identifiers used by the receipt and by
        # the identities of inserted groups.
        oids = []
        for i, order in enumerate(orders):
            oid = order.oid
            if oid is None:
                oid = 'order-{0}'.format(i + 1)
            if oid in oids:
                raise ValueError("Duplicate work order id '{0}'."
                                 ''.format(oid))
            oids.append(oid)

        held = []
        held_oids = set()

        def hold(oi, reason):
            if oi in held_oids:
                return
            held_oids.add(oi)
            held.append(OrderedDict([
                ('order', oids[oi]),
                ('author', orders[oi].author),
                ('reason', reason),
            ]))

        # Resolve every operation against the version its work order was
        # registered against.  An edit only recognises the occurrences
        # actually found in its own version.
        set_ops = {}        # occurrence uid -> {variable: [entry]}
        remove_ops = {}     # occurrence uid -> [entry]
        insert_ops = {}     # anchor occurrence uid -> [entry]
        inserts = {}        # inserted group uid -> entry
        committed = []      # (order index, op position, kind, uid, entry)

        for oi, order in enumerate(orders):
            ver = self._versions.get(order.version)
            if ver is None:
                hold(oi, "work order registered against unknown version "
                         "'{0}'".format(order.version))
                continue

            resolved = []
            reason = None
            for pos, op in enumerate(order.ops):
                if isinstance(op, (SetOp, RemoveOp, InsertOp)):
                    occ = ver.find(op.group, op.index)
                    if occ is None:
                        reason = ("no occurrence '{0}[{1}]' in version "
                                  "'{2}'".format(op.group, op.index,
                                                 order.version))
                        break
                    if isinstance(op, InsertOp):
                        try:
                            text, name = _render_insert(op)
                        except ValueError as exc:
                            reason = str(exc)
                            break
                        # The identity of an inserted group records its
                        # origin: the work order and operation which
                        # introduced it.
                        new_uid = '{0}#{1}'.format(oids[oi], pos)
                        resolved.append((op, occ.uid, pos, new_uid,
                                         (text, name)))
                    else:
                        resolved.append((op, occ.uid, pos, None, None))
                else:
                    raise TypeError('Unsupported work order operation: '
                                    '{0!r}'.format(op))

            if reason is not None:
                hold(oi, reason)
                continue

            for op, uid, pos, new_uid, extra in resolved:
                entry = {'oi': oi, 'pos': pos, 'op': op,
                         'rank': order.approval}
                if isinstance(op, SetOp):
                    set_ops.setdefault(uid, {}).setdefault(
                        op.variable.lower(), []).append(entry)
                    committed.append((oi, pos, 'set', uid, entry))
                elif isinstance(op, RemoveOp):
                    remove_ops.setdefault(uid, []).append(entry)
                    committed.append((oi, pos, 'remove', uid, entry))
                else:
                    text, name = extra
                    entry.update({'uid': new_uid, 'anchor': uid,
                                  'text': text, 'name': name})
                    insert_ops.setdefault(uid, []).append(entry)
                    inserts[new_uid] = entry
                    committed.append((oi, pos, 'insert', new_uid, entry))

        # Hold work orders whose targets are not part of the merged
        # document.  This iterates to a fixed point, since holding one
        # work order also withdraws the groups it would have inserted.
        base_uids = set(occ.uid for occ in bver.occurrences)
        changed = True
        while changed:
            changed = False
            present = base_uids | set(
                uid for uid, ent in inserts.items()
                if ent['oi'] not in held_oids)

            def missing_entries(uid):
                for var_entries in set_ops.get(uid, {}).values():
                    for ent in var_entries:
                        yield ent
                for ent in remove_ops.get(uid, []):
                    yield ent
                for ent in insert_ops.get(uid, []):
                    yield ent

            for uid in list(
                    set(list(set_ops.keys()) + list(remove_ops.keys()) +
                        list(insert_ops.keys()))):
                if uid not in present:
                    for ent in missing_entries(uid):
                        if ent['oi'] not in held_oids:
                            hold(ent['oi'],
                                 'target occurrence is not part of the '
                                 'merged document')
                            changed = True

        def active(entries):
            return [e for e in entries if e['oi'] not in held_oids]

        conflicts = []

        def conflict(reason, entries):
            ois = sorted(set(e['oi'] for e in entries))
            conflicts.append(OrderedDict([
                ('reason', reason),
                ('orders', [oids[i] for i in ois]),
            ]))

        # Removal versus modification of the same occurrence.  A removal
        # approved after the modifications cancels them; anything else is
        # a genuine conflict.
        for uid, entries in remove_ops.items():
            rentries = active(entries)
            if not rentries:
                continue
            sentries = [e for var_entries in set_ops.get(uid, {}).values()
                        for e in active(var_entries)]
            if not sentries:
                continue
            ranks = [e['rank'] for e in rentries + sentries]
            if (all(r is not None for r in ranks)
                    and min(e['rank'] for e in rentries)
                    > max(e['rank'] for e in sentries)):
                for ent in sentries:
                    ent['superseded'] = ('cancelled by approved removal '
                                         "of '{0}'".format(uid))
            else:
                conflict("removal of group occurrence '{0}' conflicts "
                         'with edits to the same occurrence'.format(uid),
                         rentries + sentries)

        # Conflicting values of the same variable of the same occurrence.
        # A known approval order resolves the conflict in favour of the
        # latest approval.
        for uid, varmap in set_ops.items():
            for var, entries in varmap.items():
                entries = [e for e in active(entries)
                           if 'superseded' not in e]
                if len(entries) < 2:
                    continue
                first = entries[0]['op'].value
                if all(e['op'].value == first for e in entries[1:]):
                    continue
                ranks = [e['rank'] for e in entries]
                if (all(r is not None for r in ranks)
                        and len(set(ranks)) == len(ranks)):
                    winner = max(entries, key=lambda e: e['rank'])
                    for ent in entries:
                        if ent is not winner:
                            ent['superseded'] = (
                                "superseded by work order '{0}'"
                                ''.format(oids[winner['oi']]))
                else:
                    conflict("conflicting values for '{0}' in group "
                             "occurrence '{1}'".format(var, uid), entries)

        # Removal of an occurrence which anchors an insertion.
        removed = set(uid for uid, entries in remove_ops.items()
                      if active(entries))
        for uid in sorted(removed):
            ientries = active(insert_ops.get(uid, []))
            if ientries:
                rentries = active(remove_ops[uid])
                conflict("removal of group occurrence '{0}' conflicts "
                         'with insertions anchored before it'.format(uid),
                         rentries + ientries)

        # Insertions anchored at each other must not form a cycle.
        for uid, ent in inserts.items():
            if ent['oi'] in held_oids:
                continue
            seen = set([uid])
            cur = ent['anchor']
            while cur in inserts and inserts[cur]['oi'] not in held_oids:
                if cur in seen:
                    conflict('cyclic insertions of groups '
                             "'{0}'".format(uid),
                             [inserts[u] for u in seen])
                    break
                seen.add(cur)
                cur = inserts[cur]['anchor']

        if held or conflicts:
            return MergeResult(False, None, OrderedDict([
                ('ok', False),
                ('base', base),
                ('version', None),
                ('applied', []),
                ('superseded', []),
                ('held', list(held)),
                ('conflicts', conflicts),
                ('provenance', []),
            ]))

        # Winning value of each patched variable of each occurrence.
        patches = {}
        for uid, varmap in set_ops.items():
            for var, entries in varmap.items():
                values = [e['op'].value for e in active(entries)
                          if 'superseded' not in e]
                if values:
                    patches.setdefault(uid, {})[var] = values[0]

        # Insertions anchored before the same occurrence are ordered by
        # approval rank, then by work order and operation position.
        inserts_at = {}
        for anchor, entries in insert_ops.items():
            entries = active(entries)
            if entries:
                entries.sort(key=lambda e: (e['rank'] is None, e['rank'],
                                            e['oi'], e['pos']))
                inserts_at[anchor] = entries

        # Apply the variable patches to the affected group texts only;
        # every other group keeps its original text.
        span_texts = {}
        for uid, variables in patches.items():
            if uid in bver._by_uid:
                occ = bver._by_uid[uid]
                src = bver.text[occ.start:occ.end]
                span_texts[uid] = _patch_group(src, occ.group, variables)
            else:
                ent = inserts[uid]
                ent['text'] = _patch_group(ent['text'], ent['name'],
                                           variables)

        # Assemble the merged document and its provenance record in a
        # single pass over the base text.
        pieces = []
        provenance = []
        counts = {}

        def record(uid, group, origin, order):
            index = counts.get(group, 0)
            counts[group] = index + 1
            provenance.append(OrderedDict([
                ('uid', uid),
                ('group', group),
                ('index', index),
                ('origin', origin),
                ('order', order),
            ]))

        def emit_insertions(uid, stack):
            for ent in inserts_at.get(uid, []):
                if ent['uid'] in removed or ent['uid'] in stack:
                    continue
                emit_insertions(ent['uid'], stack | set([ent['uid']]))
                pieces.append(ent['text'])
                record(ent['uid'], ent['name'], None, oids[ent['oi']])

        cursor = 0
        for occ in bver.occurrences:
            pieces.append(bver.text[cursor:occ.start])
            emit_insertions(occ.uid, set([occ.uid]))
            if occ.uid not in removed:
                if occ.uid in span_texts:
                    pieces.append(span_texts[occ.uid])
                else:
                    pieces.append(bver.text[occ.start:occ.end])
                record(occ.uid, occ.group, occ.uid, None)
            cursor = occ.end
        pieces.append(bver.text[cursor:])
        text = ''.join(pieces)

        # The merged document must be readable by the standard parser,
        # and its groups must match the provenance record.
        Parser().reads(text)
        check = _group_spans(text)
        if [s.group for s in check] != [p['group'] for p in provenance]:
            raise ValueError('Merged document does not match its '
                             'provenance record.')

        # Build the change receipt.
        applied = []
        superseded = []
        for oi, pos, kind, uid, entry in committed:
            if oi in held_oids:
                continue
            order = orders[oi]
            op = entry['op']
            head = [('order', oids[oi]), ('author', order.author)]
            if kind == 'insert' and uid in removed:
                # Insertion cancelled by an approved removal
                superseded.append(OrderedDict(
                    head + [('op', 'insert'), ('group', entry['name']),
                            ('anchor_group', op.group),
                            ('anchor_index', op.index), ('uid', uid),
                            ('reason', 'cancelled by an approved '
                                       'removal')]))
            elif 'superseded' in entry:
                superseded.append(OrderedDict(
                    head + [('op', kind), ('group', op.group),
                            ('index', op.index), ('uid', uid),
                            ('reason', entry['superseded'])]))
            elif kind == 'set':
                applied.append(OrderedDict(
                    head + [('op', 'set'), ('group', op.group),
                            ('index', op.index),
                            ('variable', op.variable),
                            ('value', op.value), ('uid', uid)]))
            elif kind == 'remove':
                applied.append(OrderedDict(
                    head + [('op', 'remove'), ('group', op.group),
                            ('index', op.index), ('uid', uid)]))
            else:
                applied.append(OrderedDict(
                    head + [('op', 'insert'), ('group', entry['name']),
                            ('anchor_group', op.group),
                            ('anchor_index', op.index), ('uid', uid)]))

        receipt = OrderedDict([
            ('ok', True),
            ('base', base),
            ('version', None),
            ('applied', applied),
            ('superseded', superseded),
            ('held', []),
            ('conflicts', []),
            ('provenance', provenance),
        ])

        if version is not None:
            receipt['version'] = self.register(
                text, version=version, parent=base, receipt=receipt)

        if out_path is not None:
            with open(out_path, 'w') as nml_file:
                nml_file.write(text)

        return MergeResult(True, text, receipt)


def merge(archive, base, orders, version=None, out_path=None):
    """Merge work orders against an archived base version.

    This is equivalent to the ``merge`` method of ``MergeArchive``:

    >>> archive = f90nml.MergeArchive()
    >>> archive.register(base_text, 'v1')
    >>> result = f90nml.merge(archive, 'v1', work_orders, version='v2')

    The merged namelist is returned as ``result.text`` together with its
    change receipt as ``result.receipt``.  If the merge fails, the result
    is falsy and the base version remains in effect.
    """
    return archive.merge(base, orders, version=version, out_path=out_path)
