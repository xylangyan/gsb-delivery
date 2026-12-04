# PStore 停机事务只读复核报告

Case: `GSB1109-PERSONAL-60012`  
实验环境: macOS arm64, Ruby `4.0.7` (`RUBY_VERSION`), 仓库内 PStore `0.3.0`  
PStore 源码: `lib/pstore.rb`, SHA-256 `430d7824c8e49802...`，Git 提交 `1c6b7ee33a8d5e5a28ffb7012463b82bbb4591c1`  
报告位置: `FORENSIC_REVIEW.md`（同内容副本可放入 `forensic-review/REVIEW.md`）  
生成时间: 见 `forensic-review/evidence-manifest.json` 的 `generated_at_utc`（最终重建 `2026-12-04T17:58:00Z`）

> 访问边界：当前会话无法枚举题目上级目录 `.../control/questions/GSB1109-PERSONAL-60012`（目录 `readdir` 返回 `EPERM`，但 `stat` 可读），工作区内也没有预置的真实副本或操作单。因此本报告按题面要求，在 `workspace/forensic-review/` 内使用自行生成的 Integer、String、Array、普通 Hash 建立等价本机样本，并实际运行仓库中的 PStore 锁、fast 保存、ultra_safe 临时文件与 rename 路径。以下是可重复验证的实验结论和判定规则；未访问、回写或重放任何所谓原业务卷。

## 1. 复核结论

| 事务/材料 | 严格 PStore 边界判定 | 证据状态 |
|---|---|---|
| `T0` 长原账 `O` | 肯定是完整基线 | 实际由 PStore 普通提交生成；整文件是一个完整 Marshal Hash，长度 `10658`，SHA-256 `3a69cb5112cfdc99689b47dc58adf23becaf76b03ff581cf7b1f1f4e214ca0df` |
| `T1` P1：缩短 `short_field` 的 fast 事务 | **不能签为“肯定完整发布”；属于“新值已完整到达正式路径、可只读解析，但 fast 提交尾边界未完成”的可能发布** | 正式文件仍为 `O` 长度；`[0,9141)` 逐字节等于完整事务 `A`；`[9141,10658)` 是 `O` 的同偏移旧尾；没有 `truncate` 事件 |
| `T2` P2：改 `other_cell` 的 ultra_safe 事务 | **在冻结的正式路径上一定尚未发布** | 临时文件 `B` 完整，长度 `10676`，SHA-256 `db1a9ecccb266dfe541687b4a7b98bb2145531f6f71410174c17d2132e125af1`；正式路径仍指向 `O`，SHA-256 与原账相同；没有 `rename` |
| `T2+` P5：同一 B 值但允许走完 ultra rename | 肯定完整发布（正面对照） | `E6-ultra-completed-B-after-rename.pstore` 与 B/E2 temp 逐字节相同；正式 inode 从 `312011358` 切换为 temp inode `312011359`，rename 后临时路径消失 |
| `T3` 对照 C：完整 fast 提交 | 肯定完整发布 | `completed-C.pstore` 与规范 `C` 逐字节相同，长度 `9155`，SHA-256 `0c925070ed9b71259326894144f1d9f09a6030868bb33f2be9d4a8987014f1f7` |
| `T4` 同值 S 的真实写入 | 肯定完整发布 | fast `write` 返回 `425`，随后 `truncate(425)`；最终 `S` SHA-256 `b0c23bbdce8264eec5ac12518003137c747d10b80c761f7cc788899168969aec` |
| `T5` 第二次形成同一 Marshal 值 S | 该事务走了 **跳过写入**；文件层面不能单独证明其发生 | PStore 记录原大小/校验和与新值均相同，`pstore_skip_write=true`，无任何 write/truncate/rename 策略事件；前后 inode、大小、哈希不变 |

一句话：**P1 的字节前缀是完整的新事务，但“前缀可被只读打开”不等于 PStore 的 fast 提交已完成；P2 的临时副本是完整事务，但 ultra_safe 的正式发布点是 `rename`，在该边界之前正式路径仍属于旧账。**

