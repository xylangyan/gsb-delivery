"""Metadata-only reference delivery helpers.

This module provides the pieces needed to move a variable (or a group of
variables) inside an existing reference set without re-scanning the source
data.  Only keys below the selected prefixes and the small JSON metadata
objects are touched; chunk references are copied through untouched, so no
chunk body is fetched and references belonging to unselected variables keep
their values.

The important invariant is that a Zarr v2 reference set remains consistent in
both native opening modes: ``use_consolidated=True`` (the ``.zmetadata`` copy)
and ``use_consolidated=False`` (the per-key ``.zarray``/``.zattrs`` copies).
"""

from __future__ import annotations

import copy
import hashlib
import uuid
from collections.abc import Mapping, MutableMapping
from datetime import datetime, timezone
from typing import Any

import fsspec
import ujson


class DeliveryError(RuntimeError):
    """Base class for reference delivery failures."""


class PermissionDenied(DeliveryError):
    """The requested rename was not included in the approved manifest."""


class DeliveryConflict(DeliveryError):
    """A transaction identifier was reused with different contents."""


def _load_json(value: Any) -> dict | None:
    """Decode an inline JSON metadata value, returning None for references."""
    if isinstance(value, dict):
        return copy.deepcopy(value)
    if isinstance(value, (bytes, str)):
        try:
            decoded = ujson.loads(value)
        except (ValueError, TypeError):
            return None
        return decoded if isinstance(decoded, dict) else None
    return None


def _dump_like(original: Any, value: dict) -> Any:
    """Encode a metadata object using the representation of the input value."""
    if isinstance(original, bytes):
        return ujson.dumps(value).encode()
    if isinstance(original, str):
        return ujson.dumps(value)
    return value


def _is_meta(key: str) -> bool:
    name = key.rsplit("/", 1)[-1]
    return name.startswith(".z")


def _array_path(key: str) -> str:
    return key.rsplit("/", 1)[0] if "/" in key else key


def _renamed_name(name: str, renames: Mapping[str, str]) -> str:
    """Apply a rename to a dimension or coordinate name.

    Dimension attributes normally contain bare names, but may contain a full
    path.  Only exact matches and the short form of a full-path rename are
    changed, so a sibling such as ``group/x`` is untouched when only the
    top-level ``x`` moves.
    """
    for old, new in renames.items():
        if name == old:
            return new
        if "/" in old and name == old.rsplit("/", 1)[-1]:
            return new.rsplit("/", 1)[-1]
    return name


def _renamed_path(path: str, renames: Mapping[str, str]) -> str:
    """Apply a rename to an array/group path.

    Renames are path-exact: ``old`` only moves the top-level object named
    ``old`` and ``group/old`` only moves that nested object.  Sibling or
    nested variables that merely share the last component are untouched.
    """
    for old, new in renames.items():
        if path == old:
            return new
        if path.startswith(old + "/"):
            return new + path[len(old) :]
    return path


def _renamed_key(key: str, renames: Mapping[str, str]) -> str:
    if _is_meta(key) and "/" not in key:
        return key
    if "/" not in key:
        return _renamed_path(key, renames)
    path, suffix = key.rsplit("/", 1)
    return _renamed_path(path, renames) + "/" + suffix


def _map_attrs(attrs: dict, renames: Mapping[str, str], update_dimensions: bool) -> bool:
    """Rewrite coordinate/dimension names inside one attributes object."""
    changed = False
    if update_dimensions:
        dims = attrs.get("_ARRAY_DIMENSIONS")
        if isinstance(dims, list):
            mapped = [_renamed_name(d, renames) if isinstance(d, str) else d for d in dims]
            if mapped != dims:
                attrs["_ARRAY_DIMENSIONS"] = mapped
                changed = True
        coordinates = attrs.get("coordinates")
        if isinstance(coordinates, str):
            tokens = coordinates.split()
            mapped = [_renamed_name(t, renames) for t in tokens]
            if mapped != tokens:
                attrs["coordinates"] = " ".join(mapped)
                changed = True
        elif isinstance(coordinates, list):
            mapped = [
                _renamed_name(t, renames) if isinstance(t, str) else t
                for t in coordinates
            ]
            if mapped != coordinates:
                attrs["coordinates"] = mapped
                changed = True
    return changed


