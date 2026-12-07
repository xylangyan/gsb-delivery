# GSB1109-PERSONAL-60168 候选清理裁定报告

- 任务：`GSB1109-PERSONAL-60168`
- 生成时间(UTC)：`2026-12-07T16:46:38.709721+00:00`
- 解析库：`usaddress 0.5.16`（`parse` + `tag` 均实际调用）
- 偏移单位：UTF-8 字节半开区间 `[start, end)`；原始字节文件只读，未被修改

## 结论速览

| 候选 | 工单 | 裁定 | 可入账 |
| --- | --- | --- | --- |
| `C01-KEEP-DIR` | `WO-60168-01` | ✅ 确认可入账 | 是 |
| `C01-DEL-STRAY` | `WO-60168-01` | ❌ 字段来源不符，驳回 | 否 |
| `C02-KEEP-DIR` | `WO-60168-02` | ⛔ 证据不足，不予确认 | 否 |
| `C02-DEL-STRAY` | `WO-60168-02` | ❌ 字段来源不符，驳回 | 否 |
| `C03-MERGE` | `WO-60168-03` | ✅ 可入账 | 是 |
| `C04-CUT` | `WO-60168-04` | 🚫 半字符边界拦截 | 否 |

- **唯一满足双重源证据的确认候选**：`C01-KEEP-DIR @ WO-60168-01`。
- 支持来源：WO-60168-01 原字节区间：扫描号 N [82,83)、方向 N1 [90,91) 紧邻第一条街 MAIN [92,96)，交叉口后 MAIN2 [102,106) 位于第 5 行（共 5 行）/字节 85% 处的纸条下半。
- 同显示异来源：C02-KEEP-DIR @ WO-60168-02 显示结果完全相同，但 MAIN2 [25,29) 位于第 2 行（共 7 行）/字节 14% 的上半，不满足下半证据，不能确认。
- 同费来源：G02-SCAN-N @ WO-60168-02 与 G01-SCAN-N 同为 200 fen；费用互换后分组见下文。
- 拼词候选：C03-MERGE @ WO-60168-03 可入账；OAK[0,3)+LAND[4,8) 两段原字节分别留存。
- 半字符告警数：1（`C04-CUT` 被拦截，原数据不动）。

## 工单明细与逐字段来源

### WO-60168-01 — 双 N 合成贴标 · 交叉口字段在纸条下半（待确认场景 A）

- 场景：`twin_lower_half_confirmed`；工单费用：`200 fen`；原始字节：`raw/WO-60168-01.bin`（120 字节）
- SHA-256：`0d952a5860cedcf3ff2046b4feb26c2af60deaa03d851845ee1baf5f7db4b052`（与清单一致：True）
- 版面：物理行 5，地址行索引 4，地址行 `N MAIN ST & MAIN N ST UNIT 5B`

**N 字节清点（偏移即原字节位置；词内 N 与候选目标 N 分开）**

| 原偏移 | 分类 | 上下文字节(可打印) |
| --- | --- | --- |
| 11 | word_internal_or_label | `09 SCAN SHEET` |
| 80 | word_internal_or_label | `RM\nSCAN-N7-44` |
| 82 | grant:G01-SCAN-N | `\nSCAN-N7-4412` |
| 90 | grant:G01-DIRN; claim:D01-PRE-N | `-4412\nN MAIN ` |
| 95 | claim:D01-FIRST-MAIN | `\nN MAIN ST & ` |
| 105 | claim:D01-SECOND-MAIN | ` & MAIN N ST ` |
| 107 | claim:D01-SECOND-TRAIL-N | ` MAIN N ST UN` |
| 113 | claim:D01-UNIT | `N ST UNIT 5B\n` |

**授权区间校验**

- `G01-SCAN-N` 区间 `[82,83)` 费用 `200`：UTF-8 边界有效，可执行。
- `G01-DIRN` 区间 `[90,91)` 费用 `40`：UTF-8 边界有效，可执行。

**候选 `C01-KEEP-DIR` — 保留行首 N 作为第一条街方向词；只删除扫描号里的 N**

- 裁定：✅ 确认可入账；理由：parse/tag 支持且全部确认字段来源精确匹配，两条源证据规则均满足
- 适用授权：`G01-SCAN-N`；删除区间：`[[82, 83]]`
- 清理后文本（候选产出）：

```text
GSB1109 SCAN SHEET 60168
BATCH 116 DATE 2026-12-08
OPERATOR GUO CHECKED FORM
SCAN-7-4412
N MAIN ST & MAIN N ST UNIT 5B
```

- `usaddress.parse` 逐 token 标签：

| token | parse 标签 | 来源原区间 | 保留原字节(hex) |
| --- | --- | --- | --- |
| `GSB1109` | `AddressNumber` | [0, 7] | `47 53 42 31 31 30 39` |
| `SCAN` | `SubaddressType` | [8, 12] | `53 43 41 4E` |
| `SHEET` | `SubaddressType` | [13, 18] | `53 48 45 45 54` |
| `60168` | `SubaddressIdentifier` | [19, 24] | `36 30 31 36 38` |
| `BATCH` | `SubaddressType` | [25, 30] | `42 41 54 43 48` |
| `116` | `SubaddressIdentifier` | [31, 34] | `31 31 36` |
| `DATE` | `Recipient` | [35, 39] | `44 41 54 45` |
| `2026-12-08` | `Recipient` | [40, 50] | `32 30 32 36 2D 31 32 2D 30 38` |
| `OPERATOR` | `Recipient` | [51, 59] | `4F 50 45 52 41 54 4F 52` |
| `GUO` | `Recipient` | [60, 63] | `47 55 4F` |
| `CHECKED` | `Recipient` | [64, 71] | `43 48 45 43 4B 45 44` |
| `FORM` | `Recipient` | [72, 76] | `46 4F 52 4D` |
| `SCAN-7-4412` | `AddressNumber` | [77, 82], [83, 89] | `53 43 41 4E 2D 37 2D 34 34 31 32` |
| `N` | `StreetNamePreDirectional` | [90, 91] | `4E` |
| `MAIN` | `StreetName` | [92, 96] | `4D 41 49 4E` |
| `ST` | `StreetNamePostType` | [97, 99] | `53 54` |
| `&` | `IntersectionSeparator` | [100, 101] | `26` |
| `MAIN` | `StreetName` | [102, 106] | `4D 41 49 4E` |
| `N` | `StreetName` | [107, 108] | `4E` |
| `ST` | `StreetNamePostType` | [109, 111] | `53 54` |
| `UNIT` | `OccupancyType` | [112, 116] | `55 4E 49 54` |
| `5B` | `OccupancyIdentifier` | [117, 119] | `35 42` |

