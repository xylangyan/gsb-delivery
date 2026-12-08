# 采样入口→叶连续片段查询（sample_query）

`gprof2dot` 把所有样本合并成一张调用图。复盘“哪一次入口真正走到了哪一个采样叶”时，合并图上的一条通路可能是：

- **跨线程拼接**：样本 A（线程 T1、时段 W1）有 `Entry → Mid`，样本 B（线程 T2、时段 W2）有 `Mid → Leaf`；合并图上出现 `Entry → Mid → Leaf`，但没有任何一条原始栈包含完整连续片段。
- **递归重复**：同一符号在一条递归栈里出现多次（如 `recur::loop;recur::loop;recur::loop;leaf`），图上只有一个节点和环，无法说明是哪一次经过、从哪一帧截到叶。
- **重复计数**：两个筛选条件命中同一条样本时，若分别统计再相加会把同一次真实采样算两遍；导出图也必须保持原采样权重口径。

`sample_query.py` 以**每一条原始样本**为唯一事实单位，在一次解析建立的紧凑索引上，同时按**采样时段、线程、具体入口帧**过滤，只提取同一栈内从入口出现位置到采样叶的**连续后缀片段**，并导出可被**未修改的原 `gprof2dot.py`** 直接接受的真实样本（stackcollapse）与派生 dot 图。

- 仅用 Python 标准库，Python ≥ 3.8；与仓库自带 `gprof2dot.py` 同级，不修改其任何解析/图语义。
- 自带陷阱场景与一键验收：`examples/sample_query/traps.jsonl`、`examples/sample_query/verify_demo.py`。
- 自带百万短栈性能协议：`python3 sample_query.py bench --generate 1000000`。

## 输入格式

### 1. 规范 JSONL（推荐，携带时间/线程/权重/出处）

每行一个 JSON 对象，`stack` 为**根→叶**顺序（最后一帧是采样叶）：

```json
{"id":"s-0001","ts":1733700000.125,"thread":"T1","comm":"worker","tid":101,"weight":1,
 "stack":["app::main","app::entry_a","svc::mid","work::step1","leaf::hot"]}
```

字段别名（大小写不敏感地按下列键名识别）：

- 时间：`ts` / `timestamp` / `time` / `t`；数值按**秒**（可小数）解析为微秒；字符串支持 ISO-8601（`Z` 与带时区均可）。过滤参数 `--time-min/--time-max` 用同一刻度，边界**闭区间**。
- 线程：`thread` / `thread_id` / `thread_name`；另有 `tid` / `os_tid` 数值线程号与 `comm`。`--thread PAT` 对线程标签做 Unix glob（无通配符时即精确匹配），`PAT` 为纯数字时还匹配 OS tid；可重复传入，之间为 OR。
- 权重：`weight` / `count` / `samples` / `n` / `value` / `period`，缺省为 `1`，即原采样口径（每条事件一个样本）。权重按原始值保留（32 位紧凑存储，超过 uint32 自动升 64 位）。
- 样本标识：`id` / `sample_id` / `uid` / `event_id`；缺省时出处由 `源文件:行号#序号` 唯一确定。
- 栈：`stack` / `frames` / `callchain` / `call_stack`，可为数组，也可为 `";"` 连接的字符串。

### 2. `perf script` 文本（`-f perf` 或按 `.perf`/内容自动识别）

解析 perf 事件头（`comm pid/tid [cpu] timestamp: [period] event:`）与缩进的
`address symbol (module)` 帧，规则与 `gprof2dot.PerfParser` 对齐（剥除符号尾部
`+0x…`、`[unknown]` 用地址）。perf 调用链按**叶→根**列出，工具内部反转为根→叶。
每条 perf 事件按上游口径记为 1 个样本（头部偶发的周期数字不作为权重）。
可直接对仓库夹具运行，例如：

```bash
python3 sample_query.py query tests/perf/issue28.perf \
  --entry perf_event_exec --entry-match glob -o out-perf
```

### 3. stackcollapse（`-f collapse` 或按扩展名/内容识别）

`root;a;b;leaf count` 每行一条聚合栈，`count` 即原始权重；该格式没有时间/线程维度，
相应过滤条件在缺字段时会排除需要该维度的样本。导出的 `samples.collapse` 正是此格式，
可直接喂给原 gprof2dot。

## 快速开始（自带陷阱场景）

