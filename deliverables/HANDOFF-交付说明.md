# 交付说明 · GSB1109-PERSONAL-60063（Rawutil 仪器目录更正入口）

本包交付工单要求的“一条新入口” `catalog_correct.py`，以及用题面短卷完成的
**精确改位清单、每项对齐实际采用的参考、把原字节与新打包字段串起来的可重开计划**。
所有偏移均由工作区自带的 `rawutil.py` 原生 `pack` / `unpack` / `unpack_from(getptr=)`
逐项核对，测试全绿（见文末验证记录）。

## 1. 交付文件

- 新入口：`catalog_correct.py`（纯标准库 + 同目录 `rawutil.py`，Python 3.12/3.14 均可）
- 核对测试：`test_catalog_correct.py`（11 个用例，含 200 万出现等步段合记）
- 题面短卷夹具（可重复生成）：`case_60063/`
  - `manifest.json`、`corrections.json`、`verified-fields.json`
  - `volumes/short-orig.bin`（11 字节原卷）、`index/old-index.jsonl`（冻结旧签单）
  - `out/<scenario>/`：三场景的 `repositioning.*`、`alignment-refs.*`、
    `repack-plan.json/.md`、`new-index.jsonl`、`verification.json/.md`、
    新卷 `*-corrected.bin`、`apply-journal.jsonl`、全量身份布局 `layout-old/new.json`
  - `long-demo/`：20 万帧等步长卷的 frame-runs 演示与合记索引
- 规整后的交件包：`deliverables/`
  - `deliverables/short-combined/`：主工单（两条一并更正）的四份报告 + JSON + 新旧卷 + selftest
  - `deliverables/short-branches/`：两个单分支的改位清单
  - `deliverables/long-run-200k/`：长卷合记证据

## 2. 题面短卷的精确改位清单（主工单：两条一并更正）

格式（Rawutil 普通小端字节序）：`<B (n n 4a B) | n 4a B`。
夹具把题面未点名的尾部不变 `n` 正文具体取为 `z`（不影响任何位移结论），
填充字节按原配置 `0x00`。原卷 11 字节：

```
偏移: 00 01 02 03 04 05 06 07 08 09 10
字节: 01 61 00 00 00 a5 7a 00 00 00 5a
      └外B └n1=a\0 └n2=\0 └4a垫1 └签B=A5 └尾n=z\0 └4a垫2 └第二签B=5A
```

主工单更正：`IDX-G1-N1` 的 `a → ab`（W1），`IDX-G1-N2` 的空串 `→ b`（W2），
**从同一个原卷一并更正**。原生 Rawutil 新卷 15 字节：

```
01 61 62 00 62 00 00 00 00 a5 7a 00 00 00 5a
```

| 索引项 | 身份 | 旧实位 | 旧跨度 | 更正后实位 | 新跨度 | 位移 | 状态 |
| --- | --- | ---: | --- | ---: | --- | ---: | --- |
| `IDX-G1-N1` | 组内首串 `g1.name1`（a→ab） | 1 | [1,3)（`a\0`） | 1 | [1,4)（`ab\0`） | 0 | 更正，首址不变、长度变 |
| `IDX-G1-N2` | 组内次串 `g1.name2`（空→b） | 3 | [3,4)（仅 NUL） | 4 | [4,6)（`b\0`） | +1 | 更正且首址随前串增长顺延 |
| `IDX-G1-TAG` | 组末已签标记 `g1.tag1`（B=0xA5） | **5** | [5,6) | **9** | [9,10) | **+4** | 受更正影响改登记 |
| `IDX-TAIL-N` | `|` 后不变串 `tail.name`（z） | 6 | [6,8) | 10 | [10,12) | +4 | 正文未改，随 `|` 基平移 |
| `IDX-TAIL-TAG` | 第二标记 `tail.tag2`（B=0x5A） | **10** | [10,11) | **14** | [14,15) | **+4** | 本地格式/正文全未改，仍顺延 4 |

两个单分支对照（均由原生 pack 验证，报告在 `deliverables/short-branches/`）：

- 只把 `a → ab`：新卷 `01 61 62 00 00 a5 7a 00 00 00 5a`（11B）。
  组内 `4a` 到达时基内游标为 4（已齐模 4），原 @4 的 1 个填充被吸收——该字节
  变成空串 `n2` 的结尾 NUL；**第一标记仍在 5，第二标记仍在 10**。
- 只把空串 `→ b`：新卷 `01 61 00 62 00 a5 7a 00 00 00 5a`（11B）。
  同理填充被吸收，**第一标记仍在 5，第二标记仍在 10**。
