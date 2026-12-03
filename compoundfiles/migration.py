#!/usr/bin/env python
# vim: set et sw=4 sts=4 fileencoding=utf-8:
#
# A library for reading Microsoft's OLE Compound Document format
# Copyright (c) 2014 Dave Jones <dave@waveform.org.uk>
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in
# all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

"""
Migration planning for compound documents.

Source volumes are never modified.  Planning reads directory metadata only; it
does not re-read stream payloads to choose names or parents.  A stream's
identity is always ``(volume, directory entry number)``, so two streams with
equal bytes are never merged and a destination path string is never used in
place of an original stream handle.

Source path resolution uses the frozen reader's rules exactly: ``/``-separated
components, bytes decoded as latin-1, and ASCII-only case-insensitive matching
(``str.lower``) at each storage.  Destination components are normalised with
Unicode NFC and Unicode casefold instead.  The two systems are deliberately
separate so a receipt that names a directory entry can always be checked
against the original file and its entry number.

Approvals are per original directory entry.  Renaming or reparenting a storage
moves its whole subtree for one fee; each stream that is separately renamed or
moved pays its own fee.  Every stream must have a unique normalised path and no
stream may occupy a directory path.  Unsigned storages may merge into one
destination directory; a signed (receipt-protected) storage keeps its own
destination exactly.

The plan is the minimum-fee common plan.  Among equal fees the executed
approval numbers, sorted ascending, are compared lexicographically and the
earliest whole plan wins.  If no plan exists, the result records a set of
original entries and constraints that jointly demonstrate unsatisfiability.
"""

from __future__ import (
    unicode_literals,
    absolute_import,
    print_function,
    division,
    )
str = type('')


import argparse
import hashlib
import itertools
import json
import sys
import unicodedata
from collections import namedtuple


ROOT = 'root'
STORAGE = 'storage'
STREAM = 'stream'


class MigrationError(Exception):
    """Base class for migration planning errors."""


def normalize_component(name):
    """
    Normalise one destination path component.

    Unicode NFC is applied, then Unicode casefold, then NFC again so
    canonically equivalent spellings compare alike and the operation is
    idempotent.
    """
    if not isinstance(name, str):
        name = str(name)
    return unicodedata.normalize(
        'NFC', unicodedata.normalize('NFC', name).casefold())


def normalize_path(components):
    """Normalise a sequence of destination path components."""
    return tuple(normalize_component(component) for component in components)


def path_text(components):
    """
    Render a path for display.

    The root is the empty string; other paths use ``/`` without a leading
    slash.  Original paths and normalised paths are both rendered this way.
    """
    return '/'.join(components)


class EntryRef(namedtuple('EntryRef', ('volume', 'entry'))):
    """
    Identity of an original directory entry.

    The entry number is assigned by the source file and is not affected by
    renames, normalization, or destination collisions.
    """
    __slots__ = ()

    def __str__(self):
        return '%s:%d' % self


class SourceEntry(object):
    """
    One directory entry in one source volume.

    ``entity`` is the live reader entity.  It is kept so payloads can be
    extracted later by original directory entry number, without looking the
    stream up through any destination path.
    """

    __slots__ = (
        'ref', 'name', 'kind', 'parent', 'children', 'entity', '_archive',
        )

    def __init__(self, archive, entity, index, parent):
        self._archive = archive
        self.entity = entity
        self.ref = EntryRef(archive.volume, index)
        self.name = entity.name
        self.parent = parent
        self.children = []
        if index == 0:
            self.kind = ROOT
        elif entity.isdir:
            self.kind = STORAGE
        elif entity.isfile:
            self.kind = STREAM
        else:
            # The frozen reader discards entries with invalid types; such an
            # entry cannot be addressed by a ticket either.
            self.kind = None

    @property
    def index(self):
        return self.ref.entry

    @property
    def isdir(self):
        return self.kind in (ROOT, STORAGE)

    @property
    def isfile(self):
        return self.kind == STREAM

    @property
    def original_path(self):
        result = []
        node = self
        while node.kind != ROOT:
            result.append(node.name)
            if node.parent is None:
                break
            node = self._archive.entries[node.parent]
        return tuple(reversed(result))

    @property
    def normalized_original_path(self):
        return normalize_path(self.original_path)

    def read(self):
        """Read this stream's bytes from the original volume."""
        if not self.isfile:
            raise MigrationError('%s is not a stream' % self.ref)
        with self._archive.reader.open(self.entity) as stream:
            return stream.read()

    def __repr__(self):
        return '<SourceEntry %s %s %r>' % (self.ref, self.kind, self.name)


class SourceArchive(object):
    """
    One open source compound document.

    Construction walks directory metadata only.  Stream bytes are read only by
    :meth:`extract` or by an explicit verification call.
    """

    def __init__(self, reader, volume, filename=None):
        self.reader = reader
        self.volume = volume
        self.filename = filename
        self.entries = {}
        self.root = None
        self._load()

    def _load(self):
        self.root = self._walk(self.reader.root, None)
        if self.root.kind != ROOT:
            raise MigrationError('%s has no root storage' % self.volume)
        # Build children in the frozen reader's tree order; a source path
        # lookup returns the first matching sibling in this order.
        stack = [self.root]
        seen = {self.root.ref}
        while stack:
            node = stack.pop()
            for child in node.entity:
                child_node = self.entries.get(child.index)
                if child_node is None:
                    child_node = self._walk(child, node.index)
                if child_node.ref not in seen:
                    node.children.append(child_node)
                    seen.add(child_node.ref)
                if child_node.isdir and child_node.ref not in seen:
                    stack.append(child_node)

    def _walk(self, entity, parent):
        existing = self.entries.get(entity.index)
        if existing is not None:
            return existing
        node = SourceEntry(self, entity, entity.index, parent)
        self.entries[entity.index] = node
        if node.isdir:
            for child in entity:
                if child.index not in self.entries:
                    self._walk(child, node.index)
        return node

    def __getitem__(self, index):
        return self.entries[index]

    def extract(self, index):
        """Extract a stream by original directory entry number."""
        return self.entries[index].read()

    def close(self):
        self.reader.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()


