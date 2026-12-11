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

"""On-disk persistence for collection states and sync receipts.

State lives in a single JSON document written atomically (write to a
temporary file in the same directory, then ``os.replace``), so a crash can
never leave a half-overwritten state behind. Collections never share a
watermark: each collection is stored under its own key and receipts record
the collection they belong to.
"""

import contextlib
import json
import os
import tempfile
from typing import Any, Dict, List, Optional

from syncclient.model import CollectionState, SyncReceipt


class StateStore:
    """Loads and saves the complete client state."""

    def __init__(self, path: str) -> None:
        self._path = path
        self._collections: Dict[str, CollectionState] = {}
        self._receipts: List[SyncReceipt] = []
        self._loaded = False

    @property
    def path(self) -> str:
        return self._path

    def load(self) -> None:
        if not os.path.exists(self._path):
            self._loaded = True
            return
        with open(self._path, encoding="utf-8") as stream:
            document = json.load(stream)
        self._collections = {
            key: CollectionState.from_dict(raw)
            for key, raw in document.get("collections", {}).items()}
        self._receipts = [self._receipt_from_dict(raw)
                          for raw in document.get("receipts", [])]
        self._loaded = True

    @staticmethod
    def _receipt_from_dict(raw: Dict[str, Any]) -> SyncReceipt:
        return SyncReceipt(
            round_id=str(raw["round_id"]),
            collection=str(raw["collection"]),
            request_token=str(raw["request_token"]),
            response_token=str(raw["response_token"]),
            full_sync=bool(raw["full_sync"]),
            status=str(raw["status"]),
            applied=bool(raw["applied"]),
            watermark_before=str(raw["watermark_before"]),
            watermark_after=str(raw["watermark_after"]),
            present_hrefs=list(raw["present_hrefs"]),
            deleted_hrefs=list(raw["deleted_hrefs"]),
            stale_guard=list(raw.get("stale_guard", [])),
            stale=bool(raw.get("stale", False)),
            reason=str(raw.get("reason", "")))

    def save(self) -> None:
        assert self._loaded, "load() must be called before save()"
        document = {
            "collections": {
                key: state.to_dict()
                for key, state in self._collections.items()},
            "receipts": [receipt.to_dict() for receipt in self._receipts]}
        directory = os.path.dirname(os.path.abspath(self._path))
        os.makedirs(directory, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".syncstate-", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(document, stream, indent=2, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self._path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.remove(temporary)
            raise

    def get_collection(self, collection: str) -> CollectionState:
        assert self._loaded, "load() must be called first"
        state = self._collections.get(collection)
        if state is None:
            state = CollectionState(collection=collection)
            self._collections[collection] = state
        return state

    def collections(self) -> List[CollectionState]:
        assert self._loaded, "load() must be called first"
        return list(self._collections.values())

    def add_receipt(self, receipt: SyncReceipt) -> None:
        self._receipts.append(receipt)

    def find_receipt(self, round_id: str) -> Optional[SyncReceipt]:
        for receipt in self._receipts:
            if receipt.round_id == round_id:
                return receipt
        return None

    def receipts_for(self, collection: str) -> List[SyncReceipt]:
        return [receipt for receipt in self._receipts
                if receipt.collection == collection]
