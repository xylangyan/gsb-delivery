---
title: Reclaim
---

The [`reclaim`][reclaim] plugin adds reference-aware reclamation of old file
generations on top of the [Versioned][versioned] storage. A generation is only
eligible for deletion when no active reference still points to it. Active
references are held snapshots, unfinished exports or any reader registered
with a claim; historical index entries left behind by ordinary attachment
replacement never block reclamation.

```rb
require "shrine/storage/versioned"
require "shrine/storage/memory"

Shrine.storages[:store] = Shrine::Storage::Versioned.new(Shrine::Storage::Memory.new)
Shrine.plugin :reclaim
```

## Snapshots and references

A snapshot pins the generation the location currently points to. It keeps
reading that exact generation even after the location moves on to a newer one.

```rb
original = Shrine.upload(io, :store, location: "document")
snapshot = original.snapshot
snapshot.pinned_generation #=> 1

original.replace(new_io)    # the location moves to generation 2
snapshot.open { |io| io.read } # still reads generation 1
```

Hold an explicit reference while the snapshot (or an unfinished export) is
still being read, then release it:

```rb
claim = Shrine::Attacher.claim_reference(snapshot, as: "preview snapshot")
# ...
Shrine::Attacher.release_reference(claim)
```

## Reclamation orders

`Shrine::Attacher.reclaim` issues a durable order for the generation the given
file points to. While references are active the order is `retained` and nothing
is deleted; once they are released the same order completes and deletes only
that generation.

```rb
order = Shrine::Attacher.reclaim(snapshot)
order.status        #=> :retained
order.reference_names #=> ["preview snapshot"]

Shrine::Attacher.release_reference(claim)
Shrine::Attacher.reclaim(snapshot).status #=> :completed
```

A completed order is never executed again. Retrying it after the receipt was
lost returns the original result and never deletes a newer generation that may
now occupy the location, because deletion always targets the recorded
generation rather than the location itself.

## Status lookup

The state of any concrete generation can be queried independently. `:unknown`
means no order was ever issued, `:retained` means references still protect it
and `:completed` means it was deleted.

```rb
Shrine::Attacher.reclaim_status(:store, "document", 1) #=> :retained
```

`#reclaim_lookup` additionally reports the references currently active, so when
nothing was deleted before you can still tell whether the generation has gained
active references in the meantime.

```rb
lookup = Shrine::Attacher.reclaim_lookup(:store, "document", 1)
lookup.status       #=> :unknown
lookup.referenced?  #=> true
```

## Dynamic references

Readers that live outside the claim list (for example export tickets stored in
a database) can be reported through a block.

```rb
Shrine::Attacher.reclaim_reference(:exports) do |storage, id, generation|
  ExportTicket.still_open.map(&:file)
end
```

[reclaim]: https://github.com/shrinerb/shrine/blob/master/lib/shrine/plugins/reclaim.rb
[versioned]: https://shrinerb.com/docs/storage/versioned