class ArchiveSet(object):
    """A collection of source volumes addressed by registry identifier."""

    def __init__(self, archives):
        self.archives = {}
        for archive in archives:
            if archive.volume in self.archives:
                raise MigrationError(
                    'duplicate volume identifier %r' % archive.volume)
            self.archives[archive.volume] = archive

    def __getitem__(self, volume):
        try:
            return self.archives[volume]
        except KeyError:
            raise MigrationError('unknown volume %r' % volume)

    def entry(self, ref):
        return self[ref.volume][ref.entry]

    def resolve_path(self, volume, path):
        """
        Resolve an original path exactly the way the frozen reader does.

        Components are separated by ``/``; bytes are decoded as latin-1;
        each component matches the first sibling whose ``str.lower()`` form
        equals the requested component's ``str.lower()`` form.  This is
        deliberately not NFC/casefold: an old receipt must address the same
        bytes and directory entry as the original file.
        """
        archive = self[volume]
        if isinstance(path, bytes):
            path = path.decode('latin-1')
        entity = archive.reader.root
        if not isinstance(path, str):
            path = str(path)
        for name in path.split('/'):
            if not name:
                continue
            wanted = name.lower()
            for child in entity:
                if child.name.lower() == wanted:
                    entity = child
                    break
            else:
                raise MigrationError(
                    'unable to resolve %r in volume %r with the frozen '
                    'reader\'s rules' % (path, volume))
        return EntryRef(volume, entity.index)

    def close(self):
        for archive in self.archives.values():
            archive.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()

    @classmethod
    def open_files(cls, volumes):
        """Open volumes from ``(identifier, filename)`` pairs."""
        from compoundfiles import CompoundFileReader
        archives = []
        try:
            for volume, filename in volumes:
                archives.append(SourceArchive(
                    CompoundFileReader(filename), volume, filename))
        except Exception:
            for archive in archives:
                archive.close()
            raise
        return cls(archives)


class Ticket(object):
    """
    One approval for one original directory entry.

    ``new_name`` and ``new_parent`` are optional and may be combined.
    ``new_parent`` is an :class:`EntryRef` naming the original entry that will
    be the destination parent.  ``fee`` is charged only when the ticket
    actually changes the entry's name or parent; a storage ticket carries its
    whole subtree for that one fee.
    """

    __slots__ = ('approval', 'target', 'new_name', 'new_parent', 'fee')

    def __init__(self, approval, target, new_name=None, new_parent=None,
                 fee=0):
        if not isinstance(target, EntryRef):
            target = EntryRef(*target)
        if new_parent is not None and not isinstance(new_parent, EntryRef):
            new_parent = EntryRef(*new_parent)
        if new_name is not None:
            if not isinstance(new_name, str):
                new_name = str(new_name)
            if '/' in new_name:
                raise MigrationError(
                    'approval %s: new name may not contain "/"' % approval)
        if fee < 0:
            raise MigrationError(
                'approval %s: fee may not be negative' % approval)
        self.approval = int(approval)
        self.target = target
        self.new_name = new_name
        self.new_parent = new_parent
        self.fee = int(fee)

    def __repr__(self):
        return '<Ticket %s %s name=%r parent=%r fee=%d>' % (
            self.approval, self.target, self.new_name, self.new_parent,
            self.fee)


class Receipt(object):
    """
    A sign-off that pins one entry's complete normalised destination path.

    With ``path=None`` the entry is pinned to the normalised form of its
    original path.  A receipt is a constraint, never an action: it does not
    appear in the executed-approval list and costs no fee.  ``path`` may be a
    string or a component sequence and is normalised like a destination path.
    """

    __slots__ = ('number', 'target', 'path')

    def __init__(self, number, target, path=None):
        if not isinstance(target, EntryRef):
            target = EntryRef(*target)
        self.number = number
        self.target = target
        if path is None:
            self.path = None
        elif isinstance(path, str):
            self.path = normalize_path(tuple(path.split('/')))
        else:
            self.path = normalize_path(tuple(path))

    def pinned_path(self, entry):
        return self.path if self.path is not None else (
            entry.normalized_original_path)

    def __repr__(self):
        return '<Receipt %s %s %r>' % (
            self.number, self.target, self.path)


class Action(object):
    """One executed approval in a plan."""

    __slots__ = ('ticket', 'entry', 'original_path', 'target_path')

    def __init__(self, ticket, entry, original_path, target_path):
        self.ticket = ticket
        self.entry = entry
        self.original_path = original_path
        self.target_path = target_path

    @property
    def approval(self):
        return self.ticket.approval

    @property
    def fee(self):
        return self.ticket.fee

    def as_dict(self):
        result = {
            'approval': self.ticket.approval,
            'volume': self.entry.ref.volume,
            'entry_index': self.entry.ref.entry,
            'original_path': path_text(self.entry.original_path),
            'target_path': path_text(self.target_path),
            'fee': self.ticket.fee,
            }
        if self.ticket.new_name is not None:
            result['new_name'] = self.ticket.new_name
        if self.ticket.new_parent is not None:
            result['new_parent'] = str(self.ticket.new_parent)
        return result

    def __repr__(self):
        return '<Action %s %s -> %r>' % (
            self.approval, self.entry.ref, path_text(self.target_path))


