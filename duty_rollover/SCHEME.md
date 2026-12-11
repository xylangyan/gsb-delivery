# 滚动窗口下周值班表：Radicale 现有端点取舍方案

任务号：GSB1109-PERSONAL-63314
验证日期：2026-12-12（周六）
验证对象：本仓库 Radicale（工作区即服务端源码，`.venv` 可直接运行）
配套可执行验证：[`verify_duty_rollover.py`](verify_duty_rollover.py)（70 项断言全过）、参考客户端 [`roster_plan.py`](roster_plan.py)、实测报告 [`out/VERIFICATION_REPORT.md`](out/VERIFICATION_REPORT.md)、证据账本 [`out/evidence-store/ledger.json`](out/evidence-store/ledger.json)

---

## 1. 结论（先给取舍）

三种“空”是三种不同的端点事实，**不能用同一个空回应下“没班”的结论**：

| 叙事情况 | 典型回应 | 它真正证明什么 | 正确处置 |
|---|---|---|---|
| A. 固定重复班原件没改，滚到新周有真实发生 | `sync-collection` 用当前 token 返回空增量（只有 `<D:sync-token>`）；但对新周窄窗的 `calendar-query` 返回展开实例 | 资源版本没变；**窗口发生**要靠按时间窗展开 | 仍必须对新窗发一次窄 `calendar-query`；sync 空增量只用于沿用旧证据 |
| B. 另一班单次例外移出本周、移入下周 | `sync-collection` 增量点名被改 href（+新 token）；新窗 query 查到移来的例外 | 某个资源正文变了；变化落在哪个窗口要靠窗口查询/证据对账 | 按 delta 精确补查“该 href 曾出现的旧窗”+新窗；旧周报告作为已发布历史件冻结 |
| C. 再下一周确实没班的集合，sync 也什么都没说 | 当前 token 的 sync 空增量；该窗 `calendar-query` 返回 HTTP 207 且 `<D:multistatus/>` 零 response | sync 空只证明“无资源变更”；**207 空 multistatus 才证明“服务端已对该精确窗口求值、零实例”** | 把 207 空响应连同请求范围、哈希记入账本，标 `CONFIRMED-EMPTY` |
| 对照 X. 一处超时 | 传输层失败/无响应（本验证注入 `socket.timeout`） | 该范围**未查明** | 标 `UNVERIFIED` 缺口，**绝不记零**；其余已证实集合照常出表；随后只重取这一个窄窗 |
| 对照 Y. 例外周一→周三，客户端旧周缓存+变更编号失效 | `sync-collection` 带旧 token → **HTTP 403 + `<D:valid-sync-token/>`** | 游标状态已不可用（过期/缓存损坏/被清理） | 只对**该集合**重开：空 token bootstrap 重建游标与成员清单，再重扫其依赖的窄窗；其他集合上一版与相邻已确认窗原样保留 |

核心取舍一句话：**`sync-collection` 是“资源版本闸门”，`calendar-query` 的窄时间窗才是“值班覆盖依据”；证据按 `(集合, 窗口)` 作用域存档，推进一周只新增一个 7 天窄窗，变更/失效/超时只触发缺口重取。**

---

## 2. 场景与时间窗（全部用 UTC 半开区间 `[start, end)`）

今天 2026-12-12（周六），按周一为周首：

| 窗口 | 区间 | 角色 |
|---|---|---|
| `W0` 旧周 | `2026-12-07T00:00:00Z` → `2026-12-14T00:00:00Z`（周一 12/07 至周日 12/13，“旧周日报”） | 客户端已缓存、要求保持可重读 |
| `W1` 新周 | `2026-12-14T00:00:00Z` → `2026-12-21T00:00:00Z`（12/14–12/20） | 本次要出的下周值班表 |
| `W2` 再下一周 | `2026-12-21T00:00:00Z` → `2026-12-28T00:00:00Z`（12/21–12/27） | 集合 C 确实无班；D 的超时对照发生在这一窗 |

五个在役值班集合（路径即 Radicale collection path，也是隔离边界）：

