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

"""Deterministic unit scenarios with a scripted transport."""

import pytest

from syncclient.client import IncompleteResponseError, RadicaleSyncClient
from syncclient.model import STATUS_DELETED, STATUS_PRESENT, ChangeEntry
from syncclient.parser import (
    InvalidResponseError,
    parse_sync_response,
)
from syncclient.store import StateStore
from syncclient.transport import RawResponse, ScriptedTransport

JIA = "/jia/"
YI = "/yi/"
TOKEN_A = "http://radicale.org/ns/sync/" + "a" * 64
TOKEN_B = "http://radicale.org/ns/sync/" + "b" * 64
TOKEN_C = "http://radicale.org/ns/sync/" + "c" * 64

EXPIRED = (
    '<?xml version="1.0" encoding="utf-8" ?>'
    '<D:error xmlns:D="DAV:"><D:valid-sync-token /></D:error>')


def _multistatus(token: str, entries, root_sync_first: bool = True) -> str:
    responses = []
    for href, status, etag, data in entries:
        if status == STATUS_DELETED:
            responses.append(
                "<D:response><D:href>%s</D:href>"
                "<D:status>HTTP/1.1 404 Not Found</D:status>"
                "</D:response>" % href)
        else:
            responses.append(
                "<D:response><D:href>%s</D:href>"
                "<D:propstat><D:prop>"
                "<D:getetag>%s</D:getetag>"
                '<C:calendar-data xmlns:C="urn:ietf:params:xml:ns:caldav">'
                "%s</C:calendar-data></D:prop>"
                "<D:status>HTTP/1.1 200 OK</D:status>"
                "</D:propstat></D:response>" % (href, etag, data))
    token_xml = "<D:sync-token>%s</D:sync-token>" % token
    body = responses
    if root_sync_first:
        body = [token_xml] + responses
    return (
        '<?xml version="1.0" encoding="utf-8" ?>'
        '<D:multistatus xmlns:D="DAV:">%s</D:multistatus>'
        % "".join(body))


@pytest.fixture()
def client(tmp_path):
    store = StateStore(str(tmp_path / "state.json"))
    store.load()
    transport = ScriptedTransport()
    return RadicaleSyncClient(store, transport), store, transport


def test_parser_maps_present_and_deleted_members():
    body = _multistatus(TOKEN_A, [
        ("/jia/a.ics", STATUS_PRESENT, '"etag-a"', "BODY-A"),
        ("/jia/b.ics", STATUS_DELETED, "", "")])
    token, entries = parse_sync_response(RawResponse(207, body))
    assert token == TOKEN_A
    assert [(entry.href, entry.status) for entry in entries] == [
        ("/jia/a.ics", 200), ("/jia/b.ics", 404)]
    assert entries[0].data == "BODY-A" and entries[0].etag == '"etag-a"'


def test_parser_rejects_missing_token_and_bad_status():
    body = _multistatus(TOKEN_A, [])
    token, entries = parse_sync_response(RawResponse(207, body))
    assert token == TOKEN_A and entries == []
    with pytest.raises(InvalidResponseError):
        parse_sync_response(RawResponse(207, "<D:multistatus xmlns:D='DAV:' />"))
    with pytest.raises(InvalidResponseError):
        parse_sync_response(RawResponse(500, body))


def test_expired_token_triggers_empty_token_rescan(client):
    sync_client, store, transport = client
    transport.enqueue(RawResponse(403, EXPIRED))
    transport.enqueue(RawResponse(207, _multistatus(TOKEN_B, [
        ("/jia/a.ics", STATUS_PRESENT, '"e1"', "BODY-A")])))
    receipt = sync_client.sync_collection(JIA, JIA)
    assert receipt.applied and receipt.full_sync
    assert receipt.response_token == TOKEN_B
    # First request carried the stale watermark, the retry an empty token.
    assert transport.requests[0][1] == ""
    assert transport.requests[1][1] == ""
    expired = [r for r in sync_client.receipts(JIA)
               if r.status == "token_expired"]
    assert len(expired) == 1 and expired[0].watermark_after == ""
    assert sync_client.watermark(JIA) == TOKEN_B


def test_server_rejecting_empty_token_does_not_loop_forever(client):
    sync_client, store, transport = client
    # Establish a real watermark first, so the next round presents it.
    transport.enqueue(RawResponse(207, _multistatus(TOKEN_A, [
        ("/jia/a.ics", STATUS_PRESENT, '"e1"', "BODY-A")])))
    sync_client.sync_collection(JIA, JIA)
    # The watermark is rejected (403), and the empty-token resync is also
    # rejected: the client must stop instead of looping.
    transport.enqueue(RawResponse(403, EXPIRED))
    transport.enqueue(RawResponse(403, EXPIRED))
    with pytest.raises(IncompleteResponseError):
        sync_client.sync_collection(JIA, JIA)
    assert len(transport.requests) == 3
    assert transport.requests[1][1] == TOKEN_A
    assert transport.requests[2][1] == ""
    assert store.get_collection(JIA).pending is not None
    assert store.get_collection(JIA).watermark == TOKEN_A


