# Unless explicitly stated otherwise all files in this repository are licensed
# under the Apache License 2.0.

"""Persistent exact-rational indexes stored in fixed-size archive blocks.

Three structures are provided:

* :class:`PersistentTree` - a persistent AVL tree of exact masses.  Every
  mutation copies one root-to-leaf path; each node stores the exact mass of its
  subtree so a quantile follows a single path.
* :class:`PersistentMap`  - a persistent AVL map used for the site directory.
* :class:`PersistentBTree` - a persistent B+tree of exact masses used by the
  window's bucket index.  A correction rewrites only ``O(log_B n)`` nodes per
  changed bucket and each node caches its children's exact masses, which keeps
  corrections independent of how far a fold boundary moves.
"""
from __future__ import annotations

import json
from fractions import Fraction


class PersistentTree(object):
    """An exact-weight AVL tree persisted in a :class:`WindowArchive`."""

    def __init__(self, archive):
        self._archive = archive
        self._cache = {}

    def clear_cache(self):
        self._cache = {}

    # -- node encoding ---------------------------------------------------
    def _load(self, ref):
        node = self._cache.get(ref)
        if node is not None:
            return node
        payload = self._archive.read_record(ref)
        if not payload:
            raise ValueError("corrupted archive: missing tree node %r" % (ref,))
        key, numerator, denominator, left, right, height, mass_num, mass_den, count = (
            json.loads(payload.decode("utf-8"))
        )
        node = (
            int(key),
            Fraction(int(numerator), int(denominator)),
            int(left),
            int(right),
            int(height),
            Fraction(int(mass_num), int(mass_den)),
            int(count),
        )
        self._cache[ref] = node
        return node

    def _write(self, node):
        key, value, left, right, height, mass, count = node
        payload = json.dumps(
            [
                key,
                str(value.numerator),
                str(value.denominator),
                left,
                right,
                height,
                str(mass.numerator),
                str(mass.denominator),
                count,
            ],
            separators=(",", ":"),
        ).encode("utf-8")
        ref = self._archive.write_record(payload)
        self._cache[ref] = node
        return ref

    def _height(self, ref):
        return 0 if ref == 0 else self._load(ref)[4]

    def _mass(self, ref):
        return Fraction(0) if ref == 0 else self._load(ref)[5]

    def _count(self, ref):
        return 0 if ref == 0 else self._load(ref)[6]

    def _make(self, key, value, left, right):
        height = 1 + max(self._height(left), self._height(right))
        mass = value + self._mass(left) + self._mass(right)
        count = 1 + self._count(left) + self._count(right)
        return self._write((key, value, left, right, height, mass, count))

    def _balance(self, key, value, left, right):
        left_height = self._height(left)
        right_height = self._height(right)
        if left_height - right_height > 1:
            left_key, left_value, left_left, left_right = self._load(left)[:4]
            if self._height(left_left) >= self._height(left_right):
                new_right = self._make(key, value, left_right, right)
                return self._make(left_key, left_value, left_left, new_right)
            pivot = self._load(left_right)
            pivot_key, pivot_value, pivot_left, pivot_right = pivot[:4]
            new_left = self._make(left_key, left_value, left_left, pivot_left)
            new_right = self._make(key, value, pivot_right, right)
            return self._make(pivot_key, pivot_value, new_left, new_right)
        if right_height - left_height > 1:
            right_key, right_value, right_left, right_right = self._load(right)[:4]
            if self._height(right_right) >= self._height(right_left):
                new_left = self._make(key, value, left, right_left)
                return self._make(right_key, right_value, new_left, right_right)
            pivot = self._load(right_left)
            pivot_key, pivot_value, pivot_left, pivot_right = pivot[:4]
            new_left = self._make(key, value, left, pivot_left)
            new_right = self._make(right_key, right_value, pivot_right, right_right)
            return self._make(pivot_key, pivot_value, new_left, new_right)
        return self._make(key, value, left, right)

    # -- public accessors ------------------------------------------------
    def total(self, root):
        return self._mass(root)

    def count(self, root):
        return self._count(root)

    def min_key(self, root):
        if root == 0:
            return None
        node = self._load(root)
        while node[2] != 0:
            node = self._load(node[2])
        return node[0]

    def max_key(self, root):
        if root == 0:
            return None
        node = self._load(root)
        while node[3] != 0:
            node = self._load(node[3])
        return node[0]

    def get(self, root, key):
        node_ref = root
        while node_ref != 0:
            node = self._load(node_ref)
            if key == node[0]:
                return node[1]
            node_ref = node[2] if key < node[0] else node[3]
        return None

    def items(self, root):
        """Yield ``(key, value)`` pairs in ascending key order."""
        stack = []
        node_ref = root
        while stack or node_ref != 0:
            while node_ref != 0:
                stack.append(node_ref)
                node_ref = self._load(node_ref)[2]
            node_ref = stack.pop()
            node = self._load(node_ref)
            yield node[0], node[1]
            node_ref = node[3]

    # -- mutations -------------------------------------------------------
    def add(self, root, key, delta):
        """Add ``delta`` (an exact fraction) to ``key`` and return the new root."""
        if delta == 0:
            return root
        if root == 0:
            if delta < 0:
                raise ValueError("cannot remove mass from an empty bucket")
            return self._make(key, delta, 0, 0)
        node = self._load(root)
        node_key, node_value, left, right = node[:4]
        if key == node_key:
            value = node_value + delta
            if value < 0:
                raise ValueError("bucket mass underflow for key %d" % key)
            if value == 0:
                return self._merge(left, right)
            return self._make(key, value, left, right)
        if key < node_key:
            new_left = self.add(left, key, delta)
            return self._balance(node_key, node_value, new_left, right)
        new_right = self.add(right, key, delta)
        return self._balance(node_key, node_value, left, new_right)

    def _merge(self, left, right):
        if left == 0:
            return right
        if right == 0:
            return left
        key, value, new_right = self._pop_min(right)
        return self._join(left, key, value, new_right)

    def _pop_min(self, root):
        """Remove the smallest node and return ``(key, value, new_root)``."""
        node = self._load(root)
        node_key, node_value, node_left, node_right = node[:4]
        if node_left == 0:
            return node_key, node_value, node_right
        key, value, new_left = self._pop_min(node_left)
        return key, value, self._balance(node_key, node_value, new_left, node_right)

    def _join(self, left, key, value, right):
        """Join two AVL trees with a key that sits between them."""
        left_height = self._height(left)
        right_height = self._height(right)
        if left_height - right_height > 1:
            node = self._load(left)
            node_key, node_value, node_left, node_right = node[:4]
            new_right = self._join(node_right, key, value, right)
            return self._balance(node_key, node_value, node_left, new_right)
        if right_height - left_height > 1:
            node = self._load(right)
            node_key, node_value, node_left, node_right = node[:4]
            new_left = self._join(left, key, value, node_left)
            return self._balance(node_key, node_value, new_left, node_right)
        return self._make(key, value, left, right)

    # -- queries ---------------------------------------------------------
    def prefix_mass(self, root, key):
        """Return the mass of all buckets whose key is ``<= key``."""
        total = Fraction(0)
        node_ref = root
        while node_ref != 0:
            node = self._load(node_ref)
            node_key, node_value, left, right = node[:4]
            if key < node_key:
                node_ref = left
            else:
                total += self._mass(left) + node_value
                node_ref = right
        return total

    def select_ascending(self, root, target):
        """Return the key whose ascending cumulative mass first reaches target."""
        node_ref = root
        while node_ref != 0:
            node = self._load(node_ref)
            node_key, node_value, left, right = node[:4]
            left_mass = self._mass(left)
            if target <= left_mass:
                node_ref = left
            elif target <= left_mass + node_value:
                return node_key
            else:
                target -= left_mass + node_value
                node_ref = right
        raise ValueError("target exceeds the total mass")

    def select_descending(self, root, target):
        """Return the key whose descending cumulative mass first reaches target."""
        node_ref = root
        while node_ref != 0:
            node = self._load(node_ref)
            node_key, node_value, left, right = node[:4]
            right_mass = self._mass(right)
            if target <= right_mass:
                node_ref = right
            elif target <= right_mass + node_value:
                return node_key
            else:
                target -= right_mass + node_value
                node_ref = left
        raise ValueError("target exceeds the total mass")


