# -*- coding: utf-8 -*-
"""Versioned routing tables for the archive intake desk.

This module builds on :mod:`pygtrie` rather than changing it.  A routing
table ("分流表") is a :class:`pygtrie.StringTrie` whose keys are paths and
whose values are signed rule receipts ("回单").  Versions are mutated with
ordinary :class:`pygtrie.Trie` operations and therefore inherit their exact
semantics:

* assigning to a single key replaces only that key's value,
* deleting a single key removes only that key's value,
* assigning to a ``key:`` slice clears the whole subtrie and then stores the
  new value at the key,
* deleting a ``key:`` slice clears the subtrie including the key itself.

A registered slip ("登记件") is an item number plus a directory path.  In a
version its effective rule is the one stored at the longest valued prefix of
its path (``pygtrie``'s ``longest_prefix``); without such a prefix the slip is
pending ("待分流").  Rules are identified by their signed receipt number; a
rule's path is kept only for inspection, so two rules never merge just
because they print the same department name.

The summaries in :meth:`RoutingArchive.changes` never resolve items one by
one.  They first derive the *change blocks* of the two rule tries -- maximal
regions whose effective rule pair differs -- then add up the compact
registration index under those blocks and subtract the blocks nested below.
Directories outside changed blocks, including unchanged directory slices
under a changed rule, are never visited one by one.  Registration data is
built once and reused across every comparison; rule batches are copied only
when a new version is derived, not together with the register.
"""

import collections
import heapq

import pygtrie

__all__ = (
    'Rule', 'ItemRules', 'ChangeGroup', 'RoutingArchive',
    'RoutingVersions', 'VersionedRouting',
)

_SENTINEL = pygtrie._SENTINEL  # "no value" marker used by pygtrie nodes.


class Rule(collections.namedtuple('Rule', ('path', 'receipt'))):
    """The rule effective at a path: its stored path and receipt number.

    ``Rule(None, None)`` means no rule applies and the slip is pending.
    Receipt numbers are the signed identifiers; the path is retained so
    callers can tell apart rules which happen to share a department name.
    """

    __slots__ = ()

    @property
    def pending(self):
        """Whether no rule applies."""
        return self.path is None

    @property
    def original_receipt(self):
        """The receipt number of the signed rule."""
        return self.receipt


class ItemRules(collections.namedtuple('ItemRules', ('path', 'old', 'new'))):
    """Effective rules of one registered path (or item) in two versions."""

    __slots__ = ()

    @property
    def changed(self):
        """Whether the effective rule differs between the two versions."""
        return _rule_changed(self.old, self.new)


class ChangeGroup(collections.namedtuple('ChangeGroup',
                                        ('count', 'min_item_id'))):
    """Number of actually changed slips and the smallest item number."""

    __slots__ = ()

    @property
    def minimum(self):
        """Smallest item number in the group."""
        return self.min_item_id

    smallest = minimum
    min_item = minimum


def _rule_changed(old, new):
    """Whether a slip's effective rule changed between the two versions."""
    if old.path is None and new.path is None:
        return False
    if old.path is None or new.path is None:
        return True
    return old.receipt != new.receipt


def _less(a, b):
    """Minimum of two item numbers, treating ``_SENTINEL`` as missing."""
    if a is _SENTINEL:
        return b
    if b is _SENTINEL:
        return a
    return a if a <= b else b


def _parts(separator, path):
    if isinstance(path, (str, bytes)):
        return path.split(separator)
    return list(path)


def _sort_key(value):
    """A total ordering for receipts/item numbers of mixed types."""
    if value is None:
        return (0, 0, '')
    if isinstance(value, (int, float)):
        return (1, value, '')
    return (2, 0, str(value))


class _IndexNode(object):
    """Compact registration node: direct and subtree statistics."""
    __slots__ = ('children', 'count', 'minimum', 'subtree_count', 'subtree_min')

    def __init__(self):
        self.children = {}
        self.count = 0
        self.minimum = _SENTINEL
        self.subtree_count = 0
        self.subtree_min = _SENTINEL


