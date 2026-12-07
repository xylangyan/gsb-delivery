# GSB1109-PERSONAL-60167 交付报告：获批普通一维直方图合库

- 题目：仪表仓从已有 ROOT 交一批获批的普通一维直方图；Uproot 按对象路径与实际周期号查阅；
  输出压缩正文原样搬运、目录/文件位置可重建；成品不得含未获批数据；
  多路径方案中先发“改派票数最少”的方案，并输出每个批准版本的实际来源与重开校验。
- 执行环境：macOS（Darwin 27.0.0）、Python 3.12.13、工作区 `.venv` 内 Uproot
  `0.1.dev1+g4d0efad6f`（可编辑安装自本仓库 `src/uproot`）、NumPy 2.5.4；全程离线。
- 一键复现：在 `workspace/` 执行 `bash gsb60167/run_all.sh`（完整控制台日志见
  `gsb60167/reports/run_all_console.log`）。

> 数据说明：本次运行环境只挂载了 Uproot 仓库快照（`workspace/`），题面所述
> “本地 source1/source2”未以外部文件预置。因此按题面逐字给定的版本/内容规格，
> 用同一 Uproot 工具链生成可复现的源库夹具 `gsb60167/inputs/source1.root`、
> `source2.root`（生成脚本 `gsb60167/make_fixtures.py`，盘点
> `inputs/FIXTURE_INVENTORY.txt`），并把批准表与票固化为
> `inputs/approval_table.csv`、`inputs/tickets.json`；随后完成规划、搬运、建库、
> 打包与独立校验。所有结论均可由 `run_all.sh` 从零重跑复核。

## 一、结论（先发方案）

- 采用 **plan-02**：三张票全部可由 Uproot 打开，**改派票数 = 1（理论最小）**。
- 两张 source1 票保持原字符串/周期语义：`station/h;1` → 11；`station/h`（裸串最高版）
  → `station/h;3` → 33。
- source2 票 T-60167-03 凭签明改派到同库批准路径 `station_s2/h;1` → 44。
- 未获批的 source1 第 2 版（22）**从未写入成品**；合库中 `station/h;2` 经 Uproot
  查询抛 `KeyInFileError`；全量键盘点只有 3 个 TH1 键，正文标记集合 `{11,33,44}`；
  成品原始字节中也扫描不到未授权第 2 版的存储段（sha256
  `6a288c95…873ffe`，251 字节）。
- 独立校验 `gsb60167/dist/verification_report.json`：**20/20 项 PASS**
  （含压缩包内合库副本重开、哈希链、原始字节扫描、清单一致性）；
  工具自检 `gsb60167/dist/selftest_output.txt`：**5 passed**。
- source2 拒绝改派模式（`strict_demo.py`）在规划期抛出
  `PathCycleConflict`，明确指出 `merged_instrument_library.root::station/h;1`
  被 T-60167-01（11）与 T-60167-03（44）占用；两侧正文均为 **652 字节（等长）**、
  sha256 不同，冲突仍成立；该模式不产出合库，也不存在“复制旧库+隐藏索引”路径。

## 二、源库与批准/票事实（Uproot 实测）

`make_fixtures.py` 用 `uproot.writing.identify.to_TH1x` 构造同构 TH1D
（4 个内部 bin、同标题 `station-h ordinary 1D histogram`、同轴），
在一个文件内对同名路径连续写入三次，Uproot 自动分配真周期；source2 写入一次。

| 源文件 | Uproot 键 | 周期 fCycle | fObjlen（正文） | 存储段字节 | `values()` | 裁定 |
|---|---|---:|---:|---:|---|---|
| `inputs/source1.root` | `station/h;1` | 1 | 652 | 251 | `[11,0,0,0]` | APP-001 批准（11） |
| `inputs/source1.root` | `station/h;2` | 2 | 652 | 251 | `[22,0,0,0]` | APP-DENY-02 拒绝（22） |
| `inputs/source1.root` | `station/h;3` | 3 | 652 | 253 | `[33,0,0,0]` | APP-002 批准（33，当时最高版） |
| `inputs/source2.root` | `station/h;1` | 1 | 652 | 252 | `[44,0,0,0]` | APP-003 批准（44，真实第 1 版） |

