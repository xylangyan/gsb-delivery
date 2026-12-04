# 资料室迁移 · 归档审签索引离线复核计划

- 任务号：`GSB1109-PERSONAL-59997`
- 复核对象：仓库内真实实现 `nbformat/sign.py` 的两种 `SignatureStore`
  - 内存口：`nbformat/sign.py:84` `MemorySignatureStore`（`OrderedDict` + 批量 cull）
  - 持久口：`nbformat/sign.py:127` `SQLiteSignatureStore`（表 `nbsignatures`，`last_seen` + 批量 cull）
- 配套执行器：`offline_review/verify_review_plan.py`（真实代码 + 时钟替身，退出码 0，内置断言全过）
- 证据台账：`offline_review/review_evidence.json`（113 条事件，含每步状态/计数/回执/时钟 tick）
- 探针库：`offline_review/artifacts/*.db`（阶段一各方案 SQLite 库 + 阶段二两个文件库）
- 普通审签链路冒烟：`offline_review/smoke_notary_flow.py`（sign/check/unsign 往返通过）

---

## 1. 复核边界与红线

- 不运行任何资料室 Notebook；不实例化 `NotebookNotary` 去触碰真实 `notebook_secret` 或生产 `nbsignatures.db`。
- 摘要全部为本地确定性合成串：`digest(label) = sha256("GSB1109-PERSONAL-59997/offline-archive-review/<label>")`，算法名用仓库支持且为 `NotebookNotary` 默认的 `sha256`（见 `nbformat/sign.py:504`、`nbformat/sign.py:46`）。
- 直接调用两个 store 的 `store_signature / check_signature / remove_signature / close`，与 Notebook 审签读写使用的是同一批代码路径（`NotebookNotary.sign/check_signature/unsign` 仅做 HMAC 与派发，见 `nbformat/sign.py:605-643`）。
- 两种后端收到**完全相同的动作序列、相同顺序**；容量都实例化覆盖为 `cache_size = 4`。
- SQLite 时钟替身 `StrictClock` 替换 `nbformat.sign.datetime.now`：每次调用返回严格递增的 UTC 时间（tick 1→2→3…，与登记号/访问序列一一对应），杜绝同一时间戳下 `ORDER BY last_seen` 的任意平局。替身返回的是真实 `datetime` 实例，sqlite 适配器/转换器链路不变。
- 只核两类事实：活索引上的真实查询回执；SQLite 文件中已承诺（commit/重开可见）的复查结果。
- 未修改 `nbformat/sign.py` 或任何既有文件（`git status` 仅新增 `offline_review/`）。

### 1.1 原登记台账（两种后端同一初始状态）

| 标签 | 算法 | 合成摘要（sha256 全值） | 内存口初始序 | SQLite 登记号 id | 时钟 tick（last_seen） |
|---|---|---|---|---|---|
| A | sha256 | `c690228bbcf8a815f09fb3e8d2950be87a09f61f69ada7b67593ef157da1d14f` | 1（最老） | 1 | t1 = `2026-12-05T00:00:01+00:00` |
| B | sha256 | `6d2c5543caaf8b4f7e09124eb905c35957ce5e7c13ea1daa375ac469d4110a37` | 2 | 2 | t2 |
| C | sha256 | `507b9a3494ff4dec109aa4d0c0f02e37939f660f855d8ad53b6ba2421f33485c` | 3 | 3 | t3 |
| D | sha256 | `8cda8ab69ae0ca735493eceb144b114cb4a1de9b53971a76ed7d4ca09ba21685` | 固定下一动作插入 | 4（插入时） | t5（O0）/ t6（O1，因 O1 多两次查写） |
| E | sha256 | `8a29ac3523c12f5447eeb2d990bbbd000cbbca132bc3375182f980c4a7afb85e` | 阶段二第五条 | 5 | t5（阶段二专用种子段） |

