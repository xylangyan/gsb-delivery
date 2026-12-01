# GSB1109-PERSONAL-43851 调拨名单迁仓筛选核验报告

> 由 `gsb1109_43851/run_verification.py` 本地实跑生成；复现：`.venv/bin/python gsb1109_43851/run_verification.py`

**核验结果：26/26 项通过**，全部不变量成立。

## 1. 场景与口径

- 旧仓：`gsb1109_43851/data/transfer_old.csv`，表头为旧 8 列 + 后补列 `location`，由 `redbird.repos.CSVFileRepo` 读取。
- 新仓：`gsb1109_43851/data/transfer_new.jsonl`（一行一条 JSON），由新增的 `redbird.repos.JSONLinesRepo`（Red Bird `TemplateRepo` 子类）读取；另用 `data/transfer_new_dir/` 的一记录一文件镜像跑自带 `redbird.repos.JSONDirectoryRepo` 旁证。
- 库位四态约定：`missing_upload`=CSV 物理短行/JSON 缺键（没上传）；`blank_empty`=CSV 空串单元格/JSON `""`（库位空白）；`explicit_null`=JSON `null`（清楚填了 null，CSV 转写标记 `{{null}}`）；`normal_location`=普通库位（如 `B-07-03`）。
- 常用筛选 `location_filter_v1`：`region == '华东'` 且 （库位状态 ∈ {没上传, 清楚 null} 或 `location == 'B-07-03'`），按原件顺序取前三行。

状态计数（CSV / JSONL）：

| 状态 | CSV 行数 | JSONL 行数 |
| --- | --- | --- |
| 没上传 MISSING | 4 | 4 |
| 空白 BLANK(空串) | 3 | 3 |
| 清楚 null NULL | 0 | 2 |
| 普通库位 LOC | 5 | 7 |

## 2. 旧仓粗筛复现（历史调用方写法）

历史粗筛表达式（Red Bird 现有 `filter_by` + `in_` Operation）：

```python
repo.filter_by(region='华东', location=in_([None, 'B-07-03'])).limit(3)
```

| 步骤 | 结果 transfer_id（按文件物理顺序） |
| --- | --- |
| 粗筛全量 `all()` | DB-43851-001, DB-43851-002, DB-43851-003, DB-43851-004, DB-43851-006, DB-43851-009, DB-43851-011 |
| 粗筛首页 `.limit(3)` | DB-43851-001, DB-43851-002, DB-43851-003 |
| `filter_by(location=None)` | DB-43851-001, DB-43851-003, DB-43851-004, DB-43851-009, DB-43851-011 |
| `filter_by(location='B-07-03')` | DB-43851-002, DB-43851-006 |

客户原来看到的第 1 页（粗筛前三行）：`DB-43851-001`、`DB-43851-002`、`DB-43851-003`。其中 **`DB-43851-003`（第 3 行，华东，库位空白空串）被旧仓粗筛拿到，但按精确口径最终应减掉**——stock CSV 仓在 `redbird/repos/csv.py:156` 把所有空串归一成 `None`，与物理缺列不可区分。

旧仓粗筛分页（页大小 3，`all()` 后切片，等价于既有分页方式）：

| 页码 | 粗筛页 |
| --- | --- |
| 第 1 页 | DB-43851-001, DB-43851-002, DB-43851-003 |
| 第 2 页 | DB-43851-004, DB-43851-006, DB-43851-009 |
| 第 3 页 | DB-43851-011 |

## 3. 精确口径与同页补位

状态感知仓仍走同一个 `filter_by`（返回标准 `TemplateResult`，`.all()/.limit(3)/.count()/.first()` 不变）：

```python
audit_csv = StateAwareCSVRepo(filename='transfer_old.csv', fieldnames=CSV_HEADERS)
page1 = audit_csv.filter_by(region='华东', location=LocationMissingOrEqual('B-07-03')).limit(3)
```

| 后端 | 精确全量（原件顺序） | 精确首页前三 |
| --- | --- | --- |
| CSV（状态感知） | DB-43851-001, DB-43851-002, DB-43851-004, DB-43851-006, DB-43851-011 | DB-43851-001, DB-43851-002, DB-43851-004 |
| JSONL（状态感知） | DB-43851-001, DB-43851-002, DB-43851-004, DB-43851-006, DB-43851-011, DB-43851-013, DB-43851-016 | DB-43851-001, DB-43851-002, DB-43851-004 |

