# `note_swap` — 巡检表同名 `note` 两列交换与归档

巡检表表头有两个同名 `note` 列，按出现顺序分别来自**设备**（第 1 个 `note`，
角色 `device`）和**人工**（第 2 个 `note`，角色 `manual`）。维修端需要把两个
发生位置互换：成品 CSV 中第一个 `note` 槽位放源行第二列（人工）的值，第二个
`note` 槽位放源行第一列（设备）的值。表头文字始终是普通的 `note`，身份由
出现次序与字节跨度固定。

本包基于仓库内的 `unicodecsv`，并自带一个字节级、可按块流式读取的 CSV 扫描器
作为严格读口；`unicodecsv`（标准库 `csv`，`skipinitialspace=True`）作为第二个
读口交叉核对。

## 三种源行状态（严格按原始字节区分）

对每个 `note` 槽位，扫描器同时保留词法 token 的绝对字节跨度、是否带引号和
解析值：

| 状态 | 原始形态 | 判定 | 交换后 |
| --- | --- | --- | --- |
| 明确清空 `explicit_cleared` | token 原始字节恰为 `""`（带引号空字段） | `raw == b'""'` | 原样移动 `""`，读回形态 `quoted_empty_clear` |
| 有原栏但没抄 `blank_untranscribed` | 两个分隔位之间零字符（无引号空字段） | `start == end` 且非 `""` | 输出空字段，形态 `bare_empty` |
| 物理缺栏 `physical_missing` | 源行字段数根本达不到该位置 | `pos >= len(tokens)` | 写入客户选定的旧标记（默认合成，无引号），形态 `marker` |
| 旧标记 `legacy_marker` | 未加引号且原值恰为选定标记 | 严格口解析相等 | token 原样随交换移动 |
| 同字样加引号 `literal_quoted` | `"?"` / `" ?"` 等 | 带引号，即使解析值等于标记也按文字 | 保留引号移动，形态 `quoted_text` |
| 锁定原件 `locked_literal` | 命中锁策略 | 锁优先 | 原始词法字节逐字保留，形态 `locked_verbatim` |
| 普通内容 `content` | 其他 | — | 原始 token 逐字移动 |

带真实换行的文字位于引号字段内（可能跨记录、跨读块、跨 `""` 转义），状态机在
引号态内把 CR/LF 当作内容，不会误判为物理缺栏。

## 两个旧标记与客户选择

两个旧标记固定为 `?` 与 ` ?`（带一个获批前导空格）。同一批只能选一个：

- CLI：`--marker '?'` 或 `--marker ' ?'`（argparse choices 强制二选一）；
- API：`process_batch(..., marker=...)` / `swap_file(..., marker=...)`，
  `None` 会产生 `marker_not_selected` 阻断，整份待核。

标记只在**未加引号**字段上、以各读口**自己解析后的值**识别：

- 严格口（字节扫描器，`skipinitialspace=False`）保留分隔符后的空格，
  ` ?` 解析为 ` ?`；
- 另一读口（`unicodecsv`/`csv`，`skipinitialspace=True`）把 ` ?` 解析为 `?`
  （只跳 ASCII 空格，不跳 Tab）。

引擎逐格对齐两个读口，并验证宽松口的差异是否恰好等于
`lstrip(' ')` 归一化（`port_checks.space_normalization_confirmed`）。

### 阻断（整份待核，点名原格）

出现下列任一情况，批次状态为 `review`，不发布 `swapped.csv`，并在
`blockers.jsonl` / `review.json` 中点名原始单元格（数据行号、角色、列号、
绝对字节偏移、原始 hex/repr、两个读口的解析值与原因码）：

- `marker_not_selected`：客户未选唯一标记；
- `header_note_count_invalid`：表头 `note` 数量不是 2（点名表头格）；
- `marker_ambiguity`：某未加引号格被一个读口判为标记、但原始实际值不等于
  选定标记，且未被锁定/加引号豁免。典型：选 `?` 时遇到未批准的裸 ` ?`
  ——宽松口会把它看成 `?`，严格口看到真实的 ` ?`，此时拒绝把普通值当缺栏发出；
- `port_field_count_mismatch` / `port_record_count_mismatch`：两读口记录或
  字段数不一致。

锁定策略（JSON）可把合法且恰好与标记同形的原件固定为“只允许一种写法”：

```json
{
  "locks": [
    {"row": 8, "role": "manual", "reason": "approved leading space"},
    {"row": 2, "role": "device", "offset": 31},
    {"value": " ?", "note_occurrence": 1}
  ]
}
```