- 全文 `usaddress.tag` 抛出 `RepeatedLabelError`（噪声行导致重复标签），裁定以 `parse` 的 token→标签对齐与来源映射为准。
- 地址行 `usaddress.tag`（`intersection_line`）：类型 `Intersection`；标签 `{"StreetNamePreDirectional": "N", "StreetName": "MAIN", "StreetNamePostType": "ST", "IntersectionSeparator": "&", "SecondStreetName": "MAIN N", "SecondStreetNamePostType": "ST", "OccupancyType": "UNIT", "OccupancyIdentifier": "5B"}`

**经人确认字段对账（逐字段保留真实来源）**

| 确认字段 | 期望字样 | 必须来源区间 | 匹配 token | 标签 | 来源精确 | 结论 |
| --- | --- | --- | --- | --- | --- | --- |
| `StreetNamePreDirectional` (D01-PRE-N) | `N` | `[[90, 91]]` | `N` @token 13 | `StreetNamePreDirectional` | 是 | ✅ |
| `StreetName` (D01-FIRST-MAIN) | `MAIN` | `[[92, 96]]` | `MAIN` @token 14 | `StreetName` | 是 | ✅ |
| `StreetNamePostType` (D01-FIRST-ST) | `ST` | `[[97, 99]]` | `ST` @token 15 | `StreetNamePostType` | 是 | ✅ |
| `IntersectionSeparator` (D01-SEP) | `&` | `[[100, 101]]` | `&` @token 16 | `IntersectionSeparator` | 是 | ✅ |
| `StreetName` (D01-SECOND-MAIN) | `MAIN` | `[[102, 106]]` | `MAIN` @token 17 | `StreetName` | 是 | ✅ |
| `StreetName` (D01-SECOND-TRAIL-N) | `N` | `[[107, 108]]` | `N` @token 18 | `StreetName` | 是 | ✅ |
| `StreetNamePostType` (D01-SECOND-ST) | `ST` | `[[109, 111]]` | `ST` @token 19 | `StreetNamePostType` | 是 | ✅ |
| `OccupancyType` (D01-UNIT) | `UNIT` | `[[112, 116]]` | `UNIT` @token 20 | `OccupancyType` | 是 | ✅ |
| `OccupancyIdentifier` (D01-5B) | `5B` | `[[117, 119]]` | `5B` @token 21 | `OccupancyIdentifier` | 是 | ✅ |

**源证据规则**

- `direction_from_first_street`：✅ 满足
  - 证据：`{"passed": true, "direction_claim_id": "D01-PRE-N", "direction_token_index": 13, "direction_label": "StreetNamePreDirectional", "direction_source_spans": [[90, 91]], "first_street_claim_id": "D01-FIRST-MAIN", "first_street_token_index": 14, "first_street_label": "StreetName", "direction_immediately_precedes_first_street": true, "homographic_street_twice_distinct_sources": true, "post_intersection_token_index": 17, "intersection_separator_token_index": 16, "post_field_after_separator": true}`
- `post_intersection_field_lower_half`：✅ 满足
  - 证据：`{"passed": true, "post_intersection_claim_id": "D01-SECOND-MAIN", "geometry": {"span": [102, 106], "byte_start": 102, "byte_length_total": 120, "byte_fraction": 0.85, "line_index": 4, "physical_line_count": 5, "lower_half_by_line": true, "lower_half_by_byte_midpoint": true}, "matched_token_index": 17, "matched_token_label": "StreetName"}`

**候选 `C01-DEL-STRAY` — 按普通校对单删除行首 N（扫描号 N 与地址 N 同删）**

- 裁定：❌ 字段来源不符，驳回；理由：清理结果无法逐字段复现经人确认的真实字样及其原区间
- 适用授权：`G01-SCAN-N, G01-DIRN`；删除区间：`[[82, 83], [90, 91]]`
- 清理后文本（候选产出）：

```text
GSB1109 SCAN SHEET 60168
BATCH 116 DATE 2026-12-08
OPERATOR GUO CHECKED FORM
SCAN-7-4412
 MAIN ST & MAIN N ST UNIT 5B
```

- `usaddress.parse` 逐 token 标签：

