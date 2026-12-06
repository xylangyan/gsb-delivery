---
title: Storage Manifest Backfill
---

`Shrine::StorageManifest` plans and replays a backfill of an archived
attachment across physical warehouses without reopening the original file in
production storage. It works from a local manifest of receipts and permits, and
replays selected hops with `Shrine::UploadedFile` against memory storage
stand-ins.

```ruby
require "shrine/storage_manifest"

manifest = Shrine::StorageManifest.new(
  target: {
    id:         "attachment-1",
    generation: "v7",
    digest:     "sha256:abc",
  },
  targets: [:B, :D],
  registrations: {
    archive_a: :A, # two storage names for physical warehouse A
    cold_a:    :A,
    C:         :C,
    B:         :B,
    D:         :D,
  },
  receipts: [
    { warehouse: :A, generation: "v7", verified: true },
    { warehouse: :B, generation: "v6", verified: true },
  ],
  permits: [
    { id: 1, from: :archive_a, to: :C, from_generation: "v7", to_generation: "v7", cost: 2, relay: true },
    { id: 2, from: :C, to: :B, from_generation: "v7", to_generation: "v7", cost: 1 },
    { id: 3, from: :C, to: :D, from_generation: "v7", to_generation: "v7", cost: 1 },
    { id: 4, from: :cold_a, to: :B, from_generation: "v7", to_generation: "v7", cost: 3 },
    { id: 5, from: :cold_a, to: :D, from_generation: "v7", to_generation: "v7", cost: 4 },
  ],
)

plan = manifest.plan
plan.feasible?       #=> true
plan.minimum_cost    #=> 4
plan.permit_ids      #=> [1, 2, 3]
plan.hops.first.basis_description
#=> "existing receipt at A (archive_a, generation v7)"

replay = manifest.replay(plan: plan, content: "version seven bytes")
replay.success?      #=> true
replay.recovered?    #=> true
replay.uploads       #=> hops replayed through UploadedFile
replay.reopened      #=> target warehouses reopened in the stand-in storages
```

Load a manifest written as JSON with `Shrine::StorageManifest.from_file(path)`
or `.from_json(string)`. The hash keys use the same names shown above
(`target`, `targets`, `registrations`, `receipts`, `permits`, and optional
`content`).

## Manifest Rules

- **Physical warehouses own copies and receipts.** A storage name is only a
  door. `:archive_a` and `:cold_a` both register to warehouse `A`, so a receipt
  at `A` is shared, while a permit still decides which door a hop uses.
- **Only verified receipts of the target generation may be sources.** A copy
  with the same id and digest but an older generation is not a substitute.
- **Onward sending requires a relay permit and a successful receipt.** A
  destination can only be a source for a later hop when the permit that
  produced it has `relay: true`.
- **Each permit is used at most once.** A shared intermediate is transferred
  into once, then fans out; every hop is charged its permit cost.
- **Minimum cost wins, then lexicographic permit id sequence.** Equal-cost
  plans are compared by the ordered sequence of permit ids.
- **Backfill only writes the target generation's location.** Existing older
  copies remain readable under their old receipts.
- **Failures are explicit.** `plan.uncovered` lists target warehouses; `reasons`
  names the missing verified source or the missing/blocked permit. A failed
  plan never reports an old generation or an unsigned copy as recovered.

## Replay

By default, replay creates memory storages grouped by physical warehouse, seeds
them with readable existing receipts, and performs each hop with
`Shrine.upload(source_file, destination_door)`. It then reopens every target
warehouse at the target generation and verifies the bytes.

Pass `storages:` to use your own stand-ins. Pass `content:` or set
`content` in the manifest so existing receipts and replays have bytes to
stream. Content is required; replay raises `Shrine::StorageManifest::Error`
without it.

`unexpected_uploads` is populated if any storage other than a selected
destination receives an upload during replay, so an unselected mirror is
detected rather than silently passing.
