from __future__ import annotations

from collections.abc import Generator, Mapping, MutableMapping, MutableSequence, Sequence
from typing import TYPE_CHECKING, Any

from .constructor import WILDCARDS_PATTERN, Constructor
from .data import Data
from .exceptions import IncludeCycleError

if TYPE_CHECKING:  # pragma: no cover
    from yaml.cyaml import _CLoader
    from yaml.loader import _Loader


__all__ = ["expand", "lazy_load", "load"]


_CACHE_ATTR = "_include_expansion_cache"


def _new_cache() -> dict[str, dict[Any, Any]]:
    return {"raw": {}, "resolved": {}}


def _shared_cache(constructor: Constructor) -> dict[str, dict[Any, Any]]:
    cache = getattr(constructor, _CACHE_ATTR, None)
    if cache is None:
        cache = _new_cache()
        setattr(constructor, _CACHE_ATTR, cache)
    return cache


def _copy_plain(obj: Any, memo: dict[int, Any]) -> Any:
    """Copy containers while preserving aliases, cycles and ``Data`` identities."""
    if isinstance(obj, Data):
        return obj

    if isinstance(obj, Mapping):
        obj_id = id(obj)
        if obj_id in memo:
            return memo[obj_id]
        if not isinstance(obj, MutableMapping):
            return obj
        result: dict[Any, Any] = {}
        memo[obj_id] = result
        for key, value in obj.items():
            result[key] = _copy_plain(value, memo)
        return result

    if isinstance(obj, Sequence) and not isinstance(obj, (bytearray, bytes, memoryview, str)):
        obj_id = id(obj)
        if obj_id in memo:
            return memo[obj_id]
        if not isinstance(obj, MutableSequence):
            return obj
        result: list[Any] = []
        memo[obj_id] = result
        for value in obj:
            result.append(_copy_plain(value, memo))
        return result

    return obj


class _Expansion:
    """Expand :class:`.Data` placeholders while preserving object identity.

    Parsed content and fully expanded results are cached in ``cache``.  An
    interrupted traversal can therefore resume without opening files that were
    already read successfully, while a failed nested expansion is never marked
    as complete and is retried as a whole.
    """

    def __init__(
        self,
        loader_type: type[_Loader | _CLoader],
        constructor: Constructor,
        nested: bool,
        cache: dict[str, dict[Any, Any]] | None = None,
        revisions: dict[str, Any] | None = None,
    ):
        self.loader_type = loader_type
        self.constructor = constructor
        self.nested = nested
        self.cache = _new_cache() if cache is None else cache
        self.revisions = revisions
        self.visited: set[int] = set()
        self.active_paths: list[str] = []

    def _resolve_data(self, data: Data) -> tuple[Any, list[Any]]:
        """Resolve one physical declaration, returning nested receipts too."""
        data_id = id(data)
        key = (self.loader_type, data_id)
        resolved_key = (key, self.nested)
        resolved = self.cache["resolved"]
        if resolved_key in resolved and resolved[resolved_key][0] is data:
            return resolved[resolved_key][1], []

        path = self.constructor.resolve_urlpath(data)
        cycle_key = None if WILDCARDS_PATTERN.match(path) else path
        if self.nested and cycle_key is not None and cycle_key in self.active_paths:
            raise IncludeCycleError([*self.active_paths, cycle_key])

        raw_cache = self.cache["raw"]
        if key in raw_cache and raw_cache[key][0] is data:
            parsed = raw_cache[key][1]
        else:
            parsed = self.constructor.load(
                self.loader_type,
                data,
                source=path,
                revisions=self.revisions,
            )
            raw_cache[key] = (data, parsed)

        receipts: list[Any] = []
        result = _copy_plain(parsed, {})
        if self.nested and cycle_key is not None:
            self.active_paths.append(cycle_key)
            try:
                result = self._walk_collect(result, receipts, set())
            finally:
                self.active_paths.pop()

        resolved[resolved_key] = (data, result)
        return result, receipts

    def _walk_collect(self, obj: Any, receipts: list[Any], visited: set[int]) -> Any:
        """Expand a private copy completely before the caller publishes it."""
        if isinstance(obj, Data):
            result, nested_receipts = self._resolve_data(obj)
            receipts.extend(nested_receipts)
            receipts.append(result)
            return result

        if isinstance(obj, Mapping):
            obj_id = id(obj)
            if obj_id in visited:
                return obj
            if not isinstance(obj, MutableMapping):  # pragma: no cover
                raise ValueError(f"{obj} is not mutable")
            visited.add(obj_id)
            for key, value in obj.items():
                obj[key] = self._walk_collect(value, receipts, visited)
            return obj

        if isinstance(obj, Sequence) and not isinstance(obj, (bytearray, bytes, memoryview, str)):
            obj_id = id(obj)
            if obj_id in visited:
                return obj
            if not isinstance(obj, MutableSequence):  # pragma: no cover
                raise ValueError(f"{obj} is not mutable")
            visited.add(obj_id)
            for index, value in enumerate(obj):
                obj[index] = self._walk_collect(value, receipts, visited)
            return obj

        return obj

    def walk(self, obj: Any) -> Generator[Any, None, Any]:
        """Expand ``obj`` in place and yield each completed include slot."""
        if isinstance(obj, Data):
            result, receipts = self._resolve_data(obj)
            yield from receipts
            yield result
            return result

        if isinstance(obj, Mapping):
            obj_id = id(obj)
            if obj_id in self.visited:
                return obj
            if not isinstance(obj, MutableMapping):  # pragma: no cover
                raise ValueError(f"{obj} is not mutable")
            self.visited.add(obj_id)
            for key, value in obj.items():
                if isinstance(value, Data):
                    result, receipts = self._resolve_data(value)
                    obj[key] = result
                    yield from receipts
                    yield result
                else:
                    obj[key] = yield from self.walk(value)
            return obj

        if isinstance(obj, Sequence) and not isinstance(obj, (bytearray, bytes, memoryview, str)):
            obj_id = id(obj)
            if obj_id in self.visited:
                return obj
            if not isinstance(obj, MutableSequence):  # pragma: no cover
                raise ValueError(f"{obj} is not mutable")
            self.visited.add(obj_id)
            for index, value in enumerate(obj):
                if isinstance(value, Data):
                    result, receipts = self._resolve_data(value)
                    obj[index] = result
                    yield from receipts
                    yield result
                else:
                    obj[index] = yield from self.walk(value)
            return obj

        return obj


