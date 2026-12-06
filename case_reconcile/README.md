# 档案台对账工具 `case_reconcile/`

把“纸质故障票 × 早期台账里的 `tblib.Traceback.as_dict` 原件”做成可重查的最大装订对账。
所有解析都调用仓库内锁定的真实 `tblib 3.2.2`（`src/tblib/__init__.py`），不自己模拟
`from_string` / `from_dict` 的规则。

## 文件

- `reconcile.py`：装载器、tblib 真实取帧、相容判定、Hopcroft–Karp 最大匹配、
  固定边/可未配分析、规范最大示例、请核边双清单、`(机台, 投影)` 归组、JSON+Markdown 报告与 CLI。
- `test_calibration.py`：题面小单 A/B + 纸票 7/8 的权威结论校验、strict 解析陷阱校验、
  不可读票剔除、3000 组随机图与穷举所有最大匹配的交叉验证。
- `make_fixtures.py`：生成两份校准夹具 bundle（正常 / 更正票 8 文件名）。
- `fixtures/mini_normal.json`、`fixtures/mini_counterfactual.json`：校准夹具（中文字段名）。
- `out_normal/`、`out_counterfactual/`：用 CLI 对两份夹具跑出的 `binding_report.json` 与 `对账报告.md`。

## 复跑（校准小单，应全部通过）

```bash
.venv/bin/python case_reconcile/make_fixtures.py
.venv/bin/python case_reconcile/test_calibration.py
.venv/bin/python case_reconcile/reconcile.py \
  --data-dir case_reconcile/fixtures/mini_normal.json \
  --out-dir case_reconcile/out_normal --check-edge 8:B
.venv/bin/python case_reconcile/reconcile.py \
  --data-dir case_reconcile/fixtures/mini_counterfactual.json \
  --out-dir case_reconcile/out_counterfactual
```

## 对真实整批跑

```bash
.venv/bin/python case_reconcile/reconcile.py \
  --data-dir <票与台账所在目录或 bundle.json> \
  --out-dir case_reconcile/out_real \
  --check-edge <工单指定请核边，形如 7:A>
```

`--data-dir` 支持：

1. 单个 bundle JSON：`{"tickets": [...], "originals": [...], "check_edge": "7:A"}`；
2. 目录：递归找文件名含 `ticket/paper/纸票/故障票` 与 `original/ledger/traceback/as_dict/原件/台账`
   的 `.json/.jsonl/.ndjson`；或 `tickets/*.txt`（配 `tickets/tickets.json` 元数据）。

字段名兼容工单词汇与常见英文别名：纸票侧 `号/票号/id`、`全文/text/full_text`、`品号/product`、
`允许的机台列表/allowed_machines/machines`、`strict`、`班/shift`、`工单次序/order`；
原件侧 `原号/id`、`采集机台/machine`、`班/shift`，且记录本身就是 `as_dict`（含 `tb_frame/tb_lineno/tb_next`）
或把结构放在 `traceback/as_dict` 等键下均可。

## 判定口径（与工单逐条对应）

- 文本帧：`Traceback.from_string(text, strict=票上 strict)`；strict=True 时遇到首个
  非缩进且不匹配 `File` 正则的行即停止（非缩进异常类型行之后的另一段打印不进帧链），
  strict=False 时收集全文所有 `File` 帧。
- 结构帧：`Traceback.from_dict(as_dict)`；相配取链节点的 `tb_lineno` 与
  `tb_frame.f_code.co_filename/co_name`；**不用** `f_lineno`（A=90/B=99 的差异不参与）、
  不用 `f_globals.__name__` 默认值或 `f_locals` 补证。
- 帧列表等长且顺序一致；逐帧比文件名、`tb_lineno`；纸帧缺 `, in 方法`（`co_name is None`）
  时该帧不核方法名。
- 边还需：原件采集机台 ∈ 纸票允许机台列表，且 `班` 相同；每票/每原件至多一次。
- `from_string` 抛错或 0 帧的票进 `unreadable_tickets` 并排除，不猜测帧。
- 最大装订 = 候选图最大基数匹配；固定边 = 删除后最大规模下降的基线匹配边
  （等价于“出现在所有最大匹配中”）；票“可在另一份同大清单中未配”= 删除该票后仍能达到全局最大规模。
- 规范最大示例：按工单纸票次序，逐位在候选原号自然序中选仍能补齐全局最大规模的最小 outcome，
  未配作为无穷大排最后。
- 请核非固定边：`edge_checks[*].same_size_lists` 给 `contains`/`excludes` 两份清单及各自规模。
- 归组按 `(机台, 完整帧投影)` 给原件原号范围/计数与可配纸票范围/计数，成员明细在 JSON
  `groups[*].original_members/ticket_members`，不把等价对展开成边。

## 校准小单的权威结果（已被测试锁定）

- 正常：最大装订 2；规范示例（纸票 7,8 次序）`7→A、8→B`；固定关系恰为 `7-A`、`8-B`；
  票 7 候选 `[A,B]`、票 8 候选 `[B]`，二者在规模 2 的最大单中都不可能未配。
- 把票 8 实际文件名改成库存没有的路径后：票 8 无候选；最大装订 1；无固定边；
  规范示例为 `7→A、8 未配`（字典序最小），而 `--check-edge 7:A` 给出同大双清单
  `{7:A}`（包含）与 `{7:B}`（不包含）。

## 本重试环境的访问边界

本次 `retry-2` 代理运行在 GSB 下发的 seatbelt 沙箱内，文件读权限只放行
`retry-2/workspace` 与该 worker 目录；整批真实票/台账位于
`control/questions/GSB1109-PERSONAL-60153/` 与 `control/seeds/` 下，
对本会话的 shell 与文件工具均返回 `EPERM`（已用 `reconcile.py --data-dir` 实测
`PermissionError: Operation not permitted`）。因此真实整批的具体票数/原号数字未在本会话
读取，也未臆造；在有该目录读权限的环境执行上面的“对真实整批跑”即可产出完整
`binding_report.json` 与 `对账报告.md`。引擎正确性已由校准结论与 3000 组穷举交叉验证保证。
