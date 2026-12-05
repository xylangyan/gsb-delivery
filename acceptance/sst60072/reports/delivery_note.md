# 共享字符串槽改动单 60072 — 交付说明

## 场景固定量

- 槽位共 3 个，目录不许加槽、不许重排：槽 0 = 粗体 QA，槽 1 = 无格式 QA，槽 2 = 无格式 QB。
- 收件坐标：`表一!A1 -> 槽0`、`表二!B1 -> 槽0`、`表三!C1 -> 槽1`。
- 锁：`表二!B1` 指针钉在 0 且已签默认粗体 QA；`表三!C1` 指针钉在 1；槽 2 即使可改内容也不借给 A1。
- 改动单 CO-1：`表一!A1` 改斜体 QA，只许可继续指 0 或改指 1。
- 本地签单：R1 核 B1 的默认 Roo 粗体读法；R2 核 C1 纯文本 QA；R3 是 C1 的普通 Roo 旧回条，只接受不带标记的 QA。

## Roo 两种读法（原入口实测）

- 默认读法 `Roo::Excelx.new(path)`：富文本 run 经 `SharedStrings#use_html?` 命中 `b/i/u` 后返回 `<html><i>QA</i></html>` 一类带标记串。
- 纯文本读法 `Roo::Excelx.new(path, disable_html_wrapper: true)`：同一槽只拼接 `<t>` 文本，返回 `QA`。
- 斜体片段的纯文本仍是 `QA`，所以 R2（只核纯文本）可继续签；但默认读法变成带 `<i>` 标记，R3 明确拒收带标记 QA。

## 最低费用方案与费用账

唯一能同时满足 CO-1、R1、R2 的最低费用方案费用为 2（`out/plan_audit.json` 的 6 个唯一候选可追溯）：

1. 槽 1 片段由无格式 QA 换成批准的斜体片段 `F_ITALIC_QA` —— 改一项共享字符串，计 1。
2. `表一!A1` 指针由 0 改指 1 —— 改一格引用，计 1。

结果：A1 默认读法 = `<html><i>QA</i></html>`（CO-1 达成）；B1 仍指槽 0 粗体 QA（R1 通过，指针未移）；C1 仍指槽 1，纯文本 = `QA`（R2 通过，指针未移）。

## 旧单冲突（无共同交法）

- 冲突格：`表三!C1`；挡单：`R3-C1-plain-only`。
- 该格指针不能移，始终指槽 1；要让 A1 拿到斜体 QA，槽 1 必须换成斜体片段，于是 C1 的默认 Roo 读法实际为 `<html><i>QA</i></html>`（实际共享项见 `out/verification.json` 的 `feasibility.actual_slot_1_default_reading`）。
- R3 只接受不带标记的 QA，故该方案下 R3 判冲突；保留槽 1 为无格式虽能过 R3，却没有任何许可槽能让 A1 读到斜体 QA（槽 0 被 B1 的粗体签单钉死，槽 2 禁借，目录不许加槽）。
- 结论：全可行方案不存在，斜体更正这一组没有共同交法。交付件为费用最少（2）的可重开候选副本，并随附冲突报告，不擅自降格 R3。

## 副本写入与不变量

- 只复制一份工作簿，枚举行程全部在内存模型上完成；落盘仅替换受影响条目，未整体重建、未反复重开。
- CRC 比对确认仅 `xl/sharedStrings.xml` 与 `xl/worksheets/sheet1.xml` 两个条目变化；`sheet2.xml`、`sheet3.xml` 字节不变，B1/C1 坐标与其他字段照旧。
- 槽位数保持 3，顺序不变；槽 2 仍为 `<si><t>QB</t></si>`，未借出。

## 复现命令

```bash
bundle exec ruby acceptance/sst60072/build_workbook.rb acceptance/sst60072/case
bundle exec ruby acceptance/sst60072/solver.rb acceptance/sst60072/case
bundle exec ruby acceptance/sst60072/verify.rb
```

产物：`out/batch_qa_candidate_min_fee.xlsx`、`out/plan_audit.json`、`out/verification.json`、`out/verification.md`。
