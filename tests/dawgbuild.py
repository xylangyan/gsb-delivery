# -*- coding: utf-8 -*-
"""Minimal dawgdic-compatible DAWG writer for tests.

Implements the documented unit layout read by ``dawg_python``: a node unit at
``i`` stores its label in the low byte, ``HAS_LEAF_BIT`` when it owns a
value, and an XOR offset; the child for label ``c`` lives at
``i ^ offset ^ c``.  A value lives at the ``c=0`` slot as a leaf unit.
"""
from __future__ import absolute_import, unicode_literals

import base64
import struct
from collections import deque

from dawg_python import units


class _Node(object):
    __slots__ = ('label', 'children', 'value', 'index', 'offset')

    def __init__(self, label=0):
        self.label = label
        self.children = {}
        self.value = None
        self.index = None
        self.offset = None


def _trie(items):
    root = _Node()
    for key, value in items:
        node = root
        for byte in key:
            node = node.children.setdefault(byte, _Node(byte))
        node.value = value
    return root


def _nodes(root):
    queue = deque([root])
    while queue:
        node = queue.popleft()
        yield node
        for label in sorted(node.children):
            queue.append(node.children[label])


def _encode_offset(offset):
    if offset < (1 << 10):
        return offset << 10
    return units.EXTENSION_BIT | ((offset >> 8) << 10)


def build(items):
    """Build ``(units_bytes, guide_bytes)`` for ``(bytes_key, value)`` pairs."""
    root = _trie(items)
    node_list = list(_nodes(root))
    for node in node_list:
        node.index = 0 if node is root else None

    size = 1
    table = [0]
    next_check = 1

    def ensure(count):
        while len(table) < count:
            table.append(0)

    def free(index):
        return index < len(table) and table[index] == 0

    root.index = 0
    order = [root]
    while order:
        node = order.pop(0)
        labels = sorted(node.children)
        slots = list(labels)
        if node.value is not None:
            slots = [0] + slots

        offset = 1
        while True:
            candidate = offset
            indices = {label: node.index ^ candidate ^ label
                       for label in slots}
            limit = max(indices.values()) + 1 if indices else node.index + 1
            ensure(limit)
            if all(free(indices[label]) for label in slots) \
                    and all(indices[label] == 0 or True for label in slots):
                break
            offset += 1
            if offset > units.OFFSET_MAX:
                raise ValueError("DAWG layout overflow")

        node.offset = offset
        unit = node.label | _encode_offset(offset)
        if node.value is not None:
            unit |= units.HAS_LEAF_BIT
        table[node.index] = unit

        if node.value is not None:
            leaf = node.index ^ offset
            table[leaf] = units.IS_LEAF_BIT | (node.value & 0x7FFFFFFF)

        for label in labels:
            child = node.children[label]
            child.index = node.index ^ offset ^ label
            table[child.index] = child.label
            order.append(child)

    # Keep the table full-size: dawgdic's reader probes slots that may lie in
    # the trailing free region, so truncating zero units can cause out-of-range
    # accesses on miss paths.  Pad by the maximum label so every probe from a
    # live node lands in range.
    if not table:
        table = [0]
    safety = 256
    table.extend([0] * safety)

    units_bytes = struct.pack(str("=I"), len(table)) + \
        b"".join(struct.pack(str("=I"), unit) for unit in table)

    guide = bytearray(len(table) * 2)
    if not node_list or not node_list[0].children and node_list[0].value is None:
        # An empty DAWG has no guide; the reader stops immediately.
        guide = bytearray()
    else:
        for node in node_list:
            labels = sorted(node.children)
            first = labels[0] if labels else 0
            guide[node.index * 2] = first
            for position, label in enumerate(labels):
                child = node.children[label]
                sibling = labels[position + 1] if position + 1 < len(labels) else 0
                guide[child.index * 2 + 1] = sibling
    guide_bytes = struct.pack(str("=I"), len(guide) // 2) + bytes(guide)
    return units_bytes, guide_bytes


def save(path, items):
    units_bytes, guide_bytes = build(items)
    with open(path, 'wb') as handle:
        handle.write(units_bytes)
        handle.write(guide_bytes)


def bytes_items(path, entries):
    """Write a BytesDAWG from ``(word, payload)`` pairs."""
    items = []
    for word, payload in entries:
        key = word.encode('utf8') + b'\x01' + base64.encodebytes(payload)
        items.append((key, 0))
    save(path, items)


def plain_items(path, words):
    save(path, [(word.encode('utf8'), 0) for word in words])


def int_items(path, mapping):
    save(path, [(word.encode('utf8'), value)
                for word, value in mapping.items()])