| token | parse 标签 | 来源原区间 | 保留原字节(hex) |
| --- | --- | --- | --- |
| `GSB1109` | `AddressNumber` | [0, 7] | `47 53 42 31 31 30 39` |
| `SCAN` | `SubaddressType` | [8, 12] | `53 43 41 4E` |
| `SHEET` | `SubaddressType` | [13, 18] | `53 48 45 45 54` |
| `60168` | `SubaddressIdentifier` | [19, 24] | `36 30 31 36 38` |
| `BATCH` | `SubaddressType` | [25, 30] | `42 41 54 43 48` |
| `116` | `SubaddressIdentifier` | [31, 34] | `31 31 36` |
| `DATE` | `Recipient` | [35, 39] | `44 41 54 45` |
| `2026-12-08` | `Recipient` | [40, 50] | `32 30 32 36 2D 31 32 2D 30 38` |
| `OPERATOR` | `Recipient` | [51, 59] | `4F 50 45 52 41 54 4F 52` |
| `GUO` | `Recipient` | [60, 63] | `47 55 4F` |
| `CHECKED` | `Recipient` | [64, 71] | `43 48 45 43 4B 45 44` |
| `FORM` | `Recipient` | [72, 76] | `46 4F 52 4D` |
| `SCAN-7-4412` | `AddressNumber` | [77, 82], [83, 89] | `53 43 41 4E 2D 37 2D 34 34 31 32` |
| `MAIN` | `StreetName` | [92, 96] | `4D 41 49 4E` |
| `ST` | `StreetNamePostType` | [97, 99] | `53 54` |
| `&` | `IntersectionSeparator` | [100, 101] | `26` |
| `MAIN` | `StreetName` | [102, 106] | `4D 41 49 4E` |
| `N` | `StreetName` | [107, 108] | `4E` |
| `ST` | `StreetNamePostType` | [109, 111] | `53 54` |
| `UNIT` | `OccupancyType` | [112, 116] | `55 4E 49 54` |
| `5B` | `OccupancyIdentifier` | [117, 119] | `35 42` |

- 全文 `usaddress.tag` 抛出 `RepeatedLabelError`（噪声行导致重复标签），裁定以 `parse` 的 token→标签对齐与来源映射为准。
- 地址行 `usaddress.tag`（`intersection_line`）：类型 `Intersection`；标签 `{"StreetName": "MAIN", "StreetNamePostType": "ST", "IntersectionSeparator": "&", "SecondStreetName": "MAIN N", "SecondStreetNamePostType": "ST", "OccupancyType": "UNIT", "OccupancyIdentifier": "5B"}`

**经人确认字段对账（逐字段保留真实来源）**

| 确认字段 | 期望字样 | 必须来源区间 | 匹配 token | 标签 | 来源精确 | 结论 |
| --- | --- | --- | --- | --- | --- | --- |
| `StreetNamePreDirectional` (D01-PRE-N) | `N` | `[[90, 91]]` | — | — | — | ❌ 未在候选产出中找到同来源字段 |
| `StreetName` (D01-FIRST-MAIN) | `MAIN` | `[[92, 96]]` | `MAIN` @token 13 | `StreetName` | 是 | ✅ |
| `StreetNamePostType` (D01-FIRST-ST) | `ST` | `[[97, 99]]` | `ST` @token 14 | `StreetNamePostType` | 是 | ✅ |
| `IntersectionSeparator` (D01-SEP) | `&` | `[[100, 101]]` | `&` @token 15 | `IntersectionSeparator` | 是 | ✅ |
| `StreetName` (D01-SECOND-MAIN) | `MAIN` | `[[102, 106]]` | `MAIN` @token 16 | `StreetName` | 是 | ✅ |
| `StreetName` (D01-SECOND-TRAIL-N) | `N` | `[[107, 108]]` | `N` @token 17 | `StreetName` | 是 | ✅ |
| `StreetNamePostType` (D01-SECOND-ST) | `ST` | `[[109, 111]]` | `ST` @token 18 | `StreetNamePostType` | 是 | ✅ |
| `OccupancyType` (D01-UNIT) | `UNIT` | `[[112, 116]]` | `UNIT` @token 19 | `OccupancyType` | 是 | ✅ |
| `OccupancyIdentifier` (D01-5B) | `5B` | `[[117, 119]]` | `5B` @token 20 | `OccupancyIdentifier` | 是 | ✅ |

**源证据规则**

- `direction_from_first_street`：❌ 不满足
  - 证据：`{"passed": false, "direction_claim_id": "D01-PRE-N", "direction_token_index": null, "direction_label": null, "direction_source_spans": null, "first_street_claim_id": "D01-FIRST-MAIN", "first_street_token_index": 13, "first_street_label": "StreetName", "direction_immediately_precedes_first_street": false, "homographic_street_twice_distinct_sources": true, "post_intersection_token_index": 16, "intersection_separator_token_index": 15, "post_field_after_separator": true}`
- `post_intersection_field_lower_half`：✅ 满足
  - 证据：`{"passed": true, "post_intersection_claim_id": "D01-SECOND-MAIN", "geometry": {"span": [102, 106], "byte_start": 102, "byte_length_total": 120, "byte_fraction": 0.85, "line_index": 4, "physical_line_count": 5, "lower_half_by_line": true, "lower_half_by_byte_midpoint": true}, "matched_token_index": 16, "matched_token_label": "StreetName"}`


### WO-60168-02 — 双 N 合成贴标 · 同显示异来源 · 交叉口字段在纸条上半（场景 B）

- 场景：`twin_upper_half_not_confirmed`；工单费用：`200 fen`；原始字节：`raw/WO-60168-02.bin`（179 字节）
- SHA-256：`83a96c04010ed117cbecc9a429b868e1097c702babbcee6a1d1c1b14368f98c1`（与清单一致：True）
- 版面：物理行 7，地址行索引 1，地址行 `N MAIN ST & MAIN N ST UNIT 5B`

**N 字节清点（偏移即原字节位置；词内 N 与候选目标 N 分开）**

