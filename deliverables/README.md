# 交付物索引（GSB1109-PERSONAL-59933）

由 `python solve.py`（或 `python -m spotcheck demo`）重新生成；所有检查见 `demo_report.json`，
当前运行结果为 `ALL_PASSED=true`，测试套件 `pytest -q` 为 169 passed。

## 小样成品（题目指定 A/B 场景）

- `sample/sources/A.conllu` — 源 A：文档显示名 `D`；第 1 句带 `# newdoc id = D` + `# newpar id = p1`，
  第 2 句继承 `D/p1` 无标记，第 3 句带 `# newpar id = p2`。
- `sample/sources/B.conllu` — 源 B：显示名同样是 `D`/`p1`，但坐标范围 `(B, 0, …)` 与 A 不同。
- `sample/review_sheet.json` — 审校单：甲 = A 第2句(index 1)、B 第1句(0)、A 第3句(2)；乙 = A 第2、3句。
- `sample/products/jia.conllu` — 甲成品 3 句，作用域行依次为：
  - A-2：补注入 `# newdoc id = D`、`# newpar id = p1`（锚点取自未选入的 A 第1句）；
  - B-1：原块 `# newdoc id = D`、`# newpar id = p1` 原样保留（同名新文档边界，账本锚点为 B）；
  - A-3：保留原 `# newpar id = p2`，并在其前补注入 A 的 `# newdoc id = D`（重新回到 A 原文档）。
- `sample/products/yi.conllu` — 乙成品 2 句：
  - A-2：补注入 `D`/`p1`；
  - A-3：只保留原 `# newpar id = p2`，**不**发 `newdoc`（仅第二处换段）。
- `sample/ledger/jia.ledger.json`、`sample/ledger/yi.ledger.json` — 来源账：逐输出句的源范围坐标、
  目标作用域锚点、每个标记动作（`kept`/`injected`/`removed`、锚点坐标、目标行号、原因）。
- `sample/ledger/jia.audit.json`、`yi.audit.json` — 专项审计：
  `borrowed_markers_from_unselected_sentences` 列出取自未选进成品原句的标记
  （甲：位置0 的 A#0 行0/行1 两个锚点 + 位置2 的 A#0 行0；乙：位置0 的两个锚点），
  以及 `attribution` 逐句归属索引。
- `sample/ledger/jia.verification.json`、`yi.verification.json` — 普通 `conllu.parse` 回读、
  词行/增强依存逐行不变、`sent_id` 保留、累计作用域重放一致的校验结果（全部 ok）。

## 发布前缀与更替交接（题目后半段验收）

- `handoff/project/sources/A.conllu`（共享源 A，含 `D/p1`、`p2` 与另一原文档 `E/q1` 共 6 句）、
  `handoff/project/sources/B.conllu`。
- `handoff/project/sheets/*.json` — 两家的初始单、替换中段单。
- `handoff/run/jia/`、`handoff/run/yi/`：
  - `prefixes/<id>.prefix.conllu` + `<id>.signature.json` — 已签发布前缀与 sha256、断点末态坐标；
  - `products/<id>.v1.conllu` — 首次发布的真实成品；
  - `products/<id>.replace_middle.conllu` — 先替换中段后的成品；
  - `products/<id>.restore_old_sentence.conllu` — 再恢复旧句后的成品（与 v1 字节一致）；
  - `products/<id>.current.conllu` — 最近一次应用后的真实成品；
  - `ledgers/` — 各版本来源账。
- `handoff/handoff_report.json` — 验收证据：
  - 两家替换结果与“分别整份重开”逐块/逐证据等价（`replace_equivalence_with_full_reopen.equal=true`）；
  - 恢复成品与 v1 字节相同；回读通过；前缀在真实当前成品中完好；
  - 跨目标同一原句 Y（A 第6句，`E/q1` 普通续句）：甲前缀末态为 `(B,0,…)`，Y 处必须重发
    `# newdoc id = E` + `# newpar id = q1`（锚点 A#4）；乙前缀末态已是 `(A,4,0/1)` 的 `E/q1`，
    同一 Y 只是同段继续，输出块零作用域行——不为合卷共享多发边界；
  - `halt_demo`：对甲尝试改动冻结前缀位置 0，被 `boundary_inside_frozen_prefix` 拒绝，
    未写新产物，乙的交接不受影响（仅停这份交接）。

## 待核记录

- `pending/sources/ambiguous.conllu` — 两个原范围共用重复 `sent_id = DUP-ID`；
  按 sent_id 选句触发 `ambiguous_source_range`。
- `pending/sources/orphan.conllu` — 文件直接以 `# newpar` 开始、无 `newdoc` 祖先；
  已批准句触发 `missing_ancestor_marker`，系统不编造、不借用相邻文档。
- `pending/pending.json` — 待核条目清单与规则说明。

## 长档分段缓存

- `cache/long_A.conllu` — 120 句长档，3 个同作用域段（`D/p1` 1–40、`p2` 41–80、`E/q1` 81–120）。
- `cache/long_A.index.json` — 一次建索引：句级行/字节跨度、标记坐标、同范围段与锚点。
- `cache/cache_report.json` — 二次构建命中缓存；`query_cached_sentence` 按字节偏移 seek
  查询第 96 句（index 95）与第 41 句（index 40，命中 `# newpar id = LONG-p2`），
  结果与整份索引块一致，无需逐句重放上游。

## 复现

```bash
.venv/bin/python solve.py
.venv/bin/python -m pytest tests/test_spotcheck.py -q
```