初始登记的提交出处：内存口 `store_signature` 先 `pop` 再置末（`nbformat/sign.py:95-102`）；SQLite 口 `INSERT` 后立即 `commit`（`nbformat/sign.py:216-231`），建表/索引在 `init_db` 中提交（`nbformat/sign.py:191-209`）。

### 1.2 必须满足的真实回执（验收条件）

- R-A：在计划规定的槽位查询 A，回执必须为 `True`（命中活的审签索引）。
- R-B：**插入 D 之后**查询 B，回执必须为 `True`。
- 工位缝隙约束：可选的付费重复查验只允许安排在工位明确给出的缝隙 `G1 =（Q_A 完成之后、插入 D 之前）`；其余查询槽位按工位默认次序（Q_A 在 D 前的首段、Q_B 在 D 后的收段）。
- 费用口径：题面未给货币价目表，本复核以“新增 `check_signature` 次数”为计费单位，一次付费重复查验 = 1 单位新增查询费；`review_evidence.json` 对每次查询打了 `mandatory/extra` 标记，可直接套用工位单价。

---

## 2. 两种后端在容量 4 下的真实淘汰语义（代码级，已由执行器复现）

| 维度 | `MemorySignatureStore` | `SQLiteSignatureStore` |
|---|---|---|
| 最近使用更新 | `check` 命中即 `del` 后重新 `[key]=None` 置末位（`nbformat/sign.py:112-120`）；`store` 也先 pop 再置末（`nbformat/sign.py:98-100`） | `check` 命中后 `UPDATE last_seen=now` 并 `commit`（`nbformat/sign.py:251-258`）；已存在键的 store 走 UPDATE（`nbformat/sign.py:223-230`） |
| 容量闸门 | cull 条件是 `len(data) < cache_size` 才返回，即 **`len >= 4` 就 cull**（`nbformat/sign.py:106-107`） | 插入提交后 `SELECT Count(*)`，仅当 **`n > cache_size`（严格大于）** 才 `cull_db()`（`nbformat/sign.py:234-236`） |
| cull 数量/对象 | 删 `len(data)//4` 个最老键，`popitem(last=False)`（`nbformat/sign.py:109-110`）；cap=4、第 4 条入档时删 `4//4=1` 个 | `DELETE ... WHERE id IN (SELECT id ... ORDER BY last_seen DESC LIMIT -1 OFFSET ?)`，参数 `max(int(0.75*4),1)=3`（`nbformat/sign.py:275-281`）：保留 `last_seen` 最新 3 条，删除其余；n=5 时实际删 **2** 条最老 |
| cull 是否提交 | 内存状态即时生效，无事务概念 | **`cull_db()` 只执行 DELETE，没有 `commit()`**（`nbformat/sign.py:273-281`）；该删除停留在连接事务里，要等下一次 `commit`（如后续 `check_signature` 的提交，`nbformat/sign.py:258`）或连接关闭回滚 |

关键不对称：容量都设 4 时，内存口在**第四条 D 入档当刻**就按“25% 批量 cull”逐出 1 条；SQLite 口在第四条时 `4 > 4` 为假，**第四条不淘汰**，要到第五条 E 才触发 cull，且因 75% 保留线 `OFFSET 3`，第五条时一次删 2 条。

---

## 3. 主计划 O1：批准一次缝隙重复查验（最低新增查询费 = 1，两端共用同一顺序）

**实际顺序（工位给定次序，即平手裁决后的唯一 canonical 排法）：**

```
初始登记 A,B,C（A 最老）
 ① Q_A            查 A（必须回执 R-A）
 ② Q_B*（付费重复） 在工位缝隙 G1：Q_A 后、插 D 前，再查 B   ← 唯一新增查询，费 1
 ③ INSERT D       固定下一动作
 ④ Q_B            插 D 后查 B（必须回执 R-B）
```

### 3.1 内存口逐步台账（事件 seq 64–67，证据 JSON）