## 2. 可复核入口

重新生成全部材料（会重建 `forensic-review/`，只写该目录）：

```bash
ruby tools/forensic_lab.rb
```

只校验当前证据包，不重新生成、不触碰业务卷：

```bash
./tools/verify_evidence.sh
```

单独复现真实多进程锁/inode 审计：

```bash
ruby tools/lock_identity_audit.rb
cat forensic-review/verification/lock-audit.json
```

主要证据位置：

- 机器可读总清单：`forensic-review/evidence-manifest.json`
- 五份进程工单：`forensic-review/operation-sheets/P1-fast-shorten-operation-sheet.json`、`P2-ultra-change-other-cell-operation-sheet.json`、`P3-same-value-real-write-sheet.json`、`P4-same-value-skip-write-sheet.json`、`P5-ultra-complete-rename-control-sheet.json`
- 阶段断言：`forensic-review/phase-results/*.json`
-  Exhibits：`forensic-review/exhibits/`
- 字节校验和：`forensic-review/SHA256SUMS`
- 锁审计日志：`forensic-review/verification/lock-audit.log`

`verify_evidence.sh` 已实际通过：`SHA256SUMS` 全部 `OK`、关键 `cmp` 全部通过、Ruby 断言全部通过、锁/inode 审计 `all_passed=true`。

## 3. PStore 实际行为约束

结论来自仓库源码，而不是日志顺序推断：

- 事务开始时以读写方式打开正式路径并取 `File::LOCK_EX`；只读事务取 `File::LOCK_SH`。取得锁后还会执行 `File.identical?(file, filename)`；若 ultra_safe 的 rename 已替换路径，旧句柄身份不一致就关闭并重试。见 `lib/pstore.rb:639`。
- 提交时先 `Marshal.dump(@table)`，只有新字节数或 SHA-512 与加载时记录的原大小/校验和不同才写盘；完全同值会跳过写入。见 `lib/pstore.rb:699`。
- fast 策略在**同一个已锁定 inode/句柄**上依次 `rewind`、`write(data)`、`truncate(data.bytesize)`。见 `lib/pstore.rb:732`。
- ultra_safe 策略在同目录创建 `#{@filename}.tmp.#{pid}.#{rand}`，对**临时 inode** 加排他锁、完整写、`flush`、`chmod`，最后 `File.rename(temp_filename, @filename)`；正式路径的原子身份切换发生在 rename。见 `lib/pstore.rb:715`。
- 每个写事务在 `transaction` 的 `ensure` 中关闭文件句柄；锁随打开文件描述符/进程结束释放。见 `lib/pstore.rb:570`。

真实锁审计（独立 fork 进程）给出三项硬证据：

1. 一个进程持有同一 inode 的 `LOCK_EX` 时，另一进程 `LOCK_EX|LOCK_NB` 获得失败；本 Ruby 实测非阻塞竞争返回 `false`，结果 JSON 为 `{"acquired":false,"flock_return":false,...}`。
2. 持锁句柄仍指向旧 inode 时，`rename` 后路径指向新 inode；持锁进程报告 `File.identical?(file, path)=false`，而新路径上的非阻塞锁可以获得。
3. 实际调用 `PStore#open_and_lock_file` 的等待者在旧锁释放后取得旧 inode，发现身份不一致，循环后返回 rename 后的当前 inode（最终 `identical_to_path=true`）。

因此，锁不是日志里的“先后标签”，而是绑定具体 inode 和打开句柄的序列化边界。

## 4. 长原账与两份关键中断材料

样本顶层是普通 Hash，包含一个 72 项的普通 Array 台账、字符串、整数和普通 Hash；没有 Symbol 作为 Marshal 样本值，也没有 Time/Proc/自定义对象。

### 4.1 原路径身份与字节区间（最终一次运行）

设备号均为 `dev=16777240`。重新运行会改变 inode、PID 和随机临时名，但 Marshal 字节与 SHA-256 不变；当前包的完整 `stat` 身份在 manifest 中。

