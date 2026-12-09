# BER 测量卷逐段差异报告（可重开）

- 报告 schema：`berdiff.segment-diff-report/v1`；版次：`v1`
- 包根目录：`/Users/guo/Documents/GSB/1109/batches/personal-116-20261210/control/questions/GSB1109-PERSONAL-62409/workspace/examples/berdiff-demo/package`
- 工具：`berdiff 1.0.0`（纯标准库，确切数值判定）
- 结构清单：`/Users/guo/Documents/GSB/1109/batches/personal-116-20261210/control/questions/GSB1109-PERSONAL-62409/workspace/examples/berdiff-demo/package/manifest.json`（schema `berdiff.structure-manifest/v1`；声明节点 7，已知类型 6，未知扩展容器 1）

## 1. 来源卷与版次

| 键 | 工作卷版次 | 文件 | 大小(字节) | 读取方式 | sha256 |
| --- | --- | --- | ---: | --- | --- |
| A | `working-v1` | `/Users/guo/Documents/GSB/1109/batches/personal-116-20261210/control/questions/GSB1109-PERSONAL-62409/workspace/examples/berdiff-demo/package/volumes/measurement-v1.ber` | 121 | full | `2962d88a5a714411a07b9984…` |
| B | `working-v2` | `/Users/guo/Documents/GSB/1109/batches/personal-116-20261210/control/questions/GSB1109-PERSONAL-62409/workspace/examples/berdiff-demo/package/volumes/measurement-v2.ber` | 180 | full | `23f41fe8b438304825d4e3da…` |

## 2. 结论计数（四类记录齐备）

| 类别 | 数量 |
| --- | ---: |
| 真实业务值相等 (`business_value_equal`) | 2 |
| 编码改变（确切值相同） (`encoding_changed`) | 2 |
| 值变更（按原编码确切判定） (`value_changed`) | 2 |
| 未知扩展（证据不足，不宣称语义等价） (`unknown_extension_unverified`) | 6 |
| 范围外观察 (`out_of_scope`) | 0 |
| 段记录总数 | 12 |
| 去重后实际承认改动数 | 3 |
| 去重/共指事件 | 1 |

> 判定口径：INTEGER 与有限 REAL 按原编码可确认的准确数值（REAL 解码为精确分数，不使用 float）；OCTET STRING 按原净荷字节；未知扩展只保留原单元与容器定位，不宣称语义等价。

## 3.1 真实业务值相等（2 条）

### S0001 · `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/U:2:INTEGER#0` · 同标签计数（两侧相同）

- 类型：`INTEGER`；序号：0
- A 侧取值：INTEGER 42
- B 侧取值：INTEGER 42
- 确切值关系：`equal_exact`；编码关系：`identical_unit_bytes`
- A 原片：`working-v1` · `measurement-v1.ber` · `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/U:2:INTEGER#0` · 完整单元字节区间 `[4,7)` (`0x4`–`0x7`) · sha256:`77a82a9cddd518ed…`
- B 原片：`working-v2` · `measurement-v2.ber` · `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/U:2:INTEGER#0` · 完整单元字节区间 `[6,9)` (`0x6`–`0x9`) · sha256:`77a82a9cddd518ed…`

### S0005 · `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/U:4:OCTET_STRING#0` · 净荷校验串（按原净荷相等）

- 类型：`OCTET_STRING`；序号：0
- A 侧取值：OCTET STRING len=30 sha256=024e7f22e04dab33… payload_hex=6d6561737572656d656e742d7061796c6f61642d30313233343536373839
- B 侧取值：OCTET STRING len=30 sha256=024e7f22e04dab33… payload_hex=6d6561737572656d656e742d7061796c6f61642d30313233343536373839
- 确切值关系：`equal_exact`；编码关系：`identical_unit_bytes`
- A 原片：`working-v1` · `measurement-v1.ber` · `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/U:4:OCTET_STRING#0` · 完整单元字节区间 `[22,54)` (`0x16`–`0x36`) · sha256:`bb905c224c542364…`
- B 原片：`working-v2` · `measurement-v2.ber` · `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/U:4:OCTET_STRING#0` · 完整单元字节区间 `[77,109)` (`0x4d`–`0x6d`) · sha256:`bb905c224c542364…`

## 3.2 编码改变（确切值相同）（2 条）

