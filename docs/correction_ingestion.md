# 订正流入库解读与交接说明

适用模块：`singer/corrections.py`
测试：`tests/test_corrections.py`（15 个用例，含同一记录号的完整生命周期）

## 1. 要解决的问题

下游收到 Singer 订正流时，同一主键的报文有两种形态，且生产者的字段表会
随时间退役列。并库时曾出现一个错误做法：**把报文里没出现的键一律清成
空值**。这会把"本次没提到、应保持原值"的列误删。

本模块给出唯一的入库解读口径，并保证旧消费方仍按平时的
`RecordMessage` / `parse_message` 方式读取，不受影响。

## 2. 三条核心解读规则

1. **缺席 ≠ 清空。** 报文里没有出现的列，含义取决于报文范围：
   - `PARTIAL`（局部补报）：缺席列保持仓内原值，禁止写空。
   - `FULL_RECORD`（整条）：报文代表更正后的完整行，列必须齐全
     （显式 `null` 也算"出现"）。
2. **显式 `null` 是清空证据。** 只要某列出现在报文里且值为 `null`，
   就必须把仓内该列覆盖为 `None`，并记录一条 `explicit_null` 事件，
   事后可查。它与"键缺席"是两种完全不同的信号。
3. **列退役以字段表为准。** 字段表凭据表明某列退役后，当前仓列结构
   不再包含它；但原始报文归档与历史清空事件原样保留、仍可查询。

## 3. 同一记录号的三个示例

主键 `id = 1`，字段表 v1 含 `name`、`phone`：

| 次序 | 范围声明 | 报文 | 入库后行 | 说明 |
| --- | --- | --- | --- | --- |
| 初次 | `FULL_RECORD` | `{"id":1,"name":"Ada","phone":"010-1"}` | name=Ada, phone=010-1 | 名称、电话都在 |
| 第二次 | `PARTIAL` | `{"id":1,"name":"Ada Lovelace"}` | name=Ada Lovelace, phone=010-1 | 只报新名称，电话保持原值 |
| 第三次 | `FULL_RECORD` | `{"id":1,"name":"Ada Lovelace","phone":null}` | name=Ada Lovelace, phone=null | 电话显式 null，保留清空证据 |

随后字段表升级到 v2、`phone` 整列退役：

- 当前仓列结构只剩 `id`、`name`，当前行变为
  `{"id":1,"name":"Ada Lovelace"}`。
- `message_archive` 里三次原始报文仍在，`phone` 的历史值（`"010-1"`
  与那次 `null`）仍可查。
- `clearing_events` 里那次 `explicit_null / phone` 事件仍可查。
- 退役后再来 `PARTIAL` 也不会让 `phone` 复活。

## 4. 分类、矛盾与留验

- 分类只看**该记录自身的范围声明与字段表**，与它在批次中的位置
  （第几条）无关。
- 范围声明与字段表矛盾时，该条**留待核验（quarantine）**，不合并：
  - 声明 `FULL_RECORD` 却缺少当前字段表中的活列，或携带字段表
    不存在的列；
  - 声明 `PARTIAL` 却试图修改字段表已不拥有的列。
- 矛盾以 `CorrectionConflict` 抛出/回收，携带 `key`、`scope`、
  `conflicts`（冲突列名）与原始 `record`，便于核验后重放。
- **同批其他正常记录照常产出**，单条矛盾不阻塞整批。
  `interpret_batch` 返回 `(plans, quarantined)`；`CorrectionIngestor`
  把矛盾条放进 `quarantine` 列表且不动已存行。

## 5. 入库处理流程

1. 随流维护当前字段表（JSON Schema）与主键属性。
2. 对每条订正调 `CorrectionIngestor.handle(scope, record)`：
   - 先做字段表一致性校验，矛盾即留验；
   - `PARTIAL`：在已存行上做 `merge_partial`，缺席列保留、显式 null
     覆盖；
   - `FULL_RECORD`：以报文为准替换整行；
   - 原始报文入归档，显式 null 入清空事件。
3. 收到新字段表时调 `apply_schema(new_schema, previous_schema=...)`，
   退役列从当前行移除，归档与事件不动。
4. 查询侧：`current_row` 看当前结构，`message_archive` /
   `clearing_events` 看历史与留证。

无状态场景可直接用纯函数 `interpret_correction`（单条，产出 merge
计划）与 `interpret_batch`（整批，自动分离留验条）。

## 6. 旧消费方兼容性

- 本模块是**旁路新增**，没有改动 `messages.py` 的任何既有行为；
  `RECORD`/`SCHEMA`/`STATE` 的写入、解析、格式完全不变。
- 旧消费方继续用 `singer.parse_message` 读取、按 `RecordMessage.record`
  取值即可，无需改造。
- 新口径只在"并库入库"一侧生效；是否按范围合并、是否留验，由入库
  服务显式调用本模块决定。

## 7. 公开 API

- 常量：`singer.PARTIAL`、`singer.FULL_RECORD`
- 纯函数：`interpret_correction`、`interpret_batch`、`merge_partial`、
  `schema_fields`、`retired_fields`
- 有状态入库器：`CorrectionIngestor`（`handle`、`apply_schema`、
  `current_row`、`message_archive`、`clearing_events`、`quarantine`）
- 异常：`CorrectionError`、`CorrectionConflict`

## 8. 验证

```bash
.venv/bin/python -m pytest tests/test_corrections.py -v
.venv/bin/python -m pytest tests/ -q
```

全量 157 个测试通过（原有 142 个 + 新增 15 个）。
