# 仪表架批次通知协调层（`pyvisa.batchrack`）

本目录在 PyVISA 之上实现了题目要求的「一条状态通知只触发一次读清、多路收件员按各自批次清单领取」
协调层，并附带一个本地固定顺序的小样与 pytest 验证。全部机制基于真实 PyVISA 设施：

- 内存驱动 `MemoryRackLibrary` 是一个真正的 `pyvisa.highlevel.VisaLibraryBase` 子类，
  可直接传给 `pyvisa.ResourceManager(...)`，经 `rm.open_resource("MEM::RACK0::INSTR",
  resource_pyclass=BatchRackInstrument)` 打开真实的 PyVISA 资源；
- 状态通知走标准队列事件 `Resource.wait_on_event(EventType.service_request, ...)`，
  得到的是真实 `pyvisa.events.Event`，由 `NotificationEvent` 包装并统计关闭次数；
- `instrument.read_stb()` 是**非破坏看一眼**，不计领取、不清厂态寄存器；
- 厂态寄存器（FSR）的读清是厂商扩展方法 `BatchRackInstrument.read_clear_factory_status()`，
  驱动侧每次实际取数都递增 `fetch_count` 并写入 `fetch_log`。

## 运行验证

```bash
# 固定顺序小样（80 项断言 + 计数器核对 + 审计轨迹打印），成功退出码 0
.venv/bin/python batch_rack_sample.py

# 完整测试（含小样场景与超时/断开/并发/陈旧事件等边界）
.venv/bin/python -m pytest pyvisa/testsuite/test_batchrack.py -q

# 与既有 PyVISA 测试一起跑（CLI 测试需要 .venv/bin 在 PATH 上）
PATH="$PWD/.venv/bin:$PATH" .venv/bin/python -m pytest pyvisa/testsuite -q \
  --ignore=pyvisa/testsuite/keysight_assisted_tests
```

## 小样固定时间线与核对口径

`batch_rack_sample.run_scenario()` 用脚本化步骤消除线程时序不确定性，顺序如下：

1. 作业 A（`CMD-A-0001`，位 0）、B（`CMD-B-0001`，位 1）经 PyVISA `write`
   发出 `BATCH:START ...` 原仪表命令；收件员甲/乙分别注册批次清单 `[A]`、`[B]`。
2. 第 1 条通知 `seq=1`，寄存器字 `0x03`，A/B 完成位合并到一次通知。
   中途三次 `read_stb()` 普通查看（返回影子状态 `0x43/0x00/0x41`）均不清位。
3. A 的等待在「通知已到达、读清结果尚未登记」的精确闸门上确定性超时
   （`BatchWatch.expire`），此时无任何读清发生。
4. `claim_event(ev1)` 触发**唯一一次读清**（`CLM-001`，fetch #1，字 `0x03`），
   回执按驱动给的位位置 + 原命令编号解码出 A、B；扇出只投递给仍在等待的 B。
5. A 事后用 `claim_source("A")` 按实际来源号重领原批，命中缓存
   （`served_from_cache=True`，仍绑定 `seq=1/CLM-001`），取数次数不增加。
6. 新批 C（`CMD-C-0002`，复用位 0，字 `0x01`）作为 `seq=2` 到达；
   仍持有旧 `seq=1` 事件对象的晚醒监听者先经旧事件领取 → 仅缓存重放
   （A/B、状态字 `0x03`），**零取数**，C 的 `0x01` 仍留在寄存器中；
   随后 C 的正式领取才是 fetch #2（`CLM-002`），回执只归 `seq=2/CMD-C-0002`。
7. 作业 D（`CMD-D-0003`，位 2，字 `0x04`，`seq=3`）已领到真实 PyVISA 事件，
   在发出 FSR 请求前 `driver.drop_session()` 模拟断链；领取抛 `BatchDisconnected`，
   无取数，D 的位保留在设备寄存器，事件以 `disconnect:session-256` 归因结束。