- 减掉的行：`DB-43851-003`（空白 `""`，不属于约定的「缺值」）；同类还有第 9 行 `DB-43851-009`。
- 补在同页的行：粗筛序列第 4 个命中 **`DB-43851-004`（第 4 行，华东，物理缺列=没上传）**，在修正后第 1 页占据第 3 位。
- 修正后 CSV 分页：

| 页码 | CSV 精确页 | JSONL 精确页 |
| --- | --- | --- |
| 第 1 页 | DB-43851-001, DB-43851-002, DB-43851-004 | DB-43851-001, DB-43851-002, DB-43851-004 |
| 第 2 页 | DB-43851-006, DB-43851-011 | DB-43851-006, DB-43851-011, DB-43851-013 |
| 第 3 页 | — | DB-43851-016 |

## 4. 两边核对（对得上的部分）

- 共享核心 `DB-43851-001..012` 在两边的四态映射一一对应（CSV 短行↔JSON 缺键、CSV 空字段↔JSON `""`、同库位字符串）。
- 同一精确筛选在共享核心上两边给出**同序同集合**：`DB-43851-001, DB-43851-002, DB-43851-004, DB-43851-006, DB-43851-011`（CSV 核心即全部 12 行）。
- 新仓 JSONL 因不做空串归一，stock `filter_by(location=None)` 精确命中 `DB-43851-001, DB-43851-004, DB-43851-011, DB-43851-013`（缺键 001/004/011 + 显式 null 013），`filter_by(location='B-07-03')` 命中 `DB-43851-002, DB-43851-006, DB-43851-016`；二者按行序并集即 JSONL 精确全量。
- JSONL 全量比 CSV 核心多出新系统记录 `DB-43851-013`（华东显式 null）与 `DB-43851-016`（华东新的 B-07-03），属于新仓独有的一部分数据。

## 5. 不能等价下推的部分：原后端在哪里给出不同集合

| 位置 | 行为 | 对集合的影响 |
| --- | --- | --- |
| `redbird/repos/csv.py:153-157` `CSVFileRepo.data_to_item` | `{key: None if val == "" else val}`，把所有空串归一成 `None` | 空白行 003/009 与物理缺列行 001/004/011 在 item/查询层不可区分，粗筛多拿空白行 |
| `redbird/repos/json.py:149-153` `JSONDirectoryRepo.data_to_item` | 同样的空串→`None` 复制逻辑 | 一记录一文件 JSON 仓跑同一粗筛也多拿 003/009（见下方旁证集合） |
| `redbird/utils/query.py:30-34` `QueryMatcher.get_value` | `KeyError` 时返回 `None` | JSON 缺键与显式 `null` 在查询求值时合并；Operation 无法仅凭 item 值区分 |
| `redbird/utils/query.py:23-28` `QueryMatcher.__contains__` | 普通键走 `==`，Operation 走 `evaluate` | 下推/内存匹配都经过上述归一后的 item，四态谓词无法等价表达 |
| `redbird/repos/csv.py:142-143` + `csv.py:113-121` | `DictReader(fieldnames=get_headers())` 且首行被 `next(reader)` 跳过 | 若仓仍配旧 8 表头，后补 `location` 列的值落入 `None` restkey（见本节末探针表），筛选完全看不到新列 |
| `redbird/repos/json.py:106` 与 `docs/repos/json_dir.rst` | `path.glob('*.json')` 顺序由操作系统决定，文档明确不保证 | JSON 目录仓分页顺序不稳定；客户关心的原顺序需靠显式行序字段或 JSONL 行序保证 |

同一粗筛表达式 `region=华东 & location∈[None,'B-07-03']` 的实跑集合：

| 后端/读法 | 命中 id（实际顺序或排序集合） |
| --- | --- |
| CSVFileRepo（stock，含空串归一） | DB-43851-001, DB-43851-002, DB-43851-003, DB-43851-004, DB-43851-006, DB-43851-009, DB-43851-011 |
| JSONLinesRepo（stock，保留空串） | DB-43851-001, DB-43851-002, DB-43851-004, DB-43851-006, DB-43851-011, DB-43851-013, DB-43851-016 |
| JSONDirectoryRepo（stock，含空串归一） | glob 顺序: DB-43851-002, DB-43851-003, DB-43851-004, DB-43851-013, DB-43851-009, DB-43851-006, DB-43851-011, DB-43851-016, DB-43851-001 |
| JSONDirectoryRepo 排序后集合 | DB-43851-001, DB-43851-002, DB-43851-003, DB-43851-004, DB-43851-006, DB-43851-009, DB-43851-011, DB-43851-013, DB-43851-016 |
| 状态感知精确口径（CSV/JSONL 一致首页） | DB-43851-001, DB-43851-002, DB-43851-004 |