票（`inputs/tickets.json`）：

| 票号 | 批准 | 原查询串 | 策略 | 授权语义 |
|---|---|---|---|---|
| T-60167-01 | APP-001 | `station/h;1` | `locked_exact_string` | 完整串锁定，只能按原串重开 |
| T-60167-02 | APP-002 | `station/h`（无周期） | `bare_highest_attested` | 签明 2026-11-02 开票时最高为第 3 版（签名引用 GSB60167-ATT-H-TOP-3） |
| T-60167-03 | APP-003 | `station/h;1` | `reassignable_signed` | 签明同意改派（GSB60167-REASSIGN-S2-1），候选路径 RTE-60167-A/B/C |

## 三、多路径方案空间与“最少改派”选择

规划器 `gsb60167/warehouse/planner.py` 对每张票枚举候选落点并做两类可行性约束：
同一 `(库, 路径, 周期)` 坐标不得承载两个不同批准正文；裸串票的落点周期必须是
同路径最大周期。改派票数 = 选择了签明替代路径的票数。

| 方案 | T-01 落点 | T-02 落点（裸串最高） | T-03 落点 | 改派票 | 可行性 |
|---|---|---|---|---:|---|
| plan-01 | `station/h;1`=11 | `station/h;3`=33 | `station/h;1`=44（坚持原串） | 0 | **不可行**：`station/h;1` 坐标碰撞 11 vs 44 |
| **plan-02（选中）** | `station/h;1`=11 | `station/h;3`=33 | `station_s2/h;1`=44（RTE-60167-A，优先级 1） | **1** | 可行 |
| plan-03 | 同上 | 同上 | `station2/h;1`=44（RTE-60167-B，优先级 2） | 1 | 可行（备选） |
| plan-04 | 同上 | 同上 | `provenance/source2/station/h;1`=44（RTE-60167-C，优先级 3） | 1 | 可行（备选） |

零改派在本场景不可能（T-01 的锁定坐标与 T-03 原坐标同为 `station/h;1`，
却对应两个不同获批正文）；三个签明替代路径方案同为最小改派数 1，
按票内候选优先级与确定性枚举顺序选 plan-02 先发。全部方案与评估理由保存在
`dist/manifest.json` 的 `plan_selection.options`，并由
`tests/test_delivery.py::test_planner_picks_minimum_reassignment_with_multiple_paths`
固化。

## 四、发货方案：每个批准版本的实际来源与成品坐标

核对清单 `gsb60167/dist/checklist.csv`（每张票一行，含真实成品路径/周期、
重开查询串、来源键与指纹）：

| 票 | 批准版本（标记） | 实际来源（文件::键，周期） | 正文 sha256（解压对象，652 B） | 存储段 sha256（原样载荷） | 成品真实坐标 | 重开查询 |
|---|---|---|---|---|---|---|
| T-60167-01 | APP-001 / **11** | `gsb60167/inputs/source1.root::station/h;1`（cycle 1） | `ca32c270…1adf75`（全值见 CSV） | `48887920…71ce4c`（251 B） | `dist/merged_instrument_library.root::station/h` cycle **1** | `station/h;1` |
| T-60167-02 | APP-002 / **33** | `gsb60167/inputs/source1.root::station/h;3`（cycle 3） | `d74c9747…e8c6f1` | `5f985de2…1bd593`（253 B） | 同库 `station/h` cycle **3** | `station/h;3` 与裸 `station/h` |
| T-60167-03 | APP-003 / **44** | `gsb60167/inputs/source2.root::station/h;1`（cycle 1） | `fddaa80b…2a35fb` | `1b8dbc9f…3165cc`（252 B） | 同库 `station_s2/h` cycle **1** | `station_s2/h;1` 与裸 `station_s2/h` |

成品库 Uproot 全量键（`verify_output.txt` C04）：