class _RegistrationIndex(object):
    """Item numbers indexed by directory path without per-slip trie nodes.

    Repeated registration of one directory collapses to a single node holding
    a count and the minimum item number, so millions of slips in one directory
    occupy one node.
    """

    def __init__(self, separator):
        self.separator = separator
        self._root = _IndexNode()
        self._paths = {}

    def add(self, item_id, path):
        """Registers one item number at a path, rejecting conflicting reuse."""
        parts = _parts(self.separator, path)
        key = self.separator.join(parts)
        previous = self._paths.get(item_id, _SENTINEL)
        if previous is not _SENTINEL:
            if previous == key:
                return
            raise ValueError('item %r registered at both %r and %r'
                             % (item_id, previous, key))
        self._paths[item_id] = key
        node = self._root
        trace = [node]
        for step in parts:
            child = node.children.get(step)
            if child is None:
                child = _IndexNode()
                node.children[step] = child
            trace.append(child)
            node = child
        node.count += 1
        for current in trace:
            current.subtree_count += 1
            current.subtree_min = _less(current.subtree_min, item_id)
        node.minimum = _less(node.minimum, item_id)

    def path(self, item_id):
        """Returns the path registered for an item number."""
        return self._paths[item_id]

    def __len__(self):
        return len(self._paths)

    @property
    def root(self):
        """Root of the compact index tree."""
        return self._root

    def node(self, parts):
        """Returns the index node at ``parts`` or ``None``."""
        node = self._root
        for step in parts:
            node = node.children.get(step)
            if node is None:
                return None
        return node

    def count(self, parts):
        """Number of registrations at or below ``parts``."""
        node = self.node(parts)
        return 0 if node is None else node.subtree_count

    def min_excluding(self, parts, excluded):
        """Minimum item number under ``parts`` outside excluded subtrees.

        ``excluded`` is a set of component tuples whose entire registered
        subtrees are skipped.  Subtrees are visited best-first by their
        minimum item number, so branches which cannot hold a smaller number
        than the best found are pruned without being walked.
        """
        node = self.node(parts)
        if node is None:
            return _SENTINEL
        best = _SENTINEL
        heap = []
        sequence = 0
        heapq.heappush(heap, (node.subtree_min, sequence, node, tuple(parts)))
        while heap:
            minimum, _, current, current_parts = heapq.heappop(heap)
            if current_parts in excluded:
                continue
            if best is not _SENTINEL and minimum is not _SENTINEL and minimum >= best:
                break
            best = _less(best, current.minimum)
            if best is not _SENTINEL and current.subtree_min is not _SENTINEL:
                if current.subtree_min > best:
                    continue
            for step, child in current.children.items():
                sequence += 1
                heapq.heappush(heap, (child.subtree_min, sequence, child,
                                      current_parts + (step,)))
        return best


class _Fingerprinter(object):
    """Interns exact structural fingerprints of rule subtries.

    Equal fingerprints mean equal subtries, so an unchanged rule directory
    slice can be dismissed in one step instead of being walked rule by rule.
    """

    def __init__(self):
        self._table = {}

    def __call__(self, node):
        if node is None:
            return 0
        key = (node.value, frozenset((step, self(child))
                                     for step, child in node.children.items()))
        fingerprint = self._table.get(key)
        if fingerprint is None:
            fingerprint = len(self._table) + 1
            self._table[key] = fingerprint
        return fingerprint


class _Block(object):
    """A maximal region of paths whose effective rule pair is constant."""
    __slots__ = ('parts', 'old', 'new', 'children')

    def __init__(self, parts, old, new):
        self.parts = parts
        self.old = old
        self.new = new
        self.children = []


def _has_value(node):
    return node is not None and node.value is not _SENTINEL


def _node_rule(separator, parts, node, inherited):
    if node is not None and node.value is not _SENTINEL:
        return Rule(separator.join(parts), node.value)
    return inherited


