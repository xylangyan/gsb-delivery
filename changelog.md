# CHANGELOG

## Unreleased

### Added

- Add the ability to set Content-ID header for ParamPart [#62](https://github.com/socketry/multipart-post/pull/62)
- Allow mixed key types for parts headers [#79](https://github.com/socketry/multipart-post/pull/79)
- Add `Multipart::Post::Preflight` for batch-wide boundary checking, local spooling of single-read sources, and minimal adjacent volume planning.
- Add `Multipart::Post::UploadSession` for receipt-tracked, idempotent volume uploads with reconnect checks, plus `Multipart::Post::LoopbackReceiver` as a local HTTP stand-in.

### Changed

- Refactor `Parts` into a `Multipart::Post` namespace  [#65](https://github.com/socketry/multipart-post/pull/65)
- Use mutable strings where needed [#70](https://github.com/socketry/multipart-post/pull/70)
- Use `frozen_string_literal` everywhere [#78](https://github.com/socketry/multipart-post/pull/78)