class Conflict(object):
    """
    A reason one placement cannot be accepted.

    ``kind`` is ``path_collision``, ``stream_over_directory``,
    ``parent_cycle``, ``protected_path``, ``invalid_parent``, or
    ``contradictory_tickets``.  ``path`` is a normalised destination path and
    ``chain`` is an original parent-child chain for cycles.
    """

    __slots__ = ('kind', 'entries', 'path', 'constraints', 'chain', 'detail')

    def __init__(self, kind, entries, path=None, constraints=None, chain=None,
                 detail=None):
        self.kind = kind
        self.entries = tuple(entries)
        self.path = path
        self.constraints = tuple(constraints or ())
        self.chain = tuple(chain or ())
        self.detail = detail

    def as_dict(self):
        result = {'kind': self.kind,
                  'entries': [str(entry) for entry in self.entries]}
        if self.path is not None:
            result['path'] = path_text(self.path)
        if self.constraints:
            result['constraints'] = list(self.constraints)
        if self.chain:
            result['chain'] = [str(ref) for ref in self.chain]
        if self.detail:
            result['detail'] = self.detail
        return result

    def __repr__(self):
        return '<Conflict %s %s %s>' % (
            self.kind, path_text(self.path) if self.path else '',
            ', '.join(str(entry) for entry in self.entries))


class Option(object):
    """
    One possible final state for a ticketed entry.

    ``tickets`` are the approvals actually executed to reach it.  The empty
    tuple is the no-change option and costs nothing.
    """

    __slots__ = ('name', 'parent', 'tickets', 'cost')

    def __init__(self, name, parent, tickets):
        self.name = name
        self.parent = parent
        self.tickets = tuple(sorted(tickets, key=lambda ticket: ticket.approval))
        self.cost = sum(ticket.fee for ticket in self.tickets)

    @property
    def approvals(self):
        return tuple(ticket.approval for ticket in self.tickets)

    @property
    def key(self):
        return (self.cost, self.approvals)

    def state(self, entry):
        name = self.name if self.name is not None else entry.name
        if self.parent is not None:
            parent = self.parent
        elif entry.parent is None:
            parent = None
        else:
            parent = EntryRef(entry.ref.volume, entry.parent)
        return name, parent

    def __repr__(self):
        return '<Option name=%r parent=%r tickets=%r>' % (
            self.name, self.parent, self.tickets)


def _ticket_effects(base_name, base_parent, tickets):
    """
    Apply selected tickets in approval order and return the final state plus
    the tickets that actually changed it.

    A ticket that merely repeats the then-current name and parent makes no
    move and costs nothing.
    """
    name = base_name
    parent = base_parent
    executed = []
    for ticket in sorted(tickets, key=lambda ticket: ticket.approval):
        before = (name, parent)
        if ticket.new_name is not None:
            name = ticket.new_name
        if ticket.new_parent is not None:
            parent = ticket.new_parent
        if (name, parent) != before:
            executed.append(ticket)
    return name, parent, executed


def _build_options(entry, base_parent, tickets):
    """
    Enumerate every final state reachable from at most two field-setting
    approvals.

    For each field (name, parent) only the highest-numbered approval that sets
    it matters for the final state; any third selected approval can therefore
    be dropped without changing state or raising cost.  Singletons and pairs
    are thus exhaustive for the optimum, and the no-change option is always
    present.
    """
    candidates = [Option(entry.name, base_parent, ())]

    def add(selected):
        name, parent, executed = _ticket_effects(
            entry.name, base_parent, selected)
        candidates.append(Option(name, parent, executed))

    for ticket in tickets:
        add((ticket,))
    for first, second in itertools.combinations(tickets, 2):
        add((first, second))
    best = []
    for option in candidates:
        state = option.state(entry)
        for index, other in enumerate(best):
            if other.state(entry) == state:
                if option.key < other.key:
                    best[index] = option
                break
        else:
            best.append(option)
    return best


class _Resolution(object):
    __slots__ = ('names', 'parents', 'paths', 'cycle')

    def __init__(self, names, parents, paths, cycle):
        self.names = names
        self.parents = parents
        self.paths = paths
        self.cycle = cycle


def _resolve(planner, selection):
    """
    Resolve final names, parents, and destination paths for every entry.

    ``selection`` maps :class:`EntryRef` to an option index.  Entries without a
    selection keep their original name and parent.
    """
    names = {}
    parents = {}
    for entry in planner.entries:
        if entry.ref in selection:
            option = planner.options[entry.ref][selection[entry.ref]]
            name, parent = option.state(entry)
        else:
            name = entry.name
            parent = planner._base_parent(entry)
        names[entry.ref] = normalize_component(name)
        parents[entry.ref] = parent

    paths = {}
    visiting = {}

    def resolve(ref):
        trail = []
        node = ref
        while True:
            if node in paths:
                result = paths[node]
                break
            if visiting.get(node):
                cycle = trail[trail.index(node):]
                return None, tuple(cycle)
            visiting[node] = True
            trail.append(node)
            entry = planner.by_ref.get(node)
            if entry is None:
                return None, (node,)
            if entry.kind == ROOT:
                paths[node] = ()
                result = ()
                break
            parent = parents[node]
            if parent is None:
                paths[node] = (names[node],)
                result = paths[node]
                break
            node = parent
        for member in reversed(trail):
            if member in paths:
                continue
            entry = planner.by_ref[member]
            parent = parents[member]
            if entry.kind == ROOT:
                paths[member] = ()
            elif parent is None:
                paths[member] = (names[member],)
            else:
                paths[member] = paths[parent] + (names[member],)
        return paths[ref], None

    cycle = None
    for entry in planner.entries:
        path, found = resolve(entry.ref)
        if found is not None:
            cycle = found
            break
    return _Resolution(names, parents, paths, cycle)


def _group(paths):
    groups = {}
    for ref, path in paths.items():
        if path is not None:
            groups.setdefault(path, []).append(ref)
    return groups


def _cycle_detail(planner, chain):
    """Render an original parent-child chain as path strings."""
    parts = []
    for ref in chain:
        entry = planner.by_ref.get(ref)
        if entry is None:
            parts.append(str(ref))
        else:
            parts.append('%s (%s)' % (path_text(entry.original_path), ref))
    return ' -> '.join(parts)