- 两更正合并：两条新串共 5 字节内容（`ab`+`b` 加各自 NUL 的打包长度为 3+2=5），
  组内对齐从 rel 3 走到 rel 5、重算填充 3 字节，组标记落到 `1+8=9`；
  组尾由偏移 6 变为 10（+4），外层 `|` 的参考基随之平移 4，尾部相对布局不变，
  第二标记 `10+4=14`。与题面给定数字逐字一致。

## 3. 各项真正采用的对齐参考

引擎不自行解释对齐，而是镜像 Rawutil 的 `_unpack_file/_pack_file` 推进规则
（`rawutil.py:764-768` 与 `rawutil.py:834-838`），对每处 `a` 记录参考基、
基内游标、填充数与原填充字节：

| 对齐节点 | 指令 | 采用的参考 | 旧（combined 前） | 新（combined 后） |
| --- | --- | --- | --- | --- |
| `root/T1[0]/T1/a`（组内） | `4a` | 子结构起点（组在绝对偏移 1 起；组内递归 scope 以组首为 `alignref`） | base=`scope-start@1`，游标 rel 3 → 垫 **1** 字节 `00`（@4） | base=`scope-start@1`，游标 rel 5 → 垫 **3** 字节 `00`（@6-8） |
| `root/T4/a`（外层 `|` 之后） | `4a` | 最近的 `|` 所在绝对游标 | base=`bar@6`（组末标记 @5 占 1 字节后游标 6），`z\0` 后 rel 2 → 垫 **2** 字节 `00`（@8-9） | base=`bar@10`（组新末端游标），同样 `z\0` 后 rel 2 → 垫 **2** 字节（@12-13） |

要点：

- 对齐模数只作用于“距参考基的相对长度”。单分支时串长 +1 恰好把基内游标推到
  模 4 边界，填充数 1→0，标记实位不变（5）——这正是不能用“插入字节整体平移”
  的原因。
- 合并更正后组内净增 4（串 +2 字节内容、填充 +2），组末端平移 4；外层 `|`
  把新基锚到 10，尾部 `4a` 的基内判定完全不变，故尾部所有字节整段顺延 +4。
- 填充字节是对齐产物，引擎只记录/照原配置重生，绝不把填充解释为字段测量；
  `manifest.padding_byte` 留 `null` 时从原卷各填充段推断原配置
  （已用 `0xCD` 非零填充夹具测试通过，见 `test_catalog_correct.py`）。

## 4. 可重开计划：原字节 ↔ 新打包字段的字节链

`case_60063/out/combined/repack-plan.json` 是机器可读、可重开的分段计划；
`repack-plan.md` 是人读版。combined 场景把新旧两份原生布局的叶子配对并合并
连续未变段，得到 3 个段，按新卷目标顺序无缝覆盖 15 字节：

| seq | 类型 | 原范围（旧卷） | 新范围（新卷） | 字节内容 | 校验 |
| ---: | --- | --- | --- | --- | --- |
| 0 | `copy` | `[0,1)` 外层 B=`01` | `[0,1)` | 原字节直接借用 | sha256 `4bf5122f…` |
| 1 | `repack` | 审计 `[1,5)`（旧两串+旧垫） | `[1,9)` | 原生重打包岛 hex `616200 6200 000000`（`ab\0`+`b\0`+3 垫） | sha256 `fa6d39ad…` |
| 2 | `copy` | `[5,11)`（旧标记1+尾串+尾垫+标记2，6 字节） | `[9,15)` | 整段借用原范围，平移 +4 | sha256 `1f14644c…` |

计划每个段带 `seq`、`kind`、`source_range`/`bytes_hex`、`dest_range`、
长度与 sha256；`apply` 按段写盘并逐段追加 `apply-journal.jsonl` 检查点
（每段完成后落盘其目标跨度与载荷哈希）。中断后：

```bash
python3 catalog_correct.py apply --manifest case_60063/manifest.json \
    --scenario combined --resume
```

会读 journal、截断到最后完成段末端并续跑；单测
`test_resume_after_partial_segment` 模拟“只完成 seq0 后中断”，续跑结果与
原生新卷逐字节一致。计划链重建字节 == `rawutil.Struct.pack(*unpack(原卷值树),
padding_byte=原配置)` 的新卷（`verification.json` 第 1、3 项）。

出件/拆卷侧的 `retrieval_map` 把每条新索引项映射到新卷
`{volume, offset, length, node_id, label}`，读者按新实位取字段头；旧卷与旧索引
保持不动，出件前签单查询仍是旧实位（见下）。

## 5. 旧签单位置查询保持旧偏移

旧索引 `case_60063/index/old-index.jsonl` 冻结不改（新索引另写
`out/combined/new-index.jsonl`，每条带 `supersedes_old_offset`）。

```bash
python3 catalog_correct.py query-old --manifest case_60063/manifest.json --id IDX-G1-TAG
# → "old_actual_offset": 5
python3 catalog_correct.py query-old --manifest case_60063/manifest.json --id IDX-TAIL-TAG
# → "old_actual_offset": 10
```

