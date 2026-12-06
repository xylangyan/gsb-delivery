# GSB1109-PERSONAL-60100 — 离线 CookieJar 交接与多班次出站核对

本题在 `sparklemotion/http-cookie` 快照上新增一套自包含的离线交接/核对系统。
它把原生 `HTTP::CookieJar` 导出为旧工具可读取的标准 `cookies.txt`（格式零改动），
用一份带字节绑定的“补件”恢复被整秒取整丢掉的亚秒时刻，再用同一份交接件
重放所有合成班次的出站顺序与成员；补件由两层许可（单条/批）经费用优化选出，
并能在撤去关键许可时定位到真实班次、时刻与首个差异字段/原记录。

所有主机（`*.gsb`）、路径、时钟（逻辑秒偏移 + 固定合成锚点 `2030-01-01T00:00:00Z`）
都是夹具，全程不发起任何网络请求。

## 一键复现

```bash
# 完整验收：求解最低费用补件 -> 绑定核验 -> 全班次回放 -> 撤许可诊断 -> 写证据
ruby verify.rb verify            # 或 ./bin/gsb-handoff verify；退出码 0 即全部通过

# 重新生成整个合成夹具包（标准 cookies.txt 由原生 CookiestxtSaver 写出）
ruby verify.rb build             # 或 ./bin/gsb-handoff build

# 只看最优补件与费用/枚举统计
ruby verify.rb solve

# 旧工具视角：只用整数秒标准文件、不装补件，展示取整/排序损失
ruby verify.rb legacy

# 撤去 A 的实际有效到期许可 P-A-EXP，输出诊断
ruby verify.rb diagnose --revoke P-A-EXP

# 全部测试（gem 原有 99 个 + 新增 18 个）与验收
./run_tests.sh
ruby -Itest -Ilib test/test_gsb_handoff_audit.rb
```

最近一次实测：新增套件 `18 tests, 4101 assertions, 0 failures`；
原有 `test_http_cookie.rb`（51 tests）与 `test_http_cookie_jar.rb`（48 tests）
全部仍通过；`verify` 的 15 项检查全部 `PASS`，退出码 0。

## 交付物

- `lib/gsb_handoff.rb` 与 `lib/gsb_handoff/`：实现库（仅依赖本 gem 与标准库）。
  - `clock.rb`：合成时钟；十进制偏移经 `Rational` 精确比较（`103.25`、边界 `103.5`）。
  - `binding.rb`：扫描标准文件物理字节，分配**记录出现号**、物理行号、
    `byte_start/byte_end` 与记录行 `sha256`；绑定不符抛 `BindingVerificationError`。
  - `supplement.rb`：补件模型（格式 `gsb-cookie-supplement/1`）；字段白名单
    仅 `created_at`、`expires_at`；`verify_bindings!` 先于一切恢复执行。
  - `document.rb`：标准文件装载；基础 jar 只含整数秒字段；`jar_with_overrides`
    克隆原生 store 结构并按记录合并多字段覆盖（同一记录的创建/到期互不覆盖）。
  - `outbound.rb`：在合成时刻用原生 `Cookie#expired?(time)`、
    `Cookie#valid_for_uri?` 选择，再用原生 `Cookie#<=>` 排序；按主机后缀收窄桶。
  - `diff.rb`：期望/实际完整顺序与成员比对，产出首个差异
    （`missing_member/extra_member/order_mismatch/field_mismatch`）及根因字段与绑定坐标。
  - `permissions.rb`：许可登记（`single` 恰好一个原字段；`batch` 整组；费用、
    登记序号 `seq`）；重叠槽位的值一致性检查。
  - `shift.rb`：班次/步骤/工单模型、`Replay` 引擎、每班次独立 jar 与不可变证据报告。
  - `optimizer.rb`：最低费用合法补件求解、登记序同费裁决、撤许可诊断。
  - `scenario.rb` / `builder.rb`：题面示例的合成场景（4004 条记录、4010 条许可、4 个班次）
    与夹具包生成器（期望顺序由生产回放引擎对真值状态计算，而非手写）。
  - `cli.rb`、`bin/gsb-handoff`、`verify.rb`：命令行与验收入口。
