# 三条文件采集线月底换根：名额内最小费用切换与事件对账

本题（GSB1109-PERSONAL-43921）的交付是一个可复用的切换规划与对账子系统，落在 watchdog 仓库内的新模块 `src/watchdog/migration.py`，并以可控事件 + 现有 watchdog Observer 入口完成验收。所有改动均为纯新增，未修改任何既有源码或配置；既有 `tests/test_events.py`、`tests/test_observers_api.py`、`tests/test_pattern_matching_event_handler.py` 共 60 项测试保持通过，全量 537 个测试可正常收集。

## 交付物

- `src/watchdog/migration.py:670` — `plan_migration(spec)`：名额约束下的穷举搜索，输出费用最低、可执行的切换顺序。
- `src/watchdog/migration.py:545` — `certify_bridge()`：连续日志链、跨根移动两侧关联、接点区间、目录清单证据力的认证。
- `src/watchdog/migration.py:1064` — `EventLedger`：按可核事件编号（证据身份）去重合并，产出真正需要追加的仓库事件。
- `src/watchdog/migration.py:1299` — `MigrationController` / `MigrationDispatchHandler` / `ObserverBackend`：接现有 `watchdog.observers.api.BaseObserver` 入口；`enabled=False` 时原样派发。
- `tests/test_migration_switch.py:1` — 10 项验收测试，逐条对应题面规则，含两个真实 Observer 线程 + 队列注入的端到端用例。
- `examples/migration_switch_demo.py:1` — 三个完整场景的可运行演示，打印切换顺序、每条线接管凭据、追加事件与具体缺口。
- 本报告。

验收命令与结果：

```bash
.venv/bin/python -m pytest tests/test_migration_switch.py -q
# 10 passed in ~1.2s（含两个真实 Observer 线程用例，autouse 线程泄漏/告警夹具均通过）

/Users/guo/.cache/uv/archive-v0/VyxSaxaL9vXqq98_/ruff-0.17.6.data/scripts/ruff \
  check src/watchdog/migration.py tests/test_migration_switch.py examples/migration_switch_demo.py
# All checks passed!（使用 pyproject.toml 的 ruff ALL 配置，与 requirements-lint.txt 的 0.17.x 同期）

.venv/bin/python examples/migration_switch_demo.py   # exit=0，输出 344 行
```

## 题面规则 → 实现 → 验收证据

| 题面要求 | 实现位置 | 验收测试 |
| --- | --- | --- |
| 名额按实际挂的目录算；递归监听不止一个名额 | `count_attached_directories()` (`src/watchdog/migration.py:121`) 用 `os.walk` 数根+子目录；`MountSpec.cost()` (`src/watchdog/migration.py:160`) | `test_slot_cost_counts_directories_actually_attached` (`tests/test_migration_switch.py:383`) |
| 旧监听 1 名额、新根递归 2 名额、系统最多 2；不能先开新再停旧 | 搜索中每个 `START_WATCH` 都做 `used + cost ≤ capacity` 模拟；重叠分支配额不足即禁用，桥接分支先停后开 | `test_prompt_example_capacity_forces_stop_before_start` (`tests/test_migration_switch.py:401`) |
| 两次监听之间有覆盖新旧接点的连续区域日志，停旧、开新仍可行 | `LogRange.continuous` / `certify_bridge()` 的区间与链校验；`LOG-JUNCTION` 链 `[95,205]` 覆盖接点 `[100,200]` | 同上，断言步骤序列 `fetch→stop(1→0)→start(0→2)→verify` |
| 尽量少取额外日志，费用最低 | 目标键：未切换线数 → 去重后日志并集费用 → 每线凭据束成员数 → 步数 → 确定性签名；同一日志多线共用只付一次 | `test_cheapest_certified_spanning_bundle_wins` (`tests/test_migration_switch.py:457`)、`test_three_line_rollout_orders_and_shares_spanning_log` (`tests/test_migration_switch.py:538`) |
| 改名后另一文件回用原名；日志与新监听都看见同一改名只入一次；回用者不能被去重 | `EventLedger` 以 `ArchiveEvent.event_id` 为规范身份，实时事件带 `evidence_id` 合并为同一 `CanonicalEvent` 的多条 `Observation`；无 id 时用类型/路径指纹唯一匹配 | `test_rename_reuse_deduplicates_by_evidence_identity_not_name` (`tests/test_migration_switch.py:466`)、Observer 用例 (`tests/test_migration_switch.py:606`) |
| 省钱的两个分片看不到同一次跨根移动的两边；要选同时交代实际来源与接管位置的日志 | `TransferEdge` 要求**单个**连续日志同时覆盖源/目的区域且携带统一事件 id（或共享 correlation 的双侧记录）；两个单区分片被判 `cross_region_move_uncorrelated` | `test_cheap_two_shards_cannot_correlate_cross_root_move` (`tests/test_migration_switch.py:438`) |
| 区间仅有最终目录清单不能证明没漏掉短暂存在后被覆盖的文件 | `EvidenceKind.DIRECTORY_LISTING` 强制 `chain_complete=False`、`continuous=False`，只能作补充 | `test_snapshot_listing_alone_retains_line_and_points_at_gap` (`tests/test_migration_switch.py:512`) |
| 证据不足时保留原采集线可用并指出具体缺口 | 搜索保留 `RETAIN_LINE` 策略；最终对全量日志目录再认证，产出 `snapshot_only` / `cross_region_move_uncorrelated` / `position_outside_chain` 等具体 `EvidenceGap`；执行时不调用 unschedule | 同上，断言 `backend.stops == []`、生命周期仅 `retained`、`plan.status == "partial"` |
| 三条线排一份持续收齐的顺序 | 三线实例（容量 3、三条旧线各 1、三条新线各 1、跨根移动）穷举线序与策略，最优费用 5：共享跨区日志 `LOG-SPAN-12`(费 3) 同时认证 L1/L2，`LOG-SPAN-3`(费 2) 认证 L3；每步名额 ≤ 3 | `test_three_line_rollout_orders_and_shares_spanning_log` |
| 用可控事件及现有 watchdog 观察者入口验收；未启用按原方式派发 | `BaseObserver(IdleEmitter)` + 向真实 `observer.event_queue` 注入 `(event, ObservedWatch)`，走 `BaseObserver.dispatch_events → handler.dispatch` 全链路；`enabled=False` 时直接 `downstream.dispatch(event)` | `test_observer_entry_enabled_reconciles_controllable_events`、`test_observer_entry_disabled_dispatches_original_events_untouched` (`tests/test_migration_switch.py:676`) |

