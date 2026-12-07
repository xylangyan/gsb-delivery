# GSB1109-PERSONAL-62269 交付指针

完整方案、代码与复验报告在 `gsb1109_delivery/`（见 `gsb1109_delivery/README.md`）。

**结论：选用费用 3 的单炉批准单**（`gsb1109_delivery/input/orders.json` 中 `ORDER-COST3-SINGLE-F1-X0-7`），
仅对原炉号 `F1` 第一炉、X 路原点位 `position=0`（第 1 点）的待核空值补 `7`；最低总费用 `3`。
费用 1 整批单（`ORDER-COST1-BATCH-F1F2-X0-7`）因连带补第二炉 X 首点、违反“第二炉 X 首值仍未确认”
签态并破坏第二炉细件原位缺项，判不可行。

**两份可重读 Awkward 成品**（`gsb1109_delivery/output/`，均提供 `.pkl`(pickle)、`.json`(ak.from_json)、`.parquet`）：

- 炉册：`gsb1109_delivery/output/furnace_book.pkl` — `ak.zip(..., depth_limit=1)`，
  类型 `4 * {furnace_id: string, X: option[var * ?int64], Y: var * int64}`；
  F1 X=`[7,2]`、F2 X=`[null]`/Y=`[30]`、F3 X/Y=`[]`、F4 X=`null`(整路缺)/Y=`[40]`。
- 细件：`gsb1109_delivery/output/quality_fine.pkl` — 逐炉 `ak.zip(..., optiontype_outside_record=True)`，
  类型 `4 * option[var * ?{X: int64, Y: int64}]`；
  F1 首点 `(7,10)`、F2=`[None]`(原位缺项)、F3=`[]`(真空列表)、F4=`None`(缺炉记录)。

**台账与复验**：`gsb1109_delivery/output/decision.json`（原炉号/点位/选单/逐单冲突/坐标清单）、
`gsb1109_delivery/output/verification_report.md`（17/17 检查通过）。

复现：`.venv/bin/python gsb1109_delivery/solve.py && .venv/bin/python gsb1109_delivery/verify.py`