def m_check(planner, selection):
    """
    Check one complete assignment against every global rule.

    Returns ``(resolution, conflicts)``.  An empty conflict list means the
    assignment is a valid migration.  This is the final check applied to the
    merged selection from all independent components.
    """
    resolution = _resolve(planner, selection)
    if resolution.cycle is not None:
        return resolution, [Conflict(
            'parent_cycle',
            resolution.cycle,
            chain=resolution.cycle,
            detail=_cycle_detail(planner, resolution.cycle))]
    pins = planner.receipt_pins()
    conflicts = []
    for ref, pinned in pins.items():
        if ref not in resolution.paths:
            conflicts.append(Conflict(
                'protected_path', (ref,), path=pinned,
                detail='entry is unreachable in the source layout'))
        elif resolution.paths[ref] != pinned:
            conflicts.append(Conflict(
                'protected_path', (ref,), path=pinned,
                detail='receipt pins this entry elsewhere'))
    for path, refs in _group(resolution.paths).items():
        entries = [planner.by_ref[ref] for ref in refs if ref in planner.by_ref]
        streams = tuple(entry.ref for entry in entries if entry.isfile)
        dirs = tuple(entry.ref for entry in entries if entry.isdir)
        if len(streams) > 1:
            conflicts.append(Conflict(
                'path_collision', streams, path=path,
                detail='streams must have unique normalised paths'))
        if streams and dirs:
            conflicts.append(Conflict(
                'stream_over_directory', streams + dirs, path=path,
                detail='a stream may not occupy a directory path'))
        if len(dirs) > 1 and any(dir_ref in pins for dir_ref in dirs):
            conflicts.append(Conflict(
                'protected_path', dirs, path=path,
                detail='a signed directory cannot share this destination'))
    for ref, parent in resolution.parents.items():
        if parent is not None:
            parent_entry = planner.by_ref.get(parent)
            if parent_entry is None or parent_entry.isfile:
                conflicts.append(Conflict(
                    'invalid_parent', (ref, parent),
                    detail='a destination parent must be a storage'))
    return resolution, conflicts


class Plan(object):
    """
    The result of planning.

    ``status`` is ``'ok'`` or ``'unsatisfiable'``.  A plan keeps the source
    archives so :meth:`extract` can read a stream by volume and original
    directory entry number, independently of the manifest paths.
    """

    def __init__(self, status, actions=(), manifest=(), conflicts=(),
                 receipts=(), archives=None, total_cost=0, approvals=()):
        self.status = status
        self.actions = tuple(actions)
        self.manifest = tuple(manifest)
        self.conflicts = tuple(conflicts)
        self.receipts = tuple(receipts)
        self.archives = archives
        self.total_cost = total_cost
        self.approvals = tuple(approvals)

    @property
    def ok(self):
        return self.status == 'ok'

    def extract(self, volume, entry):
        """Read original bytes by volume and directory entry number."""
        if self.archives is None:
            raise MigrationError('source archives are no longer open')
        return self.archives[volume].extract(entry)

    def verify(self):
        """
        Read every manifest stream by its original entry number.

        Returns a mapping of ``(volume, entry_index)`` to SHA-256.  This is the
        only operation that reads payloads; planning itself does not.
        """
        digests = {}
        for row in self.manifest:
            data = self.extract(row.volume, row.entry_index)
            digests[(row.volume, row.entry_index)] = hashlib.sha256(
                data).hexdigest()
        return digests

    def as_dict(self):
        result = {
            'status': self.status,
            'total_cost': self.total_cost,
            'executed_approvals': list(self.approvals),
            'actions': [action.as_dict() for action in self.actions],
            'manifest': [
                {
                    'volume': row.volume,
                    'entry_index': row.entry_index,
                    'original_path': path_text(row.original_path),
                    'target_name': row.target_name,
                    'target_parent': path_text(row.target_parent),
                    'target_path': path_text(row.target_path),
                    'size': row.size,
                    }
                for row in self.manifest
                ],
            'receipts': [
                {
                    'number': receipt.number,
                    'entry': str(receipt.target),
                    'pinned_path': path_text(pinned),
                    }
                for receipt, pinned in self.receipts
                ],
            }
        if self.conflicts:
            result['conflicts'] = [
                self._conflict_dict(conflict) for conflict in self.conflicts]
        return result

    def _conflict_dict(self, conflict):
        item = conflict.as_dict()
        if conflict.chain:
            item['chain'] = [
                self._entry_text(ref) for ref in conflict.chain]
            item['detail'] = _cycle_detail_text(self, conflict.chain)
        return item

    def _entry_text(self, ref):
        archive = self.archives[ref.volume] if self.archives else None
        entry = archive.entries.get(ref.entry) if archive else None
        return (path_text(entry.original_path) if entry is not None
                else str(ref))

    def __repr__(self):
        return '<Plan %s cost=%d approvals=%r>' % (
            self.status, self.total_cost, self.approvals)


ManifestRow = namedtuple('ManifestRow', (
    'volume', 'entry_index', 'original_path', 'target_name',
    'target_parent', 'target_path', 'size',
    ))


def _cycle_detail_text(plan, chain):
    parts = []
    for ref in chain:
        archive = plan.archives[ref.volume] if plan.archives else None
        entry = archive.entries.get(ref.entry) if archive else None
        if entry is not None:
            parts.append('%s (%s)' % (path_text(entry.original_path), ref))
        else:
            parts.append(str(ref))
    return ' -> '.join(parts)