| 步 | 动作/回执 | 实际最近使用变化 | 淘汰 | 状态/计数 | 出处 |
|---|---|---|---|---|---|
| 初始 | 登记 A,B,C | 序 `[A,B,C]`，A 最老 | — | size 3 | `sign.py:95-102` |
| ① | `check A → True`（R-A 满足） | A 从队首删除并重置于末位：`[B,C,A]` | 无 | size 3 | `sign.py:115-119` |
| ② | `check B → True`（重复查验回执也为真） | B 从队首移到末位：`[C,A,B]` | 无 | size 3 | `sign.py:115-119` |
| ③ | `store D`（插入 D） | D 置末：`[C,A,B,D]`；len=4 触发 cull，删队首 | **逐出 C**（原登记 id/序 3，摘要 `507b9a34…`） | 插后序 `[A,B,D]`，size 3 | 追加 `sign.py:100`；cull `sign.py:104-110` |
| ④ | `check B → True`（R-B 满足） | B 命中移末：终序 `[A,D,B]` | 无（C 已在③逐出） | size 3 | `sign.py:115-119` |

与题面陈述逐项一致：“查 A 先更新末位 → 若不再查 B，D 会逐出 B”；“在查 A 后、插 D 前再查 B → 内存口淘汰 C，两端按同一计划通过”。

### 3.2 SQLite 口逐步台账（时钟 tick 严格递增；库 `artifacts/phase1_O1_shared_with_one_extra_B_sqlite.db`）

| 步 | 动作/回执 | 最近使用（last_seen tick）变化 | 淘汰/计数 | 提交出处 |
|---|---|---|---|---|
| 初始 | 登记 A,B,C | id1=A t1，id2=B t2，id3=C t3（各自 INSERT+commit） | count=3，无 cull | `sign.py:216-231` |
| ① | `check A → True` | id1 A：t1 → **t4**（UPDATE+commit） | count=3 | SELECT `sign.py:242-248`；UPDATE+commit `sign.py:251-258` |
| ② | `check B* → True` | id2 B：t2 → **t5**（UPDATE+commit） | count=3 | 同上 |
| ③ | `store D` | `check(D)` 未命中（不写时钟）→ INSERT id4 D=**t6** + commit；随后 `Count(*)=4`，`4 > 4` 假 | **不淘汰**，count=4，行 `[A,B,C,D]` | INSERT+commit `sign.py:216-231`；闸门 `sign.py:234-236` |
| ④ | `check B → True` | id2 B：t5 → **t7**（UPDATE+commit） | count=4，终行 id1 A=t4、id2 B=t7、id3 C=t3、id4 D=t6 | `sign.py:251-258` |

### 3.3 费用最优性与平手裁决

- 两条必须回执各需 1 次查询（共 2 次基线查验）。在**零新增**时，无论把 Q_A 放在哪个槽位，内存口都无法同时拿到 R-A/R-B（穷举见 §4.2），故共用计划的新增费下界 ≥ 1。
- O1 实测两端三条查验回执全为真（含重复 Q_B*），故**最低新增查询费 = 1 个重复查验单位，总查验 3 次**。
- 存在一个同费（=1）的代数排法 `Q_B* → Q_A → D → Q_B`（执行器方案 `O1tie`）：内存口同样逐出 C、终序 `[A,D,B]`、回执全真。但它把唯一的重复 B 放在 **Q_A 之前**的槽位，不属于工位明确开放的缝隙 `G1（查 A 后、插 D 前）`。按题面“平手按工位给的次序”，裁决取工位给定的 **O1**，`O1tie` 仅留档为等价代价排法。

### 3.4 两种索引分开执行时的最低费用（不要求同序）

| 后端 | 满足两条真实回执的最低新增查询费 | 实际排法 | 实测结果 |
|---|---|---|---|
| SQLite 口 | **0** | O0：`Q_A → 插 D → Q_B`（Q_A 在 D 前） | 回执 `(A=True, B=True)`；第四条不淘汰，终态 4 行 |
| 内存口（仅允许查询手段） | **1** | O1：`Q_A → Q_B*(G1) → 插 D → Q_B` | 回执全真；D 当刻逐出 C |
| 内存口（允许动用已批准撤下动作） | **0 查询新增**，但耗 1 次批准的 `remove C` | O2：`Q_A → 撤 C → 插 D → Q_B`（见 §4.4） | 回执 `(A=True, B=True)`；撤 C 后 D 入档时 len=3<4 不 cull |

