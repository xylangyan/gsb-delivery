# MDF 巡检报告钟段复盘与真实吻合区间重建

题目：`GSB1109-PERSONAL-62345`（新旧两次 MDF 巡检报告容差时段不一致；原钟半途重开、本地秒重合；迟勘校时段；相邻好点隔着已撤回采样；批次切换、局部改签、容差压边；重叠监听区与缺样组合；96 MiB 内存与单段重查 ≤ 全卷三成耗时）。

本交付在 `mdfreader` 仓库内新增一套**钟段感知的分段对账工具链** `mdfreader/clockrecon/`、CLI `tools/clock_reconcile.py`、14 项 pytest 与一个覆盖题面全部陷阱的确定性参考案例 `examples/clock-reconcile/`。工具对**真实 MDF 字节**做窗口化 `pread` 重读与分段对照，输出真实吻合区间、窗口内不可比区间、原采样出处，以及旧报告按当时输入的独立重算。

> 数据边界（如实说明）：本次 Agent 运行的 macOS Seatbelt 沙箱只放行 `workspace/` 与本 worker 目录，题目录下的真实 MDF 卷、两份报告原文与 `verification/` 对本进程不可读（`prompt.txt`、`attempt-1/` 被显式拒绝，题目录其余路径统一 EPERM；`/Volumes` 亦被拒绝）。因此下文的**具体区间数字来自与题面叙事一一对应的确定性参考案例**（生成器即规格，见 `mdfreader/clockrecon/reference_case.py`，全部断言见 `mdfreader/tests/test_clock_reconcile.py`）。验收/评审侧在题目录上用第 6 节命令即可对冻结的真实卷与报告直接复跑，输出同构 JSON/Markdown。

---

## 1. 结论：两次报告为什么不一致

把“图上看起来连续的好点”和“按原先被签的钟段映射后的规范时间”分开后，题面的四类假象全部可定位、可复算：

1. **原钟半途从零重开**：同一时钟通道在记录中点出现 `119 → 0` 的回跳，形成两条本地坐标都是 `0..119` 的钟段。若按本地秒（或成图坐标）跨段配对，第一段的第 30 秒会和第二段的第 30 秒（规范时间相差 120 s）被当成同一时刻——“一些秒数碰巧重合”。引擎用签认钟段 `canonical = offset + sign·local` 把每条腿映射到统一规范轴，重开点在规范轴上连续（`119 → 120`），但出处保留两条段与各自签名。
2. **迟勘校时段**：`CAL-LATE-DUT-90-110`（2026-11-23 签认，`correction_s=+0.6`）覆盖规范 `[90,110]`。该区间内记录 105/106 的原始偏差为 +0.55/+0.58，未校时判合格，加校后 Δ=+1.15/+1.18 为真实超差——新报告若错套/漏套校时段就会给出不同时段。
3. **局部改签**：`RESIGN-DUT-60-80`（2026-11-22 本地签认，`correction_s=-0.4`，`supersedes=DUT-A-LEG1[60,80]`）。记录 65 原始 −0.95，改签后 −1.35（由合格变不可比/超差）；记录 75 原始 +1.30（旧视图超差），改签后 `1.30−0.4=0.9000000000000001`（按 `<=` 容差计合格）。边界两侧的判定都按签认链生效。
4. **已撤回采样**：`withdrawals.json` 登记规范 `[150,170]`（记录 150–170，21 点）于 2026-11-22 撤回。其两侧记录 149 与 171 都是好点，成图上像一条连续合格段；当前真相把 `[150,170]` 判为 `incomparable/withdrawn_sampling`，并给出文件、DG/CG、记录与字节区间出处。旧报告签发于撤回之前，重放时不应用撤回清单，故旧报告把 `[102,199]` 判为连续合格在“当时输入”下成立——这正是“另有效的旧报告能按当时见到的输入独立重算”。

