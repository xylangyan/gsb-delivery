"""Cold store for board calibration bodies.

Each board's real calibration coordinate is stored as a JSON object named by
its original number. Opening an object is a paid cold read; the store keeps a
ledger and an in-memory cache so each original object is read at most once.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from .geometry import Point, fr


class ColdObjectUnreadable(Exception):
    """Raised when a board's cold object cannot be opened/decoded."""

    def __init__(self, orig_id: int, object_name: str, reason: str):
        self.orig_id = orig_id
        self.object_name = object_name
        self.reason = reason
        super().__init__(
            f"cold object {object_name} for original board {orig_id} is unreadable: {reason}"
        )


@dataclass
class FetchRecord:
    orig_id: int
    object_name: str
    ok: bool
    reason: str | None = None


class ColdStore:
    def __init__(self, root: str | Path, unreadable_orig_ids: tuple[int, ...] | set[int] = ()):
        self.root = Path(root)
        self.unreadable = set(unreadable_orig_ids)
        self._cache: dict[int, Point] = {}
        self.ledger: list[FetchRecord] = []

    @property
    def successful_reads(self) -> int:
        return sum(1 for record in self.ledger if record.ok)

    @property
    def attempts(self) -> int:
        return len(self.ledger)

    def get(self, orig_id: int) -> Point:
        if orig_id in self._cache:
            return self._cache[orig_id]

        object_name = f"{orig_id}.json"
        path = self.root / object_name
        if orig_id in self.unreadable or not path.is_file():
            reason = "cold object missing" if not path.is_file() else "declared unreadable"
            self.ledger.append(FetchRecord(orig_id, object_name, False, reason))
            raise ColdObjectUnreadable(orig_id, object_name, reason)

        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            coordinate = (fr(payload["x"]), fr(payload["y"]))
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            self.ledger.append(FetchRecord(orig_id, object_name, False, f"corrupt body: {exc}"))
            raise ColdObjectUnreadable(orig_id, object_name, f"corrupt body: {exc}") from exc

        self._cache[orig_id] = coordinate
        self.ledger.append(FetchRecord(orig_id, object_name, True))
        return coordinate

    def is_cached(self, orig_id: int) -> bool:
        return orig_id in self._cache
