# 发送计划报告 · GSB1109-PERSONAL-60178

- 发送口：ZipKit `Streamer`，`auto_rename_duplicate_filenames: true`（冻结行为，未改 ZipKit 源码）
- 交付物：普通 UTF-8 相对路径 ZIP（支持文件与空目录，不做 EPUB/OCF）
- 规划原则：序号只计实际成功注册的原件；演练在快照状态上进行，失败尝试不占名、不占号
- 生成时间：2026-12-07 17:36:12 UTC


## 1. 审批单概览

### 候选批准时段（费用与审批原序）

| 审批序 | 时段 | 费用 |
| --- | --- | --- |
| 1 | W1 批准时段一 08:00-10:00（早班） | 12 |
| 2 | W2 批准时段二 12:00-13:00（午间） | 6 |
| 3 | W3 批准时段三 18:00-19:00（晚间） | 6 |

### 签在一起的送件组

| 组 | 成员（审批原序） |
| --- | --- |
| G-AC | A → C |

### 接收票顺序约束

| 约束 |
| --- |
| 接收票：A 必须在 C 之前进入写口 |
| 接收票：A 首发 |

## 2. 最低总价且全部签收可读的发送计划（可签收核心批）

- 结论：核心批 A → C → B 全部在真实写口成功注册，且每个原件都命中接收票签收路径。
- 费用：最低费用 6 存在同价时段 W2、W3；按审批单原序（approval_index 最小）选用 W2（批准时段二 12:00-13:00（午间））。
- 枚举：评估序列 1 个，其中满足全部签收 1 个；同价按审批单原序取序列审批序号字典序最小者。

| 注册序号 | 原件 | 审批原序 | 原请求名 | 送件组 | 批准时段 |
| --- | --- | --- | --- | --- | --- |
| 1 | A | 1 | plan.tar.gz | G-AC | W2 |
| 2 | C | 3 | plan (1).tar.gz/receipt.txt | G-AC | W2 |
| 3 | B | 2 | plan.tar.gz | — | W2 |

## 3. 真实 ZipKit 写口命中明细（重开小件核对）

下表“实际命中名”取自 `ZipKit::Streamer` 注册的 Entry 文件名；探测链与提前占住者由同一套真实 `ZipKit::UniquifyFilename`/`ZipKit::PathSet` 在快照演练中给出，并与封包结果逐行一致。

| 序号 | 原件 | 原请求名 | 实际命中名 | 角色 | 改号 | 提前占住候选路径的原件/角色 |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | A | `plan.tar.gz` | `plan.tar.gz` | 文件 | 否 | — |
| 2 | C | `plan (1).tar.gz/receipt.txt` | `plan (1).tar.gz/receipt.txt` | 文件 | 否 | — |
| 3 | B | `plan.tar.gz` | `plan (2).tar.gz` | 文件 | 是 | 候选 `plan.tar.gz` ← A（文件）<br>候选 `plan (1).tar.gz` ← C（目录） |

## 4. 用 rubyzip 重开 `dispatch/output/delivery-core.zip` 的签收校验

| 原件 | 签收路径 | 中央目录存在 | 角色正确 | 字节一致 | 结论 |
| --- | --- | --- | --- | --- | --- |
| A | `plan.tar.gz` | 是 | 是 | 一致 | 可读 ✓ |
| B | `plan (2).tar.gz` | 是 | 是 | 一致 | 可读 ✓ |
| C | `plan (1).tar.gz/receipt.txt` | 是 | 是 | 一致 | 可读 ✓ |

## 5. 整单（含必须发的 D）可行性诊断

- 穷举结果：评估 2 个满足组/顺序约束的序列，满足“全部成功注册且全部签收可读”的序列数为 **0**，即**不存在**满足全部签收的发送计划；时段与费用无法消除同一路径的文件/目录角色冲突。

### 5.1 与发送顺序无关的签收位置冲突