---

## 4. 撤掉“额外重复查验”许可后的冲突分支（无共用计划）

### 4.1 工位默认顺序 O0 的真实触发计数与回执

O0 = `Q_A → 插 D → Q_B`（即题面描述的“A 先查并更新末位”的默认排布），执行器方案 `O0_QA_before_D_no_extra`：

| 后端 | 真实回执（R-A, R-B） | 触发的真实计数 | 逐出 | 终态 |
|---|---|---|---|---|
| Memory | **A=True，B(后)=False** | check 2 次（A 命中刷新、B 未命中）；store 4 次（A/B/C/D）；cull 触发 1 次、删除 1 条；终态 `len(data)=3` | **B**（Q_A 把 A 刷到末位后，D 入档 cull 的队首正是 B） | 序 `[C,A,D]` |
| SQLite | **A=True，B=True** | check 2 次均命中并各 commit；insert 4 次；cull 触发 0 次；终态 `COUNT(*)=4` | 无 | 行 id1 A=t4、id2 B=t6、id3 C=t3、id4 D=t5 |

同一顺序下 SQLite 全过、内存口 R-B 失败 → **不存在零新增的共用计划**。

### 4.2 Q_A 槽位穷举（证明两条要求在内存口互斥）

固定“D 是下一动作、Q_B 必须在 D 后”，把唯一的必须 Q_A 放到三种可能槽位，全部用真实内存口/SQLite 口执行（方案 `enum_*`，证据 JSON）：

| 顺序变体 | 内存口回执 `(A, B后)` | 内存口 D 插入逐出 | 内存口查后终序 | SQLite 回执 `(A,B)` |
|---|---|---|---|---|
| `Q_A → D → Q_B`（=O0） | `(True, False)` | B | `[C,A,D]` | `(True, True)` |
| `D → Q_A → Q_B`（A 等到 D 后才查） | `(False, True)` | **A**（D 入档时 `[A,B,C,D]` cull 队首 A） | `[C,D,B]`（Q_B 命中把 B 移末） | `(True, True)` |
| `D → Q_B → Q_A` | `(False, True)` | **A** | `[C,D,B]`（Q_A 已无键可查） | `(True, True)` |

三种槽位没有任何一种让内存口同时返回 `(True, True)`。这正是题面所指“导致无法共同签的两条要求”：

- **要求一（R-A）**：A 的核验查询必须命中活索引并拿到真回执；若在 D 之前查 A，A 被 LRU 刷新到末位，改变 D 入档时的 cull 队首。
- **要求二（R-B）**：D 插入后 B 的核验必须为真；在容量 4 的内存 cull 规则下，D 入档恰好删 1 个最老键——只要 A 在 D 前被查过，被删的就是 B；若 A 没在 D 前被查，被删的就是 A，R-A 又失败。
- 两条要求在“两后端同序、零额外查询”约束下对内存索引构成互斥；SQLite 因第四条不 cull 而不受此冲突影响。

### 4.3 无共用计划时分开可用的排法

- **SQLite 签批通道**：直接采用 O0，新增查询费 0，两条回执均真，提交链完整（每次写都 commit）。
- **Memory 签批通道**：
  1. 首选：单独为内存口批准 §3 的 1 次缝隙重复查验（O1），费 1，两端甚至仍可同序合签；
  2. 若重复查验许可确被撤销：仅靠两条必须查询在内存口**无可行排法**（§4.2 穷举）；可改用题面已批准的“撤下动作”杠杆 O2（§4.4），用一次 `remove_signature(C, sha256)` 释放容量压力，实现零新增查询双回执。