| 角色 | 原路径 | dev:inode | 大小 | SHA-256 / 区间 |
|---|---|---:|---:|---|
| 原账 `O` 源文件 | `forensic-review/runs/baseline/original.pstore` | `16777240:312011332` | `10658` | `3a69cb51…4ca0df` |
| P1 冻结正式路径源（P1 PID `55531`） | `forensic-review/runs/p1-fast/formal.pstore` | `16777240:312011342` | `10658` | 整文件 `b03a3479…b38534` |
| P1 新前缀 `A` | 区间 `[0,9141)` | 同上 | `9141` | `a25897ff…d17f2`，等于 `exhibits/canonical-P1-A.marshal` |
| P1 旧尾 | 区间 `[9141,10658)` | 同上 | `1517` | `fd90313d…7c5344`，等于 `O[9141,10658)` |
| P2 冻结正式路径（P2 PID `55533`） | `forensic-review/runs/p2-ultra/formal.pstore` | `16777240:312011350` | `10658` | `3a69cb51…4ca0df`，仍为 O |
| P2 完整临时副本源 | `forensic-review/runs/p2-ultra/formal.pstore.tmp.55533.776704` | `16777240:312011351` | `10676` | `db1a9ecc…125af1`，等于规范 B |
| P2 正式路径副本 | `exhibits/E2-formal-still-original-old-tail.bin` | 副本身份见 manifest | `10658` | 与 O `cmp` 通过 |
| P2 临时副本 | `exhibits/E2-ultra-temp-complete-copy.bin` | 副本身份见 manifest | `10676` | 与临时源 `cmp` 通过 |
| P5 ultra rename 完成对照（PID `55534`） | `forensic-review/runs/ultra-complete/formal.pstore` | rename 后 `16777240:312011359`（原 O inode `312011358`，temp inode `312011359`） | `10676` | `db1a9ecc…125af1`；副本 `exhibits/E6-ultra-completed-B-after-rename.pstore` |

区间采用半开区间 `[start,end)`；对应 1-based 闭区间已写入 `phase-results/p1.json` 和 `phase-results/p2.json`。

P1 的字节关系可逐字复算：

```text
formal_P1[0, 9141)      == Marshal.dump(P1_TABLE)   # 完整缩短字段后的 A
formal_P1[9141, 10658)  == O[9141, 10658)            # fast 覆盖前的同偏移旧尾
File.size(formal_P1)    == O.bytesize == 10658       # truncate(9141) 未执行
formal_P1 inode before  == formal_P1 inode after      # fast 不换文件身份
```

P2 的字节关系为：

```text
temp_P2[0,10676) == Marshal.dump(P2_TABLE)            # 只改 other_cell，保留长 short_field
formal_P2 bytes  == O bytes                           # rename 未执行
formal_P2 inode  == 加载 O 时的 inode                  # 路径未切换到 temp inode
```

P5 正面对照把同一 B 值走完 rename：rename 前正式路径 inode 为 `312011358`，temp inode 为 `312011359`；`File.rename` 后正式路径 `stat ino=312011359`，原 temp 路径不存在，最终正式文件与 E2 temp、规范 B 三方 `cmp` 一致。这反向界定了 P2：字节内容虽已在 temp 中完整存在，但只有发生这个 inode 切换后，ultra_safe 事务才算在正式路径完整发布。

## 5. 两份副本能否属于同一组历史

**可以，但只有在“P2 的 ultra 边界先结束/进程与锁释放，随后 P1 在仍为 O 的正式路径上到达 fast 边界”这一类带停机/恢复间隔的顺序下，两份材料才同时成立。** 该顺序已实际重建到：

- `forensic-review/runs/pair-reconstruction/legal-P2-then-P1-formal.pstore`（dev:inode `16777240:312011391`）
- `forensic-review/runs/pair-reconstruction/legal-P2-then-P1-formal.pstore.tmp.55545.909881`（dev:inode `16777240:312011392`）
- `forensic-review/exhibits/claimed-pair/formal-path-copy-E1-state.bin`
- `forensic-review/exhibits/claimed-pair/temp-copy-E2-state.bin`