## 旗舰输入的最低费用可执行切换

题面给出的硬数字原样 instantiate 为参考输入（真实接入时由调用方按实际目录关系与日志目录构造 `MigrationSpec`）：

- 名额 `capacity = 2`。
- 线 `L1-alpha`：旧监听 `watch-old-alpha` 挂 `/srv/collect/old-alpha`，非递归、实际 1 个目录、占 1 名额且当前在挂；新监听 `watch-new-root` 挂 `/srv/collect/new-root`，递归，根下有 `inbox/` 一个子目录，实际挂 2 个目录、占 2 名额。`1+2=3 > 2`，重叠不可行。
- 日志目录（费用为取一次的积分）：
  - `LOG-SHARD-OLD`：仅 `region:old-alpha`，费 1，回放链 `[101,150]`，只有跨根移动的旧侧 `EV-MV-OUT-7`（correlation `cookie-7`）。
  - `LOG-SHARD-NEW`：仅 `region:new-root`，费 1，回放链 `[151,190]`，只有新侧 `EV-MV-IN-7`。两片合计费 2，但没有任何一个连续范围同时覆盖两端并携带统一移动事件，不能认证 `MV-007` / `RN-100` 两条跨区边。
  - `LOG-JUNCTION`：覆盖两个区域，费 3，连续可核链 `[95,205]`，含 `EV-REN-100`（`old-alpha/name.dat → new-root/inbox/name-final.dat`，seq 155）、`EV-MV-007`（`old-alpha/report-2026-11.csv → new-root/inbox/report-2026-11.csv`，seq 170）、`EV-REN-101`（`old-alpha/incoming.tmp → old-alpha/name.dat`，seq 180，即另一文件回用老名字）。
  - `LOG-LISTING`：两区最终清单，费 0，但只是快照。

规划器在“能完成切换”的前提下最小化费用，选中 `LOG-JUNCTION`（总费 3），输出顺序（演示实际输出）：

| # | 动作 | 对象 | 名额变化 | 凭据/理由 |
| --- | --- | --- | --- | --- |
| 1 | `fetch_log` | `LOG-JUNCTION` | 1→1 | 取得覆盖新旧接点的连续链，费用 3（两片省钱分片与清单均不满足认证） |
| 2 | `stop_watch` | `watch-old-alpha` | 1→0 | 旧监听停在其最后接收位置；接点缺口由日志链覆盖 |
| 3 | `start_watch` | `watch-new-root` | 0→2 | 新根递归监听按实际挂 2 目录开启，未超容量 |
| 4 | `verify_takeover` | `watch-new-root` | 2→2 | 确认新监听从起始位置接收；凭据绑定链 id |

