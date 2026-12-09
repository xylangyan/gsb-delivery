# GSB1109-PERSONAL-62386 — ɛ 标签登记、两版图档与签发票据凭据

本目录是任务的可重开交付件。所有产物都由仓库内的
`pyformlang.label_issuance` 包生成，并可从磁盘重新打开、重新判定。

## 事故与根因

旧登记把两个不同的东西压成了同一个字符串：

- 真实空转移：`Epsilon`（规范值 `"epsilon"`），旧 DOT 导出把它显示为
  `ɛ`（`U+025B`）；
- 印在仓票/小图上的字面字母 `ɛ`（同样是 `U+025B`），例如
  `entry --"ɛ"--> ok`，原图只接收单符号 `[ɛ]`、拒绝空串。

根因在 `pyformlang/finite_automaton/finite_automaton.py` 的
`to_symbol`：`given in ("epsilon", "ɛ")` 把字面 `ɛ` 无条件改写成
`Epsilon()`；旧写入器又把真空转移渲染成同一个裸 glyph，导致
“转图档 → 再加载”后字面边变成空转移，小图反而接收 `[]`。

## 修复策略（新旧读口分离）

- `to_symbol("ɛ")` 现在得到普通 `Symbol("ɛ")`；只有 `"epsilon"`/`Epsilon`
  是空转移。历史兼容解码保留在 `to_legacy_symbol` 与旧读口路径。
- 新写入器（`FiniteAutomaton.to_networkx`）为每条边附加 `pyf_sym`
  规范证据标记（`eps` 或 base64url(JSON 值)）与 `pyf_reading`；
  `from_networkx` 优先按标记精确还原。
- 无标记的旧式 DOT（只知显示符、未补证）默认仍按旧登记把裸 `ɛ` 读作
  空转移，并在 `automaton.label_evidence` 中记为 `basis="legacy_display"`，
  **不会**被伪装成已确认的字面字母；需要字面读法可显式传
  `legacy_unmarked_glyph=False`，或使用带标记的 v2 图档。
- `FST.from_networkx` 增加 DOT 引号/转义还原，使两版 FST 规则图档也能
  从文件回读并复算 `I/am/alone → Je/suis/[tout/seul]` 译文。
- 全部 294 个既有测试保持通过，另加回归测试。

## 目录内容

- `signing_table.json` / `signing_table.csv` — 签发表：5 个标签类别，
  含适用语言、批准生效日期、可选整票别名、所含确切原符号与适用图档。
- `tickets.json` — 7 张票；每张票只含一个确切符号替换，可覆盖多个写明
  类别；选中票按票号去重计一次。
- `verdicts.json` — 旧读口留档的 19 条接受/拒绝探针（含两版循环规则与
  长循环词）。
- `graphs/v1/*.dot` — 旧方言两版图档的第一版：裸 `ɛ`、无证据，旧读口
  语义（早年图档的 `ɛ` 确实是空转移）。
- `graphs/v2/*.dot` — 新方言第二版：每条边带 `pyf_sym` 证据，字面 `ɛ`
  与空转移可精确区分。
- `graphs/manifest.json` — 两版清单、读口规则、每个文件 SHA-256 与 v2
  重开证据。
- `graphs/fst_paper.dot` — 两版有限状态规则现场的 FST 规则图。
- `credential.json` / `credential.md` — 可行出件 `ISS-20261210-A` 的
  最少票凭据：**3 张票 `T-2601, T-2603, T-2605`**（穷举按票数递增搜索，
  共评估 18 个子集；`T-2603` 一张票同时覆盖 `CAT-CYCLE-BASE` 与
  `CAT-CYCLE-EXT` 两个共享符号 `c` 的类别，只计一票）。
- `infeasible/issuance_b_report.json` — 冲突出件
  `ISS-20261210-B`（同时要求字面类与旧空转移类，`T-2601` 把 `ɛ` 读成
  确认字面、`T-2602` 把同一原符号读成空转移）：无可行票集，给出冲突与
  原因。
- `infeasible/differences.json` — 不可行时按符号数最短且可实际回查的
  差异词（对照“权威字面图”与“v1 旧读口重开后的损坏图”）：
  - 最短总差异词 `[]`（0 个符号）：旧档拒绝、旧读口损坏版接收空串；
  - 最短非空差异词 `["ɛ"]`（1 个符号）：原图接收该单符号、损坏版拒绝。
  每条都带 `replay` 结果。
- `verification_report.json` — 从磁盘重开全部产物后的 12 项检查，全部
  `ok: true`。
- `verify_delivery.py` — 独立回查脚本。

## 三类核查（新出件可分别核查）

`verification_report.json` 中 `three-way-literal-epsilon-empty` 分组：

- 普通字面 `ɛ`：v2 `small_entry_ok` 的边为 `Symbol("ɛ")`、
  `basis="evidence_marker"`；`accepts(["ɛ"])` 为真、`accepts([])` 为假。
- 空转移：v2 `legacy_epsilon` 由标记还原 `Epsilon` 边并做 ε 闭包，
  `accepts(["a"])` 为真；同一文件的 v1 旧读口把裸 `ɛ` 记为
  `legacy_display` 空转移。
- 空串：`epsilon_to_final`（`entry --ε--> ok(final)`）`accepts([])` 为
  真，与字面 `ɛ` 图拒绝 `[]` 形成对照。

## 重新生成与回查

```bash
# 在仓库根目录，使用自带虚拟环境
.venv/bin/python -m pyformlang.label_issuance build --output delivery
.venv/bin/python -m pyformlang.label_issuance verify --output delivery
.venv/bin/python delivery/verify_delivery.py
```

测试：

```bash
.venv/bin/python -m pytest pyformlang/label_issuance/tests \
    pyformlang/finite_automaton/tests/test_label_glyph_roundtrip.py -q
.venv/bin/python -m pytest pyformlang -q
```

## 结论

- 事故图的字面 `ɛ` 在新读口与 v2 图档中保持为唯一输入符号，不再退化为
  空串；早年 v1 图档的 `ɛ` 仍按空转移重开且带“仅显示符、未补证”标记。
- 可行出件以 3 张票取得最少凭据，且改写映射在新读口复现旧读口 19 条留档
  判定；范围外原词（`a/b/c/d/longloop/I/am/alone` 等）按原样判别，两版
  循环规则与较长循环的正常准用范围由测试与回查保全。
- 冲突出件不可行，最短差异词 `[]` 与 `["ɛ"]` 均由 `verify_delivery.py`
  可重复回查确认。
