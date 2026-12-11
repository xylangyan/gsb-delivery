---
title: Versioned
---

The Versioned storage wraps another storage and keeps every generation of
content ever written to a location. Uploading new content to an existing
location creates a new generation instead of overwriting the previous one,
while the location itself keeps pointing at the current generation.

```rb
require "shrine/storage/versioned"

Shrine.storages[:store] = Shrine::Storage::Versioned.new(
  Shrine::Storage::Memory.new,
)
```

## Generations

Each upload reserves a new monotonically increasing generation number, which
is never reused even after a generation is deleted.

```rb
versioned = Shrine.storages[:store]

versioned.upload(io1, "document")
versioned.current_generation("document") #=> 1
versioned.upload(io2, "document")
versioned.current_generation("document") #=> 2
versioned.generations("document")        #=> [1, 2]

versioned.open("document").read             # reads generation 2 (current)
versioned.open_generation("document", 1).read # reads generation 1
```

## Deletion

A regular `#delete` removes the current generation and clears the pointer, but
historical generations stay intact, so ordinary attachment replacement keeps
behaving exactly like on an unwrapped storage.

```rb
versioned.delete("document")
versioned.exists?("document")             #=> false
versioned.generation_exists?("document", 1) #=> true
```

Use `#delete_generation` to remove an individual generation regardless of
whether it is current. This is what reference-aware reclamation uses so that a
newer generation occupying the same location is never touched.

```rb
versioned.delete_generation("document", 1)
```

## Restoring a generation

A stored generation can be made current again, which models formally
re-borrowing an old generation.

```rb
versioned.restore_generation("document", 1)
versioned.current_generation("document") #=> 1
```

The generation blobs live on the wrapped storage under a configurable prefix
(default `"__shrine_generations__"`), so the wrapper can be placed on top of
any storage that implements the [storage interface][creating storages].

[creating storages]: https://shrinerb.com/docs/creating-storages
