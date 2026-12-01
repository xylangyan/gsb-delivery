# GSB1109-PERSONAL-43851 调拨名单 CSV→JSON 迁仓筛选核验

用 Red Bird 对同一组调拨名单在旧 CSV 仓与新「一条一条 JSON」仓之间核对常用筛选、
分页顺序与空值语义。完整实跑结果见 [`VERIFICATION_REPORT.md`](./VERIFICATION_REPORT.md)
（由脚本生成，26/26 检查通过）。

## 业务约定（库位四态）

同一组业务键：`line_no, transfer_id, sku, region, from_wh, to_wh, qty, operator, location`。

| 业务含义 | 旧 CSV（`data/transfer_old.csv`） | 新 JSONL（`data/transfer_new.jsonl`） |
| --- | --- | --- |
| 库位没上传 `missing_upload` | 物理缺列：数据行字段数少于表头，末列 `location` 无字段（短行，行尾无逗号） | 缺键：JSON 对象没有 `location` |
| 库位空白 `blank_empty` | 显式空串：`location` 位置是空字段（行尾逗号，单元格 `""`） | `"location": ""` |
| 清楚填了 null `explicit_null` | 旧 CSV 原生无此态；互换转写用保留标记 `{{null}}` | `"location": null` |
| 普通库位 `normal_location` | 非空字符串，如 `B-07-03` | 同左 |

CSV 表头 = 旧 8 列（`line_no..operator`）+ 后补列 `location`，仓用
`CSVFileRepo(filename=..., fieldnames=CSV_HEADERS)` 显式登记。

本次核对的筛选口径 `location_filter_v1`：

```python
region == "华东" and (location 状态 in {missing_upload, explicit_null}
                      or location == "B-07-03")
# 按原件物理顺序取前三行（页大小 3）
```

注意：`blank_empty`（空串）是已上传的确定业务状态，**不计入**「缺值」。

## 剧本设计（行号即原件顺序）

- 粗筛（历史写法 `filter_by(region="华东", location=in_([None, "B-07-03"]))`，
  依赖 stock 仓把空串/缺键都归一成 `None`）命中序列：
  `001, 002, 003, 004, 006, 009, 011`，首页 `.limit(3)` = `001, 002, 003`。
- **陷阱行 `DB-43851-003`（第 3 行，华东，空白空串）**：旧仓粗筛首页能拿到，
  精确口径应减掉（同类还有 `DB-43851-009`）。
- **补位行 `DB-43851-004`（第 4 行，华东，物理缺列=没上传）**：它是粗筛第 4 个
  命中，修正后第 1 页第 3 位由它补入 → 修正首页 `001, 002, 004`。
- 地区限制旁证：`007/008`（华南）、`010`（华北，库位恰为 `B-07-03`）均不得入页。
- 新 JSONL 另有 `013`（华东显式 null）、`016`（华东新 `B-07-03`）等新仓记录，
  精确全量为 `001,002,004,006,011,013,016`，首页与 CSV 修正页完全相同。

## 目录

- `audit.py`：四态约定、原始解析器（绕过 stock 的 `""→None` 归一）、精确谓词、
  稳定分页、`LocationMissingOrEqual` Operation 与 `StateAwareCSVRepo` /
  `StateAwareJSONLRepo`（覆盖 `query_items`，但 `filter_by` 仍返回标准
  `TemplateResult`，`.all()/.limit()/.first()/.count()` 用法不变）、
  CSV↔JSONL 无损转写与哈希工具。
- `make_fixtures.py`：从固定场景表生成三份原件（CSV、JSONL、`data/transfer_new_dir/`
  一记录一文件镜像，供自带 `JSONDirectoryRepo` 旁证）。
- `run_verification.py`：实跑全部核验，打印 PASS/FAIL，生成
  `VERIFICATION_REPORT.md` 与 `out/verification_result.json`；有不变量失败时退出码非 0。
- `test_gsb1109_43851.py`：场景不变量 pytest。
- `data/`：名单原件（只读输入）；`out/`：转写产物与机器可读结果。

## 运行

```bash
# 生成/重置夹具
.venv/bin/python gsb1109_43851/make_fixtures.py

# 本地核验（生成报告）
.venv/bin/python gsb1109_43851/run_verification.py

# 不变量测试（含 Red Bird 新增 JSONL 仓测试）
.venv/bin/python -m pytest gsb1109_43851/ redbird/test/repo/test_jsonl.py -q
```

## 关键结论

- **对得上**：共享 12 个业务键在 CSV/JSONL 的四态映射一一对应；精确筛选在两边
  给出同序同集合，修正首页均为 `DB-43851-001/002/004`；顺序由 CSV 行序 /
  JSONL 行序保证，重复分页稳定。
- **不能等价下推**：stock `CSVFileRepo.data_to_item`
  （`redbird/repos/csv.py:156`）与 `JSONDirectoryRepo.data_to_item`
  （`redbird/repos/json.py:152`）把空串归一成 `None`，`QueryMatcher.get_value`
  （`redbird/utils/query.py:33`）又把缺键当 `None`，导致同一粗筛表达式在旧后端
  多拿空白行 `003/009`；JSON 目录仓 `glob` 顺序不保证
  （`redbird/repos/json.py:106`），分页顺序有风险。
- **无损转写**：约定编码下 JSONL 四态 ↔ CSV 短行/空字段/`{{null}}` 标记可往返
  逐对象相等；核验前后原件 SHA-256 不变——损失只发生在 stock 仓的内存 item 映射层，
  原件可随时经 `audit.read_csv_raw/read_jsonl_raw` 无损找回。
- **兼容性**：未改动既有 CSV/JSON 仓行为；新增 `redbird/repos/jsonl.py` 的
  `JSONLinesRepo` 并在 `redbird/repos/__init__.py` 导出，历史调用方的
  `repo.filter_by(**kwargs).all()/.limit(n)` 与 `all()[offset:offset+size]`
  分页方式继续可用（`redbird/test/repo/test_jsonl.py` 与本目录测试覆盖）。