def _map_array_meta(meta: dict, renames: Mapping[str, str]) -> bool:
    """Rewrite references to a variable name inside ``.zarray`` metadata."""
    changed = False
    filters = meta.get("filters")
    if isinstance(filters, list):
        for item in filters:
            if not isinstance(item, dict):
                continue
            var = item.get("var")
            if isinstance(var, str) and var in renames:
                item["var"] = renames[var]
                changed = True
    return changed


def _allowed(approved: Any, old: str) -> bool:
    """Check a migration manifest, accepting an iterable or a mapping.

    A plain mapping of ``{"old": "new"}`` or a manifest that records the
    approved variable names under ``variables`` are both accepted, as is an
    iterable of old names.
    """
    if isinstance(approved, Mapping):
        if "variables" in approved:
            return old in approved["variables"] or old in approved
        return old in approved
    return old in set(approved)


def _validate_renames(
    renames: Mapping[str, str], approved: Any = None
) -> dict[str, str]:
    if not isinstance(renames, Mapping):
        raise TypeError("renames must be a mapping of old names to new names")
    out: dict[str, str] = {}
    for old, new in renames.items():
        if not isinstance(old, str) or not isinstance(new, str):
            raise TypeError("rename keys and values must be strings")
        old, new = old.strip("/"), new.strip("/")
        if not old or not new:
            raise ValueError("rename keys and values must be non-empty")
        if old == new:
            raise ValueError(f"cannot rename {old!r} to itself")
        if approved is not None and not _allowed(approved, old):
            raise PermissionDenied(
                f"variable {old!r} is not part of the approved migration manifest"
            )
        out[old] = new
    destinations = set()
    for old, new in out.items():
        if new in destinations:
            raise ValueError(f"multiple variables rename to {new!r}")
        destinations.add(new)
        for existing in (new, new.rsplit("/", 1)[-1]):
            if existing in out and out.get(existing) != new:
                raise ValueError(
                    f"rename destination {new!r} collides with another renamed variable"
                )
        if old.startswith(new + "/"):
            raise ValueError(f"cannot move {old!r} inside its own destination")
    return out


def _container(refs: Any) -> tuple[Mapping, bool]:
    if hasattr(refs, "references"):
        refs = refs.references
    if not isinstance(refs, Mapping):
        raise TypeError("a reference set must be a mapping")
    if "refs" in refs and isinstance(refs["refs"], Mapping):
        return refs, True
    return refs, False


def _variable_names(refs: Mapping) -> list[str]:
    """Return the array/group paths present in a reference set."""
    names = set()
    for key in refs:
        if _is_meta(key):
            continue
        names.add(_array_path(key))
    return sorted(names)


def _prefix_present(refs: Mapping, path: str) -> bool:
    for key in refs:
        if key == path or key.startswith(path + "/"):
            return True
    return False


def _build_zmetadata(
    refs: Mapping, renames: Mapping[str, str] | None = None
) -> str | None:
    """Build consolidated metadata from inline metadata only.

    Nothing is fetched here.  When per-key array metadata is present it is
    authoritative and stale consolidated entries are dropped.  When a
    reference set keeps metadata only in ``.zmetadata`` (as parquet stores do)
    that document is shifted through the rename instead.  Any metadata object
    that would need a read returns ``None``.
    """
    renames = renames or {}
    per_key = {
        key
        for key in refs
        if _is_meta(key) and key != ".zmetadata"
    }
    array_keys = {
        key for key in per_key if not _array_path(key).startswith(".")
    }

    shifted: dict[str, Any] = {}
    existing = _load_json(refs.get(".zmetadata", ""))
    if existing is not None and isinstance(existing.get("metadata"), dict):
        for key, value in existing["metadata"].items():
            obj = _load_json(value)
            if obj is None:
                continue
            mapped = _renamed_key(key, renames)
            if mapped.endswith("/.zarray"):
                _map_array_meta(obj, renames)
            elif mapped.endswith("/.zattrs"):
                _map_attrs(obj, renames, True)
            shifted[mapped] = obj

    metadata: dict[str, Any] = {}
    if array_keys:
        # Per-key metadata is authoritative; anything only in .zmetadata is a
        # stale ghost and is intentionally omitted.
        for key in per_key:
            obj = _load_json(refs[key])
            if obj is not None:
                metadata[key] = obj
                continue
            candidate = _renamed_key(key, renames)
            if candidate in shifted:
                metadata[candidate] = shifted[candidate]
            else:
                return None
    else:
        metadata.update(shifted)
        for key in per_key:
            obj = _load_json(refs[key])
            if obj is None:
                return None
            metadata[_renamed_key(key, renames)] = obj

    if ".zgroup" not in metadata:
        return None
    return ujson.dumps(
        {"metadata": metadata, "zarr_consolidated_format": 1}
    )


