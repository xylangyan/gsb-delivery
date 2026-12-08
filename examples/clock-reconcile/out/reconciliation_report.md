# MDF 钟段复盘与容差吻合区间报告

- 结果 schema：`clock-reconciliation/v1`
- 案例目录：`/Users/guo/Documents/GSB/1109/batches/personal-116-20261209/control/questions/GSB1109-PERSONAL-62345/workspace/examples/clock-reconcile`
- 容差：±1.0 s，比较规则 `abs(delta_s) <= tolerance_s`（边界计入合格）
- 卷数：3；签认钟段：10；撤回区间：2；旧报告：有；新报告：有

## 1. 钟段锚定（实际 MDF 重读）

| 钟段 | 时钟 | 卷 | 组 (DG/CG) | 记录范围 | 锚定状态 |
|---|---|---|---|---|---|
| `B2-REF-LEG` | `CLK_REF_B2` | `roll_batch2` | 648/712 | [0, 40] | verified |
| `B2-DUT-LEG` | `CLK_DUT_B2` | `roll_batch2` | 648/712 | [0, 40] | verified |
| `REF-A-LEG1` | `CLK_REF` | `roll_main` | 648/712 | [0, 120] | verified |
| `REF-B-LEG2` | `CLK_REF` | `roll_main` | 648/712 | [120, 240] | verified |
| `DUT-A-LEG1` | `CLK_DUT` | `roll_main` | 648/712 | [0, 120] | verified |
| `DUT-B-LEG2` | `CLK_DUT` | `roll_main` | 648/712 | [120, 240] | verified |
| `OV-REF-LEG` | `CLK_REF_OV` | `roll_overlap` | 648/712 | [0, 191] | verified |
| `OV-DUT-LEG` | `CLK_DUT_OV` | `roll_overlap` | 648/712 | [0, 191] | verified |

## 2. 分段对照结果

### 对照 `C-MAIN` — 窗口 `W-MAIN`

- 卷：`roll_main`（批次 `B2026-1120-A`），文件 `/Users/guo/Documents/GSB/1109/batches/personal-116-20261209/control/questions/GSB1109-PERSONAL-62345/workspace/examples/clock-reconcile/roll_main.mf4`
- 时钟：REF `CLK_REF`（通道 `CLK_REF_T`） vs DUT `CLK_DUT`（通道 `CLK_DUT_T`）
- 窗口：10–230 s；实际对照样本 221 点；窗口读取耗时 3.3e-05 s；读取路径 `windowed-pread`

**真实吻合区间（按原签钟段映射后）：**
- `10–44` s （35 点，Δ∈[-0.019923, 1]，压容差边界，段 REF-A-LEG1, DUT-A-LEG1）
- `49–64` s （16 点，Δ∈[-0.410731, 0.9]，段 REF-A-LEG1, DUT-A-LEG1, RESIGN-DUT-60-80）
- `66–99` s （34 点，Δ∈[-0.405758, 0.9]，段 REF-A-LEG1, DUT-A-LEG1, RESIGN-DUT-60-80, CAL-LATE-DUT-90-110）
- `102–104` s （3 点，Δ∈[0.618576, 0.619996]，段 REF-A-LEG1, DUT-A-LEG1, CAL-LATE-DUT-90-110）
- `107–149` s （43 点，Δ∈[-0.019986, 0.611146]，段 REF-A-LEG1, DUT-A-LEG1, CAL-LATE-DUT-90-110, REF-B-LEG2, DUT-B-LEG2）
- `171–199` s （29 点，Δ∈[-1, 0.019951]，压容差边界，段 REF-B-LEG2, DUT-B-LEG2）
- `201–230` s （30 点，Δ∈[-0.019999, 0.019978]，段 REF-B-LEG2, DUT-B-LEG2）

**超出容差区间：**
- `45–48` s（4 点，Δ∈[1, 1.35]）
- `65–65` s（1 点，Δ∈[-1.35, -1.35]）
- `105–106` s（2 点，Δ∈[1.15, 1.18]）
- `200–200` s（1 点，Δ∈[1.25, 1.25]）