| 原偏移 | 分类 | 上下文字节(可打印) |
| --- | --- | --- |
| 3 | word_internal_or_label | `SCAN-N7-44` |
| 5 | grant:G02-SCAN-N | `SCAN-N7-4412` |
| 13 | grant:G02-DIRN; claim:D02-PRE-N | `-4412\nN MAIN ` |
| 18 | claim:D02-FIRST-MAIN | `\nN MAIN ST & ` |
| 28 | claim:D02-SECOND-MAIN | ` & MAIN N ST ` |
| 30 | claim:D02-SECOND-TRAIL-N | ` MAIN N ST UN` |
| 36 | claim:D02-UNIT | `N ST UNIT 5B\n` |
| 54 | word_internal_or_label | `09 SCAN SHEET` |

**授权区间校验**

- `G02-SCAN-N` 区间 `[5,6)` 费用 `200`：UTF-8 边界有效，可执行。
- `G02-DIRN` 区间 `[13,14)` 费用 `40`：UTF-8 边界有效，可执行。

**候选 `C02-KEEP-DIR` — 保留行首 N 作为第一条街方向词；只删除扫描号里的 N**

- 裁定：⛔ 证据不足，不予确认；理由：字段来源一致，但源证据未同时满足：post_intersection_field_lower_half
- 适用授权：`G02-SCAN-N`；删除区间：`[[5, 6]]`
- 清理后文本（候选产出）：

```text
SCAN-7-4412
N MAIN ST & MAIN N ST UNIT 5B
GSB1109 SCAN SHEET 60168
BATCH 116 DATE 2026-12-08
OPERATOR GUO CHECKED FORM
RECEIVED 2026-12-08 STAMP 60168
KEEP THIS SLIP FOR RECORDS
```

- `usaddress.parse` 逐 token 标签：

| token | parse 标签 | 来源原区间 | 保留原字节(hex) |
| --- | --- | --- | --- |
| `SCAN-7-4412` | `AddressNumber` | [0, 5], [6, 12] | `53 43 41 4E 2D 37 2D 34 34 31 32` |
| `N` | `StreetNamePreDirectional` | [13, 14] | `4E` |
| `MAIN` | `StreetName` | [15, 19] | `4D 41 49 4E` |
| `ST` | `StreetNamePostType` | [20, 22] | `53 54` |
| `&` | `IntersectionSeparator` | [23, 24] | `26` |
| `MAIN` | `StreetName` | [25, 29] | `4D 41 49 4E` |
| `N` | `StreetName` | [30, 31] | `4E` |
| `ST` | `StreetNamePostType` | [32, 34] | `53 54` |
| `UNIT` | `OccupancyType` | [35, 39] | `55 4E 49 54` |
| `5B` | `OccupancyIdentifier` | [40, 42] | `35 42` |
| `GSB1109` | `OccupancyIdentifier` | [43, 50] | `47 53 42 31 31 30 39` |
| `SCAN` | `SubaddressType` | [51, 55] | `53 43 41 4E` |
| `SHEET` | `SubaddressType` | [56, 61] | `53 48 45 45 54` |
| `60168` | `SubaddressIdentifier` | [62, 67] | `36 30 31 36 38` |
| `BATCH` | `SubaddressType` | [68, 73] | `42 41 54 43 48` |
| `116` | `SubaddressIdentifier` | [74, 77] | `31 31 36` |
| `DATE` | `Recipient` | [78, 82] | `44 41 54 45` |
| `2026-12-08` | `Recipient` | [83, 93] | `32 30 32 36 2D 31 32 2D 30 38` |
| `OPERATOR` | `Recipient` | [94, 102] | `4F 50 45 52 41 54 4F 52` |
| `GUO` | `Recipient` | [103, 106] | `47 55 4F` |
| `CHECKED` | `Recipient` | [107, 114] | `43 48 45 43 4B 45 44` |
| `FORM` | `Recipient` | [115, 119] | `46 4F 52 4D` |
| `RECEIVED` | `Recipient` | [120, 128] | `52 45 43 45 49 56 45 44` |
| `2026-12-08` | `Recipient` | [129, 139] | `32 30 32 36 2D 31 32 2D 30 38` |
| `STAMP` | `Recipient` | [140, 145] | `53 54 41 4D 50` |
| `60168` | `Recipient` | [146, 151] | `36 30 31 36 38` |
| `KEEP` | `Recipient` | [152, 156] | `4B 45 45 50` |
| `THIS` | `Recipient` | [157, 161] | `54 48 49 53` |
| `SLIP` | `Recipient` | [162, 166] | `53 4C 49 50` |
| `FOR` | `Recipient` | [167, 170] | `46 4F 52` |
| `RECORDS` | `Recipient` | [171, 178] | `52 45 43 4F 52 44 53` |

- 全文 `usaddress.tag` 抛出 `RepeatedLabelError`（噪声行导致重复标签），裁定以 `parse` 的 token→标签对齐与来源映射为准。
- 地址行 `usaddress.tag`（`intersection_line`）：类型 `Intersection`；标签 `{"StreetNamePreDirectional": "N", "StreetName": "MAIN", "StreetNamePostType": "ST", "IntersectionSeparator": "&", "SecondStreetName": "MAIN N", "SecondStreetNamePostType": "ST", "OccupancyType": "UNIT", "OccupancyIdentifier": "5B"}`

**经人确认字段对账（逐字段保留真实来源）**