- 复核台账建议：在许可状态未明确前，审签排期按“O1 共用计划（费 1）”执行；若工位只批 0 额外查询，则按后端分轨——SQLite 走 O0、Memory 走 O2（撤 C 需撤下动作单明确指向 C 且落在 G1 槽），并在归档记录中分别留存回执。

### 4.4 已批准撤下动作杠杆 O2 实测（方案 `O2_remove_C_lever`）

顺序：`Q_A → remove C → INSERT D → Q_B`。

- Memory：Q_A=True 后序 `[B,C,A]`；`remove_signature(C)` 删除 C（`nbformat/sign.py:122-124`，无键不报错）→ `[B,A]`；插 D → `[B,A,D]`，len=3 < 4 不 cull；Q_B=True 并移末 → 终序 `[A,D,B]`。回执 `(A=True, B=True)`，新增查询 0，撤下 1 次。
- SQLite：`DELETE ... C` + commit（`nbformat/sign.py:261-271`，id3 行删除）；插 D 得 id4（AUTOINCREMENT 不回收 id），count=3 不 cull；Q_A/Q_B 均 True。终行 id1 A=t4、id2 B=t6、id4 D=t5。
- 普通撤下语义另由冒烟与既有测试覆盖：`tests/test_sign.py:114-120`（`test_unsign`：sign→check True→unsign→False→再次 unsign 不抛）、`tests/test_sign.py:297-304`（store 级 basics 含 remove）。

---

## 5. SQLite 第五条持久化复核（仅 SQLite，真实文件 + 关闭重开）

专用种子段：同一确定性登记 `A(id1,t1) B(id2,t2) C(id3,t3) D(id4,t4)`（四条初始记录，A 最老；时钟替身每库重置）。插入第五条 E（`id5,t5`，INSERT 已 commit，出处 `sign.py:216-231`）。cap=4 时 `cull_db` 参数 `OFFSET=max(int(0.75*4),1)=3`，按 `last_seen DESC` 保留最新 3 条 `[E(t5), D(t4), C(t3)]`，子查询命中最老两条 **A(id1,t1)、B(id2,t2)** 的 DELETE——但该 DELETE 无 commit（`sign.py:273-281`）。

执行器用两个同种子文件库做对照探针（证据事件 seq 107–113；库 `artifacts/phase2_control_rollback.db`、`artifacts/phase2_persist_cull.db`）：

### 5.1 探针 P2-control：当前连接计数 vs 关闭未提交操作后重开

| 观测点 | 真实计数/行 | 含义 |
|---|---|---|
| 插 E 后，**当前 store 连接** `SELECT COUNT(*)` | **3**，行 `[C(id3,t3), D(id4,t4), E(id5,t5)]` | 同一事务内可见尚未提交的 cull DELETE（A、B 已在本事务删除） |
| 插 E 后，**另开原生 sqlite3 连接**只读计数 | **5**，行 id1–id5 = A,B,C,D,E | 未提交的 cull 对其他连接不可见；但 E 的 INSERT 已在上一步 commit，故 E 可见 |
| `store.close()`（悬挂 cull 事务被 SQLite 回滚）后，用新 `SQLiteSignatureStore` 重开同一文件 | **COUNT=5**，重开瞬间行 `[A(t1),B(t2),C(t3),D(t4),E(t5)]` | 第五条 E 的插入已持久；**cull 未持久**（`close` 回滚未提交 DELETE；`init_db` 只做 DDL 并 commit，`sign.py:191-209`） |
| 重开后逐条回执 | A/B/C/D/E 全部 **True** | 回滚后四条原登记 + 第五条均仍在活索引 |

只读复核（`file:...?mode=ro`）独立打开 `phase2_control_rollback.db` 亦见 5 行 id1–5（其后脚本的回执查验把 last_seen 刷新到 t6–t10，属预期）。

### 5.2 探针 P2-persist：成功读一条仍在的摘要 → 提交 → 关闭重开确认淘汰持久

同种子新库，插 E 后（当前连接 COUNT=3）执行**存活边界摘要 C** 的成功查验 `check_signature(C, sha256)`：