class PersistentMap(object):
    """A persistent AVL map from strings to JSON values, stored in an archive.

    Installed directories use it to find a site's record.  Every mutation
    rewrites only one root-to-leaf path, so a correction costs ``O(log n)``
    block accesses and a cold open only needs the root reference.
    """

    def __init__(self, archive):
        self._archive = archive
        self._cache = {}

    def clear_cache(self):
        self._cache = {}

    def _load(self, ref):
        node = self._cache.get(ref)
        if node is not None:
            return node
        payload = self._archive.read_record(ref)
        if not payload:
            raise ValueError("corrupted archive: missing map node %r" % (ref,))
        key, value, left, right, height = json.loads(payload.decode("utf-8"))
        node = (key, value, int(left), int(right), int(height))
        self._cache[ref] = node
        return node

    def _write(self, node):
        payload = json.dumps(node, separators=(",", ":")).encode("utf-8")
        ref = self._archive.write_record(payload)
        self._cache[ref] = node
        return ref

    def _height(self, ref):
        return 0 if ref == 0 else self._load(ref)[4]

    def _make(self, key, value, left, right):
        height = 1 + max(self._height(left), self._height(right))
        return self._write((key, value, left, right, height))

    def _balance(self, key, value, left, right):
        left_height = self._height(left)
        right_height = self._height(right)
        if left_height - right_height > 1:
            left_key, left_value, left_left, left_right = self._load(left)[:4]
            if self._height(left_left) >= self._height(left_right):
                new_right = self._make(key, value, left_right, right)
                return self._make(left_key, left_value, left_left, new_right)
            pivot = self._load(left_right)[:4]
            new_left = self._make(left_key, left_value, left_left, pivot[2])
            new_right = self._make(key, value, pivot[3], right)
            return self._make(pivot[0], pivot[1], new_left, new_right)
        if right_height - left_height > 1:
            right_key, right_value, right_left, right_right = self._load(right)[:4]
            if self._height(right_right) >= self._height(right_left):
                new_left = self._make(key, value, left, right_left)
                return self._make(right_key, right_value, new_left, right_right)
            pivot = self._load(right_left)[:4]
            new_left = self._make(key, value, left, pivot[2])
            new_right = self._make(right_key, right_value, pivot[3], right_right)
            return self._make(pivot[0], pivot[1], new_left, new_right)
        return self._make(key, value, left, right)

    def get(self, root, key):
        """Return the value for ``key`` or ``None``."""
        node_ref = root
        while node_ref != 0:
            node = self._load(node_ref)
            if key == node[0]:
                return node[1]
            node_ref = node[2] if key < node[0] else node[3]
        return None

    def set(self, root, key, value):
        """Insert or update ``key`` and return the new root."""
        if root == 0:
            return self._make(key, value, 0, 0)
        node = self._load(root)
        node_key, node_value, left, right = node[:4]
        if key == node_key:
            return self._make(key, value, left, right)
        if key < node_key:
            return self._balance(
                node_key, node_value, self.set(left, key, value), right
            )
        return self._balance(
            node_key, node_value, left, self.set(right, key, value)
        )

    def items(self, root):
        """Yield ``(key, value)`` pairs in key order."""
        stack = []
        node_ref = root
        while stack or node_ref != 0:
            while node_ref != 0:
                stack.append(node_ref)
                node_ref = self._load(node_ref)[2]
            node_ref = stack.pop()
            node = self._load(node_ref)
            yield node[0], node[1]
            node_ref = node[3]

    def remove(self, root, key):
        """Delete ``key`` if present and return the new root."""
        if root == 0:
            return 0
        node = self._load(root)
        node_key, node_value, left, right = node[:4]
        if key == node_key:
            return self._merge(left, right)
        if key < node_key:
            return self._balance(
                node_key, node_value, self.remove(left, key), right
            )
        return self._balance(
            node_key, node_value, left, self.remove(right, key)
        )

    def _merge(self, left, right):
        if left == 0:
            return right
        if right == 0:
            return left
        key, value, new_right = self._pop_min(right)
        return self._join(left, key, value, new_right)

    def _pop_min(self, root):
        node = self._load(root)
        node_key, node_value, node_left, node_right = node[:4]
        if node_left == 0:
            return node_key, node_value, node_right
        key, value, new_left = self._pop_min(node_left)
        return key, value, self._balance(node_key, node_value, new_left, node_right)

    def _join(self, left, key, value, right):
        left_height = self._height(left)
        right_height = self._height(right)
        if left_height - right_height > 1:
            node = self._load(left)
            node_key, node_value, node_left, node_right = node[:4]
            new_right = self._join(node_right, key, value, right)
            return self._balance(node_key, node_value, node_left, new_right)
        if right_height - left_height > 1:
            node = self._load(right)
            node_key, node_value, node_left, node_right = node[:4]
            new_left = self._join(left, key, value, node_left)
            return self._balance(node_key, node_value, new_left, node_right)
        return self._make(key, value, left, right)


