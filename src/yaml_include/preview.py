"""
Lazy preview of an include manifest over a frozen, partially-arrived file set.

This module implements a *preview* facility on top of a YAML manifest that was
loaded with :attr:`.Constructor.autoload` set to :data:`False` (so every
``!inc`` tag is kept as a :class:`.Data` object instead of being opened).

The caller supplies:

* the directory of the master manifest (used as the base directory of its
  relative include statements),
* a *frozen directory table* mapping each known path to an immutable version,
* file *bodies*, which arrive incrementally, addressed by ``(path, version)``.

Only the bodies required to locate the requested output paths are opened and
parsed; every successfully parsed body is cached, so it is never opened twice.
The original manifest object is never modified and can still be expanded the
usual way with :func:`.load` or :func:`.lazy_load`.
"""

from __future__ import annotations

import io
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, Callable, Literal

import yaml

from .constructor import WILDCARDS_PATTERN, Constructor
from .data import Data

if TYPE_CHECKING:  # pragma: no cover
    from yaml.cyaml import _CLoader
    from yaml.loader import _Loader

__all__ = [
    "BodyParseError",
    "BodyPending",
    "BodyStore",
    "Preview",
    "PreviewError",
    "PreviewLookupError",
    "PreviewResult",
    "parse_path",
]


class PreviewError(Exception):
    """Base class of all errors raised by the preview facility."""


class BodyPending(PreviewError):
    """The body of an included file has not arrived at its pinned version yet.

    Attributes:
        path: Path of the file, as listed in the frozen directory table.
        version: The immutable version pinned by the frozen directory table.
    """

    def __init__(self, path: str, version: Any) -> None:
        self.path = path
        self.version = version
        super().__init__(f"waiting for body of {path!r} at pinned version {version!r}")


class BodyParseError(PreviewError):
    """The body of an included file could not be parsed.

    The original exception is available as :attr:`cause` (and as ``__cause__``).

    Attributes:
        path: Path of the file, as listed in the frozen directory table.
        version: The immutable version pinned by the frozen directory table.
        cause: The original exception raised by the parser.
    """

    def __init__(self, path: str, version: Any, cause: Exception) -> None:
        self.path = path
        self.version = version
        self.cause = cause
        super().__init__(f"failed to parse {path!r} (version {version!r}): {cause}")


class PreviewLookupError(PreviewError, LookupError):
    """A preview path cannot be resolved: missing mapping key, list index or field."""


_PATH_SEGMENT_PATTERN = re.compile(r"([^\.\[\]]*)((?:\[\d+\])*)")
_PATH_INDEX_PATTERN = re.compile(r"\[(\d+)\]")


def parse_path(path: str | Iterable[str | int]) -> tuple[str | int, ...]:
    """Parse a preview path into a tuple of segments.

    A preview path is composed of mapping keys separated by ``.`` and
    zero-based list indices in brackets, e.g. ``"north.backup[1].station"``.

    Args:
        path: The preview path string, or an iterable of ready-made segments.

    Returns:
        A tuple of segments, where list indices are :class:`int` and mapping
        keys are :class:`str`.
    """
    if not isinstance(path, str):
        return tuple(path)
    if not path:
        return ()
    segments: list[str | int] = []
    for part in path.split("."):
        match = _PATH_SEGMENT_PATTERN.fullmatch(part)
        if match is None:  # pragma: no cover - the pattern always matches
            raise ValueError(f"invalid preview path segment: {part!r}")
        name, brackets = match.groups()
        if not name and not brackets:
            raise ValueError(f"invalid preview path segment: {part!r}")
        if name:
            segments.append(name)
        segments.extend(int(i) for i in _PATH_INDEX_PATTERN.findall(brackets))
    return tuple(segments)


def format_path(segments: Iterable[str | int]) -> str:
    """Render parsed path segments back to the dotted preview path form."""
    parts: list[str] = []
    for seg in segments:
        if isinstance(seg, int):
            parts.append(f"[{seg}]")
        else:
            if parts:
                parts.append(".")
            parts.append(seg)
    return "".join(parts) or "<root>"


