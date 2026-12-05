"""Utility functions for Pyzotero.

This module contains helper functions used throughout the library.
"""

from __future__ import annotations

import os
import tempfile
import uuid
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, TypeVar
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

if TYPE_CHECKING:
    import httpx2

# Avoid hanging the application if there's no server response
DEFAULT_TIMEOUT = 30

ONE_HOUR = 3600
DEFAULT_NUM_ITEMS = 50
DEFAULT_ITEM_LIMIT = 100

# How many times a request is attempted when the server rate-limits us (429)
# before TooManyRetriesError is raised
MAX_RETRY_ATTEMPTS = 3

T = TypeVar("T")


def build_url(base_url: str, path: str, args_dict: dict | None = None) -> str:
    """Build a valid URL from base, path, and optional query parameters.

    This avoids string concatenation errors and leading/trailing slash issues.
    """
    base_url = base_url.removesuffix("/")
    parsed = urlparse(base_url)
    new_path = str(PurePosixPath(parsed.path) / path.removeprefix("/"))
    if args_dict:
        return urlunparse(parsed._replace(path=new_path, query=urlencode(args_dict)))
    return urlunparse(parsed._replace(path=new_path))


def merge_params(url: str, params: dict) -> tuple[str, dict]:
    """Strip query parameters from URL and merge with provided params.

    Returns a tuple of (base_url, merged_params).
    """
    parsed = urlparse(url)
    # Extract query parameters from URL
    incoming = parse_qs(parsed.query)
    incoming = {k: v[0] for k, v in incoming.items()}

    # Create new params dict by merging
    merged = {**incoming, **params}

    # Get base URL by zeroing out the query component
    base_url = urlunparse(parsed._replace(query=""))

    return base_url, merged


def token() -> str:
    """Return a unique 32-char write-token."""
    return str(uuid.uuid4().hex)


def chunks(iterable: list[T], n: int) -> Iterator[list[T]]:
    """Yield successive n-sized chunks from an iterable."""
    for i in range(0, len(iterable), n):
        yield iterable[i : i + n]


def get_backoff_duration(headers: httpx2.Headers | dict[str, str]) -> str | None:
    """Extract backoff duration from response headers.

    The Zotero API may return backoff instructions via either the
    'Backoff' or 'Retry-After' header.
    """
    return headers.get("backoff") or headers.get("retry-after")


def atomic_write_bytes(path: str | os.PathLike[str], payload: bytes) -> Path:
    """Write ``payload`` to ``path`` via a same-directory temp file and rename.

    The destination only appears at its final name once the whole payload has
    been flushed and the rename has succeeded. A failed or interrupted write
    leaves no partial file at ``path`` and removes its temp file.
    """
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent
    )
    temporary = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    except BaseException:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        raise
    return destination


def atomic_write_text(
    path: str | os.PathLike[str], payload: str, encoding: str = "utf-8"
) -> Path:
    """Text counterpart of :func:`atomic_write_bytes`."""
    return atomic_write_bytes(path, payload.encode(encoding))


__all__ = [
    "DEFAULT_ITEM_LIMIT",
    "DEFAULT_NUM_ITEMS",
    "DEFAULT_TIMEOUT",
    "MAX_RETRY_ATTEMPTS",
    "ONE_HOUR",
    "atomic_write_bytes",
    "atomic_write_text",
    "build_url",
    "chunks",
    "get_backoff_duration",
    "merge_params",
    "token",
]