自动断言结果：

```text
legal final formal == E1: true
legal temp         == E2: true
P2 did not rename : true
```

合法机制是：

1. P2 先取得正式 O 的 `LOCK_EX`，加载 O，改 `other_cell`，在独立 temp inode 写完完整 B，但停在 `File.rename` 前。此时正式路径仍是 O，P2 临时文件已留在目录中。
2. 若 P2 进程被停止后又被杀死/机器停机，或其句柄以其他合法方式关闭，内核释放旧 inode 上的 `flock`。单纯 `SIGSTOP` 且进程仍存活时锁不会释放，P1 会阻塞，不能进入写入阶段。
3. 因为 P2 没有 rename，正式路径的目录项和 inode 仍是 O。P1 随后取得同一 inode 的排他锁，加载纯 O，缩短 `short_field`，执行完整 `write(A)` 后停在 `truncate` 前。
4. 最终目录同时出现 E1 形态的正式文件和 E2 形态的 temp；两者都源自同一个 O 分支，且 P2 的修改从未进入正式路径，所以不会污染 P1 的 base。

**相反，同一路径上“P1 先到 E1，P2 随后仍用该正式路径提交 B-alone”的顺序被字节证据排除。** 实验重建了该冲突顺序：

- P1 留下 `A 前缀 + O 旧尾` 后，P2 以读写事务打开同一正式文件；
- PStore 的 `load_data` 读取整个文件并调用 `Marshal.load`。在 Ruby `4.0.7` 实测中，完整 A 前缀会被解析，后续残留尾被忽略，因此 P2 加载到的是已缩短 `short_field` 的 A；
- P2 再改 `other_cell`，其临时值必然是 `A+B` 合并事务，长度 `9159`，SHA-256 `f22acdb0edc572e48f9c6f7c56a78e1ea11f874380a5e738d851b9b094d296a9`；
- 它不等于观察到的 E2 `B-alone`（长度 `10676`，SHA-256 `db1a9ecc…`）。

对应断言全部通过：

```text
P1-then-P2 temp is combined A+P2 B : true
combined temp differs from E2 B-alone: true
combined temp retains P1 short field : true
combined temp contains P2 other cell : true
```

若 P1 仍持有锁，则标准 PStore 的 P2 根本不能完成 `open_and_lock_file` 并进入生成 temp 的提交阶段；若 P2 曾先完成 rename，则正式路径会变成 B inode，P1 后续前缀的旧尾应来自 B 而不是 `O[9141,10658)`。E1 的尾区间与 O 逐字节相同，也排除了“该正式 inode 此前已被 B rename 替换并再被 fast 覆盖”的同身份历史。

所以配对核验的结论是：

- 把两份副本当作**同一停机事件后收集的一组证据**，并允许进程终止/重启造成锁释放间隔：**可配成一组历史，合法顺序为 P2 边界 → 锁释放/停机间隔 → P1 边界**。
- 若工单或可信时钟声称两个进程在同一未中断运行中并发到达这两个边界、且绑定同一 `@filename` 和同一 inode 世代：**配不成**。相冲证据不是日志顺序，而是锁归属、rename 的 inode 切换、E1 旧尾等于 O，以及 P1 之后加载混合文件会产生 `A+B` 而非 E2 的 `B-alone`。

## 6. 只读重开对照：成功不能签某个发生

控制样本 `C` 让“不完整发布形态的前缀”恰好等于另一条已完成事务：

- 已完成 C：`forensic-review/exhibits/E3-control-completed-C.pstore`，长度 `9155`，SHA-256 `0c925070…`。
- 中断形态：`forensic-review/exhibits/E3-control-interrupted-prefix-equals-C.bin`，长度 `10658`，SHA-256 `82aa57ef43ce235428bbc2cae5461128374625fe7a9bd7aac30fb8dcdca13270`。
- 其中 `[0,9155)` 提取为 `E3-control-prefix-C-extracted.bin`，与已完成 C 用 `cmp` 证明逐字节相同。
- 对整个中断文件执行 `PStore.new(...).transaction(true)` 成功，读回 `short_field="C-CONTROL-PREFIX-COMPLETE"`、`other_cell="OLD-OTHER-CELL"`。
- 但严格 fast 完成谓词为假：

