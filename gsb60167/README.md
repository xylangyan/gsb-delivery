# GSB1109-PERSONAL-60167 仪表仓获批一维直方图合库交付

把两个旧 Uproot/ROOT 源库（`source1`、`source2`）中**获批的普通一维直方图**
重建为一个新合库，三张旧票每张都能在核对清单中找到真实成品路径与周期，
未获批的 `station/h;2`（内容 22）不进入成品且 Uproot 查不到；
输出压缩正文中的对象字节与源库逐字一致。

本目录是自包含工具链 + 全部产物与证据，只依赖工作区 `.venv` 里的 Uproot
（可编辑安装自本仓库 `src/`）与 NumPy，**不需要 ROOT C++、不需要网络**。

## 题面事实（已由 `make_fixtures.py` 用 Uproot 落成真实 ROOT 文件）

| 源库 | 路径 | 真实周期 | 正文标记 | 批准 |
|---|---|---:|---:|---|
| `inputs/source1.root` | `station/h` | `;1` | 11 | APP-001 |
| `inputs/source1.root` | `station/h` | `;2` | 22 | **拒绝（APP-DENY-02）** |
| `inputs/source1.root` | `station/h` | `;3`（当时最高版） | 33 | APP-002 |
| `inputs/source2.root` | `station/h` | `;1`（真实第 1 版） | 44 | APP-003 |

三张票：

- `T-60167-01`（source1）锁定完整串 `station/h;1` → 成品必须仍是 `station/h;1` = 11，不可改派。
- `T-60167-02`（source1）票面无周期，签明开票时打开最高第 3 版 → 成品 `station/h;3` = 33，
  且不带周期的 `station/h` 必须按最高周期解析到 33（实际周期串与裸串联合核对）。
- `T-60167-03`（source2）原串也是 `station/h;1` = 44，与 T-01 的成品坐标冲突；
  已签明同意改派到合库内批准替代路径。

## 一键复现

在工作区根目录（`workspace/`，含 `.venv`）执行：

```bash
bash gsb60167/run_all.sh
```

它依次：生成源夹具 → 最少改派合库交付 → `verify.py` 用 Uproot 独立校验
（20 项）→ `strict_demo.py` 演示 source2 拒绝改派的路径/周期冲突 →
`pytest gsb60167/tests`（5 项）→ 生成 `dist/SHA256SUMS`。

也可分步运行：

```bash
.venv/bin/python gsb60167/make_fixtures.py     # 重建 inputs/source1.root、source2.root
.venv/bin/python gsb60167/deliver.py           # 规划 + 逐字搬迁 + 合库 + 压缩包 + 清单
.venv/bin/python gsb60167/verify.py           # 独立 Uproot 重开校验，写 dist/verification_report.json
.venv/bin/python gsb60167/strict_demo.py      # 拒绝改派冲突演示，写 strict_conflict_report.json
.venv/bin/python -m pytest gsb60167/tests -q --basetemp=gsb60167/.pytest_tmp
```

## 选中方案（改派票数最少 = 1）

| 票 | 策略 | 源（实际来源） | 成品真实坐标 | 重开串 | 标记 |
|---|---|---|---|---|---:|
| T-60167-01 | 锁定原完整串 | `inputs/source1.root::station/h;1`（cycle 1） | `merged_instrument_library.root::station/h` cycle **1** | `station/h;1` | 11 |
| T-60167-02 | 裸串+最高版签明 | `inputs/source1.root::station/h;3`（cycle 3） | `merged_instrument_library.root::station/h` cycle **3** | `station/h;3` 与裸 `station/h` | 33 |
| T-60167-03 | 签明改派 | `inputs/source2.root::station/h;1`（cycle 1） | `merged_instrument_library.root::station_s2/h` cycle **1** | `station_s2/h;1` 与裸 `station_s2/h` | 44 |

多路径候选（`tickets.json` 内签明，均可行且都只改派 1 张票；按优先级取首个）：
`station_s2/h`（RTE-60167-A，选中）、`station2/h`（RTE-60167-B）、
`provenance/source2/station/h`（RTE-60167-C）。零改派方案（T-03 坚持
`station/h;1`）与 T-01 在同一坐标碰撞两个不同正文，规划期判为不可行。

成品键集合恰好为：`station;1`（目录）、`station/h;1`、`station/h;3`、
`station_s2;1`（目录）、`station_s2/h;1`；`station/h;2` 抛 `KeyInFileError`。

## 目录说明

- `inputs/approval_table.csv` — 批准表（原目录、路径、正整数周期、标记、批准/拒绝）。
- `inputs/tickets.json` — 三张票、锁定/签明/改派授权与允许路径。
- `inputs/source1.root`、`inputs/source2.root` — 按题面生成的真实源库夹具；
  `inputs/FIXTURE_INVENTORY.txt` 是生成后的 Uproot 盘点。
- `warehouse/` — 工具链：`model.py`（数据结构与 `PathCycleConflict`）、
  `tables.py`、`sources.py`（周期/正文核验与原样字节抽取）、
  `planner.py`（多方案枚举与最少改派选择）、`builder.py`（周期保留的逐字重建）、
  `archive.py`（压缩正文包）、`pipeline.py`（主流程与严格冲突模式）。
- `make_fixtures.py` / `deliver.py` / `verify.py` / `strict_demo.py` — 命令行入口。
- `tests/test_delivery.py` — 端到端与冲突自检（tmp 目录，不依赖网络）。
- `dist/` — 冻结产物与证据：
  - `merged_instrument_library.root` — 合库成品（仅 11/33/44）；
  - `approved_bodies.tar.gz` — 压缩正文包：每批准版本的 `.body`（解压对象正文）
    与 `.payload`（源 TKey 原样存储段）+ 元数据 + `layout.json` + `SHA256SUMS`
    + `checklist.csv` + `manifest.json` + 合库副本 `library/...root`；
  - `checklist.csv` — 核对清单（票 → 真实成品文件/路径/周期/查询串 + 来源指纹）；
  - `manifest.json` — 机器可读总清单（全部候选方案、作业、哈希、拒绝项）；
  - `verification_report.json` / `verify_output.txt` — 20 项 Uproot 校验证据；
  - `strict_conflict_report.json` / `strict_conflict_output.txt` — 拒绝改派冲突证据；
  - `selftest_output.txt`、`SHA256SUMS`。
- `reports/DELIVERY_REPORT.md` — 中文交付报告（方案、来源、重开校验与冲突演示全文证据）；
  `reports/run_all_console.log` — 一键流程完整控制台日志。

## 关键设计点

- **原样搬运**：搬迁单位是源 TKey 数据段的原样字节（不重序列化），合库键载荷与
  源键 sha256 逐字节一致（校验 C06）；tar 内 `.payload` 同字节。
- **周期保留与缺口**：高层写 API 只能顺序分配周期；`builder.py` 复用 Uproot
  级联写盘的同一套 `Key`/空闲段逻辑并显式指定周期，使 `;1`=11、`;3`=33 落位、
  未授权 `;2` 不存在——不是复制旧库后隐藏索引。
- **冲突判定与大小无关**：坐标 `(库, 路径, 周期)` 唯一；碰撞两侧即使正文等长
  （本批均为 652 字节）且 sha 不同，严格模式仍在规划阶段抛 `PathCycleConflict`，
  不生成任何合库。