- `fixtures/gsb-handoff/`：冻结夹具包。
  - `handoff/cookies.txt`：原生 saver 产出的标准交接件（4005 行 = 头 + 4004 记录）。
  - `handoff/cookies.unvisited.txt`：字节相同（同 sha256）的“从未访问导出件”副本。
  - `bindings.json`：每条记录的出现号/字节/哈希与精确真值。
  - `permissions.json`：4010 条许可（10 条属少数同名组，4000 条常规记录各一条）。
  - `shifts.json`：4 个班次、15 个访问步骤及原生推导的完整期望顺序。
  - `scenario.json`：题面 canonical 常量与验收点。
  - `out/`：本次运行的 `solution.json`、`supplement.chosen.json`、`report.json`、
    `diagnosis-P-A-EXP.json`、`verify-summary.json` 证据。
- `test/test_gsb_handoff_audit.rb`：18 个 test-unit 用例（4101 断言）。
- `run_tests.sh`：一次性跑全部测试与验收。

## 关键协议

### 标准文件保持现有格式

`handoff/cookies.txt` 由未修改的 `HTTP::CookieJar#save(path, :cookiestxt)`
（即 `HTTP::CookieJar::CookiestxtSaver`）写出，仍是七列 Tab 分隔、
`expires` 为 Unix 整数秒、`# HTTP Cookie File` 头、`#HttpOnly_` 前缀规则不变。
测试 `test_standard_file_is_native_cookiestxt_and_roundtrips_byte_for_byte`
用原生 `CookiestxtSaver` 装载 4004 条后再序列化，断言与原文件**逐字节相同**
（装载 jar 关闭 gem 的 RFC 规模 GC 阈值，避免 50/域、3000/总量淘汰干扰夹具）。

整数秒的取整损失正是题面示例：A 创建于 `100.5`、`Max-Age=3`，真实到期 `103.5`，
文件第 1001 条记录（物理第 1002 行）的到期列是 `1893456103 = 锚点 + 103`（向下取整）。

### 绑定与装载顺序

补件每条写入都带 `{record_no, line_no, byte_start, byte_end, sha256}`，
指向标准文件中**实际记录出现号与字节**。装载流程固定为：

1. 按物理字节扫描标准文件，重建每个出现号的坐标与哈希；
2. `Supplement#verify_bindings!` 逐条核对坐标/哈希，任一不符即抛
   `BindingVerificationError`（含首个问题记录号与期望值/实际值），**此时不应用任何字段**；
3. 绑定全部通过后，才把获准的 `created_at`/`expires_at` 精确时刻写入克隆的原生 Cookie；
4. 用原生 jar 语义回放。

测试覆盖：补件哈希被改、标准文件字节被翻转，都会在恢复前被拒。

### 原生替换与排序规则

工单更正一律构造原生 `HTTP::Cookie` 并经 `jar.add` 登记；`HashStore` 以
`[cookie.domain, cookie.path, cookie.name]` 为键，同名/同域/同路径即整对象替换
（`for_domain` 不改变 HashStore 键）。出站顺序直接使用 `HTTP::Cookie#<=>`：

1. `name` 升序；2. `path` 越长越前；3. `created_at` 越早越前；4. `value` 字节序。