```ruby
interrupted_bytes.size == C_bytes.bytesize && interrupted_bytes == C_bytes
# false because size is 10658 and whole-file SHA differs
```

原因已用探针和正式阶段双重确认：当前 Ruby 的 `Marshal.load` 能消费完整顶层 Marshal 对象并忽略其后残留字节；PStore 只读路径又直接把 File/数据交给 `Marshal.load`。因此只读重开成功只证明“存在一个可解析的完整 Marshal 前缀/值”，不能证明：

- fast 的 `file.truncate(new_size)` 已执行；
- `save_data_with_fast_strategy` 已返回；
- 事务块的提交流程已正常结束；
- 锁已按正常路径关闭释放；
- 该字节一定来自某一条具名进程/工单，而不是另一路径的完整事务、副本拼接或后续读取看到的前缀。

额外两个指定字节边界进一步界定误判：

- `E3c-partial-only-k-incomplete-marshal.bin`：仅写入 C 的前 `9091` 字节；`Marshal.load` 失败：`ArgumentError: marshal data too short`。
- `E3b-partial-shared-k-splice-equals-old-O.bin`：指定局部写计数 `k_shared=9027`，切点位于 O/C 共同的长台账区域且在差异字段之前；覆盖后文件与原 O 逐字节相同（SHA-256 `3a69cb51…`），只读重开返回旧 O。这说明一次“意图写 C 的局部写”也可能因为写入前缀与旧账前缀相同而在文件上不留差异；只读成功只会再次确认旧账可读。

## 7. 相同 Marshal 值与跳过写入证据

`S` 样本为：

```ruby
S_TABLE = {
  "case_id" => "same-marshal-control",
  "numbers" => [1, 2, 3, 4, 5, 6],
  "text" => "SAME-MARSHAL-VALUE-" + ("m" * 220),
  "cell" => { "kind" => "ordinary-hash", "items" => ["alpha", "beta", "gamma"] }
}
```

规范 `Marshal.dump(S_TABLE)` 长度 `425`，SHA-256 `b0c23bbd…`。

**T4 真实写入分支**（独立子进程 P3）：

- 起始 `PRE_S` 文件大小 `629`；
- `save_data_decision`：`original_file_size=629`、`new_data_bytes=425`、大小和 SHA-512 均不等，`pstore_skip_write=false`；
- fast trace：`write_return=425`，`truncate(425)`，最终大小 `425`；
- inode 前后均为 `16777240:312011377`（P3 PID `55541`）；
- 证据副本：`forensic-review/exhibits/E4-S-after-real-fast-write.pstore`。

**T5 同值跳过分支**（另一个独立子进程 P4，操作单 `P4-same-value-skip-write-sheet.json`）：

- 打开的已是 T4 发布的 S；事务块只做读取，没有净表变化；
- `save_data_decision`：`original_file_size=425`、`new_data_bytes=425`、`size_equal=true`、`checksum_equal=true`、`pstore_skip_write=true`；
- `write_strategy_events=[]`，即没有 fast/ultra 写策略；
- 前后 inode、大小、SHA-256 完全相同；
- 证据副本：`forensic-review/exhibits/E5-S-second-transaction-skip-write.pstore`；
- `cmp E4… E5…` 通过，四份哈希一致。

这组对照分别证明：两次事务可以形成同一个 Marshal 值；其中先到的 T4 必须走真实 `write+truncate`，后到的 T5 会被 PStore 的大小/校验和短路。仅凭最终文件哈希或只读打开，无法区分“T5 是一次跳过写的完整事务”与“T5 未提交/中止/在 save 前停止，而文件一直是 T4 的 S”；本实验的进程内 trace 和操作单提供了发生性证据。

## 8. 未能判定项与至少两条合法解释

### U1：P1 的 A 是否算“已发布事务”

