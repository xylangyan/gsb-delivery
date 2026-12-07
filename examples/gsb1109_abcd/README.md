# GSB1109 A/B/C/D 本机例

题目给定的最小实例：两个预报起点 `t0`、`t1`，两个步长 `s0=0h`、`s1=6h`；四个来源组（不可拆登记单位）：

- `A` = `(t0,s0)`、`(t1,s0)`（2 条消息，原件 #1、#2）
- `B` = `(t1,s0)`、`(t1,s1)`（#3、#4）
- `C` = `(t0,s1)`（#5）
- `D` = 另一份 `(t0,s0)`（#6，与 #1 同位置的第二份原场）

夹具用仓库自带真 GRIB2 小册 `tests/sample-data/regular_ll_msl.grib`
（regular_ll 360×181，paramId 260074 `prmsl`，meanSea 层）克隆出 6 条完整消息，
仅改写 `dataDate/dataTime/endStep/stepUnits` 与场值（每份加不同常数以便区分原件）；
全缺测 C 变体用 `bitmapPresent=1` 且全部取 missingValue 写出。排册全程只读头键。

## 运行

```bash
.venv/bin/python examples/gsb1109_abcd/build_and_check.py
# 或
.venv/bin/python -m grib_delivery demo
```

产物在 `delivery_output/gsb1109_abcd/`：

- `gsb1109_12h/`：t1=t0+12h → **2 册**，`A` 单独（#1,#2），`B+C+D` 同册（#3,#4,#5,#6）
- `gsb1109_6h/`：t1=t0+6h → **3 册**，`A`（#1,#2）、`B`（#3,#4）、`C+D`（#5,#6）
- `gsb1109_6h_missing_c/`：C=#5 为全缺测真消息 → 分册同 6h，#5 仍可查且 cfgrib 读成全 NaN
- `GSB1109_总报告.md`：三情景总览与判定证据

每个情景目录内有 `groups.json`（组登记）、`received_<tag>.grib`（6 条原件）、
`vol-*.grib`（交付册，原消息字节拼接）、`delivery_manifest.json`（每册坐标→原消息号、
全子集评估、核验明细）、`verification.json`、`DELIVERY_REPORT.md`（中文交接报告）。

规则实现与算法见 `grib_delivery/README.md`，测试见 `tests/test_grib_delivery.py`。