若目录中另有更便宜的合格跨区链（如费 2 的 `LOG-JUNCTION-LITE`），规划器自动改选它——`test_cheapest_certified_spanning_bundle_wins` 锁定该最小费用行为。

## 每条线的接管凭据

`MigrationController.execute(plan)` 用确定性后端（验收用真实 `ObserverBackend`）执行后，`TakeoverCredential` 同时带上规划证据与真实生命周期位置。旗舰线解析结果（节选自 demo 输出）：

- `line_id=L1-alpha`，`mode=log_bridge`，`certified=true`，`log_range_ids=["LOG-JUNCTION"]`。
- 桥接链事件：`EV-REN-100, EV-MV-007, EV-REN-101`；跨根移动凭据：`EV-MV-007`（`cookie-7`）、`EV-REN-100`（`rename-100`）。
- `old_stop`：`watch-old-alpha` `/srv/collect/old-alpha` 非递归 cost 1，`phase=stopped`，控制器位置序 `position_seq=1`。
- `new_start`：`watch-new-root` `/srv/collect/new-root` 递归 cost 2，`phase=started`，`position_seq=2`，`position_event_id="EV-REN-101"`（链上最近可核事件，标示新监听起始所对齐的证据位置）。
- `gap=null`。

三线滚动实例的凭据：`L1` 与 `L2` 均由共享的 `LOG-SPAN-12` 认证（链含 `EV-MV-L1, EV-MV-L2`），`L3` 由 `LOG-SPAN-3` 认证（`EV-SPAN-L3`）；规划顺序为 `L1 → L3 → L2`（同费用同步数下的确定性签名序；任何等价线序都可执行，费用不变）。每步名额峰值 3，始终不超过 `capacity=3`。

## 按这次变化真正需要追加的仓库事件

对账规则：归档日志中的事件本就在仓库内；实时新监听观察到的同一原事件按证据 id 合并，不重复入账；只有归档链视界之后由接管监听新见到的原事件才进入追加集。

旗舰场景按时间线注入：

1. 交接改名 `EV-REN-100`：`LOG-JUNCTION` 已含该可核事件；新监听启动后用可控事件再次观察到同一改名（带 `evidence_id=EV-REN-100`）。`EventLedger` 把两条观察合并为**一个**规范事件，`sources=['log:LOG-JUNCTION', 'watch:watch-new-root']`，下游只收到一次。
2. 回用老名字的 `EV-REN-101`（另一文件 `incoming.tmp` 改名为 `name.dat`）是独立原事件，规范 id 独立保留；测试用名字桶证明按 basename 去重会把 `name.dat` 桶里的 `EV-REN-100` 与 `EV-REN-101` 撞在一起并吞掉后者，而身份账本保留两条。
3. 跨根移动 `EV-MV-007` 由跨区链作为单一事件交代实际来源与接管位置；两个分片里的 `EV-MV-OUT-7/EV-MV-IN-7` 只在仅取分片时作为两个无关联半边存在，规划阶段就不会选那种证据组合。
4. 新监听在归档链之后见到的新建文件 `new-root/inbox/after-cutover-20261203.dat` 无归档 id，生成规范 id `live:watch-new-root:1`。

因此本次变化**真正需要追加到事件仓库的只有 1 条**：

```text
+ live:watch-new-root:1 [created] /srv/collect/new-root/inbox/after-cutover-20261203.dat ->
    sources=('watch:watch-new-root',)
    reason=new occurrence observed by the takeover watch after the archived chain horizon
```

规范事件流共 4 个原事件（`EV-REN-100`、`EV-MV-007`、`EV-REN-101`、`live:watch-new-root:1`），重复观察已合并。真实 Observer 用例中追加集同样精确为 `["live:new-root:1"]`，且下游收集器只收到 2 条转发（合并后的改名 + 新文件）。

## 证据不足时保留原采集线

缺口场景 `L2-gamma`（容量 2；旧线 1 名额在挂，新根递归 2 名额，重叠不可行）的日志目录只有：覆盖旧区的一段回放 `LOG-GAMMA-OLD`（费 1，链终于 seq 60）和一份覆盖两区的最终清单 `LOG-GAMMA-LIST`（费 0）。规划器给出 `status=partial`、`retained_lines=["L2-gamma"]`，唯一步骤是 `retain_line`，并给出具体缺口：

- `snapshot_only`：`region:new-gamma` 只有最终目录清单，不能排除交接期内短暂创建、被覆盖后消失的文件；
- `cross_region_move_uncorrelated`：跨根移动 `MV-G/EV-MV-G` 没有单个连续跨区日志同时交代来源 `region:old-gamma` 与接管位置 `region:new-gamma`，旧区分片只看得到一侧；
- `position_outside_chain`：没有任何连续链覆盖声明接点区间 `[50,90]`（旧回放链仅到 60）。

