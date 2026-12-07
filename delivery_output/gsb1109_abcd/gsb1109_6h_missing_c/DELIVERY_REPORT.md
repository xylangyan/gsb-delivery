# GRIB 原场分册交接报告 — gsb1109-abcd-6h_missing_c

- 生成时间：2026-12-08T03:37:33　|　grib_delivery 1.0.0　|　cfgrib 0.9.15.1　|　ecCodes 2.50.0　|　Python 3.12.13
- 处理族（全部原场一致）：参数 260074 `prmsl`；网格 `regular_ll Nx=360 Ny=181 Ni=360 Nj=181 iDirectionIncrementInDegrees=1 jDirectionIncrementInDegrees=1 longitudeOfFirstGridPointInDegrees=0 latitudeOfFirstGridPointInDegrees=90 longitudeOfLastGridPointInDegrees=359 latitudeOfLastGridPointInDegrees=-90`；层 `meanSea=0`；时间字段 time+step（stepType=instant）

## 交付结论

满足两台读取约束的**最少册数：3 册**。

| 册号 | 册文件 | 装入的来源组 | 原消息数 |
| --- | --- | --- | --- |
| 册 1 | `vol-01_A.grib` | `A` | 2 |
| 册 2 | `vol-02_B.grib` | `B` | 2 |
| 册 3 | `vol-03_C-D.grib` | `C`, `D` | 2 |

## 每册各坐标对应的原消息号

坐标按 cfgrib 读端的 `time`（预报起点）与 `step`（步长，小时）原坐标给出；`valid_time = time + step` 与 cfgrib 生成的坐标一致。「原消息号」是该消息在来源 GRIB 文件中的 1-based 序号。

### 册 1 `vol-01_A.grib`（组：A）

| time（预报起点） | step（步长） | valid_time（有效时刻） | 原消息号 | 来源文件 | 组 | 全缺测原场 | sha256 前12 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 2026-01-01T00:00:00 | 0h | 2026-01-01T00:00:00 | **#1** | `received_6h_missing_c.grib` | `A` | 否 | `f9f501fab0e3` |
| 2026-01-01T06:00:00 | 0h | 2026-01-01T06:00:00 | **#2** | `received_6h_missing_c.grib` | `A` | 否 | `6a44e3311191` |

读端轴：time 轴 ['2026-01-01T00:00:00', '2026-01-01T06:00:00']（单值=False）；step 轴 ['0h']（单值=True）；valid_time 维 ['time']。

### 册 2 `vol-02_B.grib`（组：B）

| time（预报起点） | step（步长） | valid_time（有效时刻） | 原消息号 | 来源文件 | 组 | 全缺测原场 | sha256 前12 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 2026-01-01T06:00:00 | 0h | 2026-01-01T06:00:00 | **#3** | `received_6h_missing_c.grib` | `B` | 否 | `2b6a1e696961` |
| 2026-01-01T06:00:00 | 6h | 2026-01-01T12:00:00 | **#4** | `received_6h_missing_c.grib` | `B` | 否 | `abc453dda74f` |

读端轴：time 轴 ['2026-01-01T06:00:00']（单值=True）；step 轴 ['0h', '6h']（单值=False）；valid_time 维 ['step']。

### 册 3 `vol-03_C-D.grib`（组：C, D）

| time（预报起点） | step（步长） | valid_time（有效时刻） | 原消息号 | 来源文件 | 组 | 全缺测原场 | sha256 前12 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 2026-01-01T00:00:00 | 0h | 2026-01-01T00:00:00 | **#6** | `received_6h_missing_c.grib` | `D` | 否 | `87e34a2b15f3` |
| 2026-01-01T00:00:00 | 6h | 2026-01-01T06:00:00 | **#5** | `received_6h_missing_c.grib` | `C` | 是（仍照收） | `a6fe90094874` |

读端轴：time 轴 ['2026-01-01T00:00:00']（单值=True）；step 轴 ['0h', '6h']（单值=False）；valid_time 维 ['step']。

## 两台下游核验（同一套册）

总体验证：✅ 通过
- 原件覆盖（每条原消息恰好复制一次）：✅ 通过 （{'delivered_message_blocks': 6, 'registered_original_messages': 6, 'duplicate_copies': 0}）
- 跨册重复坐标（按规则必须分册，允许在不同册重新出现）：
  - `2026-01-01T00:00:00 + 0h`：vol-01:A#1; vol-03:D#6
  - `2026-01-01T06:00:00 + 0h`：vol-01:A#2; vol-02:B#3

### 核验 `vol-01_A.grib` — ✅ 通过