class MigrationPlanner(object):
    """
    Plans a migration from source archives plus tickets and receipts.

    Entry identities, options, and base destination paths are computed once
    from directory metadata.  Nothing here reads a stream payload.
    """

    def __init__(self, archives, tickets=(), receipts=()):
        if not isinstance(archives, ArchiveSet):
            raise TypeError('archives must be an ArchiveSet')
        self.archives = archives
        self.tickets = sorted(
            (ticket if isinstance(ticket, Ticket) else Ticket(*ticket)
             for ticket in tickets),
            key=lambda ticket: ticket.approval)
        self.receipts = [
            receipt if isinstance(receipt, Receipt) else Receipt(*receipt)
            for receipt in receipts
            ]
        self.entries = self._all_entries()
        self.by_ref = {entry.ref: entry for entry in self.entries}
        self.children = {entry.ref: [] for entry in self.entries}
        for entry in self.entries:
            if entry.parent is not None:
                parent = EntryRef(entry.ref.volume, entry.parent)
                if parent in self.children:
                    self.children[parent].append(entry)
        self.tickets_by_ref = {}
        for ticket in self.tickets:
            self.tickets_by_ref.setdefault(ticket.target, []).append(ticket)
        self.receipts_by_ref = {}
        for receipt in self.receipts:
            self.receipts_by_ref.setdefault(receipt.target, []).append(
                receipt)
        self._validate_registry()
        self.options = {}
        for entry in self.entries:
            tickets = self.tickets_by_ref.get(entry.ref, ())
            if tickets:
                self.options[entry.ref] = _build_options(
                    entry, self._base_parent(entry), tickets)
            else:
                self.options[entry.ref] = [
                    Option(entry.name, self._base_parent(entry), ())]
        self._receipt_pins_cache = None
        self._last_conflicts = []
        self._find_seed()

    # -- setup ------------------------------------------------------------

    def _all_entries(self):
        result = []
        for volume in sorted(self.archives.archives):
            archive = self.archives[volume]
            result.extend(sorted(
                (entry for entry in archive.entries.values()
                 if entry.kind is not None),
                key=lambda entry: entry.index))
        return result

    def _validate_registry(self):
        approvals = set()
        for ticket in self.tickets:
            if ticket.approval in approvals:
                raise MigrationError(
                    'duplicate approval number %s' % ticket.approval)
            approvals.add(ticket.approval)
            entry = self.by_ref.get(ticket.target)
            if entry is None:
                raise MigrationError(
                    'approval %s targets unknown entry %s' % (
                        ticket.approval, ticket.target))
            if entry.kind == ROOT and ticket.new_name is not None:
                raise MigrationError(
                    'approval %s may not rename the root storage' %
                    ticket.approval)
            if ticket.new_parent is not None:
                parent = self.by_ref.get(ticket.new_parent)
                if parent is None or not parent.isdir:
                    raise MigrationError(
                        'approval %s targets a non-storage parent %s' % (
                            ticket.approval, ticket.new_parent))
        numbers = set()
        for receipt in self.receipts:
            if receipt.number in numbers:
                raise MigrationError(
                    'duplicate receipt number %s' % receipt.number)
            numbers.add(receipt.number)
            entry = self.by_ref.get(receipt.target)
            if entry is None:
                raise MigrationError(
                    'receipt %s targets unknown entry %s' % (
                        receipt.number, receipt.target))

    def _base_parent(self, entry):
        if entry.parent is None:
            return None
        return EntryRef(entry.ref.volume, entry.parent)

    def _base_path(self, entry):
        """Normalised path an untouched entry would take."""
        return entry.normalized_original_path

    def receipt_pins(self):
        if self._receipt_pins_cache is None:
            self._receipt_pins_cache = {
                receipt.target: receipt.pinned_path(
                    self.by_ref[receipt.target])
                for receipt in self.receipts
                }
        return self._receipt_pins_cache

    def _find_seed(self):
        """
        Find conflicts among entries that cannot change path.

        A stream with no ticket is fixed unless an ancestor storage has a
        ticket or a receipt.  The common case is two unticketed streams
        colliding before any choice is made.
        """
        self.mobile = set()
        for ref in self.tickets_by_ref:
            if len(self.options[ref]) > 1:
                self._mark_subtree(self.by_ref[ref])
        for ref in self.receipts_by_ref:
            self._mark_subtree(self.by_ref[ref])
        self.fixed_conflicts = []
        dirs = {}
        streams = {}
        for entry in self.entries:
            if entry.ref in self.mobile:
                continue
            path = self._base_path(entry)
            if entry.isdir:
                dirs.setdefault(path, []).append(entry.ref)
            elif entry.isfile:
                streams.setdefault(path, []).append(entry.ref)
        for path, refs in streams.items():
            if len(refs) > 1:
                self.fixed_conflicts.append(Conflict(
                    'path_collision', refs, path=path,
                    detail='no approval can separate these streams'))
            if path in dirs:
                self.fixed_conflicts.append(Conflict(
                    'stream_over_directory', refs + tuple(dirs[path]),
                    path=path,
                    detail='no approval can move this stream off a '
                           'directory path'))

    def _mark_subtree(self, entry):
        if entry.ref in self.mobile:
            return
        self.mobile.add(entry.ref)
        for child in self.children.get(entry.ref, ()):
            self._mark_subtree(child)

    def _components(self):
        """
        Partition movable entries into independent destination clusters.

        Two movable entries interact when their selected states could land
        under the same normalised directory path, or when one is the movable
        source ancestor of the other (so a subtree move changes the other's
        path).  Entries whose parents are fixed and distinct are independent:
        no choice in one cluster can change a path in another.
        """
        mobile = [entry for entry in self.entries
                  if entry.ref in self.mobile]
        if not mobile:
            return []
        classes = {entry.ref: entry.ref for entry in mobile}

        def find(ref):
            while classes[ref] != ref:
                classes[ref] = classes[classes[ref]]
                ref = classes[ref]
            return ref

        def union(left, right):
            if left not in classes or right not in classes:
                return
            a, b = find(left), find(right)
            if a != b:
                classes[b] = a

        # Candidate destination directory key for every option.
        keys = {}
        for entry in mobile:
            base_key = self._base_path(entry)[:-1]
            keys.setdefault(('base', base_key), set()).add(entry.ref)
            for option in self.options.get(entry.ref, ()):
                name, parent = option.state(entry)
                if parent is None:
                    key = ()
                elif parent in classes:
                    # Resolved later through the parent's own choice.
                    union(entry.ref, parent)
                    continue
                else:
                    key = self._base_path(self.by_ref[parent]) + (
                        normalize_component(name),)
                keys.setdefault(key, set()).add(entry.ref)
            for receipt in self.receipts_by_ref.get(entry.ref, ()):
                path = receipt.pinned_path(entry)
                keys.setdefault(('pinned', path[:-1]), set()).add(entry.ref)
        # Entries whose candidate directories collide share a cluster.
        for refs in keys.values():
            refs = sorted(refs, key=lambda ref: (ref.volume, ref.entry))
            for extra in refs[1:]:
                union(refs[0], extra)
        # A movable ancestor and descendant share a cluster: moving the
        # storage moves the descendant's entire path.
        for entry in mobile:
            node = entry
            seen = set()
            while node.kind != ROOT and node.parent is not None:
                parent = EntryRef(node.ref.volume, node.parent)
                if parent in classes:
                    union(entry.ref, parent)
                    break
                if parent in seen or parent not in self.by_ref:
                    break
                seen.add(parent)
                node = self.by_ref[parent]
        groups = {}
        for entry in mobile:
            groups.setdefault(find(entry.ref), []).append(entry.ref)
        return [sorted(group, key=lambda ref: (ref.volume, ref.entry))
                for group in groups.values()]

    # -- planning ---------------------------------------------------------

    def plan(self):
        if self.fixed_conflicts:
            return self._unsatisfiable(self.fixed_conflicts, None)

        components = self._components()
        choices = []
        for component in components:
            variables = [
                ref for ref in component
                if len(self.options[ref]) > 1
                ]
            if not variables:
                continue
            # Entries with receipts are most constrained; search them first.
            variables.sort(key=lambda ref: (
                -len(self.receipts_by_ref.get(ref, ())),
                len(self.options[ref]), ref.volume, ref.entry))
            search = _Search(self, variables, component)
            solution = search.run()
            if solution is None:
                self._last_conflicts = search.evidence()
                return self._unsatisfiable(
                    solution_conflicts=self._last_conflicts,
                    component=component)
            selection, cost, approvals, resolution = solution
            choices.append((selection, cost, approvals))
        if not choices:
            selection, cost, approvals, resolution = {}, 0, (), None
        else:
            # Approval numbers are disjoint across independent components, so
            # the sorted union comparison is exact.
            best = None
            for item in itertools.product(*[
                    [(sel, c, app)] for sel, c, app in choices]):
                sel = {}
                for part in item:
                    sel.update(part[0])
                cost = sum(part[1] for part in item)
                approvals = tuple(sorted(
                    approval for part in item for approval in part[2]))
                key = (cost, approvals)
                if best is None or key < best[0]:
                    best = (key, sel, cost, approvals)
            _, selection, cost, approvals = best
            resolution = _resolve(self, selection)
            final, conflicts = m_check(self, selection)
            if conflicts:
                # Components are supposed to be independent; if the merged
                # assignment still conflicts, report the evidence rather than
                # emit an invalid plan.
                return self._unsatisfiable(
                    solution_conflicts=conflicts)
            resolution = final

        actions = self._actions(selection, resolution)
        manifest = self._manifest(resolution)
        receipts = tuple(
            (receipt, receipt.pinned_path(self.by_ref[receipt.target]))
            for receipt in self.receipts)
        return Plan(
            'ok', actions=actions, manifest=manifest, receipts=receipts,
            archives=self.archives, total_cost=cost, approvals=approvals)

    def _actions(self, selection, resolution):
        actions = []
        for ref, option_index in selection.items():
            entry = self.by_ref[ref]
            option = self.options[ref][option_index]
            for ticket in option.tickets:
                actions.append(Action(
                    ticket, entry, entry.normalized_original_path,
                    resolution.paths[ref]))
        actions.sort(key=lambda action: action.approval)
        return tuple(actions)

    def _manifest(self, resolution):
        rows = []
        for entry in self.entries:
            if not entry.isfile:
                continue
            path = resolution.paths.get(entry.ref)
            if path is None:
                raise MigrationError(
                    'stream %s has no destination path' % entry.ref)
            rows.append(ManifestRow(
                entry.ref.volume,
                entry.ref.entry,
                entry.original_path,
                resolution.names[entry.ref],
                path[:-1],
                path,
                entry.entity.size,
                ))
        return tuple(rows)

    def _unsatisfiable(self, conflicts=None, component=None,
                       solution_conflicts=None):
        if solution_conflicts:
            conflicts = solution_conflicts
        if not conflicts:
            conflicts = [Conflict(
                'contradictory_tickets',
                [entry.ref for entry in self.entries if entry.isfile])]
        if component:
            wanted = set(component)
            filtered = [conflict for conflict in conflicts
                        if any(ref in wanted for ref in conflict.entries)]
            conflicts = filtered or conflicts
        conflicts = _evidence(self, conflicts)
        return Plan(
            'unsatisfiable', conflicts=conflicts, archives=self.archives,
            receipts=tuple(
                (receipt, receipt.pinned_path(self.by_ref[receipt.target]))
                for receipt in self.receipts))


