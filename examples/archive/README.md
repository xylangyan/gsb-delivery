# Reopening the Handed-Over Classification Books

This directory is the worked scenario for the multi-book archive workflow
implemented in [`lib/mime/types/books.rb`](../../lib/mime/types/books.rb). It
mirrors the archive task: several attachment classification books (分类册)
handed over by different counters (柜口) are reopened from one archive.

## Scenario

The fixture books live in [`../../test/fixture/books`](../../test/fixture/books)
so the same data is exercised by `test/test_mime_books.rb`:

- `counter-west.json` — counter `west`: defines `application/x-gsb-shared`
  (`shr`) and a registered, complete `application/x-gsb-bundle` (`bpk`,
  preferred extension `bpk`), plus `application/x-gsb-west` (`westcat`).
- `counter-east.json` — counter `east`: carries the **identical**
  `application/x-gsb-shared` record (a genuinely shared physical definition),
  but a different state of `application/x-gsb-bundle` (`bpk` plus `bp2`,
  unregistered, preferred extension `bp2`), plus `application/x-gsb-east`
  (`eastcat`).
- `ledger-new.json` — one independent category added later to the long ledger
  (`application/x-gsb-ledger-new`, extension `newcat`).
- `receipts/receipt-common.json` — historical actions with unique or
  evidenced-shared attribution.
- `receipts/receipt-ambiguous.json` — a receipt that only records the returned
  label `application/x-gsb-bundle` for `bpk`; both counters reproduce it from
  their own classification, but with different definition states.
- `receipts/receipt-incompatible.json` — records `application/x-gsb-ghost` for
  `ghostcat`, which no opened book can reproduce.

## Domain mapping

| Archive concept | Implementation |
| --- | --- |
| Classification book / 分类册 | `MIME::Types::Book` (JSON/YAML source, ordered `Entry` occurrences) |
| Occurrence number / 原发生号 | `MIME::Types::Book::Entry#number` (1-based position in the book) |
| Each book's own lookup state / 各册查阅状态 | `Book#type_for`, `Book#[]`, `Entry#state`, `Entry#local_attributes` |
| Counter / 柜口 | `Book#id` (for example `west`, `east`) and receipt provenance refs |
| Archive opened from one file set / 同一份档案打开多册 | `MIME::Types::Archive` (`Archive.open(dir)` or `Archive.new(books:)`) |
| Shared physical definition stored once / 共用实物定义只存一份 | canonical fingerprint map in `Archive`; identical records share one `MIME::Type` in the merged registry; `Archive#shared_definitions` |
| Normal counter query / 柜台查询 | `Archive#type_for` / `Archive#[]` (priority sorted, all books indexed) |
| Preferred media type / 首选媒体类型 | `Archive#preferred(filename)` (deterministic across book order) |
| Work receipt / 工作回执 | `MIME::Types::Receipt` with query/open/category entries, provenance, and `stats` read/issue burden |
| Cross-check original action vs current book / 来回核对 | `Receipt#verify(archive)` / `Archive#cross_check` (replay and diff) |
| Historical receipt without counter / 原回执未写清柜口 | `MIME::Types::Reconciler` candidate attribution per recorded action |
| Evidenced common history / 有证的共同历史 | `MIME::Types::Succession::Adopted` |
| Two complete reopenable different results / 两份完整可重开结果 | `MIME::Types::Succession::Ambiguous` with exactly two `Alternative`s; `Alternative#write_to` writes complete catalog JSON |
| No compatible succession / 没有可兼容接班方式 | `MIME::Types::Succession::Incompatible` (or `Succession::IncompatibleHistory` from `Reconciler#reconcile!`) |
| Long ledger incremental intake / 长账新增独立类别 | `MIME::Types::Ledger` (verified sources cached; manifest of fingerprints) |
| Read and issue burden review / 读取和出件负担复查 | `Receipt#stats` and each `open` entry's `io` (`path`, `bytes`, `reads`, `records`) |

## Replay the demo

From the repository root:

```sh
ruby bin/mime-archive demo
```

The demo writes self-contained JSON artifacts to `examples/archive/out/`:

- `work-receipt.json` — every query/intake/open action with results and
  provenance; `work-verification.json` shows the replay check against the
  current books.
- `succession-common.json` — the `adopted` successor with the canonical
  archive and per-action evidence.
- `succession-ambiguous.json` — the `ambiguous` outcome containing both
  complete alternative catalogs.
- `alternatives/alternative-west.json` and `alternative-east.json` — the two
  complete reopenable books; reopening each and querying `bpk` yields the
  different preferred states (`registered=true`, extensions `["bpk"]`,
  preferred `bpk` for west; `registered=false`, extensions `["bpk","bp2"]`,
  preferred `bp2` for east).
- `succession-incompatible.json` — the explicit incompatibility reasons.

Other entry points:

```sh
ruby bin/mime-archive query test/fixture/books bpk
ruby bin/mime-archive reconcile \
  test/fixture/books/receipts/receipt-ambiguous.json \
  test/fixture/books/counter-west.json \
  test/fixture/books/counter-east.json --out /tmp/alternatives
```

## Programmatic use

```ruby
require "mime/types"

books = [
  MIME::Types::Book.load("test/fixture/books/counter-west.json", id: "west"),
  MIME::Types::Book.load("test/fixture/books/counter-east.json", id: "east")
]

archive = MIME::Types::Archive.new(books: books)
archive.type_for("bpk")                 # deterministic merged ordering

outcome = MIME::Types::Reconciler.reconcile(
  books: books,
  receipt: "test/fixture/books/receipts/receipt-ambiguous.json"
)
outcome.status                          # => "ambiguous"
outcome.alternatives.size               # => 2
```

The behavior is fully specified by `test/test_mime_books.rb`; run the whole
suite with:

```sh
ruby -Ilib:test:. -rminitest/autorun test/test_mime_books.rb
```