**窗口内不可比区间：**
- `100–101` s — 原因 `mdf_invalid_samples`（2 点）
  - 原采样出处：`/Users/guo/Documents/GSB/1109/batches/personal-116-20261209/control/questions/GSB1109-PERSONAL-62345/workspace/examples/clock-reconcile/roll_main.mf4` DG=648 CG=712 记录 100–102 字节 3004–3038
- `150–170` s — 原因 `withdrawn_sampling`（21 点）
  - 原采样出处：`/Users/guo/Documents/GSB/1109/batches/personal-116-20261209/control/questions/GSB1109-PERSONAL-62345/workspace/examples/clock-reconcile/roll_main.mf4` DG=648 CG=712 记录 150–171 字节 3854–4211

**压在容差上的实际边界点（按包含规则计合格并标记）：**
- 记录 40，规范时 40 s，Δ=1 s，段 REF-A-LEG1, DUT-A-LEG1
- 记录 180，规范时 180 s，Δ=-1 s，段 REF-B-LEG2, DUT-B-LEG2

**钟段/批次边界跨越点：**
- 记录 120（120 s）：`REF-B-LEG2` × `DUT-B-LEG2`

### 对照 `C-B2` — 窗口 `W-B2`

- 卷：`roll_batch2`（批次 `B2026-1121-B`），文件 `/Users/guo/Documents/GSB/1109/batches/personal-116-20261209/control/questions/GSB1109-PERSONAL-62345/workspace/examples/clock-reconcile/roll_batch2.mf4`
- 时钟：REF `CLK_REF_B2`（通道 `CLK_REF_B2`） vs DUT `CLK_DUT_B2`（通道 `CLK_DUT_B2`）
- 窗口：240–275 s；实际对照样本 36 点；窗口读取耗时 3.8e-05 s；读取路径 `windowed-pread`

**真实吻合区间（按原签钟段映射后）：**
- `240–259` s （20 点，Δ∈[-0.019979, 1]，压容差边界，段 B2-REF-LEG, B2-DUT-LEG）
- `261–264` s （4 点，Δ∈[0.01314, 0.019787]，段 B2-REF-LEG, B2-DUT-LEG）
- `266–275` s （10 点，Δ∈[-0.9, 0.013751]，段 B2-REF-LEG, B2-DUT-LEG）

**超出容差区间：**
- `260–260` s（1 点，Δ∈[1.2, 1.2]）

**窗口内不可比区间：**
- `265–265` s — 原因 `mdf_invalid_samples`（1 点）
  - 原采样出处：`/Users/guo/Documents/GSB/1109/batches/personal-116-20261209/control/questions/GSB1109-PERSONAL-62345/workspace/examples/clock-reconcile/roll_batch2.mf4` DG=648 CG=712 记录 25–26 字节 1729–1746

**压在容差上的实际边界点（按包含规则计合格并标记）：**
- 记录 10，规范时 250 s，Δ=1 s，段 B2-REF-LEG, B2-DUT-LEG

### 对照 `C-OV` — 窗口 `W-OV`

- 卷：`roll_overlap`（批次 `B2026-1121-B`），文件 `/Users/guo/Documents/GSB/1109/batches/personal-116-20261209/control/questions/GSB1109-PERSONAL-62345/workspace/examples/clock-reconcile/roll_overlap.mf4`
- 时钟：REF `CLK_REF_OV`（通道 `CLK_REF_OV`） vs DUT `CLK_DUT_OV`（通道 `CLK_DUT_OV`）
- 窗口：250–270 s；实际对照样本 191 点；窗口读取耗时 3.8e-05 s；读取路径 `windowed-pread`

**真实吻合区间（按原签钟段映射后）：**
- `250–254.9` s （50 点，Δ∈[-0.019998, 1]，压容差边界，段 OV-REF-LEG, OV-DUT-LEG）
- `255.2–259.9` s （48 点，Δ∈[-0.018758, 0.006861]，段 OV-REF-LEG, OV-DUT-LEG）
- `260.1–261.9` s （19 点，Δ∈[0.008097, 0.017009]，段 OV-REF-LEG, OV-DUT-LEG）
- `263–270` s （71 点，Δ∈[-0.9, 0.019998]，段 OV-REF-LEG, OV-DUT-LEG）