- 解释 A（与工单边界一致）：P1 的完整 `write(A)` 已到达正式路径，但停机发生在 `truncate(La)` 前；A 是可解析前缀，PStore fast 提交序列未走完。因此可称为“前缀级可见/可能发布”，不能称为“肯定完整发布”。
- 解释 B（证据收集/读取视角）：事后只读复核或另一 PStore 只读事务因 Marshal 忽略尾随字节而成功读到 A；这会制造“正式账本已经是 A”的表象，但该成功本身不补充 truncate/正常提交证据。实验第 6 节已逐字节复现。

在没有独立的 `truncate` 返回、文件最终长度或进程正常退出证据前，P1 应保持 `possible / not fully confirmed`，不应签成确定完成。

### U2：E1 与 E2 是否同属一组运行历史

- 解释 A（字节与锁均可容纳）：P2 ultra 边界先完成 temp、未 rename；P2 进程/锁在一次停机或终止后释放；P1 随后在仍为 O 的正式路径上完成 A 前缀写入但未 truncate。已用 `pair-reconstruction/legal-*` 实际生成并通过 `cmp`。
- 解释 B（证据集合跨时间/跨路径）：两份副本来自不同采集时刻、不同正式路径根或不同 inode 世代，事后被放入同一复核包；在操作单未把二者绑定到同一 `@filename` 和同一冻结 inode 时，不能要求它们构成一次并发执行。manifest 中同时记录源路径、realpath、dev、ino 和副本身份，正是为了排除这种混用。

若后续工单或可信时钟证明二者在同一未中断进程组、同一路径、同一 inode 世代中并发，则解释 A 也不成立，应判定材料相冲；冲突点是第 5 节列出的锁和 `A+B` 字节派生关系。

### U3：T5 跳过写入事务是否发生

- 解释 A：T5 的结果表与当前 S 的 Marshal 字节、长度、SHA-512 相同，PStore 按 `save_data` 条件跳过所有写；实验 trace 已直接记录该分支。
- 解释 B：T5 对应的进程在事务块结束前停止、调用 `abort`，或其操作根本未产生提交；文件未变化只是因为 T4 已把 S 完整发布。没有进程 trace/工单事件时，静态文件无法在这两种解释间选择。

## 9. 建议的只读复核动作（不对原卷回写）

1. 对真实材料先记录 `stat` 身份再复制：macOS 可用 `stat -f 'path=%N dev=%d ino=%i size=%z mode=%Lp mtime=%Sm' <path>`，并记录 `shasum -a 256`。
2. 对正式副本按区间切分：`[0, Marshal 完整前缀长度)` 与剩余尾部分别哈希；不要只对整文件做一次 `Marshal.load` 成功就下结论。
3. 对 ultra temp 单独 `PStore.new(temp).transaction(true)`，同时检查正式路径的 `stat ino` 是否等于 temp inode；只有 rename 后路径 inode 才应切换为 temp inode。
4. 用操作单事件核对是否存在 `truncate`、`rename`、跳过写判定；跨进程只采用锁/inode/字节派生约束，不把日志文件顺序或墙钟时间当总序。
5. 对无法排除的顺序，保留至少两条合法解释，标注为 `undetermined`；不要自动重放、修复或覆盖原始业务卷。

## 10. 本包复现实验的断言状态

- `p1.json`：6/6 断言通过。
- `p2.json`：7/7 断言通过。
- `ultra-complete.json`：7/7 断言通过（含 rename 后正式 inode 等于 temp inode）。
- `control.json`：8/8 断言通过。
- `same-write.json`：4/4 断言通过。
- `same-skip.json`：5/5 断言通过。
- `pair.json`：合法 P2→P1 重建为 true；P1→P2 同路径顺序与 E2 `B-alone` 不相容为 true。
- `lock-audit.json`：3/3 锁与身份审计通过。
- `SHA256SUMS` 与 `tools/verify_evidence.sh`：当前包独立校验通过，覆盖 E1–E6、关键 `cmp`、全部阶段断言和锁审计。