def test_incomplete_round_keeps_old_revision_and_retry_completes(client):
    sync_client, store, transport = client
    transport.enqueue(RawResponse(207, _multistatus(TOKEN_A, [
        ("/jia/a.ics", STATUS_PRESENT, '"e1"', "BODY-A"),
        ("/jia/b.ics", STATUS_PRESENT, '"e2"', "BODY-B")])))
    receipt = sync_client.sync_collection(JIA, JIA)
    assert receipt.applied

    transport.enqueue(RawResponse(403, EXPIRED))
    transport.enqueue(RawResponse(207, _multistatus(TOKEN_B, [
        ("/jia/a.ics", STATUS_PRESENT, '"e3"', "BODY-A2"),
        ("/jia/b.ics", STATUS_PRESENT, '"e4"', "BODY-B2")])))

    def stop_after_a(entry: ChangeEntry, staged):
        if entry.href.endswith("b.ics"):
            raise RuntimeError("persistence stopped")

    with pytest.raises(IncompleteResponseError):
        sync_client.sync_collection(JIA, JIA, failure_hook=stop_after_a)
    state = store.get_collection(JIA)
    # Watermark and committed bodies stay at the previous revision.
    assert state.watermark == TOKEN_A
    assert state.pending is not None and len(state.pending.partial_entries) == 1
    assert sync_client.get_item(JIA, "/jia/a.ics").data == "BODY-A"
    assert sync_client.get_item(JIA, "/jia/b.ics").data == "BODY-B"

    # Retry after restart fetches the same full listing and commits it.
    reloaded = StateStore(store.path)
    reloaded.load()
    transport.enqueue(RawResponse(207, _multistatus(TOKEN_B, [
        ("/jia/a.ics", STATUS_PRESENT, '"e3"', "BODY-A2"),
        ("/jia/b.ics", STATUS_PRESENT, '"e4"', "BODY-B2")])))
    retry_client = RadicaleSyncClient(reloaded, transport)
    receipt = retry_client.sync_collection(JIA, JIA)
    assert receipt.applied and receipt.full_sync
    assert retry_client.get_item(JIA, "/jia/a.ics").data == "BODY-A2"
    assert retry_client.get_item(JIA, "/jia/b.ics").data == "BODY-B2"
    assert retry_client.watermark(JIA) == TOKEN_B


def test_full_overlay_withdraws_missing_member_only_on_completion(client):
    sync_client, store, transport = client
    transport.enqueue(RawResponse(207, _multistatus(TOKEN_A, [
        ("/jia/a.ics", STATUS_PRESENT, '"e1"', "BODY-A"),
        ("/jia/b.ics", STATUS_PRESENT, '"e2"', "BODY-B")])))
    sync_client.sync_collection(JIA, JIA)
    transport.enqueue(RawResponse(403, EXPIRED))
    # Authoritative new listing contains only A.
    transport.enqueue(RawResponse(207, _multistatus(TOKEN_C, [
        ("/jia/a.ics", STATUS_PRESENT, '"e3"', "BODY-A2")])))
    receipt = sync_client.sync_collection(JIA, JIA)
    assert receipt.present_hrefs == ["/jia/a.ics"]
    assert receipt.deleted_hrefs == ["/jia/b.ics"]
    assert sync_client.get_item(JIA, "/jia/b.ics") is None
    assert store.get_collection(JIA).tombstones == {
        "/jia/b.ics": receipt.round_id}


def test_stale_round_response_cannot_resurrect_or_cross_collections(client):
    sync_client, store, transport = client
    transport.enqueue(RawResponse(207, _multistatus(TOKEN_A, [
        ("/jia/a.ics", STATUS_PRESENT, '"e1"', "BODY-A"),
        ("/jia/b.ics", STATUS_PRESENT, '"e2"', "BODY-B")])))
    applied = sync_client.sync_collection(JIA, JIA)
    transport.enqueue(RawResponse(207, _multistatus("http://radicale.org/ns/sync/" + "d" * 64, [
        ("/yi/c.ics", STATUS_PRESENT, '"e9"', "BODY-C")])))
    sync_client.sync_collection(YI, YI)

    # B is withdrawn through a later completed overlay.
    transport.enqueue(RawResponse(403, EXPIRED))
    transport.enqueue(RawResponse(207, _multistatus(TOKEN_B, [
        ("/jia/a.ics", STATUS_PRESENT, '"e3"', "BODY-A2")])))
    sync_client.sync_collection(JIA, JIA)
    assert sync_client.get_item(JIA, "/jia/b.ics") is None

    stale_body = _multistatus(TOKEN_A, [
        ("/jia/a.ics", STATUS_PRESENT, '"e1"', "BODY-A"),
        ("/jia/b.ics", STATUS_PRESENT, '"e2"', "BODY-B")])
    receipt = sync_client.handle_late_response(
        JIA, RawResponse(207, stale_body, applied.round_id))
    assert receipt.stale
    assert receipt.applied and receipt.status == "applied"
    assert receipt.stale_guard == ["/jia/b.ics"]
    assert sync_client.get_item(JIA, "/jia/b.ics") is None
    # Yi's C is untouched.
    assert sync_client.get_item(YI, "/yi/c.ics").data == "BODY-C"

    # A stale response tagged with another collection's round is rejected.
    with pytest.raises(InvalidResponseError):
        sync_client.handle_late_response(
            YI, RawResponse(207, stale_body, applied.round_id))


def test_receipts_audit_watermark_and_deleted_members(client):
    sync_client, store, transport = client
    transport.enqueue(RawResponse(207, _multistatus(TOKEN_A, [
        ("/jia/a.ics", STATUS_PRESENT, '"e1"', "BODY-A")])))
    first = sync_client.sync_collection(JIA, JIA)
    transport.enqueue(RawResponse(207, _multistatus(TOKEN_B, [
        ("/jia/a.ics", STATUS_DELETED, "", "")])))
    second = sync_client.sync_collection(JIA, JIA)
    assert second.deleted_hrefs == ["/jia/a.ics"]
    for receipt in (first, second):
        audited = store.find_receipt(receipt.round_id)
        assert audited is not None
        assert audited.next_request_token == audited.watermark_after
    assert store.receipts_for(YI) == []