def rename_variables(
    refs: Any,
    renames: Mapping[str, str],
    *,
    approved: Any = None,
    inplace: bool = False,
    update_dimensions: bool = True,
    ensure_consolidated: bool = True,
    missing: str = "raise",
    stats: dict | None = None,
) -> Any:
    """Rename variables in a reference set without reading chunk bodies.

    Parameters
    ----------
    refs: Mapping
        A reference set, either a version 1 mapping (with a ``refs`` key) or
        a plain version 0 key/value mapping.  A ``ReferenceFileSystem`` is
        accepted as well.
    renames: Mapping[str, str]
        Old and new variable (or group) paths.  Renaming a dimension
        coordinate also rewrites ``_ARRAY_DIMENSIONS`` and root
        ``coordinates`` attributes so both Zarr metadata views agree.
    approved: iterable | None
        Migration manifest.  A rename whose source is not listed raises
        :class:`PermissionDenied` before anything is modified.
    inplace: bool
        If False (default), return a fresh reference set.  The untouched
        entries in the new set are the same objects as the input, so this is
        a shallow copy rather than a rebuild.
    update_dimensions: bool
        Set to False to move only the variable's own keys.
    ensure_consolidated: bool
        If the input has no ``.zmetadata`` and all metadata is inline, create
        one so consolidated and non-consolidated readers agree.
    missing: {"raise", "ignore"}
        What to do when the source prefix is absent.  ``ignore`` is used by
        idempotent publication: if the destination already exists the call is
        a no-op.
    stats: dict | None
        Optional mapping populated with operation accounting.

    Returns
    -------
    The renamed reference set in the same shape as the input.
    """
    mapping = _validate_renames(renames, approved)
    container, wrapped = _container(refs)
    source = container["refs"] if wrapped else container
    if not isinstance(source, MutableMapping):
        source = dict(source)

    # Work out which renames are already applied.  This makes a repeated
    # publication of the same migration a true no-op.
    active: dict[str, str] = {}
    for old, new in mapping.items():
        old_present = _prefix_present(source, old)
        new_present = _prefix_present(source, new)
        if not old_present:
            if new_present:
                continue  # already applied
            if missing == "ignore":
                continue
            raise KeyError(f"variable {old!r} not found in reference set")
        if new_present:
            raise DeliveryError(
                f"destination {new!r} already exists; refusing to overwrite it"
            )
        active[old] = new

    if not active and ensure_consolidated:
        # Nothing to move: leave an input without metadata as it is rather
        # than inventing a consolidated document.
        ensure_consolidated = False

    current = source
    work = current if inplace else None

    # Move only keys belonging to the selected paths.  Values (including list
    # references and inlined data) are intentionally reused, not copied.
    moved: dict[str, str] = {}
    if active and not inplace:
        work = {}
        for key, value in current.items():
            new_key = _renamed_key(key, active)
            if new_key in work:
                raise DeliveryError(f"reference key collision: {new_key!r}")
            work[new_key] = value
            if new_key != key:
                moved[key] = new_key
    elif not active and not inplace:
        work = dict(current)
    elif active:
        planned = {}
        for key in current:
            new_key = _renamed_key(key, active)
            if new_key != key:
                if new_key in current:
                    raise DeliveryError(f"reference key collision: {new_key!r}")
                planned[key] = new_key
        # Metadata must exist under its new path before chunk rows are moved:
        # lazy/parquet mappers derive a chunk's record from ``.zarray``.
        ordered = sorted(
            planned.items(),
            key=lambda kv: (not _is_meta(kv[1]), kv[1]),
        )
        for key, new_key in ordered:
            work[new_key] = work.pop(key)
        moved = planned

    # Root attributes may name the renamed variable in ``coordinates``.
    for key in (".zattrs", ".zgroup"):
        if key not in work:
            continue
        original = work[key]
        obj = _load_json(original)
        if obj is None:
            continue
        if key == ".zattrs" and _map_attrs(obj, active, update_dimensions):
            work[key] = _dump_like(original, obj)

    zarray_changed: set[str] = set()
    changed_paths: set[str] = set()

    # Update inline per-key metadata first.  Consolidated metadata is rebuilt
    # from these objects, never merely shifted, so a stale ``.zmetadata`` is
    # repaired instead of being copied forward.
    for key, value in list(work.items()):
        if key == ".zmetadata" or not _is_meta(key):
            continue
        suffix = key.rsplit("/", 1)[-1]
        if suffix not in (".zattrs", ".zarray"):
            continue
        obj = _load_json(value)
        if obj is None:
            continue
        path = _array_path(key)
        if path.startswith("."):
            continue
        if suffix == ".zattrs":
            if _map_attrs(obj, active, update_dimensions):
                work[key] = _dump_like(value, obj)
                changed_paths.add(path)
        elif suffix == ".zarray":
            if _map_array_meta(obj, active):
                work[key] = _dump_like(value, obj)
                zarray_changed.add(path)

    if ".zmetadata" in work or ensure_consolidated:
        built = _build_zmetadata(work, active)
        if built is not None:
            work[".zmetadata"] = built
            # If array metadata lived only in the consolidated document, put
            # the renamed copies back under their own keys as well; the
            # non-consolidated reader must see the same arrays.
            consolidated = _load_json(built) or {}
            for key, value in consolidated.get("metadata", {}).items():
                path = _array_path(key)
                if not path or path.startswith("."):
                    continue
                if key.endswith("/.zarray") and f"{path}/.zarray" not in work:
                    work[f"{path}/.zarray"] = ujson.dumps(value)
                elif key.endswith("/.zattrs") and f"{path}/.zattrs" not in work:
                    work[f"{path}/.zattrs"] = ujson.dumps(value)
        elif ".zmetadata" in source:
            raise DeliveryError(
                "cannot rebuild consolidated metadata: at least one metadata "
                "object is an external reference and would require a read"
            )

    if stats is not None:
        stats.update(
            {
                "renamed": dict(active),
                "already_applied": {
                    old: new for old, new in mapping.items() if old not in active
                },
                "renamed_keys": len(moved),
                "attributes_updated": sorted(changed_paths),
                "zarray_updated": sorted(zarray_changed),
                "bytes_read": 0,
            }
        )

    if wrapped:
        out = dict(container)
        out["refs"] = work
        return out
    if inplace and hasattr(work, "flush"):
        # Lazy/parquet mappers buffer rows until flushed; the caller asked for
        # an in-place migration, so persist the rename now.
        work.flush()
    return work