| 集合 | 数据 | 对应情节 |
|---|---|---|
| `/duty-fixed/`（A） | `fixed.ics`：UID `duty-fixed`，SUMMARY `值班`，`DTSTART:20260105T080000Z`，`RRULE:FREQ=WEEKLY;BYDAY=MO`，08:00–16:00；全程不改 | 情节 A；W1 真实发生 `2026-12-14 08:00` |
| `/duty-move/`（B） | `move.ics`：UID `duty-move`，SUMMARY `机动班`，`BYDAY=MO,WE` 09:00–10:00；R0 有覆盖实例 `RECURRENCE-ID:20261207T090000Z` 改到 `12-07 14:00`；M1 后改为 `RECURRENCE-ID:20261216T090000Z` + `DTSTART:20261216T140000Z`（移入 W1 周三） | 情节 B |
| `/duty-empty/`（C） | `old.ics`：单次 `历史班` 在 `2026-12-09 09:00`（W0）；W1/W2 无任何实例 | 情节 C |
| `/duty-timeout/`（D） | `check.ics`：UID `duty-check`，SUMMARY `巡检班`，`BYDAY=SA` 09:00；W2 实例 `2026-12-26 09:00` | 超时对照 X |
| `/duty-rescan/`（E） | `rescan.ics`：SUMMARY 也叫 `值班`（**与 A 同名、不同集合**），`BYDAY=MO,WE`；R0 覆盖 `2026-12-07 10:00`；M2 移到 `2026-12-09 14:00`（周一→周三，仍在 W0），随后令其 sync-token 状态失效 | 对照 Y + 同名隔离 |

---

## 3. 现有端点的行为事实（均可在本仓库代码与实测响应中核对）

### 3.1 `REPORT {DAV:}sync-collection` 的空增量 ≠ 窗口无班

- Radicale 的 sync token 形如 `http://radicale.org/ns/sync/<64位sha256>`，哈希输入是集合内**所有现存与已删除项的 href 与 history etag 串联**；token 是内容寻址的集合状态指纹。见 `radicale/storage/multifilesystem/sync.py:37`（`sync()`）与 `sync.py:57`（哈希构造）。
- 当算出的 token 名与客户端送来的相同，直接 `return token, ()`——**空变更列表**，且这一步发生在读取旧 token 状态文件之前。见 `radicale/storage/multifilesystem/sync.py:70`。实测 A 在 R1 的响应（原始件 `out/evidence-store/raw/R1__duty-fixed__sync-2.xml`）：

  ```xml
  <?xml version='1.0' encoding='utf-8'?>
  <multistatus xmlns="DAV:"><sync-token>http://radicale.org/ns/sync/789382…46f</sync-token></multistatus>
  ```

  这正是题目说的“相同的空回应”：它只表示“自该游标以来资源 href/etag 历史没有变化”。固定重复班的 master 正文当然没变，所以 A 的 sync 永远是空；但 `RRULE` 在新窗口会展开出新实例——**sync 端点根本不做时间窗展开**。
- 有变更时，响应在 `<D:sync-token>` 后追加每个变更 href 的 `<D:response>`（含 `D:getetag` 或 404）。实测 B 的 R1 响应（`raw/R1__duty-move__sync-2.xml`）点名 `/duty-move/move.ics` 并给出新 etag `"52d3bc7f…1625"`。
- 客户端请求里必须带 `<D:prop><D:getetag/></D:prop>`：若完全不带 `D:prop`，`xml_report` 在 `found_props/not_found_props` 都为空时不会追加任何 `D:response`（`radicale/app/report.py:560`），即便服务端算出了变更。本方案的请求构造器已带该 prop（`duty_rollover/roster_plan.py` 的 `sync_collection_xml()`），仓库自身测试辅助 `_report_sync_token` 也总是带 `<prop><getetag/></prop>`（`radicale/tests/test_base.py:3261`）。

### 3.2 `REPORT {urn:ietf:params:xml:ns:caldav}calendar-query` + `C:time-range` 才是覆盖依据

- 对集合路径发 `calendar-query` 时，`hreferences=(path,)`，进而走 `collection.get_filtered(filters)` 并在取数后对每个 item 再做一次 `test_filter()`  recurrence 求值（`radicale/app/report.py:401`、`report.py:1015`、`report.py:459`）。时间窗按半开区间相交判定（`report.py:764` 与展开内 `report.py:677`）。
- 带 `<C:expand start=… end=…/>` 时，服务端直接把窗口内展开后的单实例 VEVENT（带新生成/覆盖后的 `DTSTART`、`RECURRENCE-ID`）放进 `C:calendar-data`（`_expand()`，`radicale/app/report.py:568`）；窗口内零实例的资源被跳过（`report.py:520`）。
- 对“集合内所有资源都不命中该窗”的合法查询，返回 **HTTP 207 + 空 multistatus**。C 的 W2 实测原始响应（`raw/R2__duty-empty__W2.xml`）：

  ```xml
  <?xml version='1.0' encoding='utf-8'?>
  <multistatus xmlns="DAV:" />
  ```

  这个空回应与 sync 的空回应外形相似，但它的请求里带了**精确到秒的窗口与过滤器**，且服务端完成了全集合 recurrence 求值；它是“已查覆盖”的证据，不是“什么都没查”。

