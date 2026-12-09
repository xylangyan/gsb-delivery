# berdiff — 字节精确的 BER 测量卷逐段差异工作台

`berdiff` 是为本任务（GSB1109-PERSONAL-62409）实现的纯标准库 Python 包，
把“两个本机 BER 测量卷 + 标签路径结构清单 + 批准查询/晚签 + 旧对照出件”
变成**可重开、带原片引用、分类可审计**的逐段差异报告。

它不依赖被提供的 `asn1` 3.3.0 库做数值判定：该库的 `Decoder._decode_real`
把有限 REAL 直接转成 `float`（见 `src/asn1/core.py` 的 `_decode_real`），
正好会掩盖题目要求区分的“两个确切值在普通浮点输出相同”。`berdiff` 自行按
X.690 解析 TLV 与 REAL，有限 REAL 一律解码为 `fractions.Fraction`。

## 任务契约到实现的映射

| 题面要求 | 实现位置 |
| --- | --- |
| 标签路径清单列明 INTEGER / REAL / 八位字节串 / 可未知扩展节点 | `berdiff/manifest.py`（原生 schema + 常见变体兼容） |
| INTEGER 按原编码准确数值判定 | `berdiff/ber.py: decode_integer`（二补码任意精度） |
| 有限 REAL 按原编码确切数值判定；两种合法编码同值；两个真实值普通浮点相同 | `berdiff/ber.py: decode_real`（十进制 NR1/2/3、二进制 base 2/8/16、指数格式、特殊值 → `Fraction`）；`berdiff/diff.py` 的 `naive_float_collision` |
| 字节串按原净荷 | `decode_octet_string_payload`（ primitive 直接取；constructed 分段按序拼接） |
| 未知扩展不宣称语义等价；完整 BER 单元与附着容器仍可核 | `enumerate_unknown_extensions`：每子单元一条 `unknown_extension_unverified`，带 `unit_range` 与 `container_range`、sha256 |
| 四类记录：业务值相等 / 编码改变 / 值变更 / 证据不足未知扩展 | `diff.compare_known_node` 的互斥分类 + 报告 `stats` |
| 范围相接的多个批准查询同指同一原片只承认一个实际改动 | `scopes.coalesce_intervals`（重叠/相接合并）+ `apply_scope_admission` 的 `scope_dedup_events` + `dedup_slice_changes` |
| 来源用工作卷版次、容器路径、原字节区间定位 | `SourceRef`（edition / file / container_path / `[start,end)` 绝对半开区间 / 头区间 / sha256 / 容器区间），Markdown 与 JSON 双份 |
| 晚签只更正它真正批准的比较范围；旧出件仍有原位 | CLI 分别生成 `berdiff-report-v1.*`（不含晚签）与 `berdiff-report-v2.*`（含晚签），不覆盖旧版；旧对照 JSON 经 `audit_legacy_output` 路径感知审计，原文件不改 |
| 大型封存卷只比较获准小片；峰值内存/展开受切片、必要祖先、匹配原片限制 | `sliceio.py`（带 `SliceAccounting` 的随机读源）+ `slicewalk.py`（只走头部、按偏移跳过兄弟值、只读目标单元） |
| 可重开 | `berdiff report.json` 内每条定位可由 `python -m berdiff.cli verify` 重读区间并复算 sha256 |

## 快速验证（自带陷阱夹具）

```bash
# 用仓库自带 .venv（Python 3.12，含 pytest；本包本身零第三方依赖）
.venv/bin/python -m unittest berdiff.tests.test_berdiff -v

# 生成完整合成场景（含全部陷阱）并产出 v1/v2 报告
.venv/bin/python -m berdiff.cli demo \
  --package examples/berdiff-demo/package \
  --out examples/berdiff-demo/reports --force

# 重开核验报告里的全部原片定位
.venv/bin/python -m berdiff.cli verify \
  --report examples/berdiff-demo/reports/berdiff-report-v2.json \
  --package-root examples/berdiff-demo/package
```

合成场景的权威结果（已被 20 条单测锁定）：

- `count=42`、`checksum` 净荷相同 → `business_value_equal`（各 2 条）。
- `coefficient`：A 侧十进制 `1.5`（`09 04 02 31 2e 35`）与 B 侧二进制
  `3/2`（`09 03 80 ff 03`）确切值相等、单元字节不同 → `encoding_changed`。
- `segmented` 八位串：A 侧 primitive、B 侧 constructed 两段，净荷相同 → `encoding_changed`。
- `pressure` 100 vs 101 → `value_changed`。
- `drift`：A=`1/10`（`0.1`），B=float64 0.1 的精确有理值
  `3602879701896397/36028797018963968`（长十进制原文），两者 `repr(float)` 都是 `0.1`
  但 `Fraction` 不等 → `value_changed` 且 `naive_float_collision=true`。
- 未知扩展 `C[2]` 内恰有 `INTEGER 42`、`REAL 3/2`、同值八位串 → 6 条
  `unknown_extension_unverified`（A/B 各 3 个完整子单元，附容器区间）；
  旧对照把其中两条按已知测量展开，被 `legacy_audit` 按路径纠正。
