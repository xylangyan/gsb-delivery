# receiving — 收货模板多字段拼接与验收

GSB1109-PERSONAL-62510 的参考实现：用 TTP 模板同时拼接货号 `codes` 与仓位 `bins`，
处理普通明细 / 补充行的不同分隔符、字段与原文顺序调换的等价模板、重复备注首条保留、
插入式检查子组的独立拼接与归属，以及基于真实父章 `OK` 的发布闸门和逐票最终验收回执。

## 期望结果（题面原子数据）

| 场景 | `codes` | `bins` |
| --- | --- | --- |
| A 普通 `a/n`、`b/s` + 补充 `c/e` | `a,b c` | `n/s` + 换行 + `e`（即 `"n/s\ne"`） |
| 字段定义与原文顺序同时调换的合规模板（`n/a`、`s/b`、`e/c`） | `a,b c` | `n/s\ne` |
| 检查子组 `u/x`、`v/y`（自有 `+`、`:`） | `u+v` | `x:y` |
| 第二个显示号也为 `A` 的独立票（父章缺、子组章 `OK`） | 不予发布 | 回执记录其本人字段与子组归属 |

## TTP 引擎修复

`ttp/ttp.py` 中 `_results_class.join` 原来对一次 join 动作只取**一个**分隔符，
且外层循环不 break，最终使用结果中最后一个带 `joinmatches` 字段的分隔符，
导致同一模板行上 `codes` 用逗号、`bins` 用斜杠时两字段被错误地共用最后一个分隔符。

修复后按**每个结果键自己的 `joinmatches` 参数**选择分隔符；该键未声明
`joinmatches` 时回退到旧的单一分隔符行为，因此普通单字段拼接、列表拼接和既有组输出
保持不变（全量 `test/pytest` 失败集合与修改前完全一致，仅新增本任务测试）。

## 目录

- `templates/parent_canonical.ttp` — 标准收货父票模板：普通行 `codes=`,`、bins=/`；
  补充行 `codes=空格`、`bins=默认换行`（裸 `joinmatches`）。
- `templates/parent_swapped.ttp` — 字段定义位置与原文顺序同时调换的等价模板。
- `templates/check_group.ttp` — 检查子组模板：`codes` 用 `+`、`bins` 用 `:`。
- `sections.py` — 按 `【检查子组】…【/检查子组】` 标记切出父票流与子组块，
  保留子组插入位置（第一笔之后）。
- `pipeline.py` — 逐票 TTP 解析、`ReceivingDesk` 章闸与每票一次的验收回执。
- `model.py` — `Ticket` / `CheckGroup` / `AcceptanceReceipt` 数据模型与序列化。
- `scenario.py` / `__main__.py` / 根目录 `solve.py` — 26 项不变量自检并输出 JSON 报告。
- `examples/` — 可直接用 TTP CLI 解析的样例来件。
- `../test/pytest/test_gsb_receiving_62510.py` — 24 个 pytest 验收用例。

## 运行

```bash
# 端到端场景自检（输出 JSON 报告，全部不变量通过时退出码 0）
.venv/bin/python solve.py
.venv/bin/python -m receiving

# 任务测试
.venv/bin/python -m pytest test/pytest/test_gsb_receiving_62510.py -v

# 直接用 TTP CLI 验证模板
.venv/bin/ttp -d receiving/examples/parent_a.txt \
  -t receiving/templates/parent_canonical.ttp -o json
```

## 验收与防串票约定

- 发布条件仅为**本票解析出的父章**去空白后严格等于 `OK`；模板不提供 `default="OK"`，
  闸门不读取历史回执或上一张票结果。子组章不能替代父章。
- 票身份使用唯一 `ticket_id`，显示号 `A` 可以重复；两张父票各产生且仅产生一张
  `AcceptanceReceipt`（重复 `finalize` 返回同一回执，验收计数不增加）。
- 回执含 `fields`（实际字段）、`full_ticket`（全部条目与子组整票内容）和
  `subgroup_attributions`（子组到父票的归属）。被拒票的子组只存在于其本人回执中，
  不会进入 `published`，不存在悬空子组。