### S0003 · `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/U:9:REAL#0` · 系数（REAL 两种合法编码同值）

- 类型：`REAL`；序号：0
- A 侧取值：REAL exact=3/2；普通浮点输出=1.5；原文=1.5
- B 侧取值：REAL exact=3/2；普通浮点输出=1.5
- 确切值关系：`equal_exact`；编码关系：`different_encoding_same_exact_value`
- A 原片：`working-v1` · `measurement-v1.ber` · `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/U:9:REAL#0` · 完整单元字节区间 `[10,16)` (`0xa`–`0x10`) · sha256:`9da229aff0c8eaa7…`
- B 原片：`working-v2` · `measurement-v2.ber` · `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/U:9:REAL#0` · 完整单元字节区间 `[12,17)` (`0xc`–`0x11`) · sha256:`a8ce231f038c5221…`
- 批准查询：`Q-COEFFICIENT`；准入：`已准入`
- 范围说明：change unit contained in coalesced approved scope of volume(s) B; approved by Q-COEFFICIENT
- 说明：REAL has two legal BER encodings of one exact value; equality is judged on the Fraction, not float rendering.

### S0006 · `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/U:4:OCTET_STRING#1` · 分段八位串（编码改变净荷相同）

- 类型：`OCTET_STRING`；序号：0
- A 侧取值：OCTET STRING len=30 sha256=d1b8c37b2664261b… payload_hex=7365676d656e7465642d6f637465742d7061796c6f61642d616263646566
- B 侧取值：OCTET STRING len=30 sha256=d1b8c37b2664261b… payload_hex=7365676d656e7465642d6f637465742d7061796c6f61642d616263646566
- 确切值关系：`equal_exact`；编码关系：`different_encoding_same_exact_value`
- A 原片：`working-v1` · `measurement-v1.ber` · `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/U:4:OCTET_STRING#1` · 完整单元字节区间 `[54,86)` (`0x36`–`0x56`) · sha256:`37ef1d12c5f70b42…`
- B 原片：`working-v2` · `measurement-v2.ber` · `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/U:4:OCTET_STRING#1` · 完整单元字节区间 `[109,145)` (`0x6d`–`0x91`) · sha256:`032471528617ec56…`
- 准入：`本版次未获批准范围覆盖（不承认改动）`
- 范围说明：change slice is not contained in any approved coalesced scope

## 3.3 值变更（按原编码确切判定）（2 条）

### S0002 · `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/U:2:INTEGER#1` · 压力读数（值变更）

- 类型：`INTEGER`；序号：0
- A 侧取值：INTEGER 100
- B 侧取值：INTEGER 101
- 确切值关系：`different_exact`；编码关系：`different_bytes_value_differs`
- A 原片：`working-v1` · `measurement-v1.ber` · `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/U:2:INTEGER#1` · 完整单元字节区间 `[7,10)` (`0x7`–`0xa`) · sha256:`08a5cda812597fcd…`
- B 原片：`working-v2` · `measurement-v2.ber` · `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/U:2:INTEGER#1` · 完整单元字节区间 `[9,12)` (`0x9`–`0xc`) · sha256:`aadc844b04238001…`
- 批准查询：`Q-PRESSURE`；准入：`已准入`
- 范围说明：change unit contained in coalesced approved scope of volume(s) B; approved by Q-PRESSURE

### S0004 · `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/U:9:REAL#1` · 漂移（两个确切值普通浮点输出相同）

- 类型：`REAL`；序号：0
- A 侧取值：REAL exact=1/10；普通浮点输出=0.1；原文=0.1
- B 侧取值：REAL exact=3602879701896397/36028797018963968；普通浮点输出=0.1；原文=0.1000000000000000055511151231257827021181583404541015625
- 确切值关系：`different_exact`；编码关系：`different_bytes_value_differs`
- ⚠️ 普通浮点输出相同但原编码确切值不同：按 `value_changed` 记录。
- A 原片：`working-v1` · `measurement-v1.ber` · `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/U:9:REAL#1` · 完整单元字节区间 `[16,22)` (`0x10`–`0x16`) · sha256:`d3de908a6dc284f7…`
- B 原片：`working-v2` · `measurement-v2.ber` · `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/U:9:REAL#1` · 完整单元字节区间 `[17,77)` (`0x11`–`0x4d`) · sha256:`027973daecd77116…`
- 批准查询：`Q-DRIFT-A`, `Q-DRIFT-B`；准入：`已准入`
- 范围说明：change unit contained in coalesced approved scope of volume(s) B; approved by Q-DRIFT-A, Q-DRIFT-B
- 说明：The two exact REAL values are distinct but their ordinary float output is identical; exact encoding value proves a value change.

