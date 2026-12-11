# Release Rulebook Workflow (`PublicSuffix::Release`)

This subsystem implements the offline suffix-rulebook release described by the
gateway rollout scenario:

- one finished **real PSL-format file** is reopened by both gateway reading
  mouths — the public/ICANN mouth (`private_domains: false`) and the
  public-plus-private-hosting mouth (`private_domains: true`);
- only **approved source rules** are kept, each with its own issuance cost;
- the selected book is the **minimum-total-cost jointly-consistent** rule set
  for every signed-off host under both calibers;
- every pre-release host gets a receipt with the suffix actually read, the
  registrable domain and registrability — rejection rows are preserved;
- receipts are reconciled row-by-row against the sign-off; a joint failure
  reports the stuck host plus the related source rules;
- the full month-end scale (10k+ rules, 20k+ hosts, both calibers) completes
  in a few seconds (well under the 30 s budget).

The production `data/list.txt` (the old book) is never modified; the new book is
written to the release output directory.

## CLI

The executable is `bin/rulebook-release` (alias `bin/release`). It only needs
the Ruby standard library and this gem.

```bash
# Full round: plan -> write rulebook.txt -> reopen with both mouths -> reconcile
bin/rulebook-release run \
  --rules rules.json \
  --signoff signoff.json \
  --batch hosts.txt \
  --out build/release

# Plan and emit the minimum-cost selection + book (no batch)
bin/rulebook-release plan --rules rules.json --signoff signoff.json --out build/plan

# Gateway pre-release receipts from an already finished book
bin/rulebook-release receipts --book build/release/rulebook.txt \
  --hosts hosts.txt --caliber both --format jsonl --out receipts.jsonl

# Reconcile an existing book against a sign-off
bin/rulebook-release reconcile --book build/release/rulebook.txt --signoff signoff.json

# Built-in month-end scale scenario derived from data/list.txt
bin/rulebook-release demo --out build/demo

# Every command accepts --help; `run` also accepts --scenario scenario.json
# (an envelope containing rules/signoff/batch) and --json for machine output.
```

Exit codes: `0` the release/reconciliation passed; `1` the plan is infeasible or
rows disagree after reopening (failure artifacts are still written); `2` usage
or input error.

With no input flags, the tool auto-discovers `rules`/`signoff`/`batch` files
from `task/`, `scenario/`, `fixtures/`, `data/release/`, `release/`, the
workspace root and `GSB_RELEASE_RULES` / `GSB_RELEASE_SIGNOFF` /
`GSB_RELEASE_BATCH`, plus a content-shape scan of the workspace.

## Input formats

All record inputs accept JSON arrays, JSON Lines, CSV (header row) and, for
rules, PSL-style text. Field names accept the scenario vocabulary and common
aliases (string or symbol keys).

### Rules (`rules.json`)

```json
[
  {"id": "uk-co", "rule": "co.uk", "section": "public", "cost": 3,
   "approved": true, "source": "icann:uk"},
  {"id": "wc-ck", "rule": "*.ck", "section": "public", "cost": 1},
  {"id": "ex-www-ck", "rule": "!www.ck", "section": "public", "cost": 5},
  {"id": "blogspot-wc", "rule": "*.blogspot.com", "section": "private",
   "cost": 4, "source": "hosting-x"},
  {"id": "cut", "rule": "old.example", "section": "public", "cost": 1,
   "approved": false}
]
```

- `rule`/`pattern`/`text`: PSL rule text (`normal`, `*wildcard`, `!exception`).
- `section`/`caliber`/`scope`: `public`/`icann` (gateway A) or
  `private`/`internal`/`hosting` (gateway B).
- `cost`/`fee`/`price`: non-negative number or numeric string; total cost is
  the sum of selected rules (a shared rule is paid once).
- `approved` defaults to `true`; `false` records are excluded from the book.
- `source`/`origin`/`region` is carried into failure diagnostics.

PSL-text rule files may use the section markers
`// ===BEGIN ICANN DOMAINS===` / `// ===BEGIN PRIVATE DOMAINS===` and optional
tab-separated `cost` and `section` columns.

### Sign-off (`signoff.json`)

```json
[
  {"host": "www.ck", "caliber": "public", "suffix": "ck",
   "domain": "www.ck", "registrable": true},
  {"host": "test.ck", "caliber": "public", "suffix": "test.ck",
   "domain": null, "registrable": false},
  {"host": "internal.x", "caliber": "private", "suffix": "*.hoster.test",
   "domain": "internal.hoster.test", "registrable": true},
  {"host": "a.example", "caliber": "both", "suffix": "example",
   "domain": "a.example", "registrable": true}
]
```

`caliber: "both"` expands to one row per reading mouth. `domain` may be `null`
for the non-registrable results that must keep their rejection. Comparison is
on `registrable`, normalized `domain` and (when supplied) exact `suffix`.

### Batch (`hosts.txt` or `batch.json`)

