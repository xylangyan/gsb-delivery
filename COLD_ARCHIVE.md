# Cold-backup archive entry (pre-review intervals → release)

This adds a self-contained cold-backup workflow on top of `stream-zip` for the
`GSB1109-PERSONAL-60145` scenario. It stores a local volume as versioned
object backups, where every ZIP member is backed **before its body is read** by
a set of real, contiguous, signed slices with length and CRC32, and where object
parts are verified before a version is published.

## Run the verification

```bash
# Full staged scenario with assertions and a Chinese report (exit 0 = all checks pass)
.venv/bin/python verify_cold_archive.py [root_dir]

# Same scenario under pytest
.venv/bin/python -m pytest test_cold_archive.py -q
```

Without `root_dir` the local object-store double is created under the system
temp directory; the printed root shows every persisted part, session, committed
object and manifest snapshot.

`verify_cold_archive.py` is the executable specification: it builds the
`ABCDEF` volume, the `[0,2)` / `[2,6)` pre-review intervals, the overlapping
`[0,4)` / `[3,6)` requests, the `TAIL-REF` member that reuses `DEF`'s original
range, the stale `v1` proof, and the explicit spliced/overlap packages. It then
runs the happy release, two commit-fault recovery cases and the one-byte
mutation gate, verifying with the standard library `zipfile` plus direct
STORE-ZIP local-header parsing. The pytest wrapper runs the same 80+ checks
under `tmp_path`.

## Entry point

```python
from cold_archive import (
    SigningAuthority, ProofPool, VolumeVersion, MemberRequest,
    LocalObjectStore, NetworkSim, archive_from_review, recover_writes,
)

auth = SigningAuthority({"review-signer": 1, "standard-signer": 1, "premium-signer": 5})
volume = VolumeVersion("vol-ABCDEF", "v2", b"ABCDEF")
pool = ProofPool(auth, signed_slices)          # signed contiguous slices + fee offers
store = LocalObjectStore("./object-store-double")

outcome = archive_from_review(
    batch_id="batch-abcdef-001",
    volume=volume,
    requests=[MemberRequest("AB", 0, 2), ...],
    authority=auth,
    pool=pool,
    store=store,
    credential_id="wc-release-001",
    part_size=64,
    overlap_cache_bytes=4,
    network=NetworkSim(None),                   # or "drop_response_after_commit" / "late_receipt"
)

recovery = recover_writes(store.root, outcome.credential_id)
```

`archive_from_review` returns an `ArchiveOutcome` with the actual member order,
per-member proof ids/fees, cache occupancy timeline, part receipts and
readbacks, signing-cost totals and proof sharing, the formal
`ObjectCredential`, the manifest revision, and a `status` of
`published | commit_unknown | failed_verification`.

## How the brief's rules are enforced

- **Local header first.** Members use `NO_COMPRESSION_32(length, crc32)` from
  `stream_zip`, so the STORE ZIP local header (`PK\x03\x04`) carries the real
  CRC32 and sizes before the body is emitted and the data-descriptor flag is
  clear. `cold_archive/zipverify.py` parses those headers first and then
  cross-checks bodies and the central directory with `zipfile`.
- **Exact contiguous tiling.** `cold_archive/planner.py` requires each member's
  proofs to sort into adjacent, non-overlapping ranges covering exactly
  `[start,end)`. `[0,2)+[2,6)` cannot back `[0,4)` (overhang `[4,6)`);
  `[0,4)+[3,6)` cannot cover `[0,6)` (overlap `[3,4)`); a `v1` proof is rejected
  on version binding even when its bytes are a prefix. Member CRC32 is recomputed
  from the tiled bytes — splice/union checksum values are never used.
- **Cheapest proof sharing.** Identical slice ranges may have several signed
  offers with different fees; a shortest-path DP picks the minimum-cost exact
  tiling (tie-break: fewer slices, stable proof id). Distinct chosen proofs are
  paid once and shared across members (`proof_usage`); a reference member reuses
  an earlier member's original range and tiling.
- **One source read.** `OneTimeSource.read_once()` may be consumed once per
  attempt; bodies are served from that window, a bounded LRU overlap cache
  (occupancy/evictions reported) or a member-range reference. Each tile's actual
  bytes are CRC/length checked while streaming.
- **Parts are arrival only.** `LocalObjectStore.put_part` persists immutable
  indexed parts with size/SHA-256; identical re-uploads are idempotent no-ops,
  different bytes raise `PartConflictError`. Commit reads every part back from
  the double, assembles the object and runs full ZIP verification before minting
  the content-addressed `ObjectCredential`.
- **Commit/manifest idempotency.** `NetworkSim` can drop the commit result after
  the server committed or deliver it late. `recover_writes` opens a fresh store
  handle over the same root (a new process), queries the credential's real
  state, readbacks received parts, adopts an already-committed credential (or
  commits a fully verified session), and publishes the monotonic, snapshotting
  manifest at most once. Two recoveries produce exactly one object version and
  one manifest promotion; a stale manifest revision cannot overwrite the current
  pointer (`ManifestConflict`).
- **Mutation gate.** Flipping one source byte (`ABCDEF → ABCDEG`) while the
  signed proofs remain for `v2/ABCDEF` fails per-slice CRC verification mid
  stream after complete parts have arrived. The session stays `writing`, no
  object version or manifest switch is created, recovery marks it `blocked`, and
  the previous manifest still opens the verified `ABCDEF` ZIP.

## Files

- `cold_archive/model.py` — value objects and report types.
- `cold_archive/signing.py` — HMAC signed slices, fee offers, proof pool.
- `cold_archive/source.py` — one-time read window, bounded overlap cache,
  member-range registry and CRC-verifying body feeder.
- `cold_archive/planner.py` — tiling validation, cheapest-cost DP, ordering and
  reference resolution.
- `cold_archive/store.py` — filesystem object-store double, parts, commit,
  versioned manifest, network fault simulator.
- `cold_archive/zipverify.py` — legacy local-header parser and standard `zipfile`
  verification.
- `cold_archive/archive.py` — `archive_from_review` and `recover_writes`.
- `verify_cold_archive.py` — scenario driver / assertion suite and report.
- `test_cold_archive.py` — pytest wrapper.
