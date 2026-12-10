"""A small in-process Redis-compatible double for settlement tests.

It implements exactly the command surface used by ``rq.settlement`` and by the
RQ deferred/ready promotion path (hashes, strings, sets, sorted sets, lists
and WATCH/MULTI/EXEC pipelines).  Values cross the boundary as UTF-8 bytes
like a real ``redis.Redis`` client with ``decode_responses=False``.

The store is thread-safe and tracks per-key mutation versions so concurrent
WATCH/MULTI transactions behave like Redis (a watched key changed by another
writer makes ``EXEC`` raise ``redis.exceptions.WatchError``).
"""

from __future__ import annotations

import threading
from typing import Any

from redis.exceptions import WatchError


def _encode(value: Any) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return value.encode('utf-8')
    if isinstance(value, int):
        return str(value).encode('utf-8')
    if isinstance(value, float):
        return repr(value).encode('utf-8')
    return str(value).encode('utf-8')


class FakePipeline:
    def __init__(self, redis: FakeRedis) -> None:
        self._redis = redis
        self._stack: list[tuple[str, tuple, dict]] = []
        self.watching = False
        self.explicit_transaction = False
        self._watched: dict[str, int] = {}

    def __enter__(self) -> FakePipeline:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.reset()

    def reset(self) -> None:
        self._stack.clear()
        self.watching = False
        self.explicit_transaction = False
        self._watched.clear()

    # -- transaction control ---------------------------------------------

    def watch(self, *keys: str) -> None:
        self.watching = True
        for key in keys:
            self._watched[key] = self._redis.version_of(key)

    def unwatch(self) -> None:
        self.watching = False
        self._watched.clear()

    def multi(self) -> None:
        if self.explicit_transaction:
            raise RuntimeError('Cannot issue nested calls to MULTI')
        if self._stack:
            raise RuntimeError('Commands without an initial WATCH have already been issued')
        self.explicit_transaction = True

    def execute(self, raise_on_error: bool = True) -> list[Any]:
        if not self._stack:
            self.reset()
            return []
        if self.explicit_transaction or self._watched:
            results = self._redis.execute_transaction(self._stack, self._watched)
        else:
            results = [self._redis.dispatch(command, args, kwargs) for command, args, kwargs in self._stack]
        self.reset()
        return results

    # -- command dispatch (buffered or immediate after WATCH) --------------

    def _record(self, command: str, *args: Any, **kwargs: Any) -> Any:
        if self.watching and not self.explicit_transaction:
            return self._redis.dispatch(command, args, kwargs)
        self._stack.append((command, args, kwargs))
        return self

    def __getattr__(self, name: str) -> Any:
        # Only command methods reach here; dunder attrs are resolved normally.
        if name.startswith('_'):
            raise AttributeError(name)

        def method(*args: Any, **kwargs: Any) -> Any:
            return self._record(name.upper(), *args, **kwargs)

        return method


