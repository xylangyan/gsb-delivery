"""Path resolution that keeps dotted strings and explicit segment lists distinct.

The warehouse reads inventory details through :mod:`pydash`.  A plain string
path such as ``"a.b"`` is a traversal route (``obj["a"]["b"]``), while a
single-segment list path such as ``["a.b"]`` names one literal key
(``obj["a.b"]``).  The legacy sign register collapsed both queries into one
source by normalising them to the same text; this module never does that: the
source identity always includes the path style.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, List, Optional, Sequence, Tuple, Union

try:  # pragma: no cover - exercised when pydash is installed
    import pydash as _pydash
except Exception:  # pragma: no cover - standalone fallback for minimal interpreters
    _pydash = None


DOTTED = "dotted"
LIST = "list"
LITERAL = "literal"
SEGMENTS = "segments"

DOT_STYLE = DOTTED
STRING_STYLE = DOTTED
KEY_STYLE = LIST
SEGMENT_STYLE = LIST
LITERAL_STYLE = LITERAL

PathInput = Union[str, Sequence[Any], "PathRef"]

MISSING = object()


def _pydash_available() -> bool:
    return _pydash is not None and hasattr(_pydash, "get")


@dataclass(frozen=True)
class PathRef:
    """An immutable, style-aware path descriptor.

    Attributes:
        segments: Explicit key/index segments used for traversal.
        style: ``"dotted"`` for a string route or ``"list"`` for an explicit
            sequence of segments.
        raw: The original path value supplied by the caller.
    """

    segments: Tuple[Any, ...]
    style: str
    raw: Any = None

    def __post_init__(self) -> None:
        if self.raw is None:
            object.__setattr__(self, "raw", _raw_representable(self.segments, self.style))

    @property
    def kind(self) -> str:
        """Alias for :attr:`style`."""
        return self.style

    @property
    def is_dotted(self) -> bool:
        return self.style == DOTTED

    @property
    def is_list(self) -> bool:
        return self.style in (LIST, LITERAL, SEGMENTS)

    @property
    def is_literal_key(self) -> bool:
        """True when the path is one explicit segment (e.g. ``["a.b"]``)."""
        return self.is_list and len(self.segments) == 1 and isinstance(self.segments[0], str)

    @property
    def text(self) -> str:
        """Canonical dot-joined text.

        This is only a display/normalisation aid.  Source identity must use
        :attr:`source_key`, which also records the style.
        """
        return ".".join(str(segment) for segment in self.segments)

    @property
    def source_key(self) -> Tuple[str, Tuple[Any, ...]]:
        """Stable identity of the query source: ``(style, segments)``."""
        return (self.style, tuple(self.segments))

    def to_list(self) -> List[Any]:
        return list(self.segments)

    def __str__(self) -> str:
        if self.style == DOTTED:
            return self.text
        return repr(list(self.segments))

    def __repr__(self) -> str:
        return f"PathRef(segments={list(self.segments)!r}, style={self.style!r})"


def _raw_representable(segments: Tuple[Any, ...], style: str) -> Any:
    if style == DOTTED:
        return ".".join(str(segment) for segment in segments)
    return list(segments)


def parse_path(path: PathInput) -> PathRef:
    """Normalise a path without losing its key style.

    A :class:`PathRef` is returned unchanged.  Strings are parsed as dotted
    traversal routes; lists/tuples (and any non-string sequence) are treated
    as explicit literal segments.
    """
    if isinstance(path, PathRef):
        return path

    if isinstance(path, str):
        segments = _parse_dotted_segments(path)
        return PathRef(segments=tuple(segments), style=DOTTED, raw=path)

    if isinstance(path, (list, tuple)):
        return PathRef(segments=tuple(path), style=LIST, raw=list(path))

    if isinstance(path, Sequence):  # pragma: no cover - other sequences
        return PathRef(segments=tuple(path), style=LIST, raw=list(path))

    # Scalar path (e.g. an integer index or a single key).
    return PathRef(segments=(path,), style=LIST, raw=path)


def _parse_dotted_segments(path: str) -> List[Any]:
    """Parse a dotted string using pydash when available, else plain split."""
    if _pydash_available() and hasattr(_pydash, "to_path"):
        try:
            parsed = _pydash.to_path(path)
            return list(parsed)
        except Exception:
            pass
    return path.split(".")


def source_identity(path: PathInput) -> Tuple[str, Tuple[Any, ...]]:
    """Return the ``(style, segments)`` source identity for ``path``."""
    return parse_path(path).source_key


def _base_get(node: Any, key: Any, default: Any = MISSING) -> Any:
    """Mirror pydash's per-segment lookup semantics for overlay traversal."""
    if isinstance(node, dict):
        value = node.get(key, MISSING)
        if value is MISSING and not isinstance(key, int):
            try:
                value = node.get(int(key), MISSING)
            except (TypeError, ValueError):
                pass
        if value is not MISSING:
            return value
        return default

    if isinstance(node, (list, tuple)):
        try:
            return node[key]
        except (TypeError, IndexError, KeyError):
            try:
                return node[int(key)]
            except (TypeError, IndexError, ValueError):
                return default

    if hasattr(node, "__getitem__"):
        try:
            return node[key]
        except Exception:
            pass

    try:
        return getattr(node, key)
    except Exception:
        return default


def resolve(document: Any, path: PathInput, default: Any = MISSING) -> Any:
    """Resolve ``path`` against ``document`` with pydash-compatible semantics.

    String paths traverse nested keys; list paths name explicit keys.  When
    pydash is importable the actual read is delegated to ``pydash.get`` (with a
    private sentinel so a missing route is distinguishable from a stored
    ``None``); otherwise a built-in mirror of pydash's per-segment lookup is
    used.
    """
    ref = parse_path(path)

    if _pydash_available():
        pydash_path: Any = ref.raw if isinstance(ref.raw, (str, list)) else ref.to_list()
        lookup_sentinel = object()
        try:
            result = _pydash.get(document, pydash_path, lookup_sentinel)
        except KeyError:
            result = lookup_sentinel
        except (IndexError, TypeError, ValueError):
            if default is MISSING:
                raise
            return default
        if result is lookup_sentinel:
            if default is MISSING:
                raise KeyError(f"path {ref!r} not found")
            return default
        return result

    node = document
    for segment in ref.segments:
        node = _base_get(node, segment, MISSING)
        if node is MISSING:
            if default is MISSING:
                raise KeyError(f"path {ref!r} not found")
            return default
    return node


def read(document: Any, path: PathInput, default: Any = MISSING) -> Any:
    """Read inventory detail at ``path`` (alias of :func:`resolve`)."""
    return resolve(document, path, default)


def get(document: Any, path: PathInput, default: Any = None) -> Any:
    """Pydash-style ``get``: read ``path`` from ``document`` with a default."""
    return resolve(document, path, default)


def path_exists(document: Any, path: PathInput) -> bool:
    """Return whether ``path`` resolves to an existing node."""
    try:
        resolve(document, path)
        return True
    except (KeyError, IndexError, TypeError, ValueError):
        return False


def describe_query(path: PathInput) -> dict:
    """Return a plain dictionary description of a query's path identity."""
    ref = parse_path(path)
    return {
        "style": ref.style,
        "kind": ref.kind,
        "segments": list(ref.segments),
        "text": ref.text,
        "source_key": [ref.style, list(ref.segments)],
        "literal_single_key": ref.is_literal_key,
    }
