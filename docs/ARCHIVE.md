# Offline Point-in-Time Catalogs

`minio.archive` reconstructs an object catalog for a chosen audit point from
archived **original requests and responses only**. It never contacts an object
service, never guesses the newest tag, and never assumes a machine clock was
correct.

## Packet format

A packet is a JSON document captured by one machine:

```json
{
  "packet_id": "node-a/0001",
  "machine": "node-a",
  "request": {
    "method": "GET",
    "url": "http://s3.example/bucket/object?versions",
    "bucket": "bucket",
    "object": "object",
    "sent": "2026-01-01T00:00:00Z"
  },
  "response": {
    "status": 200,
    "headers": {"Content-Type": "application/xml"},
    "body": "<ListVersionsResult>...</ListVersionsResult>",
    "received": "2026-01-01T00:00:01Z"
  },
  "clock": {"offset": 30, "uncertainty": 2, "drift": 0}
}
```

- `request.sent` and `response.received` are **local machine-clock readings**.
- `clock` is the bounded model for that machine: `offset = local - true`,
  with `uncertainty` (or explicit `offset_low` / `offset_high`). `drift` is
  optional. When no clock is given the machine is treated as UTC with zero
  uncertainty, and that assumption is recorded in the catalog.
- `response.body` may be `body_base64`, and may include `body_sha256` for
  digest verification. `LastModified` and similar response timestamps are
  service-generated UTC and are **not** shifted by the machine clock. A packet
  may declare a separate `server_clock` bound; by default it is exact UTC.
- `sha256`, when present, must match the packet's canonical bytes.

Supported evidence: `ListObjectVersions` / `ListObjects` (body, tags, delete
markers), `HEAD` / `stat_object`, `PUT` / `POST` creation responses, per-version
`GET` / `PUT` / `DELETE` object tagging, and `DELETE` object / delete-marker
responses.

## Consistency rules

- Body identity is **version-scoped**: `(version_id, etag, size)`. Tag changes
  never create a new body.
- Delete markers are never bodies. A body that is certainly deleted is not
  reported as visible.
- An event whose real-time interval straddles the audit point yields a
  **possible** conclusion, not a definite one.
- When clocks disagree, the catalog keeps multiple mutually compatible
  conclusions rather than merging them into one impossible line.
- `LastModified` is lower-bounded evidence: an older observation after the
  point does not erase the possibility that the body existed earlier.
- Entries whose evidence only appears after the point are suppressed unless
  `include_hidden=True`.

## Usage

```python
from minio.archive import LocalArchive, generate_keypair

archive = LocalArchive.open("audit.sqlite3")
archive.put_clock("node-a", offset=30, uncertainty=2)
archive.add_packet("packets/node-a/0001.json")

catalog = archive.catalog(
    "2026-01-01T01:30:00Z",
    objects=[("bucket", "object")],
)
archive.sign(catalog, private_key)
catalog.to_json()
```

`reopen()` rebuilds a catalog from the same audit point after new evidence is
added. The old signature no longer matches the new content digest, which is
exactly the intended behavior: a signed catalog stays valid for the evidence it
covered, and a re-opened catalog carries its own signature.

Verification is local: `archive.verify(catalog, public_keys=[public])` re-parses
every cited packet from the catalog itself, re-derives the evidence, checks the
packet digests, and checks the signature (`catalog_digest`).

## Performance

Evidence is stored in SQLite and indexed by `(bucket, key, version_id)` and by
`(bucket, key, observed_low, observed_high)`. Querying a few objects in a
million-row archive reads only those rows; the test suite asserts a targeted
lookup over 1,000,000 rows completes in under 0.5 s with peak traced memory
below 64 MiB.
