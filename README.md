<!--- This file is synced from hanakai-rb/repo-sync -->

[actions]: https://github.com/dry-rb/dry-transformer/actions
[chat]: https://discord.gg/naQApPAsZB
[forum]: https://discourse.hanakai.org
[rubygem]: https://rubygems.org/gems/dry-transformer

# dry-transformer [![Gem Version](https://badge.fury.io/rb/dry-transformer.svg)][rubygem] [![CI Status](https://github.com/dry-rb/dry-transformer/workflows/CI/badge.svg)][actions]

[![Forum](https://img.shields.io/badge/Forum-dc360f?logo=discourse&logoColor=white)][forum]
[![Chat](https://img.shields.io/badge/Chat-717cf8?logo=discord&logoColor=white)][chat]

## Links

- [User documentation](https://dry-rb.org/gems/dry-transformer)
- [API documentation](http://rubydoc.info/gems/dry-transformer)
- [Forum](https://discourse.dry-rb.org)

## Reopenable recipes

A recipe is a writable description of a pipeline built from a local registry of
concrete, versioned implementations. It stores only stable identities
(`warehouse`/`name`/`version`) and ordinary values - never procs - and reopens
against the same registry in another process.

```ruby
registry = Dry::Transformer::ImplementationRegistry.new
registry.register(warehouse: "east", name: "rate", version: 1, fn: ->(x) { x + 1 })
registry.register(warehouse: "west", name: "rate", version: 1, fn: ->(x) { 2 * x })
registry.register(warehouse: "west", name: "rate", version: 2, fn: ->(x) { x + 3 })

east = registry.function("east", "rate", 1)
west = registry.function("west", "rate", 1)

recipe = Dry::Transformer.recipe(east >> west)
recipe.save("pipeline.json")

opened = Dry::Transformer::Recipe.load("pipeline.json").reopen(registry)
opened.run(3).output    # => 8 (east v1: 3 + 1, then west v1: 2 * 4)
opened.run(3).calls     # => each actual usage and its version

# Switch exactly one usage, and only within the approved list
revised = recipe.revise("u1", approve: [["west", "rate", 2]])
revised.reopen(registry).run(3).output # => 7 (east v1: 3 + 1, then west v2: 4 + 3)
```

Reopening fails with `Dry::Transformer::MissingImplementationError` naming the
usage when an exact version is absent; a same-named current version is never
substituted.

## License

See `LICENSE` file.

