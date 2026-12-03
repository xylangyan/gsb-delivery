# -*- coding: utf-8 -*-
"""
Small pure-python writer for the dawgdic double-array + guide binary format.

The shipped package is read-only and normally consumes files built by the
``dawg`` C extension.  The C extension is unavailable in this environment, so
the tests build real on-disk DAWGs with this helper and read them back through
the production :class:`dawg_python.IntCompletionDAWG` code path.  Only the
subset needed by the integer/value DAWGs is implemented (non-negative 31-bit
values, byte labels); it is deliberately kept out of ``dawg_python`` itself.
"""
from __future__ import absolute_import, unicode_literals

import array
import struct
from collections import deque

from dawg_python.units import HAS_LEAF_BIT, IS_LEAF_BIT, OFFSET_MAX

_GUIDE_ENTRY_SIZE = 2


class _TrieNode(object):
    __slots__ = ("children", "value")

    def __init__(self):
        self.children = {}
        self.value = None


def _to_bytes(key):
    if isinstance(key, bytes):
        return key
    return key.encode("utf8")


def _build_trie(mapping):
    root = _TrieNode()
    for key, value in mapping.items():
        node = root
        for label in _to_bytes(key):
            node = node.children.setdefault(label, _TrieNode())
        node.value = value
    return root


def _ensure(units, index):
    if index >= len(units):
        units.extend([0] * (index + 1 - len(units)))


def build_dawg_bytes(mapping):
    """Return dawgdic-compatible ``(dictionary, guide)`` bytes for ``mapping``."""
    root = _build_trie(mapping)

    units = [0]
    used = {0}
    node_index = {id(root): 0}
    first_child_label = {}
    next_sibling_label = {}

    queue = deque([root])
    while queue:
        node = queue.popleft()
        index = node_index[id(node)]
        labels = sorted(node.children)
        has_leaf = node.value is not None

        base = 1
        while True:
            candidate = base ^ index
            slots = ([candidate] if has_leaf else [])
            slots += [candidate ^ label for label in labels]
            if (len(set(slots)) == len(slots)
                    and all(slot and slot not in used for slot in slots)):
                break
            base += 1
            if base >= OFFSET_MAX:
                raise ValueError("double-array base overflow")

        unit = units[index] | (base << 10)
        if has_leaf:
            unit |= HAS_LEAF_BIT
        units[index] = unit

        if has_leaf:
            leaf_index = base ^ index
            used.add(leaf_index)
            _ensure(units, leaf_index)
            units[leaf_index] = IS_LEAF_BIT | (node.value & ~IS_LEAF_BIT)

        first_child_label[index] = labels[0] if labels else 0
        previous_child = None
        for label in labels:
            child_index = (base ^ index) ^ label
            used.add(child_index)
            _ensure(units, child_index)
            units[child_index] = (units[child_index] & ~0xFF) | label
            if previous_child is not None:
                next_sibling_label[previous_child] = label
            previous_child = child_index
            node_index[id(node.children[label])] = child_index
            queue.append(node.children[label])
        if previous_child is not None:
            next_sibling_label[previous_child] = 0

    size = max(used) + 1
    units.extend([0] * (size - len(units)))

    guide = bytearray(size * _GUIDE_ENTRY_SIZE)
    for index, label in first_child_label.items():
        guide[index * 2] = label
    for index, label in next_sibling_label.items():
        guide[index * 2 + 1] = label

    out = bytearray()
    out += struct.pack(str("=I"), size)
    dict_units = array.array(str("I"))
    dict_units.extend(units)
    out += dict_units.tobytes() if hasattr(dict_units, "tobytes") else dict_units.tostring()
    out += struct.pack(str("=I"), size)
    out += bytes(guide)
    return bytes(out)