class _Search(object):
    """
    Depth-first branch-and-bound over the movable entries of one component.

    The objective is ``(total fee, tuple(sorted executed approvals))``.
    Options are tried in ascending objective order, so the first complete
    valid assignment that reaches the best fee is already the
    lexicographically earliest one; later assignments at the same fee cannot
    beat it and are skipped.  Entries outside the component are resolved with
    their unselected state; components share no destination paths by
    construction, so this is exact.
    """

    def __init__(self, planner, variables, component):
        self.planner = planner
        self.variables = variables
        self.component = set(component)
        self.best = None
        self.best_key = None
        self.best_conflicts = []
        self.selection = {}

    def run(self):
        # Descending with an empty selection first means a valid zero-fee plan
        # is found without branching.
        self._descend(0, 0)
        return self.best

    def evidence(self):
        planner = self.planner
        if self.best_conflicts:
            return _evidence(planner, self.best_conflicts)
        return [Conflict(
            'contradictory_tickets',
            [entry.ref for entry in planner.entries
             if entry.isfile and entry.ref in self.component])]

    def _ordered_options(self, ref):
        return sorted(
            enumerate(self.planner.options[ref]),
            key=lambda pair: (pair[1].cost, pair[1].approvals))

    def _leaf(self, cost):
        resolved, conflicts = _local_check(
            self.planner, self.selection, self.component)
        if conflicts:
            self._remember_conflicts(conflicts)
            return
        if resolved.cycle is not None:
            self._remember_conflicts([Conflict(
                'parent_cycle', resolved.cycle, chain=resolved.cycle,
                detail=_cycle_detail(self.planner, resolved.cycle))])
            return
        approvals = self._approvals()
        key = (cost, approvals)
        if self.best_key is None or key < self.best_key:
            self.best_key = key
            self.best = (
                dict(self.selection), cost, approvals, resolved)

    def _approvals(self):
        result = []
        for ref, option_index in self.selection.items():
            result.extend(
                self.planner.options[ref][option_index].approvals)
        return tuple(sorted(result))

    def _descend(self, index, cost):
        if self.best_key is not None and cost > self.best_key[0]:
            return
        if index == len(self.variables):
            self._leaf(cost)
            return
        ref = self.variables[index]
        for option_index, option in self._ordered_options(ref):
            self.selection[ref] = option_index
            next_cost = cost + option.cost
            if (self.best_key is not None
                    and next_cost > self.best_key[0]):
                del self.selection[ref]
                break
            self._descend(index + 1, next_cost)
            del self.selection[ref]

    def _remember_conflicts(self, conflicts):
        """
        Accumulate counterexamples seen during the search.

        A conflict involving three or more entries is acceptable evidence.
        Different causes (a cycle, a pinned path, a collision) must all be
        kept: dropping one because another happened to be smaller can hide
        the only jointly sufficient proof.
        """
        for conflict in conflicts:
            if not any(
                    other.kind == conflict.kind
                    and other.path == conflict.path
                    and other.chain == conflict.chain
                    and other.entries == conflict.entries
                    for other in self.best_conflicts):
                self.best_conflicts.append(conflict)