def _build_blocks(separator, old_trie, new_trie, fingerprint):
    """Partitions both rule tries into maximal constant-effective-rule blocks.

    Only rule nodes are walked, and structurally equal subtries are skipped
    whole, since equal rules cannot change any slip's effective rule.  Each
    block records only its nearest differing descendants.
    """
    old_root = old_trie._root  # pylint: disable=protected-access
    new_root = new_trie._root  # pylint: disable=protected-access
    old_effective = _node_rule(separator, [], old_root, Rule(None, None))
    new_effective = _node_rule(separator, [], new_root, Rule(None, None))
    root = _Block((), old_effective, new_effective)
    blocks = [root]
    stack = [((), old_root, new_root, root, old_effective, new_effective)]
    while stack:
        parts, old_node, new_node, current, old_effective, new_effective = stack.pop()
        old_children = {} if old_node is None else old_node.children
        new_children = {} if new_node is None else new_node.children
        for step in old_children.keys() | new_children.keys():
            child_old = old_children.get(step)
            child_new = new_children.get(step)
            child_parts = parts + (step,)
            child_old_effective = _node_rule(separator, child_parts,
                                             child_old, old_effective)
            child_new_effective = _node_rule(separator, child_parts,
                                             child_new, new_effective)
            same_pair = (child_old_effective == current.old and
                         child_new_effective == current.new)
            equal_subtree = (fingerprint(child_old) == fingerprint(child_new))
            # Equal subtrees cannot change any effective rule.  Under an
            # unchanged pair nothing below matters.  At the start of a new
            # block a valued root masks the whole subtree; without a value,
            # deeper equal rules still form excluded sub-blocks.
            if same_pair:
                if not equal_subtree:
                    stack.append((child_parts, child_old, child_new, current,
                                  child_old_effective, child_new_effective))
                continue
            block = _Block(child_parts, child_old_effective,
                           child_new_effective)
            current.children.append(block)
            blocks.append(block)
            if equal_subtree and _has_value(child_old):
                # The whole subtree keeps this pair; nothing below changes.
                continue
            stack.append((child_parts, child_old, child_new, block,
                          child_old_effective, child_new_effective))
    return blocks


class _ChangeStats(object):
    """Accumulates changed item counts by old and new receipt number."""

    def __init__(self):
        self._groups = {}

    def add(self, count, minimum, old, new):
        if count == 0:
            return
        key = (old.receipt, new.receipt)
        group = self._groups.get(key)
        if group is None:
            self._groups[key] = [count, minimum]
        else:
            group[0] += count
            group[1] = _less(group[1], minimum)

    def result(self):
        """Returns an ordered ``{(old, new): ChangeGroup}`` mapping."""
        items = sorted(self._groups.items(),
                       key=lambda item: (_sort_key(item[1][1]),
                                         _sort_key(item[0][0]),
                                         _sort_key(item[0][1])))
        return collections.OrderedDict(
            (key, ChangeGroup(count, minimum))
            for key, (count, minimum) in items)


def _change_paths(blocks):
    """Maps receipts appearing in a diff to the rule paths that carry them."""
    old_paths = {}
    new_paths = {}
    for block in blocks:
        if not _rule_changed(block.old, block.new):
            continue
        if not block.old.pending:
            old_paths.setdefault(block.old.receipt, set()).add(block.old.path)
        if not block.new.pending:
            new_paths.setdefault(block.new.receipt, set()).add(block.new.path)
    return old_paths, new_paths


def _rule_for_receipt(paths, receipt):
    """A display rule for ``receipt``; ambiguous paths become a tuple."""
    if receipt is None:
        return Rule(None, None)
    candidates = sorted(paths.get(receipt, ()))
    if len(candidates) == 1:
        return Rule(candidates[0], receipt)
    return Rule(tuple(candidates), receipt)


def _accumulate_changes(blocks, index, stats):
    """Adds each changed block's exclusive registrations to ``stats``."""
    for block in blocks:
        if not _rule_changed(block.old, block.new):
            continue
        node = index.node(block.parts)
        if node is None:
            continue
        count = node.subtree_count
        excluded = set()
        for child in block.children:
            child_node = index.node(child.parts)
            if child_node is not None:
                count -= child_node.subtree_count
            excluded.add(child.parts)
        if count <= 0:
            continue
        minimum = index.min_excluding(block.parts, excluded)
        stats.add(count, minimum, block.old, block.new)