### 3.3 变更编号失效是 403 + `D:valid-sync-token`，不是空

- 旧 token 的增量状态 pickle 存于 `<集合缓存>/.Radicale.cache/sync-token/<token名>`；文件丢失或损坏时 `sync()` 抛 `ValueError("Token not found: …")`（`radicale/storage/multifilesystem/sync.py:76`，捕获 `FileNotFoundError/UnpicklingError/ValueError/KeyError`，损坏件还会被删除，`sync.py:83-94`）。
- REPORT 层把该 `ValueError` 映射为 **HTTP 403** 与 `<D:error><D:valid-sync-token/></D:error>`；代码注释说明不用 409 是因为部分客户端（InfCloud）不兼容（`radicale/app/report.py:383-394`）。实测 E 的失效调用（请求序号 35，`raw/REOPEN-E__duty-rescan__sync-3.xml`）状态 403、响应体仅 87 字节：

  ```xml
  <?xml version='1.0' encoding='utf-8'?>
  <error xmlns="DAV:"><valid-sync-token /></error>
  ```

- token 状态默认保留 `max_sync_token_age = 2592000` 秒（30 天），见 `radicale/config.py:596`；新 token 写入时清理过期 token 与历史（`sync.py:108-111`、`radicale/storage/multifilesystem/history.py:90`）。题目“变更编号已失效”在生产中对应超过保留期被清、缓存目录被清/损坏、或 storage 迁移；验证里用“M2 变更后删除该 token 状态文件”确定性复现同一条 `FileNotFoundError → Token not found → 403` 路径（仓库 `radicale/tests/test_damaged_cache_pickle.py:121` 还覆盖了 pickle 损坏→同样语义）。
- 恢复原语：**不带 `<D:sync-token>` 的 `sync-collection`（空 token/bootstrap）** 返回当前 token 与全部现存 href（`sync.py:76` 时 `old_state={}`，所有 state 项都进入 changes），但**不返回任何正文**。这是廉价重建游标与成员清单的“可验证重开”。

### 3.4 `PROPFIND` 的 `CS:getctag` / `D:sync-token` 是同一变更编号的旁证端点

- 对叶子日历 `PROPFIND` 请求 `CS:getctag` 或 `D:sync-token`，服务端都调用无参 `collection.sync()` 取当前 token 作为属性值（`radicale/app/propfind.py:547-556`）；这两个属性在日历集合的默认 prop 列表中宣告（`propfind.py:211-213`）。
- 验证中对 A 发 `PROPFIND Depth: 0` + `CS:getctag`，返回 207 且 ctag 与规划器账本里 A 的游标**逐字符相等**（断言 `PROPFIND CS:getctag on A is 207 and equals sync cursor` 通过）。值班系统可用它在不发 REPORT 的情况下做一次轻量版本核对，但它同样**不提供窗口发生信息**。

### 3.5 旧周日报为什么要在客户端留存证据

Radicale multifilesystem 每个 href 只保存**当前** `.ics` 正文；历史模块保存的是 `[etag, history_etag]` 哈希链（`radicale/storage/multifilesystem/history.py:42-74`），sync-token pickle 只保存 `href→history_etag` 状态（`sync.py:100-104`）。**服务端没有“取回上周旧正文”的现有端点**。因此“旧周日报保持可重读”不能靠事后 GET 旧版本，只能靠出报时把真实资源回应与判定证据持久化。本方案的账本把每次 207 的原始 XML 原样落盘（`out/evidence-store/raw/`），并记录请求体哈希、窗口、状态、解析出的实例与 etag；`roster-W0.md` 是不可变渲染件。验证在所有变更与重开之后重新哈希 R0 全部原始件与 `roster-W0.md`，断言逐字节不变。

---

## 4. 取舍方案：作用域证据账本 + 双层对账协议

参考实现：`duty_rollover/roster_plan.py`（标准库 HTTP/XML/JSON + 已随 Radicale 安装的 `vobject` 解析展开件）。它是一个只使用现有端点的客户端，可直接作为调度侧实现蓝本。

### 4.1 证据账本（每条结论都可重播）

`Ledger`（`duty_rollover/roster_plan.py:405`）写出 `ledger.json`，核心两类记录：

- `sync_evidence[]`：`{run, collection, attempt, sent_token_sha256, status, response_token, changes[], error_kind, call_seq, raw_body_file, raw_body_sha256}`；
- `evidence[]`（窗口覆盖证据）：`{evidence_id="<run>/<collection>/<W>", collection, window_id, window_start/end, window_span_days, decision, status, coverage, error, call_seq, raw_body_file, raw_body_sha256, hrefs, etags, occurrences[{start,end,summary,uid,recurrence_id,href}], supersedes}`。

