# Discount Service (盘点应用)

一个可运行的服务：网页台与结算端从同一份获批折让工作簿读取数据，
审批单以原子版本发布，窄窗读取不复制整表格式。

## 运行

```bash
# 生成示例工作簿（B2:D4 合并锚 B2=0.25，格式 0%，另含数万行区域外数据）
.venv/bin/python -m discount_service.sample_data data/discounts.xlsx --rows 30000

# 启动服务
.venv/bin/python -m discount_service.server data/discounts.xlsx --port 8625
```

## 接口

- `GET /api/version` — 当前文件版次与摘要（客户可查实际使用的文件版次）。
- `GET /api/window?range=C3:D3[&version=N]` — 一个窄窗内每格的
  `display`（网页显示，如 `25%`）、`value`（结算数值，如 `0.25`）、
  `anchor`（原坐标，如 `B2`）与 `kind`（`merged`/`value`/`blank`，
  真空白单独表示）。锚在窗外时仍按锚解析。
- `GET /api/revision[?version=N]` — 该版可打开的修订副册（xlsx）。
- `POST /api/approve` — 发布审批单：
  `{"corrections": {"C3:D3": 0.5}, "keep_merged": [["C3","C4"]]}`。
  冲突（如同一合并区域内要求不同折让）返回 409，不发布，三处保持上一版。

同一响应内的网页显示、结算数值与副册摘要永远属于同一版；
跨请求可用 `version=N` 钉住同一版次，与更正发布交错也不混版。

## 合规布局

审批只重写其范围（更正区域及相连合并）内的合并关系：范围内按取值分组，
求最小不相交矩形划分——一处合并只记其锚，独立存值格各记一格，
存值格总数最少；范围外的值、格式与合并关系原样保持。

## 测试

```bash
.venv/bin/python -m pytest tests/test_discount_service.py -q
```
