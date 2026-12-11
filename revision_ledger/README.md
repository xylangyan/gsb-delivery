# revision_ledger

Receipt-backed, revision-aware reconciliation ledger for the
`GSB1109-PERSONAL-63327` scenario. It models three source originals with
different date states and fixes the old cleaning strategy that merged SQL
`NULL` with the MySQL zero date and resumed from the maximum business day.

## Story invariants

| Requirement from the prompt | Implementation |
| --- | --- |
| A's date is SQL `NULL` | `dates.parse_source_date(None)` -> `DateProvenance.SQL_NULL`; A is projected under `source_null_pending`, never dated or bucketed as "unknown" |
| B's date is the MySQL zero date `0000-00-00` | `parse_source_date("0000-00-00")` -> `DateProvenance.MYSQL_ZERO_DATE`; the raw token is stored and shown in history/old reports |
| B's larger source revision corrects the legal date to the 6th | `SourceRevision(key="B", revision=2, date_value="2026-12-06")` is appended; the newest revision projects B onto day `2026-12-06` |
| 6th and 7th each end with exactly one of A/B/C | `ReconciliationEngine.official_ledger(keys=["A","B","C"])` -> `by_day["2026-12-06"] == [B@2]`, `by_day["2026-12-07"] == [C@1]` |
| A stays explicitly source-NULL pending | `official_ledger()["source_null_pending"]` contains A with `raw_date is None` |
| Old reports still show B was originally zero; never rewrite it to SQL NULL | `source_version` is append-only; `old_report()` and `history("B")` retain `revision=1, date_kind=mysql_zero_date, date_raw="0000-00-00"`; the two provenance kinds are distinct |
| Resume position is checked against actual source revision receipts | `ReadReceipt` records exactly what each page returned; `ReconciliationEngine.reconcile_position()` trusts the checkpoint only when it matches the latest receipt, otherwise rebuilds the token from that receipt's `next_token` |
| A read that got only B's correction and not the next page is restart-safe | Each page applies rows in one SQLite transaction with `(scope, key, revision)` uniqueness and a `ledger_event` idempotency key; reopening resumes at the receipt's `next_token` |
| Reopen must not duplicate B | Replaying `B@2` returns `already_present`; `events_for_identity("originals", "B@2")` stays at one event |
| The same-day other row must not be skipped | The next page (`page-sibling`, row E dated the 6th) is fetched after reopen; E appears in the day-6 bucket |
| Two different revisions on one displayed date stay distinguishable and the confirmed edition is queryable | `version_confirmation` plus `confirmed_version(key)` resolves the confirmed revision; `versions_on_day(day)` returns every revision sharing the displayed date |
| The old max-business-day continuation was wrong | `engine.legacy_cleanse()` reproduces the merged `未知` bucket and `resume_business_day=2026-12-07`; `legacy_forward_cursor_skips_earlier_correction()` proves the day-6 correction is skipped by that cursor |

## Run the scenario

From the repository root (the `pymysql` virtualenv is enough; the package is
stdlib-only):

```sh
.venv/bin/python -m revision_ledger scenario \
  --workdir ./gsb63327-run
```

This writes `report.json` (every acceptance check plus full traces),
`old-report.json`, `story-ledger.sqlite` and `same-day-twins.sqlite` under the
work directory, and exits `0` only when all 15 checks pass. Without
`--workdir` a fresh `gsb1109-63327-*` temp directory is used and its path is
printed.

## Run the tests

```sh
.venv/bin/python -m pytest -q pymysql/tests/test_revision_ledger.py
```

The suite includes the PyMySQL converter cross-check
(`pymysql.converters.convert_date("0000-00-00")` returns the raw zero-date
string while SQL NULL arrives as `None`) and a subprocess run of the CLI.

## API sketch

```python
from revision_ledger import LedgerStore, ReconciliationEngine, ScriptedSource

store = LedgerStore("ledger.sqlite")          # or ":memory:"
engine = ReconciliationEngine(store, ScriptedSource(pages, scope="originals"))
engine.run(max_pages=1)                       # one read, e.g. B's correction
...
engine.resume()                               # reopen: receipt-backed continuation
engine.official_ledger(keys=["A", "B", "C"])  # day buckets + null pending
engine.history("B")                            # append-only raw version history
engine.confirmed_version("D")                  # which same-day twin is confirmed
```

## Module layout

- `dates.py` -- three-way date provenance (`sql_null` / `mysql_zero_date` /
  `valid_date` / `unparsed`) with raw-value retention.
- `model.py` -- `SourceRevision`, `Page`, `ReadReceipt`, `ResumePosition`,
  `OfficialItem`.
- `store.py` -- SQLite schema and transactions: append-only `source_version`,
  idempotent `ledger_event`, `read_receipt`, `resume_checkpoint`,
  `version_confirmation`.
- `source.py` -- `SourceReader` protocol, `paginate_revisions`, deterministic
  `ScriptedSource`.
- `engine.py` -- ingestion, receipt/checkpoint reconciliation, official
  projection, history and the legacy max-day cursor for the before/after
  comparison.
- `scenario.py` -- the canonical A/B/C + partial-restart + same-day-twin
  scenario and its acceptance checks.
- `cli.py` / `__main__.py` -- `python -m revision_ledger scenario`.
