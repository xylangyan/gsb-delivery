"""Convenient entry point for the optional local query index.

The implementation lives in :mod:`pysondb.query_index`; this module provides
the shorter ``pysondb.index`` import path and a small factory.
"""

from typing import Any, Optional, Sequence, Union

from .query_index import (
    INDEX_FORMAT,
    INDEX_FORMAT_VERSION,
    TICKET_FORMAT,
    TICKET_FORMAT_VERSION,
    QueryIndex,
    QueryIndexError,
    TicketError,
    canonical_key,
    default_index_path,
    read_ticket,
)

Index = QueryIndex


def create_index(
    db: Union[Any, str],
    index_path: Optional[str] = None,
    fields: Optional[Sequence[str]] = None,
) -> QueryIndex:
    """Create (and synchronize) a :class:`QueryIndex` for ``db``.

    ``db`` may be a :class:`pysondb.db.JsonDatabase` instance or a path to a
    JSON database file.
    """
    index = QueryIndex(db, index_path=index_path, fields=fields)
    index.ensure_fresh()
    return index


__all__ = [
    "Index",
    "QueryIndex",
    "QueryIndexError",
    "TicketError",
    "canonical_key",
    "create_index",
    "default_index_path",
    "read_ticket",
    "INDEX_FORMAT",
    "INDEX_FORMAT_VERSION",
    "TICKET_FORMAT",
    "TICKET_FORMAT_VERSION",
]