`coverage` 取值：`covered`（有展开实例）、`empty`（207 零实例=已查为空）、`timeout`/`error`/`http-error`（未查明）。原始响应存 `raw/`，报告存 `reports/`，账本原子替换写盘。本次实测账本含 19 条窗口证据、17 条 sync 证据。

### 4.2 作用域与身份键（同名隔离的硬约束）

- 每条实例行的身份键是 `(collection, href, UID, occurrence_start, RECURRENCE-ID)`；渲染与合并永远先按 `collection` 分组（`build_roster_markdown()`，`duty_rollover/roster_plan.py:772`）。
- 账本查询、delta 对账、缺口判定全部带 `collection` 参数；规划器没有任何“跨集合补行”的代码路径。
- 实测：A 与 E 的班名都叫 `值班`，W1 表中分别是 `/duty-fixed/ 12-14 08:00`（UID `duty-fixed`，etag `5f16…`）与 `/duty-rescan/ 12-14 09:00`（UID `duty-rescan`，etag `3e85…`）；R2 的 D 超时后，部分表中 D 零行，且断言不存在任何来自其他集合的 `巡检班` 行去填 D 的缺口。

### 4.3 每次推进的协议（状态决策表）

对每个集合独立、顺序执行（计数与并发无关；顺序只是为了日志可重播）：

1. 读账本中该集合的游标 `token` 与各已覆盖窗口的最新证据。
2. 发 1 次 `sync-collection`（带保存的 token；首次/重开时不带 token），请求体见 `sync_collection_xml()`。
3. 按结果分支：

| sync 结果 | 判定 | 后续请求 | 账本动作 |
|---|---|---|---|
| 207，token 与保存值相同，changes 为空 | `CURSOR-UNCHANGED` | 仅对**目标新窗**发 1 次窄 query | 把本次 sync 原始响应作为“旧证据可继续采用”的证明；旧窗记录保持有效 |
| 207，新 token + Δhrefs | `CURSOR-CHANGED` | 目标窗 query 1 次；并对“最新证据 href 与 Δ 相交的**每个旧窗**”各补 1 次窄 query | 更新游标；被补查的旧窗新增一条 `decision=delta-gap-requery` 记录（旧记录保留，`supersedes` 链可追） |
| 403 + `valid-sync-token` | `CURSOR-DEAD` | 1 次空 token bootstrap sync；然后对该集合依赖窗口集（目标窗 + 受影响缓存窗，验证中为 W0+W1）各 1 次窄 query | 游标换新；该集合旧窗口证据标为需重扫；**不动其他集合账本** |
| 超时/连接错误/5xx | `COLLECTION-UNKNOWN` | 本轮不再对该集合下结论 | 记 sync 失败证据；该集合全部目标窗为缺口 |
| 207 但响应解析异常 | `COLLECTION-ERROR` | 同上，人工/下轮处理 | 保留原始体 |

4. 每个窗口发 1 次窄 `calendar-query`（请求体见 `calendar_query_xml()`）：窗口严格为 7 天半开区间，带 `C:filter/C:comp-filter/C:time-range` 与 `C:calendar-data/C:expand start=end=窗口`，并请求 `D:getetag`。
5. query 结果落账：207 有行→`CONFIRMED-SHIFTS`；207 零 response→`CONFIRMED-EMPTY`；传输失败/非 207→`UNVERIFIED-GAP`。
6. 渲染覆盖矩阵与值班表：只有 `CONFIRMED-SHIFTS` 进入班表；`CONFIRMED-EMPTY` 是有依据的零；`UNVERIFIED` 渲染为缺口与重开指引。
7. 缺口闭环（独立一轮）：对每个 `UNVERIFIED` 窗，用**仍有效的游标**只重发该窗 query（`gap_reopen()`）；只有游标本身失效才走第 3 步的整集合重开。

### 4.4 “前一份结果可继续采用”的证据条件

一份旧窗口结果可被新轮次继续采用，当且仅当同时满足：

1. **作用域一致**：同一 collection path、同一精确窗口区间（或该窗口在滚动中未被移出/重叠）；
2. **游标证明资源状态未变**：本轮该集合 `sync-collection` 用旧 token 得到相同 token 且空增量（token 是全量 history etag 的内容哈希，服务端在 `sync.py:70` 自证相等），或该窗口证据对应的 href 不在本轮 Δ 中且游标有效；
3. **响应可重播**：旧 207 原始 XML、请求体哈希、解析行与 etag 已存档且哈希未变；
4. **窗口语义未被混用**：sync 不变只豁免“资源正文变化”的怀疑，**不豁免新窗口的发生展开**——所以每个新周仍必须有一次新窗 query（情节 A 的关键）。

