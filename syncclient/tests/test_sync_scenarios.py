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

"""End-to-end sync scenarios against a real Radicale WSGI application."""

import glob
import os
from typing import List

import pytest

from syncclient.client import IncompleteResponseError, RadicaleSyncClient
from syncclient.model import ChangeEntry
from syncclient.store import StateStore
from syncclient.tests.wsgi import RadicaleFixture, WsgiTransport
from syncclient.transport import RawResponse

JIA = "/jia/"
YI = "/yi/"


@pytest.fixture()
def context(tmp_path):
    fixture = RadicaleFixture(str(tmp_path / "collections"))
    fixture.mkcalendar(JIA)
    fixture.mkcalendar(YI)
    store_path = str(tmp_path / "client-state.json")
    store = StateStore(store_path)
    store.load()
    transport = WsgiTransport(fixture)
    client = RadicaleSyncClient(store, transport)
    yield fixture, store, transport, client, tmp_path, store_path


def _restart_client(fixture: RadicaleFixture, store_path: str
                    ) -> RadicaleSyncClient:
    """Simulate a process restart: reload state from disk into a new client."""
    store = StateStore(store_path)
    store.load()
    return RadicaleSyncClient(store, WsgiTransport(fixture))


def _token_files(tmp_path, collection: str) -> List[str]:
    collection_dir = os.path.join(
        str(tmp_path), "collections", "collection-root",
        collection.strip("/"))
    return glob.glob(os.path.join(
        collection_dir, ".Radicale.cache", "sync-token", "*"))


def _expire_server_token(tmp_path, collection: str) -> None:
    for token_path in _token_files(tmp_path, collection):
        os.remove(token_path)