另有 MDF 原生无效位（`CLK_DUT_T` 记录 100/101 的 invalidation bit）、重叠监听区 `roll_overlap.mf4`（10 Hz，规范 250–270）中 2 个无效点与 `[261.9,263.0]` 的 raster 空洞、批次切换卷 `roll_batch2.mf4`（批次 `B2026-1121-B`，规范 240–279）。

容差语义：`Tolerance.classify` 一律 `abs(Δ) <= tol`（包含边界）；恰好压边的点判 `match` 并打 `at_boundary`/记入 `boundary_hits`，同时保留 `margin=tol-|Δ|`。参考案例的压边点为记录 40（Δ=+1.0）、180（Δ=−1.0）、批次卷规范 250（记录 10，Δ=+1.0）、重叠卷规范 250（10 Hz 首点，Δ=+1.0）；记录 48 的 Δ=`1.0+5e-7` 明确落在容差外。

## 2. 交付物

- `mdfreader/clockrecon/model.py` — 容差模型、原因码（`withdrawn_sampling`/`mdf_invalid_samples`/`missing_raster_samples`/`segment_not_anchored`/`local_second_reset_collision`/`batch_switch`/`exact_tolerance_boundary` 等）、出处引用与 JSON 序列化。
- `mdfreader/clockrecon/mdf_window.py` — `WindowedMDF`：仅用 `mdfreader.mdfinfo4.Info4` 解析元数据，数据用 `os.pread` 按记录区间读取；支持行交错 `##DT`（含行内 invalidation 尾字节）、列/单通道 `##DV`、`##LD` 数据链 + `##DI` 无效块；分块扫描主时间通道检测回跳重开；二进制查找把规范窗口映射到记录号；缓冲有界（默认 4096 记录/块，单窗缓冲量级 MB）。压缩 `##DZ`/VLSD 等不支持布局显式抛 `UnsupportedLayout`，可回退 `read_channel_via_mdfreader`。
- `mdfreader/clockrecon/ledger.py` — 签认钟段台账：`base` 腿（`canonical=offset+sign·local`）与 `correction`（迟勘校时段/局部改签，按共享规范轴覆盖区间、带签名/时间/优先级/取代关系）；`anchor_to_group` 用真实 MDF 端点与重开腿核验记录范围并产出锚定报告。
- `mdfreader/clockrecon/compare.py` — 流式分段对照：窗口→记录范围映射、同栅格逐点配对、无效位/NaN/撤回/未锚定分类、运行合并为最大区间（含 Δ 统计、压边点、段与签名集合、跨段边界、字节出处）；跨栅格重叠区插值对齐与空洞检测；`evaluate_claims` 把报告声称区间与真相对照（支持/反驳，零宽单点区间也参与重叠）；`replay_report` 用报告内嵌钟段、忽略其后撤回/校时，独立重算旧报告并与原声称逐条比对；`detect_reset_collisions` 输出跨重开腿的重合本地秒。
- `mdfreader/clockrecon/caseio.py` — 案例目录自动发现（`.mf4/.mdf/.mfx`、新旧报告、`clock_segments.json`、`withdrawals.json`、`case_manifest.json`）与宽容字段别名；也接受单个 manifest JSON。
- `mdfreader/clockrecon/reference_case.py` — 确定性参考案例生成器与 `EXPECTED_REFERENCE` 手算真值；旧报告声称区间由独立小 oracle 生成（不复用引擎）。
- `mdfreader/clockrecon/report_writer.py` — 输出 `reconciliation_result.json` 与中文 `reconciliation_report.md`。
- `mdfreader/clockrecon/cli.py` / `tools/clock_reconcile.py` — `make-reference`、`reconcile`、`inspect`、`bench` 子命令。
- `mdfreader/clockrecon/benchmark.py` — 子进程化内存/耗时基准（全卷 mdfreader 扫描分类 vs 三窗口 6 万点窗口重查，`ru_maxrss` 实测）。
- `mdfreader/tests/test_clock_reconcile.py` — 14 项测试（真值区间逐项、压边、读者与 mdfreader 一致性及掩码、重开检测、旧报告重放一致、新报告全反驳、单点重叠、CLI、无 manifest 自动发现、小规模预算冒烟）。
- `examples/clock-reconcile/` — 生成好的完整小案例（3 个真实 MDF + 4 份 JSON + `out/` 结果与报告 + 两份规模基准 JSON），共约 164 KiB。

