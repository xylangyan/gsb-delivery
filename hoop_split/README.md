# 换框分段工具（基于 pyembroidery）

用于把一份**前半段已有实物、后半段换大绷框继续绣**的花样，拆成两个工位各自能直接读取的机器文件，并产出一份可在现有读取器上核验的原针序记账（ledger）。

## 解决的核心问题

- **不能按坐标删旧框范围内的针。** 小叶片存在“内侧 → 外侧 → 回到内侧”的针路，回到旧框范围内的那几针其实还没绣。分段归属由**原始针序索引**（相对 `completed_up_to`）决定，而不是坐标落在哪个框里，因此不会多走一针，也不会把真实落针变成无落针空跳。
- **每个源针序只记一次实际落针。** 重叠区里两个机器都能读到的坐标，只有真正在该段缝制的索引记为 `penetration: true`；已完成的锚点在新框只表现为 `TRIM + JUMP`（空跳，不落针）。同一坐标被不同源索引重复到达属于合法回针，核验时只给 warning，不算重缝。
- **机器刻度对齐。** DST/EXP/JEF 等原生格式都是 0.1mm 整数刻度。真实落针坐标一律保持原值、不移动；若接合锚点偏离新框刻度，只调整**空跳目标**（允许调整接合位置），原坐标与调整量都记入 ledger。
- **空跳只用来移动。** 后段开头是 `TRIM` + 空跳到已完成锚点，之后严格按原针序输出所有未落针的 `STITCH`。
- **无法延续时给最小重做范围。** 若所有许可框位都装不下或刻度表示不了后段，抛 `SpliceConflict`，列出每个候选框位失败的针索引、网格残差，以及需要复核员决定是否重做的**最小连续针序区间** `minimal_resew_ranges`。

## 文件

- `hoop_split/frame_split.py`：核心引擎。`Grid`（刻度）、`Hoop`（框可用范围 + 许可安装基准 + 刻度）、`split_design`、`verify_round_trip`、`write_segments`。
- `hoop_split/split_job.py`：命令行入口，吃任意 pyembroidery 可读的源花样 + JSON 作业单。
- `hoop_split/demo_run.py`：四个内置场景（可行换框、锚点半格调整、框位不足冲突、刻度冲突）。
- `test/test_hoop_split.py`：12 个单元测试。

## 作业单字段

```json
{
  "completed_up_to": 12,
  "old_hoop": {
    "name": "small_frame",
    "format": "dst",
    "local_rect": [0, 0, 100, 120],
    "allowed_datums": [[0, 0]],
    "grid": {"step": 1.0}
  },
  "new_hoop": {
    "name": "large_frame",
    "format": "exp",
    "local_rect": [0, 0, 200, 150],
    "allowed_datums": [[0, 0], [-20, -20], [40, 0]],
    "grid": {"step": 1.0}
  }
}
```

- `local_rect`：框本地坐标下的可用范围 `(xmin, ymin, xmax, ymax)`。
- `allowed_datums`：工位给定的许可安装基准（框本地原点在全局坐标中的位置）；引擎从中选一个让后段所有落针同时满足“在范围内 + 在刻度上”的基准。
- `grid.step`：机器坐标最小刻度，单位与花样一致（原生 1/10mm 单位下为 `1.0`）。
- `completed_up_to`：前序已完成的最后一个针迹索引（含）。其后的所有 `STITCH` 都归新框，即使坐标落在旧框内。

## 用法

```bash
# 内置演示
.venv/bin/python -m hoop_split.demo_run

# 真实作业
.venv/bin/python -m hoop_split.split_job source.dst job.json output/job

# 测试
.venv/bin/python -m unittest test.test_hoop_split
```

## 产出与核验

每段输出三种文件：机器格式（如 `.dst`/`.exp`）、同内容 `.csv`、`.json`，外加 `stitch_ledger.json` 与 `round_trip_report.json`。

`stitch_ledger.json` 关键字段：

- `emissions[].source_index`：该条指令对应的**原始针序索引**，复核就靠它对针。
- `penetration`：是否实际落针；空跳/剪线/控制命令为 `false`。
- `splice.anchor_source_index` / `anchor_original_global_point` / `anchor_emitted_global_point` / `anchor_adjusted`：接合锚点的原索引、原坐标、实际空跳落点与调整量。
- `conflicts[].minimal_resew_ranges`：无法延续时建议重做的最小连续区间。

`verify_round_trip` 用真实 writer 编码再用真实 reader 读回，逐点检查：在刻度上、在框可用范围内、同一 `source_index` 没有被两个框各缝一次。现有读取器（`read_dst`/`read_exp`/`read_csv` 等）可直接打开产出文件复核。

## 边界与约束

- 分段只做平移（换框基准）与空跳接合，不旋转、不缩放、不改真实落针坐标。
- 换框假设两段同朝向；若工位需要旋转，应在作业单之外先对源花样做刚体变换。
- 一段内超出格式单针最大位移（如 DST 121）时由 pyembroidery 编码器自动插补，插补点不分配新的源针序，ledger 以源索引为准。
