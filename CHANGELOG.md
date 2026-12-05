# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Break Versioning](https://www.taoensso.com/break-versioning).

## [Unreleased]

### Added

- `Dry::Transformer::Implementation` and `Dry::Transformer::ImplementationRegistry`
  provide a local registry of concrete, versioned transformation implementations,
  keyed by the exact `warehouse`/`name`/`version` identity.

- `Dry::Transformer::Recipe` builds a writable, reopenable description of a
  pipeline constructed from registered implementations. Recipes store only
  stable identities and ordinary values, never procs, and reopen against the
  same registry in another process.

- `Dry::Transformer::Recipe#revise` switches a single named usage to an approved
  version while leaving every other usage untouched, even when they shared the
  same function object.

## [1.1.0] - unreleased

### Added

- Fixed using `prefix` option in `Dry::Transformer::HashTransformations.unwrap` in DSL (@flash-gordon)


## [1.0.1] - 2022-11-23


### Fixed

- Auto-loading issues for array transformations (@flash-gordon)


[Compare v1.0.0...v1.0.1](https://github.com/dry-rb/dry-transformer/compare/v1.0.0...v1.0.1)

## [1.0.0] - 2022-11-20


### Changed

- Use Zeitwerk to auto-load the gem (via #14) (@solnic)
- Dropped dependency on dry-core (via #14) (@solnic)

[Compare v0.1.1...v1.0.0](https://github.com/dry-rb/dry-transformer/compare/v0.1.1...v1.0.0)

## [0.1.1] - 2020-01-14


### Fixed

- Fixed Dry::Transformer::HashTransformations.unwrap when hash contains root key (@AMHOL)


[Compare v0.1.0...v0.1.1](https://github.com/dry-rb/dry-transformer/compare/v0.1.0...v0.1.1)

## [0.1.0] - 2019-12-28

Initial port of the [transproc](https://github.com/solnic/transproc) gem.