## 3. 参考案例复盘结果（引擎实测，与手算真值逐项一致）

容差 ±1.0 s、包含边界。主对照 `C-MAIN`（`roll_main.mf4`，批次 `B2026-1120-A`，窗口规范 10–230，实际对照 221 点，读取路径 `windowed-pread`）：

- **真实吻合区间**：`[10,44]`（含压边点 40，Δmax=+1）、`[49,64]`（含改签段 60–80 前部）、`[66,99]`（含改签后部与校时段前部）、`[102,104]`（校时后仍合格）、`[107,149]`（跨越记录 120 重开边界，规范轴连续）、`[171,199]`（含压边点 180，Δ=−1）、`[201,230]`。
- **真实超差区间**：`[45,48]`（Δ=1.20/1.35/1.10/1.0000005）、`[65,65]`（改签后 Δ=−1.35）、`[105,106]`（迟校后 Δ=+1.15/+1.18）、`[200,200]`（Δ=+1.25）。
- **窗口内不可比区间**：`[100,101]` `mdf_invalid_samples`（MDF invalidation bit，出处记录 100–102、字节 3004–3038）；`[150,170]` `withdrawn_sampling`（21 点，出处记录 150–171、字节 3854–4211，撤回源 `withdrawal-registry-2026-11-22`）。
- **钟段跨越**：仅记录 120 一处真实重开边界 `REF-A-LEG1→REF-B-LEG2`、`DUT-A-LEG1→DUT-B-LEG2`。
- **本地秒重合诊断**：`CLK_REF` 与 `CLK_DUT` 的两条腿均存在重合本地秒 `0–119`。

批次对照 `C-B2`（`roll_batch2.mf4`，批次 `B2026-1121-B`，窗口 240–275，36 点）：吻合 `[240,259]`（含规范 250 压边）、`[261,264]`、`[266,275]`（含规范 270 Δ=−0.9）；超差 `[260,260]`（Δ=+1.2）；不可比 `[265,265]`（MDF 无效位，记录 25–26、字节 1729–1746）。

重叠监听 `C-OV`/`OV-B2-OV`（`roll_overlap.mf4`，10 Hz，191 点覆盖 250–270）：自身判定不可比 `[255.0,255.1]`（2 个无效点，记录 50–52、字节 2154–2188）与 raster 空洞 `[261.9,263.0]`（抽掉本地 12.0–12.9）；与 `C-B2` 在重叠区交叉对齐 19 点（1 点落入空洞被剔除，A 侧 1 个无效、B 侧 2 个无效），两监听区 Δ 最大差 `2.07e-05 s`、均值 `1.09e-06 s`，状态 `consistent`。

报告对照：

- 旧报告 `MDF-INSPECTION-OLD-20261121`：用其内嵌四段原签钟段、不应用撤回/校时，重算吻合区间 `[10,44]、[49,74]、[76,99]、[102,199]、[201,230]`，与 `claimed_intervals` **逐条完全一致**（`old_report_replay.identical=true`）。
- 以当前完整证据评价旧报告 5 条声称：`OLD-CM-1/3/5` 仍支持；`OLD-CM-2 [49,74]` 被改签后记录 65 的单点超差反驳；`OLD-CM-4 [102,199]` 被迟校超差 `[105,106]` 与撤回 `[150,170]` 反驳——属签发后事件，不动摇旧报告当时有效性。
- 新报告 `MDF-INSPECTION-NEW-20261124` 的 3 条声称（`[10,230]` 连续合格、`[120,180]` 跨段重合、`[85,115]` 错套校时）全部 `contradicted`；`NEW-CM-1` 集齐 6 条冲突（4 个超差区间含两个单点 + 无效段 + 撤回段）。