def _translate_glob(pattern: str) -> re.Pattern[str]:
    """Translate a shell-style wildcard pattern to a regular expression.

    ``*`` and ``?`` do not cross ``/``; ``**`` matches any number of
    characters including ``/``. Character classes (``[..]``) are supported;
    ``^`` negation is not.
    """
    parts: list[str] = []
    i, n = 0, len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if pattern[i : i + 2] == "**":
                parts.append(".*")
                i += 2
            else:
                parts.append("[^/]*")
                i += 1
        elif ch == "?":
            parts.append("[^/]")
            i += 1
        elif ch == "[":
            j = i + 1
            if j < n and pattern[j] == "!":
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                parts.append(re.escape(ch))
                i += 1
            else:
                stuff = pattern[i + 1 : j]
                if stuff.startswith("!"):
                    stuff = "^" + stuff[1:]
                parts.append("[" + stuff.replace("\\", "\\\\") + "]")
                i = j + 1
        else:
            parts.append(re.escape(ch))
            i += 1
    return re.compile("".join(parts) + r"\Z")


def _join_path(base_dir: str | None, urlpath: str) -> str:
    if not base_dir:
        return urlpath
    if PurePosixPath(urlpath).is_absolute():
        return urlpath
    return (PurePosixPath(base_dir) / urlpath).as_posix()


def _parent_dir(path: str) -> str:
    parent = PurePosixPath(path).parent.as_posix()
    return "" if parent == "." else parent


def _is_plain_sequence(obj: Any) -> bool:
    return isinstance(obj, Sequence) and not isinstance(obj, (str, bytes, bytearray, memoryview))


class BodyStore:
    """A frozen directory table plus the file bodies received so far.

    Args:
        table: Mapping of each known path to its immutable pinned version.

    Attributes:
        opened: Audit list of paths actually opened (in open order). A path
            appears only when its pinned body was present and handed out.
    """

    def __init__(self, table: Mapping[str, Any]) -> None:
        self._table = dict(table)
        self._bodies: dict[tuple[str, Any], Any] = {}
        self.opened: list[str] = []

    @property
    def table(self) -> Mapping[str, Any]:
        """A snapshot of the frozen directory table."""
        return dict(self._table)

    def feed(self, path: str, version: Any, body: Any) -> None:
        """Deliver the body of ``path`` at ``version``.

        Bodies are immutable per version: feeding the same ``(path, version)``
        pair again replaces the previous body.
        """
        self._bodies[(path, version)] = body

    def version_of(self, path: str) -> Any:
        """Return the version pinned for ``path`` in the frozen directory table."""
        try:
            return self._table[path]
        except KeyError:
            raise PreviewLookupError(f"{path!r} is not in the frozen directory table") from None

    def glob(self, pattern: str, *args: Any, **kwargs: Any) -> list[str]:
        """Return the table paths matching ``pattern``, sorted by path."""
        rx = _translate_glob(pattern)
        return sorted(p for p in self._table if rx.match(p))

    def open(self, path: str, *args: Any, **kwargs: Any) -> io.IOBase:
        """Open the body of ``path`` at its pinned version.

        Extra positional and keyword arguments are accepted for compatibility
        with :meth:`fsspec.spec.AbstractFileSystem.open` (include-statement
        read options are forwarded here unchanged).

        Raises:
            PreviewLookupError: If ``path`` is not in the frozen directory table.
            BodyPending: If the body of the pinned version has not arrived yet.
        """
        version = self.version_of(path)
        try:
            body = self._bodies[(path, version)]
        except KeyError:
            raise BodyPending(path, version) from None
        self.opened.append(path)
        if hasattr(body, "read"):
            return body
        if isinstance(body, str):
            return io.StringIO(body)
        if isinstance(body, (bytes, bytearray, memoryview)):
            return io.BytesIO(bytes(body))
        return io.StringIO(str(body))


@dataclass(frozen=True)
class PreviewResult:
    """The outcome of a :meth:`Preview.query` call.

    Attributes:
        status: ``"ok"``, ``"pending"`` or ``"error"``.
        value: The resolved value (only when ``status == "ok"``).
        waiting_for: ``(path, pinned_version)`` of the body being waited for
            (only when ``status == "pending"``).
        error: The error that occurred (only when ``status == "error"``).
    """

    status: Literal["ok", "pending", "error"]
    value: Any = None
    waiting_for: tuple[str, Any] | None = None
    error: Exception | None = None

    @property
    def is_ok(self) -> bool:
        return self.status == "ok"

    @property
    def is_pending(self) -> bool:
        return self.status == "pending"

    @property
    def is_error(self) -> bool:
        return self.status == "error"


