# 收货分节工作流（sqlite3-ruby）

本目录在 `sparklemotion/sqlite3-ruby` 2.10.2 快照上，用 gem 提供的 `SQLite3::Database`
实现了任务描述的收货分节办理流程，并附带可直接运行的端到端场景与 minitest 验收套件。
没有修改 sqlite3 gem 本身的任何源码或扩展。

## 运行方式

```bash
# 验收套件（9 个用例、154 条断言，含真实线程与两个连接的锁竞争）
bundle exec ruby -Itest test/test_receiving_workflow.rb
# 或不依赖 bundle（使用 .gsb 中预装的 minitest 与工作区自带扩展）
ruby -Itest test/test_receiving_workflow.rb

# 端到端叙事脚本：打印全过程轨迹，19 项核对，全部通过时退出码为 0
bundle exec ruby receiving_scenario.rb
ruby receiving_scenario.rb
```

场景数据库默认生成在 `.gsb/tmp/receiving-scenario/`（每次运行先清空），
可用 `RECEIVING_SCENARIO_DIR` 覆盖。测试使用 `Dir.mktmpdir` 下的临时库，互不干扰。

## 文件清单

- `lib/receiving_workflow.rb`：工作流引擎。
  - `Receiving::Store`：连接、pragma（`journal_mode=DELETE`、`foreign_keys=ON`、
    `extended_result_codes=true`、`busy_timeout=0`）与 schema。
  - `Receiving::Batch`：一个批号的最外层事务；`section` 用独立 `SAVEPOINT`
    办理分节并捕获原生约束码；`withdraw_section!` 按登记行号逆序补偿撤节；
    `finalize!` 把正式回单放入同一事务；`commit!` 只重发 `COMMIT` 并对原生
    `SQLITE_BUSY(5)` 做等待重试，逐次记录 `CommitAttempt`。
  - `Receiving::SectionContext`：分节写入、原生 `last_insert_row_id` 登记与
    逆序删除清单。
  - `Receiving::ReviewGate`：在独立线程内打开第二个连接，执行
    `BEGIN; SELECT ...` 持有独立读事务与 SHARED 锁，并支持在该读快照上查询、
    `release!` 结束读事务。
  - `Receiving::WaitView`：BUSY 窗口内“写连接事务内计数 + 审阅连接快照计数”。
  - `Receiving::Service`：两段叙事的编排（短单、缺品种对照、凭据引用、
    东/西箱链式撤节对照）与重开后的批号查询、漏回单补开、
    `verify_correspondence!` 对应核对。
- `test/test_receiving_workflow.rb`：规格逐条对应的 minitest 套件。
- `receiving_scenario.rb`：可读的端到端脚本与退出码核对。
- `receiving.rb`：根级便捷入口（`require_relative "lib/receiving_workflow"`）。

## 规格对应