- 签收位置 `plan (2).tar.gz`：文件侧原件 **B**（签 `plan (2).tar.gz`，文件角色） vs 目录侧原件 **D**（`plan (2).tar.gz/preview.txt`，文件路径的隐式父目录）。签收位置 "plan (2).tar.gz" 被 B 要求作为文件可读，又被 D 的文件父目录要求作为目录；同一 ZIP 路径不能同时是文件和目录，任何发送顺序都只能满足一侧。

### 5.2 造成占住的实际先写动作

- 在顺序“叙事推荐序 A→C→B→D”中，原件 B 的实际写口动作先把签收位置 "plan (2).tar.gz" 注册为文件（命中 "plan (2).tar.gz"）；随后 D 写入 "plan (2).tar.gz/preview.txt" 时，ZipKit::PathSet 以 ZipKit::PathSet::DirectoryClobbersFile 拒绝该动作（未写本地头、未占名）。

### 5.3 候选顺序实跑轨迹（真实 ZipKit 语义）

#### 顺序：审批单原序（A → B → C → D）

| 原件 | 原请求名 | 实际命中/拒绝点 | 结果 |
| --- | --- | --- | --- |
| A | `plan.tar.gz` | `plan.tar.gz` | 成功（注册序号 1） |
| B | `plan.tar.gz` | `plan (1).tar.gz` | 成功（注册序号 2） |
| C | `plan (1).tar.gz/receipt.txt` | ZipKit::PathSet::DirectoryClobbersFile @ `plan (1).tar.gz`（占用者 B / 文件） | 写口拒绝 |
| D | `plan (2).tar.gz/preview.txt` | `plan (2).tar.gz/preview.txt` | 成功（注册序号 3） |

| 原件 | 签收路径 | 实际命中 | 签收结论 |
| --- | --- | --- | --- |
| A | `plan.tar.gz` | `plan.tar.gz` | 可读 ✓ |
| B | `plan (2).tar.gz` | `plan (1).tar.gz` | 不可读 ✗ |
| C | `plan (1).tar.gz/receipt.txt` | 未注册 | 不可读 ✗ |
| D | `plan (2).tar.gz/preview.txt` | `plan (2).tar.gz/preview.txt` | 可读 ✓ |

#### 顺序：叙事推荐序 A→C→B→D（A → C → B → D）

| 原件 | 原请求名 | 实际命中/拒绝点 | 结果 |
| --- | --- | --- | --- |
| A | `plan.tar.gz` | `plan.tar.gz` | 成功（注册序号 1） |
| C | `plan (1).tar.gz/receipt.txt` | `plan (1).tar.gz/receipt.txt` | 成功（注册序号 2） |
| B | `plan.tar.gz` | `plan (2).tar.gz` | 成功（注册序号 3） |
| D | `plan (2).tar.gz/preview.txt` | ZipKit::PathSet::DirectoryClobbersFile @ `plan (2).tar.gz`（占用者 B / 文件） | 写口拒绝 |

| 原件 | 签收路径 | 实际命中 | 签收结论 |
| --- | --- | --- | --- |
| A | `plan.tar.gz` | `plan.tar.gz` | 可读 ✓ |
| B | `plan (2).tar.gz` | `plan (2).tar.gz` | 可读 ✓ |
| C | `plan (1).tar.gz/receipt.txt` | `plan (1).tar.gz/receipt.txt` | 可读 ✓ |
| D | `plan (2).tar.gz/preview.txt` | 未注册 | 不可读 ✗ |

#### 顺序：冲突对照 D 先于 B（A → C → D → B）

| 原件 | 原请求名 | 实际命中/拒绝点 | 结果 |
| --- | --- | --- | --- |
| A | `plan.tar.gz` | `plan.tar.gz` | 成功（注册序号 1） |
| C | `plan (1).tar.gz/receipt.txt` | `plan (1).tar.gz/receipt.txt` | 成功（注册序号 2） |
| D | `plan (2).tar.gz/preview.txt` | `plan (2).tar.gz/preview.txt` | 成功（注册序号 3） |
| B | `plan.tar.gz` | `plan (3).tar.gz` | 成功（注册序号 4） |