class RoutingArchive(object):
    """Signed routing-table versions plus reusable slip registrations."""

    def __init__(self, separator='/'):
        if not isinstance(separator, str):
            raise TypeError('separator must be a string')
        if not separator:
            raise ValueError('separator can not be empty')
        self._separator = separator
        self._versions = collections.OrderedDict()
        self._registrations = _RegistrationIndex(separator)
        self._fingerprint = _Fingerprinter()

    # -- versions ---------------------------------------------------

    def add_version(self, version, table):
        """Stores a snapshot of ``table`` under ``version``.

        ``table`` may be a :class:`~pygtrie.StringTrie`, another
        :class:`~pygtrie.Trie` with component-tuple keys, or a mapping from
        path to receipt.  The snapshot is a copy; later changes to ``table``
        do not affect the registered version.
        """
        self._versions[version] = self._normalise(table)
        return version

    add = add_version

    def _normalise(self, table):
        trie = pygtrie.StringTrie(separator=self._separator)
        if isinstance(table, pygtrie.Trie):
            separator = getattr(table, '_separator', None)
            for key, value in table.iteritems():
                if separator is not None and isinstance(key, str):
                    trie[self._separator.join(key.split(separator))] = value
                else:
                    trie[self._separator.join(key)] = value
            return trie
        for key, value in table.items():
            trie[self._separator.join(_parts(self._separator, key))] = value
        return trie

    def new_version(self, version, base=None, operations=()):
        """Derives ``version`` from ``base`` by ordered ``operations``.

        Operations use exact pygtrie mutations.  An operation is a tuple
        ``(kind, path)`` / ``(kind, path, value)`` or a dict with ``op``,
        ``path`` and optional ``value``.  Kinds:

        * ``set``, ``assign``, ``point`` -- ``table[path] = value``
        * ``delete``, ``remove`` -- ``del table[path]``
        * ``set_prefix``, ``prefix_set``, ``slice_set`` -- ``table[path:] = value``
        * ``delete_prefix``, ``prefix_delete``, ``slice_delete`` -- ``del table[path:]``

        A callable operation is also accepted and called with the table.
        ``base=None`` starts from an empty table.
        """
        if base is None:
            trie = pygtrie.StringTrie(separator=self._separator)
        else:
            trie = self._versions[base].copy()
        for operation in operations:
            self._apply(trie, operation)
        self._versions[version] = trie
        return version

    derive_version = new_version
    fork_version = new_version

    @staticmethod
    def _apply(trie, operation):
        if callable(operation):
            operation(trie)
            return
        if isinstance(operation, dict):
            kind = operation.get('op', operation.get('kind'))
            path = operation['path']
            value = operation.get('value', _SENTINEL)
        else:
            kind = operation[0]
            path = operation[1]
            value = operation[2] if len(operation) > 2 else _SENTINEL
        kind = str(kind).lower().replace('-', '_')
        if kind in ('set', 'assign', 'point', 'point_set', 'write'):
            if value is _SENTINEL:
                raise ValueError('a set operation requires a value')
            trie[path] = value
        elif kind in ('delete', 'del', 'remove', 'point_delete'):
            del trie[path]
        elif kind in ('set_prefix', 'prefix_set', 'slice_set',
                      'replace_prefix', 'assign_prefix'):
            trie[path:] = value
        elif kind in ('delete_prefix', 'prefix_delete', 'slice_delete',
                      'remove_prefix'):
            del trie[path:]
        else:
            raise ValueError('unknown routing-table operation %r' % (kind,))

    def version(self, version):
        """Returns a copy of a signed routing table."""
        return self._versions[version].copy()

    def versions(self):
        """Returns registered version names."""
        return list(self._versions)

    def has_version(self, version):
        """Whether ``version`` has been registered."""
        return version in self._versions

    # -- registrations ----------------------------------------------

    def set_registrations(self, registrations):
        """Loads ``(item_id, path)`` pairs into the reusable compact index."""
        index = _RegistrationIndex(self._separator)
        for item_id, path in registrations:
            index.add(item_id, path)
        self._registrations = index
        return self

    register_items = set_registrations
    load_registrations = set_registrations

    def add_registration(self, item_id, path):
        """Adds one ``(item_id, path)`` pair to the reusable index."""
        self._registrations.add(item_id, path)
        return self

    register = add_registration
    add_item = add_registration

    def clear_registrations(self):
        """Removes all registered items."""
        self._registrations = _RegistrationIndex(self._separator)
        return self

    @property
    def registration_count(self):
        """Number of registered item numbers."""
        return len(self._registrations)

    # -- queries ----------------------------------------------------

    def rule(self, version, path):
        """Returns the effective ``Rule`` for ``path`` in ``version``."""
        key = path if isinstance(path, str) else self._separator.join(path)
        found = self._versions[version].longest_prefix(key)
        if not found:
            return Rule(None, None)
        return Rule(found[0], found[1])

    rule_in = rule
    rule_for = rule

    def rules_for_path(self, path, old_version, new_version):
        """Returns an ``ItemRules`` for a directory path under two versions."""
        key = path if isinstance(path, str) else self._separator.join(path)
        return ItemRules(key, self.rule(old_version, key),
                         self.rule(new_version, key))

    path_rules = rules_for_path

    def item_rules(self, item_id, old_version, new_version):
        """Returns the ``ItemRules`` an item number used in two versions."""
        path = self._registrations.path(item_id)
        return ItemRules(path, self.rule(old_version, path),
                         self.rule(new_version, path))

    rules_for_item = item_rules
    rules = item_rules

    def changes(self, old_version, new_version, registrations=None):
        """Counts slips whose effective rule changed between two versions.

        Every registered slip is resolved by longest valued prefix under each
        version.  Only slips whose effective rule differs are counted.  Groups
        are keyed by ``(old_receipt, new_receipt)`` with ``None`` for a
        pending side.

        Args:
            old_version: Earlier signed version.
            new_version: Later signed version.
            registrations: Optional ``(item_id, path)`` iterable; defaults to
                the reusable index.

        Returns:
            Ordered ``{(old_receipt, new_receipt): ChangeGroup}`` mapping.
        """
        if registrations is None:
            index = self._registrations
        else:
            index = _RegistrationIndex(self._separator)
            for item_id, path in registrations:
                index.add(item_id, path)
        blocks = _build_blocks(self._separator,
                               self._versions[old_version],
                               self._versions[new_version],
                               self._fingerprint)
        stats = _ChangeStats()
        _accumulate_changes(blocks, index, stats)
        return stats.result()

    compare = changes
    change_summary = changes

    def changes_table(self, old_version, new_version, registrations=None):
        """Tabular form of :meth:`changes` with rule paths for sign-off.

        Returns a list of dict rows ordered like :meth:`changes`, each
        carrying the old and new receipt numbers, their stored rule paths
        and the :class:`ChangeGroup`.
        """
        if registrations is None:
            index = self._registrations
        else:
            index = _RegistrationIndex(self._separator)
            for item_id, path in registrations:
                index.add(item_id, path)
        blocks = _build_blocks(self._separator,
                               self._versions[old_version],
                               self._versions[new_version],
                               self._fingerprint)
        stats = _ChangeStats()
        _accumulate_changes(blocks, index, stats)
        old_paths, new_paths = _change_paths(blocks)
        return [{
            'old_receipt': old_receipt,
            'new_receipt': new_receipt,
            'old_rule': _rule_for_receipt(old_paths, old_receipt),
            'new_rule': _rule_for_receipt(new_paths, new_receipt),
            'count': group.count,
            'min_item_id': group.min_item_id,
        } for (old_receipt, new_receipt), group in stats.result().items()]
