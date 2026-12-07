# 离线文件登记迁移报告（GSB1109-PERSONAL-60176）

- 生成时间（UTC）：`2026-12-07T17:12:53Z`　工具：`registry_migration` v1.0.0　yarl：`1.25.2.dev0`
- 档案来源：`data/small_sheet.jsonl`；SHA-256：`1be570f936b73dcb7e9945623102a4fd405999933a257d2249ea81707474012e`；登记行数：3；登记段数：1
- 读法：旧端用 yarl 默认 WHATWG 读法 `URL(字样)`；新端用 RFC 读法 `URL(字样, mode='rfc')`。键按各自 URL 对象的实际相等分组，持久化签名复刻 `URL.__eq__` 的比较分量。
- 边界：只对提供的本地字样做 URL 解析与相等核对；不使用 `urljoin`、不做路径上盘探查、不打开 `file:` 指向的文件、不访问网络。
- 同一性依据：每行自带的、已经实物核过的实际文件编号；文件名或查询片印刷结果相同不视为同一文件编号。

## 版次 v1 · 原始登记档案

当前有效登记数：3；父版次：`—`。

**旧读取端 · yarl WHATWG（`URL(text)`）**

| 读键（该端回读印刷形） | 状态 | 确认文件编号 | 成员原号范围 | 成员明细（原号 → 字样 / 文件编号） |
| --- | --- | --- | --- | --- |
| `file:///daily/a` | 冲突挂起 | `—（多方不同）` | A、B、C（3 项） | `A` → `file:/daily/a` / `DOC-0001`<br>`B` → `file:///daily/a` / `DOC-0002`<br>`C` → `file:///daily/a` / `DOC-0002` |

冲突明细（旧读取端 · yarl WHATWG（`URL(text)`））：

- 读键 `file:///daily/a`：同一键下出现不同实物文件编号 `DOC-0001`、`DOC-0002`。
  - 文件 `DOC-0001` 的签认原号：A（`A`）
  - 文件 `DOC-0002` 的签认原号：B、C（`B`, `C`）
  - **冲突原号（整键）**：A、B、C（`A`, `B`, `C`）；按规则不先占任一文件，待实物/档案裁断，另一端可独立交付已确定的键。

**新读取端 · yarl RFC 3986（`URL(text, mode='rfc')`）**

| 读键（该端回读印刷形） | 状态 | 确认文件编号 | 成员原号范围 | 成员明细（原号 → 字样 / 文件编号） |
| --- | --- | --- | --- | --- |
| `file:///daily/a` | 刊一项 | `DOC-0002` | B、C（2 项） | `B` → `file:///daily/a` / `DOC-0002`<br>`C` → `file:///daily/a` / `DOC-0002` |
| `file:/daily/a` | 刊一项 | `DOC-0001` | A（1 项） | `A` → `file:/daily/a` / `DOC-0001` |

**两份组之间共用的真正原登记（跨端对应）**

| WHATWG 读键 | RFC 读键 | 共用原登记 |
| --- | --- | --- |
| `file:///daily/a` | `file:///daily/a` | B、C（`B`, `C`） |
| `file:///daily/a` | `file:/daily/a` | A（`A`） |

分组构成随换端改变的原登记：3 个；两端同组的原登记：0 个。
- `A`：WHATWG 键 `file:///daily/a` 成员 A、B、C；RFC 键 `file:/daily/a` 成员 A —— 合并/拆开变化。
- `B`：WHATWG 键 `file:///daily/a` 成员 A、B、C；RFC 键 `file:///daily/a` 成员 B、C —— 合并/拆开变化。
- `C`：WHATWG 键 `file:///daily/a` 成员 A、B、C；RFC 键 `file:///daily/a` 成员 B、C —— 合并/拆开变化。

## 版次 v2 · 撤掉 A 的签认

> 修订说明：版次修订只点名删除原登记 A 的签认；B、C 及其余登记一律不动。撤单后 WHATWG 冲突键仅剩 B/C 同指 DOC-0002，只交 B/C 一份刊项。

当前有效登记数：2；父版次：`v1`。

**旧读取端 · yarl WHATWG（`URL(text)`）**

| 读键（该端回读印刷形） | 状态 | 确认文件编号 | 成员原号范围 | 成员明细（原号 → 字样 / 文件编号） |
| --- | --- | --- | --- | --- |
| `file:///daily/a` | 刊一项 | `DOC-0002` | B、C（2 项） | `B` → `file:///daily/a` / `DOC-0002`<br>`C` → `file:///daily/a` / `DOC-0002` |

**新读取端 · yarl RFC 3986（`URL(text, mode='rfc')`）**

