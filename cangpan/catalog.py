"""Versioned inventory catalog with sparse overlay layers.

The catalog keeps the original (possibly very large) table documents as a
shared base and records each committed change as a small immutable overlay
delta.  A mutation touching a few objects therefore never copies the hundreds
of thousands of unrelated paths: read cost is proportional to path depth and
peak extra memory is proportional to the changed slots.

Every committed move/deletion advances the catalog version.  Reports capture
a version and reopen a :class:`CatalogView` that resolves paths exactly as
they existed at that version.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .paths import MISSING, PathRef, parse_path, resolve as _resolve_with_pydash


TOMBSTONE = object()

OverlayKey = Tuple[str, Tuple[Any, ...]]
Overlay = Dict[OverlayKey, Any]


@dataclass
class VersionMeta:
    number: int
    label: str
    timestamp: float
    change_count: int
    detail: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": self.number,
            "number": self.number,
            "label": self.label,
            "timestamp": self.timestamp,
            "change_count": self.change_count,
            "detail": dict(self.detail),
        }


class CatalogView:
    """Read-only resolution bound to one catalog version."""

    def __init__(self, catalog: "VersionedCatalog", version: int):
        self.catalog = catalog
        self.version = version
        self._overlay = catalog.overlay_at(version)

    def read(self, table: str, path: Any, default: Any = MISSING) -> Any:
        return self.catalog.resolve_at(self._overlay, table, path, default=default)

    def get(self, table: str, path: Any, default: Any = None) -> Any:
        return self.read(table, path, default=default)

    def exists(self, table: str, path: Any) -> bool:
        try:
            self.read(table, path)
            return True
        except KeyError:
            return False

    def table(self, table: str) -> Any:
        """Return the table root as visible at this version (overlay-aware)."""
        return self.read(table, (), default=self.catalog.base_table(table))

    def to_dict(self) -> Dict[str, Any]:
        return {"version": self.version}


class VersionedCatalog:
    """Holds table documents and a linear history of sparse overlay deltas."""

    def __init__(self, tables: Optional[Dict[str, Any]] = None):
        self._base_tables: Dict[str, Any] = dict(tables or {})
        self._deltas: List[Overlay] = []
        self._head_overlay: Overlay = {}
        self._versions: List[VersionMeta] = []
        self._clock = time.time

    # -- table management -------------------------------------------------

    def add_table(self, table_id: str, document: Any = None, *, overwrite: bool = False) -> None:
        if table_id in self._base_tables and not overwrite:
            raise ValueError(f"table {table_id!r} already exists")
        self._base_tables[table_id] = document if document is not None else {}

    def seed_table(self, table_id: str, document: Any) -> None:
        """Seed (or replace) a base table document before any commits."""
        self._base_tables[table_id] = document

    def has_table(self, table_id: str) -> bool:
        return table_id in self._base_tables

    def table_ids(self) -> List[str]:
        return list(self._base_tables.keys())

    def base_table(self, table_id: str) -> Any:
        if table_id not in self._base_tables:
            from .errors import UnknownTableError

            raise UnknownTableError(f"unknown table: {table_id!r}")
        return self._base_tables[table_id]

    @property
    def tables(self) -> Dict[str, Any]:
        """Mapping of table id to current head-visible document roots.

        The returned roots are the shared base documents; slot-level reads
        must go through :meth:`read` so overlays are honoured.
        """
        return dict(self._base_tables)

    # -- versions ---------------------------------------------------------

    @property
    def version(self) -> int:
        """Current head version number (``0`` is the seeded base catalog)."""
        return len(self._deltas)

    @property
    def current_version(self) -> int:
        return self.version

    @property
    def head_version(self) -> int:
        return self.version

    def versions(self) -> List[VersionMeta]:
        return list(self._versions)

    def version_info(self, version: int) -> VersionMeta:
        if version == 0:
            return VersionMeta(number=0, label="base", timestamp=0.0, change_count=0)
        if not 1 <= version <= len(self._versions):
            raise IndexError(f"unknown catalog version: {version}")
        return self._versions[version - 1]

    def view(self, version: Optional[int] = None) -> CatalogView:
        target = self.version if version is None else version
        if target < 0 or target > self.version:
            raise IndexError(f"catalog version {target} does not exist")
        return CatalogView(self, target)

    def overlay_at(self, version: int) -> Overlay:
        """Merge deltas up to and including ``version`` into one sparse map."""
        overlay: Overlay = {}
        for delta in self._deltas[:version]:
            overlay.update(delta)
        return overlay

    # -- writes (commit-oriented) -----------------------------------------

    def _key(self, table: str, ref: PathRef) -> OverlayKey:
        return (table, tuple(ref.segments))

    def commit(
        self,
        changes: List[Tuple[str, Any, Any]],
        label: str = "change",
        *,
        detail: Optional[Dict[str, Any]] = None,
    ) -> int:
        """Commit sparse path changes.

        Each change is ``(table_id, path, value)``; use :data:`TOMBSTONE`
        as the value to delete a slot.  Returns the new version number.
        """
        delta: Overlay = {}
        for table, path, value in changes:
            ref = parse_path(path)
            delta[self._key(table, ref)] = value

        self._deltas.append(delta)
        self._head_overlay.update(delta)
        number = len(self._deltas)
        self._versions.append(
            VersionMeta(
                number=number,
                label=label,
                timestamp=self._clock(),
                change_count=len(delta),
                detail=dict(detail or {}),
            )
        )
        return number

    def set_path(self, table: str, path: Any, value: Any, label: str = "set") -> int:
        return self.commit([(table, path, value)], label=label)

    def delete_path(self, table: str, path: Any, label: str = "delete") -> int:
        return self.commit([(table, path, TOMBSTONE)], label=label)

    def patch_paths(self, changes: List[Tuple[str, Any, Any]], label: str = "patch") -> int:
        return self.commit(changes, label=label)

    # -- reads ------------------------------------------------------------

    def resolve_at(
        self,
        overlay: Overlay,
        table: str,
        path: Any,
        default: Any = MISSING,
    ) -> Any:
        if table not in self._base_tables:
            from .errors import UnknownTableError

            raise UnknownTableError(f"unknown table: {table!r}")

        ref = parse_path(path)
        node: Any = self._base_tables[table]
        prefix: Tuple[Any, ...] = ()

        if len(ref.segments) == 0:
            key = (table, ())
            if key in overlay:
                value = overlay[key]
                if value is TOMBSTONE:
                    if default is MISSING:
                        raise KeyError(f"path {ref!r} is deleted")
                    return default
                return value
            return node

        final_key: OverlayKey = (table, tuple(ref.segments))
        exact_hit = final_key in overlay

        for segment in ref.segments:
            full = prefix + (segment,)
            overlay_key = (table, full)
            if overlay_key in overlay:
                value = overlay[overlay_key]
                prefix = full
                if value is TOMBSTONE:
                    if default is MISSING:
                        raise KeyError(f"path {ref!r} is deleted")
                    return default
                node = value
                continue

            next_node = _overlay_descend(node, segment)
            if next_node is MISSING:
                child_prefix = prefix + (segment,)
                synthetic_kind = _overlay_descendant_kind(overlay, table, child_prefix)
                if synthetic_kind is not None:
                    # A sparse patch exists beneath a missing intermediate node;
                    # synthesise the container so the deeper overlay resolves.
                    node = [] if synthetic_kind == "list" else {}
                    prefix = child_prefix
                    continue
                if default is MISSING:
                    raise KeyError(f"path {ref!r} not found in table {table!r}")
                return default
            node = next_node
            prefix = full

        if exact_hit:
            return node
        return self._merge_descendant_overlays(node, tuple(ref.segments), table, overlay)

    def _merge_descendant_overlays(
        self,
        node: Any,
        prefix_segments: Tuple[Any, ...],
        table: str,
        overlay: Overlay,
    ) -> Any:
        """Apply sparse overlay patches beneath a resolved container.

        Only containers touched by actual mutations are shallow-copied
        (copy-on-write); unrelated huge subtrees stay shared with the base.
        """
        suffix_patches: List[Tuple[Tuple[Any, ...], Any]] = []
        for (patch_table, key_segments), value in overlay.items():
            if patch_table != table or len(key_segments) <= len(prefix_segments):
                continue
            if tuple(key_segments[: len(prefix_segments)]) == prefix_segments:
                suffix_patches.append((tuple(key_segments[len(prefix_segments):]), value))

        if not suffix_patches or not isinstance(node, (dict, list)):
            return node

        materialized = _copy_container(node)
        for suffix, value in suffix_patches:
            _apply_patch(materialized, suffix, value)
        return materialized

    def read(
        self,
        table: str,
        path: Any,
        default: Any = MISSING,
        *,
        version: Optional[int] = None,
    ) -> Any:
        """Read a path at the head version or at a specific historical version."""
        if version is None or version == self.version:
            overlay = self._head_overlay
        else:
            overlay = self.overlay_at(version)
        return self.resolve_at(overlay, table, path, default=default)

    def exists(self, table: str, path: Any, *, version: Optional[int] = None) -> bool:
        try:
            self.read(table, path, version=version)
            return True
        except (KeyError, IndexError, TypeError, ValueError):
            return False

    def read_document(self, table: str) -> Any:
        """Read a table root through the head overlay (used for list rewrites)."""
        return self.read(table, (), default=self.base_table(table))

    def changed_paths(self) -> List[Dict[str, Any]]:
        """List every currently-overlaid slot (bounded by actual mutations)."""
        result = []
        for (table, segments), value in self._head_overlay.items():
            result.append(
                {
                    "table": table,
                    "segments": list(segments),
                    "deleted": value is TOMBSTONE,
                }
            )
        return result

    # -- verb aliases -----------------------------------------------------

    get_path = read
    read_path = read
    at = view
    version_view = view
    snapshot = view
    set = set_path
    delete = delete_path
    patch = patch_paths


def _overlay_descend(node: Any, key: Any) -> Any:
    """Descend one segment using pydash-compatible lookup semantics."""
    if isinstance(node, dict):
        value = node.get(key, MISSING)
        if value is MISSING and not isinstance(key, int):
            try:
                value = node.get(int(key), MISSING)
            except (TypeError, ValueError):
                pass
        return value

    if isinstance(node, (list, tuple)):
        try:
            return node[key]
        except (TypeError, IndexError, KeyError):
            try:
                return node[int(key)]
            except (TypeError, IndexError, ValueError):
                return MISSING

    try:
        return node[key]
    except Exception:
        pass
    try:
        return getattr(node, key)
    except Exception:
        return MISSING


def _copy_container(node: Any) -> Any:
    if isinstance(node, dict):
        return dict(node)
    if isinstance(node, list):
        return list(node)
    return node


def _set_container_item(container: Any, key: Any, value: Any) -> None:
    if isinstance(container, dict):
        container[key] = value
        return
    if isinstance(container, list):
        try:
            index = key if isinstance(key, int) else int(key)
        except (TypeError, ValueError):
            return
        if index < 0:
            return
        if index < len(container):
            container[index] = value
        else:
            if index > len(container):
                container.extend([None] * (index - len(container)))
            container.append(value)
        return
    try:
        setattr(container, key, value)
    except Exception:
        pass


def _delete_container_item(container: Any, key: Any) -> None:
    if isinstance(container, dict):
        container.pop(key, None)
        if not isinstance(key, int):
            try:
                container.pop(int(key), None)
            except (TypeError, ValueError):
                pass
        return
    if isinstance(container, list):
        try:
            index = key if isinstance(key, int) else int(key)
        except (TypeError, ValueError):
            return
        if 0 <= index < len(container):
            container[index] = None


def _apply_patch(root: Any, suffix: Tuple[Any, ...], value: Any) -> None:
    current = root
    for key in suffix[:-1]:
        child = _overlay_descend(current, key)
        if isinstance(child, (dict, list)):
            child = _copy_container(child)
            _set_container_item(current, key, child)
        else:
            child = {} if isinstance(key, str) and not _is_int_like(key) else []
            _set_container_item(current, key, child)
        current = child

    last = suffix[-1]
    if value is TOMBSTONE:
        _delete_container_item(current, last)
    else:
        _set_container_item(current, last, value)


def _is_int_like(key: Any) -> bool:
    if isinstance(key, int):
        return True
    if isinstance(key, str):
        try:
            int(key)
            return True
        except ValueError:
            return False
    return False


def _overlay_descendant_kind(
    overlay: Overlay,
    table: str,
    prefix_segments: Tuple[Any, ...],
) -> Optional[str]:
    """Return the container kind needed for a missing intermediate prefix.

    Scans the sparse overlay for patches below ``prefix_segments`` and derives
    the kind of the first missing level from the next path segment.
    """
    prefix_length = len(prefix_segments)
    for (patch_table, key_segments), _value in overlay.items():
        if patch_table != table or len(key_segments) <= prefix_length:
            continue
        if tuple(key_segments[:prefix_length]) == prefix_segments:
            next_segment = key_segments[prefix_length]
            return "list" if isinstance(next_segment, int) or _is_int_like(next_segment) else "dict"
    return None
