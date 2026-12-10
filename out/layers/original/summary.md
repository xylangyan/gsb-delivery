# 换班补证核对报告 · GSB1109-PERSONAL-62456

- 运行编号：`run-20261210T194824Z-244128`（整卷核对）
- 结论层：`original`（目录 `layers/original/`）
- 生成时间：2026-12-10T19:48:24Z
- 引擎：shift-check 0.1.0 / Ruby 4.0.7
- 案卷摘要：`88e4e461fab1cbd2db9b6c3d3386d4f3f13a2af2adc8a2fc4ee04e21167eacb9`

## 结论概览

| 指标 | 数值 |
| --- | --- |
| 本运行真实重放轮次 | 6 |
| 实际执行动作数 | 44 |
| 创建纤程数 | 16 |
| 缓存命中无关批次 | B-ORPHAN |
| 本次 live 重放批次 | B-MAIN, B-DELTA |
| 正式回单行 | 1 |
| 已确认创建凭据 | 2 |
| 完整相容见证 | 2 |
| 抵触回执 | R4 |

## 正式行（仅填可由同一轮真实读值确认的项）

### ROW-R1 · 回执 R1（同一份回单多个空值：顶层与内层共享记录来源不同）

- 表身份：`tbl:BILL-8848@orig`；班次：`S2`；动作 seq=6
- 凭据选择：`M1` → `I-M1-INHERIT`（继承当时父班 S1 当班记录里的 CRD-ALPHA-SEAL）
- 补齐空值路径：`unit`, `ledger.code`
- 补后完整行：`{"depot":"甲仓","ledger":{"code":"L-BETA","weight":1},"seal":"SEAL-OK","unit":"吨"}`
- 实际读值身份轨迹：unit=cfg:REG-ALPHA#sha256:1111aaaa；depot=cfg:REG-ALPHA#sha256:1111aaaa；seal=cfg:REG-ALPHA#sha256:1111aaaa；ledger.code=cfg:REG-BETA#sha256:2222bbbb；ledger.weight=cfg:REG-BETA#sha256:2222bbbb
- 验证证据：run `run-20261210T194824Z-244128` 第 0 轮（assignment `27e779ed53b1`），同一轮执行动作 9 个、seq 1–9，`same_round_actual_reads=true`

## 已确认的创建凭据

- `M1`（创建 `CRE-8848`，班次 `S2`，表 `tbl:BILL-8848@orig`）唯一贯穿纤程生命周期的选择：`I-M1-INHERIT` —— 继承当时父班 S1 当班记录里的 CRD-ALPHA-SEAL
  - 由回执 R1 在同一轮重放中验证；证据 run `run-20261210T194824Z-244128` / round 0。
- `M9`（创建 `CRE-9090`，班次 `O1`，表 `tbl:BILL-9090@orig`）唯一贯穿纤程生命周期的选择：`I-M9-CONFIG-ORPHAN` —— 使用登记配置原件 CFG-ORPHAN
  - 由回执 R9 在同一轮重放中验证；证据 run `verify-20261210T194824Z-c93b96` / round 0。

## 两份各自完整且相容的见证

### W-B-MAIN-01

- 完整全局解释：`{"M1":"I-M1-INHERIT","M2":"I-M2-INHERIT-M1"}`（digest `27e779ed53b1`）
- 分歧槽位：M2；共同确认槽位：M1
- 相容性：两份见证基于同一份动作日志（digest 88e4e461fab1）与同一批已读值；仅在未决凭据选择上不同，各自都是覆盖全部槽位与回执的完整解释。
- 回执 `R0` 全套值：`{"credential_id":"CRD-ALPHA-SEAL","ledger":{"code":"L-ALPHA"},"unit":"吨"}`
- 回执 `R1` 全套值：`{"depot":"甲仓","ledger":{"code":"L-BETA","weight":1},"seal":"SEAL-OK","unit":"吨"}`
- 回执 `R3` 全套值：`{"ledger":{"code":"L-BETA"},"seal":"SEAL-OK","unit":"吨"}`
- 同一轮实读证据：run `run-20261210T194824Z-244128` / round 0，动作范围 seq 1–9（9 个动作）。

### W-B-MAIN-02

- 完整全局解释：`{"M1":"I-M1-INHERIT","M2":"I-M2-CONFIG-BETA"}`（digest `d39d14b82fdc`）
- 分歧槽位：M2；共同确认槽位：M1
- 相容性：两份见证基于同一份动作日志（digest 88e4e461fab1）与同一批已读值；仅在未决凭据选择上不同，各自都是覆盖全部槽位与回执的完整解释。
- 回执 `R0` 全套值：`{"credential_id":"CRD-ALPHA-SEAL","ledger":{"code":"L-ALPHA"},"unit":"吨"}`
- 回执 `R1` 全套值：`{"depot":"甲仓","ledger":{"code":"L-BETA","weight":1},"seal":"SEAL-OK","unit":"吨"}`
- 回执 `R3` 全套值：`{"ledger":{"code":"L-BETA"},"seal":"SEAL-OK","unit":"千克"}`
- 同一轮实读证据：run `run-20261210T194824Z-244128` / round 1，动作范围 seq 1–9（9 个动作）。

## 无法解释的抵触回执与死端点

### C-R4 · 回执 R4（实际抵触回执：已读值与全部允许候选冲突）