def rename_variable(refs: Any, old: str, new: str, **kwargs) -> Any:
    """Convenience wrapper for :func:`rename_variables` with one rename."""
    return rename_variables(refs, {old: new}, **kwargs)


def _atomic_write_json(url: str, payload: bytes, storage_options: dict | None) -> str:
    fs, path = fsspec.core.url_to_fs(url, **(storage_options or {}))
    parent = path.rsplit("/", 1)[0] if "/" in path else ""
    tmp = f"{path}.tmp-{uuid.uuid4().hex}"
    try:
        if parent:
            fs.mkdirs(parent, exist_ok=True)
        with fs.open(tmp, "wb") as f:
            f.write(payload)
        fs.mv(tmp, path)
    except Exception:
        try:
            if fs.exists(tmp):
                fs.rm(tmp, recursive=True)
        except Exception:
            pass
        raise
    return _sha256(payload)


def _write_mapping(f, mapping: Mapping, digest=None) -> None:
    """Stream a JSON object one entry at a time.

    Serialising a large reference set in one ``ujson.dumps`` call needs a
    second full copy as bytes.  Writing incrementally keeps peak memory close
    to the size of the parsed references alone.  When ``digest`` is given, the
    exact bytes written are hashed as they are produced.
    """
    chunk = bytearray(b"{")
    first = True
    for key, value in mapping.items():
        if not first:
            chunk.extend(b",")
        first = False
        chunk.extend(ujson.dumps(key).encode())
        chunk.extend(b":")
        chunk.extend(ujson.dumps(value).encode())
        if len(chunk) > 1 << 20:
            f.write(chunk)
            if digest is not None:
                digest.update(chunk)
            chunk = bytearray()
    chunk.extend(b"}")
    f.write(chunk)
    if digest is not None:
        digest.update(chunk)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write_refs(
    url: str, refs: Mapping, storage_options: dict | None
) -> str:
    """Atomically write a version-1 reference set, returning its digest."""
    fs, path = fsspec.core.url_to_fs(url, **(storage_options or {}))
    parent = path.rsplit("/", 1)[0] if "/" in path else ""
    tmp = f"{path}.tmp-{uuid.uuid4().hex}"
    digest = hashlib.sha256()
    try:
        if parent:
            fs.mkdirs(parent, exist_ok=True)
        if "refs" in refs and isinstance(refs["refs"], Mapping):
            top = {k: v for k, v in refs.items() if k != "refs"}
            head = ujson.dumps(top)[:-1] + ',"refs":'
            payload = refs["refs"]
        else:
            head = ""
            payload = refs
        with fs.open(tmp, "wb") as f:
            f.write(head.encode())
            digest.update(head.encode())
            _write_mapping(f, payload, digest=digest)
            if head:
                f.write(b"}")
                digest.update(b"}")
        fs.mv(tmp, path)
    except Exception:
        try:
            if fs.exists(tmp):
                fs.rm(tmp, recursive=True)
        except Exception:
            pass
        raise
    return digest.hexdigest()


