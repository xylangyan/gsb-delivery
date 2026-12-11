# Radicale collection sync client

A runnable collection-side client for Radicale `sync-collection` reports
(RFC 6578) that keeps one independent watermark per collection and never
confuses the state of two collections.

It is built on the actual Radicale server behavior in
`radicale/app/report.py` and `radicale/storage/multifilesystem/sync.py`:

* a successful report is HTTP 207 with a `DAV:multistatus` whose first
  child is the current `DAV:sync-token`, followed by one `DAV:response`
  per changed member;
* an existing member carries a 200 propstat with `getetag` and the body
  property, a deleted member carries a direct 404 status;
* an expired or unknown sync token is answered with HTTP 403 and
  `DAV:error/DAV:valid-sync-token`; the required recovery is a new initial
  sync with an empty token;
* sync tokens are collection-scoped: a token from one collection is
  rejected by every other collection.

## Guarantees

* **Independent watermarks.** Each collection has its own persisted
  sync token. A token can never be copied into another collection's
  slot; a foreign token surfaces as 403 and triggers that collection's
  own empty-token rescan.
* **Whole-response atomicity.** A watermark only advances after every
  entry of the response has been staged and the new snapshot, the
  tombstones, and the receipt are committed in one atomic file replace.
  If persistence stops partway through (for example after only member A
  is stored), the previous revisions of A and B stay queryable and the
  round is recorded as `incomplete` with an overlay-pending notice.
* **Full overlay semantics.** A rescan after token expiry is the
  authoritative listing. Members missing from it are only tombstoned
  when that round completes, so an interrupted rescan cannot withdraw a
  member whose fate the full response has not yet confirmed.
* **Stale-round quarantine.** A response arriving for a round that is no
  longer active is never applied. The original round's receipt is flagged
  `stale` and records the members it tried to resurrect or remove. It can
  neither bring a tombstoned member back nor touch another collection.
* **Auditable receipts.** Every round keeps a receipt with the request
  token, response token, overlay flag, present and deleted members, the
  watermark before/after, and the next request token.

## Layout

| Module | Role |
| --- | --- |
| `syncclient/client.py` | Round lifecycle, atomic overlay, stale quarantine |
| `syncclient/parser.py` | Parsing of Radicale 207 multistatus and 403 errors |
| `syncclient/model.py` | JSON-serializable state, pending rounds, receipts |
| `syncclient/store.py` | Atomic on-disk persistence (`os.replace`) |
| `syncclient/transport.py` | `urllib` transport and a scripted test transport |
| `syncclient/tests/` | End-to-end tests against a real in-process Radicale WSGI app |

## Running the tests

```sh
python -m pytest -o addopts= syncclient/
```

The end-to-end tests start the real Radicale WSGI application in-process,
create two calendars, expire server-side token files, interrupt a rescan
mid-response, restart the client from disk, and feed a late directory
response back through the stale-round path.

## Command line

```sh
python -m syncclient ./state.json \
    /jia/=http://127.0.0.1:5232/jia/ \
    /yi/=http://127.0.0.1:5232/yi/
```

Each run prints the round id, status, present and deleted member counts,
and the next request token per collection. Re-running reuses the persisted
per-collection watermarks, so an unchanged collection reports no members.
An incomplete round exits with status 2 and leaves the previous snapshot
and watermark untouched.