| 原件 | 签收路径 | 实际命中 | 签收结论 |
| --- | --- | --- | --- |
| A | `plan.tar.gz` | `plan.tar.gz` | 可读 ✓ |
| B | `plan (2).tar.gz` | `plan (3).tar.gz` | 不可读 ✗ |
| C | `plan (1).tar.gz/receipt.txt` | `plan (1).tar.gz/receipt.txt` | 可读 ✓ |
| D | `plan (2).tar.gz/preview.txt` | `plan (2).tar.gz/preview.txt` | 可读 ✓ |

#### 顺序：坏序 A→B 先到（A → B → C）

| 原件 | 原请求名 | 实际命中/拒绝点 | 结果 |
| --- | --- | --- | --- |
| A | `plan.tar.gz` | `plan.tar.gz` | 成功（注册序号 1） |
| B | `plan.tar.gz` | `plan (1).tar.gz` | 成功（注册序号 2） |
| C | `plan (1).tar.gz/receipt.txt` | ZipKit::PathSet::DirectoryClobbersFile @ `plan (1).tar.gz`（占用者 B / 文件） | 写口拒绝 |

| 原件 | 签收路径 | 实际命中 | 签收结论 |
| --- | --- | --- | --- |
| A | `plan.tar.gz` | `plan.tar.gz` | 可读 ✓ |
| B | `plan (2).tar.gz` | `plan (1).tar.gz` | 不可读 ✗ |
| C | `plan (1).tar.gz/receipt.txt` | 未注册 | 不可读 ✗ |
| D | `plan (2).tar.gz/preview.txt` | 未注册 | 不可读 ✗ |


## 6. 字面自带 `(1)` 的同后缀附件探针

两件不同原件（正文字节完全相同，CRC 相同）都请求字面名 `plan (1).tar.gz`（多段扩展 `.tar.gz` + 已有数字段）：

| 原件 | 原请求名 | 端口实际命中 | 结果 |
| --- | --- | --- | --- |
| E1 | `plan (1).tar.gz` | `plan (1).tar.gz` | 成功 |
| E2 | `plan (1).tar.gz` | `plan (2).tar.gz` | 成功 |

重开包内条目：

| ZIP | 路径 | 角色 | 字节数 | CRC32 |
| --- | --- | --- | --- | --- |
| `plan (1).tar.gz` | 文件 | 27 | 887111226 |
| `plan (2).tar.gz` | 文件 | 27 | 887111226 |

结论：冻结算法识别词尾既有 `(n)`，把编号**原位递增**为 `plan (2).tar.gz`，不会追加出 `plan (1) (1).tar.gz` 之类的额外段，也不会破坏 `.tar.gz` 多段扩展；正文相同的两个原件仍各占一个条目。

## 7. 长命名族的连续编号段压缩与规模规划

- 长批实例：21 件，含同一 `long.tar.gz` 命名族、`long (k).tar.gz/...` 隐式目录件、字面带号同后缀件、UTF-8 相对文件名与空目录。
- 规划器：目标导向回溯（`Dispatch::FamilySearch`），状态带占用指纹记忆化，节点数 21；只对胜出顺序封了一个真实整包 `dispatch/output/long-family.zip`，未对每种顺序封包。
- 压缩台账（同一名产生的连续编号段压成区间，方括号为占用原件/角色）：

- `long (2).tar.gz/p2.txt base[P2:file]`
- `long (4).tar.gz/p4.txt base[P4:file]`
- `long (6).tar.gz/p6.txt base[P6:file]`
- `long (8).tar.gz/p8.txt base[P8:file]`
- `long.tar.gz base[L01:file] (1..18)[L02:file,P2:directory,L03:file,P4:directory,N5:file,P6:directory,N7:file,P8:directory,N9:file,L04:file,L05:file,L06:file,L07:file,L08:file,L09:file,L10:file,L11:file,L12:file]`
- `客户回执 base[U1:directory]`
- `客户回执/签收说明.txt base[U1:file]`
- `空目录 base[D0:directory]`
- `空目录/交付件 base[D0:directory]`

