# Thrift 原件逐帧索引（GSB1109-PERSONAL-60155）

采集台保存的本地 Thrift 帧有三种线格式：framed Binary、framed Compact、
THeader（可带 zlib 变换与键值头）。设备切换期间两份转储重叠，交接单给出
**已签名帧边界**与**备用片段的真实字节范围**，部分中段还要用更正转储覆盖
错误字节。本目录在 thriftpy2 之上实现了一个只读的逐帧索引层：

- 索引模块：[`thriftpy2/frameindex.py`](thriftpy2/frameindex.py)
- 本地夹具装配器（用 thriftpy2 写帧）：[`thriftpy2/frameindex_scenario.py`](thriftpy2/frameindex_scenario.py)
- 根级查询入口：[`frame_index.py`](frame_index.py)（等价于 `python -m thriftpy2.frameindex`）
- 验收测试：[`tests/test_frame_index.py`](tests/test_frame_index.py)（22 项）
- 已生成的夹具与清单：[`fixtures/frame_collection/`](fixtures/frame_collection/)

索引只做解析与 thriftpy2 解码，**不会把已识别协议重新编码后顶替原字节**；
每条记录都带证据卷、真实 `[start, end)` 范围与 sha256，原始字节可随时按
范围取回并重新解码。

## 一键验证

```bash
# 1) 运行全部帧索引验收测试（无需网络/端口）
.venv/bin/python -m pytest tests/test_frame_index.py -q

# 2) 重新拼装本地夹具并生成三份索引清单与 walkthrough
.venv/bin/python scripts/build_frame_fixture.py

# 3) 查询某一帧返回的真实字节范围与解码消息
.venv/bin/python frame_index.py query \
  --index fixtures/frame_collection/index.json --frame F0001

# 4) 撤回更正证据后的缺口/独立帧状态
.venv/bin/python frame_index.py list \
  --index fixtures/frame_collection/index-withdrawn.json

# 5) 同级证据冲突场景
.venv/bin/python frame_index.py list \
  --index fixtures/frame_collection/index-conflict.json
```

预期的三帧夹具几何（脚本输出与测试断言一致）：

| 帧 | 线协议 | 命令 / 消息序号 | Header 外层序号 | 站点键 | 变换 | 采用证据与真实范围 |
|---|---|---|---|---|---|---|
| F0001 | Header + Compact | `appendCapture` / seqid 7 | 7（帧内偏移 8..12，卷偏移 72..76） | `site=A`、`device=D-07` | zlib（变换 id 字节在卷偏移 80..81） | `VOL_CORRECT[64,191)`（CF_MID） |
| F0002 | framed Binary | `markSwitch` / seqid 8 | 无（不继承 F1 的任何 Header 上下文） | — | — | `VOL_CORRECT[191,273)`（CF_MID） |
| F0003 | Header + Binary | `announceSite` / seqid 21 | 21 | `site=B`、`device=D-09` | 无 | `VOL_PRIMARY[209,303)`（原卷） |

F0001 在卷上的压缩载荷真实范围是 `VOL_CORRECT[102,191)`（89 字节，zlib
头 `78 9c`），解压后的逻辑 Compact 消息为 96 字节——查询入口返回的是
**原片真实字节范围**，不是解压后的逻辑边界。

撤回 `CF_MID`（`handoff-withdrawn.json` 中 `revoked_fragments`）后：
F0001 为 `gap/transform_failed`（原卷 zlib 尾校验被破坏，但 Header 出处
仍完整保留），F0002 为 `gap/frame_unparseable`（Binary 版本词被破坏），
F0003 仍在签名边界 B2 处独立定位并正常解码。

冲突夹具中两份确认序次同为 1 的转储在 F0002 重叠且字节不同：F0002 标
`pending_verification/same_level_conflicting_bytes`，F0001/F0003 照常可读。

## 交接单 schema

交接单是一个 JSON 对象（也可直接把 dict 传给 `build_index`）：

```json
{
  "schema": "gsb-thrift-frame-handoff/1",
  "anchor_volume": "VOL_PRIMARY",
  "idl": "frame_collection.thrift",
  "volumes": [
    {"id": "VOL_PRIMARY", "path": "primary-roll.bin",
     "confirmation_order": 1, "role": "primary-roll"},
    {"id": "VOL_CORRECT", "path": "corrected-roll.bin",
     "confirmation_order": 2, "role": "corrected-roll"}
  ],
  "boundaries": [
    {"id": "B0", "offset": 0, "signature": "...", "confirm_seq": 1},
    {"id": "B1", "offset": 127, "signature": "...", "confirm_seq": 2}
  ],
  "fragments": [
    {"id": "CF_MID", "volume_id": "VOL_CORRECT",
     "source_start": 64, "source_end": 273,
     "from_boundary": "B0", "to_boundary": "B2",
     "confirmation_order": 2, "role": "correction"}
  ],
  "revoked_fragments": []
}
```

- `boundaries` 是**已签名边界链**：`offset` 为锚定原卷坐标，必须严格递增，
  每条都要有非空 `signature`。索引只沿这条链逐槽处理（槽 `[B_i, B_{i+1})`
  即一个帧位），坏正文里出现的 `0x0FFF` 之类序列不会被当作新边界扫描。
- `fragments` 描述备用片在其**原卷**中的真实半开范围 `[source_start,
  source_end)`，以及它对应的边界跨度（`from_boundary`/`to_boundary`）。
  片内帧按长度前缀严格走读，帧数必须与跨度槽数一致，且每帧协议可识别。
