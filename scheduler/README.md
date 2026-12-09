# scheduler — 排程服务 (scheduling service over sparse legacy records)

Built on top of `parsedatetime`.  All human-entered dates (开工日, 重起单,
纸回执, 查询日期) are parsed through `parsedatetime.Calendar`, matching the
two legacy batch processes.

## Spec mapping

| 规格 | 实现 |
| --- | --- |
| 排程服务只剩开工日、月间隔、正式重起单和零星纸回执 | `SchedulingService.add_plan(start, interval_months)`, `apply_restart`, `add_receipt` — the only record types |
| 两种旧批处理都用 parsedatetime，一种认被夹短后的实际月底，另一种认本段起点 | `scheduler/calendar_rules.py`: `CLAMPED` (rolling from the clamped actual month-end) vs `ANCHOR` (every period from the segment start); `scheduler/parsing.py` parses via parsedatetime |
| 一张计划全程只认一种旧口径 | `Plan.convention` is fixed at `add_plan` and shared by all restart segments |
| 两张同日匿名票分别都能对上计划，合看却在争同一真实期次 | anonymous slips + candidate plans form a bipartite graph; joint injection is required, otherwise a `contention` conflict is reported (`tests/TestScheduler.py::testReceipts::test_anonymous_contention_over_one_real_period`) |
| 一个晚到的重起单还曾改错已发布的历史查询 | issued `QueryResult`s are immutable; `apply_restart` never touches them, only marks them `superseded` (`issued_status`, `affected_issued`); `get_issued` returns the original bytes of history |
| 指定日期的查询给全批最少/最多到期数和每种真实归属 | `query(date)` → `min_due`/`max_due` over all consistent readings, plus per-component `solutions` (convention assignment + receipt attribution) |
| 矛盾时能查到原纸签和受影响计划 | every conflict carries `receipts` (原纸签) and `plans` (受影响计划) |
| 闰年 | leap-safe month arithmetic (`2020-02-29` real, `2019-02-29` impossible), cross-checked against `datetime` |
| 后段同日却前段不同 | restart segments regenerate both conventions from the new start (later segments agree, earlier differ) — `test_later_segment_same_day_earlier_segment_differs` |
| 具名签和缺失签都应有各自依据 | `evidence` entries of kinds `named`, `missing`, `missing_slip`, `anonymous`, each with a `basis` string; named slips also pin feasible conventions |
| 过去签发的结果仍可查 | `get_issued(issue_id)` archive, never mutated |
| 十万份计划、二十张更正、读取量 < 全档回放 1/5、峰值 ≤ 96 MiB | incremental month-bucketed packed indexes (`_due`/`_maybe`); a correction re-reads only the affected plan; `tests/TestSchedulerPerf.py` measures 100k plans x 10–40 years, 20 corrections on 5 overlapping plans |

## Query semantics

`query(date)` counts, across the whole batch, plans whose period falls due
on that date:

- plans with a recorded convention contribute a deterministic count;
- plans without one contribute a range — `min_due`/`max_due` are the
  batch-wide attainable bounds over every consistent combination of
  convention assignments and anonymous-slip attributions;
- anonymous slips are attributed inside connected components of the
  eligibility graph (a slip matches a plan when its date is a due date of
  that plan and the period is not already settled by a named slip); each
  consistent solution is one 真实归属;
- components with no consistent solution surface conflicts:
  `contention` (slips outnumber real periods), `unattributable`,
  `inconsistent`, plus plan-level `named_mismatch` anomalies.

## Performance notes

- Due-date index: per absolute month, a lazily-sorted `array('i')` of
  packed ints (`day<<17|pid` for known plans, `day<<18|pid<<1|conv` for
  uncertain ones) — 4 bytes per period, ~72 MiB live for 100k plans.
- `apply_restart` un-indexes and re-indexes only the affected plan
  (one plan read), so 20 corrections cost ~40 plan reads vs
  2,000,000 for per-correction full replay (measured in the perf test).
- `stats['plan_reads']` audits schedule-record reads.

## Layout

- `scheduler/calendar_rules.py` — the two legacy month conventions,
  clamped month arithmetic, fast due-date checks (cross-checked against a
  naive generator).
- `scheduler/parsing.py` — parsedatetime-based date parsing.
- `scheduler/service.py` — records, indexes, attribution matching,
  queries, issued-result archive.
- `tests/TestScheduler.py` — behavior tests per spec sentence.
- `tests/TestSchedulerPerf.py` — the 100k-plan / 20-correction workload.
