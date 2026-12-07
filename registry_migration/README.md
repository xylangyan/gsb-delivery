# registry_migration

资料中心离线文件登记的双读取端迁移工具。它把一批档案登记行（原 `file` URI
字样、原登记号、该行当时已实物核实的实际文件编号）同时建成两套**原生可重开
的 SQLite 索引**：

- 旧读取端 **WHATWG**：`yarl.URL(uri_text)`（yarl 默认读法）；
- 新读取端 **RFC 3986**：`yarl.URL(uri_text, mode="rfc")`。

索引键按各自 URL 对象的**实际相等**分组（进程内直接以 `URL` 对象为字典键；
落库签名复刻 `URL.__eq__` 的比较分量 `(scheme, netloc, path, query, fragment,
empty-mask)`，而不是 pickle 状态——相等的 URL 对象其内部 `_empty` 掩码可能
不同）。

工具只解析提供的本地字样并做 URL 相等核对：不调用 `urljoin`、不做路径上盘
探查、不打开 `file:` 地址指向的文件、不访问网络。文件同一性只认档案给出的、
已实物核过的文件编号；文件名或查询片印刷相同不等于同一文件。

## 题面小单的结论

| 原号 | 字样 | 实物文件编号 | WHATWG 键（v1） | RFC 键（v1） |
| --- | --- | --- | --- | --- |
| A | `file:/daily/a` | `DOC-0001` | `file:///daily/a`（与 B/C 同键，冲突） | `file:/daily/a`（独立刊项） |
| B | `file:///daily/a` | `DOC-0002` | `file:///daily/a`（冲突键内） | `file:///daily/a`（与 C 合并刊一项） |
| C | `file:///daily/a` | `DOC-0002` | `file:///daily/a`（冲突键内） | `file:///daily/a`（B/C 一个入口，可回查 C） |

撤掉 A 的签认（修订 `data/revision_withdraw_a.json`，只点名删除 `A`）后：
WHATWG 与 RFC 都只剩 `file:///daily/a` 下的 B/C 单一文件刊项；v1 旧版在
两份索引与 `deliverables/snapshots/` 冻结库中仍可按当时读法复查。

## 输入格式

`build --archive` 自动识别：

- `.jsonl` / `.ndjson`：每行一个记录，字段名兼容
  `reg_id/登记号/原登记号`、`uri_text/uri/file_uri/原file URI字样`、
  `file_no/file_id/文件编号/实际文件编号/当时确认实际文件编号`、
  `segment_id/段`；
- `.json`：记录数组或 `{"records": [...]}`；
- `.tsv` / `.csv` / `.txt`：带表头（支持上述中文/英文别名）或无表头的
  位置列 `登记号, URI字样, 文件编号`；支持 `===== 段 S01 =====`、
  `----- segment S02 -----` 等段标记与 `键: 值` 散行。

解析为单次流式扫描；完全一样的连续字样行不会被去重，每个原登记都作为真实
成员保留（带段号、行号、全局序号）。

修订文件（`--revision` 可重复，按顺序应用）：

```json
{
  "version_id": "v2",
  "label": "撤掉 A 的签认",
  "note": "只点名删除 A",
  "delete": ["A"],
  "replace": [
    {"reg_id": "R9", "uri_text": "file:/new/x", "file_no": "DOC-9"}
  ]
}
```

修订只删除或替换点名的原登记；每个版次的有效登记状态都写入索引，旧版可
随时重开复查。

## 命令

```bash
# 全量重建两份索引 + 报告（可带多个修订，按序物化 v1/v2/...）
.venv/bin/python -m registry_migration build \
  --archive data/small_sheet.jsonl \
  --revision data/revision_withdraw_a.json \
  --outdir deliverables

# 对已存在的索引追加单笔修订；段缓存使无关登记段直接复用
.venv/bin/python -m registry_migration apply-revision \
  --outdir deliverables --revision data/revision_withdraw_a.json

# 重开两份 SQLite，用 yarl URL 相等重新计算全部键/成员/状态并比对
.venv/bin/python -m registry_migration verify --outdir deliverables

# 查一个读键（key-text 或签名），含冲突明细
.venv/bin/python -m registry_migration query-key --outdir deliverables \
  --mode whatwg --key-text 'file:///daily/a' --version v1

# 两份组之间共用了哪些真正原登记
.venv/bin/python -m registry_migration shared --outdir deliverables --version v1

# 从索引重新生成 Markdown/JSON/CSV 报告
.venv/bin/python -m registry_migration report --outdir deliverables

# 测试
.venv/bin/python -m pytest registry_migration/tests -o addopts="" -q
```

## 索引 Schema（每个 `*_index.sqlite` 一份，mode 记在 `meta`）

- `meta(key, value)`：mode、reader API、yarl/tool 版本、档案 SHA-256、
  `current_version_id`；
- `versions`：版次链（`version_id`、label、parent、origin、修订 JSON、
  有效登记数）；
- `registrations(version_id, reg_id, uri_text, file_no, segment_id, line_no, ordinal)`：
  每版有效登记；
- `keys(key_signature PK, mode, key_text, scheme, netloc, path, query, fragment,
  empty_flag, first_version_id)`：URL 相等类的可查询投影；
- `key_members(version_id, key_signature, reg_id, ordinal, ...)`：键下真实
  成员，保留实际成员与顺序；
- `entries(version_id, key_signature, status clean|conflict, file_no,
  member_count, member_reg_ids_json, distinct_file_nos_json)`：一个读键只刊
  一项（clean 时 `file_no` 为共同实物编号）；冲突键 `file_no` 为空；
- `conflicts(version_id, key_signature, key_text, distinct_file_nos_json,
  sides_json, conflict_reg_ids_json)`：冲突原号与按文件编号分边；
- `segment_cache(segment_id, content_hash, mode, payload_json)`：段级键分组
  内容寻址缓存，支撑单笔撤单只重算受影响段。

另有视图 `current_entries` / `current_conflicts` 指向 `meta.current_version_id`。

## 增量语义

长日单（`data/long_day_sheet.jsonl`，7200 行 / 120 段，含大量逐字相同的
连续段）一次解析成段。每个版次建索引时，段内有效行的内容哈希不变即命中
`segment_cache`；单笔撤单/替换只改变点名登记所在段的哈希，只有这些段重新
走 yarl 解析，其余段的键分组原样合并。测试
`test_segment_cache_recomputes_only_touched_segment` 用调用计数证明第二次
物化仅触发一个段的解析。

## 代码结构

- `model.py`：`Registration` / `Revision` / `VersionState` / `Segment`；
- `archive.py`：多格式一次解析与修订解析；
- `reading.py`：yarl 双读法、相等签名、URL 对象分组与分类；
- `store.py`：SQLite 原生索引读写、段缓存、重开查询；
- `engine.py`：版次物化、段缓存合并、双端建库、跨端共用分析、构建/追加入口；
- `report.py`：`conflict_originals.json`、`cross_mode_shared.json`、
  `key_ranges_*.csv`、`migration_report.md`；
- `cli.py` / `__main__.py`：命令行；
- `tests/test_registry_migration.py`：19 项端到端与单元测试。