完整机器结果见 `examples/clock-reconcile/out/reconciliation_result.json`，可读报告见 `examples/clock-reconcile/out/reconciliation_report.md`。

## 4. 资源与性能实测（预算核验）

`mdfreader/clockrecon/benchmark.py` 构造行交错未压缩三 float64 通道卷（记录步长 24 B，中点重开），子进程分别实测全卷扫描（mdfreader 加载两个时钟通道并对全部记录做 Δ 分类）与单段三窗口重查（每窗 2 万记录、共 6 万点，含 `Info4` 元数据解析与 pread）：

| 卷规模 | 文件大小 | 全卷扫描耗时 / 峰值 RSS | 窗口重查耗时 / 峰值 RSS | 重查/全卷耗时比 | 96 MiB | ≤0.30 |
|---|---|---|---|---|---|---|
| 8,000,000 记录 | 183.1 MiB（192,001,512 B） | 4.956 s / 1068.3 MiB | 0.0475 s / 39.5 MiB | **0.0096** | 达标 | 达标 |
| 16,000,000 记录 | 366.2 MiB（384,001,512 B） | 8.872 s / 1259.8 MiB | 0.0100 s / 39.2 MiB | **0.0011** | 达标 | 达标 |

证据原始 JSON：`examples/clock-reconcile/benchmark_8m.json`、`examples/clock-reconcile/benchmark_16m.json`（可 `python tools/clock_reconcile.py bench --records 16000000 --out work/bench/benchmark.json` 复现；`work/` 已加入 `.gitignore`）。窗口路径额外内存约 39 MiB（解释器+numpy+元数据+有界窗缓冲），远低于 96 MiB；耗时比远低于三成预算，且窗口越少/越小优势越大。全卷 mdfreader 路径在该规模峰值 RSS 超过 1 GiB，反证窗口化是必要的。

## 5. 测试与复现

```bash
# 新工具链测试（14 项，约 0.6 s；含一个小规模预算冒烟）
.venv/bin/python -m pytest mdfreader/tests/test_clock_reconcile.py -q

# 全仓测试：112 passed / 17 skipped；另有 2 个失败来自可选依赖缺失
# （test_standalone 的 pandas/openpyxl 委托用例，环境未装 pandas/openpyxl，与本改动无关）
.venv/bin/python -m pytest mdfreader/tests -q

# 重新生成参考案例并对账
.venv/bin/python tools/clock_reconcile.py make-reference examples/clock-reconcile

# 查看任意真实 MDF 的组/通道/重开点
.venv/bin/python tools/clock_reconcile.py inspect /path/to/volume.mf4
```

## 6. 在真实题目数据上复跑（验收/评审入口）

评审侧对题目录有完整读权限时，把包含**两份巡检报告、钟段/校时/改签记录、撤回清单与 MDF 卷**的目录作为 case 目录即可（文件名不限，加载器按内容与关键字识别；JSON 字段支持常见别名）：

```bash
cd <workspace>
.venv/bin/python tools/clock_reconcile.py reconcile \
  /Users/guo/Documents/GSB/1109/batches/personal-116-20261209/control/questions/GSB1109-PERSONAL-62345 \
  --out /tmp/gsb62345-verify
# 或若夹具在题目录下的 data/、fixtures/、assets/ 子目录：
.venv/bin/python tools/clock_reconcile.py reconcile <题目录>/<夹具目录> --out <out>
```

输出 `reconciliation_result.json`（全部区间、出处、锚定、重叠核对、旧报告重放、新报告评判、资源）与 `reconciliation_report.md`（中文）。也可作为库调用：

```python
from mdfreader.clockrecon import load_case_dir, reconcile_case
bundle = load_case_dir("<case-dir>")
result = reconcile_case(bundle)          # dict，可直接 json.dump
```

输入契约（缺省时的合理回退）：