| 确认字段 | 期望字样 | 必须来源区间 | 匹配 token | 标签 | 来源精确 | 结论 |
| --- | --- | --- | --- | --- | --- | --- |
| `StreetNamePreDirectional` (D02-PRE-N) | `N` | `[[13, 14]]` | `N` @token 1 | `StreetNamePreDirectional` | 是 | ✅ |
| `StreetName` (D02-FIRST-MAIN) | `MAIN` | `[[15, 19]]` | `MAIN` @token 2 | `StreetName` | 是 | ✅ |
| `StreetNamePostType` (D02-FIRST-ST) | `ST` | `[[20, 22]]` | `ST` @token 3 | `StreetNamePostType` | 是 | ✅ |
| `IntersectionSeparator` (D02-SEP) | `&` | `[[23, 24]]` | `&` @token 4 | `IntersectionSeparator` | 是 | ✅ |
| `StreetName` (D02-SECOND-MAIN) | `MAIN` | `[[25, 29]]` | `MAIN` @token 5 | `StreetName` | 是 | ✅ |
| `StreetName` (D02-SECOND-TRAIL-N) | `N` | `[[30, 31]]` | `N` @token 6 | `StreetName` | 是 | ✅ |
| `StreetNamePostType` (D02-SECOND-ST) | `ST` | `[[32, 34]]` | `ST` @token 7 | `StreetNamePostType` | 是 | ✅ |
| `OccupancyType` (D02-UNIT) | `UNIT` | `[[35, 39]]` | `UNIT` @token 8 | `OccupancyType` | 是 | ✅ |
| `OccupancyIdentifier` (D02-5B) | `5B` | `[[40, 42]]` | `5B` @token 9 | `OccupancyIdentifier` | 是 | ✅ |

**源证据规则**

- `direction_from_first_street`：✅ 满足
  - 证据：`{"passed": true, "direction_claim_id": "D02-PRE-N", "direction_token_index": 1, "direction_label": "StreetNamePreDirectional", "direction_source_spans": [[13, 14]], "first_street_claim_id": "D02-FIRST-MAIN", "first_street_token_index": 2, "first_street_label": "StreetName", "direction_immediately_precedes_first_street": true, "homographic_street_twice_distinct_sources": true, "post_intersection_token_index": 5, "intersection_separator_token_index": 4, "post_field_after_separator": true}`
- `post_intersection_field_lower_half`：❌ 不满足
  - 证据：`{"passed": false, "post_intersection_claim_id": "D02-SECOND-MAIN", "geometry": {"span": [25, 29], "byte_start": 25, "byte_length_total": 179, "byte_fraction": 0.1397, "line_index": 1, "physical_line_count": 7, "lower_half_by_line": false, "lower_half_by_byte_midpoint": false}, "matched_token_index": 5, "matched_token_label": "StreetName"}`

**候选 `C02-DEL-STRAY` — 按普通校对单删除行首 N（扫描号 N 与地址 N 同删）**

- 裁定：❌ 字段来源不符，驳回；理由：清理结果无法逐字段复现经人确认的真实字样及其原区间
- 适用授权：`G02-SCAN-N, G02-DIRN`；删除区间：`[[5, 6], [13, 14]]`
- 清理后文本（候选产出）：

```text
SCAN-7-4412
 MAIN ST & MAIN N ST UNIT 5B
GSB1109 SCAN SHEET 60168
BATCH 116 DATE 2026-12-08
OPERATOR GUO CHECKED FORM
RECEIVED 2026-12-08 STAMP 60168
KEEP THIS SLIP FOR RECORDS
```

- `usaddress.parse` 逐 token 标签：

| token | parse 标签 | 来源原区间 | 保留原字节(hex) |
| --- | --- | --- | --- |
| `SCAN-7-4412` | `AddressNumber` | [0, 5], [6, 12] | `53 43 41 4E 2D 37 2D 34 34 31 32` |
| `MAIN` | `StreetName` | [15, 19] | `4D 41 49 4E` |
| `ST` | `StreetNamePostType` | [20, 22] | `53 54` |
| `&` | `IntersectionSeparator` | [23, 24] | `26` |
| `MAIN` | `StreetName` | [25, 29] | `4D 41 49 4E` |
| `N` | `StreetName` | [30, 31] | `4E` |
| `ST` | `StreetNamePostType` | [32, 34] | `53 54` |
| `UNIT` | `OccupancyType` | [35, 39] | `55 4E 49 54` |
| `5B` | `OccupancyIdentifier` | [40, 42] | `35 42` |
| `GSB1109` | `OccupancyIdentifier` | [43, 50] | `47 53 42 31 31 30 39` |
| `SCAN` | `SubaddressType` | [51, 55] | `53 43 41 4E` |
| `SHEET` | `SubaddressType` | [56, 61] | `53 48 45 45 54` |
| `60168` | `SubaddressIdentifier` | [62, 67] | `36 30 31 36 38` |
| `BATCH` | `SubaddressType` | [68, 73] | `42 41 54 43 48` |
| `116` | `SubaddressIdentifier` | [74, 77] | `31 31 36` |
| `DATE` | `Recipient` | [78, 82] | `44 41 54 45` |
| `2026-12-08` | `Recipient` | [83, 93] | `32 30 32 36 2D 31 32 2D 30 38` |
| `OPERATOR` | `Recipient` | [94, 102] | `4F 50 45 52 41 54 4F 52` |
| `GUO` | `Recipient` | [103, 106] | `47 55 4F` |
| `CHECKED` | `Recipient` | [107, 114] | `43 48 45 43 4B 45 44` |
| `FORM` | `Recipient` | [115, 119] | `46 4F 52 4D` |
| `RECEIVED` | `Recipient` | [120, 128] | `52 45 43 45 49 56 45 44` |
| `2026-12-08` | `Recipient` | [129, 139] | `32 30 32 36 2D 31 32 2D 30 38` |
| `STAMP` | `Recipient` | [140, 145] | `53 54 41 4D 50` |
| `60168` | `Recipient` | [146, 151] | `36 30 31 36 38` |
| `KEEP` | `Recipient` | [152, 156] | `4B 45 45 50` |
| `THIS` | `Recipient` | [157, 161] | `54 48 49 53` |
| `SLIP` | `Recipient` | [162, 166] | `53 4C 49 50` |
| `FOR` | `Recipient` | [167, 170] | `46 4F 52` |
| `RECORDS` | `Recipient` | [171, 178] | `52 45 43 4F 52 44 53` |

