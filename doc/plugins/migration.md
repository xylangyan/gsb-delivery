---
title: Migration
---

The [`migration`][migration] plugin moves file generations from a hot storage
to a cold storage while readers keep accessing the generation they were issued
against. It builds on the [`reclaim`][reclaim] plugin and the
[Versioned][versioned] storage.

```rb
Shrine.storages[:store] = Shrine::Storage::Versioned.new(hot_storage)
Shrine.storages[:cold]  = Shrine::Storage::Versioned.new(cold_storage)
Shrine.plugin :migration, cold: :cold
```

## Migrating a generation

`#migrate` copies the hot generation to the cold storage and verifies that the
bytes are identical (SHA-256). The hot generation is left in place.

```rb
file = Shrine.upload(io, :store, location: "document")
migration = Shrine::Attacher.migrate(file)
migration.hot_generation  #=> 1
migration.cold_generation #=> 1
migration.committed?      #=> false
```

## Tickets and the handover

A ticket represents a reader. Tickets start on the hot storage. Approving a
ticket allows the switch, but it keeps reading the hot storage until the
handover is committed.

```rb
old_ticket      = Shrine::Attacher.issue_ticket(file)
approved_ticket = Shrine::Attacher.issue_ticket(file)
Shrine::Attacher.approve_ticket(approved_ticket)

Shrine::Attacher.migrate(file)
handover = Shrine::Attacher.commit_migration(migration)

Shrine::Attacher.ticket_file(approved_ticket).storage_key #=> :cold
Shrine::Attacher.ticket_file(old_ticket).storage_key      #=> :store
handover.protected_generations                            #=> [1]
```

A ticket that is never approved keeps reading the exact hot generation. It
holds an active reference, so it also prevents the hot generation from being
reclaimed until it is closed.

```rb
Shrine::Attacher.close_ticket(old_ticket)
```

If the cold location later receives different content, the switched ticket
still reads the exact cold generation recorded at handover time, because each
generation is preserved separately.

## Cleanup

`#cleanup_migration` deletes the hot generation only when no ticket still reads
it and the recorded cold generation is still present. Existence is checked
through the generation index, so stored bodies are never reopened. A retained
cleanup can be re-evaluated and later complete; a completed cleanup is reopened
as-is.

```rb
cleanup = Shrine::Attacher.cleanup_migration(migration)
cleanup.status                 #=> :retained
cleanup.protected_generations  #=> [1]
cleanup.read_generations       #=> []

Shrine::Attacher.close_ticket(old_ticket)
Shrine::Attacher.cleanup_migration(migration).status #=> :completed
```

`#migration_report` gives a reopenable inventory of every migration, its
tickets and whether the cold generation is still live, without reopening any
stored body.

[migration]: https://github.com/shrinerb/shrine/blob/master/lib/shrine/plugins/migration.rb
[reclaim]: https://shrinerb.com/docs/plugins/reclaim
[versioned]: https://shrinerb.com/docs/storage/versioned
