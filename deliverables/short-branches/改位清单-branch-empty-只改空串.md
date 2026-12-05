# 改位清单 · GSB1109-PERSONAL-60063-short · 场景 `branch-empty`

- 格式：`<B (n n 4a B) | n 4a B`（Rawutil 原生 pack/unpack）
- 旧索引（冻结，仍可查旧实位）：`index/old-index.jsonl`

| 索引项 | 身份/标签 | 旧实位 | 旧跨度 | 更正后实位 | 新跨度 | 位移 | 状态 | 采用的对齐参考 |
| --- | --- | ---: | --- | ---: | --- | ---: | --- | --- |
| `IDX-G1-N1` | 组内第一条零结尾串（原 a） | 1 | [1,3) | 1 | [1,3) | +0 | unchanged-offset | （本项前无 a 对齐） |
| `IDX-G1-N2` | 组内第二条零结尾串（原空串） | 3 | [3,4) | 3 | [3,5) | +0 | corrected-start-length-changed | （本项前无 a 对齐） |
| `IDX-G1-TAG` | 组末已签标记 B（第一签单） | 5 | [5,6) | 5 | [5,6) | +0 | unchanged-offset | `4a` 基=scope-start@1 模4 基内游标4 填充0B |
| `IDX-TAIL-N` | \| 之后不变零结尾串（z） | 6 | [6,8) | 6 | [6,8) | +0 | unchanged-offset | （本项前无 a 对齐） |
| `IDX-TAIL-TAG` | 第二个已签标记 B（第二签单） | 10 | [10,11) | 10 | [10,11) | +0 | unchanged-offset | `4a` 基=bar@6 模4 基内游标2 填充2B |

说明：位移是 Rawutil 按 `a`/`|` 规则重排后的**实际**位移，不是简单字节插入平移；
对齐吸收（如单串更正后标记仍在 5）与 `|` 基平移导致的整段顺延都已逐节点核算。
