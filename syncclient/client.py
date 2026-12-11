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

"""Collection-scoped sync client built on Radicale sync-collection semantics.

Guarantees:

* one watermark per collection, stored and advanced independently;
* a watermark only advances when every entry of the response has been
  staged and the new snapshot is committed atomically together with the
  receipt;
* an expired token triggers a full (empty-token) rescan whose response is
  the authoritative overlay: members missing from it are tombstoned only
  when that round completes;
* responses arriving late for a round that is no longer active are marked
  stale on the original round's receipt and are never applied, so they can
  neither resurrect a tombstoned member nor touch another collection.
"""

import uuid
from typing import Callable, Dict, List, Optional

from syncclient.model import (
    ChangeEntry,
    CollectionState,
    ItemRecord,
    PendingRound,
    SyncReceipt,
)
from syncclient.parser import (
    InvalidResponseError,
    is_token_expired,
    parse_sync_response,
)
from syncclient.store import StateStore
from syncclient.transport import RawResponse, Transport

FailureHook = Callable[[ChangeEntry, List[ChangeEntry]], None]


class IncompleteResponseError(RuntimeError):
    """Staging stopped before the whole response was committed."""


class RadicaleSyncClient:
    """Drives sync-collection rounds for any number of collections."""

    def __init__(self, store: StateStore, transport: Transport) -> None:
        self._store = store
        self._transport = transport

    @property
    def transport(self) -> Transport:
        return self._transport

    @property
    def store(self) -> StateStore:
        return self._store

    # ------------------------------------------------------------------
    # Read-side queries
    # ------------------------------------------------------------------
    def get_item(self, collection: str,
                 href: str) -> Optional[ItemRecord]:
        """Return the last fully committed member body, or ``None``."""
        return self._store.get_collection(collection).items.get(href)

    def is_round_pending(self, collection: str) -> bool:
        return self._store.get_collection(collection).pending is not None

    def pending_summary(self, collection: str) -> Optional[Dict[str, object]]:
        """Describe an unfinished round, including staged-but-unverified data."""
        pending = self._store.get_collection(collection).pending
        if pending is None:
            return None
        return {
            "round_id": pending.round_id,
            "request_token": pending.request_token,
            "full_sync": pending.full_sync,
            "staged_hrefs": [entry.href for entry in
                             pending.partial_entries],
            "reason": pending.reason,
            "note": "overlay pending verification; committed items keep "
                    "their previous revisions"}

    def receipts(self, collection: str) -> List[SyncReceipt]:
        return self._store.receipts_for(collection)

    def watermark(self, collection: str) -> str:
        return self._store.get_collection(collection).watermark

    # ------------------------------------------------------------------
    # Sync rounds
    # ------------------------------------------------------------------
    def sync_collection(
            self, collection: str, collection_url: str,
            failure_hook: Optional[FailureHook] = None) -> SyncReceipt:
        """Run one sync round for ``collection`` and return its receipt.

        An expired token is handled inside the same call: the rejected round
        gets a ``token_expired`` receipt and the call retries once with an
        empty token, which Radicale always accepts as an initial sync.
        """
        state = self._store.get_collection(collection)
        pending = self._open_round(state)
        # At most one 403-driven empty-token rescan per call.
        rescan_retried = False
        while True:
            response = self._transport.send_report(
                collection_url, pending.request_token, pending.round_id)
            if is_token_expired(response):
                if rescan_retried:
                    # Radicale accepts an empty token as an initial sync, so
                    # rejecting the resync means the server itself is broken.
                    self._record_incomplete(
                        state, pending, [],
                        "server rejected the empty-token resync")
                    raise IncompleteResponseError(
                        "empty-token resync was rejected")
                pending = self._record_token_expired(state, pending)
                rescan_retried = True
                continue
            try:
                response_token, entries = parse_sync_response(response)
            except InvalidResponseError as exc:
                self._record_incomplete(state, pending, [], str(exc))
                raise IncompleteResponseError(str(exc)) from exc
            staged: List[ChangeEntry] = []
            try:
                for entry in entries:
                    if failure_hook is not None:
                        failure_hook(entry, staged)
                    staged.append(entry)
            except Exception as exc:  # staging interrupted mid-response
                self._record_incomplete(state, pending, staged, str(exc))
                raise IncompleteResponseError(str(exc)) from exc
            return self._commit_round(state, pending, response_token, staged)

    def handle_late_response(self, collection: str,
                             response: RawResponse) -> SyncReceipt:
        """Accept a response that reached us after its round ended.

        The response is parsed for audit purposes only: it is never applied.
        The receipt of the original request round is flagged stale and records
        which members the stale response tried to bring back or remove.
        """
        state = self._store.get_collection(collection)
        receipt = self._store.find_receipt(response.round_tag)
        if receipt is None or receipt.collection != collection:
            raise InvalidResponseError(
                "no request round %r known for %r" %
                (response.round_tag, collection))
        guarded_hrefs: List[str] = []
        reason = ""
        try:
            _token, entries = parse_sync_response(response)
            for entry in entries:
                resurrects = (not entry.deleted and
                              (entry.href in state.tombstones or
                               entry.href not in state.items))
                removes_live = (entry.deleted and
                                entry.href in state.items)
                if resurrects or removes_live:
                    guarded_hrefs.append(entry.href)
        except InvalidResponseError as exc:
            reason = "unparseable stale response: %s" % exc
        receipt.stale = True
        receipt.stale_guard = sorted(set(receipt.stale_guard + guarded_hrefs))
        if reason:
            receipt.reason = reason
        self._store.save()
        return receipt

    # ------------------------------------------------------------------
    # Internal round lifecycle
    # ------------------------------------------------------------------
    def _open_round(self, state: CollectionState) -> PendingRound:
        previous = state.pending
        if previous is not None:
            # The interrupted round stays in the receipt log as evidence;
            # the retry is a new round with the same request token.
            state.pending = None
            self._store.save()
        round_id = uuid.uuid4().hex
        request_token = (previous.request_token if previous is not None
                         else state.watermark)
        full_sync = (previous.full_sync if previous is not None
                     else request_token == "")
        pending = PendingRound(round_id=round_id,
                               request_token=request_token,
                               full_sync=full_sync)
        state.pending = pending
        self._store.save()
        return pending

    def _record_token_expired(self, state: CollectionState,
                              pending: PendingRound) -> PendingRound:
        self._store.add_receipt(SyncReceipt(
            round_id=pending.round_id, collection=state.collection,
            request_token=pending.request_token, response_token="",
            full_sync=pending.full_sync, status="token_expired",
            applied=False, watermark_before=state.watermark,
            watermark_after=state.watermark, present_hrefs=[],
            deleted_hrefs=[], reason="DAV:valid-sync-token"))
        # Retry from scratch with an empty token; watermark stays untouched.
        retry = PendingRound(
            round_id=uuid.uuid4().hex, request_token="", full_sync=True,
            reason="resync after token expiry")
        state.pending = retry
        self._store.save()
        return retry

    def _record_incomplete(self, state: CollectionState,
                           pending: PendingRound, staged: List[ChangeEntry],
                           reason: str) -> None:
        pending.partial_entries = list(staged)
        pending.reason = reason
        state.pending = pending
        self._store.add_receipt(SyncReceipt(
            round_id=pending.round_id, collection=state.collection,
            request_token=pending.request_token, response_token="",
            full_sync=pending.full_sync, status="incomplete",
            applied=False, watermark_before=state.watermark,
            watermark_after=state.watermark,
            present_hrefs=[entry.href for entry in staged
                           if not entry.deleted],
            deleted_hrefs=[entry.href for entry in staged
                           if entry.deleted], reason=reason))
        self._store.save()

    def _commit_round(self, state: CollectionState, pending: PendingRound,
                      response_token: str,
                      entries: List[ChangeEntry]) -> SyncReceipt:
        staged_hrefs = {entry.href for entry in entries}
        new_items: Dict[str, ItemRecord] = {}
        if not pending.full_sync:
            new_items = dict(state.items)
        new_tombstones = dict(state.tombstones)
        present_hrefs: List[str] = []
        deleted_hrefs: List[str] = []
        for entry in entries:
            if entry.deleted:
                new_items.pop(entry.href, None)
                new_tombstones[entry.href] = pending.round_id
                deleted_hrefs.append(entry.href)
                continue
            new_items[entry.href] = ItemRecord(
                href=entry.href, etag=entry.etag,
                data=entry.data or "", stored_round=pending.round_id)
            new_tombstones.pop(entry.href, None)
            present_hrefs.append(entry.href)
        if pending.full_sync:
            # The full listing is authoritative: members absent from it are
            # removed only now, when the complete overlay is committed.
            for href, record in state.items.items():
                if href not in staged_hrefs:
                    new_items.pop(href, None)
                    new_tombstones[href] = pending.round_id
                    deleted_hrefs.append(href)
        watermark_before = state.watermark
        state.items = new_items
        state.tombstones = new_tombstones
        state.watermark = response_token
        state.last_applied_round = pending.round_id
        state.pending = None
        if pending.full_sync:
            state.full_overlay_completed = True
        receipt = SyncReceipt(
            round_id=pending.round_id, collection=state.collection,
            request_token=pending.request_token,
            response_token=response_token, full_sync=pending.full_sync,
            status="applied", applied=True,
            watermark_before=watermark_before,
            watermark_after=response_token,
            present_hrefs=sorted(present_hrefs),
            deleted_hrefs=sorted(deleted_hrefs))
        self._store.add_receipt(receipt)
        self._store.save()
        return receipt
