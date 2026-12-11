# This file is part of Radicale - CalDAV and CardDAV server
# Copyright © 2026-2026 The Radicale sync client authors
#
# This library is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This library is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with Radicale.  If not, see <http://www.gnu.org/licenses/>.

"""Data model of the collection-scoped sync client.

Every field is plain JSON data so the whole state can be written atomically
and reloaded after a restart.
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

# HTTP status Radicale puts on a still-existing member of a collection.
STATUS_PRESENT = 200
# HTTP status Radicale uses in sync-collection for a deleted member.
STATUS_DELETED = 404


@dataclass
class ChangeEntry:
    """One member entry from a sync-collection multistatus response."""

    href: str
    status: int
    etag: str = ""
    data: Optional[str] = None

    @property
    def deleted(self) -> bool:
        return self.status == STATUS_DELETED

    def to_dict(self) -> Dict[str, Any]:
        return {"href": self.href, "status": self.status,
                "etag": self.etag, "data": self.data}

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "ChangeEntry":
        return cls(href=raw["href"], status=raw["status"],
                   etag=raw.get("etag", ""), data=raw.get("data"))


@dataclass
class ItemRecord:
    """A member whose body has been fully persisted locally."""

    href: str
    etag: str
    data: str
    stored_round: str

    def to_dict(self) -> Dict[str, Any]:
        return {"href": self.href, "etag": self.etag, "data": self.data,
                "stored_round": self.stored_round}

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "ItemRecord":
        return cls(href=raw["href"], etag=raw["etag"], data=raw["data"],
                   stored_round=raw["stored_round"])


@dataclass
class PendingRound:
    """A request round whose response was not completely applied.

    The watermark must not advance while a round is pending. Retrying the
    round reuses ``request_token`` so the same collection state is fetched
    again.
    """

    round_id: str
    request_token: str
    full_sync: bool
    partial_entries: List[ChangeEntry] = field(default_factory=list)
    reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {"round_id": self.round_id,
                "request_token": self.request_token,
                "full_sync": self.full_sync,
                "partial_entries": [e.to_dict() for e in
                                    self.partial_entries],
                "reason": self.reason}

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "PendingRound":
        return cls(round_id=raw["round_id"],
                   request_token=raw["request_token"],
                   full_sync=raw["full_sync"],
                   partial_entries=[ChangeEntry.from_dict(e) for e in
                                    raw.get("partial_entries", [])],
                   reason=raw.get("reason", ""))


@dataclass
class CollectionState:
    """Sync state of a single collection, independent of every other one."""

    collection: str
    watermark: str = ""
    last_applied_round: str = ""
    full_overlay_completed: bool = False
    items: Dict[str, ItemRecord] = field(default_factory=dict)
    tombstones: Dict[str, str] = field(default_factory=dict)
    pending: Optional[PendingRound] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "collection": self.collection,
            "watermark": self.watermark,
            "last_applied_round": self.last_applied_round,
            "full_overlay_completed": self.full_overlay_completed,
            "items": {h: i.to_dict() for h, i in self.items.items()},
            "tombstones": dict(self.tombstones),
            "pending": self.pending.to_dict() if self.pending else None}

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "CollectionState":
        pending_raw = raw.get("pending")
        return cls(
            collection=raw["collection"],
            watermark=raw.get("watermark", ""),
            last_applied_round=raw.get("last_applied_round", ""),
            full_overlay_completed=raw.get("full_overlay_completed", False),
            items={h: ItemRecord.from_dict(i)
                   for h, i in raw.get("items", {}).items()},
            tombstones=dict(raw.get("tombstones", {})),
            pending=PendingRound.from_dict(pending_raw)
            if pending_raw else None)


@dataclass
class SyncReceipt:
    """Audit record of one request round.

    Receipts are append-only: a late response for an old round updates that
    round's receipt to ``stale`` instead of creating a new one.
    """

    round_id: str
    collection: str
    request_token: str
    response_token: str
    full_sync: bool
    status: str
    applied: bool
    watermark_before: str
    watermark_after: str
    present_hrefs: List[str]
    deleted_hrefs: List[str]
    stale_guard: List[str] = field(default_factory=list)
    stale: bool = False
    reason: str = ""

    @property
    def next_request_token(self) -> str:
        """Token the next request for the collection must present."""
        return self.watermark_after

    def to_dict(self) -> Dict[str, Any]:
        return {
            "round_id": self.round_id,
            "collection": self.collection,
            "request_token": self.request_token,
            "response_token": self.response_token,
            "full_sync": self.full_sync,
            "status": self.status,
            "applied": self.applied,
            "watermark_before": self.watermark_before,
            "watermark_after": self.watermark_after,
            "next_request_token": self.next_request_token,
            "present_hrefs": list(self.present_hrefs),
            "deleted_hrefs": list(self.deleted_hrefs),
            "stale_guard": list(self.stale_guard),
            "stale": self.stale,
            "reason": self.reason}
