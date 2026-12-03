# 载荷档位统一 — 发件报告

两个真实读端（都启用 `allow_no_value=True`）：

- **宽松口** `ConfigParser(empty_lines_in_values=True)`：空行不结束多行值，续值可跨空行延续
- **严格口** `ConfigParser(empty_lines_in_values=False)`：空行（及整行注释）结束上一个多行值

所有改动都经 ConfigUpdater 施加（`deliverables/inilib.py` 的 `apply_line_edits`）：
解析后只替换批准行的字节，序列化时断言**行数不变、且只有批准行与原文不同**，
并调 `validate_format()` 用 stdlib 解析器复核。未画线的段（含冻结段）保持原字节与行号，
不会把没动的段重排。无值项（`token` → `None`）与明确写等号的空串（`empty =` → `''`）
在两个读端都始终可区分，读回中逐项核对。

## 第一部分：单页例子（`page1/`）

页面：`[registry]`（附近已签冻结段，含 `token` 无值项与 `empty =` 空串，供过页复查）
加 `[payload]`：`load = top` 下依次是缩进两格的 `first`、一个空行、顶格
`# equipment` 注释、缩进两格的 `second = on`（第 11 行，唯一批准行）。

原始读回（`page1/readback.txt`）：

- 宽松口 `payload.load = 'top\nfirst\n\nsecond = on'` —— 续值含 `second = on`，
  顶格注释不进任何解析值；宽松口没有 `payload.second` 键
- 严格口 `payload.load = 'top\nfirst'`，`payload.second = 'on'` 是单独的键

**票 1（发件）**：统一档位为 `off`，只动第 11 行的值：
`  second = on` → `  second = off`（缩进不动）。改动行数 = 1。两个入口都读到签单目标值：
宽松口 `load` 续值含 `second = off`，严格口 `second == 'off'`；冻结段逐字节不变。
成品：`page1/shipped.ini`。

**票 B（挂起）**：宽松口 `load` 要保留 `second = on`，严格口 `second` 要读 `off`。
许可只有第 11 行一处（值或缩进）。枚举全部四个选项（值 on/off × 缩进 2/0）的实际读回
证明：宽松要求迫使该行保持缩进的 `second = on`（提到顶格后宽松口 `load` 只剩
`'top\nfirst'`，登记项整个丢失），严格要求迫使同一物理行写 `off`。
同一物理行不能同时写两个字面 → 冲突，不发件。

## 第二部分：负载段 + 维护段联动签条（`page2/`）

一页两段，两处同名档位 `second` 登记在不同读端：负载段档位 ↔ 严格口键
`payload.second`（R1）兼宽松口 `load` 续值（R2）；维护段档位 ↔ 宽松口
`maintenance.mode` 续值（R3）。另有 R4：宽松口必须读到无值项 `maintenance.token`
为 `None`；R5/R6：严格口 `maintenance.second == 'off'`、`note == ''`。

**按段各自最少修改**（第 11、18 行档位各改值，共 2 行）：两段在各自读端都过，
但整页宽松口把缩进的无值项 `  token` 吃进了 `mode` 的延续值
（`mode = 'auto\ndiag\n\nsecond = off\ntoken'`，R4 FAIL）——
宽松口空行不结束多行值，凡是缩进的行都归前一延续值。

**发件整页**（`page2/shipped.ini`，3 行，为最少）：两条档位行改 `off`，
并把第 19 行 `  token` 提到顶格。三处必须一同生效：只改 11+18 行 R4 被吃掉；
只提顶 `token` 则档位还是 `on`（R1/R3/R5 不过）。最小性：R3 要求第 18 行保持
缩进续值写法，R4 在宽松口只有顶格才读得到 `token`，故 3 行是下界。
原行数与冻结段 `[registry]` 逐字节保持。读回见 `page2/readback.txt`，R1–R7 全 PASS。

## 第三部分：多页联合票（`multipage/`）

三页：`payload`（两口都读）、`maintenance`（两口都读）、`fleet`（只读严格口）。
票 3（fleet 档位）、票 5（跨 payload/fleet 的 `site` 联动）、票 7（联合票：
负载页只准改 `second` 的值；维护页只准把密码占位行提到顶格或保留缩进；
同一票号所有出现必须选同一个审批选项）。

**求解方法**（`run_multipage.py`）：不生成全部审批选项的笛卡尔积。
每条登记读值只涉及落在本页的票，按页做局部独立核（本页 k 张票只枚举 2^k 种
局部组合，用两个真实读端在该页上实际读），把读值作为约束做弧一致性传播到不动点。
本批传播过程：PP1 把票 7 收窄到 `apply`，MP1 随即把票 7 收窄为空 → 冲突；
票 3、票 5 各自收窄到 `apply`。全局笛卡尔积需 8 组指派 × 3 页，求解器实际只用了
14 次局部页面读取。

**票 7 冲突证据**（原票 + 位置 + 两端读值）：

- 负载页严格口要新 `second` 值 → 迫使票 7 选 `apply`
- 维护页宽松口要后随两行仍属原续值 → 迫使票 7 选 `keep`：
  选 `apply` 时密码占位行提到顶格，`line1`/`line2` 被读进新键
  `maintenance.password = '<redacted>\nline1\nline2'`（本应属于 `mode` 的内容
  跑到了另一键），`maintenance.mode` 只剩 `'auto'`
- 同一票号只能选一个选项 → 无解，挂起不发件

**发件**：票 3、票 5 按跨页组合整体成立后出件，共改动 3 个物理行
（payload 第 2 行、fleet 第 2、3 行），成品 `multipage/*_page.ini`，
全部登记读值逐条复核：票 3/5 相关项 PASS，票 7 相关项（PP1/PP2）标记 HELD。

## 文件清单

- `inilib.py` — 两个真实读端、ConfigUpdater 最小行编辑（含行数/批准行断言）
- `run_page1.py` / `run_page2.py` / `run_multipage.py` — 三部分的生成与复核脚本
- `page1/`、`page2/`、`multipage/` — 原始页、成品页、naive 对照页、完整读回日志
  （`readback.txt`）

复现：`../.venv/bin/python run_page1.py`（在 `deliverables/` 下，同理跑其余两个）。
