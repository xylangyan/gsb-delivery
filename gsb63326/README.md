# GSB1109-PERSONAL-63326 · 流式对账

本目录给出题面场景的可执行实现与逐项证据。核心实现是仓库根下的
`batch_reconcile/`，不依赖示例常量。

## 结论

| 场景 | 结果 |
|---|---|
| 样件一：明细 4+6，控制 10 | `confirmed`，回执 `RC-000001` |
| 样件二：同显示批号 `PO-SHARED`，不同批键 | 独立 `confirmed`，回执 `RC-000002` |
| 第三批：内容不同、显示批号相同，控制行属于样件二 | 控制被拒，`awaiting_control`，明细仍可查，无回执 |
| 明细 4+6，控制 9 | `discrepancy`，delta `-1`，未通过，无回执，暂存明细仍可查 |
| 控制结果在当前连接断开 | `control_interrupted`，暂存明细完整保留 |
| 同批重开后再读 | `confirmed`，回执只出一次 |
| 已确认批再次送达 | `duplicate_skipped`，不重发回执 |
| 2000 行明细边生产边读 | 首行到达即可查暂存；最终与库中记录逐项核对 |

独立验收 15/15 通过：`out/verification.json`。

## 题面要求与实现对照

- **流读存储过程，前个结果集明细、后个控制数**：`procedure.call_reconcile()` 使用
  `SSCursor`，`fetchone()` 逐行落暂存，`nextset()` 只推进到控制结果集。
- **首表已读可以查暂存**：`ReconciliationStore.query_staging()`、`get_staging_row()`
  支持按行号分页；`on_row` 回调在生产者尚未结束时就收到累计摘要。
- **只有同批控制结果真正齐全且与明细符合，才能出正式回执**：控制行按真实 `batch_key`
  归属；控制结果集必须读到结束（中途断连走 `control_interrupted`）；明细与控制都完整
  后才 `finalize()` 写入 `final_details` 和唯一回执。
- **校验表不能串用**：`display_batch_no` 仅用于展示；所有暂存、控制校验、最终记录、
  回执都以 `batch_key` 为主键。接收到的控制行如果属于另一批，只记为 `accepted=0` 的
  观察记录，永不推进当前批。
- **读首表先报结案**：旧行为被测试
  `test_cursor_with_partial_detail_does_not_confirm_early` 与
  `test_interrupted_control_iterator_never_confirms` 覆盖；首表未完整或控制未完整时
  状态停在 `staging` / `awaiting_control`。
- **中断重开不重发已确认批**：`resume()` 对已确认批返回 `duplicate_skipped`，回执号不变。
  行级重放幂等；冲突行（同号不同额）抛 `DetailConflict`。
- **另一批控制数不能使断批误报完成**：`test_control_from_other_batch_cannot_complete_interrupted_batch`
  与 `test_same_display_number_different_batch_does_not_cross` 覆盖。
- **控制数 9 报偏差且未通过**：`finalize()` 比较明细合计与控制数，写 `discrepancy`、
  `delta` 与 `message`，不写回执、不写最终记录；暂存明细保持可查。
- **很多行不全卷驻留内存**：逐行 `INSERT`，不回存列表；`staging_summary` 使用批次累计列。
  测试 `test_many_rows_do_not_require_materializing_all_in_memory` 覆盖 5000 行。
- **实际完成的结果集与库中最终记录能核对**：`verify()` 对照暂存摘要、最终表、回执和
  完成清单（行数、合计、行哈希），并检查未接受的跨批控制。

## PyMySQL 修复

`pymysql/cursors.py` 的 `Cursor._nextset()` 在推进前先收尾未读完的无缓冲结果集。
没有这一步，`SSCursor` 只读首表一部分就 `nextset()` 会丢行或与后续结果集错位，
`callproc()` 读完明细后无法可靠取得控制结果集。单元测试
`pymysql/tests/test_nextset_streaming.py` 用脚本化数据包验证“读首行 → nextset →
读控制行”。

## 复现

```bash
.venv/bin/python gsb63326/demo.py      # 生成 out/ 下的回执证据
.venv/bin/python gsb63326/verify.py    # 独立验收 15 项
.venv/bin/python -m pytest -q batch_reconcile/tests \
  pymysql/tests/test_nextset_streaming.py -o addopts=''
```

真实 MySQL 环境可用 `gsb63326/sql/procedure.sql` 建过程，再执行：

```bash
.venv/bin/python gsb63326/demo.py \
  --dsn 'host=127.0.0.1;user=root;database=test1'
```

## 契约

- 明细元组：`(line_no, row_key, amount)`；也接受 `(line_no, amount)` 或同名字段映射。
- 控制元组：`(batch_key, display_batch_no, control_total, detail_count, complete)`；
  短形式与同名字段映射均可。
- 回执：`RC-000001` 起顺序编号，每批唯一；`batch_key` 为主键。
- 状态：`staging`、`awaiting_details`、`awaiting_control`、`control_interrupted`、
  `discrepancy`、`confirmed`、`duplicate_skipped`。