| 观测点 | 真实结果 | 出处/解释 |
|---|---|---|
| 读 C 回执 | **True**（C 是 OFFSET 3 保留线的最后一名存活者） | SELECT 命中 id3（`sign.py:242-248`） |
| 该 check 的 `UPDATE last_seen=t6` + `commit()` 之后 | 当前连接 COUNT=**3**；另一原生连接 COUNT=**3**；提交后行 C(id3,**t6**)、D(id4,t4)、E(id5,t5) | `check_signature` 的 commit（`sign.py:258`）把同一事务里挂起的 cull DELETE 一并提交；此后外部连接也能看到淘汰 |
| `close()` 后用新 store 重开 | 最终持久 COUNT=**3**，行恰为 `[C(id3), D(id4), E(id5)]`（JSON 中 last_seen 为提交时 t6/t4/t5） | 淘汰已落盘 |
| 重开后逐条回执 | **A=False、B=False、C=True、D=True、E=True** | 对应淘汰（A、B 两条最老登记）**已经持久**；三条仍在摘要可读 |

结论（对应题面“成功读一条仍在的摘要后再关应能确认对应淘汰已经持久”）：

1. 第五条插入本身总是持久（INSERT 后有 commit）；
2. 但容量 4 的 cull 删除在真实代码里**不随插入提交**，裸关连接会回滚，重开仍是 5 条（P2-control 实测）；
3. 只要插入后发生一次对存活摘要的成功查询（其 UPDATE+commit），cull 即被顺带提交；此后关闭重开读到 3 条、被淘汰的 A/B 回执为假，淘汰持久得到确认（P2-persist 实测）。
4. 运维含义：归档复核不能只看“插入第五条后当前连接的 COUNT=3”就判定淘汰已持久；必须经历一次提交边界（存活读或显式 commit）并跨连接重开核验。常规 `NotebookNotary` 流程中，后续任意一次 `check_signature`/`sign`/`unsign` 的 commit 都会自然冲刷该 cull。

---

## 6. 大批量小班次的合记方案（复用访问段，不按查询槽重建库）

题面指出大量小班次复用同样的访问段；本计划的执行器已按“段模板 + 状态合记”实现，规模化时沿用：

- **访问段模板（Segment）一次定义、多班次复用**：段 = `(后端类型, cache_size, 种子登记序列, 有序动作/查询槽列表, 时钟策略)`。本次 O0/O1/O1tie/O2/三种枚举/阶段二种子都来自同一套 A–E 合成登记与同一 `StrictClock` 语义；`run_phase1_plan(order)` 把同一条 order 列表分别喂给两个后端，不随查询槽组重建测试逻辑。
- **按实际活跃摘要状态合记台账**：班次指纹取 `(后端, 容量, 当前有序键序列或 `(id,last_seen)` 序列, 动作段指纹)`；指纹相同的小班次共享一行段记录与一份证据，`review_evidence.json` 的 113 个事件即合记台账（每事件带 `plan/backend/seq/state_after/receipt/clock_tick/provenance`）。
- **SQLite 库只在提交边界/重开探针处分叉**：阶段一各方案用独立小文件库留存终态；阶段二仅为“回滚对照”和“读提交持久化”两个不同提交结局各物化一个同种子文件库（`phase2_control_rollback.db`、`phase2_persist_cull.db`），而不是为每个查询槽建一份完整数据库。内存矩阵全部进程内实例化，成本仅为 `OrderedDict`。
- **复核执行顺序建议**：先跑无副作用的内存/SQLite 双端矩阵（§3–§4）锁定计划与费用；再跑两个 SQLite 文件探针（§5）确认持久化；最后跑 `smoke_notary_flow.py` 确认普通 Notebook 审签读写链路。任何班次只需重放段模板并追加事件到同一台账。

---

## 7. 复现与回归

