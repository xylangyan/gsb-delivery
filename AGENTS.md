# AGENTS.md

This workspace is the `fiber-storage` gem snapshot plus the `shift-check`
reconciliation subsystem added for GSB1109-PERSONAL-62456.

## What to run

- Reproducible verification entry point: `bin/shift-check` (stdlib-only Ruby).
  - Demo case (story-complete fixture): `examples/handover-case/`
  - Default output root: `out/`
  - `ruby bin/shift-check run` — original layer reconciliation
  - `ruby bin/shift-check run --layer revision:CORR-1` — correction layer
  - `ruby bin/shift-check runs`, `... batches --case examples/handover-case`,
    `... show --layer original --format md`, `... diff`
- Tests (RSpec is installed under `.gems` via `.gsb/Gemfile`):
  - `bundle exec rspec` — new `spec/shift_check` suite (30 examples)
  - `bundle exec rspec test/fiber/storage.rb` — seeded gem tests (8 examples)
- Ruby on this machine: `/Users/guo/.local/share/mise/installs/ruby/4.0.7/bin/ruby`
  (Ruby 4.0.7, native Fiber storage; the `lib/fiber/storage.rb` shim is loaded by
  `shift_check` for older-Ruby compatibility).

## Layout of the added subsystem

- `lib/shift_check/` — `case.rb` (contract/validation), `replay.rb` (real Fiber
  replay + provenance), `reconciler.rb` (CSP enumeration, verification,
  formal/witness/conflict classification), `runner.rb` (cache/layers/diff),
  `store.rb` (artifacts + Chinese Markdown report), `cli.rb`.
- `examples/handover-case/` — the case bundle described in
  `docs/shift-check.md` (data contract and expected conclusions).
- `spec/shift_check/` — behavior locks, including review-order independence and
  batch cache accounting.
- `out/` — generated current-machine results (regenerable; not source).

## Conventions

- New Ruby files use tab indentation, `# frozen_string_literal: true`, double
  quotes, and only the Ruby standard library (note: `csv` is not a default gem
  on Ruby 4, so CSV output is hand-rolled in `Store`).
- The reconciliation never reads prior `out/` conclusions as replay input; each
  run rebuilds from the case bundle plus the selected correction layer.
- Do not commit or push unless explicitly asked.