- `confirmation_order` 即“确认序次”：同槽取最高序次；同序次候选字节不同
  则整帧待核。更正片序次更高时覆盖原卷错字节，但低序证据仍保留在
  `evidence` 中备查。

## 证据裁决规则

1. **边界先行**：帧位由签名边界链决定；解析失败只把该槽标 `gap`，随后直接
   处理下一个签名边界，不做字节级猜测重同步。
2. **备用片采用闸门**（结果写入 `index.json` 的 `gates`）：范围在卷内、
   边界有序且已签名、片内帧完整且数量匹配、整个跨度在锚定卷有对应签名槽
   （`whole-range-compatible-evidence`）。任一检查失败则该片不产生候选，
   并在记录的 `gate_notes` 中说明原因。
3. **冲突**：同一最高确认序次有多个不同 sha256 的候选 →
   `pending_verification`，保留全部竞争范围与哈希，不解码、不选边；重叠
   之外的帧不受影响。
4. **撤回**：`build_index(..., revoked={"CF_MID"})` 或交接单
   `revoked_fragments` 会跳过该证据，索引回到剩余证据的状态。
5. **原字节不可替代**：`FrameRecord.raw` 始终是证据范围切片；Header 的
   压缩载荷只在解码时解压，模块没有任何用别的协议重编码并回写证据的路径。

## Python API

```python
from thriftpy2.frameindex import build_index, FrameIndex

# 从交接单文件构建（自动读取同目录卷文件与 IDL）
index = build_index("fixtures/frame_collection/handoff.json",
                    idl="fixtures/frame_collection/frame_collection.thrift")

index.frames                 # list[FrameRecord]，按签名边界顺序
index.get("F0001")           # 单帧记录
index.query(site="A")        # 按站点键/IDL 字段、方法、内外序号、状态过滤
index.locate("F0001")        # 查询入口：JSON 安全的真实范围报告
index.raw_frame_bytes("F0001")   # 按证据范围取回原始帧字节
index.replay_message("F0001")    # 用 thriftpy2 从原字节重新解码当时消息
index.save("index.json")     # 持久化索引清单（只存范围/哈希/解码结果）
FrameIndex.load("index.json")    # 旧版索引 + 原卷文件即可回放
index.summary()              # 状态计数与逐帧摘要
```

`FrameRecord.location()` / CLI `query` 输出的 `ranges` 含：
`length_prefix`、`message`、Header 场景的 `outer_seq`、`header_section`、
`protocol_id`、每个 `header_key:<key>#<i>` 的值字节范围、每个
`transform:<name>` 的变换 id 范围、`wire_payload`（卷上真实压缩范围）。
`message` 中同时给出 `seqid`（消息序号）、`method`（命令）、IDL 字段
（`fields`，thriftpy2 解码后的实际结构）以及 `compressed_bytes` 与
`decompressed_bytes`。

## 接入真实交接单

把真实的 `handoff.json`、各原卷/备用片文件和对应 `.thrift` 放到一个目录，
按上面的 schema 填写卷路径（相对交接单）、签名边界偏移和片段范围，然后：

```bash
.venv/bin/python -m thriftpy2.frameindex index \
  --handoff <dir>/handoff.json --idl <dir>/<service>.thrift \
  --out <dir>/index.json
.venv/bin/python -m thriftpy2.frameindex query \
  --index <dir>/index.json --frame F0001
```

若真实交接单的坐标体系不同（例如片段自带独立坐标系），可直接用
`build_index(handoff_dict, volumes={volume_id: bytes}, idl=...)` 传入内存
字节；片段到帧槽的对应关系仍由 `from_boundary/to_boundary` 与片内严格
走读保证。

## 题面要求与验证对照

- 三种帧逐帧索引、保留命令/消息序号/IDL 实际字段：
  `tests/test_frame_index.py::test_adopted_index_has_three_ok_frames`、
  `test_f1_header_a_outer7_zlib_compact_msg7_with_idl_fields`、
  `test_f2_plain_binary_has_no_header_context_carried_over`、
  `test_f3_other_site_header_is_independent`、
  `test_standalone_framed_compact_frame_indexes`。
- Header 外层序号、键、压缩变换各自出处与真实范围：
  `test_f1_provenance_ranges_are_real_volume_ranges`、
  `test_location_report_is_json_safe_and_complete`。
- 已识别协议不得换协议重编码顶替原字节：
  `test_adopted_bytes_are_not_reencoded`（逐帧 sha256 与装配原件一致）。
- 备用片跨两帧、整范围相容有效才采用、中间边界穿过压缩消息：
  `test_correction_gate_requires_whole_range_evidence`、
  `test_fragment_middle_boundary_runs_past_compressed_payload`、
  `test_truncated_fragment_covering_two_slots_is_not_adopted`。
- 同级证据重叠字节不同 → 待核，前后独立帧可读：
  `test_same_level_conflict_marks_only_overlap_frames_pending`。
- 撤回更正证 → 缺口与独立帧定位：
  `test_withdraw_correction_reports_gaps_and_keeps_f3_readable`、
  `test_revoked_parameter_matches_withdrawn_sheet`、
  `test_withdrawn_index_still_replays_independent_frame`。
- 只走已签边界、不在坏正文猜头序列：
  `test_index_never_scans_bad_body_for_header_like_sequence`、
  `test_unsigned_or_unknown_boundary_is_rejected`。
- 旧索引按原证据取回原字节与当时消息、查询返回真实字节范围（含压缩差异）：
  `test_file_driven_handoff_manifest_roundtrip_and_cli`、
  `test_root_shim_cli_runs_against_generated_manifest`。
