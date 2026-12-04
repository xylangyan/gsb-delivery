# GSB1109-PERSONAL-60001 证据恢复实验

本目录是题述两 V1 组 Dataset-XML → Dataset-JSON → Dataset-XML 实测与预算附单优化的可复现产物。

## 复现

在仓库根目录执行：

```bash
./.venv/bin/python gsb1109-evidence/scripts/run_gsb1109.py --budget 124
```

脚本会重建匿名样件、调用 odmlib 原生转换器、写回 XML、执行身份比对和证据子集枚举，并重新生成 `output/audit.json` 与 `evidence/` 下的附单。

可用 `--budget` 切换附单字节上限；`evidence/budget_frontier.json` 已保存预算扫描结果。

## 目录

- `input/anonymous_v1_c.xml`：两个 ItemGroup、各含 `V1` 访视字段的匿名 Dataset-XML 1.0.1 样件。
- `output/v1_group_a.json`、`output/v1_group_b.json`：odmlib 原生生成的标准 Dataset-JSON 1.1 成品。
- `output/roundtrip/`：由 Dataset-JSON 经 `dataset_json_to_dataset_xml` 读回并重新装载的 XML。
- `output/reorder_check/`：列元数据与行值同步重排后的 JSON/XML 检查件。
- `output/audit.json`：逐格比对、标准字段检查、重排检查和预算结果。
- `evidence/evidence_attachment.json`：默认 124 B 降预算下的最优紧凑附单，实测 123 B。
- `evidence/shared_def_two_coords.json`：题述“一份共享定义 + 两个坐标”方案，173 B。
- `evidence/naive_three_cell_credentials.json`：三条自包含逐格凭据，177 B。
- `evidence/evidence_plan.json`：方案比较、依赖闭包和候选成本。
- `evidence/budget_frontier.json`：64–480 B 预算的穷举最优前沿。
- `REPORT.md`：完整中文实验报告与仍缺证位置。