def ref_from_json(value, default_volume=None):
    """Build an EntryRef from ``{"volume": .., "entry": ..}`` or ``[v, e]``."""
    if isinstance(value, EntryRef):
        return value
    if isinstance(value, dict):
        volume = value.get('volume', default_volume)
        entry = value.get('entry', value.get('index'))
    elif isinstance(value, (list, tuple)) and len(value) == 2:
        volume, entry = value
    else:
        raise MigrationError('invalid entry reference %r' % (value,))
    if volume is None or entry is None:
        raise MigrationError(
            'entry reference needs a volume and an entry number: %r' % (
                value,))
    return EntryRef(volume, int(entry))


def planner_from_registry(registry):
    """
    Open volumes and build a planner from a JSON-compatible registry.

    The registry is a mapping with ``volumes`` (``id``/``path`` pairs) and
    optional ``tickets`` and ``receipts`` lists.  Entry references are
    ``(volume, directory entry number)`` pairs; a path is never an identity.
    """
    volumes = [
        (volume['id'], volume['path'])
        for volume in registry['volumes']
        ]
    archives = ArchiveSet.open_files(volumes)
    try:
        tickets = []
        for item in registry.get('tickets', ()):
            tickets.append(Ticket(
                item['approval'],
                ref_from_json(item.get('target', item)),
                item.get('new_name'),
                (ref_from_json(item['new_parent'])
                 if item.get('new_parent') is not None else None),
                item.get('fee', 0)))
        receipts = []
        for item in registry.get('receipts', ()):
            receipts.append(Receipt(
                item['number'],
                ref_from_json(item.get('target', item)),
                item.get('path')))
    except Exception:
        archives.close()
        raise
    return MigrationPlanner(archives, tickets, receipts)


def _format_table(plan):
    lines = []
    lines.append('status: %s' % plan.status)
    if plan.ok:
        lines.append('total fee: %d' % plan.total_cost)
        lines.append('executed approvals: %s' % (
            ', '.join(str(a) for a in plan.approvals) or '(none)'))
        lines.append('')
        lines.append('manifest:')
        for row in plan.manifest:
            lines.append('  %s#%d  %s  ->  name=%s parent=%s' % (
                row.volume, row.entry_index, path_text(row.original_path),
                row.target_name, path_text(row.target_parent) or '.'))
        if plan.actions:
            lines.append('')
            lines.append('actions:')
            for action in plan.actions:
                lines.append('  approval %d: %s#%d %s -> %s (fee %d)' % (
                    action.approval, action.entry.ref.volume,
                    action.entry.ref.entry,
                    path_text(action.entry.original_path),
                    path_text(action.target_path), action.fee))
    else:
        lines.append('')
        lines.append('conflicts:')
        for conflict in plan.conflicts:
            lines.append('  %s: %s' % (
                conflict.kind, ', '.join(
                    str(entry) for entry in conflict.entries)))
            if conflict.path:
                lines.append('    path: %s' % path_text(conflict.path))
            if conflict.chain:
                lines.append('    chain: %s' % _cycle_detail_text(
                    plan, conflict.chain))
            if conflict.constraints:
                lines.append('    constraints: %s' % ', '.join(
                    conflict.constraints))
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Plan a compound-document migration from a registry.')
    parser.add_argument(
        'registry', help='JSON registry of volumes, tickets and receipts')
    parser.add_argument(
        '--format', choices=('text', 'json'), default='text',
        help='output format (default: text)')
    parser.add_argument(
        '--verify', action='store_true',
        help='re-read every manifest stream by original entry number')
    args = parser.parse_args(argv)
    with open(args.registry, 'r') as stream:
        registry = json.load(stream)
    planner = planner_from_registry(registry)
    try:
        plan = planner.plan()
        if args.format == 'json':
            sys.stdout.write(json.dumps(
                plan.as_dict(), ensure_ascii=False, indent=2, sort_keys=True))
            sys.stdout.write('\n')
        else:
            sys.stdout.write(_format_table(plan) + '\n')
        if args.verify:
            if not plan.ok:
                sys.stderr.write('cannot verify an unsatisfiable plan\n')
                return 2
            plan.verify()
        return 0 if plan.ok else 1
    finally:
        planner.archives.close()