```bash
# 1) 一次性解析并建立紧凑索引（也可每次直接对原始文件 query，内部自动建索引）
python3 sample_query.py build examples/sample_query/traps.jsonl -o .demo/traps.sqi

# 2) 晚窗口 [1010,1035]、全部线程、入口 app::entry_a
#    合并图会“看似”有 EntryA→mid→step1→leaf::hot（T1 前缀 + T2 后缀），
#    但真实连续片段只有两条，且都不到 leaf::hot：
python3 sample_query.py query --index .demo/traps.sqi \
  --time-min 1010 --time-max 1035 \
  --entry 'app::entry_a' \
  -o out/stitch-all

# 3) 同一窗口再加线程 T2：该入口在 T2 没有任何真实栈 -> 0 条
python3 sample_query.py query --index .demo/traps.sqi \
  --time-min 1010 --time-max 1035 --thread T2 \
  --entry 'app::entry_a' -o out/stitch-t2

# 4) 递归符号的三种出现位置口径
python3 sample_query.py query --index .demo/traps.sqi \
  --entry 'recur::loop' --entry-mode all       -o out/recur-all
python3 sample_query.py query --index .demo/traps.sqi \
  --entry 'recur::loop' --entry-mode outermost -o out/recur-outer
python3 sample_query.py query --index .demo/traps.sqi \
  --entry 'recur::loop' --entry-mode innermost -o out/recur-inner
```

`query` 默认同时：

- 写 `trace.jsonl`：每个**片段行**一条，含样本标识、出处（`source`/`source_line`）、
  时间、线程/tid、原始 `weight`、入口帧与第几次出现（`entry_occurrence`/
  `entry_occurrences_total`）、连续 `segment`（根→叶后缀）与完整 `stack`；
- 写 `samples.collapse`：**每个命中的原始样本一行**（完整原栈 + 原权重，逐样本不合并），
  行数等于 `matched_samples`；
- 写 `segments.collapse`：每个报告片段一行（默认 `outermost/innermost` 时与样本 1:1；
  `all` 时一条样本可产生多个递归片段，trace 中以 `segment_id`/出现序号区分）；
- 调用**仓库内未修改的** `gprof2dot.py -f collapse -n 0 -e 0` 生成
  `samples.dot` 与 `segments.dot`（本机有 Graphviz `dot` 时额外渲染 SVG），
  并把命令、返回码写入 `summary.json`。

`trace.jsonl` 每行还带 `samples_collapse_line` / `segments_collapse_line`，
把片段、导出行与原始样本出处串成可复核的证据链。

## 查询语义与计数口径

- 三个维度同时生效（AND）：时间闭区间、线程 OR 匹配、入口帧匹配。
- 入口匹配：`--entry-match glob`（默认，Unix glob，与 gprof2dot 选择器风格一致）、
  `regex`（`re.search`）、`exact`；`--entry` 可重复，多个模式为 OR。
- 入口在根→叶栈中的位置决定片段：取所有匹配位置；
  - `outermost`（默认）：最靠根的第一次出现——即该入口最外层的真实进入点，
    片段包含其后的完整递归链直到采样叶；
  - `innermost`：最靠叶的最后一次出现（最近一次递归激活）；
  - `all`：每个出现位置各输出一条连续后缀片段。
- 片段定义为 `stack[entry_position:]`，是该样本自身栈的连续子序列；
  工具不做任何跨样本、跨线程、跨时间的图上拼接。
- 去重：查询在样本序号上只遍历一次；`matched_samples`、`total_weight`、
  `samples.collapse` 都按**原始样本**计一次。两个筛选集合的交集用样本键
  （显式 `id` 优先，否则 `源文件:行号#序号`）判定；同时施加时间+线程过滤等价于
  两个筛选结果的交集，同一样本不会因同时满足两份筛选而重复计数。
- “图上可达但无原栈支持”的点不会出现在 trace/片段导出中；派生图只由命中的真实样本
  经原 gprof2dot 聚合得到（聚合图本身仍会合并，但每一条边都由至少一条命中栈支持，
  而“入口→叶是否在同一次采样中连续”由 trace 逐行保证）。

## 先后改变时间窗与线程筛选的对比

`sweep` 在**同一个已加载索引**上顺序执行多组过滤，并输出逐步集合差异：

```bash
cat > steps.json <<'EOF'
[
  {"name":"late-all", "time_min":1010, "time_max":1035, "entries":["app::entry_a"]},
  {"name":"late-T2",  "time_min":1010, "time_max":1035, "threads":["T2"], "entries":["app::entry_a"]},
  {"name":"late-T1",  "time_min":1010, "time_max":1035, "threads":["T1"], "entries":["app::entry_a"]},
  {"name":"early-T1", "time_min":1000, "time_max":1006, "threads":["T1"], "entries":["app::entry_a"]}
]
EOF
python3 sample_query.py sweep --index .demo/traps.sqi --steps steps.json -o out/sweep
```

