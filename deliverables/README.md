# 交付清单（GSB1109-PERSONAL-60176）

本目录是资料中心离线登记换端迁移的正式产物，由
`.venv/bin/python -m registry_migration build --archive data/small_sheet.jsonl
--revision data/revision_withdraw_a.json --outdir deliverables` 生成，并通过
`verify` 用 yarl URL 相等重算复核（20 项工具测试全部通过）。

## 两份原生可重开索引

- `whatwg_index.sqlite` — 旧读取端，yarl WHATWG 读法 `yarl.URL(uri_text)`。
- `rfc_index.sqlite` — 新读取端，RFC 3986 读法 `yarl.URL(uri_text, mode="rfc")`。

两者都是标准 SQLite 数据库，可用 `sqlite3 deliverables/whatwg_index.sqlite`
或任意 SQLite 驱动打开；`meta` 表记录 mode、yarl 版本与档案 SHA-256。
每个库含 `v1`（A/B/C 原始小单）与 `v2`（撤掉 A 的签认后）两个版次。

## 冲突原号

- `conflict_originals.json` — 全部版次/读法的冲突键、分边文件编号与冲突原号。
  - v1 · WHATWG：读键 `file:///daily/a` 下 `A`（实物 `DOC-0001`）与
    `B、C`（实物 `DOC-0002`）证实为两个文件 → 冲突，冲突原号 `["A","B","C"]`，
    不先占任一文件。
  - v1 · RFC：无冲突（`A` 独立键 `file:/daily/a`；`B/C` 键 `file:///daily/a`
    同指 `DOC-0002`，只刊一个入口且可回查 C）。
  - v2（撤 A）· 两端：均无冲突，只交 `B、C` → `DOC-0002` 一份刊项。

## 读键范围与跨组共用

- `key_ranges_whatwg.csv` / `key_ranges_rfc.csv` — 每个版次每个读键的状态、
  文件编号、成员数、按原号组成的范围（`reg_id_range`）与全量原号。
- `cross_mode_shared.json` — 两份组之间由哪些真正原登记共用相连的对应边，
  以及每个原号在两端的分组构成是否变化（合并/拆开）。
- `migration_report.md` — 完整中文迁移报告与复查命令、SQL 示例。
- `snapshots/whatwg_v1.sqlite`、`snapshots/whatwg_v2.sqlite`、
  `snapshots/rfc_v1.sqlite`、`snapshots/rfc_v2.sqlite` — 逐版冻结的单版
  索引，旧版可按当时读法直接重开复查。

## 核心结论

- WHATWG 端把 `file:/daily/a`（A）与 `file:///daily/a`（B/C）读成同一键
  `file:///daily/a`：换端后相对 RFC 是**合并**，但因 A 与 B/C 实物编号不同
  而留冲突。
- RFC 端保持两键：A 独立交钥匙；B 与 C 字样相同且同实物，**合并为一个入口**
  并保留 C 的逐个回查。
- 撤销 A 的签认是只点名删除 `A` 的版次修订；v2 中 WHATWG 冲突消解，两端
  都只交付 B/C 那份；v1 旧版完整保留。

## 自行复查

```bash
.venv/bin/python migrate_registry.py verify --outdir deliverables
.venv/bin/python -m registry_migration query-key --outdir deliverables \
  --mode whatwg --key-text 'file:///daily/a' --version v1
.venv/bin/python -m registry_migration shared --outdir deliverables --version v1
```