def _copy_expanded(state: _Expansion, obj: Any, memo: dict[int, Any]) -> Any:
    """Build an expanded copy of ``obj``, preserving aliases and cycles."""
    if isinstance(obj, Data):
        obj_id = id(obj)
        if obj_id in memo:
            return memo[obj_id]
        result, _ = state._resolve_data(obj)
        memo[obj_id] = result
        return result

    if isinstance(obj, Mapping):
        obj_id = id(obj)
        if obj_id in memo:
            return memo[obj_id]
        if not isinstance(obj, MutableMapping):
            return obj
        result: dict[Any, Any] = {}
        memo[obj_id] = result
        for key, value in obj.items():
            result[key] = _copy_expanded(state, value, memo)
        return result

    if isinstance(obj, Sequence) and not isinstance(obj, (bytearray, bytes, memoryview, str)):
        obj_id = id(obj)
        if obj_id in memo:
            return memo[obj_id]
        if not isinstance(obj, MutableSequence):
            return obj
        result: list[Any] = []
        memo[obj_id] = result
        for value in obj:
            result.append(_copy_expanded(state, value, memo))
        return result

    return obj


def load(
    obj: Any,
    loader_type: type[_Loader | _CLoader],
    constructor: Constructor,
    inplace: bool = False,
    nested: bool = False,
) -> Any:
    """Recursively load and parse all :class:`.Data` instances within ``obj``.

    If :attr:`.Constructor.autoload` is set to :data:`False`, :func:`yaml.load` will not open or read included files.
    In this case, :func:`yaml.load` returns an object containing :class:`.Data` instances, but the included files remain unprocessed.
    This function opens and parses those included files represented by :class:`.Data` instances within ``obj``.

    Args:
        obj: An object containing :class:`.Data` instances.
        loader_type: The type of PyYAML Loader used for parsing strings in included files.
        constructor: A :class:`.Constructor` instance used to locate, open, and read included files.
        inplace: Whether to perform in-place replacement for each :class:`.Data` instance in ``obj``.

        nested: Whether to recursively parse and load "include statements" inside :class:`.Data` instances.

            Note:
                - The ``nested`` argument is used to handle scenarios of nested includes, also known as "include within include".
                - The function is always recursive, regardless of the ``nested`` argument value.

    Returns:
        The fully parsed object with all included files loaded and processed.

    Warning:
        This function is **recursive** and can lead to a **stack overflow** if ``obj`` is too deeply nested.

    """
    state = _Expansion(loader_type, constructor, nested)
    if inplace:
        generator = state.walk(obj)
        try:
            while True:
                next(generator)
        except StopIteration as stop:
            return stop.value
    else:
        return _copy_expanded(state, obj, {})


def expand(
    obj: Any,
    loader_type: type[_Loader | _CLoader],
    constructor: Constructor,
    source: str | None = None,
) -> Any:
    """Expand every :class:`.Data` placeholder in ``obj`` as one transaction.

    Included files are read against a single pinned revision each.  On any
    error the partially expanded copy is discarded and ``obj`` is left
    untouched, so a later call can retry against a new file version.
    """
    revisions: dict[str, Any] = {}
    state = _Expansion(loader_type, constructor, True, cache=_new_cache(), revisions=revisions)
    if source is not None:
        state.active_paths.append(constructor.resolve_source(source))
    try:
        result = _copy_expanded(state, obj, {})
        for path in revisions:
            constructor.verify_revision(path, revisions)
        return result
    finally:
        state.active_paths.clear()


def lazy_load(
    obj: Any, loader_type: type[_Loader | _CLoader], constructor: Constructor, nested: bool = False
) -> Generator[Any, None, Any]:
    """Recursively load and parse all :class:`.Data` instances inside ``obj`` in generative mode.

    This function is similar to :func:`load`, with the following differences:

    * It returns a :term:`generator` that yields each completed include slot as
      soon as it has been installed into ``obj`` (or into a fully expanded
      nested value).
    * It performs in-place parsing and replacement, but does not return the fully
      parsed object.

    Yields:
        Object parsed from each completed :class:`.Data` slot.
    """
    state = _Expansion(loader_type, constructor, nested, cache=_shared_cache(constructor))
    if isinstance(obj, Data):
        result, receipts = state._resolve_data(obj)
        yield from receipts
        yield result
        return result
    return (yield from state.walk(obj))
