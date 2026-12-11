# duty_rollover — Radicale 滚动窗口值班表取舍方案的可执行核验

本目录是 GSB1109-PERSONAL-63314 的交付物：一份可在 Radicale 现有 CalDAV
端点上核对的滚动周值班同步/对账方案，以及一套对真实 Radicale WSGI 应用
端到端跑通的剧情验证。

## 阅读顺序

1. [`SCHEME.md`](SCHEME.md) — 中文方案正文：三种“空”的区分、端点事实、
   证据账本与状态决策表、请求次数上界、重开结果、curl 手工核对、需求对照。
2. [`out/VERIFICATION_REPORT.md`](out/VERIFICATION_REPORT.md) — 最近一次
   实测的 70 条断言结果、请求会计与逐请求流水（由脚本生成）。
3. [`out/evidence-store/reports/`](out/evidence-store/reports/) — 生成的
   `roster-W0.md`（旧周基线）、`roster-W1.md`（新周）、
   `roster-W2-partial.md`（超时对照）、`roster-W2.md`（缺口重开终版）。
4. [`out/evidence-store/ledger.json`](out/evidence-store/ledger.json) 与
   [`out/evidence-store/raw/`](out/evidence-store/raw/) — 证据账本和每个
   请求的原始 XML 响应。

## 复跑

在仓库根目录使用已有的 `.venv`（含 Radicale 可编辑安装、pytest、vobject）：

```sh
.venv/bin/python duty_rollover/verify_duty_rollover.py
```

成功标志：

```text
CHECKS: 70 passed, 0 failed
```

脚本会重建 `out/` 下的验证产物，启动真实 `radicale.app.Application`
（沙箱禁止 bind 时自动使用与 `radicale/tests/BaseTest` 相同的进程内 WSGI
传输；允许监听端口时自动改用真实 HTTP），播种五个值班集合，依次执行
R0 基线 → M1/R1（例外跨周移动）→ M2/REOPEN-E（周一→周三 + 失效 token
重开）→ R2（空集 C + D 超时对照）→ R2-GAP（单窗缺口重取）→ 年度反模式
探针，并把双侧请求计数写入 `out/request-ledger.json`、
`out/server-calls.json`。

参考客户端 [`roster_plan.py`](roster_plan.py) 只依赖标准库与 vobject，
可作为调度侧实现蓝本；它不读取 Radicale 存储文件，所有结论都来自真实
端点响应与持久化证据。

## 不修改服务端

本目录全部是新增的客户端方案与验证脚本，没有改动 `radicale/` 包任何文件；
仓库工作树中只有未跟踪的 `duty_rollover/` 目录。