- 班次 `S5`，读取动作 seq=13，表 `tbl:BILL-4404@orig`
- 回执已读值：`{"depot":"乙仓","ledger":{"code":null},"unit":"千克"}`
- 抵触（cab74abe521a / round 0）路径 `unit`：回执="千克"，重放实读="吨"
- 抵触（cab74abe521a / round 0）路径 `depot`：回执="乙仓"，重放实读="丁仓"
- 身份抵触（cab74abe521a / round 0）路径 `unit`：回执身份=cfg:REG-BETA#sha256:2222bbbb，重放溯源=cfg:REG-DELTA#sha256:4444dddd
- 身份抵触（cab74abe521a / round 0）路径 `depot`：回执身份=cfg:REG-BETA#sha256:2222bbbb，重放溯源=cfg:REG-DELTA#sha256:4444dddd
- 抵触（b3b3bbf34b0a / round 1）路径 `unit`：回执="千克"，重放实读=null
- 抵触（b3b3bbf34b0a / round 1）路径 `depot`：回执="乙仓"，重放实读=null
- 身份抵触（b3b3bbf34b0a / round 1）路径 `unit`：回执身份=cfg:REG-BETA#sha256:2222bbbb，重放溯源=
- 身份抵触（b3b3bbf34b0a / round 1）路径 `depot`：回执身份=cfg:REG-BETA#sha256:2222bbbb，重放溯源=
- 已无合法历史的位置：seq=12 动作 `A-0012`（creation，班次 S5）—— 候选 I-M3-CONFIG-GHOST 要求登记配置原件 CFG-GHOST，但原件库中已无该配置
- 残留历史脉络：
  - seq 10 `A-0010` seed_credential @S4：S4 按 CFG-DELTA 建立凭据 CRD-DELTA-REAL。
  - seq 11 `A-0011` handover @S4：换班到 S5。
  - seq 12 `A-0012` creation @S5：CRE-4404 的候选之一要求 CFG-GHOST，但登记原件库中没有该原件；另一候选继承的 CRD-DELTA-REAL 与 R4 已读值抵触。

## 纸面逐字段补值的核对

- 回执 `R1` 路径 `unit` 草稿值 `"吨"` 引用候选 `I-M1-INHERIT`（槽位 M1）；真实重放复现于：round0(27e779ed53b1,已验证)；round1(d39d14b82fdc,已验证)
  - 业务侧曾按父班继承解释单独补顶层单位。
- 回执 `R1` 路径 `ledger.code` 草稿值 `"L-BETA"` 引用候选 `I-M1-CONFIG-BETA`（槽位 M1）；真实重放复现于：round0(27e779ed53b1,已验证)；round1(d39d14b82fdc,已验证)；round2(3dc3555710de,被否决)；round3(2dcdb6635b0a,被否决)
  - 业务侧曾按同一登记配置 CFG-BETA 单独补内层共享记录编号；该值在真实历史中经由 seq=5 的共享嵌套动作挂到继承凭据上，而非选择 M1=CFG-BETA 这个全局解释。
- 回执 `R1` 路径 `depot` 草稿值 `"乙仓"` 引用候选 `I-M1-CONFIG-BETA`（槽位 M1）；真实重放复现于：round2(3dc3555710de,被否决)；round3(2dcdb6635b0a,被否决)
  - 若整体改用 CFG-BETA，顶层 depot 应为乙仓，与回单已读到的甲仓直接抵触。

## 批次执行与缓存

- `B-MAIN`（长卷 · 同一张原始身份表 BILL-8848 被 S1/S2/S3 三个班次引用）：本运行真实重放；轮次 2/4 个完整解释通过；指纹 `a8da8575d958`
- `B-DELTA`（断链 · 回单 BILL-4404 无合法历史）：本运行真实重放；轮次 0/2 个完整解释通过；指纹 `ec1e267d14ad`
- `B-ORPHAN`（无关 · 已独立证好的批次 BILL-9090）：缓存证据复用（未重投）；轮次 1/1 个完整解释通过；指纹 `fafd43c79c49`
  - 证据来自 run `verify-20261210T194824Z-c93b96`，缓存时间 2026-12-10T19:48:24Z。

## 重放审计

- 本运行 live 轮次：6；动作执行总次数：44；纤程创建总数：16
- 批次 `B-MAIN` round 0 assignment `27e779ed53b1` ok=true：动作 9 个、纤程 3 个、seq 1–9
- 批次 `B-MAIN` round 1 assignment `d39d14b82fdc` ok=true：动作 9 个、纤程 3 个、seq 1–9
- 批次 `B-MAIN` round 2 assignment `3dc3555710de` ok=false：动作 9 个、纤程 3 个、seq 1–9
- 批次 `B-MAIN` round 3 assignment `2dcdb6635b0a` ok=false：动作 9 个、纤程 3 个、seq 1–9
- 批次 `B-DELTA` round 0 assignment `cab74abe521a` ok=false：动作 4 个、纤程 2 个、seq 10–13
- 批次 `B-DELTA` round 1 assignment `b3b3bbf34b0a` ok=false：动作 4 个、纤程 2 个、seq 10–13

## 复跑入口

```bash
bin/shift-check run --case <案卷目录> --layer original
bin/shift-check runs
bin/shift-check batches --case <案卷目录>
bin/shift-check show --layer original
```