def _journal_url(url: str, storage_options: dict | None) -> str:
    fs, path = fsspec.core.url_to_fs(url, **(storage_options or {}))
    return fs.unstrip_protocol(path) + ".delivery.json"


def _read_journal(url: str, storage_options: dict | None) -> dict | None:
    journal = _journal_url(url, storage_options)
    try:
        fs, path = fsspec.core.url_to_fs(journal, **(storage_options or {}))
        if not fs.exists(path):
            return None
        with fs.open(path, "rb") as f:
            return ujson.loads(f.read())
    except (OSError, ValueError):
        return None


def _write_journal(url: str, value: dict, storage_options: dict | None) -> None:
    _atomic_write_json(
        _journal_url(url, storage_options), ujson.dumps(value).encode(), storage_options
    )


def publish_renamed_references(
    url_in: str,
    renames: Mapping[str, str],
    url_out: str | None = None,
    *,
    approved: Any = None,
    transaction_id: str | None = None,
    storage_options_in: dict | None = None,
    storage_options_out: dict | None = None,
    update_dimensions: bool = True,
    ensure_consolidated: bool = True,
    **rename_kwargs,
) -> dict:
    """Rename variables and publish the result atomically.

    Publication writes a temporary object in the destination directory and
    moves it into place only after the whole new reference JSON has been
    produced.  If anything fails before that move, the previous destination
    is untouched and remains openable.

    When ``transaction_id`` is supplied, a small ``.delivery.json`` journal
    records the applied rename.  Re-sending the same transaction is a no-op
    and cannot alter the references or versions of any other variable.

    Returns
    -------
    dict
        Publication accounting: renamed variables, moved reference count,
        bytes read (always zero), destination and a SHA-256 of the published
        bytes, plus the transaction status.
    """
    out_url = url_out or url_in
    out_options = storage_options_out if storage_options_out is not None else storage_options_in

    if transaction_id is not None:
        journal = _read_journal(out_url, out_options)
        if journal and journal.get("transaction_id") == transaction_id:
            if journal.get("renames") != dict(renames):
                raise DeliveryConflict(
                    f"transaction {transaction_id!r} was already used with "
                    "different renames"
                )
            if journal.get("digest") is None:
                # An intent without a digest means the move never completed;
                # fall through and retry it rather than reporting success.
                pass
            else:
                return {
                    "transaction_id": transaction_id,
                    "published": False,
                    "already_applied": True,
                    "renamed": {},
                    "renamed_keys": 0,
                    "bytes_read": 0,
                    "destination": out_url,
                    "digest": journal.get("digest"),
                }

    with fsspec.open(url_in, "rb", **(storage_options_in or {})) as f:
        before = ujson.loads(f.read())

    stats: dict = {}
    after = rename_variables(
        before,
        renames,
        approved=approved,
        inplace=True,
        update_dimensions=update_dimensions,
        ensure_consolidated=ensure_consolidated,
        stats=stats,
        **rename_kwargs,
    )

    if stats.get("renamed_keys", 0) == 0 and not stats.get("attributes_updated"):
        return {
            "transaction_id": transaction_id,
            "published": False,
            "already_applied": True,
            "renamed": {},
            "renamed_keys": 0,
            "bytes_read": 0,
            "destination": out_url,
            "digest": _sha256(ujson.dumps(before).encode()),
        }

    if transaction_id is not None:
        # Record intent before the move.  If the move fails, the journal still
        # denotes the uncommitted transaction and a resend finds no digest to
        # report; more importantly it cannot clobber an already signed group.
        _write_journal(
            out_url,
            {
                "transaction_id": transaction_id,
                "renames": dict(renames),
                "digest": None,
                "published_at": datetime.now(timezone.utc).isoformat(),
            },
            out_options,
        )
    digest = _atomic_write_refs(out_url, after, out_options)
    if transaction_id is not None:
        _write_journal(
            out_url,
            {
                "transaction_id": transaction_id,
                "renames": dict(renames),
                "digest": digest,
                "published_at": datetime.now(timezone.utc).isoformat(),
            },
            out_options,
        )
    return {
        "transaction_id": transaction_id,
        "published": True,
        "already_applied": False,
        "renamed": stats.get("renamed", {}),
        "renamed_keys": stats.get("renamed_keys", 0),
        "attributes_updated": stats.get("attributes_updated", []),
        "bytes_read": 0,
        "variables": _variable_names(after["refs"] if "refs" in after else after),
        "destination": out_url,
        "digest": digest,
    }