不满足时（B 的 Δ 命中 W0 证据、E 的游标死亡、D 的查询超时），就按 4.3 精确重取对应范围，而不是笼统全量重抓。

### 4.5 本次 R1 的实际请求范围（题目要求明确指出）

R1（推进到 W1）规划器实际发出 **11 个 plan 请求**（`request-ledger.json` 中 `run=R1, category=plan`）：

- 5 个 `REPORT /duty-{fixed,move,empty,timeout,rescan}/` 的 `sync-collection`，分别携带 R0 取得的游标与 `<D:getetag/>` prop；
- 6 个 `calendar-query`，**每个 time-range 跨度都是恰好 7 天**：
  - W1 新窗 ×5：`start=20261214T000000Z end=20261221T000000Z`，覆盖全部五个集合；
  - 仅 `/duty-move/` 额外 1 个 W0 补查：`20261207T000000Z → 20261214T000000Z`，因为 B 的 sync Δ 点名 `move.ics`，而 R0 的 W0 证据含该 href（例外正是从 W0 移出）。
- 没有请求 W2 或任何年度区间；没有 `PROPFIND Depth:1` 抓集合正文；没有触碰五个集合之外的历史集合；种子/变更/PROBE 流量单独计数（见第 5 节），不属于值班推进请求。

R0 的前一份结果中：A/C/D/E 的 W0 证据凭“同 token 空增量 + 原始哈希”继续采用；B 的 W0 当前覆盖按 delta 补查刷新（R1 新证据显示旧的 `12-07 14:00` 例外消失、恢复为普通 `12-07 09:00` master 实例），而 R0 渲染的 `roster-W0.md` 作为**已发布旧周日报**原样保留、仍可重读。

---

## 5. 实际请求次数上界与实测

### 5.1 协议上界（N = 值班集合数）

- **平稳推进一周（所有游标有效、无命中旧窗的 delta、无故障）**：每集合 `1 sync + 1 新窗 query = 2`，故

  `B_steady = 2N`

  对本场景 N=5 即 **10 个请求/周**；每次推进只新增一个 7 天窄窗查询/集合，历史窗证据全部复用。

- **有 delta 补查**：设集合 i 被 Δ 命中并需补查 `e_i` 个旧窗（`e_i ≤ H−1`，H 为账本保留的滚动周数），`E=Σe_i`：

  `B_advance ≤ 2N + E`

  本次 R1 实测 `N=5, E=1 → 11`，与上界一致。

- **游标失效重开**：被拒的那次 sync 已占正常 sync 槽位；额外成本是 1 次空 token bootstrap + `m_i` 个窄窗重查中相对“目标窗 1 次”的增量。单个死游标集合的重开总成本为 `1(被拒 sync) + 1(bootstrap) + m_i(窄窗)`，其中 `m_i ≤ H`。本次 E 取 `m_i=2`（W0+W1），实测 **4** 个请求。

- **超时/错误与重试**：失败查询的 attempt 计入当轮；若内联重试上限为 `a`，每个失败窗最多再加 `a−1` 次。本方案的值班轮采用“失败即定性 UNVERIFIED、不内联重试”，缺口在随后的 `gap_reopen` 中**只发 1 个窄窗请求**闭环（D 实测 seq 50，1 次 207 取回 `12-26 09:00`）。

- **范围硬约束（比请求数更重要）**：所有规划器发出的窗口查询跨度必须为 7 天。验证对请求账本做正则审计，断言无任何 plan 请求的 time-range 不是恰好 7 天（检查 `All plan window queries are exactly one week wide` 通过）。作为对照，显式标记为反模式的年度查询（仅对 A、`2026-01-01→2027-01-01`）1 个请求就取回 **9102 字节、52 个展开实例**；而 A 的 W1 窄窗响应仅 **636 字节、1 个实例**。年度正文抓取被协议禁止，且服务端还有 `reporting.max_expand_occurrence=10000` 的展开上限（`radicale/config.py:926`）。

### 5.2 本次端到端实测计数（脚本自动断言，非估算）