核对报告确认五条旧记录的查询偏移分别仍是 1 / 3 / 5 / 6 / 10。

## 6. 长卷数百万出现：等步段合记，不逐出现写索引

`frame-runs` 模式处理“一个重复帧格式 + 库外索引成等步段”的长卷：
工单只动少数帧时，仅窄窗口 trace 被改帧及其邻帧，用帧内原生 pack 算新帧长
与帧内对齐重排，再把出现序号轴切成
`未改前缀 step-run / 被改帧 item 单点 / 未改后缀 step-run`，
位移按区间算术传播，新索引每条 `step-run` 记录为
`{type:"step-run", base, step, count, occurrence_range}`，
查询时按 `base + j*step` 窄窗口展开。

证据一（CLI 实跑，`deliverables/long-run-200k/`）：200,000 帧
`<n 4a B>`（每帧 5 字节，共 1 MB），只改第 1000 帧 `f→abcd`
（帧长 5→9，净 +4）。逻辑索引项 400,000 条（NAME+TAG × 20 万），
合记后仅 **6 条**记录；规划耗时 0.007 秒（不含造卷）。TAG 段：
前缀 `base=4,step=5,count=1000`；被改帧单点 `@5008`（帧内标记因对齐
从本地 4 重排到 8，旧 @5004，Δ+4）；后缀 `base=5013,step=5,count=198999`，
末帧标记 `@1000003` 经原生标记字节与 `unpack_from("<n 4a B>")` 复核通过。

证据二（单测 `test_two_million_run_coalesces_to_six_records`）：
2,000,000 帧（10 MB 等步字节，秒级构造）、4,000,000 逻辑索引项，
合记仍为 **6 条**；段链重建新卷长 +4，被改帧标记 `@5000008`、
末帧标记 `@1000003` 均核对正确，被改帧原生 unpack 为 `[b"abcd", 0x7E]`、
帧长 9。

## 7. 对真实案件目录运行

本运行的沙箱配置（worker `sandbox.sb`）显式拒绝读取
`.../GSB1109-PERSONAL-60063/` 下除 `workspace/` 外的一切路径
（含 `prompt.txt`、`attempt-1/` 与真实原件/索引/工单），因此真实批次文件
不在本会话可读范围内；`catalog_correct.py` 按工单描述的格式契约实现并以
题面指定的短卷作为验收样例完成全部数值认证。在有原件的环境中，用一个
manifest 即可接真实材料：

```json
{
  "case_id": "GSB1109-PERSONAL-60063",
  "mode": "whole",
  "format": "<真实 Rawutil 格式串，可含固定次数分组与嵌套、a、|>",
  "padding_byte": null,
  "volumes": [{"id": "v1", "path": "<真实原件绝对/相对路径>"}],
  "index": {"path": "<库外索引.jsonl 或 .json>"},
  "corrections": [{"id": "W1", "target": "<索引记录 id 或布局 node nid>", "value": "<新串/定宽值>"}],
  "scenarios": {"combined": ["W1"]},
  "verified_fields": {"<node nid 或索引 id>": {"value": "<已核原值>", "length": 真实长度}}
}
```

```bash
python3 catalog_correct.py plan   --manifest <case>/manifest.json --apply
python3 catalog_correct.py verify --manifest <case>/manifest.json
python3 catalog_correct.py query-old --manifest <case>/manifest.json --id <索引id>
python3 -m unittest test_catalog_correct -v
```

索引记录最小字段为 `id` 与旧绝对 `offset`（另有 `label/role/identity/volume`
可选）；加载器支持 JSONL、JSON 数组、`{"entries":[...]}`。若真实库外索引是
CSV/自定义二进制，只需在 `Case.load` 的索引加载处加一个适配器产出同样的
记录列表，下游改位/计划/合记逻辑不变。长卷索引若本身是等步段，改用
`mode:"frame-runs"` + `frame_runs`（schema 见 `test_catalog_correct.py`
的 `MillionRunCoalescingTests` 与 `cmd_long_demo`）。

## 8. 验证记录

- `python3 catalog_correct.py selftest`：**40 项核对全部通过**
  （三分支长度/标记位、原生 unpack 字段、每个索引项 `unpack_from(getptr)`
  跨度、落盘核对、旧查询、两处对齐参考数值）；报告存
  `case_60063/out/selftest-report.json`。
- `python3 -m unittest test_catalog_correct`：**11/11 通过**
  （系统 Python 3.14 与 `.venv` Python 3.12 均跑过）。
- 上游库自测 `python3 test.py`：Rawutil 原生 **58/58 通过**（未改动 `rawutil.py`）。
- 关键不变量：计划链重建字节 == 原生新包；新索引偏移逐项与原生
  `unpack_from` 一致；旧索引文件从未被写操作修改。