- 全文 `usaddress.tag` 抛出 `RepeatedLabelError`（噪声行导致重复标签），裁定以 `parse` 的 token→标签对齐与来源映射为准。
- 地址行 `usaddress.tag`（`intersection_line`）：类型 `Intersection`；标签 `{"StreetName": "MAIN", "StreetNamePostType": "ST", "IntersectionSeparator": "&", "SecondStreetName": "MAIN N", "SecondStreetNamePostType": "ST", "OccupancyType": "UNIT", "OccupancyIdentifier": "5B"}`

**经人确认字段对账（逐字段保留真实来源）**

| 确认字段 | 期望字样 | 必须来源区间 | 匹配 token | 标签 | 来源精确 | 结论 |
| --- | --- | --- | --- | --- | --- | --- |
| `StreetNamePreDirectional` (D02-PRE-N) | `N` | `[[13, 14]]` | — | — | — | ❌ 未在候选产出中找到同来源字段 |
| `StreetName` (D02-FIRST-MAIN) | `MAIN` | `[[15, 19]]` | `MAIN` @token 1 | `StreetName` | 是 | ✅ |
| `StreetNamePostType` (D02-FIRST-ST) | `ST` | `[[20, 22]]` | `ST` @token 2 | `StreetNamePostType` | 是 | ✅ |
| `IntersectionSeparator` (D02-SEP) | `&` | `[[23, 24]]` | `&` @token 3 | `IntersectionSeparator` | 是 | ✅ |
| `StreetName` (D02-SECOND-MAIN) | `MAIN` | `[[25, 29]]` | `MAIN` @token 4 | `StreetName` | 是 | ✅ |
| `StreetName` (D02-SECOND-TRAIL-N) | `N` | `[[30, 31]]` | `N` @token 5 | `StreetName` | 是 | ✅ |
| `StreetNamePostType` (D02-SECOND-ST) | `ST` | `[[32, 34]]` | `ST` @token 6 | `StreetNamePostType` | 是 | ✅ |
| `OccupancyType` (D02-UNIT) | `UNIT` | `[[35, 39]]` | `UNIT` @token 7 | `OccupancyType` | 是 | ✅ |
| `OccupancyIdentifier` (D02-5B) | `5B` | `[[40, 42]]` | `5B` @token 8 | `OccupancyIdentifier` | 是 | ✅ |

**源证据规则**

- `direction_from_first_street`：❌ 不满足
  - 证据：`{"passed": false, "direction_claim_id": "D02-PRE-N", "direction_token_index": null, "direction_label": null, "direction_source_spans": null, "first_street_claim_id": "D02-FIRST-MAIN", "first_street_token_index": 1, "first_street_label": "StreetName", "direction_immediately_precedes_first_street": false, "homographic_street_twice_distinct_sources": true, "post_intersection_token_index": 4, "intersection_separator_token_index": 3, "post_field_after_separator": true}`
- `post_intersection_field_lower_half`：❌ 不满足
  - 证据：`{"passed": false, "post_intersection_claim_id": "D02-SECOND-MAIN", "geometry": {"span": [25, 29], "byte_start": 25, "byte_length_total": 179, "byte_fraction": 0.1397, "line_index": 1, "physical_line_count": 7, "lower_half_by_line": false, "lower_half_by_byte_midpoint": false}, "matched_token_index": 4, "matched_token_label": "StreetName"}`


### WO-60168-03 — 删除分隔符后两段拼成新词 OAKLAND

- 场景：`merge_into_new_word`；工单费用：`150 fen`；原始字节：`raw/WO-60168-03.bin`（13 字节）
- SHA-256：`e3c137796e1d5fbb375fb46f806a1466df8f966368b302e0ea7c696a64c703f4`（与清单一致：True）
- 版面：物理行 1，地址行索引 0，地址行 `OAK-LAND AVE`

**N 字节清点（偏移即原字节位置；词内 N 与候选目标 N 分开）**

| 原偏移 | 分类 | 上下文字节(可打印) |
| --- | --- | --- |
| 6 | claim:D03-OAKLAND | `OAK-LAND AVE\n` |

**授权区间校验**

- `G03-MERGE` 区间 `[3,4)` 费用 `150`：UTF-8 边界有效，可执行。

**候选 `C03-MERGE` — 删除连字符，分段保留 OAK/LAND 原字节并入账 OAKLAND**

- 裁定：✅ 可入账；理由：全部经确认字段可由候选清理结果按原区间逐段重建
- 适用授权：`G03-MERGE`；删除区间：`[[3, 4]]`
- 清理后文本（候选产出）：

```text
OAKLAND AVE
```

- `usaddress.parse` 逐 token 标签：

| token | parse 标签 | 来源原区间 | 保留原字节(hex) |
| --- | --- | --- | --- |
| `OAKLAND` | `StreetName` | [0, 3], [4, 8] | `4F 41 4B 4C 41 4E 44` |
| `AVE` | `StreetNamePostType` | [9, 12] | `41 56 45` |

- 全文 `usaddress.tag`：类型 `Ambiguous`；标签 `{"StreetName": "OAKLAND", "StreetNamePostType": "AVE\n"}`
- 地址行 `usaddress.tag`（`whole_cleaned_text`）：类型 `Ambiguous`；标签 `{"StreetName": "OAKLAND", "StreetNamePostType": "AVE"}`