| 阶段 | run 标签 | plan 请求数 | 内容 |
|---|---|---:|---|
| R0 基线旧周（5 集合 bootstrap sync + W0 query） | `R0` | 10 | 每集合 sync(无 token)+qW0 |
| R1 推进 W1 | `R1` | 11 | 5 sync + W1×5 + B 的 W0 补查×1 |
| E 失效编号重开 | `REOPEN-E` | 4 | 旧 token 403×1、空 token bootstrap×1、qW0×1、qW1×1 |
| R2 推进 W2（含 D 超时） | `R2` | 10 | 5 sync + W2×5（D 的 query 超时，attempt 仍计数） |
| D 缺口定点重开 | `R2-GAP` | 1 | 仅 D 的 W2 query |
| **规划器合计** |  | **36** | 断言精确等于 `{R0:10,R1:11,REOPEN-E:4,R2:10,R2-GAP:1}` |

另有不计入值班协议上界的环境/核验流量：种子 `SEED` 10（5 MKCALENDAR + 5 PUT 首版）、变更 `M1/M2` 2（PUT）、探针 3（A 的 getctag 旁证、E 旧 token 恢复后仍 403 的复核、年度反模式测量）。客户端总调用 **51**；包裹 Radicale WSGI 应用的计数中间件服务端观测 **51**，二者逐次相等。完整逐请求流水见 [`out/VERIFICATION_REPORT.md`](out/VERIFICATION_REPORT.md) 的 “Full client request ledger” 与 [`out/request-ledger.json`](out/request-ledger.json)、[`out/server-calls.json`](out/server-calls.json)。

> 传输说明：本沙箱禁止 `bind()`（TCP 监听返回 `EPERM`，加沙箱豁免仍被外层策略拒绝），验证脚本自动回退到与 `radicale/tests/__init__.py` 的 `BaseTest` 相同的**进程内 WSGI 调用**传输，经过完整的路由、rights（`from_file` 全放行 `RrWw`）、storage、sync、report 代码路径；超时以中间件在 WSGI 边界抛出 `socket.timeout` 确定性注入（`transport_mode=inprocess`）。脚本同时内置真实 HTTP 传输（`HttpClient` + 线程化 wsgiref 服务器，超时模式为睡眠后 504），在允许绑定端口的环境直接运行即自动选用 `http-tcp`，计数断言不变。手工真 HTTP 核对见第 7 节。

---

## 6. 可验证的重开结果（70 项断言全过）

运行：

```sh
cd <workspace>
.venv/bin/python duty_rollover/verify_duty_rollover.py
```

退出码 0 且末行 `CHECKS: 70 passed, 0 failed`。脚本每次清空并重建 `duty_rollover/out/`，约数秒完成（进程内传输；含一次确定性超时分支）。断言覆盖题目全部硬性要求，关键重开证据：

- **旧周可重读**：`roster-W0.md` 与全部 R0 原始证据在 M1/M2、E 重开、R2、D 重开之后哈希不变（3 条断言）。
- **新周正确出班**：R1 的 W1 表含 A 的 `12-14 08:00 值班`（原件未改）、B 的 `12-16 14:00 机动班`（移来例外）与 `12-14 09:00` 常规实例；B 的 W0 补查确认旧 `12-07 14:00` 已消失、`12-07 09:00` master 恢复。
- **空集有覆盖依据**：C 的 W1/W2 均为 HTTP 207 `coverage=empty`，证据含原始自闭合 multistatus 文件与 sha256；W2 终版矩阵 `CONFIRMED-EMPTY`。
- **超时对照**：D 的 W2 证据 `coverage=timeout`、调用错误 `timeout: injected endpoint read timeout`；部分表 [`roster-W2-partial.md`](out/evidence-store/reports/roster-W2-partial.md) 中 D 为 `UNVERIFIED(timeout)` 且零行，矩阵为 4 证实 / 1 缺口；A、B（题目“已证实的两组”）与恢复后的 E、已证实为空的 C 仍出结果。
- **超时后可验证重开**：清除故障后仅 1 个 `R2-GAP` 请求，D W2 返回 `2026-12-26 09:00 巡检班`；终版 [`roster-W2.md`](out/evidence-store/reports/roster-W2.md) 矩阵无 `UNVERIFIED`。
- **变更编号失效重开**：旧 token 先得 403 `valid-sync-token`；恢复后用旧 token 再探仍 403（旧游标不可复活）；空 token bootstrap 207 且 changes 含 `/duty-rescan/rescan.ics`；重扫 W0 看到 `12-09 14:00` 新位置与恢复的 `12-07 09:00`，W1 相邻窗 `12-14 09:00` 仍在；REOPEN-E 恰 4 请求；新游标与旧 token 不同。
- **邻集合保全**：E 重开前后 A 的 R1 W1 原始证据逐字节相同；A 的 getctag 与游标相等。
- **同名不串集合**：A/E 同名 `值班` 始终按集合分列；D 缺口无任何跨集合填补。
- **请求纪律与计数**：plan 总计 36 与分 run 计数精确匹配；所有 plan 窗口查询跨度 7 天；客户端/中间件调用总数均为 51；超时请求确实到达端点层并被计数。