def test_full_story(context):
    fixture, store, transport, client, tmp_path, store_path = context

    # The two scheduling warehouses start with their own members.
    fixture.put(JIA + "a.ics", _event("A", "Alpha"))
    fixture.put(JIA + "b.ics", _event("B", "Bravo"))
    fixture.put(YI + "seed.ics", _event("SEED", "Seed"))

    jia_first = client.sync_collection(JIA, JIA)
    yi_first = client.sync_collection(YI, YI)
    assert jia_first.applied and yi_first.applied
    assert jia_first.response_token != yi_first.response_token
    assert sorted(store.get_collection(JIA).items) == [
        JIA + "a.ics", JIA + "b.ics"]
    jia_watermark = client.watermark(JIA)
    yi_watermark = client.watermark(YI)
    assert jia_watermark and yi_watermark and jia_watermark != yi_watermark

    # A legacy run once copied jia's rescan token into yi's watermark slot.
    store.get_collection(YI).watermark = jia_watermark
    store.save()

    # Jia's token expires on the server. Radicale only notices a missing
    # token file once the collection state hash changes, so A gets a new
    # revision while both A and B remain present. Meanwhile C arrives at yi.
    _expire_server_token(tmp_path, JIA)
    fixture.put(JIA + "a.ics", _event("A", "Alpha revised"))
    fixture.put(YI + "c.ics", _event("C", "Charlie"))

    # Jia rescan: the real response lists A and B, but staging stops after
    # A's body is persisted, before the second resource path is handled.
    def stop_before_b(entry: ChangeEntry, staged: List[ChangeEntry]
                      ) -> None:
        if entry.href.endswith("b.ics"):
            raise RuntimeError("collection side stopped persisting")

    with pytest.raises(IncompleteResponseError):
        client.sync_collection(JIA, JIA, failure_hook=stop_before_b)

    jia_state = store.get_collection(JIA)
    # No overlay completed: the previous revisions of A and B stay queryable.
    assert jia_state.watermark == jia_watermark
    assert jia_state.pending is not None
    assert len(jia_state.pending.partial_entries) == 1
    assert client.get_item(JIA, JIA + "a.ics") is not None
    assert client.get_item(JIA, JIA + "b.ics") is not None
    summary = client.pending_summary(JIA)
    assert summary is not None and "overlay pending" in summary["note"]
    statuses = {receipt.status for receipt in client.receipts(JIA)}
    assert "token_expired" in statuses and "incomplete" in statuses
    assert all(not receipt.applied or receipt.round_id == jia_first.round_id
               for receipt in client.receipts(JIA))

    # Restart: a fresh process reloads the unfinished round from disk and
    # retries the rescan with the same empty token. From here on this client
    # is the only writer, like a replacement process after a restart.
    restarted = _restart_client(fixture, store_path)
    assert restarted.is_round_pending(JIA)
    jia_retry = restarted.sync_collection(JIA, JIA)
    assert jia_retry.applied and jia_retry.full_sync
    assert sorted(jia_retry.present_hrefs) == [JIA + "a.ics", JIA + "b.ics"]
    assert jia_retry.deleted_hrefs == []
    assert restarted.watermark(JIA) != jia_watermark

    # The next jia request uses the new, server-valid token and sees nothing.
    jia_idle = restarted.sync_collection(JIA, JIA)
    assert jia_idle.applied and jia_idle.present_hrefs == []
    assert jia_idle.response_token == jia_retry.response_token

    # Yi recovers from the foreign watermark (403 -> own full rescan) and
    # confirms C; its watermark never touches jia's token again.
    yi_resync = restarted.sync_collection(YI, YI)
    assert yi_resync.applied and yi_resync.full_sync
    assert YI + "c.ics" in yi_resync.present_hrefs
    assert restarted.watermark(YI) != restarted.watermark(JIA)

    fixture.put(YI + "d.ics", _event("D", "Delta"))
    yi_incremental = restarted.sync_collection(YI, YI)
    assert yi_incremental.applied and not yi_incremental.full_sync
    assert yi_incremental.present_hrefs == [YI + "d.ics"]
    assert restarted.get_item(YI, YI + "c.ics") is not None
    assert restarted.get_item(YI, YI + "d.ics") is not None

    # Capture a full jia directory response (empty-token listing) that still
    # contains B. It belongs to the completed resync round but arrives late,
    # after B has been withdrawn.
    late_body = fixture._request(
        "REPORT", JIA, _sync_report(""),
        "text/xml; charset=utf-8")[1]
    late_round = jia_retry.round_id

    # The new authoritative overlay contains only A: B is now withdrawn.
    fixture.delete(JIA + "b.ics")
    _expire_server_token(tmp_path, JIA)
    jia_overlay = restarted.sync_collection(JIA, JIA)
    assert jia_overlay.applied and jia_overlay.full_sync
    assert jia_overlay.present_hrefs == [JIA + "a.ics"]
    assert jia_overlay.deleted_hrefs == [JIA + "b.ics"]
    assert restarted.get_item(JIA, JIA + "b.ics") is None
    assert JIA + "b.ics" in restarted.store.get_collection(JIA).tombstones

    # The late response for the old round cannot resurrect B or touch yi.
    stale_receipt = restarted.handle_late_response(
        JIA, RawResponse(status=207, body=late_body, round_tag=late_round))
    assert stale_receipt.stale
    assert stale_receipt.status == "applied" and stale_receipt.applied
    assert JIA + "b.ics" in stale_receipt.stale_guard
    assert restarted.get_item(JIA, JIA + "b.ics") is None
    assert restarted.get_item(YI, YI + "c.ics") is not None

    # After another restart each collection points at its own valid token.
    final_client = _restart_client(fixture, store_path)
    final_transport = final_client.transport
    final_client.sync_collection(JIA, JIA)
    final_client.sync_collection(YI, YI)
    assert final_transport.requests[-2][1] == final_client.watermark(JIA)
    assert final_transport.requests[-1][1] == final_client.watermark(YI)
    assert final_transport.requests[-2][1] != final_transport.requests[-1][1]

    # Every receipt is auditable per collection.
    final_store = StateStore(store_path)
    final_store.load()
    for collection in (JIA, YI):
        receipts = final_store.receipts_for(collection)
        assert receipts
        for receipt in receipts:
            assert receipt.collection == collection
            assert receipt.next_request_token == receipt.watermark_after
            assert isinstance(receipt.present_hrefs, list)
            assert isinstance(receipt.deleted_hrefs, list)


def test_watermarks_are_independent(context):
    fixture, store, transport, client, _, _ = context
    fixture.put(JIA + "a.ics", _event("A", "Alpha"))
    client.sync_collection(JIA, JIA)
    client.sync_collection(YI, YI)
    jia_token = client.watermark(JIA)
    # The yi request must present yi's own (empty) token, never jia's.
    yi_requests = [request for request in transport.requests
                   if request[0] == YI]
    assert all(request[1] != jia_token for request in yi_requests)


def _event(uid: str, summary: str) -> str:
    return (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
        "PRODID:-//Radicale sync client tests//EN\r\n"
        "BEGIN:VEVENT\r\nUID:%s\r\nDTSTAMP:20240101T000000Z\r\n"
        "DTSTART:20240101T100000Z\r\nDTEND:20240101T110000Z\r\n"
        "SUMMARY:%s\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n") % (uid, summary)


def _sync_report(token: str) -> str:
    return (
        '<?xml version="1.0" encoding="utf-8" ?>\n'
        '<sync-collection xmlns="DAV:"><prop>'
        "<getetag />"
        '<calendar-data xmlns="urn:ietf:params:xml:ns:caldav" />'
        "</prop><sync-token><![CDATA[%s]]></sync-token>"
        "</sync-collection>") % token