**经人确认字段对账（逐字段保留真实来源）**

| 确认字段 | 期望字样 | 必须来源区间 | 匹配 token | 标签 | 来源精确 | 结论 |
| --- | --- | --- | --- | --- | --- | --- |
| `StreetName` (D03-OAKLAND) | `OAKLAND` | `[[0, 3], [4, 8]]` | `OAKLAND` @token 0 | `StreetName` | 是 | ✅ |
| `StreetNamePostType` (D03-AVE) | `AVE` | `[[9, 12]]` | `AVE` @token 1 | `StreetNamePostType` | 是 | ✅ |


### WO-60168-04 — 授权区间切进 UTF-8 半字符的边界告警

- 场景：`half_utf8_character_boundary`；工单费用：`80 fen`；原始字节：`raw/WO-60168-04.bin`（52 字节）
- SHA-256：`a450c51a46cc391480499c5556be6676451dccfe5a5fbb209c4558f2a346ec25`（与清单一致：True）
- 版面：物理行 1，地址行索引 None，地址行 ``

**N 字节清点（偏移即原字节位置；词内 N 与候选目标 N 分开）**

| 原偏移 | 分类 | 上下文字节(可打印) |
| --- | --- | --- |

**授权区间校验**

- 🚫 `G04-CUT` 区间 `[42,43)` 费用 `80`：**原偏移 43 切进字符 '加' (U+52A0, 字节区间 [42,45), UTF-8 字节 E5 8A A0)**

**候选 `C04-CUT` — 按 G04-CUT 删除（预期被半字符边界守卫拦截）**

- 裁定：🚫 半字符边界拦截；理由：候选引用的删除区间切进 UTF-8 多字节字符，引擎拒绝应用，原字节保持不动
- 适用授权：`G04-CUT`；删除区间：`[[42, 43]]`
- 边界告警：`原偏移 43 切进字符 '加' (U+52A0, 字节区间 [42,45), UTF-8 字节 E5 8A A0)`


## 同显示结果 / 不同来源分组

显示字符串相同不代表来源相同；每个成员保留工单 SHA-256 与候选 ID，禁止按显示合并入账。

- 显示 `N MAIN ST & MAIN N ST UNIT 5B`（display sha `2229f73ffd667728`）：2 个候选，2 个不同原始来源
  - `C01-KEEP-DIR` @ `WO-60168-01` [✅ 确认可入账] 来源 sha `0d952a5860cedcf3`
  - `C02-KEEP-DIR` @ `WO-60168-02` [⛔ 证据不足，不予确认] 来源 sha `83a96c04010ed117`
- 显示 `MAIN ST & MAIN N ST UNIT 5B`（display sha `d80d511ea079c4be`）：2 个候选，2 个不同原始来源
  - `C01-DEL-STRAY` @ `WO-60168-01` [❌ 字段来源不符，驳回] 来源 sha `0d952a5860cedcf3`
  - `C02-DEL-STRAY` @ `WO-60168-02` [❌ 字段来源不符，驳回] 来源 sha `83a96c04010ed117`
- 显示 `OAKLAND AVE`（display sha `acfb13582b4a06f5`）：1 个候选，1 个不同原始来源
  - `C03-MERGE` @ `WO-60168-03` [✅ 可入账] 来源 sha `e3c137796e1d5fbb`

## 费用台账与费用互换实验

**按授权删除笔（grant）的费用分组 — 原始台账**

| 费用(分) | 来源 grant / 工单 / 场景 |
| --- | --- |
| 40 | `G01-DIRN` @ `WO-60168-01` (twin_lower_half_confirmed)<br>`G02-DIRN` @ `WO-60168-02` (twin_upper_half_not_confirmed) |
| 80 | `G04-CUT` @ `WO-60168-04` (half_utf8_character_boundary) |
| 150 | `G03-MERGE` @ `WO-60168-03` (merge_into_new_word) |
| 200 | `G01-SCAN-N` @ `WO-60168-01` (twin_lower_half_confirmed)<br>`G02-SCAN-N` @ `WO-60168-02` (twin_upper_half_not_confirmed) |

**费用互换实验（仅内存台账，不改清单/原字节）**

**互换 `SWAP-TWINS`：同显示双场景的两笔扫描号删除互换（原费均为 200 分）**

交换 `G01-SCAN-N` 与 `G02-SCAN-N` 的费用。

| grant | 工单 | 原费用 | 互换后费用 |
| --- | --- | --- | --- |
| `G01-SCAN-N` | `WO-60168-01` | 200 | 200 |
| `G01-DIRN` | `WO-60168-01` | 40 | 40 |
| `G02-SCAN-N` | `WO-60168-02` | 200 | 200 |
| `G02-DIRN` | `WO-60168-02` | 40 | 40 |
| `G03-MERGE` | `WO-60168-03` | 150 | 150 |
| `G04-CUT` | `WO-60168-04` | 80 | 80 |

| 费用(分) | 互换后来源 grant / 工单 / 场景 |
| --- | --- |
| 40 | `G01-DIRN` @ `WO-60168-01` (twin_lower_half_confirmed)<br>`G02-DIRN` @ `WO-60168-02` (twin_upper_half_not_confirmed) |
| 80 | `G04-CUT` @ `WO-60168-04` (half_utf8_character_boundary) |
| 150 | `G03-MERGE` @ `WO-60168-03` (merge_into_new_word) |
| 200 | `G01-SCAN-N` @ `WO-60168-01` (twin_lower_half_confirmed)<br>`G02-SCAN-N` @ `WO-60168-02` (twin_upper_half_not_confirmed) |