另：与本方案直接相关的仓库既有测试在该 venv 下 6/6 通过：

```sh
.venv/bin/python -m pytest -q -o addopts= \
  radicale/tests/test_orphan_recurrence_once.py \
  radicale/tests/test_damaged_cache_pickle.py
```

（前者验证孤例/主从展开语义，后者验证 history/sync-token 缓存损坏时“新起 etag/按缺失 token 处理”的服务端行为。）

---

## 7. 在真实端点上手工核对（curl）

在允许监听端口的环境启动一个临时 Radicale（配置文件只指向临时存储与全放行 rights；生产应换成正式认证/授权）：

```ini
# /tmp/duty-verify.cfg
[storage]
filesystem_folder = /tmp/duty-radicale-data
filesystem_fsync = False
[auth]
type = none
delay = 0.001
[rights]
type = from_file
file = /tmp/duty-rights
```

```sh
printf '[all]\nuser: .*\ncollection: .*\npermissions: RrWw\n' > /tmp/duty-rights
.venv/bin/radicale --config /tmp/duty-verify.cfg   # 默认 127.0.0.1:5232
```

三个决定性核对（集合需先 MKCALENDAR 并 PUT 事件，种子 ICS 可从 [`verify_duty_rollover.py`](verify_duty_rollover.py) 的 `FIXED_A/MOVE_B_W1/...` 常量复制）：

```sh
# (1) 当前游标增量：把上一轮拿到的 token 放入 <D:sync-token>；
#     无变化时响应只有 sync-token、零 response —— 不要据此判定“下周没班”。
curl -s -i -X REPORT http://127.0.0.1:5232/duty-fixed/ \
  -H 'Content-Type: application/xml; charset=utf-8' --data-binary @sync.xml

# sync.xml:
# <?xml version="1.0" encoding="utf-8"?>
# <D:sync-collection xmlns:D="DAV:">
#   <D:prop><D:getetag/></D:prop>
#   <D:sync-token>http://radicale.org/ns/sync/&lt;上一轮token名&gt;</D:sync-token>
# </D:sync-collection>

# (2) 新周窄窗覆盖：这才是“下周有没有班”的依据（W1 恰好 7 天）。
curl -s -X REPORT http://127.0.0.1:5232/duty-fixed/ \
  -H 'Content-Type: application/xml; charset=utf-8' --data-binary @w1-query.xml

# w1-query.xml（空结果时 body 为 <multistatus xmlns="DAV:"/>，即 C 的已查为空）:
# <?xml version="1.0" encoding="utf-8"?>
# <C:calendar-query xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">
#   <D:prop><D:getetag/><C:calendar-data>
#     <C:expand start="20261214T000000Z" end="20261221T000000Z"/>
#   </C:calendar-data></D:prop>
#   <C:filter><C:comp-filter name="VCALENDAR">
#     <C:comp-filter name="VEVENT">
#       <C:time-range start="20261214T000000Z" end="20261221T000000Z"/>
#     </C:comp-filter></C:comp-filter>
#   </C:filter></C:calendar-query>

# (3) 失效编号：用过期/伪造 token，期望 HTTP/1.1 403 与
#     <error xmlns="DAV:"><valid-sync-token/></error>；
#     随后用不带 sync-token 的 sync-collection 重建游标。
curl -s -i -X REPORT http://127.0.0.1:5232/duty-rescan/ \
  -H 'Content-Type: application/xml; charset=utf-8' \
  --data '<?xml version="1.0"?><D:sync-collection xmlns:D="DAV:"><D:prop><D:getetag/></D:prop><D:sync-token>http://radicale.org/ns/sync/deadbeef</D:sync-token></D:sync-collection>'

# 旁证端点：PROPFIND getctag，返回值应与 sync 响应里的 token 相同。
curl -s -X PROPFIND http://127.0.0.1:5232/duty-fixed/ -H 'Depth: 0' \
  -H 'Content-Type: application/xml' \
  --data '<?xml version="1.0"?><D:propfind xmlns:D="DAV:" xmlns:CS="http://calendarserver.org/ns/"><D:prop><CS:getctag/><D:sync-token/></D:prop></D:propfind>'
```

自动化的完整五集剧情（含移动、超时注入、token 失效、计数与 70 条断言）以第 6 节的脚本为准；脚本在允许 bind 的环境会改走真实 TCP HTTP，与上面 curl 同一套端点。

---

## 8. 对题目每一项要求的对照