class PersistentBTree(object):
    """An exact-weight persistent B+tree persisted in an archive.

    Internal nodes hold up to ``order`` separator keys and child references,
    leaves hold up to ``order`` exact bucket masses.  An update rewrites only
    the root-to-leaf path, so a correction costs ``O(log_B n)`` archive
    accesses per changed bucket.  Every internal node caches the exact mass and
    key count of each child, so a share query follows a single path.

    Nodes are materialised eagerly: a decoded node already contains its
    children's separator keys, masses and counts, so a lazy cache flush can
    never be observed holding a stale ``(ref, node)`` pair.
    """

    def __init__(self, archive, order=32):
        self._archive = archive
        self.order = order
        self._cache = {}

    def clear_cache(self):
        self._cache = {}

    def _read(self, ref):
        node = self._cache.get(ref)
        if node is not None:
            return node
        payload = self._archive.read_record(ref)
        if not payload:
            raise ValueError("corrupted archive: missing btree node %r" % (ref,))
        node = self._decode(json.loads(payload.decode("utf-8")))
        self._cache[ref] = node
        return node

    def _write(self, node):
        ref = self._archive.write_record(self._encode(node))
        self._cache[ref] = node
        return ref

    @staticmethod
    def _decode(raw):
        if raw["t"] == "leaf":
            keys = [int(key) for key in raw["k"]]
            values = [
                Fraction(int(n), int(d)) for n, d in raw["v"]
            ]
            return {"t": "leaf", "k": keys, "v": values}
        keys = [int(key) for key in raw["k"]]
        children = [int(child) for child in raw["c"]]
        masses = [Fraction(int(n), int(d)) for n, d in raw["m"]]
        counts = [int(count) for count in raw["n"]]
        return {
            "t": "node",
            "k": keys,
            "c": children,
            "m": masses,
            "n": counts,
        }

    @staticmethod
    def _encode(node):
        if node["t"] == "leaf":
            raw = {
                "t": "leaf",
                "k": node["k"],
                "v": [[str(v.numerator), str(v.denominator)] for v in node["v"]],
            }
        else:
            raw = {
                "t": "node",
                "k": node["k"],
                "c": node["c"],
                "m": [[str(m.numerator), str(m.denominator)] for m in node["m"]],
                "n": node["n"],
            }
        return json.dumps(raw, separators=(",", ":")).encode("utf-8")

    def _leaf(self, keys, values):
        return {"t": "leaf", "k": list(keys), "v": list(values)}

    def _internal(self, keys, children):
        masses = []
        counts = []
        for child in children:
            node = self._read(child)
            if node["t"] == "leaf":
                masses.append(sum(node["v"], Fraction(0)))
                counts.append(len(node["k"]))
            else:
                masses.append(sum(node["m"], Fraction(0)))
                counts.append(sum(node["n"]))
        return {
            "t": "node",
            "k": list(keys),
            "c": list(children),
            "m": masses,
            "n": counts,
        }

    @staticmethod
    def _mass(node):
        if node is None:
            return Fraction(0)
        if node["t"] == "leaf":
            return sum(node["v"], Fraction(0))
        return sum(node["m"], Fraction(0))

    def total(self, root):
        return Fraction(0) if not root else self._mass(self._read(root))

    @staticmethod
    def _search(keys, key):
        low = 0
        high = len(keys)
        while low < high:
            middle = (low + high) // 2
            if keys[middle] < key:
                low = middle + 1
            else:
                high = middle
        return low

    @staticmethod
    def _upper(keys, key):
        low = 0
        high = len(keys)
        while low < high:
            middle = (low + high) // 2
            if keys[middle] <= key:
                low = middle + 1
            else:
                high = middle
        return low

    def add(self, root, key, delta):
        """Add ``delta`` to ``key`` and return the new root reference."""
        if delta == 0:
            return root
        if not root:
            if delta < 0:
                raise ValueError("cannot remove mass from an empty bucket")
            return self._write(self._leaf([key], [delta]))
        result = self._insert(root, key, delta)
        if len(result) == 1:
            return result[0]
        separator, left_ref, right_ref = result
        return self._write(self._internal([separator], [left_ref, right_ref]))

    def _insert(self, ref, key, delta):
        """Return ``(ref,)`` or ``(separator, left_ref, right_ref)``."""
        node = self._read(ref)
        if node["t"] == "leaf":
            return self._insert_leaf(node, key, delta)
        keys = list(node["k"])
        children = list(node["c"])
        index = self._upper(keys, key)
        result = self._insert(children[index], key, delta)
        if len(result) == 1:
            if result[0] == 0:
                del children[index]
                if index > 0:
                    keys.pop(index - 1)
                elif keys:
                    keys.pop(0)
                if not children:
                    return (0,)
            else:
                children[index] = result[0]
            return (self._write(self._internal(keys, children)),)
        separator, left_ref, right_ref = result
        children[index : index + 1] = [left_ref, right_ref]
        keys.insert(index, separator)
        if len(keys) > self.order:
            middle = len(keys) // 2
            left_keys = keys[:middle]
            right_keys = keys[middle + 1 :]
            left_children = children[: middle + 1]
            right_children = children[middle + 1 :]
            left = self._write(self._internal(left_keys, left_children))
            right = self._write(self._internal(right_keys, right_children))
            return keys[middle], left, right
        return (self._write(self._internal(keys, children)),)

    def _insert_leaf(self, node, key, delta):
        keys = list(node["k"])
        values = list(node["v"])
        index = self._search(keys, key)
        if index < len(keys) and keys[index] == key:
            values[index] += delta
            if values[index] < 0:
                raise ValueError("bucket mass underflow for key %d" % key)
            if values[index] == 0:
                del keys[index]
                del values[index]
                if not keys:
                    return (0,)
        else:
            if delta < 0:
                raise ValueError("cannot remove mass from an empty bucket")
            keys.insert(index, key)
            values.insert(index, delta)
        if len(keys) > self.order:
            middle = len(keys) // 2
            left = self._write(self._leaf(keys[:middle], values[:middle]))
            right = self._write(self._leaf(keys[middle:], values[middle:]))
            return keys[middle], left, right
        return (self._write(self._leaf(keys, values)),)

    def get(self, root, key):
        ref = root
        while ref:
            node = self._read(ref)
            if node["t"] == "leaf":
                index = self._search(node["k"], key)
                if index < len(node["k"]) and node["k"][index] == key:
                    return node["v"][index]
                return None
            ref = node["c"][self._upper(node["k"], key)]
        return None

    def min_key(self, root):
        return self._edge_key(root, False)

    def max_key(self, root):
        return self._edge_key(root, True)

    def _edge_key(self, root, rightmost):
        if not root:
            return None
        ref = root
        while True:
            node = self._read(ref)
            if node["t"] == "leaf":
                return node["k"][-1] if rightmost else node["k"][0]
            ref = node["c"][-1] if rightmost else node["c"][0]

    def prefix_mass(self, root, key):
        """Return the mass of all buckets whose key is ``<= key``."""
        ref = root
        total = Fraction(0)
        while ref:
            node = self._read(ref)
            if node["t"] == "leaf":
                index = self._search(node["k"], key)
                if index < len(node["k"]) and node["k"][index] == key:
                    index += 1
                return total + sum(node["v"][:index], Fraction(0))
            index = self._upper(node["k"], key)
            total += sum(node["m"][:index], Fraction(0))
            ref = node["c"][index]
        return total

    def items(self, root):
        """Yield ``(key, value)`` pairs in key order."""
        if not root:
            return
        stack = [root]
        while stack:
            ref = stack.pop()
            node = self._read(ref)
            if node["t"] == "leaf":
                for key, value in zip(node["k"], node["v"]):
                    yield key, value
            else:
                for child in reversed(node["c"]):
                    stack.append(child)

    def select_ascending(self, root, target):
        ref = root
        while ref:
            node = self._read(ref)
            if node["t"] == "leaf":
                running = Fraction(0)
                for key, value in zip(node["k"], node["v"]):
                    running += value
                    if running >= target:
                        return key
                raise ValueError("target exceeds the total mass")
            for index, mass in enumerate(node["m"]):
                if target <= mass:
                    break
                target -= mass
            else:
                raise ValueError("target exceeds the total mass")
            ref = node["c"][index]
        raise ValueError("target exceeds the total mass")

    def select_descending(self, root, target):
        ref = root
        while ref:
            node = self._read(ref)
            if node["t"] == "leaf":
                running = Fraction(0)
                for key, value in zip(reversed(node["k"]), reversed(node["v"])):
                    running += value
                    if running >= target:
                        return key
                raise ValueError("target exceeds the total mass")
            index = len(node["m"]) - 1
            while index >= 0:
                mass = node["m"][index]
                if target <= mass:
                    break
                target -= mass
                index -= 1
            else:
                raise ValueError("target exceeds the total mass")
            ref = node["c"][index]
        raise ValueError("target exceeds the total mass")