def verify_both_modes(
    refs: Any,
    *,
    storage_options: dict | None = None,
    remote_protocol: str | None = None,
    remote_options: dict | None = None,
) -> dict:
    """Open a reference set in both native Zarr v2 modes and compare them.

    Only metadata is touched while opening a group.  No chunk body is read
    until array data is explicitly requested.
    """
    import zarr
    from zarr.storage import FsspecStore

    container, _ = _container(refs)
    payload = container
    fs = fsspec.filesystem(
        "reference",
        fo=payload,
        remote_protocol=remote_protocol,
        remote_options=remote_options,
        asynchronous=True,
        **(storage_options or {}),
    )
    store = FsspecStore(fs, read_only=True)
    result = {}
    for use in (True, False):
        try:
            group = zarr.open_group(
                store, zarr_format=2, use_consolidated=use, mode="r"
            )
        except (KeyError, ValueError, FileNotFoundError):
            result[use] = {"names": None, "attrs": None, "arrays": None}
            continue
        result[use] = {
            "names": sorted(group.keys()),
            "attrs": dict(group.attrs),
            "arrays": {
                name: {
                    "shape": group[name].shape,
                    "dims": list(group[name].attrs.get("_ARRAY_DIMENSIONS", [])),
                }
                for name in group.keys()
            },
        }
    return {
        "consolidated": result[True],
        "no_consolidated": result[False],
        "equal": result[True] == result[False],
    }