| 任务要求 | 实现位置 | 验收 |
| --- | --- | --- |
| 使用 sqlite3-ruby、回滚日志模式 | `Store#initialize` 设置 `journal_mode="DELETE"` | `test_database_uses_rollback_journal_mode`；脚本场景一第 1 项 |
| 延期外键允许后节补品种 | `shipment_items.product_id` 为 `DEFERRABLE INITIALLY DEFERRED`；第 1 节插货件 1→品种 2，第 3 节才插品种 2 | `test_short_order_...`；脚本场景一 |
| 立即唯一冲突只拒可单独退的一节 | `UNIQUE(batch_no, shipment_no)` 立即生效；`Batch#section` 捕获 2067 后 `ROLLBACK TO SAVEPOINT`+`RELEASE`，仅该节记 `returned_unique` | 短单用例断言第二节 `code=2067`、其余两节仍通过、货件 1 仅一条 |
| 分节通过只能暂签，最外层落库才有正式回单 | 业务行 `state='provisional'`、`section_log=provisional_signed`；`receipts` 行在 `finalize!` 中与业务同一事务插入，提交前对其他连接不可见 | BUSY 窗口审阅快照计数全 0；提交后回单为 `RCPT-B1001/issued/seq=2` |
| 审阅持独立读交易与共享锁，首次写提交实际返回 BUSY，等待期不重做分节 | `ReviewGate` 线程；写连接 `busy_timeout=0`，首次 `COMMIT` 经 `SQLite3::BusyException` 捕获原生码 5；回调中采样 `run_counts` 并 `sleep` | `test_busy_window_...` 断言码 5、事务仍活跃、`-journal` 存在、新读者也被 BUSY 挡住、审阅快照为 0、计数前后均 `{1=>1,2=>1,3=>1}`；多次随机种子稳定通过 |
| 真正的延期外键失败整批退回，原连接承接下一批 | 缺品种对照不补品种，提交时 787 → `BatchRolledBack` → `ROLLBACK`；同一 `Store` 再跑 `B-AFTER-ROLLBACK` 与 `db.transaction` 普通用法 | `test_missing_product_...` 断言 787、九张表对该批零残留、下一批落库、普通事务块正常 |
| 漏回单重开按批号查回原货件与品种 | `Service#find_batch_snapshot` 按 `batch_no`  JOIN 品种；`delete_receipt!` 后 `Service.reopen` | `test_lost_receipt_after_commit_is_recoverable...`；脚本场景一恢复与幂等补开 |
| 东箱暂签实际号 1 后退节，西箱后来也用 1 | `credential_order!` 第 1 节东箱 `actual_no=1/credential=CRED-EAST-OLD`，`withdraw_section!` 删除；第 2 节西箱 `actual_no=1/credential=CRED-WEST-REAL`；`UNIQUE(batch_no, actual_no)` 允许复用 | `test_stale_east_credential...` 断言仅西箱留存且号为 1 |
| 混合引用西箱真凭据与迟到东箱旧凭据的来件节整节退回；西箱单凭据记录可正式查到 | `arrival_sections` 的两个凭据外键为**立即**外键（引用 `boxes(credential)`）；混合节插入即 787，保存点回滚记 `returned_reference`；西箱-only 节提交 | 同用例断言 `section 3 code=787`、`arrival_sections` 仅西箱一条、JOIN 到“西箱/CRED-WEST-REAL” |
| 等待提交时有撤节签：东箱+检测+说明三级同撤，西箱+西检留同批 | `cascade_batch!(withdraw: :east)` 在首次 BUSY 回调中 `withdraw_section!(1)`，按登记顺序逆序删除 `inspection_notes → inspections → boxes`；BUSY 前后计数 `[2,2,1]→[1,1,0]` | `test_cascade_withdraw_east_during_busy...` 重开后仅西箱+`INS-WEST-1`，东箱三行 id 均不存在，状态 `[withdrawn, committed]`，提交码 `[5,0]` |
| 撤西箱对照最终只留东箱及其检测、说明 | `cascade_batch!(withdraw: :west)` 镜像 | `test_withdraw_west_control...` 断言仅东箱、`INS-EAST-1`、东说明且关系完整 |
| 重开后行号、真实关系、分节状态、各次原生提交结果彼此对应 | 业务表使用 `INTEGER PRIMARY KEY AUTOINCREMENT` 保证撤销后行号不复用；`section_log`/`commit_events`/`receipts` 随批落库；`Service.verify_correspondence!` 比对期望分节终态、`[seq,code,outcome]` 台账与每个登记行号的存废 | 每个场景重开后调用核对；`test_reopen_reconciles_multiple_batches...` 同库两批 + `PRAGMA foreign_key_check` 为空 |

## 关键设计说明

- **两种外键粒度**：跨分节补品种的关系用 `DEFERRABLE INITIALLY DEFERRED`，
  失败点在最外层提交，失败即整批；来件对既有箱凭据的引用用立即外键，
  失败点在分节 INSERT，配合 SAVEPOINT 只退该节。
- **BUSY 重试不重放业务**：`Batch#commit!` 的循环只再次执行 `COMMIT`；
  分节执行次数由 `Batch#run_counts` 与 `section_log.run_count`（并有
  `UNIQUE(batch_no, section_no)`）双重约束，BUSY 等待期间计数不变。
- **撤节与退节的区别**：办理中立即约束冲突走保存点回滚（节从未成立）；
  已暂签通过后收到撤节签走基于行号清单的补偿删除（节状态留痕为
  `withdrawn`）。箱链三行登记在同一分节清单中，逆序删除保证依赖完整。
- **原生提交结果留痕**：BUSY 尝试的 `code=5` 行在仍活跃的外层事务内写入
  `commit_events`，随重试成功的提交一起落库；成功的 `code=0` 行在提交后
  补记。重开后 `commit_events` 的码序列与内存 `CommitTrace` 完全一致。
- **隔离运行**：各叙事/对照使用独立临时库文件；全局唯一凭据（`credential`、
  检测 `code`）代表真实凭据令牌，镜像对照本就是另一次独立办理。

## 环境备注

工作区预置的原生扩展 `lib/sqlite3/sqlite3_native.bundle`（与
`.gsb/sqlite-native/sqlite3_native.bundle` 相同）动态链接 macOS 系统
`/usr/lib/libsqlite3.dylib`（运行时 3.54.0），而编译期常量
`SQLite3::SQLITE_VERSION` 为随 gem 源码的 3.51.0。因此上游自带的
`test/test_sqlite3.rb#test_compiled_version_and_loaded_version`
在该预置环境下会有一条与本任务无关的版本断言失败；本工作流依赖的
结果码（5/787/2067）与锁行为在两个版本上一致，验收套件与场景脚本均通过。