真实封包重开签收校验：

| 原件 | 签收路径 | 端口命中 | 结论 |
| --- | --- | --- | --- |
| U1 | 客户回执/签收说明.txt | 客户回执/签收说明.txt | 可读 ✓ |
| D0 | 空目录/交付件 | 空目录/交付件/ | 可读 ✓ |
| L01 | long.tar.gz | long.tar.gz | 可读 ✓ |
| L02 | long (1).tar.gz | long (1).tar.gz | 可读 ✓ |
| P2 | long (2).tar.gz/p2.txt | long (2).tar.gz/p2.txt | 可读 ✓ |
| L03 | long (3).tar.gz | long (3).tar.gz | 可读 ✓ |
| P4 | long (4).tar.gz/p4.txt | long (4).tar.gz/p4.txt | 可读 ✓ |
| N5 | long (5).tar.gz | long (5).tar.gz | 可读 ✓ |
| P6 | long (6).tar.gz/p6.txt | long (6).tar.gz/p6.txt | 可读 ✓ |
| N7 | long (7).tar.gz | long (7).tar.gz | 可读 ✓ |
| P8 | long (8).tar.gz/p8.txt | long (8).tar.gz/p8.txt | 可读 ✓ |
| N9 | long (9).tar.gz | long (9).tar.gz | 可读 ✓ |
| L04 | long (10).tar.gz | long (10).tar.gz | 可读 ✓ |
| L05 | long (11).tar.gz | long (11).tar.gz | 可读 ✓ |
| L06 | long (12).tar.gz | long (12).tar.gz | 可读 ✓ |
| L07 | long (13).tar.gz | long (13).tar.gz | 可读 ✓ |
| L08 | long (14).tar.gz | long (14).tar.gz | 可读 ✓ |
| L09 | long (15).tar.gz | long (15).tar.gz | 可读 ✓ |
| L10 | long (16).tar.gz | long (16).tar.gz | 可读 ✓ |
| L11 | long (17).tar.gz | long (17).tar.gz | 可读 ✓ |
| L12 | long (18).tar.gz | long (18).tar.gz | 可读 ✓ |

纯重复族压段演示：40 件同名 `dup.tar.gz` 依次注册得到基础名 + `(1..39)` 一条连续段，台账压缩为单个区间；真实封包重开 40 个条目全部可读。

## 8. 交付产物

| 文件 | 说明 |
| --- | --- |
| dispatch/output/delivery-core.zip | 最优核心批 A→C→B 的真实普通 ZIP（ZipKit 写口，auto_rename=true） |
| dispatch/output/conflict-ACBD.zip | 叙事推荐序 A→C→B→D 实封：B 先占 plan (2).tar.gz 文件，D 的写口动作被拒绝（包内仅 A/B/C） |
| dispatch/output/conflict-ACDB.zip | 对照序 A→C→D→B 实封：D 先建 plan (2).tar.gz 目录，B 被改号到 plan (3).tar.gz，B 签收不可读 |
| dispatch/output/order-ABC-bad.zip | 坏序 A→B→C 实封：B 取走 plan (1).tar.gz 文件，C 无法获得同名隐式目录，C 写口被拒绝 |
| dispatch/output/probe-literal-one.zip | 字面自带 (1) 的 plan (1).tar.gz 两件同正文附件探针；命中 (1) 与原位递增的 (2) |
| dispatch/output/long-family.zip | 21 件长命名族胜出顺序的唯一真实整包（含 UTF-8 文件名与空目录） |
| dispatch/output/dup-40.zip | 40 件同名 dup.tar.gz 连续编号段 (1..39) 压段演示的真实整包 |
