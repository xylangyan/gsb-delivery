from __future__ import annotations

import contextvars
import threading
from collections.abc import Iterable, Iterator, Mapping
from typing import Any

from .exception import MergeConflict, MergeRejected, MergeStateError

PREPARED = "prepared"
COMMITTING = "committing"
COMMITTED = "committed"
REJECTED = "rejected"


class _Missing:
    def __repr__(self) -> str:
        return "<missing>"


MISSING = _Missing()


def _sync_inplace(target: Any, value: Any) -> None:
    """Update an existing container in place so external references see it."""
    if isinstance(target, dict) and isinstance(value, dict):
        for key in list(target):
            if key not in value:
                del target[key]
        for key, item in value.items():
            target[key] = _flatten(item)
        return
    if isinstance(target, list) and isinstance(value, list):
        target[:] = [_flatten(item) for item in value]
        return
    if isinstance(target, set) and isinstance(value, set):
        target.clear()
        target.update(value)
        return
    if isinstance(target, dict):
        target.clear()
        target.update(value)
    elif isinstance(target, list):
        target[:] = value
    else:
        target.clear()
        target.update(value)


def _is_container(value: Any) -> bool:
    return isinstance(value, (dict, list, set))


def _fingerprint(container: list[Any] | set[Any], length: int) -> int:
    digest = length
    if isinstance(container, list):
        for index, value in enumerate(container):
            digest = hash((digest, index, repr(value)))
    else:
        for value in container:
            digest ^= hash(repr(value))
        digest = hash((digest, length))
    return digest


def _flatten(value: Any) -> Any:
    """Turn an overlay (or plain structure) into a detached plain value."""
    if isinstance(value, _DictOverlay):
        return {k: _flatten(v) for k, v in value.items()}
    if isinstance(value, _ListOverlay):
        return [_flatten(v) for v in value]
    if isinstance(value, _SetOverlay):
        return set(value)
    if isinstance(value, dict) and any(_is_overlay(v) for v in value.values()):
        return {k: _flatten(v) for k, v in value.items()}
    if isinstance(value, list) and any(_is_overlay(v) for v in value):
        return [_flatten(v) for v in value]
    if isinstance(value, set) and any(_is_overlay(v) for v in value):
        return {_flatten(v) for v in value}
    return value