class FakeRedis:
    """In-memory subset of the redis-py ``Redis`` client."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._strings: dict[str, Any] = {}
        self._hashes: dict[str, dict[bytes, bytes]] = {}
        self._sets: dict[str, set[bytes]] = {}
        self._zsets: dict[str, dict[bytes, float]] = {}
        self._lists: dict[str, list[bytes]] = {}
        self._versions: dict[str, int] = {}

    # -- test helpers -----------------------------------------------------

    def flushdb(self) -> None:
        with self._lock:
            self._strings.clear()
            self._hashes.clear()
            self._sets.clear()
            self._zsets.clear()
            self._lists.clear()
            self._versions.clear()

    def close(self) -> None:
        self.flushdb()

    def ping(self) -> bool:
        return True

    def info(self, section: str | None = None) -> dict[str, str]:
        return {'redis_version': '7.2.0', 'redis_mode': 'standalone', 'os': 'fake'}

    def dbsize(self) -> int:
        with self._lock:
            return (
                len(self._strings)
                + len(self._hashes)
                + len(self._sets)
                + len(self._zsets)
                + len(self._lists)
            )

    def version_of(self, key: str) -> int:
        return self._versions.get(key, 0)

    def _bump(self, key: str) -> None:
        self._versions[key] = self._versions.get(key, 0) + 1

    def pipeline(self) -> FakePipeline:
        return FakePipeline(self)

    def __getattr__(self, name: str) -> Any:
        # Expose the redis-py style command surface (sadd/hset/zrange/...).
        if name.startswith('_'):
            raise AttributeError(name)

        def command_method(*args: Any, **kwargs: Any) -> Any:
            return self.dispatch(name.upper(), args, kwargs)

        return command_method

    # -- transaction runner ----------------------------------------------

    def execute_transaction(
        self,
        stack: list[tuple[str, tuple, dict]],
        watched: dict[str, int],
    ) -> list[Any]:
        with self._lock:
            for key, version in watched.items():
                if self._versions.get(key, 0) != version:
                    raise WatchError(f'WATCH failed for key {key!r}')
            return [self.dispatch(command, args, kwargs, _locked=True) for command, args, kwargs in stack]

    # -- dispatch ---------------------------------------------------------

    def dispatch(self, command: str, args: tuple, kwargs: dict, *, _locked: bool = False) -> Any:
        handler = getattr(self, f'_cmd_{command.lower()}', None)
        if handler is None:
            raise NotImplementedError(f'FakeRedis does not implement {command}')
        if _locked:
            return handler(*args, **kwargs)
        with self._lock:
            return handler(*args, **kwargs)

    # -- strings ----------------------------------------------------------

    def _cmd_incr(self, key: str) -> int:
        current = self._strings.get(key, 0)
        if isinstance(current, bytes):
            current = int(current.decode())
        value = int(current) + 1
        self._strings[key] = value
        self._bump(key)
        return value

    def _cmd_set(self, key: str, value: Any, nx: bool = False, **_: Any) -> bool | None:
        if nx and key in self._strings:
            return None
        self._strings[key] = _encode(value)
        self._bump(key)
        return True

    def _cmd_get(self, key: str) -> bytes | None:
        value = self._strings.get(key)
        return value if isinstance(value, bytes) else (None if value is None else _encode(value))

    def _cmd_delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            if key in self._strings:
                del self._strings[key]
                removed += 1
            if key in self._hashes:
                del self._hashes[key]
                removed += 1
            if key in self._sets:
                del self._sets[key]
                removed += 1
            if key in self._zsets:
                del self._zsets[key]
                removed += 1
            if key in self._lists:
                del self._lists[key]
                removed += 1
            self._bump(key)
        return removed

    def _cmd_exists(self, *keys: str) -> int:
        return sum(
            key in self._strings or key in self._hashes or key in self._sets or key in self._zsets or key in self._lists
            for key in keys
        )

    def _cmd_expire(self, key: str, seconds: int) -> int:
        return 1 if self._key_exists(key) else 0

    def _key_exists(self, key: str) -> bool:
        return any(
            store.get(key) is not None
            for store in (self._strings, self._hashes, self._sets, self._zsets, self._lists)
        )

    # -- hashes -----------------------------------------------------------

    def _hash(self, key: str) -> dict[bytes, bytes]:
        return self._hashes.setdefault(key, {})

    def _cmd_hset(self, key: str, field: Any = None, value: Any = None, mapping: dict | None = None, **_: Any) -> int:
        h = self._hash(key)
        added = 0
        items: dict[Any, Any] = dict(mapping or {})
        if field is not None:
            items[field] = value
        for raw_field, raw_value in items.items():
            encoded_field = _encode(raw_field)
            if encoded_field not in h:
                added += 1
            h[encoded_field] = _encode(raw_value)
        self._bump(key)
        return added

    def _cmd_hget(self, key: str, field: Any) -> bytes | None:
        return self._hashes.get(key, {}).get(_encode(field))

    def _cmd_hgetall(self, key: str) -> dict[bytes, bytes]:
        return dict(self._hashes.get(key, {}))

    def _cmd_hmget(self, key: str, *fields: Any) -> list[bytes | None]:
        h = self._hashes.get(key, {})
        return [h.get(_encode(field)) for field in fields]

    def _cmd_hdel(self, key: str, *fields: Any) -> int:
        h = self._hashes.get(key)
        if not h:
            return 0
        removed = 0
        for field in fields:
            if h.pop(_encode(field), None) is not None:
                removed += 1
        self._bump(key)
        return removed

    # -- sets -------------------------------------------------------------

    def _cmd_sadd(self, key: str, *members: Any) -> int:
        s = self._sets.setdefault(key, set())
        added = 0
        for member in members:
            encoded = _encode(member)
            if encoded not in s:
                s.add(encoded)
                added += 1
        if added:
            self._bump(key)
        return added

    def _cmd_smembers(self, key: str) -> set[bytes]:
        return set(self._sets.get(key, set()))

    def _cmd_srem(self, key: str, *members: Any) -> int:
        s = self._sets.get(key)
        if not s:
            return 0
        removed = 0
        for member in members:
            if _encode(member) in s:
                s.remove(_encode(member))
                removed += 1
        if removed:
            self._bump(key)
        return removed

    # -- sorted sets ------------------------------------------------------

    def _cmd_zadd(self, key: str, mapping: dict, **_: Any) -> int:
        z = self._zsets.setdefault(key, {})
        added = 0
        for member, score in mapping.items():
            encoded = _encode(member)
            if encoded not in z:
                added += 1
            z[encoded] = float(score)
        self._bump(key)
        return added

    def _cmd_zrange(self, key: str, start: int, end: int, **_: Any) -> list[bytes]:
        z = self._zsets.get(key, {})
        ordered = sorted(z.items(), key=lambda item: (item[1], item[0]))
        members = [member for member, _ in ordered]
        if end == -1:
            return members[start:]
        return members[start : end + 1]

    def _cmd_zscore(self, key: str, member: Any) -> float | None:
        return self._zsets.get(key, {}).get(_encode(member))

    def _cmd_zrem(self, key: str, *members: Any) -> int:
        z = self._zsets.get(key)
        if not z:
            return 0
        removed = 0
        for member in members:
            if z.pop(_encode(member), None) is not None:
                removed += 1
        if removed:
            self._bump(key)
        return removed

    # -- lists ------------------------------------------------------------

    def _cmd_rpush(self, key: str, *values: Any) -> int:
        lst = self._lists.setdefault(key, [])
        lst.extend(_encode(value) for value in values)
        self._bump(key)
        return len(lst)

    def _cmd_lpush(self, key: str, *values: Any) -> int:
        lst = self._lists.setdefault(key, [])
        lst[0:0] = [_encode(value) for value in values]
        self._bump(key)
        return len(lst)

    def _cmd_lrange(self, key: str, start: int, end: int) -> list[bytes]:
        lst = self._lists.get(key, [])
        if end == -1:
            return list(lst[start:])
        return list(lst[start : end + 1])

    def _cmd_lpop(self, key: str) -> bytes | None:
        lst = self._lists.get(key)
        if not lst:
            return None
        value = lst.pop(0)
        self._bump(key)
        return value