**超出容差区间：**
- `260–260` s（1 点，Δ∈[1.2, 1.2]）

**窗口内不可比区间：**
- `255–255.1` s — 原因 `mdf_invalid_samples`（2 点）
  - 原采样出处：`/Users/guo/Documents/GSB/1109/batches/personal-116-20261209/control/questions/GSB1109-PERSONAL-62345/workspace/examples/clock-reconcile/roll_overlap.mf4` DG=648 CG=712 记录 50–52 字节 2154–2188
- `261.9–263` s — 原因 `missing_raster_samples`（0 点）
  - 原采样出处：`/Users/guo/Documents/GSB/1109/batches/personal-116-20261209/control/questions/GSB1109-PERSONAL-62345/workspace/examples/clock-reconcile/roll_overlap.mf4` DG=648 CG=712 记录 119–121 字节 3327–3361

**压在容差上的实际边界点（按包含规则计合格并标记）：**
- 记录 0，规范时 250 s，Δ=1 s，段 OV-REF-LEG, OV-DUT-LEG

## 3. 重叠监听区交叉核对

- `OV-B2-OV`：`C-B2` vs `C-OV`，区间 250.0–270.0 s，状态 **consistent**
  - 网格样本 A=21 B=191；无效/缺样 A=1 B=2；对齐点 19，缺口限制点 1
  - 两监听区 Δ 最大差 2.0667e-05 s，均值差 1.088e-06 s；容差内 19 点，超差 0 点

## 4. 重开零点与本地秒重合诊断

- 卷 `roll_main` 时钟 `CLK_DUT`
  - 段 `DUT-A-LEG1` 与 `DUT-B-LEG2` 存在重合本地秒 0–119；跨段按本地秒配对不可比

- 卷 `roll_main` 时钟 `CLK_REF`
  - 段 `REF-A-LEG1` 与 `REF-B-LEG2` 存在重合本地秒 0–119；跨段按本地秒配对不可比

## 5. 旧报告按当时输入独立重算

- 报告 `MDF-INSPECTION-OLD-20261121`（old，签发 2026-11-21T09:00:00Z）
- 使用报告内嵌签认钟段视图 `report-embedded-as-signed`，应用撤回区间数：0
- 重算吻合区间与原报告声称区间**完全一致**

对照**当前**完整证据（迟勘校时段、局部改签、撤回登记），旧报告 5 条声称中 3 条仍获支持、2 条与后续证据冲突；该差异来自旧报告签发之后的签认/撤回事件，不影响其按当时输入重算的有效性。

## 6. 新旧报告声称区间对照当前真相

- 新报告 `MDF-INSPECTION-NEW-20261124`：3 条声称，支持 0，被证据反驳 3
  - `NEW-CM-1` 10–230 s → **contradicted**
    - 冲突：mismatch/`beyond_tolerance` 45–48 （重叠 45–48）
    - 冲突：mismatch/`beyond_tolerance` 65–65 （重叠 65–65）
    - 冲突：mismatch/`beyond_tolerance` 105–106 （重叠 105–106）
    - 冲突：mismatch/`beyond_tolerance` 200–200 （重叠 200–200）
    - 冲突：incomparable/`mdf_invalid_samples` 100–101 （重叠 100–101）
    - 冲突：incomparable/`withdrawn_sampling` 150–170 （重叠 150–170）
  - `NEW-CM-2` 120–180 s → **contradicted**
    - 冲突：incomparable/`withdrawn_sampling` 150–170 （重叠 150–170）
  - `NEW-CM-3` 85–115 s → **contradicted**
    - 冲突：mismatch/`beyond_tolerance` 105–106 （重叠 105–106）
    - 冲突：incomparable/`mdf_invalid_samples` 100–101 （重叠 100–101）

## 7. 资源与性能

- 本次复盘墙钟耗时：0.018037 s
- 进程峰值 RSS：38.06 MiB（额外内存预算 96 MiB：达标）

---
本报告由 `mdfreader.clockrecon` 基于实际 MDF 重读与分段对照自动生成。