## 3.4 未知扩展（证据不足，不宣称语义等价）（6 条）

### R-U001-A-0 · `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/C:2#0` · 允许未知扩展的附着容器

- 类型：`（未知扩展节点）`；序号：0
- A 原片：`working-v1` · `measurement-v1.ber` · `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/C:2#0` · 完整单元字节区间 `[88,91)` (`0x58`–`0x5b`) · sha256:`77a82a9cddd518ed…`；附着容器区间 `[86,121)`
- B 原片：—
- 扩展内观察到的数字形态（仅取证，不作语义等同）：INTEGER=42@[88,91)
- 证据状态：`insufficient_semantic_evidence`
- 说明：节点为清单声明的未知扩展承载节点：不宣称语义等价（no semantic equivalence claimed across volumes or known fields）。
- 说明：原 BER 完整单元及其附着容器均保留绝对字节区间，可供独立重开核验。

### R-U001-A-1 · `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/C:2#0` · 允许未知扩展的附着容器

- 类型：`（未知扩展节点）`；序号：0
- A 原片：`working-v1` · `measurement-v1.ber` · `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/C:2#0` · 完整单元字节区间 `[91,97)` (`0x5b`–`0x61`) · sha256:`9da229aff0c8eaa7…`；附着容器区间 `[86,121)`
- B 原片：—
- 扩展内观察到的数字形态（仅取证，不作语义等同）：REAL=3/2(float:1.5)@[91,97)
- 证据状态：`insufficient_semantic_evidence`
- 说明：节点为清单声明的未知扩展承载节点：不宣称语义等价（no semantic equivalence claimed across volumes or known fields）。
- 说明：原 BER 完整单元及其附着容器均保留绝对字节区间，可供独立重开核验。

### R-U001-A-2 · `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/C:2#0` · 允许未知扩展的附着容器

- 类型：`（未知扩展节点）`；序号：0
- A 原片：`working-v1` · `measurement-v1.ber` · `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/C:2#0` · 完整单元字节区间 `[97,121)` (`0x61`–`0x79`) · sha256:`ec9a4f9c43135225…`；附着容器区间 `[86,121)`
- B 原片：—
- 证据状态：`insufficient_semantic_evidence`
- 说明：节点为清单声明的未知扩展承载节点：不宣称语义等价（no semantic equivalence claimed across volumes or known fields）。
- 说明：原 BER 完整单元及其附着容器均保留绝对字节区间，可供独立重开核验。

### R-U002-B-0 · `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/C:2#0` · 允许未知扩展的附着容器

- 类型：`（未知扩展节点）`；序号：0
- A 原片：—
- B 原片：`working-v2` · `measurement-v2.ber` · `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/C:2#0` · 完整单元字节区间 `[147,150)` (`0x93`–`0x96`) · sha256:`77a82a9cddd518ed…`；附着容器区间 `[145,180)`
- 扩展内观察到的数字形态（仅取证，不作语义等同）：INTEGER=42@[147,150)
- 证据状态：`insufficient_semantic_evidence`
- 说明：节点为清单声明的未知扩展承载节点：不宣称语义等价（no semantic equivalence claimed across volumes or known fields）。
- 说明：原 BER 完整单元及其附着容器均保留绝对字节区间，可供独立重开核验。

### R-U002-B-1 · `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/C:2#0` · 允许未知扩展的附着容器

- 类型：`（未知扩展节点）`；序号：0
- A 原片：—
- B 原片：`working-v2` · `measurement-v2.ber` · `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/C:2#0` · 完整单元字节区间 `[150,156)` (`0x96`–`0x9c`) · sha256:`9da229aff0c8eaa7…`；附着容器区间 `[145,180)`
- 扩展内观察到的数字形态（仅取证，不作语义等同）：REAL=3/2(float:1.5)@[150,156)
- 证据状态：`insufficient_semantic_evidence`
- 说明：节点为清单声明的未知扩展承载节点：不宣称语义等价（no semantic equivalence claimed across volumes or known fields）。
- 说明：原 BER 完整单元及其附着容器均保留绝对字节区间，可供独立重开核验。

