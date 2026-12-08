# 历史回测复盘 (historical backtest reconciliation)

同一组 512 个两分钟策略信号窗和模拟成交，在两份交易日历下各自入账：

- `v1` 当时发布的交易时刻：09:30-16:00 连续会话，无午休、无提前收盘。
- `v2` 后来更正的记录：午休 12:00-13:00，另有 40 个 14:00 提前收盘日。
- `v2e` 更正版 + 一处影响午间的勘误：2016-07-01 起午休 11:30 开始。

日历跨 20 年（2006-01-02 至 2025-12-31，America/New_York，覆盖 2007
年夏令时起点变更）。流程：先回测 v1/v2 两版，再补午间勘误回测 v2e，
旧发布单 v1 照原样重开（结果与首次完全一致）。

## 复跑

在仓库根目录执行（依赖已装在 `.venv`）：

```bash
.venv/bin/python -m backtest.run_backtest run    # 回测 + 核验 + 写结果
.venv/bin/python -m backtest.run_backtest perf   # 查询耗时 / 峰值内存测量
```

`run` 若任一信号窗或成交与"相同版本、完整会话"的独立核验不一致，
或新版查询累计耗时未低于逐窗独立查询的一半，则以非零码退出。

## 产物 (`results/`)

- `signals.csv` — 512 个信号窗与模拟成交（seed=20261209，确定性生成）。
- `fills_<v1|v2|v2e>.csv` — 每笔成交的归属（交易日、两分钟栏、状态、报错）。
- `fills_v1_rerun.csv` — 旧发布单照原样重开的结果。
- `daily_<v1|v2|v2e>.csv` — 按交易日的成交数与累计结果。
- `reconciliation.csv` — 同一成交在三版下的归属对照与差异标记。
- `verification.csv` — 每个信号窗/成交与完整会话独立核验的比对。
- `performance.csv` — 5/10/20 年档下逐窗独立查询 vs 新版查询的
  累计耗时与峰值内存。
- `report.md` — 汇总报告（`run` 同时打印到终端）。

## 实现要点

- 新版查询引擎 (`engine.FastEngine`) 只读会话日程表（开收盘、午休
  边界），按算术解析信号窗与成交归属，从不物化整个档期的分钟周期栏，
  因此峰值内存不随没用到的周期栏数增长。
- 基线 (`engine.BaselineEngine`) 逐窗调用
  `ExchangeCalendar.minutes_in_range`，首次调用即物化整个 20 年
  分钟索引——这正是旧回测"查短窗却生成整个档期周期栏"的来源。
- 独立核验 (`verify`) 对每个信号窗生成完整会话分钟
  (`session_minutes`)、完整会话两分钟周期栏 (`trading_index`)，
  并用 `minutes_window` 的真实越界报错逐字比对边界错误。