执行该计划时 `RecordingBackend.stops == []`，原采集线监听不被停止，生命周期记录为 `retained`，等待补齐跨区连续日志或改为配额内重叠后再切换。

## Observer 入口验收与“未启用按原方式派发”

- 启用路径：`tests/test_migration_switch.py:606` 用 `BaseObserver(IdleEmitter)`（`IdleEmitter.queue_events` 仅等待停止事件，不产生任何 OS 事件）启动真实观察者线程；在真实临时目录上按 `MountSpec` 自动测得旧目录 cost 1、新根（含 `inbox/`）cost 2；先登记已在挂的旧 watch，再由 `MigrationController.execute(plan)` 通过 `ObserverBackend` 调 `observer.unschedule/schedule` 完成停旧开新；测试把带证据 id 的改名事件与一个新建事件放入 `observer.event_queue`，由 watchdog 自身的 `BaseObserver.dispatch_events` 派发到 `MigrationDispatchHandler`，再经对账转发给记录型下游。断言：下游恰好收到 2 条、第一条规范 id 为 `EV-REN-100` 且来源含日志与新监听、追加集精确、旧 emitter 已移除而新 emitter 在 `observer.emitters` 中。
- 禁用路径：`tests/test_migration_switch.py:676` 以 `enabled=False` 调度同一 handler，注入带标记的事件，断言记录器收到的就是队列中的**同一个事件对象**（`recorder.events[0] is injected`），且 `EventLedger` 为空——即不经过任何对账/去重，完全走原 `FileSystemEventHandler.dispatch` 派发链。
- 两个用例都经过仓库 `tests/conftest.py` 的 autouse 线程泄漏与警告夹具，结束后观察者与 emitter 线程全部 join，10 项测试在同一文件运行中全部通过。

## 接入真实输入

```python
from watchdog.observers import Observer
from watchdog.migration import (
    MigrationSpec, CollectionLine, MountSpec, LogRange,
    MigrationController, ObserverBackend, plan_migration,
)
from watchdog.events import FileSystemEventHandler

spec = MigrationSpec(
    capacity=2,                      # 本机/值守端监视名额上限
    lines=(CollectionLine(
        line_id="line-a",
        name="第一条采集线",
        old_mount=MountSpec("old-a", "/data/old/line-a", recursive=False),  # cost 自动按实挂目录测
        new_mount=MountSpec("new-root", "/data/new-root", recursive=True),   # 递归 cost=根+子目录数
        old_region="region:old-a",
        new_region="region:new-root",
        bridge_interval=(old_stop_seq, new_start_seq),
        transfer_edges=(...),        # 交接中确有跨根移动时登记统一事件 id
    ),),
    logs=(LogRange(...), ...),       # 值守端可查的区域归档日志：费用、覆盖区、可核事件链/清单
    initial_active=("old-a",),
)

plan = plan_migration(spec)         # 最低费用可执行顺序；plan.to_json() 可归档
observer = Observer()               # 现有 watchdog 观察者入口（平台原生实现）
observer.start()
controller = MigrationController(
    spec, backend=ObserverBackend(observer),
    downstream=your_existing_handler,   # 现有采集处理器，收到对账后的规范事件
    enabled=True,                       # False 时 controller.handler 对事件原样转发
)
old_watch = observer.schedule(controller.handler, "/data/old/line-a", recursive=False)
controller.attach_watch("old-a", old_watch)
result = controller.execute(plan)   # 按步骤 fetch/stop/start/verify，产出凭据与追加集
# result.credentials[line_id] 即每条线的接管凭据；result.append_events 即需追加的仓库事件
```

运行演示查看完整三类输出：`.venv/bin/python examples/migration_switch_demo.py`。

## 设计边界说明

- 规划器是纯函数式搜索，不依赖线程或文件系统（cost 可显式声明；只有未声明时才实测目录树），因此可用任意真实 `MigrationSpec` 复算；执行层通过 `WatchBackend` 协议适配真实 Observer 或确定性记录后端。
- 去重身份永远是证据中的原事件编号；路径/文件名只用于指纹匹配与展示，绝不作为合并键。实时事件缺少证据 id 且指纹不唯一时，保守地建为新规范事件，不做猜测式合并。
- 日志费用按范围计、并集计费；跨线共享的跨区日志在最优解中被自动复用（三线实例中费 3 的 `LOG-SPAN-12` 同时服务 L1/L2）。
- 目录清单、最终快照在任何策略中都不构成连续性证明；配额、证据任一不满足且无重叠可行解时，对应线保留原采集线并输出可操作的缺口清单。