| 站台 | 检查项 | 结果 | 证据 |
| --- | --- | --- | --- |
| native | output_message_count | ✅ 通过 | {"actual": 2, "expected": 2} |
| bytes | original_message_bytes_identical | ✅ 通过 | 2/2 messages byte-identical |
| native | header_coordinates_match_manifest | ✅ 通过 | 2/2 coordinates match |
| native | eccodes_validity_matches_time_plus_step | ✅ 通过 | 2/2 native validity keys agree |
| observatory | time_and_step_axes_preserved | ✅ 通过 | {"step_axis_seconds": [0], "step_dimensions": [], "step_is_scalar": true, "time_axis_seconds": [1767225600, 1767247200], "time_dimensions": ["time"], "time_is_scalar": false} |
| observatory | cfgrib_index_message_count | ✅ 通过 | {"indexed_messages": 2, "manifest_entries": 2} |
| observatory | each_time_step_combo_has_exactly_one_original_field | ✅ 通过 | {"combo_counts": [{"messages": 1, "step_seconds": 0, "time": "2026-01-01T00:00:00"}, {"messages": 1, "step_seconds": 0, "time": "2026-01-01T06:00:00"}]} |
| observatory | no_phantom_cartesian_slots | ✅ 通过 | {"axis_product_size": 2, "backed_combos": 2, "extra_combinations": [], "phantom_cells": []} |
| observatory | manifest_combos_equal_cfgrib_combos | ✅ 通过 | {"cfgrib": [[1767225600, 0], [1767247200, 0]], "expected": [[1767225600, 0], [1767247200, 0]]} |
| handover | valid_time_each_value_matches_coordinate_combo | ✅ 通过 | {"cells": [{"all_missing": false, "expected_valid_time": "2026-01-01T00:00:00", "group_id": "A", "matches": true, "original_message_number": 1, "step_seconds": 0, "time": "2026-01-01T00:00:00", "valid_time_dims": ["time"], "valid_time_valu… |
| handover | each_valid_time_maps_to_exactly_one_field_in_volume | ✅ 通过 | {"duplicates": [], "valid_times": ["2026-01-01T00:00:00", "2026-01-01T06:00:00"]} |
| handover | valid_time_coordinate_has_no_duplicate_entries | ✅ 通过 | {"entries": 2, "valid_time_size": 2} |
| xarray | xarray_cfgrib_open_load_and_missing_fields | ✅ 通过 | {"all_missing_fields_still_present_and_read_nan": [], "data_dims": ["time", "latitude", "longitude"], "data_shape": [2, 181, 360], "data_variable": "prmsl", "xarray_step_seconds": [0], "xarray_time_seconds": [1767225600, 1767247200]} |

### 核验 `vol-02_B.grib` — ✅ 通过

| 站台 | 检查项 | 结果 | 证据 |
| --- | --- | --- | --- |
| native | output_message_count | ✅ 通过 | {"actual": 2, "expected": 2} |
| bytes | original_message_bytes_identical | ✅ 通过 | 2/2 messages byte-identical |
| native | header_coordinates_match_manifest | ✅ 通过 | 2/2 coordinates match |
| native | eccodes_validity_matches_time_plus_step | ✅ 通过 | 2/2 native validity keys agree |
| observatory | time_and_step_axes_preserved | ✅ 通过 | {"step_axis_seconds": [0, 21600], "step_dimensions": ["step"], "step_is_scalar": false, "time_axis_seconds": [1767247200], "time_dimensions": [], "time_is_scalar": true} |
| observatory | cfgrib_index_message_count | ✅ 通过 | {"indexed_messages": 2, "manifest_entries": 2} |
| observatory | each_time_step_combo_has_exactly_one_original_field | ✅ 通过 | {"combo_counts": [{"messages": 1, "step_seconds": 0, "time": "2026-01-01T06:00:00"}, {"messages": 1, "step_seconds": 21600, "time": "2026-01-01T06:00:00"}]} |
| observatory | no_phantom_cartesian_slots | ✅ 通过 | {"axis_product_size": 2, "backed_combos": 2, "extra_combinations": [], "phantom_cells": []} |
| observatory | manifest_combos_equal_cfgrib_combos | ✅ 通过 | {"cfgrib": [[1767247200, 0], [1767247200, 21600]], "expected": [[1767247200, 0], [1767247200, 21600]]} |
| handover | valid_time_each_value_matches_coordinate_combo | ✅ 通过 | {"cells": [{"all_missing": false, "expected_valid_time": "2026-01-01T06:00:00", "group_id": "B", "matches": true, "original_message_number": 3, "step_seconds": 0, "time": "2026-01-01T06:00:00", "valid_time_dims": ["step"], "valid_time_valu… |
| handover | each_valid_time_maps_to_exactly_one_field_in_volume | ✅ 通过 | {"duplicates": [], "valid_times": ["2026-01-01T06:00:00", "2026-01-01T12:00:00"]} |
| handover | valid_time_coordinate_has_no_duplicate_entries | ✅ 通过 | {"entries": 2, "valid_time_size": 2} |
| xarray | xarray_cfgrib_open_load_and_missing_fields | ✅ 通过 | {"all_missing_fields_still_present_and_read_nan": [], "data_dims": ["step", "latitude", "longitude"], "data_shape": [2, 181, 360], "data_variable": "prmsl", "xarray_step_seconds": [0, 21600], "xarray_time_seconds": [1767247200]} |

### 核验 `vol-03_C-D.grib` — ✅ 通过

| 站台 | 检查项 | 结果 | 证据 |
| --- | --- | --- | --- |
| native | output_message_count | ✅ 通过 | {"actual": 2, "expected": 2} |
| bytes | original_message_bytes_identical | ✅ 通过 | 2/2 messages byte-identical |
| native | header_coordinates_match_manifest | ✅ 通过 | 2/2 coordinates match |
| native | eccodes_validity_matches_time_plus_step | ✅ 通过 | 2/2 native validity keys agree |
| observatory | time_and_step_axes_preserved | ✅ 通过 | {"step_axis_seconds": [0, 21600], "step_dimensions": ["step"], "step_is_scalar": false, "time_axis_seconds": [1767225600], "time_dimensions": [], "time_is_scalar": true} |
| observatory | cfgrib_index_message_count | ✅ 通过 | {"indexed_messages": 2, "manifest_entries": 2} |
| observatory | each_time_step_combo_has_exactly_one_original_field | ✅ 通过 | {"combo_counts": [{"messages": 1, "step_seconds": 0, "time": "2026-01-01T00:00:00"}, {"messages": 1, "step_seconds": 21600, "time": "2026-01-01T00:00:00"}]} |
| observatory | no_phantom_cartesian_slots | ✅ 通过 | {"axis_product_size": 2, "backed_combos": 2, "extra_combinations": [], "phantom_cells": []} |
| observatory | manifest_combos_equal_cfgrib_combos | ✅ 通过 | {"cfgrib": [[1767225600, 0], [1767225600, 21600]], "expected": [[1767225600, 0], [1767225600, 21600]]} |
| handover | valid_time_each_value_matches_coordinate_combo | ✅ 通过 | {"cells": [{"all_missing": true, "expected_valid_time": "2026-01-01T06:00:00", "group_id": "C", "matches": true, "original_message_number": 5, "step_seconds": 21600, "time": "2026-01-01T00:00:00", "valid_time_dims": ["step"], "valid_time_v… |
| handover | each_valid_time_maps_to_exactly_one_field_in_volume | ✅ 通过 | {"duplicates": [], "valid_times": ["2026-01-01T00:00:00", "2026-01-01T06:00:00"]} |
| handover | valid_time_coordinate_has_no_duplicate_entries | ✅ 通过 | {"entries": 2, "valid_time_size": 2} |
| xarray | xarray_cfgrib_open_load_and_missing_fields | ✅ 通过 | {"all_missing_fields_still_present_and_read_nan": [{"all_values_nan_as_read_by_cfgrib": true, "group_id": "C", "original_message_number": 5}], "data_dims": ["step", "latitude", "longitude"], "data_shape": [2, 181, 360], "data_variable": "p… |

## 候选组组合的全子集评估

下表对所有组子集按同一套规则判定；规划器在其中选取覆盖全部组的最少兼容分册。`phantom_cell` 表示会凭空多出笛卡尔空位，`duplicate_coordinate` 表示同头两份场，`valid_time_collision` 表示有效时刻撞车。

| 子集 mask | 组 | 消息数 | 判定 | 冲突 |
| --- | --- | --- | --- | --- |
| `0001` | `A` | 2 | 兼容 | — |
| `0010` | `B` | 2 | 兼容 | — |
| `0011` | `A`, `B` | 4 | 不兼容 | duplicate_coordinate, phantom_cell, valid_time_collision |
| `0100` | `C` | 1 | 兼容 | — |
| `0101` | `A`, `C` | 3 | 不兼容 | phantom_cell, valid_time_collision |
| `0110` | `B`, `C` | 3 | 不兼容 | phantom_cell, valid_time_collision |
| `0111` | `A`, `B`, `C` | 5 | 不兼容 | duplicate_coordinate, valid_time_collision |
| `1000` | `D` | 1 | 兼容 | — |
| `1001` | `A`, `D` | 3 | 不兼容 | duplicate_coordinate, valid_time_collision |
| `1010` | `B`, `D` | 3 | 不兼容 | phantom_cell |
| `1011` | `A`, `B`, `D` | 5 | 不兼容 | duplicate_coordinate, phantom_cell, valid_time_collision |
| `1100` | `C`, `D` | 2 | 兼容 | — |
| `1101` | `A`, `C`, `D` | 4 | 不兼容 | duplicate_coordinate, phantom_cell, valid_time_collision |
| `1110` | `B`, `C`, `D` | 4 | 不兼容 | valid_time_collision |
| `1111` | `A`, `B`, `C`, `D` | 6 | 不兼容 | duplicate_coordinate, valid_time_collision |

## 复现方式

```bash
.venv/bin/python -m grib_delivery demo          # 生成 A/B/C/D 三种间距/缺测情景并出册核验
.venv/bin/python -m grib_delivery run --registry groups.json --output .
.venv/bin/python -m grib_delivery verify --manifest delivery_manifest.json
```
