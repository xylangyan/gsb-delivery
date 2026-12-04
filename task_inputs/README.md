# 真实 60007 题面输入放置处

本目录用于放置 `GSB1109-PERSONAL-60007` 的真实棋谱与两张签收单。当前运行环境的沙箱
只允许读写 `workspace/` 与 worker 主目录，题目控制目录
`.../control/questions/GSB1109-PERSONAL-60007/`（含可能的夹具/票据文件）对本代理
不可读；`workspace/` 初始只有 `pgn_read` 库快照，`prompt.txt` 与对话题面逐字一致
（1961 字节 = 725 个字符的 UTF-8 长度，已核对），其中不含长卷 PGN 与两张票的
具体条目。因此真实实例的最优解需要在拿到下列文件后用本工具一键生成。

## 放置文件（自动发现）

把真实材料放进本目录，文件名满足下列任一约定即可被
`python -m replay_redact.cli solve --indir task_inputs` 自动识别：

- 共用 PGN：`original.pgn` / `shared.pgn` / `game.pgn` / `source.pgn` / `*.pgn`（取第一个）。
- 审批/费用单：`approvals.json`（或文件名含 `approval` 的 JSON）。
- 两张签收票：文件名含 `ticket` / `slip` / `coach` / `replay` / `票` 的 JSON
  （`ticket_coach_full.json`、`ticket_replay_destr.json` 即规范命名）。

也可以显式传参：

```bash
.venv/bin/python -m replay_redact.cli solve \
  --pgn task_inputs/original.pgn \
  --approvals task_inputs/approvals.json \
  --ticket task_inputs/ticket_coach_full.json \
  --ticket task_inputs/ticket_replay_destr.json \
  --outdir deliverable
```

成功后 `deliverable/` 产出：

- `shared.pgn`：唯一共用 PGN（只在获批注记的原跨度上做整条替换/删除，可被
  `pgn_read` 原生入口 `PGN.read_games` 重新读出）。
- `changed_positions.json`：实改注记的原位置清单（原发生号、原整条括号注记、
  源字符跨度、所绑定真实着法/变例路径、动作、替身、登记费用）。
- `verification.json`：用库实际回读两份导出后的全部签收核对结果、结构/FEN/标签
  保持、每条回放跳转的行列对应。
- `replay_map.json`：每条真实着法在两份导出中的零基行列与着数打印事实。
- `exports.json`：两份（及另外两种参考）导出字符串。
- `per_ticket_standalone.json`：每张票单独可做到的最优签法（无解兜底）。
- `report.md`：人读报告；若联合无解，列出共同失守的核对位置与各票单独可行解。

## 票据 JSON 模式（与题面词汇对应）

完整可运行的范例见 `examples/canonical/input/`（由 `examples/canonical/demo.py`
生成并全部断言通过）。字段约定：

```json
{
  "ticket_id": "ticket_coach_full",
  "export": "full",
  "move_number_records": [
    {"check_id": "e5-number", "san": "e5",
     "move": {"fullmove": 1, "color": "b", "rav_path": []},
     "printed": true}
  ],
  "fragment_anchors": [
    {"check_id": "rc", "row": 1, "col": 23, "fragment": "1... e5",
     "require_coordinate": true}
  ]
}
```

- `row/col` 是对“各自导出字符串”按 `split("\n")` 的零基行、列；`fragment` 是
  单上登记的确切片段。`require_coordinate=true` 时要求候选导出在同一零基坐标
  仍是该片段（折行/长度变化会使它失败，正是题面折行注记的判据）。
- 第二张去结构注记票用 `"export": "destr_drop_empty"`（题面规定的出口语义：
  纯结构/空占位注记整条略掉且不触发黑方着数）。若真实票是直接由库方法
  `get_export_movetext_without_structured_comments` 对含原生 `{}` 的棋谱登记的，
  改用 `"flavour": "destr_structured"`；另有 `"no_comments"` 对应
  `get_movetext_without_comments_in_pgn_export_format`。引擎对三种口径都用真实库
  渲染并核对。

审批单：

```json
{
  "approvals": [
    {"approval_id": "A1", "occurrence": 1,
     "actions": [
       {"id": "delete", "action": "delete", "replacement": null, "fee": 0},
       {"id": "empty", "action": "replace", "replacement": "{}", "fee": 1},
       {"id": "redact", "action": "replace", "replacement": "{[%redacted 0]}", "fee": 2}
     ]}
  ]
}
```

同一批准范围覆盖长卷中多条历史注记时用
`"scope": {"occurrence_range": [3, 40]}` 或 `"occurrences": [3, 7, 12]`；
动作菜单与费用按单上顺序排列，平局即按此审批单顺序取最先可行者。
