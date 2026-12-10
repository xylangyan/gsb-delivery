"""Versioned, per-warehouse ledger with an immutable read/write journal.

Every warehouse owns its own :class:`VersionedLedger`. Rows are plain
dictionaries. Each write appends a new immutable version to the row's
version chain; the current head is what filters read, while every past
version stays addressable so an old ticket can never overwrite a newer
original row.

The ledger also keeps an append-only journal of every read and write.
A batch receipt is reconstructed from these real read/write records,
not from in-memory bookkeeping.
"""

import copy
from collections import deque
from typing import Any, Deque, Dict, List, Optional

from pydantic import BaseModel


class VersionedRow(BaseModel):
    """One immutable snapshot of a row at a point in time."""

    scope: str
    row_id: Any
    version: int
    data: Dict[str, Any]
    origin: str = "initial"

    class Config:
        arbitrary_types_allowed = True


class JournalEntry(BaseModel):
    """A single real read or write against the ledger."""

    seq: int
    kind: str
    scope: str
    row_id: Any = None
    version: Optional[int] = None
    data: Optional[Dict[str, Any]] = None
    query: Optional[Dict[str, Any]] = None
    actor: Optional[str] = None

    class Config:
        arbitrary_types_allowed = True


class VersionedLedger:
    """A versioned row store for one warehouse scope.

    Parameters
    ----------
    scope : str
        Warehouse identifier. Two scopes never share row state even if
        their rows initially reference the same inspection content.
    """

    def __init__(self, scope: str):
        self.scope = scope
        # row_id -> list of VersionedRow, version starts at 1
        self._versions: Dict[Any, List[VersionedRow]] = {}
        self._heads: Dict[Any, int] = {}
        self._journal: Deque[JournalEntry] = deque()
        self._seq = 0

    def _log(self, kind, **fields):
        self._seq += 1
        entry = JournalEntry(seq=self._seq, kind=kind, scope=self.scope, **fields)
        self._journal.append(entry)
        return entry

    # ------------------------------------------------------------------ writes
    def insert(self, data: Dict[str, Any], row_id: Any = None,
               actor: Optional[str] = None, origin: str = "initial"):
        """Insert a brand new row at version 1."""
        if row_id in self._versions:
            raise KeyError(f"Row {row_id!r} already exists in {self.scope!r}.")
        snapshot = copy.deepcopy(dict(data))
        row = VersionedRow(
            scope=self.scope, row_id=row_id, version=1,
            data=snapshot, origin=origin,
        )
        self._versions[row_id] = [row]
        self._heads[row_id] = 1
        self._log("insert", row_id=row_id, version=1, data=snapshot, actor=actor)
        return row

    def write_version(self, row_id: Any, data: Dict[str, Any],
                      base_version: int, actor: Optional[str] = None,
                      origin: str = "write") -> VersionedRow:
        """Append a new version. Refuses to build on a superseded base."""
        if row_id not in self._versions:
            raise KeyError(f"Row {row_id!r} not found in {self.scope!r}.")
        head = self._heads[row_id]
        if base_version != head:
            raise RuntimeError(
                f"Refusing stale write on {self.scope}:{row_id}: "
                f"base v{base_version} is not head v{head}."
            )
        snapshot = copy.deepcopy(dict(data))
        new_version = head + 1
        row = VersionedRow(
            scope=self.scope, row_id=row_id, version=new_version,
            data=snapshot, origin=origin,
        )
        self._versions[row_id].append(row)
        self._heads[row_id] = new_version
        self._log(
            "write", row_id=row_id, version=new_version,
            data=snapshot, actor=actor,
        )
        return row

    def restore_version(self, row_id: Any, version: int,
                        actor: Optional[str] = None,
                        origin: str = "restore") -> VersionedRow:
        """Re-publish an old snapshot's values as a new head version.

        The old versions are never mutated; restoring appends a fresh
        version carrying the earlier values, so the gap where the row
        had other values remains visible in the version history.
        """
        if row_id not in self._versions:
            raise KeyError(f"Row {row_id!r} not found in {self.scope!r}.")
        chain = self._versions[row_id]
        if not 1 <= version <= self._heads[row_id]:
            raise ValueError(f"Unknown v{version} for {self.scope}:{row_id}.")
        source = next(row for row in chain if row.version == version)
        return self.write_version(
            row_id, source.data, self._heads[row_id],
            actor=actor, origin=origin,
        )

    # ------------------------------------------------------------------- reads
    def _match(self, data: Dict[str, Any], query: Dict[str, Any]) -> bool:
        from redbird.oper import Operation

        for key, expected in query.items():
            actual = data.get(key)
            if isinstance(expected, Operation):
                if not expected.evaluate(actual):
                    return False
            elif actual != expected:
                return False
        return True

    def read(self, query: Optional[Dict[str, Any]] = None,
             actor: Optional[str] = None) -> List[VersionedRow]:
        """Read current head rows matching the query and journal the read."""
        query = dict(query or {})
        matched = [
            copy.deepcopy(self._versions[row_id][head - 1])
            for row_id, head in self._heads.items()
            if self._match(self._versions[row_id][head - 1].data, query)
        ]
        self._log("read", query=query, actor=actor)
        return matched

    def get_version(self, row_id: Any, version: int) -> VersionedRow:
        chain = self._versions.get(row_id)
        if chain is None:
            raise KeyError(f"Row {row_id!r} not found in {self.scope!r}.")
        for row in chain:
            if row.version == version:
                return copy.deepcopy(row)
        raise ValueError(f"Unknown v{version} for {self.scope}:{row_id}.")

    # ------------------------------------------------------------- introspection
    @property
    def row_ids(self) -> List[Any]:
        return list(self._heads.keys())

    def head_version(self, row_id: Any) -> int:
        return self._heads[row_id]

    def head_data(self, row_id: Any) -> Dict[str, Any]:
        return copy.deepcopy(self._versions[row_id][self._heads[row_id] - 1].data)

    def history(self, row_id: Any) -> List[VersionedRow]:
        return copy.deepcopy(self._versions[row_id])

    def journal(self) -> List[JournalEntry]:
        """All read/write records, in append order."""
        return list(self._journal)

    def snapshot(self) -> Dict[Any, Dict[str, Any]]:
        """Deep copy of current head data, keyed by row id."""
        return {row_id: self.head_data(row_id) for row_id in self._heads}