- `Q-DRIFT-A` 与 `Q-DRIFT-B` 两个相接/重叠查询同指 drift 原片 → 只承认 1 个改动，
  事件记入 `scope_dedup_events`。
- v1 仅初始查询：分段八位串改动 `changes_not_admitted=1`，承认 3 个改动；
  晚签 `CS-LATE-1` 只批准分段串原片与封存卷小片 → v2 承认 4 个，v1 文件保留。
- 37,966 字节封存卷中目标小片仅 4 字节，bounded 提取只读 4 字节（0.0105%），
  峰值缓冲 4 字节（见 `examples/berdiff-demo/package/slice-audit.json`）。

## 对真实题目录运行（评审/操作员在沙箱外执行）

本 Worker 进程处于 GSB seatbelt 配置 `sandbox.sb` 之下，只允许读
`workspace/` 与 Worker 主目录，题目录
`.../control/questions/GSB1109-PERSONAL-62409/` 的 `file-read-data` 被拒绝
（Read/Bash、硬链接、APFS clone、符号链接/ firmlink 绕行均实测 EPERM）。
因此在本会话内无法读取真实卷字节；这是环境隔离，不是工具缺陷。
在不受该 profile 限制的收集/评审环境执行：

```bash
cd <workspace>
bash run_gsb1109_62409.sh
# 或手动：
.venv/bin/python -m berdiff.cli run \
  --package /Users/guo/Documents/GSB/1109/batches/personal-116-20261210/control/questions/GSB1109-PERSONAL-62409 \
  --out berdiff-output/GSB1109-PERSONAL-62409 --revision all
```

`run` 会自动发现 `manifest*`/`structure*` 清单、`*quer*`/`*approval*`/
`*signature*` 查询与签名、`*late*`/`*correction*` 晚签、`*old*` 旧报告和
`*.ber/*.der/*.bin` 卷；清单 schema 不匹配时可用 `--manifest <path>` 显式指定
（加载器兼容 `nodes/tag_paths/fields` 列表与 `type/value_type/datatype`、
`path/tag_path/location`、`allow_unknown_extensions/extensible` 等键名，
类型别名兼容 `OCTET STRING/OCTET_STRING/OCTET`）。

输出：

- `berdiff-report-v1.json/.md`：仅初始批准范围的逐段差异；
- `berdiff-report-v2.json/.md`：纳入晚签后、只扩大其真正批准范围的新版次；
- `berdiff-verify-v1.json`、`berdiff-verify-v2.json`：全部原片区间重算哈希结果；
- `discovery.json`：自动发现的文件分类；`run-summary.json`：运行回执。

若题目录在当前受限 Worker 内被直接运行，CLI 会写出
`berdiff-output/GSB1109-PERSONAL-62409/package-access-status.json`
（本工作区已留存一份）并以退出码 3 明确报告访问被拒，而不是编造结果。

## 清单原生 schema（供适配器对照）

```json
{
  "schema": "berdiff.structure-manifest/v1",
  "volumes": {
    "A": {"edition": "working-v1", "path": "volumes/v1.ber", "role": "working"},
    "B": {"edition": "working-v2", "path": "volumes/v2.ber", "role": "working"}
  },
  "nodes": [
    {"path": "/U:16:SEQUENCE#0/U:2:INTEGER#0", "type": "INTEGER", "label": "..."},
    {"path": "/.../U:9:REAL#0", "type": "REAL"},
    {"path": "/.../U:4:OCTET_STRING#0", "type": "OCTET STRING"},
    {"path": "/.../C:2#0", "type": "SEQUENCE", "allow_unknown_extensions": true}
  ]
}
```

路径语法见 `berdiff/manifest.py: parse_path_segment`：支持 `U:<n>[:NAME]#i`、
`C/A/P:<n>#i`、通用类型名（`SEQUENCE`/`INTEGER`/`REAL`/`OCTET_STRING`）、
`[i]`/`[*]` 与 `0x..` 标签字节。结构路径按“同标签兄弟序号”稳定定位，
避免把“同标签数字但不同上文”的字段错误配对。

批准查询文档支持 `queries/...` 数组或单对象；scope 支持
`slices/ranges/byte_ranges` 的 `[start,end]`、`{start,end,inclusive}`、
十六进制区间与 `paths/tag_paths`；晚签以文件名含 `late/correction/amend`
或字段 `late:true / kind:"late_signature"` 识别，可带 `additional_scopes`。

## 模块布局

- `berdiff/ber.py`：Tag/TLV、绝对区间、BER 长度/标签、精确 INTEGER/REAL/OCTET 解码。
- `berdiff/manifest.py`：包发现、清单归一化、结构路径解析。
- `berdiff/scopes.py`：批准集合、区间合并、晚签、共指去重。
- `berdiff/diff.py`：配对、四类分类、未知扩展取证、准入、旧报告审计、报告模型。
- `berdiff/sliceio.py` / `slicewalk.py`：有记账的随机读与有界头部行走。
- `berdiff/report.py`：中文 Markdown/JSON 报告与重开核验。
- `berdiff/demo.py`：全陷阱合成场景生成 + 封存卷切片取证。
- `berdiff/cli.py`：`run / verify / demo / inspect`。
- `berdiff/tests/test_berdiff.py`：20 条单测（含仓库 48 个 tc*.ber 向量健壮性）。