8. `duty.reopen()` 打开**新会话**（句柄 256→257）；`reconcile(["A","B","C","D"])`
   经一次非清除的设备回执查询发现 A/B/C 旧回执仍可查（`adopted`），
   D 无旧回执 → 生成 `PendingVerification`（待核，带最后状态字 `0x04` 与 `seq=3`）。
9. 旧监听程序 `LegacyRawListener` 只用原生 `wait_on_event` 等待新会话上的
   `seq=4`（作业 L）原事件，关闭后仍无任何读清/ peek。

小样末尾的精确计数器（测试中同样断言）：

| 计数器 | 期望值 | 含义 |
| --- | --- | --- |
| `driver.fetch_count` / `fetch_log_count` | 2 | 仅 CLM-001、CLM-002 两次实际读清 |
| `driver.stb_peek_count` | 3 | `read_stb` 普通看一眼次数 |
| `driver.receipt_query_count` | 1 | 重开后对账的设备回执查询 |
| `len(driver.receipt_journal)` | 3 | 设备侧读清回执 A/B/C |
| `driver.context_close_count` | 4 | 四个通知事件上下文各关闭一次（seq 1..4） |
| `NotificationEvent("seq1-AB").close_count` | 2 | 主领取路径关一次 + 晚醒监听者再关一次 |
| `ev2/evD.close_count` | 1 | C 事件、D 断开事件各关闭一次 |

`AuditLedger` 记录每一次 `external_read_clear`（带 `claim:CLM-00x` 归因与
`fetch_no`）、`read_clear_failed`（`claim:CLM-003` + `connection_lost`）、
`event_end`（原因分别为 `claim:CLM-001`、`legacy-stale-listener-wake`、
`claim:CLM-002`、`disconnect:session-256`）以及等待超时/取消、投递、重开、
对账与待核。`batch_rack_sample.py` 打印完整 `ledger.render()` 轨迹。

## 主要 API

- `MemoryRackLibrary(...)`：内存 PyVISA 后端 + 仪表状态模型与计数器；
  `register_job` / `arrive` / `post_notification` / `read_factory_register` /
  `query_receipts` / `drop_session` / `reset_factory_register`。
- `BatchRackInstrument`：PyVISA `MessageBasedResource` 子类，增加
  `read_clear_factory_status()` 与 `query_device_receipts()`、`start_batch_command()`。
- `BatchRackDuty.open(driver)`：建会话、启用 SERVICE_REQUEST 队列事件；
  `watch(...)` 注册收件员批次清单；`receive_event()` 只收事件不领取；
  `claim_event(event, claimant=...)` 执行 epoch 去重 + 会话级单飞读清 + 扇出；
  `claim_source(source_no, claimant=...)` 按来源号重领缓存回执；
  `close_event(event, cause=...)` 关闭并记账；`drop_connection()` / `reopen()` /
  `reconcile(old_sources)` 处理断开与重开对账；`caller_report()` 输出
  「实际作业来源号 + 状态字」报告。
- `BatchWatch`：`expire()` 确定性超时、`cancel()` 取消、`wait(timeout=...)`
  真实线程等待；超时/取消只影响投递状态，不删除已到回执。
- `NotificationEvent`：以驱动原序号 `seq` 为身份（值/位相同的后通知仍是新对象），
  `close_count` / `close_reasons` 可直接核对。
- `LegacyRawListener`：不依赖协调层的旧程序写法，只等原始 PyVISA 事件。

## 关键不变量

1. 每个通知 `seq` 唯一；相同状态字/位模式的后通知有自己的序号、命令号与回执。
2. 同一通知 epoch 在同一会话至多一次实际读清（`_settled_epochs` + 会话级
   `RLock` 单飞）；并发领取与延迟领取都回放缓存。
3. 事件身份绑定 `seq` 与驱动给出的 `(位位置, 原命令编号)` 关联；陈旧事件的领取
   永远不会读到/清掉更新 epoch 的位。
4. 回执按实际作业来源号缓存；等待超时或取消不丢报告，重领不触发第二次取数。
5. 断链发生在读清请求之前：取数计数不增加、寄存器位保留、事件按断开归因结束；
   重开是新会话，能查到旧设备回执则采纳，查不到的旧批置「待核」。