```bash
# 离线复核主执行器（无需网络、无需密钥、不跑 Notebook；退出码 0 = 全部断言通过）
.venv/bin/python offline_review/verify_review_plan.py

# 普通 Notebook 审签 sign/check/unsign 往返冒烟（一次性临时 data_dir + 临时随机 secret）
.venv/bin/python offline_review/smoke_notary_flow.py
```

- 本次实跑结果：主执行器 `EXIT=0`，末尾输出“全部关键断言通过”；冒烟输出 `SMOKE OK: sign/check/unsign round-trip passed`。
- 生成/更新产物：`offline_review/review_evidence.json`、`offline_review/artifacts/*.db`（可直接用 sqlite3 只读打开核对）。
- 上游既有测试：本环境 `.venv` 为 uv 精简环境，缺少测试依赖 `testpath` 且沙箱无网络（`uv pip install testpath` 被拒绝），故 `pytest tests/test_sign.py` 在收集阶段因 `import testpath` 失败——这是环境依赖缺失，与本次改动无关（未改任何源码）。store 级与 Notary 级等价路径已由上述两个脚本覆盖；在具备测试 extras 的 CI 中应照常运行 `pytest tests/test_sign.py`（含 `test_cull_db` 的 8→9 条 cull 断言与 `SQLiteSignatureStoreTests`）。
- 代码规范：新脚本仅使用标准库 + 仓库已装运行时依赖；`py_compile` 通过（脚本已实际运行）。未对仓库配置做任何改动。

---

## 8. 签批结论（给归档审签索引的执行指令）

1. **采用共用计划 O1**：保持两后端同一动作顺序 `Q_A → Q_B*(缝隙 G1，付费重复 1 次) → INSERT D → Q_B`；**最低新增查询费 = 1**（一次重复查 B，单位按工位价目计），总查验 3 次。实测两端 R-A/R-B 及重复回执全部为真。
2. **内存口结论出处**：原登记 A/B/C（序 A 最老）；Q_A 把 A 刷到末位（`sign.py:112-120`），缝隙 Q_B 把 B 刷到末位后，D 入档在 cap=4 下触发 `len//4=1` cull，**逐出 C**（`sign.py:104-110`），插后序 `[A,B,D]`，末次 Q_B 命中后终序 `[A,D,B]`；每次命中仅内存状态变更，无提交概念。
3. **SQLite 口结论出处**：同序下 Q_A/Q_B 分别把 A/B 的 `last_seen` 更新到 t4/t5 并 commit（`sign.py:251-258`）；D 为 id4/t6，`COUNT=4` 不满足 `n>4`，**第四条不淘汰**（`sign.py:234-236`）；末次 Q_B 把 B 刷到 t7；四行全活，插入与查验均有 commit 出处。
4. **若不批准那 1 次重复查验**：不存在共用计划。默认 O0 在内存口的真实结果是 R-A=True/R-B=False、D 当刻逐出 B、终态 3 条；Q_A 改到 D 后则 R-A=False、D 当刻逐出 A。穷举三槽位无 `(True,True)`。分轨排法：SQLite 用 O0（费 0）；Memory 要么补批 1 次缝隙重复（O1），要么启用已批准撤下动作在 G1 撤 C（O2，零新增查询、耗 1 次 remove，实测双回执 True）。
5. **第五条持久化结论**：SQLite cap=4 插 E 触发 cull（OFFSET 3，删最老 A、B 两条），但 cull 的 DELETE 无 commit；裸关重开计数回退为 5（回滚对照实测）；插 E 后成功读存活边界摘要 C（True）的那次 commit 会提交 cull，关闭重开计数=3 且仅 C/D/E 在、A/B 回执 False——**对应淘汰已持久**。归档验收必须以“提交后跨连接重开计数 + 存活摘要回执”为准。
6. 大批量小班次按 §6 段模板与活跃状态指纹合记台账，复用本次访问段与证据，不为每个查询槽重建数据库；普通 Notebook 审签读写（sign/check/unsign、既有 cull 测试路径）维持 `nbformat` 原样，本次不改动源码。
