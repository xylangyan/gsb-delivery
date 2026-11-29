# Unless explicitly stated otherwise all files in this repository are licensed
# under the Apache License 2.0.

"""Property tests for the persistent AVL tree."""

import random
from fractions import Fraction

from ddsketch._persistent import PersistentTree
from ddsketch.archive import WindowArchive


def _check_node(tree, ref, low=None, high=None):
    if ref == 0:
        return 0, Fraction(0), 0
    key, value, left, right, height, mass, count = tree._load(ref)
    if low is not None:
        assert key > low
    if high is not None:
        assert key < high
    left_height, left_mass, left_count = _check_node(tree, left, low, key)
    right_height, right_mass, right_count = _check_node(tree, right, key, high)
    assert abs(left_height - right_height) <= 1
    assert height == 1 + max(left_height, right_height)
    assert mass == left_mass + value + right_mass
    assert count == 1 + left_count + right_count
    return height, mass, count


def test_persistent_tree_avl(tmp_path):
    rng = random.Random(42)
    archive = WindowArchive(str(tmp_path / "tree.bin"), create=True)
    tree = PersistentTree(archive)
    roots = [0]
    model = {}

    for step in range(400):
        key = rng.randrange(-20, 21)
        if rng.random() < 0.4 and key in model:
            delta = -model[key]
            del model[key]
        else:
            delta = Fraction(rng.randrange(1, 10), rng.randrange(1, 5))
            model[key] = model.get(key, Fraction(0)) + delta
        roots.append(tree.add(roots[-1], key, delta))
        if step % 20 == 0:
            tree.clear_cache()
            _check_node(tree, roots[-1])
            assert dict(tree.items(roots[-1])) == model

    tree.clear_cache()
    root = roots[-1]
    _check_node(tree, root)
    assert dict(tree.items(root)) == model
    archive.close()


def test_persistent_btree(tmp_path):
    import random

    from ddsketch._persistent import PersistentBTree

    rng = random.Random(7)
    archive = WindowArchive(str(tmp_path / "btree.bin"), create=True)
    tree = PersistentBTree(archive, order=4)
    roots = [0]
    model = {}

    for step in range(2000):
        key = rng.randrange(-60, 61)
        if rng.random() < 0.35 and key in model:
            delta = -model[key]
            del model[key]
        else:
            delta = Fraction(rng.randrange(1, 7), rng.randrange(1, 4))
            model[key] = model.get(key, Fraction(0)) + delta
        roots.append(tree.add(roots[-1], key, delta))
        if step % 100 == 0:
            tree.clear_cache()
            root = roots[-1]
            assert dict(tree.items(root)) == model
            assert tree.total(root) == sum(model.values(), Fraction(0))
            if model:
                assert tree.min_key(root) == min(model)
                assert tree.max_key(root) == max(model)
            # check separators and child counts are consistent
            _check_btree(tree, root, None, None)

    tree.clear_cache()
    root = roots[-1]
    _check_btree(tree, root, None, None)
    assert dict(tree.items(root)) == model
    if model:
        keys = sorted(model)
        for numerator in range(1, 6):
            target = tree.total(root) * Fraction(numerator, 6)
            running = Fraction(0)
            expected = None
            for key in keys:
                running += model[key]
                if running >= target:
                    expected = key
                    break
            assert tree.select_ascending(root, target) == expected
        for key in keys:
            assert tree.prefix_mass(root, key) == sum(
                (model[k] for k in keys if k <= key), Fraction(0)
            )
    archive.close()


def _check_btree(tree, ref, low, high, upper=True):
    node = tree._read(ref)
    if node["t"] == "leaf":
        for index, key in enumerate(node["k"]):
            if low is not None:
                assert key >= low
            if high is not None:
                assert key < high if upper else key <= high
            if index:
                assert node["k"][index - 1] < key
        assert len(node["k"]) == len(node["v"])
        assert len(node["k"]) <= tree.order
        return
    assert len(node["c"]) == len(node["k"]) + 1
    assert len(node["m"]) == len(node["c"])
    for index, key in enumerate(node["k"]):
        if index:
            assert node["k"][index - 1] < key
        child = tree._read(node["c"][index])
        child_low = None if index == 0 else node["k"][index - 1]
        assert tree._mass(child) == node["m"][index]
        # separators are the first key of the right child
        _check_btree(tree, node["c"][index], child_low, key, upper=False)
    last = tree._read(node["c"][-1])
    assert tree._mass(last) == node["m"][-1]
    _check_btree(
        tree,
        node["c"][-1],
        node["k"][-1] if node["k"] else None,
        high,
        upper=False,
    )
