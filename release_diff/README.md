# Pre-release HOCON collection-list comparison

Reusable harness for comparing the old and new HOCON layouts against the two
small repos (`alpha`, `bravo`) before the release. It replays every legal
environment through the **native ruby-hocon parser** in a clean subprocess,
records the real collection list per repo, and locates the first difference
and the minimum-deviation trigger.

## What changed between the configs

`old.conf` and `new.conf` are byte-identical except for the order of the two
optional override lines inside each repo's `selection` block:

- old: `source = base`, then optional `${?...PRIMARY_SOURCE}`, then optional
  `${?...SECONDARY_SOURCE}` (PRIMARY layer attached first, SECONDARY on top).
- new: the same two optional layers with SECONDARY first, PRIMARY on top.

Consequences, verified against the native parser:

- neither override open, or only one open: old and new resolve identically;
- both approvals open with different sources: the last attached layer wins,
  so the selected source flips between the two configs.

The ~35 `collector.*` settings, includes, approval gates and `paths` lines
are identical text, so they cannot create an old/new difference. The static
check proves this instead of re-running the full project grid per scenario.

## Unset vs empty string

ruby-hocon snapshots `ENV` when the library is required
(`Hocon::Impl::ConfigImpl`). To model a genuinely unset variable, every
scenario runs in a fresh subprocess spawned with the variable removed
(spawn `nil` semantics); `VAR=""` is a separate, present assignment. The
worker records both states explicitly, e.g. unset keeps `source = "base"`
while `VAR=""` overrides it to `""`.

## Native parser honesty

Each resolved source name points at a repo file under `repos/<repo>/sources/`,
which the worker opens with the native parser and records as either
`{"ok" => value}` or `{"error" => {class, message}}`. This deliberately does
not equate:

- `primary.json` containing an empty list `{"items": []}` (parses), and
- `secondary.json` containing a bare root `[]`
  (`ConfigWrongTypeError: has type LIST rather than object at file root`).

The text of both looks "empty", but only one is a parseable value. The same
record separates malformed JSON (`ConfigParseError`) and unknown extensions
(`.txt`, no native syntax).

The `paths += ${?VAR}` lines use the library's `+=` expansion
(`${?paths}` plus the new element). When the optional layer is absent the
previous assignment visible at the root is retained; when present it appends.

## Legal environments and approval filtering

`env_contract.yml` is the single source of truth: variables, their allowed
values (`~` = unset, `""` = empty string, plus concrete values), and the
approval dependency. A non-empty `*_SOURCE` is only legal with its matching
`*_APPROVED` gate set to `"true"`; unset/empty overrides need no approval.
Non-compliant combinations are dropped before any replay (432 raw -> 243
legal per repo, 189 filtered).

## Running

```sh
# full comparison across both repos; writes scenarios/report.{json,md}
ruby -I<workspace>/lib release_diff/tools/replay.rb

# one repo only
ruby -I<workspace>/lib release_diff/tools/replay.rb --repo alpha
```

The pinned invariants also run under the repo's rspec:

```sh
rspec spec/unit/release_diff/replay_spec.rb
```

## Layout

- `old.conf`, `new.conf` - the two layouts under comparison.
- `env_contract.yml` - allowed values, approval rules, native file probes.
- `repos/<repo>/` - catalog (`*.json`), HOCON metrics, manifests (wrapped
  empty list, bare root list, malformed JSON, unknown extension) and the
  selectable `sources/{base,primary,secondary}.json`.
- `tools/worker.rb` - one-scenario native parser subprocess.
- `tools/replay.rb` - grid expansion, approval filter, static equivalence,
  subprocess orchestration, divergence/minimum-deviation analysis, reports.
- `scenarios/report.{json,md}` - generated evidence (regenerated each run).

## Current findings

- 162 scenarios replayed across the two repos; 18 diverge, all on the
  swapped override ordering.
- First difference in replay order and the overall minimum-deviation
  trigger both need 3 settings away from defaults; the canonical
  both-approved/different-source trigger needs 4 (both gates plus both
  distinct sources).
- In `alpha`, the canonical divergence is the empty-list trap: old selects
  the bare-root-`[]` source (native error) while new selects the
  object-wrapped empty list (parses to `items: []`).
- `bravo` selects different concrete checkpoint lists instead.
- The equivalence-only `*_EXTRA_PATH` variable stays old==new across every
  allowed value, in the baseline and inside the minimum divergent env.