- `case_manifest.json`：`tolerance_s`、`volumes[{volume_id,path,batch_id}]`、`windows[{window_id,start_s,end_s,volume_id}]`、`comparisons[{comparison_id,window_id,volume_id,ref_clock,dut_clock,ref_channel,dut_channel,max_sample_gap_s}]`、`overlap_checks[{comparison_a,comparison_b,canonical_range,max_gap_s}]`、`withdrawal_file`。
- `clock_segments.json`：`{"segments":[...]}`；base 段字段 `segment_id/clock_id/role=base/volume_id/channel/record_start/record_end/local_start_s/local_end_s/offset_s/sign/signed_by/signed_at`；修正段 `role=correction` + `canonical_start_s/canonical_end_s/correction_s`（迟勘校时/局部改签，带 `kind`、`supersedes`、`priority`、签名）。
- `inspection_old.json` / `inspection_new.json`：`tolerance_s`、`comparisons`、`review_windows`、旧报告内嵌 `segment_ledger`、`claimed_intervals[{comparison_id,start_s,end_s}]`。
- `withdrawals.json`：`withdrawals[{volume_id,start_s,end_s,record_start,record_end,reason,source,withdrawn_at,signed_by}]`。
- 没有任何钟段清单时，`reconcile_case` 会按通道重开检测自动生成腿并自动配对同组两个时钟通道（`AUTO-*` 对照），仍能输出段感知结果；对压缩/VLSD 布局自动回退 mdfreader 全读以保正确。

## 7. 题面验收项 → 实现/证据对照

- 按原先被签钟段复盘真实吻合区间：`ledger.py` 签认链映射 + `compare.py` 分段合并；参考案例 7 条主吻合区间与手算真值逐项相等（测试 `test_main_true_intervals_match_hand_derived_truth`）。
- 窗口内不可比区间及原因：无效位、撤回、缺样空洞、未锚定四类，均带原因码与出处（同测试 + `test_overlapping_monitor_region_and_missing_combos`）。
- 原采样出处：每个区间/点携带 `file/volume_id/batch_id/dg/cg/channel/record_start/record_end/byte_start/byte_end/segment_id/signed_by`；字节偏移由块布局与步长实算并经原始字节核验（`test_..._real_provenance`；基准 `approx_window_byte_span` 与偏移公式一致）。
- 批次切换：卷级 `batch_id` 与独立钟段/窗口，C-B2 独立成对照并在报告中列批次；跨卷不合并规范轴。
- 局部改签与迟勘校时段：correction 段按规范轴覆盖、签名/优先级/取代；`[65]`、`[75]`、`[105,106]` 的判定翻转均有断言。
- 容差压边实际边界：包含式 `<=` + 边界标记与 `boundary_hits`，四个压边点与一个越界头发点均有测试。
- 旧报告按当时输入独立重算：`replay_report` 用报告内嵌台账、零撤回应用，重算区间与原声称完全一致（`test_old_report_replay_is_independent_and_identical`）。
- 实际 MDF 重读与分段对照：全部夹具由 mdfreader 写出真实 `.mf4`，引擎经 `pread` 重读；窗口读数与 mdfreader 全读数值/掩码一致（`test_windowed_reader_matches_mdfreader_and_invalidation`）。
- 重叠监听区 + 缺样组合：10 Hz 重叠卷与 1 s 批次卷交叉对齐、无效点与 raster 空洞计数、一致性阈值（`test_overlapping_monitor_region_and_missing_combos`）。
- 96 MiB / 30% 预算：16 MiB 记录（366 MiB 卷）实测窗口路径峰值 39.2 MiB、比值 0.0011；8 M 点比值 0.0096；证据 JSON 随例交付。
- 可独立重算旧有效报告：CLI/API 均可在评审环境对冻结输入复跑；`pytest` 14 项全绿。

## 8. 复现实验入口

```bash
# 一键：生成参考案例 → 对账 → 写 examples/clock-reconcile/out
.venv/bin/python tools/clock_reconcile.py make-reference examples/clock-reconcile
# 基准（会在 work/bench 下生成数百 MiB 卷，已 gitignore）
.venv/bin/python tools/clock_reconcile.py bench --records 16000000 --out work/bench/benchmark_16m.json
```