- 共享核心上，CSV stock 粗筛与 JSONDirectory stock 粗筛集合相同且都含空白行 `003/009`；JSONL（不做归一）的同表达式不含 `003/009`——差异根源是**空串归一化**，不是地区条件或 `In` 操作。
- 因此「缺值」的三态细分不能用现有 stock `filter_by` 谓词等价下推到 CSV / JSONDirectory 后端；本核验包用原始解析 + 状态感知 `query_items` 修正，并保留标准 `filter_by` 返回与分页。

旧表头配置探针（仓只登记旧 8 列时）实际读到的 restkey：

| transfer_id | 落入 None restkey 的值 |
| --- | --- |
| DB-43851-002 | ["B-07-03"] |
| DB-43851-003 | [""] |
| DB-43851-005 | ["A-01-02"] |
| DB-43851-006 | ["B-07-03"] |
| DB-43851-008 | [""] |
| DB-43851-009 | [""] |
| DB-43851-010 | ["B-07-03"] |
| DB-43851-012 | ["B-09-11"] |

## 6. 记录原件的无损转写

- 约定可逆编码：CSV 短行（末列缺字段）↔ JSON 缺键；CSV 空字段 ↔ JSON `""`；CSV 标记 `{{null}}` ↔ JSON `null`；普通字符串原样。数值列 `line_no/qty` 转写时按整数还原。
- 实跑往返产物：`out/transfer_new_as_csv.csv`（JSONL 16 条→约定 CSV）、`out/transfer_old_as_jsonl.jsonl`（CSV 12 条→JSONL）。
- JSONL 四态 → CSV → JSONL 往返后对象与原文件逐对象相等；CSV → JSONL 后 001/004/007/011 恢复为缺 `location` 键。
- 核验前后三份原件（CSV、JSONL、16 个 JSON 目录文件）SHA-256 全部不变；stock 仓读取是只读的，信息损失只发生在 `data_to_item` 的内存映射层，原件始终可经 `audit.read_csv_raw/read_jsonl_raw` 无损找回。

## 7. 兼容性与复现

- 未改动 `CSVFileRepo` / `JSONDirectoryRepo` 既有行为；新增 `redbird/repos/jsonl.py::JSONLinesRepo` 并在 `redbird/repos/__init__.py` 导出，它与其它仓一样返回 `TemplateResult`，历史调用方的 `repo.filter_by(**kwargs).all()/.first()/.count()/.limit(n)` 与 `all()[offset:offset+size]` 分页方式原样可用（见 `test_gsb1109_43851.py`）。
- 复现核验：`.venv/bin/python gsb1109_43851/run_verification.py`
- 场景不变量测试：`.venv/bin/python -m pytest gsb1109_43851/ redbird/test/repo/test_jsonl.py -q`
- 重新生成夹具：`.venv/bin/python gsb1109_43851/make_fixtures.py`

## 8. 检查项明细