if __name__ == '__main__':
    sys.exit(main())


def _evidence(planner, conflicts):
    """
    Turn concrete conflicts into a jointly sufficient counterexample.

    For a path collision or a stream-over-directory conflict, the path is the
    normalised destination path shared by every named entry.  For a cycle the
    chain is the original parent-child chain that closes the loop.  A
    ``protected_path`` conflict names the signed entry and the pinned path;
    its ``constraints`` string records which receipt number produced the pin.
    At least one entry from each conflicting group is kept, so evidence for a
    collision involving three or more entries covers all of them.
    """
    receipts = planner.receipts_by_ref
    result = []
    seen = set()
    for conflict in conflicts:
        constraint = list(conflict.constraints)
        if conflict.kind == 'protected_path':
            for ref in conflict.entries:
                for receipt in receipts.get(ref, ()):
                    item = 'receipt:%s' % receipt.number
                    if item not in constraint:
                        constraint.append(item)
        if conflict.kind in ('path_collision', 'stream_over_directory'):
            entries = tuple(conflict.entries)
        elif conflict.kind == 'parent_cycle':
            entries = tuple(conflict.entries)
        else:
            entries = tuple(conflict.entries)
        key = (conflict.kind, conflict.path, entries, tuple(constraint))
        if key in seen:
            continue
        seen.add(key)
        result.append(Conflict(
            conflict.kind, entries, path=conflict.path,
            constraints=constraint, chain=conflict.chain,
            detail=conflict.detail))
    # A collision at a pinned path is only conclusive when the receipt that
    # pins it is also named.  If the pinning entry is not in the reported
    # group, append it so the evidence can be checked directly.
    augmented = []
    for conflict in result:
        refs = list(conflict.entries)
        constraints = list(conflict.constraints)
        if conflict.path is not None:
            for signed_ref, pinned in planner.receipt_pins().items():
                if pinned == conflict.path and signed_ref not in refs:
                    refs.append(signed_ref)
                    for receipt in receipts.get(signed_ref, ()):
                        item = 'receipt:%s' % receipt.number
                        if item not in constraints:
                            constraints.append(item)
        augmented.append(Conflict(
            conflict.kind, tuple(refs), path=conflict.path,
            constraints=constraints, chain=conflict.chain,
            detail=conflict.detail))
    return augmented
    # Prefer the smallest sufficient set: drop groups fully subsumed by
    # another conflict of the same kind and path.
    minimal = []
    for conflict in result:
        subsumed = False
        for other in minimal:
            if (other.kind == conflict.kind
                    and other.path == conflict.path
                    and set(conflict.entries) <= set(other.entries)):
                subsumed = True
                break
        if not subsumed:
            minimal.append(conflict)
    return minimal


def _local_check(planner, selection, component):
    """
    Check only whether the component's own choices are internally valid.

    Pinned receipts are global and always enforced.  Cycle detection is
    global too, because a chosen parent can lie outside the component and
    still close a loop through the source tree.  Destination collisions only
    matter here when two or more *movable* entries of this component share a
    path, or when one of this component's streams sits on a directory path.
    A collision with a fixed entry from another component is left for the
    final global check, where the merged assignment is validated.
    """
    resolution = _resolve(planner, selection)
    component = set(component)
    if resolution.cycle is not None:
        return resolution, [Conflict(
            'parent_cycle', resolution.cycle, chain=resolution.cycle,
            detail=_cycle_detail(planner, resolution.cycle))]
    pins = planner.receipt_pins()
    conflicts = []
    for ref, pinned in pins.items():
        if ref not in resolution.paths:
            conflicts.append(Conflict(
                'protected_path', (ref,), path=pinned,
                detail='entry is unreachable in the source layout'))
        elif resolution.paths[ref] != pinned:
            conflicts.append(Conflict(
                'protected_path', (ref,), path=pinned,
                detail='receipt pins this entry elsewhere'))
    for path, refs in _group(resolution.paths).items():
        entries = [planner.by_ref[ref] for ref in refs if ref in planner.by_ref]
        streams = [entry.ref for entry in entries if entry.isfile]
        dirs = [entry.ref for entry in entries if entry.isdir]
        inside_streams = [ref for ref in streams if ref in component]
        inside_dirs = [ref for ref in dirs if ref in component]
        # A path group is this component's concern when at least one inside
        # entry participates and the group has more than one stream, or a
        # stream and a directory.  The other members may well be fixed
        # entries from another component: their paths still collide.
        if inside_streams and len(streams) > 1:
            conflicts.append(Conflict(
                'path_collision', tuple(streams), path=path,
                detail='streams must have unique normalised paths'))
        elif inside_streams and dirs:
            conflicts.append(Conflict(
                'stream_over_directory', tuple(streams) + tuple(dirs),
                path=path,
                detail='a stream may not occupy a directory path'))
        if len(inside_dirs) > 1 and any(ref in pins for ref in inside_dirs):
            conflicts.append(Conflict(
                'protected_path', tuple(dirs), path=path,
                detail='a signed directory cannot share this destination'))
    for ref, parent in resolution.parents.items():
        if ref not in component:
            continue
        if parent is not None:
            parent_entry = planner.by_ref.get(parent)
            if parent_entry is None or parent_entry.isfile:
                conflicts.append(Conflict(
                    'invalid_parent', (ref, parent),
                    detail='a destination parent must be a storage'))
    return resolution, conflicts