One host per line (comments starting with `//` are skipped), or a JSON array of
strings / `{"host": ...}` records. Names are echoed verbatim in `name`/
`raw_host`; matching uses the same normalization as `PublicSuffix`
(strip, trailing dot, lowercase).

## Outputs (`--out`)

- `rulebook.txt` — the single reopenable finished book with ICANN and PRIVATE
  section markers, containing exactly the selected approved rules.
- `selection.json` — feasibility, `total_cost`/`minimum_cost`, selected rule
  ids and full records, component/solver statistics.
- `receipts.jsonl` — one receipt per expanded sign-off row (the reconciliation
  receipts).
- `batch-receipts.jsonl` — one receipt per batch host × caliber.
- `reconciliation.json` — per-row expected/actual comparison, differences,
  matched counts and `stuck_hosts` with `related_rules` (id, pattern, section,
  source, cost and solo outcome).
- On failure: `failure-report.json` and `failure-rulebook.txt` (the full
  approved pool used by the diagnostic gate), plus the same receipt files.

Receipt fields include `host`, `name`/`raw_host`, `caliber`, `suffix`
(= the effective suffix actually read; for a wildcard boundary the resolved
suffix is the host itself), `domain`/`registrable_domain`, `registrable`,
`status` (`registrable`/`not_registrable`/`invalid`), `rule` (the raw rule
text read, e.g. `*.ck` or `!www.ck`), `rule_kind`, `rule_id` and `source`.

## Library API

```ruby
require "public_suffix"

rules = [
  { id: "w", rule: "*.ck", section: "public", cost: 1 },
  { id: "e", rule: "!www.ck", section: "public", cost: 5 }
]
signoff = [
  { host: "test.ck", suffix: "test.ck", domain: nil, registrable: false },
  { host: "www.ck", suffix: "ck", domain: "www.ck", registrable: true }
]

# Full pipeline with artifacts
result = PublicSuffix::Release.run(rules: rules, signoff: signoff,
                                  batch: ["www.ck"], out_dir: "build")
result.success          # => true
result.plan.total_cost  # => 6
result.plan.selected_ids # => ["w", "e"]
result.report.matched_count # => 2

# Planning only (exact minimum-cost selection)
plan = PublicSuffix::Release.plan(rules: rules, signoff: signoff)

# Receipts from any finished file or content, both calibers
receipts = PublicSuffix::Release.receipts("build/rulebook.txt", ["www.ck"], caliber: :both)

# Reconcile an existing book
report = PublicSuffix::Release.reconcile("build/rulebook.txt", signoff)
report.passed?
```

Lower-level pieces: `PublicSuffix::Release::Planner`,
`MinimumCostSolver`, `Classifier`/`Reader` (`.from_file` / `.from_content` /
`.both_from_file`), `Rulebook`, `BookWriter`, `Reconciler`, `Report`,
`ReleaseIO` and `CLI`.

## How the minimum-cost result is computed

1. Approved rules become `RuleSpec`s; each caliber builds a label-suffix index
   that walks the host suffixes exactly like `PublicSuffix::List#select`
   (right-most labels upward, hash lookup per suffix).
2. For every sign-off row the planner lists all matching rules in PSL
   precedence (exception short-circuit; otherwise greatest rule length with
   the gem's deeper-tie behaviour) and computes the receipt each candidate
   would produce alone, plus the implicit `*` default. The acceptable winners
   are those whose receipt equals the signed expectation.
3. The joint problem is a minimum-cost ordered-priority constraint system:
   choose rules so the highest-precedence selected matcher for every row is an
   acceptable winner (or the default). Rules that are never an acceptable
   winner are never selected in an optimum (non-negative costs).
4. The constraint graph splits into independent components connected by shared
   decision variables (a rule that witnesses one row and blocks another is
   shared, including across the two calibers). Each component is solved
   exactly by propagation of forced include/exclude commitments plus
   branch-and-bound over the tightest open row, with monotone cost pruning.
   Randomized small instances are checked against an exhaustive gem-backed
   subset oracle in `test/unit/release/solver_test.rb`.
5. The selected rules are rendered to one PSL file and the final verdict is
   always produced by reopening that file through the real
   `PublicSuffix::List.parse(..., private_domains:)` mouths; the reconciler is
   the authoritative line-by-line gate. Model-vs-gem equivalence is checked
   against the bundled PSL corpus and generated overlaps in
   `test/unit/release/reader_test.rb`.

## Tests

```bash
bundle exec ruby -Ilib -Itest test/unit/release/model_test.rb
bundle exec ruby -Ilib -Itest test/unit/release/reader_test.rb
bundle exec ruby -Ilib -Itest test/unit/release/solver_test.rb
bundle exec ruby -Ilib -Itest test/release_workflow_test.rb
# or run every file:
for f in $(find test -name '*_test.rb' | sort); do bundle exec ruby -Ilib -Itest "$f"; done
```

The workflow test includes the full month-end scenario
(`PublicSuffix::Release::Demo.build_scenario`, ~10.5k source rules, ~20.5k
sign-off rows, ~30k batch hosts) and asserts the round finishes in under
30 seconds with every row matched.