| # | 检查项 | 结果 | 证据/细节 |
| --- | --- | --- | --- |
| 1 | CSV 原件含物理缺列(MISSING)与空串(BLANK)两类约定表示 | PASS | counts={'missing_upload': 4, 'blank_empty': 3, 'explicit_null': 0, 'normal_location': 5} |
| 2 | JSONL 同一组业务键下四态齐全（缺键/null/空串/普通库位） | PASS | counts={'missing_upload': 4, 'blank_empty': 3, 'explicit_null': 2, 'normal_location': 7} |
| 3 | 旧仓粗筛完整命中序列与设计一致 | PASS | ['DB-43851-001', 'DB-43851-002', 'DB-43851-003', 'DB-43851-004', 'DB-43851-006', 'DB-43851-009', 'DB-43851-011'] |
| 4 | 旧仓粗筛 .limit(3) 与 .all()[:3] 同页（现有分页方式可用） | PASS | limit=['DB-43851-001', 'DB-43851-002', 'DB-43851-003'] slice=['DB-43851-001', 'DB-43851-002', 'DB-43851-003'] |
| 5 | 陷阱行 DB-43851-003（华东/空白空串）被旧仓粗筛拿到 | PASS | stock item 中 location 已被 csv.py:156 归一成 None |
| 6 | 旧仓 filter_by(location=None) 把空白行 003/009 也计入 | PASS | ['DB-43851-001', 'DB-43851-003', 'DB-43851-004', 'DB-43851-009', 'DB-43851-011'] |
| 7 | 若 CSV 仓仍用旧表头配置，后补 location 列被藏进 None restkey | PASS | 见 redbird/repos/csv.py:142-143 与 csv.DictReader restkey 行为 |
| 8 | 精确查询返回的仍是 Red Bird BaseResult/TemplateResult | PASS | TemplateResult |
| 9 | CSV 精确集合与原始四态参考实现完全一致 | PASS | ['DB-43851-001', 'DB-43851-002', 'DB-43851-004', 'DB-43851-006', 'DB-43851-011'] |
| 10 | 精确首页前三行 = 001/002/004；陷阱行 003 最终被减掉 | PASS | ['DB-43851-001', 'DB-43851-002', 'DB-43851-004'] |
| 11 | 粗筛第 4 个命中 DB-43851-004 补入同页第 3 位 | PASS | coarse#4=DB-43851-004 |
| 12 | count()/first() 等既有 Result 方法可用 | PASS | count=5, first=DB-43851-001 |
| 13 | CSV 精确分页顺序重复执行稳定且等于物理行序 | PASS | line_no 序列=[1, 2, 4, 6, 11]；CSV 按文件行序读取 |
| 14 | JSONL stock filter_by(location=None) 只命中缺键+显式null（空串不再被归一） | PASS | ['DB-43851-001', 'DB-43851-004', 'DB-43851-011', 'DB-43851-013'] |
| 15 | JSONL stock 库位=B-07-03 + 华东 命中 002/006/016（地区限制生效） | PASS | ['DB-43851-002', 'DB-43851-006', 'DB-43851-016'] |
| 16 | JSONL 精确集合与原始参考一致，且首页与 CSV 修正页同为 001/002/004 | PASS | all=['DB-43851-001', 'DB-43851-002', 'DB-43851-004', 'DB-43851-006', 'DB-43851-011', 'DB-43851-013', 'DB-43851-016'] page1=['DB-43851-001', 'DB-43851-002', 'DB-43851-004'] |
| 17 | JSONL 行序分页稳定（.limit(3) 与切片一致） | PASS |  |
| 18 | 共享 12 个业务键在 CSV/JSONL 的四态映射一一对应 | PASS | MISSING<->缺键、BLANK<->空串、LOC<->同库位 |
| 19 | 同一筛选在两边共享核心上给出同序同集合（对得上的部分） | PASS | csv=['DB-43851-001', 'DB-43851-002', 'DB-43851-004', 'DB-43851-006', 'DB-43851-011'] jsonl=['DB-43851-001', 'DB-43851-002', 'DB-43851-004', 'DB-43851-006', 'DB-43851-011'] |
| 20 | 同一粗筛表达式在 CSV 与 JSONL 共享核心上集合不同：差异恰为空白行 003/009 | PASS | csv_coarse=['DB-43851-001', 'DB-43851-002', 'DB-43851-003', 'DB-43851-004', 'DB-43851-006', 'DB-43851-009', 'DB-43851-011'] jsonl_coarse_shared=['DB-43851-001', 'DB-43851-002', 'DB |
| 21 | 自带 JSONDirectoryRepo 粗筛同样把空白空串归一成 None（多拿 003/009） | PASS | 实际(排序后)=['DB-43851-001', 'DB-43851-002', 'DB-43851-003', 'DB-43851-004', 'DB-43851-006', 'DB-43851-009', 'DB-43851-011', 'DB-43851-013', 'DB-43851-016']；glob 原始顺序不保证 |
| 22 | JSONL(四态) -> 约定 CSV(短行/空串/{{null}}标记) -> JSONL 无损往返 | PASS | 往返 16 条；null 以 {{null}} 标记可逆 |
| 23 | 旧 CSV(物理缺列/空串) -> JSONL(缺键/空串) 无损转写 | PASS | 转写 12 条；短行恢复为缺键 |
| 24 | stock CSV item 视图把 MISSING 与 BLANK 都显示为 None（有损点定位） | PASS | redbird/repos/csv.py:156 `None if val == '' else val` |
| 25 | 核验全程只读原件，CSV/JSONL/JSON 目录哈希前后一致 | PASS | 转写产物只写入 gsb1109_43851/out/ |
| 26 | 历史调用方方式在 JSONLinesRepo 上继续可用（filter_by 返回/limit/first/update/delete） | PASS | compat_smoke.jsonl |