```
all_keys = ['station/h;1', 'station/h;3', 'station_s2/h;1',
            'station;1', 'station_s2;1']
对象键集合 actual = ['station/h;1', 'station/h;3', 'station_s2/h;1']
           expected = ['station/h;1', 'station/h;3', 'station_s2/h;1']  # 完全一致
```

注意 T-02 的成品周期**保留为 3**（与批准表正整数周期、签明的“当时最高第 3 版”
一致），因此未授权的 `;2` 形成真实缺口而非被重编号占用；裸串 `station/h`
按 ROOT/Uproot 最高周期规则解析到 `;3`。这正是题面要求的
“按实际周期和不带周期的最高版一起核”：C02 同时打开 `station/h;3`（33）
与 `station/h`（33）。

## 五、重开校验（实际命令与结果）

命令（独立进程，使用工作区 Uproot）：

```bash
.venv/bin/python gsb60167/verify.py
# 输出留证：gsb60167/dist/verify_output.txt
# 结构化报告：gsb60167/dist/verification_report.json（20 项 checks）
```

关键实测输出（原样摘录）：

```
[PASS] C02-TICK-T-60167-01 Uproot 重开 station/h;1 :: class=TH1D values=[11.0, 0.0, 0.0, 0.0] marker=11 expected=11
[PASS] C02-TICK-T-60167-02 Uproot 重开 station/h;3 :: class=TH1D values=[33.0, 0.0, 0.0, 0.0] marker=33 expected=33
[PASS] C02-TICK-T-60167-03 Uproot 重开 station_s2/h;1 :: class=TH1D values=[44.0, 0.0, 0.0, 0.0] marker=44 expected=44
[PASS] C02-BARE-station/h 不带周期最高版核对 station/h :: 裸串解析到 ;3 marker=33 expected=33；实际周期串 station/h;3
[PASS] C02-BARE-station_s2/h 不带周期最高版核对 station_s2/h :: 裸串解析到 ;1 marker=44 expected=44；实际周期串 station_s2/h;1
[PASS] C03 未授权坐标缺席 station/h;2 :: KeyInFileError（not found: 'h' with cycle 2）
[PASS] C05 全部直方图正文标记均属获批集合且无 22 :: th1_markers=[11, 33, 44] approved=[11, 33, 44]
[PASS] C06 逐字搬运哈希链 :: T-60167-01 merged_sha=48887920… ==manifest=True ==APP-001源字节=True
                                T-60167-02 merged_sha=5f985de2… ==manifest=True ==APP-002源字节=True
                                T-60167-03 merged_sha=1b8dbc9f… ==manifest=True ==APP-003源字节=True
[PASS] C09-ARCHIVE-LIB-* 压缩包内 library/merged_instrument_library.root 副本重开：三张票与裸串全部通过
[PASS] C10 压缩包内合库副本同样查不到未授权 station/h;2
[PASS] C07 压缩正文包成员齐全且字节指纹一致（6 个 body/payload 成员 sha=ok）
[PASS] C11 成品原始字节扫描无未授权版本载荷 :: station/h;2: 未授权载荷 251 字节未出现
[PASS] C12 核对清单每张票都有真实成品路径与周期 :: rows=3 mismatches=[]
总体结论: ALL CHECKS PASSED (20/20 项通过)
```

校验覆盖面：C01 文件存在；C02 三张票周期串 + 两条裸串最高版；C03 拒绝坐标
`station/h;2`；C04 全量对象键集合精确相等；C05 所有 TH1 标记∈{11,33,44}；
C06 源重抽→清单→合库键载荷三方哈希一致；C07/C08 压缩包成员与指纹；
C09/C10 包内合库副本重开与拒绝坐标；C11 成品文件原始字节扫描；C12 清单一致性。

## 六、压缩正文“原样搬运”的实现与证据

- 交付压缩包 `gsb60167/dist/approved_bodies.tar.gz`（14 个成员）：