- **“旧周日报保持可重读”**：`roster-W0.md` + R0 原始响应/账本持久化，变更后哈希不变（断言）；Radicale 不保留旧正文这一事实已在 3.5 说明，证据在客户端是现有端点下唯一可重播途径。
- **“新周能看到正常重复班和移来的例外”**：R1 W1 表含 A 的 `12-14 08:00` 与 B 的 `12-16 14:00`（断言）。
- **“确实为空的集合要有已查覆盖依据”**：C 的 W1/W2 207 空 multistatus 原件 + 请求窗 + sha256 + `CONFIRMED-EMPTY` 记录。
- **“只增加一个窄查询窗时不抓无关历史集合；指出本次实际请求范围与沿用前结果的证据”**：4.4/4.5 给出 R1 的 11 个请求清单、窗口与作用域，以及 token 相等+哈希锚定的采用条件。
- **“一处超时对照，未查明不能记零，已证实两组仍出结果”**：第 1 节矩阵、4.3、第 6 节；`roster-W2-partial.md` 中 D=UNVERIFIED，A/B/E/C 正常出表。
- **“周一移到周三 + 缓存旧周 + 变更编号失效”**：E 的 M2 + token 状态删除；403 识别、空 token 重开、W0/W1 窄窗重扫、4 请求实测。
- **“从真实资源回应和各自范围的可重播证据判断何时重扫此集合、何时保住另一集合上一版与相邻窗”**：决策表 4.3 + 哈希保全断言；死游标只重扫本集合，其他集合账本/证据不动。
- **“两个班在不同集合同名，不能以另一集合新覆盖填补本集合缺口”**：4.2 作用域键与三条同名/缺口断言。
- **“实际请求次数上界与可验证重开结果；正常推进只重新取得缺口，不抓整个年度正文”**：第 5 节公式与 36/51 实测、第 6 节重开断言、7 天窗跨度机器审计、年度反模式字节对照。

## 9. 取舍边界（运维注意）

- 本方案是**客户端调度侧协议与证据规范**，不修改 Radicale 服务端；所有调用都是现有 `REPORT/PROPFIND` 端点。若调度器本身多副本，账本需共享或每副本自持并以集合游标为准；token 状态在服务端有 30 天保留期，跨月才跑一次的客户端应预期 403 并走 bootstrap 重开（这正是本方案处理的路径）。
- 窗口一律用 UTC 半开区间；含时区的全天事件由服务端 expand 按其规则处理（本验证数据均为 UTC 定时事件）。调度本地时区出表时在渲染层转换，不要在请求里混用本地偏移与 `Z`。
- `CONFIRMED-EMPTY` 的有效性绑定“请求被服务端成功求值（207 且无过滤器错误）”；若查询触发 `max_expand_occurrence` 等 `ValueError`，Radicale 返回 400（`radicale/app/report.py:1135`），该范围必须按错误/缺口处理，不能当空。
- 超时注入在本验证为进程内 WSGI 边界模拟；生产中应把读超时、连接超时、5xx、429 全部映射为 `UNVERIFIED` 并走 4.3/4.5 的缺口闭环；建议重试只针对幂等的只读 REPORT，且仍用同一窄窗。
- 若未来需要服务端保留旧周正文版本，那需要备份/快照或新增版本能力，超出“现有端点”范围；当前方案用不可变证据件满足“可重读、可重播、可审计”。

## 10. 交付物地图

- `duty_rollover/SCHEME.md`：本方案。
- `duty_rollover/roster_plan.py`：可复用参考客户端（请求构造、HTTP 记账、响应解析、证据账本、状态机、名册渲染、计数上界函数）。
- `duty_rollover/verify_duty_rollover.py`：端到端验证（真实 Radicale Application + 计数/故障中间件 + 五集剧情 + 70 断言 + 报告生成），`python duty_rollover/verify_duty_rollover.py` 可重跑。
- `duty_rollover/out/VERIFICATION_REPORT.md`：最近一次实测的 70 条结果、会计 JSON 与 51 行逐请求流水。
- `duty_rollover/out/request-ledger.json` / `server-calls.json`：客户端与端点中间件双侧计数流水。
- `duty_rollover/out/evidence-store/ledger.json`：证据账本（游标、19 条窗口证据、17 条 sync 证据）。
- `duty_rollover/out/evidence-store/raw/`：每个请求的原始 XML 响应（可直接重播核对）。
- `duty_rollover/out/evidence-store/reports/roster-W0.md`、`roster-W1.md`、`roster-W2-partial.md`、`roster-W2.md`：四个时点的值班表产物。
- `duty_rollover/out/radicale-state/`：本次验证的临时 Radicale 存储（可删除，脚本每次重建 `out/`）。
