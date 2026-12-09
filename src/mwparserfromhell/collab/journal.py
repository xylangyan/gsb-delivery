# Copyright (C) 2012-2025 Ben Kurtovic <ben.kurtovic@gmail.com>
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in
# all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

"""Durable append-only journal of committed requests.

Every committed request is written as one JSON line and fsynced before the
request is acknowledged. On restart the journal is replayed: the document is
rebuilt from its base text by reapplying each committed request in order, and
the recorded responses are restored so that a retried request can be verified
against the same request payload (idempotent replay).
"""

from __future__ import annotations

__all__ = ["JournalEntry", "RequestJournal"]

import json
import os
from dataclasses import dataclass
from typing import Any, TextIO


@dataclass
class JournalEntry:
    """A single committed request in the journal."""

    revision: int
    request_id: str
    request: dict
    response: dict

    def to_line(self) -> str:
        """Serialize the entry to a single JSON line."""
        return json.dumps(
            {
                "revision": self.revision,
                "request_id": self.request_id,
                "request": self.request,
                "response": self.response,
            },
            separators=(",", ":"),
            ensure_ascii=False,
        )

    @classmethod
    def from_line(cls, line: str) -> JournalEntry:
        """Parse a line written by :meth:`to_line`."""
        data = json.loads(line)
        return cls(
            revision=data["revision"],
            request_id=data["request_id"],
            request=data["request"],
            response=data["response"],
        )


class RequestJournal:
    """An append-only JSON-lines journal backed by a file path.

    The file is opened lazily so that a purely in-memory service (no path)
    performs no disk I/O.
    """

    def __init__(self, path: str | os.PathLike | None = None):
        self._path = os.fspath(path) if path is not None else None
        self._handle: TextIO | None = None
        self._entries: list[JournalEntry] = []
        self._index: dict[str, int] = {}

    @property
    def path(self) -> str | None:
        """The journal file path, or ``None`` for an in-memory journal."""
        return self._path

    def _ensure_open(self) -> TextIO | None:
        if self._path is None:
            return None
        if self._handle is None:
            self._handle = open(self._path, "a", encoding="utf8")
        return self._handle

    def append(self, entry: JournalEntry) -> None:
        """Append an entry, fsync it, and index its request id."""
        if entry.request_id in self._index:
            raise ValueError(
                f"request id {entry.request_id!r} is already journaled"
            )
        self._index[entry.request_id] = len(self._entries)
        self._entries.append(entry)
        handle = self._ensure_open()
        if handle is not None:
            handle.write(entry.to_line() + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def get(self, request_id: str) -> JournalEntry | None:
        """Return the journaled entry for a request id, if any."""
        position = self._index.get(request_id)
        if position is None:
            return None
        return self._entries[position]

    def __len__(self) -> int:
        return len(self._entries)

    def __iter__(self):
        return iter(self._entries)

    def close(self) -> None:
        """Flush and close the underlying file."""
        if self._handle is not None:
            self._handle.flush()
            self._handle.close()
            self._handle = None

    def __enter__(self) -> RequestJournal:
        self._ensure_open()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    @classmethod
    def read_all(cls, path: str | os.PathLike) -> list[JournalEntry]:
        """Read every journal entry from a file without keeping it open."""
        entries = []
        with open(path, encoding="utf8") as handle:
            for line_number, line in enumerate(handle, start=1):
                line = line.strip()
                if not line:
                    continue
                try:
                    entries.append(JournalEntry.from_line(line))
                except (json.JSONDecodeError, KeyError, TypeError) as exc:
                    raise ValueError(
                        f"corrupt journal line {line_number} in {path}"
                    ) from exc
        return entries