```
bodies/APP-001.body       652 B  源 TKey 解压后的完整对象序列化正文（== fObjlen）
bodies/APP-001.payload   251 B  源 TKey 数据段在源文件中的原样存储字节（ZLIB 形态，未重压缩）
bodies/APP-001.meta.json        来源/周期/seek/双哈希/落点
bodies/APP-002.body/.payload/meta.json
bodies/APP-003.body/.payload/meta.json
layout.json                     重建目录/文件/周期布局（与 plan-02 一致）
SHA256SUMS                      body/payload 指纹
checklist.csv / manifest.json    核对清单与机器清单
library/merged_instrument_library.root  合库成品副本（可直接 Uproot 打开）
```

- 重建合库时（`warehouse/builder.py`）搬运单位就是上述 `.payload` 原样字节，
  复用 Uproot 级联写盘的 `Key`/`String`/空闲段分配写出合法 TKey，并收集依赖的
  TStreamerInfo；不经过直方图模型重序列化。C06 证明合库内三个键的存储段与源键
  **逐字节相同**（哈希相等），C07 证明 tar 内 `.payload`/`.body` 与清单指纹一致，
  C09 证明 tar 内合库副本可被 Uproot 打开且数值正确。
- 周期保留的技术处理：Uproot 高层赋值对同名键总是 `next_cycle` 顺序编号，
  无法自然形成 `;1` 与 `;3` 之间的 `;2` 空缺；`builder.add_verbatim_object_with_cycle`
  与 `CascadingDirectory.add_object` 同构、仅把周期改为显式指定。成品是全新重建的
  库（目录树与位置按 `layout.json`/清单重建），**不是**复制 source1/source2 旧库，
  也没有任何索引隐藏；未授权第 2 版的字节从未进入写出作业，C11 原始字节扫描佐证。

## 七、source2 拒绝改派：等长正文仍报路径与周期冲突

命令：`.venv/bin/python gsb60167/strict_demo.py`
证据：`gsb60167/dist/strict_conflict_report.json`（结构化）、
`gsb60167/dist/strict_conflict_output.txt`（文本留证）；
对应自动化断言 `tests/test_delivery.py::test_strict_refusal_reports_equal_size_path_cycle_conflict`。

实测报错原文：

```
路径与周期冲突（PathCycleConflict）：成品坐标 merged_instrument_library.root::station/h;1 被 2 张票以不同获批正文占用。
  - 票 T-60167-01（批准 APP-001，标记 11） 来源 inputs/source1.root::station/h;1
    sha256(body)=ca32c27082ed8371…，正文 652 字节 / 存储段 251 字节；
    票策略 locked_exact_string，选择 original-string
  - 票 T-60167-03（批准 APP-003，标记 44） 来源 inputs/source2.root::station/h;1
    sha256(body)=fddaa80bfad220f1…，正文 652 字节 / 存储段 252 字节；
    票策略 reassignable_signed，选择 original-string
ROOT 的同一目录下 路径;周期 是唯一 TKey 坐标，不能承载两个不同对象；
正文大小相同也不能消除该冲突。拒绝改派时必须先报冲突，不得复制旧库后隐藏索引。
```

要点：

- 冲突判定键是 `(成品文件, 对象路径, 周期)` + 正文身份 sha256，**不读取/不比较大小**；
  碰撞两侧恰为同构 TH1D，解压正文都是 652 字节、sha 不同，仍被拒绝。
- 该模式在规划阶段（`planner.select_shipment(refuse_reassignment={"T-60167-03"})`）
  抛异常，`run_strict_conflict` 只写冲突证据 JSON/TXT，**不调用 builder**，
  测试断言 `dist/merged_instrument_library.root` 不存在于该次严格输出目录。
- 工具中不存在“整库复制后改索引/隐藏键”的路径：builder 只接受规划内
  获批 `Placement` + `SourceBody` 作业；严格模式与发货模式共用同一规划器，
  差别仅在 T-03 是否允许签明替代路径。

## 八、产物清单与复现