| 读键（该端回读印刷形） | 状态 | 确认文件编号 | 成员原号范围 | 成员明细（原号 → 字样 / 文件编号） |
| --- | --- | --- | --- | --- |
| `file:///daily/a` | 刊一项 | `DOC-0002` | B、C（2 项） | `B` → `file:///daily/a` / `DOC-0002`<br>`C` → `file:///daily/a` / `DOC-0002` |

**两份组之间共用的真正原登记（跨端对应）**

| WHATWG 读键 | RFC 读键 | 共用原登记 |
| --- | --- | --- |
| `file:///daily/a` | `file:///daily/a` | B、C（`B`, `C`） |

分组构成随换端改变的原登记：0 个；两端同组的原登记：2 个。
- `B`：WHATWG 键 `file:///daily/a` 成员 B、C；RFC 键 `file:///daily/a` 成员 B、C —— 两端同组。
- `C`：WHATWG 键 `file:///daily/a` 成员 B、C；RFC 键 `file:///daily/a` 成员 B、C —— 两端同组。

## 小单结论（A / B / C）

小单字样：A=`file:/daily/a`，B=`file:///daily/a`，C 沿用 B 的字样 `file:///daily/a`；实物编号 A→`DOC-0001`、B→`DOC-0002`、C→`DOC-0002`（A、B 确认为两个文件，B、C 确认为同一文件）。

- **WHATWG 旧端**：`file:/daily/a` 与 `file:///daily/a` 经 WHATWG 读法都回读为 `file:///daily/a`，URL 对象相等、同属一读键；键下 A 证实 `DOC-0001`、B/C 证实 `DOC-0002`，构成冲突，只刊冲突、不先占。冲突原号为 `A、B、C`（持异见签认：A 对 B/C）。
- **RFC 新端**：两种字样保持为不同键——A 独立成键 `file:/daily/a`（刊一项，原号 A）；B/C 同在 `file:///daily/a` 键且同指 `DOC-0002`，只刊一个入口，成员 B、C 均可逐个回查（C 不另立入口）。
- **撤掉 A 的签认（版次 v2）**：修订只点名删除 A；WHATWG 冲突键失去异见方，仅剩 B/C 且同指 `DOC-0002`，于是 WHATWG 也只交 B/C 这一份刊项；RFC 的 A 键随删除消失，B/C 入口保持不变。v1 旧版仍完整保存在两份索引的 `versions`/`registrations`/`entries`/`conflicts` 表与 `snapshots/` 冻结库中，可按当时读法重新打开复查。

## 交付物与复查方式

- 两份原生可重开索引：`deliverables/whatwg_index.sqlite`（WHATWG）、`deliverables/rfc_index.sqlite`（RFC），SQLite 格式，可用 `sqlite3` 或任意 SQLite 驱动打开。
- 冲突原号：`deliverables/conflict_originals.json`；跨组共用原登记：`deliverables/cross_mode_shared.json`。
- 按原号组成的读键范围：`deliverables/key_ranges_whatwg.csv`、`deliverables/key_ranges_rfc.csv`。
- 逐版冻结快照：`deliverables/snapshots/{whatwg,rfc}_v1.sqlite` 与 `..._v2.sqlite`。

```bash
# 全量重建：小单档案 + 撤 A 修订一次成型（本报告对应 deliverables）
.venv/bin/python -m registry_migration build \
  --archive data/small_sheet.jsonl \
  --revision data/revision_withdraw_a.json \
  --outdir deliverables

# 增量撤单流程：先不带修订建 v1 索引，再把单笔撤单追加为 v2；
# 段缓存使与 A 所在段无关的登记段直接复用，不重跑。
.venv/bin/python -m registry_migration build \
  --archive data/small_sheet.jsonl --outdir deliverables_v1
.venv/bin/python -m registry_migration apply-revision \
  --outdir deliverables_v1 --revision data/revision_withdraw_a.json

# 重开两份索引并按 yarl URL 相等复核全部键与成员
.venv/bin/python -m registry_migration verify --outdir deliverables

# 查询某键 / 跨端共用 / 重新生成报告
.venv/bin/python -m registry_migration query-key --outdir deliverables --mode whatwg --key-text file:///daily/a --version v1
.venv/bin/python -m registry_migration shared --outdir deliverables --version v1
.venv/bin/python -m registry_migration report --outdir deliverables
```

SQL 复查示例：

```sql
-- WHATWG v1 每个读键的状态与成员原号
SELECT k.key_text, e.status, e.file_no, e.member_reg_ids_json
FROM entries e JOIN keys k USING(key_signature)
WHERE e.version_id = 'v1' ORDER BY k.key_text;

-- 冲突原号
SELECT version_id, key_text, conflict_reg_ids_json, sides_json
FROM conflicts ORDER BY version_id, conflict_id;
```