class _LazySequence:
    """A wildcard include whose matched files are opened only on demand."""

    __slots__ = ("preview", "files", "data", "open_fn")

    def __init__(
        self,
        preview: Preview,
        files: list[str],
        data: Data,
        open_fn: Callable[[str], io.IOBase],
    ) -> None:
        self.preview = preview
        self.files = files
        self.data = data
        self.open_fn = open_fn

    def getitem(self, index: int) -> tuple[Any, str]:
        """Return ``(item, item_base_dir)`` for the zero-based ``index``."""
        if self.data.flatten:
            remaining = index
            for file in self.files:
                content = self.preview._parse_file(file, self.open_fn)
                if not _is_plain_sequence(content):
                    raise TypeError(f"{file!r}: `flatten=True` requires a sequence at the top level")
                if remaining < len(content):
                    return content[remaining], _parent_dir(file)
                remaining -= len(content)
            raise PreviewLookupError(f"index {index} is out of range of the flattened include")
        if index >= len(self.files):
            raise PreviewLookupError(f"index {index} is out of range of {len(self.files)} matched file(s)")
        file = self.files[index]
        return self.preview._parse_file(file, self.open_fn), _parent_dir(file)

    def materialize(self) -> list[Any]:
        """Open every matched file and return the fully expanded list."""
        if self.data.flatten:
            result: list[Any] = []
            for file in self.files:
                content = self.preview._parse_file(file, self.open_fn)
                if not _is_plain_sequence(content):
                    raise TypeError(f"{file!r}: `flatten=True` requires a sequence at the top level")
                result.extend(self.preview._materialize(item, _parent_dir(file)) for item in content)
            return result
        return [
            self.preview._materialize(self.preview._parse_file(file, self.open_fn), _parent_dir(file))
            for file in self.files
        ]