```
gsb60167/
  run_all.sh                 一键：夹具→交付→校验→冲突演示→pytest→SHA256SUMS
  make_fixtures.py           按题面生成 inputs/source1.root、source2.root
  deliver.py                发货 CLI（规划/抽取/建库/打包/清单）
  verify.py                  独立 Uproot 校验 CLI（20 项）
  strict_demo.py             source2 拒绝改派冲突演示 CLI
  pytest.ini / tests/test_delivery.py   5 项端到端/规划/冲突/归档测试
  warehouse/                 model/tables/sources/planner/builder/archive/pipeline
  inputs/                    approval_table.csv、tickets.json、source1.root、source2.root、FIXTURE_INVENTORY.txt
  dist/
    merged_instrument_library.root      合库成品（3 个获批 TH1，键 ;1/;3 与 station_s2/h;1）
    approved_bodies.tar.gz              压缩正文包（原样 body/payload + 布局 + 清单 + 合库副本）
    checklist.csv                        核对清单（票→真实成品路径/周期/查询串/来源哈希）
    manifest.json                       机器清单（4 个方案、作业、哈希链、拒绝项）
    verification_report.json / verify_output.txt   20/20 PASS 证据
    strict_conflict_report.json / strict_conflict_output.txt
    selftest_output.txt                 5 passed
    SHA256SUMS                          全部 dist 产物 sha256
  reports/DELIVERY_REPORT.md            本报告
  reports/run_all_console.log           一键流程完整控制台日志
```

复现（工作区根目录）：

```bash
bash gsb60167/run_all.sh
# 或分步：
.venv/bin/python gsb60167/make_fixtures.py
.venv/bin/python gsb60167/deliver.py
.venv/bin/python gsb60167/verify.py
.venv/bin/python gsb60167/strict_demo.py
.venv/bin/python -m pytest gsb60167/tests -q --basetemp=gsb60167/.pytest_tmp
```

最近一次干净运行（先删除 `dist/`）退出码 0：校验 20/20 PASS、自检 5 passed；
`dist/SHA256SUMS` 记录了当次所有产物哈希（ROOT/tar/manifest 含写入时间与 UUID，
跨次运行整文件哈希会变，但三个批准正文的 body/payload sha256 与题面数据保持稳定，
哈希链校验每次均通过）。

## 九、结论对照题面验收点

| 题面要求 | 落地与证据 |
|---|---|
| 从已有 ROOT 交获批普通一维直方图 | 3 个 TH1D（11/33/44）入 `dist/merged_instrument_library.root`，Uproot 可开 |
| Uproot 按路径+实际周期查；无周期票按当时最高版签明 | T-02 裸串 `station/h` 联合 `station/h;3` 核对均为 33（C02-BARE） |
| 批准表给原目录、路径、正整数周期 | `inputs/approval_table.csv`（cycle 均为正整数，含拒绝行 APP-DENY-02） |
| 压缩正文原样搬运、位置可重建、不含未获批数据 | tar 内 `.payload/.body` 与源同字节（C06/C07）；`layout.json`+清单重建；C03/C04/C05/C11 排除 22 |
| 两旧目录路径合到一个新库；每票在核对清单找到真实路径与周期 | 单库 `merged_instrument_library.root`；`checklist.csv` 三行齐备（C12） |
| 部分票锁原完整串、部分接受签明改派 | T-01/T-02 锁定零改派；T-03 凭 `tickets.json` 签明改派 `station_s2/h` |
| 同名路径按实际周期+裸串最高版一起核 | `station/h;1`、`station/h;3` 与裸 `station/h` 分别/联合校验 |
| 三张票实际 Uproot 打得开；未授权 `station/h;2` 查不到 | verify C02/C03，20/20 PASS；pytest 直接复核 |
| source2 拒绝改派时等长正文也报路径周期冲突；不得复制旧库藏索引 | `PathCycleConflict` 证据 + 652B=652B/异 sha；规划期失败无产物；builder 无整库复制路径 |
| 多路径方案、最少改派先发、输出实际来源与重开校验 | plan-01..04 枚举，选 plan-02（1 张改派）；本报告第四/五节与 `checklist.csv`/`verification_report.json` |