题面 G1 组据此得到关键反直觉结果：A（父域 `.g1-parent.gsb`，`created=100.5`，
值 `zzz-A-parent`）与 B（子域 `child.g1-parent.gsb`  host-only，`created=101.5`，
值 `aaa-B-child` 字节序更早）同名同路径；尽管 B 的值排序更早，创建时刻优先级更高，
所以 102 秒导出后 `http://child.g1-parent.gsb/` 的原生顺序是 **A(rec#1001) → B(rec#1002)**。
测试显式断言 `A <=> B == -1` 且 `B.value < A.value`，锁定这一 precedence。

合成时刻选择不调用带真实 `Time.now`  purge 的 `HashStore#each(uri)`
（否则 2030 锚点的夹具在真实 2026 时钟下虽不会过期，但基于真实时钟的边界判断无法
确定性回放）；`Outbound` 直接遍历 store 桶，以显式合成时刻调用原生
`expired?(time)` 与 `valid_for_uri?(uri)`，再 `.sort`。

### 多班次与证据隔离

- `S1-main-chain`：从导出件依次访问 `102.00`（子域/父域两个地址）、`103.25`、`103.50`，
  核对 A/B 顺序、103.25 仍有 A（真实到期 103.5 > 103.25）、103.5 精确边界已无 A
  （原生 `expired?` 为 `expires <= time`，等号即过期）。
- `S2-correction-b`：从 102 继续；`102.75` 按工单 `WO-B-REV2` 以同一作用域
  重登 B（新值 `aaa-B-child-rev2`、登记时刻 102.75、到期 1200），随后复核
  `[A, wo:WO-B-REV2]` 排序与 104 秒 A 消失。
- `S3-fresh-unvisited`：使用字节相同但从未被任何班次打开过的
  `cookies.unvisited.txt` 开班；`508` 工单 `WO-A2-EXP` 同作用域重登 A2 并把到期
  更正到 600，验证到期更正后的替换与重排（B2 `501.75` 早于新 A2 登记时刻 `508`，
  顺序变为 `[B2, WO-A2-EXP]`），601 秒工单项到期消失。
- `S4-bulk-scale`：4000 条常规记录分布在 `bulk-a/b/c.gsb` 三个域块
  （1000/1000/2000），分三个地址核对完整顺序与成员（名称零填充，原生按名排序）。

每个班次都从同一补件+同一文件字节构建**独立 jar**；工单变更只存在于该 jar。
每步的实际顺序以纯 JSON ref 快照存入 `ShiftReport`，后续步骤/班次不可改写。
测试把全部班次按逆序重放并与正序证据逐字节比较，结果一致。

比较分两种模式：组班次用 `:full`（顺序、成员身份与精确时间字段都必须等于冻结期望），
规模班次用 `:outbound`（请求携带的身份/作用域/值与原生顺序；常规记录时间为整数秒、
名称唯一，不依赖亚秒）。撤许可诊断刻意用 `:outbound` 闸门，使“无法核准”的首个
出站分歧落在题面的取整漏项时刻，而不是更早的元数据精度差。

### 两层许可与费用优化

许可 JSON 中每条许可有 `seq`（数组登记序的 1-based 序号）、`id`、`kind`、`cost`、
`entries`：

- `single`：必须恰好一个 `(record_no, field)` 原字段写入；
- `batch`：一组字段，选用即整组进入补件（不可只取其中一项）；
- 同一槽位被多个选中许可重叠时，它们授权的值必须是同一个已知原值，
  否则该子集非法（`OverlapConflict`，枚举时跳过并计数）。

求解算法（`Optimizer#solve`）：

1. 用空补件回放非规模班次，从所有失败步的首个差异收集**受影响记录**
   （本题为 4 个同名组记录 #1001/#1002/#2003/#2004）；
2. **活跃许可集** = 至少覆盖一条受影响记录的许可；4000 条常规记录的许可
   永不进入组合枚举；
3. 对活跃集枚举全部子集（本题 k=10 → 1024），先做重叠同值校验，
   再用克隆 jar 跑组班次回放闸门；
4. 对所有通过闸门的子集取最小 `[总费用, 选中 seq 排序数组]`（数组按 Ruby `<=>`
   字典序），费用相同即按许可登记先后裁决；
5. 用中选许可的并集生成带绑定坐标的 `supplement.chosen.json`；
   最终再对**全部班次（含 S4）**做一次完整回放与正式绑定装载。

本题冻结数据的最优解（已由测试锁定）：

```
cost = 11, tie_key = [11, [1,2,3,4,5]]
P-A-EXP(seq1, single, cost4, A.expires_at=103.5)   # A 真实有效到期的唯一许可
P-A-CRE(seq2, single, cost2, A.created_at=100.5)
P-B-CRE(seq3, single, cost2, B.created_at=101.5)
P-B-EXP(seq4, single, cost1, B.expires_at=900.25)   # 900.25 被取整为 900，全字段核对需要
P-G2-BATCH(seq5, batch, cost2, G2 四个时刻整组)
```

统计：注册许可 4010，受影响记录 4，活跃许可 10，枚举子集 1024，
一致性闸门 576，重叠冲突子集 448，排除的无关许可 4000。
规模测试另注入 5000 条只引用常规记录的许可（总数 9010），
活跃集仍为 10、枚举仍为 1024、被排除 9000、求解远低于 15 秒。
同费裁决、更便宜备选胜出、重叠冲突取舍、批许可整组采用均有独立迷你世界用例。

### 撤去 A 的实际有效到期许可

`verify` 用完整最优解减去 `P-A-EXP` 后做出站模式全量回放，并写
`out/diagnosis-P-A-EXP.json`。首个不能核准的结果正是题面要求的三元组+字段：

```
班次 S1-main-chain（真实主班次，非合成占位）
时刻 103.25；地址 http://child.g1-parent.gsb/
首个差异 missing_member；原记录出现号 #1001（物理行 1002，字节 61019..61076，sha256 6b474c82…）
字段 expires_at：期望真实值 "103.5"，标准文件取整值 "103"
原因：取整重建在 103.25 已过期，而 103.5 的真实到期使 A 在该时刻仍有效
```

对撤掉该许可后的登记册重新求解，结果为不可行，且显式报告未覆盖槽位
`[1001, "expires_at"]`。

## 题面要求追踪

| 题面要求（摘述） | 实现位置 | 证据 |
|---|---|---|
| 交给只认 cookies.txt 的旧工具、标准文件保留现有格式 | `builder.rb` 用原生 saver 写 `cookies.txt`；未改 `cookiestxt_saver.rb` | `test_standard_file_is_native_cookiestxt_and_roundtrips_byte_for_byte`；`fixtures/gsb-handoff/handoff/cookies.txt` |
| 从同一份交接件重做多班次出站核对 | `shift.rb` `Replay`；`shifts.json` 四班 15 步 | `test_one_supplement_passes_every_shift_with_strict_fields`；`out/report.json` |
| 补件只写获准的创建/真实到期时刻 | `supplement.rb` 字段白名单；`permissions.rb` 入口校验 | `test_single_permit_validates_exactly_one_field`；8 条补件条目均为两字段 |
| 绑定实际记录出现号和字节，先核绑定再恢复 | `binding.rb`、`supplement.rb#verify_bindings!`、`document.rb#load_supplement` | 两个绑定篡改测试；verify 第 2 项检查 |
| 恢复被取整秒漏掉的有效项 | `document.rb` 覆盖 `expires_at`；`clock.rb` Rational 边界 | `test_restored_jar_carries_exact_precision_and_native_precedence`；103.25/103.5 断言 |
| 合成主机/路径/时钟，无请求地址 | `scenario.rb` 全部 `*.gsb` 与逻辑秒；`Clock` 不读真实时钟做判定 | 全库无 HTTP 请求；测试离线运行 |
| 每班次给地址、时刻、完整顺序与成员 | `shifts.json` 每步 `at/url/expect.order`（完整 ref） | `shifts.json`；S4 4000 成员计数断言 |
| 顺序访问中按工单更正同作用域值/到期 | S1 时间链；S2 `WO-B-REV2` 改值；S3 `WO-A2-EXP` 改到期 | `test_correction_shift_uses_native_replacement_and_keeps_prior_evidence` |
| 从从未访问的导出件开班 | S3 用 `cookies.unvisited.txt`（同 sha 副本） | `bindings.json` 的 `unvisited_copy`；S3 全过 |
| 沿用原生同名/域/路径替换与排序 | `jar.add` 键语义；`Cookie#<=>`；`HashStore` 克隆 | 上述原生 precedence/替换测试；未修改 gem 核心 |
| 后一次访问不改写之前班次结果 | 每班独立 jar + 不可变快照 + 逆序等价 | 隔离测试；`out/report.json` 各班独立证据 |
| 一份补件过完所有班次 | 求解器产出单一 `supplement.chosen.json`，全班次（含 S4）通过 | verify 第 3 项；`test_one_supplement...` |
| 单条许可只写一个原字段 | `Permit` single 校验 entries.size==1 | `test_single_permit_validates_exactly_one_field` |
| 批许可整组采用 | 选中 batch 即并集全部 entries 入补件 | `test_batch_permit_is_adopted_as_a_whole_group` |
| 重叠字段只可写同一已知原值 | `PermissionRegistry#overlap_report` 冲突即非法子集 | `test_overlapping_permits_must_agree_on_one_original_value`；统计 448 冲突子集 |
| 各许可有费用，最低费用，同费按登记先后 | `Optimizer` 费用和 + `[cost,seq 排序]` 裁决 | `test_optimum_selection...`、`test_equal_cost_tie_breaks_by_registration_order`、`test_cheaper_permit_wins...` |
| 数千常规记录夹少数同名组，不随无关记录枚举组合 | 活跃集仅含受影响记录许可 | `test_scale_registry_growth_does_not_grow_enumeration`（9010 许可仍 1024 子集） |
| A/B 示例：102 顺序、103.25 有 A、103.5 无 A | G1 夹具与断言 | verify 第 9–12 项；canonical 测试 |
| 插入 102 继续的更正班次复核下次排序且不清别班证据 | S2 | 更正/隔离测试 |
| 撤去 A 实际有效到期许可→真实班次/时间/首个不同字段或原记录 | `Optimizer#diagnose_revocation` + `out/diagnosis-P-A-EXP.json` | verify 最后一项；`test_revoking_a_expiry_permit...`；撤册不可行测试 |

## 设计取舍与环境说明

- **为何不直接用 `jar.cookies(uri)` 做回放**：该路径经 `HashStore#each(uri)`，
  内部以真实 `Time.now` 判定过期并 `delete_if` 物理删除，适合真实浏览，
  不适合确定性合成时钟与多班次复用。本系统保留原生选择谓词与排序器，
  只把时钟显式传入，并在 store 快照上选择；替换仍全部走原生 `jar.add`。
- **合成锚点取 2030 年**：使原生 saver 写出/迭代标准文件时（构建发生在 2026 年）
  不会因真实时钟把夹具 cookie 当过期记录清除；逻辑时间仍以题面的 100.5/103.25 等
  偏移表达，锚点只是固定坐标原点。
- **GC 阈值**：gem 的 `HashStore` 默认每 150 次 add 触发 RFC 规模 GC
  （每域 50、总量 3000，按 `created_at` 淘汰）。四千条同域块夹具需要在
  我们自己的装载/构建 jar 上把 `gc_threshold` 调大；这只影响存储维护，
  不触及替换键与排序规则。原生格式往返测试同样使用该配置以验证格式本身。
- **运行环境**：Ruby 4.0.7（mise），依赖仅 `domain_name` 与 test-unit
  （已在 `.gems/ruby/4.0.0`）。本机无 rake/simplecov，故提供
  `run_tests.sh` 与直接 `ruby -Itest -Ilib ...` 命令；新增测试文件自身会把
  `lib` 加入 `$LOAD_PATH`，可直接 `ruby test/test_gsb_handoff_audit.rb`。
- 未修改 `lib/http/` 下任何 gem 核心文件；新增代码全部位于 `lib/gsb_handoff/`、
  `bin/`、`verify.rb`、`run_tests.sh`、`test/test_gsb_handoff_audit.rb` 与
  `fixtures/`。