class Preview:
    """Lazy, path-addressable preview of an ``autoload=False`` include manifest.

    Args:
        manifest: The master manifest, already loaded with
            :attr:`.Constructor.autoload` set to :data:`False`. It is never
            modified by the preview.
        base_dir: Directory of the master manifest; relative ``!inc`` paths
            found in the manifest are resolved against it. Relative ``!inc``
            paths found in included files are resolved against the directory
            of the file that contains the tag.
        table: The frozen directory table (a mapping of path to immutable
            version), or a ready-made :class:`BodyStore`.
        loader_type: The PyYAML Loader type used to parse included bodies.
            The ``!inc`` constructor (with ``autoload=False``) should be
            registered on it, so nested includes stay lazy.
        custom_loader: Optional custom parser, with the same signature and
            semantics as :attr:`.Constructor.custom_loader`. It is called
            with the actually opened path and the opened file object.
        constructor: Optional :class:`.Constructor` to borrow
            ``custom_loader`` from (an explicit ``custom_loader`` wins).

    Include-statement read options (``sequence_params`` / ``mapping_params``)
    are forwarded to :meth:`BodyStore.open` unchanged, exactly as
    :meth:`.Constructor.load` forwards them to the file-system ``open``.
    """

    def __init__(
        self,
        manifest: Any,
        base_dir: str = "",
        table: Mapping[str, Any] | BodyStore | None = None,
        *,
        loader_type: type[_Loader | _CLoader] = yaml.Loader,
        custom_loader: Callable[[str, Any, type[_Loader | _CLoader]], Any] | None = None,
        constructor: Constructor | None = None,
    ) -> None:
        self._manifest = manifest
        self._base_dir = base_dir
        if isinstance(table, BodyStore):
            self._store = table
        else:
            self._store = BodyStore(table or {})
        self._loader_type = loader_type
        if custom_loader is None and constructor is not None:
            custom_loader = constructor.custom_loader
        self._custom_loader = custom_loader
        self._cache: dict[str, Any] = {}
        self._errors: dict[str, Exception] = {}
        self._overrides: dict[tuple[str | int, ...], Any] = {}
        self._field_overrides: dict[tuple[str | int, ...], Any] = {}

    @property
    def store(self) -> BodyStore:
        """The body store backing this preview."""
        return self._store

    def feed(self, path: str, version: Any, body: Any) -> None:
        """Deliver the body of ``path`` at ``version``; see :meth:`BodyStore.feed`."""
        self._store.feed(path, version, body)

    def set(self, path: str | Iterable[str | int], value: Any) -> None:
        """Replace the whole item at an output location.

        The original content of the location is not read: the replacement
        short-circuits resolution at exactly this output path. Other output
        paths are unaffected, even if YAML aliases make them point to the
        same declaration.
        """
        self._overrides[parse_path(path)] = value

    def set_field(self, path: str | Iterable[str | int], value: Any) -> None:
        """Replace a single field of an existing item at an output location.

        The replacement is validated lazily: when (and only when) the path is
        resolved, the underlying list item and field must exist. If a body
        needed for that confirmation has not arrived yet, resolution waits
        for it (see :class:`BodyPending`).
        """
        self._field_overrides[parse_path(path)] = value

    def get(self, path: str | Iterable[str | int]) -> Any:
        """Resolve a preview path and return its value.

        Raises:
            BodyPending: A required body has not arrived at its pinned version.
            PreviewLookupError: The path does not exist in the output.
            BodyParseError: A required body failed to parse.
        """
        segments = parse_path(path)
        return self._resolve(self._manifest, self._base_dir, segments, ())

    def query(self, path: str | Iterable[str | int]) -> PreviewResult:
        """Resolve a preview path, returning a :class:`PreviewResult` instead of raising."""
        try:
            value = self.get(path)
        except BodyPending as err:
            return PreviewResult("pending", waiting_for=(err.path, err.version))
        except Exception as err:
            return PreviewResult("error", error=err)
        return PreviewResult("ok", value=value)

    # ===== internal resolution machinery =====

    def _resolve(
        self,
        node: Any,
        base_dir: str | None,
        segments: tuple[str | int, ...],
        prefix: tuple[str | int, ...],
    ) -> Any:
        if not segments:
            if prefix in self._overrides:
                return self._materialize(self._overrides[prefix], None)
            if prefix in self._field_overrides:
                return self._materialize(self._field_overrides[prefix], None)
            return self._materialize(node, base_dir)
        seg, rest = segments[0], segments[1:]
        child_prefix = prefix + (seg,)
        if child_prefix in self._overrides:
            # Whole-item replacement: the original content is never read.
            return self._resolve(self._overrides[child_prefix], None, rest, child_prefix)
        if isinstance(node, Data):
            node, base_dir = self._expand(node, base_dir)
        child: Any
        child_dir: str | None
        if isinstance(node, _LazySequence):
            if not isinstance(seg, int):
                raise PreviewLookupError(
                    f"cannot look up key {seg!r} in the included file list at {format_path(prefix)}"
                )
            child, child_dir = node.getitem(seg)
        elif isinstance(seg, int):
            if not _is_plain_sequence(node):
                raise PreviewLookupError(
                    f"cannot index {type(node).__name__} at {format_path(prefix)}"
                )
            if seg >= len(node):
                raise PreviewLookupError(
                    f"index {seg} is out of range at {format_path(prefix)}"
                )
            child, child_dir = node[seg], base_dir
        else:
            if not isinstance(node, Mapping):
                raise PreviewLookupError(
                    f"cannot look up key {seg!r} in {type(node).__name__} at {format_path(prefix)}"
                )
            if seg not in node:
                raise PreviewLookupError(
                    f"field {seg!r} does not exist at {format_path(prefix)}"
                )
            child, child_dir = node[seg], base_dir
        if child_prefix in self._field_overrides:
            # Field replacement: reaching here confirms the item and field exist.
            return self._resolve(self._field_overrides[child_prefix], None, rest, child_prefix)
        return self._resolve(child, child_dir, rest, child_prefix)

    def _expand(self, data: Data, base_dir: str | None) -> tuple[Any, str]:
        """Expand one include statement, returning ``(node, node_base_dir)``."""
        urlpath = _join_path(base_dir, data.urlpath)
        if WILDCARDS_PATTERN.match(urlpath):
            glob_args, glob_kwargs, open_fn = self._wildcard_params(data)
            files = self._store.glob(urlpath, *glob_args, **glob_kwargs)
            return _LazySequence(self, files, data, open_fn), _parent_dir(urlpath)
        open_fn = self._single_open_fn(data)
        return self._parse_file(urlpath, open_fn), _parent_dir(urlpath)

    def _single_open_fn(self, data: Data) -> Callable[[str], io.IOBase]:
        return lambda path: self._store.open(path, *data.sequence_params, **data.mapping_params)

    def _wildcard_params(
        self, data: Data
    ) -> tuple[list[Any], dict[str, Any], Callable[[str], io.IOBase]]:
        glob_params: Mapping[str, Any] | Iterable[Any] | None = None
        open_params: Mapping[str, Any] | Iterable[Any] | None = None
        if data.sequence_params:
            if len(data.sequence_params) > 1:
                glob_params, open_params = data.sequence_params[:2]
            elif len(data.sequence_params) == 1:
                glob_params = data.sequence_params[0]
        elif data.mapping_params:
            glob_params = data.mapping_params.get("glob")
            open_params = data.mapping_params.get("open")

        glob_args: list[Any] = []
        glob_kwargs: dict[str, Any] = {}
        if glob_params is None:
            pass
        elif isinstance(glob_params, Mapping):
            glob_kwargs = {**glob_params}
            if "maxdepth" in glob_kwargs:
                # special for maxdepth, because PyYAML sometimes treat number as string for constructor's parameter
                glob_kwargs["maxdepth"] = int(glob_kwargs["maxdepth"])
        elif isinstance(glob_params, Iterable) and not isinstance(glob_params, (str, bytes)):
            glob_args = list(glob_params)
            if glob_args:
                # special for maxdepth, because PyYAML sometimes treat number as string for constructor's parameter
                glob_args[0] = int(glob_args[0])
        else:
            # special for maxdepth, because PyYAML sometimes treat number as string for constructor's parameter
            try:
                maxdepth = int(glob_params)  # type: ignore[arg-type]
            except ValueError:
                maxdepth = None
            glob_kwargs = {"maxdepth": maxdepth}

        if open_params is None:
            open_fn = lambda x: self._store.open(x)
        elif isinstance(open_params, Mapping):
            open_fn = lambda x: self._store.open(x, **open_params)
        elif isinstance(open_params, Iterable) and not isinstance(open_params, (str, bytes)):
            open_fn = lambda x: self._store.open(x, *open_params)
        elif isinstance(open_params, str):
            mode = str(open_params)
            open_fn = lambda x: self._store.open(x, mode=mode)
        else:  # pragma: no cover
            raise ValueError("invalid open parameter")
        return glob_args, glob_kwargs, open_fn

    def _parse_file(self, path: str, open_fn: Callable[[str], io.IOBase]) -> Any:
        """Open and parse a body, caching both successes and failures."""
        if path in self._cache:
            return self._cache[path]
        if path in self._errors:
            raise self._errors[path]
        try:
            with open_fn(path) as file:
                try:
                    content = self._parse(path, file)
                except Exception as err:
                    raise BodyParseError(path, self._store.version_of(path), err) from err
        except BodyPending:
            raise
        except Exception as err:
            self._errors[path] = err
            raise
        self._cache[path] = content
        return content

    def _parse(self, path: str, file: Any) -> Any:
        if self._custom_loader is not None:
            return self._custom_loader(path, file, self._loader_type)
        return yaml.load(file, self._loader_type)

    def _materialize(self, node: Any, base_dir: str | None) -> Any:
        """Fully expand a node (including nested includes) into plain data."""
        if isinstance(node, Data):
            expanded, new_dir = self._expand(node, base_dir)
            return self._materialize(expanded, new_dir)
        if isinstance(node, _LazySequence):
            return node.materialize()
        if isinstance(node, Mapping):
            return {key: self._materialize(value, base_dir) for key, value in node.items()}
        if _is_plain_sequence(node):
            return [self._materialize(value, base_dir) for value in node]
        return node