`out/sweep/sweep.json` 中每个相邻步骤给出 `intersection_samples`、
`only_in_from`、`only_in_to` 以及对应的样本键清单；每步另存
`out/sweep/<name>.trace.jsonl` 与 `<name>.samples.collapse`（加 `--graphs` 可逐层出图）。
验收脚本 `examples/sample_query/verify_demo.py` 对“晚窗口→加 T2→换 T1→换早窗口”
的结果做了断言，并额外核对时间/线程同时过滤与两个单维筛选交集完全一致。

## 验收与测试

```bash
# 单元/语义测试（19 项，含原 gprof2dot 权重核对、mmap 往返与新旧 perf 头）
.venv/bin/python tests/test_sample_query.py

# 一键独立验收：29 项检查 + 百万栈性能协议（约 1 分钟）
.venv/bin/python examples/sample_query/verify_demo.py
# 快速模式（20 万栈，约 10 秒）
.venv/bin/python examples/sample_query/verify_demo.py --quick
```

`verify_demo.py` 覆盖题面验收点：实际 dot 图内容、样本出处行号、原权重
（用 `gprof2dot.CollapseParser` 重新解析导出文件核对 `profile[SAMPLES]`）、
入口→叶连续片段（逐条对照源记录）、跨线程拼接与递归陷阱、
先后改变时间窗/线程的集合对比与去重，以及下面的性能/内存指标。

## 百万短栈性能与内存

架构：首次解析时把符号字典编码为 uint32 id，栈压入扁平 `array('I')`，
样本元数据（int64 时间微秒、uint32 tid/线程/行号、自适应 32/64 位权重）
按列紧凑存储，并建立“帧符号 → 有序样本序号”倒排表；索引可写为单个二进制
`.sqi`（尾部 JSON 目录 + 8 字节对齐段），再次查询用 `mmap` 零拷贝视图打开，
切窗只扫描入口倒排候选并逐行校验时间/线程与连续片段。重复切窗复用候选计划缓存。

复现实测（本机 macOS arm64、Python 3.12.13、`bench --generate 1000000`，
默认栈深 5–9、16 线程、100 秒跨度、入口 `app::serve_request` 命中概率 0.5、
固定线程 `T0`，自动调窗使每窗结果 ≤ 1000；2026-12-09）：

| 指标 | 实测 | 验收线 |
|---|---|---|
| 全解析中位（仅解析 JSONL，5 次） | ≈ 2.83 s | 基线 |
| 后续切窗查询中位（15 个窗口） | ≈ 36 ms | < 全解析 × 30%（≈ 0.85 s） |
| 比值 | ≈ 0.013 | < 0.30 |
| 每窗最大命中样本 | 971 | ≤ 1000 |
| 索引文件/紧凑 footprint | 83.7 MiB | ≤ 96 MiB |
| 独立 memprobe 子进程峰值 RSS | 65.1 MiB | ≤ 96 MiB |

复现命令（输出完整 JSON 报告，含每窗耗时与计数、比值、内存分项与 PASS 标志）：

```bash
python3 sample_query.py bench --generate 1000000 --reparse 5 --windows 15
# 已有数据时：
python3 sample_query.py bench /path/to/stacks.jsonl --entry app::serve_request --thread T0
```

`bench` 会在临时工作目录生成数据与 `index.sqi`，在主进程测量切窗延迟，
并拉起 `memprobe` 子进程只打开 mmap 索引重复切窗、用 `getrusage` 报告峰值 RSS。
机器/数据不同数值会变化，验收以报告中的 `acceptance.all_pass` 与
`ratio.query_over_parse_only < 0.30`、`memory.index_mib <= 96` 为准。

## 作为库使用

```python
import sample_query as sq

index = sq.Index.build(sq.iter_samples("stacks.jsonl"))
index.save("stacks.sqi")

result = index.query(sq.FilterSpec(
    time_min=sq.parse_time_value("2026-12-09T01:00:00Z"),
    time_max=sq.parse_time_value(1733700100.0),
    threads=["T1", "T2"],
    entries=["app::entry_*"], entry_match="glob", entry_mode="outermost"))

summary = sq.write_query_outputs(index, result, "out", run_graph=True)
print(result.matched_samples, result.total_weight, result.elapsed_seconds)

mmap_index = sq.Index.open("stacks.sqi")   # 低内存重复查询
...
mmap_index.close()
```

## 文件清单

- `sample_query.py`：查询工具（CLI + 库，标准库）。
- `sample-query`：仓库根可执行包装脚本（等价 `python3 sample_query.py`）。
- `tests/test_sample_query.py`：19 项单元/集成测试。
- `examples/sample_query/traps.jsonl`：跨线程拼接、递归、权重、边界、去重陷阱场景。
- `examples/sample_query/verify_demo.py`：29 项一键验收 + 百万性能协议。
- `gprof2dot.py`：未改动的上游原图工具，作为导出样本的接受方与图语义基准。