### R-U002-B-2 · `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/C:2#0` · 允许未知扩展的附着容器

- 类型：`（未知扩展节点）`；序号：0
- A 原片：—
- B 原片：`working-v2` · `measurement-v2.ber` · `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/C:2#0` · 完整单元字节区间 `[156,180)` (`0x9c`–`0xb4`) · sha256:`ec9a4f9c43135225…`；附着容器区间 `[145,180)`
- 证据状态：`insufficient_semantic_evidence`
- 说明：节点为清单声明的未知扩展承载节点：不宣称语义等价（no semantic equivalence claimed across volumes or known fields）。
- 说明：原 BER 完整单元及其附着容器均保留绝对字节区间，可供独立重开核验。

## 4. 批准范围、共指去重与晚签边界

批准区间经重叠/相接合并后的范围簇（每簇对应实际展开的原片区间）：

| 卷 | 合并区间 `[start,end)` | 覆盖查询 | 查询数 |
| --- | --- | --- | ---: |
| B | `[9,79)` | `Q-PRESSURE`, `Q-COEFFICIENT`, `Q-DRIFT-A`, `Q-DRIFT-B` | 4 |

- 共指去重：记录 `S0004`（value_changed）被查询 `Q-DRIFT-A`, `Q-DRIFT-B` 同时指向同一原片 `B:working-v2:/U:16:SEQUENCE#0/U:16:SEQUENCE#0/U:9:REAL#1#0:17-77`；只承认 **1** 个实际改动。

本版次未被批准范围覆盖、因而不承认的改动记录：`S0006`。
晚签只更正它真正批准的比较范围；更早版次的报告文件保持原位、不被改写。

## 5. 旧对照出件审计（旧展开仍保留原位）

| 旧条目 | 旧路径/标签 | 旧值 | 位于未知扩展 | 匹配的扩展原片 | 处置 |
| --- | --- | --- | --- | --- | --- |
| 0 | `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/U:2:INTEGER#0` | 42 | 否 | — | 已知路径条目，按确切规则复核 |
| 1 | `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/U:9:REAL#0` | 1.5 | 否 | — | 已知路径条目，按确切规则复核 |
| 2 | `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/C:2#0/U:2:INTEGER#0` | 42 | 是 | `R-U001-A-0` INTEGER=42 @[88,91) | unknown_extension_unverified |
| 3 | `/U:16:SEQUENCE#0/U:16:SEQUENCE#0/C:2#0/U:9:REAL#0` | 1.5 | 是 | `R-U001-A-1` REAL=3/2 @[91,97) | unknown_extension_unverified |

> 旧报告文件不被改写；旧对照把未知扩展内的同值数字展开为已知测量的条目，在新报告中一律改归 `unknown_extension_unverified`，不宣称语义等价。

## 6. 切片展开与内存边界

峰值内存与实际展开范围受三部分限制：获准小片、必要祖先头、匹配的原片；无关树枝只跳过其值区间、不载入净荷。

```json
{
  "access_mode": "full_parse_for_working_volumes",
  "working_volumes": {
    "A": {
      "bytes_total": 121,
      "bytes_read": 121,
      "read_calls": 1,
      "nodes_header_inspected": 0,
      "nodes_full_expanded": 0,
      "peak_buffer_bytes": 121,
      "ranges_read_count": 0,
      "ranges_read": [],
      "fraction_of_volume_read": 1.0
    },
    "B": {
      "bytes_total": 180,
      "bytes_read": 180,
      "read_calls": 1,
      "nodes_header_inspected": 0,
      "nodes_full_expanded": 0,
      "peak_buffer_bytes": 180,
      "ranges_read_count": 0,
      "ranges_read": [],
      "fraction_of_volume_read": 1.0
    }
  },
  "large_sealed_volumes": "use `berdiff` bounded slicing (see package slice-audit.json / slicewalk)"
}
```

## 7. 重开核验

```bash
python -m berdiff.cli verify --report berdiff-report-v1.json --package-root <题目录>
```

核验会按每条记录的绝对字节区间重新读取原 BER 完整单元并重算 sha256；原 BER 完整单元及其附着容器可由定位直接复核，报告与输入包均可重开复算。