def _detach(value: Any) -> Any:
    """Return a copy callers may mutate without touching the prepared state."""
    if isinstance(value, _DictOverlay):
        return {key: _detach(value._peek(key)) for key in value._iter_keys()}
    if isinstance(value, _ListOverlay):
        return [_detach(item) for item in value._peek_all()]
    if isinstance(value, _SetOverlay):
        return set(value._effective())
    if isinstance(value, dict):
        return {key: _detach(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_detach(item) for item in value]
    if isinstance(value, set):
        return {_detach(item) for item in value}
    return value


def _is_overlay(value: Any) -> bool:
    return isinstance(value, (_DictOverlay, _ListOverlay, _SetOverlay))


class _DictKeys:
    def __init__(self, mapping: "_DictOverlay") -> None:
        self._mapping = mapping

    def __iter__(self) -> Iterator[Any]:
        return self._mapping._iter_keys()

    def __len__(self) -> int:
        return len(self._mapping)

    def __contains__(self, key: Any) -> bool:
        return key in self._mapping

    def __repr__(self) -> str:
        return f"dict_keys({list(self)!r})"


class _DictItems:
    def __init__(self, mapping: "_DictOverlay") -> None:
        self._mapping = mapping

    def __iter__(self) -> Iterator[tuple[Any, Any]]:
        return self._mapping._iter_items()

    def __len__(self) -> int:
        return len(self._mapping)

    def __contains__(self, item: Any) -> bool:
        if not isinstance(item, tuple) or len(item) != 2:
            return False
        key, value = item
        try:
            return self._mapping[key] == value
        except KeyError:
            return False

    def __repr__(self) -> str:
        return f"dict_items({list(self)!r})"


class _DictValues:
    def __init__(self, mapping: "_DictOverlay") -> None:
        self._mapping = mapping

    def __iter__(self) -> Iterator[Any]:
        return (value for _, value in self._mapping._iter_items())

    def __len__(self) -> int:
        return len(self._mapping)


class _DictOverlay(dict):
    """A dict that reads through to an origin dict and journals writes."""

    def __init__(self, tx: "_Transaction", origin: dict, path: list) -> None:
        self._tx = tx
        self._origin = origin
        self._path = path
        self._changes: dict[Any, Any] = {}
        self._expected: dict[Any, Any] = {}
        self._deleted: set[Any] = set()

    # -- journal -----------------------------------------------------
    def _snapshot_state(self) -> Any:
        return (
            dict(self._changes),
            dict(self._expected),
            set(self._deleted),
        )

    def _restore_state(self, state: Any) -> None:
        changes, expected, deleted = state
        self._changes = dict(changes)
        self._expected = dict(expected)
        self._deleted = set(deleted)

    def _effective_keys(self) -> list[Any]:
        keys = [key for key in self._origin if key not in self._deleted]
        keys.extend(key for key in self._changes if key not in self._deleted)
        return keys

    def _iter_keys(self) -> Iterator[Any]:
        seen: set[Any] = set()
        for key in self._origin:
            if key not in self._deleted and key not in self._changes:
                seen.add(key)
                yield key
        for key in self._changes:
            if key not in self._deleted and key not in seen:
                seen.add(key)
                yield key

    def _iter_items(self) -> Iterator[tuple[Any, Any]]:
        for key in self._iter_keys():
            yield key, self[key]

    def _peek(self, key: Any) -> Any:
        if key in self._deleted:
            raise KeyError(key)
        if key in self._changes:
            return self._changes[key]
        return self._origin[key]

    # -- reads -------------------------------------------------------
    def __getitem__(self, key: Any) -> Any:
        if key in self._deleted:
            raise KeyError(key)
        if key in self._changes:
            return self._changes[key]
        value = self._origin[key]
        if not self._tx.sealed:
            self._expected.setdefault(key, value)
        return self._tx.wrap(value, self._path + [key])

    def __contains__(self, key: Any) -> bool:
        if key in self._deleted:
            return False
        return key in self._changes or key in self._origin

    def __len__(self) -> int:
        return len(self._origin) - len(self._deleted) + len(
            [key for key in self._changes if key not in self._origin]
        )

    def __iter__(self) -> Iterator[Any]:
        return self._iter_keys()

    def keys(self) -> _DictKeys:
        return _DictKeys(self)

    def items(self) -> _DictItems:
        return _DictItems(self)

    def values(self) -> _DictValues:
        return _DictValues(self)

    def get(self, key: Any, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    # -- writes ------------------------------------------------------
    def __setitem__(self, key: Any, value: Any) -> None:
        if key not in self._expected:
            if key in self._origin and key not in self._deleted:
                self._expected[key] = self._origin[key]
            else:
                self._expected[key] = MISSING
        self._deleted.discard(key)
        self._changes[key] = value

    def __delitem__(self, key: Any) -> None:
        if key not in self:
            raise KeyError(key)
        if key not in self._expected:
            self._expected[key] = self._origin[key] if key in self._origin else MISSING
        self._changes.pop(key, None)
        self._deleted.add(key)

    def setdefault(self, key: Any, default: Any = None) -> Any:
        if key in self:
            return self[key]
        self[key] = default
        return default

    def pop(self, key: Any, default: Any = MISSING) -> Any:
        if key not in self:
            if default is MISSING:
                raise KeyError(key)
            return default
        value = self[key]
        del self[key]
        return value

    def popitem(self) -> tuple[Any, Any]:
        keys = self._effective_keys()
        if not keys:
            raise KeyError("popitem(): dictionary is empty")
        key = keys[-1]
        value = self[key]
        del self[key]
        return key, value

    def clear(self) -> None:
        for key in self._effective_keys():
            del self[key]

    def update(self, *args: Any, **kwargs: Any) -> None:
        if args:
            other = args[0]
            if hasattr(other, "keys"):
                for key in other.keys():
                    self[key] = other[key]
            else:
                for key, value in other:
                    self[key] = value
        for key, value in kwargs.items():
            self[key] = value

    def copy(self) -> dict[Any, Any]:
        return {key: _flatten(value) for key, value in self._iter_items()}

    def __eq__(self, other: Any) -> bool:
        if not isinstance(other, Mapping):
            return NotImplemented
        if len(self) != len(other):
            return False
        for key, value in self._iter_items():
            if key not in other:
                return False
            if not _equal(value, other[key]):
                return False
        return True

    def __ne__(self, other: Any) -> bool:
        result = self.__eq__(other)
        if result is NotImplemented:
            return result
        return not result

    def __repr__(self) -> str:
        return repr({key: _flatten(value) for key, value in self._iter_items()})


class _ListOverlay(list):
    """A list that reads through to an origin list and journals mutations."""

    def __init__(self, tx: "_Transaction", origin: list, path: list) -> None:
        self._tx = tx
        self._origin = origin
        self._path = path
        self._ops: list[tuple[Any, ...]] = []
        self._expected_items: dict[int, Any] = {}
        self._base_length = len(origin)
        self._base_fingerprint = _fingerprint(origin, self._base_length)
        self._full_scan = False
        self._cache: list[Any] | None = None

    def _snapshot_state(self) -> Any:
        return (
            list(self._ops),
            dict(self._expected_items),
            self._full_scan,
            None if self._cache is None else list(self._cache),
        )

    def _restore_state(self, state: Any) -> None:
        ops, expected_items, full_scan, cache = state
        self._ops = list(ops)
        self._expected_items = dict(expected_items)
        self._full_scan = full_scan
        self._cache = None if cache is None else list(cache)

    def _invalidate(self) -> None:
        self._cache = None

    def _materialize(self) -> list[Any]:
        if self._cache is None:
            items = list(self._origin)
            for op in self._ops:
                kind = op[0]
                if kind == "append":
                    items.append(op[1])
                elif kind == "extend":
                    items.extend(op[1])
                elif kind == "insert":
                    items.insert(op[1], op[2])
                elif kind == "set":
                    items[op[1]] = op[2]
                elif kind == "del":
                    del items[op[1]]
                elif kind == "clear":
                    items.clear()
                elif kind == "reverse":
                    items.reverse()
                elif kind == "sort":
                    items.sort(*op[1], **op[2])
            self._cache = items
        return self._cache

    # -- reads -------------------------------------------------------
    def __len__(self) -> int:
        return len(self._materialize())

    def __getitem__(self, index: Any) -> Any:
        if isinstance(index, slice):
            items = self._materialize()[index]
            return items
        value = self._materialize()[index]
        if self._tx.sealed:
            return _flatten(value) if _is_container(value) else value
        if _is_container(value) and id(value) not in self._tx._overlays:
            return self._tx.wrap(value, self._path + [index])
        return value

    def __iter__(self) -> Iterator[Any]:
        self._full_scan = True
        return iter(self._materialize())

    def __contains__(self, value: Any) -> bool:
        self._full_scan = True
        return value in self._materialize()

    def index(self, value: Any, *args: Any) -> int:
        self._full_scan = True
        return self._materialize().index(value, *args)

    def count(self, value: Any) -> int:
        self._full_scan = True
        return self._materialize().count(value)

    def _expect_index(self, index: int) -> None:
        if index in self._expected_items:
            return
        if index >= len(self._origin) or index < -len(self._origin):
            self._expected_items[index] = MISSING
            return
        self._expected_items[index] = self._origin[index]

    def _peek_all(self) -> list[Any]:
        if self._cache is not None:
            return self._cache
        if not self._ops:
            return self._origin
        return self._materialize()

    # -- writes ------------------------------------------------------
    def __setitem__(self, index: Any, value: Any) -> None:
        if isinstance(index, slice):
            if index.step not in (None, 1):
                self._materialize()[index]
            self._ops.append(("set", index, list(value)))
        else:
            self._expect_index(index)
            self._ops.append(("set", index, value))
        self._invalidate()

    def __delitem__(self, index: Any) -> None:
        if isinstance(index, slice):
            self._ops.append(("del", index))
        else:
            self._expect_index(index)
            self._ops.append(("del", index))
        self._invalidate()

    def append(self, value: Any) -> None:
        self._ops.append(("append", value))
        self._invalidate()

    def extend(self, values: Iterable[Any]) -> None:
        values = list(values)
        self._ops.append(("extend", values))
        self._invalidate()

    def insert(self, index: int, value: Any) -> None:
        self._ops.append(("insert", index, value))
        self._invalidate()

    def pop(self, index: int = -1) -> Any:
        if index >= len(self._origin) or index < -len(self._origin):
            self._materialize()[index]
        self._expect_index(index)
        value = self._materialize()[index]
        self._ops.append(("del", index))
        self._invalidate()
        return value

    def remove(self, value: Any) -> None:
        index = self._materialize().index(value)
        self._expect_index(index)
        self._ops.append(("del", index))
        self._invalidate()

    def clear(self) -> None:
        self._ops.append(("clear",))
        self._invalidate()

    def reverse(self) -> None:
        self._ops.append(("reverse",))
        self._invalidate()

    def sort(self, *args: Any, **kwargs: Any) -> None:
        self._ops.append(("sort", args, kwargs))
        self._invalidate()

    def __add__(self, other: Any) -> list[Any]:
        self._full_scan = True
        return self._materialize() + list(other)

    def __radd__(self, other: Any) -> list[Any]:
        self._full_scan = True
        return list(other) + self._materialize()

    def __mul__(self, count: int) -> list[Any]:
        self._full_scan = True
        return self._materialize() * count

    def __rmul__(self, count: int) -> list[Any]:
        self._full_scan = True
        return count * self._materialize()

    def __eq__(self, other: Any) -> bool:
        if not isinstance(other, list):
            return NotImplemented
        self._full_scan = True
        return self._materialize() == other

    def __ne__(self, other: Any) -> bool:
        result = self.__eq__(other)
        if result is NotImplemented:
            return result
        return not result

    def __repr__(self) -> str:
        return repr([_flatten(value) for value in self._materialize()])


class _SetOverlay(set):
    """A set that reads through to an origin set and journals add/discard."""

    def __init__(self, tx: "_Transaction", origin: set, path: list) -> None:
        self._tx = tx
        self._origin = origin
        self._path = path
        self._added: set[Any] = set()
        self._removed: set[Any] = set()
        self._base_fingerprint = _fingerprint(origin, len(origin))

    def _snapshot_state(self) -> Any:
        return (set(self._added), set(self._removed))

    def _restore_state(self, state: Any) -> None:
        added, removed = state
        self._added = set(added)
        self._removed = set(removed)

    def _effective(self) -> set[Any]:
        return (set(self._origin) - self._removed) | self._added

    def __contains__(self, value: Any) -> bool:
        if value in self._removed:
            return False
        return value in self._added or value in self._origin

    def __iter__(self) -> Iterator[Any]:
        return iter(self._effective())

    def __len__(self) -> int:
        return len(self._effective())

    def add(self, value: Any) -> None:
        self._removed.discard(value)
        self._added.add(value)

    def discard(self, value: Any) -> None:
        if value in self:
            self._added.discard(value)
            self._removed.add(value)

    def remove(self, value: Any) -> None:
        if value not in self:
            raise KeyError(value)
        self.discard(value)

    def pop(self) -> Any:
        for value in self:
            self.discard(value)
            return value
        raise KeyError("pop from an empty set")

    def clear(self) -> None:
        for value in list(self):
            self.discard(value)

    def update(self, *others: Iterable[Any]) -> None:
        for other in others:
            for value in other:
                self.add(value)

    def difference_update(self, *others: Iterable[Any]) -> None:
        for other in others:
            for value in other:
                self.discard(value)

    def __ior__(self, other: Iterable[Any]) -> "_SetOverlay":
        self.update(other)
        return self

    def __or__(self, other: Iterable[Any]) -> set[Any]:
        return self._effective() | set(other)

    def __ror__(self, other: Iterable[Any]) -> set[Any]:
        return set(other) | self._effective()

    def __and__(self, other: Iterable[Any]) -> set[Any]:
        return self._effective() & set(other)

    def __rand__(self, other: Iterable[Any]) -> set[Any]:
        return set(other) & self._effective()

    def __sub__(self, other: Iterable[Any]) -> set[Any]:
        return self._effective() - set(other)

    def __rsub__(self, other: Iterable[Any]) -> set[Any]:
        return set(other) - self._effective()

    def __xor__(self, other: Iterable[Any]) -> set[Any]:
        return self._effective() ^ set(other)

    def __rxor__(self, other: Iterable[Any]) -> set[Any]:
        return set(other) ^ self._effective()

    def __eq__(self, other: Any) -> bool:
        if not isinstance(other, (set, frozenset)):
            return NotImplemented
        return self._effective() == other

    def __ne__(self, other: Any) -> bool:
        result = self.__eq__(other)
        if result is NotImplemented:
            return result
        return not result

    def __repr__(self) -> str:
        return repr(self._effective())


def _equal(left: Any, right: Any) -> bool:
    if isinstance(left, _DictOverlay):
        if not isinstance(right, Mapping) or len(left) != len(right):
            return False
        for key in left._iter_keys():
            if key not in right:
                return False
            if not _equal(left._peek(key), right[key]):
                return False
        return True
    if isinstance(left, _ListOverlay):
        if not isinstance(right, list) or len(left) != len(right):
            return False
        for left_item, right_item in zip(left._peek_all(), right):
            if not _equal(left_item, right_item):
                return False
        return True
    if isinstance(left, _SetOverlay):
        if not isinstance(right, (set, frozenset)):
            return False
        return left._effective() == right
    if isinstance(right, (_DictOverlay, _ListOverlay, _SetOverlay)):
        return _equal(right, left)
    try:
        return left == right
    except Exception:
        return False


class _Transaction:
    def __init__(self, merger: Any, base: Any) -> None:
        self.merger = merger
        self.base = base
        self._overlays: dict[int, Any] = {}
        self._plans: list[Any] = []
        self._root_overlay: Any = None
        self._root_reused = False
        self.sealed = False

    # -- wrapping ----------------------------------------------------
    def wrap(self, value: Any, path: list) -> Any:
        if isinstance(value, (_DictOverlay, _ListOverlay, _SetOverlay)):
            return value
        if not _is_container(value):
            return value
        key = id(value)
        overlay = self._overlays.get(key)
        if overlay is not None and overlay._origin is value:
            return overlay
        if isinstance(value, dict):
            overlay = _DictOverlay(self, value, path)
        elif isinstance(value, list):
            overlay = _ListOverlay(self, value, path)
        else:
            overlay = _SetOverlay(self, value, path)
        self._overlays[key] = overlay
        self._plans.append(overlay)
        return overlay

    def wrap_root(self, base: Any) -> Any:
        return self.wrap(base, [])

    def attach_root(self, root: Any, reused: bool) -> None:
        self._root_overlay = root
        self._root_reused = reused

    def seal(self) -> None:
        self.sealed = True

    # -- strategy isolation -----------------------------------------
    def checkpoint(self) -> Any:
        return (len(self._plans), [(plan, plan._snapshot_state()) for plan in self._plans])

    def rollback(self, checkpoint: Any) -> None:
        plan_count, states = checkpoint
        for plan, state in states:
            plan._restore_state(state)
        for plan in self._plans[plan_count:]:
            origin = plan._origin
            cached = self._overlays.get(id(origin))
            if cached is plan:
                del self._overlays[id(origin)]

    # -- commit ------------------------------------------------------
    def _walk(self, path: list) -> Any:
        current = self.base
        for step in path:
            if isinstance(step, int) and not isinstance(step, bool):
                current = current[step]
            else:
                current = current[step]
        return current

    def _verify_origin(self, plan: Any) -> None:
        try:
            current = self._walk(plan._path)
        except (KeyError, IndexError, TypeError):
            raise MergeConflict(plan._path, reason="container is no longer present")
        if current is not plan._origin:
            raise MergeConflict(
                plan._path,
                expected=plan._origin,
                actual=current,
                reason="container identity changed",
            )

    def _verify_dict_plan(self, plan: _DictOverlay) -> None:
        written = set(plan._changes) | set(plan._deleted)
        for key in written:
            if key not in plan._expected:
                continue
            expected = plan._expected[key]
            current = plan._origin.get(key, MISSING)
            if expected is MISSING:
                if current is not MISSING:
                    raise MergeConflict(
                        plan._path + [key],
                        expected=MISSING,
                        actual=current,
                        reason="slot was created after prepare",
                    )
                continue
            if _is_container(expected):
                if current is not expected:
                    raise MergeConflict(
                        plan._path + [key],
                        expected=expected,
                        actual=current,
                        reason="container identity changed",
                    )
            elif current is MISSING or not _equal(current, expected):
                raise MergeConflict(
                    plan._path + [key],
                    expected=expected,
                    actual=current,
                    reason="value changed after prepare",
                )

    def _verify_list_plan(self, plan: _ListOverlay) -> None:
        if plan._full_scan or plan._ops:
            if len(plan._origin) != plan._base_length:
                raise MergeConflict(plan._path, reason="list length changed after prepare")
        if plan._full_scan:
            if plan._base_fingerprint != _fingerprint(plan._origin, plan._base_length):
                raise MergeConflict(
                    plan._path, reason="list contents changed after prepare"
                )
        for index, expected in plan._expected_items.items():
            if not isinstance(index, int):
                continue
            if expected is MISSING:
                if index < len(plan._origin) and index >= -len(plan._origin):
                    raise MergeConflict(
                        plan._path + [index],
                        reason="list item was created after prepare",
                    )
                continue
            if index >= len(plan._origin) or index < -len(plan._origin):
                raise MergeConflict(plan._path + [index], reason="index is out of range")
            if not _equal(plan._origin[index], expected):
                raise MergeConflict(
                    plan._path + [index],
                    expected=expected,
                    actual=plan._origin[index],
                    reason="list item changed after prepare",
                )

    def _verify_set_plan(self, plan: _SetOverlay) -> None:
        if plan._base_fingerprint != _fingerprint(plan._origin, len(plan._origin)):
            raise MergeConflict(plan._path, reason="set contents changed after prepare")

    def verify(self) -> None:
        for plan in self._plans:
            self._verify_origin(plan)
            if isinstance(plan, _DictOverlay):
                self._verify_dict_plan(plan)
            elif isinstance(plan, _ListOverlay):
                self._verify_list_plan(plan)
            elif isinstance(plan, _SetOverlay):
                self._verify_set_plan(plan)

    def _apply_dict_plan(self, plan: _DictOverlay) -> None:
        origin = plan._origin
        for key in plan._deleted:
            if key in origin:
                del origin[key]
        for key, value in plan._changes.items():
            expected = plan._expected.get(key, MISSING)
            if _is_overlay(value):
                if value._origin is expected:
                    continue
                value = _flatten(value)
            if expected is not MISSING and _is_container(expected) and _is_container(value):
                if isinstance(value, type(expected)):
                    if value is not expected:
                        _sync_inplace(expected, value)
                    continue
            origin[key] = value

    def _apply_list_plan(self, plan: _ListOverlay) -> None:
        origin = plan._origin
        for op in plan._ops:
            kind = op[0]
            if kind == "append":
                origin.append(_flatten(op[1]))
            elif kind == "extend":
                origin.extend(_flatten(value) for value in op[1])
            elif kind == "insert":
                origin.insert(op[1], _flatten(op[2]))
            elif kind == "set":
                if isinstance(op[1], slice):
                    origin[op[1]] = [_flatten(value) for value in op[2]]
                else:
                    origin[op[1]] = _flatten(op[2])
            elif kind == "del":
                del origin[op[1]]
            elif kind == "clear":
                origin.clear()
            elif kind == "reverse":
                origin.reverse()
            elif kind == "sort":
                origin.sort(*op[1], **op[2])

    def _apply_set_plan(self, plan: _SetOverlay) -> None:
        origin = plan._origin
        origin.difference_update(plan._removed)
        origin.update(plan._added)

    def commit(self, result: Any = MISSING) -> Any:
        self.verify()
        if self._root_overlay is not None and self._root_reused:
            for plan in self._plans:
                if isinstance(plan, _DictOverlay):
                    self._apply_dict_plan(plan)
                elif isinstance(plan, _ListOverlay):
                    self._apply_list_plan(plan)
                elif isinstance(plan, _SetOverlay):
                    self._apply_set_plan(plan)
            return self.base
        if self._root_overlay is not None and _is_container(self.base):
            _sync_inplace(self.base, _flatten(result))
            return self.base
        return _flatten(result)


_current_tx: contextvars.ContextVar[_Transaction | None] = contextvars.ContextVar(
    "deepmerge_current_transaction", default=None
)


def current_transaction() -> _Transaction | None:
    return _current_tx.get()


_committing: contextvars.ContextVar[tuple[int, ...]] = contextvars.ContextVar(
    "deepmerge_committing", default=()
)


class MergePreview:
    """The result of a prepared merge.

    The preview holds the values that were actually produced by the merge
    strategy, without having modified any of the original containers.  Its
    result can be inspected and later either signed (``commit``) or
    discarded (``reject``).  Signing is one-shot: either a second
    ``commit`` or a concurrent/reentrant ``commit`` raises
    :class:`MergeStateError`.
    """

    def __init__(self, merger: Any, tx: _Transaction, base: Any, nxt: Any, result: Any) -> None:
        self._merger = merger
        self._tx = tx
        self._base = base
        self._nxt = nxt
        self._result = result
        self._state = PREPARED
        self._lock = threading.Lock()

    # -- observation -------------------------------------------------
    @property
    def result(self) -> Any:
        return _detach(self._result)

    @property
    def value(self) -> Any:
        return _detach(self._result)

    @property
    def merged(self) -> Any:
        return _detach(self._result)

    @property
    def prepared(self) -> Any:
        return _detach(self._result)

    @property
    def preview(self) -> Any:
        return _detach(self._result)

    @property
    def state(self) -> str:
        return self._state

    @property
    def committed(self) -> bool:
        return self._state == COMMITTED

    @property
    def rejected(self) -> bool:
        return self._state == REJECTED

    def to_dict(self) -> Any:
        return _flatten(self._result)

    def as_dict(self) -> Any:
        return _flatten(self._result)

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, MergePreview):
            other = other._result
        return _equal(self._result, other)

    def __ne__(self, other: Any) -> bool:
        return not self.__eq__(other)

    def __getitem__(self, key: Any) -> Any:
        value = self._result[key]
        if _is_container(value):
            return _detach(value)
        return value

    def __contains__(self, key: Any) -> bool:
        return key in self._result

    def __iter__(self) -> Iterator[Any]:
        return iter(self._result)

    def __len__(self) -> int:
        return len(self._result)

    def keys(self) -> Any:
        return self._result.keys()

    def items(self) -> Any:
        return self._result.items()

    def values(self) -> Any:
        return self._result.values()

    def get(self, key: Any, default: Any = None) -> Any:
        return self._result.get(key, default)

    def __repr__(self) -> str:
        return f"MergePreview(state={self._state!r}, result={self._result!r})"

    # -- lifecycle ---------------------------------------------------
    def commit(self) -> Any:
        marker = id(self)
        if marker in _committing.get():
            raise MergeStateError("merge is already being signed")
        with self._lock:
            if self._state == COMMITTED:
                raise MergeStateError("merge has already been signed")
            if self._state == COMMITTING:
                raise MergeStateError("merge is already being signed")
            if self._state == REJECTED:
                raise MergeRejected("merge was rejected")
            self._state = COMMITTING
        token = _committing.set(_committing.get() + (marker,))
        try:
            result = self._tx.commit(self._result)
        except BaseException:
            with self._lock:
                self._state = PREPARED
            raise
        finally:
            _committing.reset(token)
        with self._lock:
            self._state = COMMITTED
        return result

    def apply(self) -> Any:
        return self.commit()

    def sign(self) -> Any:
        return self.commit()

    def reject(self) -> None:
        with self._lock:
            if self._state == COMMITTED:
                raise MergeStateError("merge has already been signed")
            if self._state == COMMITTING:
                raise MergeStateError("merge is already being signed")
            self._state = REJECTED

    def abort(self) -> None:
        self.reject()

    def discard(self) -> None:
        self.reject()

    def close(self) -> None:
        self.reject()