**互换 `SWAP-CROSS`：确认候选的扫描号删除与拼词删除互换费用（200↔150 分）**

交换 `G01-SCAN-N` 与 `G03-MERGE` 的费用。

| grant | 工单 | 原费用 | 互换后费用 |
| --- | --- | --- | --- |
| `G01-SCAN-N` | `WO-60168-01` | 200 | 150 |
| `G01-DIRN` | `WO-60168-01` | 40 | 40 |
| `G02-SCAN-N` | `WO-60168-02` | 200 | 200 |
| `G02-DIRN` | `WO-60168-02` | 40 | 40 |
| `G03-MERGE` | `WO-60168-03` | 150 | 200 |
| `G04-CUT` | `WO-60168-04` | 80 | 80 |

| 费用(分) | 互换后来源 grant / 工单 / 场景 |
| --- | --- |
| 40 | `G01-DIRN` @ `WO-60168-01` (twin_lower_half_confirmed)<br>`G02-DIRN` @ `WO-60168-02` (twin_upper_half_not_confirmed) |
| 80 | `G04-CUT` @ `WO-60168-04` (half_utf8_character_boundary) |
| 150 | `G01-SCAN-N` @ `WO-60168-01` (twin_lower_half_confirmed) |
| 200 | `G02-SCAN-N` @ `WO-60168-02` (twin_upper_half_not_confirmed)<br>`G03-MERGE` @ `WO-60168-03` (merge_into_new_word) |

裁定只依据字节来源与解析证据：无论哪一笔费用被交换，`C01-KEEP-DIR` 仍唯一确认，`C02-KEEP-DIR` 仍因上半版面被否。原始台账中确认笔 `G01-SCAN-N`（200 分）存在另一笔同费且同显示的来源 `G02-SCAN-N` @ `WO-60168-02`；SWAP-TWINS 交换的正是这两笔，二者原费相同（均 200 分），费用数值不变但费用↔来源记录被交换，裁定不变。SWAP-CROSS 把确认笔与拼词笔互换（200↔150）后，`G01-SCAN-N` 落入 150 分组（组内无其他来源），而 200 分组同时包含同显示异源的 `G02-SCAN-N`（证据不支持确认）与拼词笔 `G03-MERGE`。

## NBSP 顺口输出验证

- 目的：费用互换对 A：G01-SCAN-N / WO-60168-01 确认候选输出（与 WO-60168-02 同显示）
  - 关联候选：`C01-KEEP-DIR, C02-KEEP-DIR`
  - 普通空格输出：`N MAIN ST & MAIN N ST UNIT 5B`
  - NBSP 输出：`N MAIN ST & MAIN N ST UNIT 5B`（NBSP UTF-8 hex `4E C2 A0 4D 41 49 4E C2 A0 53 54 C2 A0 26 C2 A0 4D 41 49 4E C2 A0 4E C2 A0 53 54 C2 A0 55 4E 49 54 C2 A0 35 42`）
  - 标签序列一致：**True**；space 标签 `['StreetNamePreDirectional', 'StreetName', 'StreetNamePostType', 'IntersectionSeparator', 'StreetName', 'StreetName', 'StreetNamePostType', 'OccupancyType', 'OccupancyIdentifier']`
  - NBSP 标签 `['StreetNamePreDirectional', 'StreetName', 'StreetNamePostType', 'IntersectionSeparator', 'StreetName', 'StreetName', 'StreetNamePostType', 'OccupancyType', 'OccupancyIdentifier']`
  - 结论：NBSP(U+00A0, UTF-8 C2 A0) 被 usaddress 的 Unicode 空白规则视为分词空白，两种空白编码得到完全相同的标签序列
- 目的：费用互换对 B：G03-MERGE / WO-60168-03 拼词输出
  - 关联候选：`C03-MERGE`
  - 普通空格输出：`OAKLAND AVE`
  - NBSP 输出：`OAKLAND AVE`（NBSP UTF-8 hex `4F 41 4B 4C 41 4E 44 C2 A0 41 56 45`）
  - 标签序列一致：**True**；space 标签 `['StreetName', 'StreetNamePostType']`
  - NBSP 标签 `['StreetName', 'StreetNamePostType']`
  - 结论：NBSP(U+00A0, UTF-8 C2 A0) 被 usaddress 的 Unicode 空白规则视为分词空白，两种空白编码得到完全相同的标签序列

## UTF-8 半字符授权告警

- 原偏移 **43**（端点 `end`，授权区间 `[42, 43]`）切进字符 `加` (U+52A0)，其原字节区间 `[42, 45]`，UTF-8 字节 `E5 8A A0`。
  - 处理：`C04-CUT` 标记 `BLOCKED_HALF_CHAR_BOUNDARY`，不产生清理文本、不调用入账；`gsb60168/data/raw/WO-60168-04.bin` 哈希前后不变。

## 复现方式

```bash
# 重新生成合成工单与原始字节（会重写 data/，内容由构造器确定性产出）
.venv/bin/python -m gsb60168.fixtures
# 运行裁定，写出 out/adjudication_report.json 与本报告
.venv/bin/python -m gsb60168.cli
# 聚焦测试
.venv/bin/python -m pytest tests/test_gsb60168.py -v
```

## 交付物

- 输入清单：`gsb60168/data/work_orders.json`
- 原始字节：`gsb60168/data/raw/WO-60168-0{1,2,3,4}.bin`（只读权威副本）
- 结构化结果：`gsb60168/out/adjudication_report.json`
- 本报告：`gsb60168/out/adjudication_report.md`
- 测试：`tests/test_gsb60168.py`