坐标支持 1 基数据行 `row`、`role`（`device`/`manual`/`设备`/`人工`/`0`/`1`）、
`note_occurrence`、源文件绝对字节 `offset`、精确原值 `value`，多条件为与。
CLI 可用 `--locks locks.json` 或重复 `--lock 8:manual` / `--lock 2:device:31`。
源文件旁的 `inspection.csv.locks.json` 会被自动发现。被锁格即使等于所选标记
也按文字逐字保留；读回报告用 `locked_verbatim_total` 与 `quoted_text_total`
区分“真正需要/获准引用的文字”和“只有一种写法获准的原件”。

## 归档布局（`process`）

```
<archive>/
  source.csv        # 源卷逐字节副本（含 UTF-8/Latin-1 原始字节、跨行记录）
  source.sha256     # 副本哈希
  records.jsonl     # 每条原记录：序号、绝对起止、终止符、字段跨度、两个 note 的
                    #   三态判定、两读口标记结论、锁、输出列与输出字节跨度
  defects.jsonl     # 原字节缺陷（非法声明编码字节、异常引号等），带 D000001 id、
                    #   源偏移以及随交换映射到成品的输出偏移
  blockers.jsonl    # 待核时的点名阻断格
  swapped.csv       # 维修端成品（仅 ready 时经临时文件 + os.replace 原子发布）
  readback.json     # 重新从磁盘打开 source.csv 与 swapped.csv 的核对结果
  review.json       # 待核报告（仅 review）
  manifest.json     # 批次清单：编码、标记、锁、表头身份、计数、端口核对、工件哈希
```

`manifest.json` 最后原子写入。成品是普通 CSV：默认方言、逗号分隔、`"` 引用、
保留源行终止符与引号形态，标准库 `csv` 与 `unicodecsv` 均可直接读出；
UTF-8 与 Latin-1 卷的非 ASCII 字节因 token 级搬运而原样保留。

## 原子性与失败语义

- 成品先写同目录 `.swapped.tmp-*`，读回通过后 `os.replace` 发布；失败或待核时
  删除临时文件，目标路径不会出现半份新成品。
- `swap` 子命令/`swap_file()` 直接写目标 CSV 时同样临时文件 + 原子替换；若闸门
  拒绝，已存在的旧完整文件保持原样可读，并抛出 `BatchUnderReview`（含点名报告）。
- 待核归档仍保留 `source.csv`、`records.jsonl`、`defects.jsonl` 与
  `review.json`，但绝不留下 `swapped.csv`。

## 流式与资源

- 扫描器按 `--block-size`（默认 65536，可为 1）分块，引号/转义/CRLF 状态跨块
  携带；结果与块大小无关（`block-check` 与测试覆盖 1..65536）。
- 两个读口可在锁步中独立读取，也可用 `--parallel` 经有界队列（默认 16 条）在
  双线程并行；串行与并行成品逐字节一致。
- 全程只驻留当前记录；JSONL 逐条落盘。262 MiB / 82.3 万行实测峰值 RSS
  ≈ 27.5 MiB（`/usr/bin/time -l` maximum resident set size），远低于 128 MiB。

## 回查与缺陷定位

```bash
python -m note_swap verify  <archive>                 # 重开两份文件重新核对
python -m note_swap locate <archive> --row 7 --role manual
python -m note_swap locate <archive> --defect D000001
python -m note_swap block-check in.csv --sizes 1,3,7,64,4096,65536
```

`locate` 每次都重新 `open()` 源归档与成品并 `seek` 到记录的绝对跨度，打印精确
字节 hex/repr 与上下文窗口；随 note token 移动的缺陷会给出成品中的对应偏移，
并校验两处字节相同。

## API 速览

```python
from note_swap import process_batch, swap_file, readback_product, locate_defect, LockSet

report = process_batch(
    "inspection.csv", "archive/run1",
    encoding="utf-8",          # 历史 Latin-1 卷用 "latin-1"
    marker="?",                # 或 " ?"；None => 整份待核
    block_size=65536,
    locks=LockSet.from_file("locks.json"),
    parallel_ports=False,
)
assert report.status == "ready"
```

测试：` .venv/bin/python -m pytest tests/ -q`（38 项）；大文件内存用例默认跳过，
`RUN_SLOW=1 NS_MEMORY_MB=160 .venv/bin/python -m pytest tests/test_memory_stream.py -s`。
