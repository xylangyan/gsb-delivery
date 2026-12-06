# 城市巡检可切换图层 KML 小样（simplekml.inspection）

本目录是任务要求的**小样与本机回读验收**：两个邻区、一个覆盖全区的示意层、
两次重叠的东区高层修订（v1 全东框 / v2 缩框修订并回退）、一次班次变化
（白班 → 夜班）。新增的导出入口在包模块
[`simplekml/inspection.py`](../../simplekml/inspection.py)，
小样数据与回读判据在 [`scenario.py`](scenario.py)。

普通单层地图仍走原来的 `simplekml.Kml()` + `kml.save(...)`，本入口是叠加在
simplekml 之上的多源、班次、阈值编排层，不修改原有导出行为。

## 一键运行

```bash
# 用仓库 .venv（Python 3.12，回读器只用标准库 + simplekml）
.venv/bin/python samples/inspection/build_sample.py     # 生成 KML/图片/manifest/矩阵 并跑 43 项回读检查
.venv/bin/python samples/inspection/verify_readback.py  # 只回读已写出的 KML，失败时退出码非 0

# 或系统 Python（装有 pytest；pytest.ini 已禁用沙箱内会绑定 socket 的 rerunfailures 插件）
python3 -m pytest tests/test_inspection.py -q           # 28 个 pytest 用例
samples/inspection/run_demo.sh                          # 构建 + 回读 + pytest（若可用）
```

产物在 `output/`：

- `inspection_S1-DAY-20261207.kml` —— 白班地图：12 个 `GroundOverlay`
  （3 个时段段 × 切分瓦片 + 高层互补填补带）与 12 个去重业务地标 Placemark；
- `inspection_S2-NIGHT-20261207.kml` —— 夜班地图：仅 1 个全区 OV 图层 + 4 个地标；
- `*.manifest.json` —— 每个成品图层的实际有效矩形、Lod、时段、来源授权源；
- `images/*.png` —— 三份授权源图的占位图（可替换为真实摄像图源图）；
- `readback_matrix.json` —— 从成品 KML 回读的全矩阵：每班 5 视口 × 10 时刻
  共 100 个单元格，逐格记录激活图层、时段内地标与探针胜者；
- `readback_report.txt` —— 43 项本机视口/时段回读结果。

## 解决的问题

各队独立画的授权框互相重叠，两个活动层叠加时同一设备被画两遍。编排器把
“谁在什么时间、什么像素距离下、对哪块实际范围负责”一次性算清，再写成
KML 原生的 `Region` / `Lod` / `TimeSpan`，让离线终端按 KML 自身机制切换：

1. **半开边界**。面积矩形统一 `[west, east) × [south, north)`，时间区间统一
   `[begin, end)`（交接单规则）。恰在东/北边界或班次/修订边界上的点与时刻
   归下一侧/下一段，回读有专门用例。
2. **优先级矩形切割**。每个时段把所有生效授权源按优先级从高到低对全区做
   矩形差集切割，得到两两不重叠、面积之和等于全区的成品瓦片；每个瓦片是
   一个带自己 `LatLonBox` + `Region` 的 `GroundOverlay`，并在
   `ExtendedData` 里写明 `authorizedSourceId` / `authorizedSourceImage` /
   `derivation`，即“这个成品图层实际来自哪份授权源图”。
3. **上层填补高层不可用范围**。每个像素阈值高层瓦片额外配一条同范围的
   OV 互补填补带：高层 `Lod=[T, -1]`（像素 ≥ T 才出现），填补带
   `Lod=[0, T-1]`（固定本机视口 rig 用整数像素度量，留 1px guard 使两条
   切换带不重叠）。像素未跨阈值时东侧看到上层示意，刚跨到 T 时切到高层实幅，
   同一点始终只有一个 Lod 可见层。
4. **修订缩框与回退**。v2 修订带半开有效期 `[12:00,16:00)` 且
   `supersedes=SRC-EAST-V1`：修订段内 v1 授权整体暂停，v2 小框按最高优先级
   接管交集；v2 缩出去的东条带/南北条带被切给仍生效的 OV。16:00 回退后
   v1 全东框恢复——逐分钟回读确认东条带在 15:00–18:00 窗口内只在 16:00
   发生一次 `OV → E1` 切换。
5. **地标去重、按实际可见范围安排**。同一业务地标（如
   `DEV-SHARED-E07` 同时出现在 OV、v1、v2 原图里）在每个时段只生成一个
   Placemark，归属该时段几何胜者图层，`TimeSpan` 与时段段一致；不同时段的
   Placemark 时段互不重叠，因此任一时刻同一 `businessId` 至多一处。恰在
   `116.370` 分界经线的 `DEV-BOUNDARY-11637` 按半开规则归东侧。
6. **班次隔离、不迁视图状态**。`export_shift` 每次调用都新建 `simplekml.Kml()`，
   不写任何 `Camera`/`LookAt`；白班、夜班各出一个独立 KML。夜班文件只含
   OV 来源图层，不含任何白班图层/地标 id。

## 小样的坐标与时间

投影 rig（固定本机视口检验用的确定性等距圆柱标定，不依赖网络/GPU）：

`1° 纬度 = 111000 m`，`1° 经度 = 85000 m`；Region 像素度量
`metric = floor(max(Δlon·85000 / mpp, Δlat·111000 / mpp))`。

| 对象 | 半开矩形/时段 | 优先级 | Lod min |
| --- | --- | --- | --- |
| 全区示意 `SRC-OV-DISTRICT` | `[116.300,116.440)×[39.910,39.950)`；白班+夜班 | 10 | 0（不限上界） |
| 东区 v1 `SRC-EAST-V1` | `[116.370,116.440)×[39.910,39.950)`；仅白班 `[08:00,20:00)` | 100 | 240 |
| 东区 v2 修订 `SRC-EAST-V2-REV` | `[116.370,116.408)×[39.918,39.942)`；白班内 `[12:00,16:00)`，取代 v1 | 200 | 200 |
| 白班分段 | A `[08:00,12:00)` v1；B `[12:00,16:00)` v2 缩框；C `[16:00,20:00)` 回退 v1 | — | — |
| 夜班 | `[2026-12-07T20:00+08:00, 2026-12-08T08:00+08:00)`，仅 OV | — | — |

固定视口（`scenario.FIXED_VIEWPORTS`）关键像素：

| 视口 | 尺度 m/px | E1 东框 metric | E2 交集 metric | 检验点 |
| --- | --- | --- | --- | --- |
| `VP-FAR-全区拉远` | 120 | 49 | 26 | 拉远只见 OV |
| `VP-T-LOW-阈值下` | 24.85 | **239** | 129 | 低于 240，OV 填补带应答 |
| `VP-T-AT-刚跨阈值` | 240 反解 | **240** | 130 | 恰跨阈值，切到 E1 |
| `VP-T-HIGH-阈值之上` | 24 | 247 | 134 | E1 稳定可见 |
| `VP-CROSS-跨两邻区触交集` | 15 | 396 | **215** | 视口窗跨 W/E 并触及 E2；A/B 段探针矩阵 |

回读时刻覆盖 `07:59:59`、`08:00:00`、`10:00`、`12:00:00`、`14:00`、
`15:59:59`、`16:00:00`、`20:00:00`、`22:00`、次日 `08:00:00`，
专门核三个重点：像素刚跨阈值（239→240 的胜者切换且同点仅一层）、
跨框视口同时触及高层交集（B 段西探针→OV-W、交集探针→E2、缩条带→OV 东条带）、
修订回退后的一次切换（16:00 整 OV→E1）。

## 接入真实交接单

```python
from simplekml import (
    HandoverSheet, Shift, SourceLayer, BusinessLandmark,
    Rect, TimeRange, Viewport, ProjectionRig, export_shift,
)

sheet = HandoverSheet(
    name="某城市巡检交接单",
    district=Rect(116.30, 116.44, 39.91, 39.95),
    shifts=[Shift("DAY", "白班", "2026-12-07T08:00:00+08:00",
                         "2026-12-07T20:00:00+08:00")],
    sources=[
        SourceLayer("OV", "全区示意", "images/overview.png",
                    Rect(116.30, 116.44, 39.91, 39.95),
                    priority=10, shift_ids=("DAY",), role="overview"),
        SourceLayer("E1", "东区现场", "images/east.png",
                    Rect(116.37, 116.44, 39.91, 39.95),
                    priority=100, shift_ids=("DAY",),
                    min_lod_pixels=240),
        # 修订窗：time_ranges 给半开有效期，supersedes 指向被取代的旧授权
        SourceLayer("E2", "东区修订", "images/east_rev.png",
                    Rect(116.37, 116.408, 39.918, 39.942),
                    priority=200, shift_ids=("DAY",), min_lod_pixels=200,
                    time_ranges=(TimeRange.of("2026-12-07T12:00:00+08:00",
                                               "2026-12-07T16:00:00+08:00"),),
                    supersedes=("E1",), role="revision"),
    ],
    landmarks=[BusinessLandmark("DEV-1", "共用设备", 116.385, 39.93,
                                 source_ids=("OV", "E1", "E2"))],
    rig=ProjectionRig(),                 # 换成终端本机视口标定即可
    viewports=[...],                     # 固定本机视口集
)

result = export_shift(sheet, "DAY", "out/inspection_DAY.kml")
print(result.kml_path, result.manifest_path)
```

回读（不依赖生成时的内存对象，直接解析成品 KML）：

```python
from simplekml import read_kml, evaluate
from samples.inspection import scenario  # 或自带 Viewport/时刻

model = read_kml("out/inspection_DAY.kml")
state = evaluate(model, viewport, instant)   # instant 为 tz-aware datetime
state.visible_layers                          # 该视口/时段 Lod+时间+裁剪后生效的图层
state.winner_at(lon, lat)                     # 某探针点的唯一胜者图层与覆盖层
state.duplicate_business_ids()               # 同刻重复业务地标（应为空）
```

## 设计说明与边界

- KML 中 `Lod` 仍按 KML 标准的包含语义写入；切换带的互斥由导出器用
  `T-1` 整数 guard 与固定 rig 的整数像素度量保证，回读器
  `simplekml.inspection.evaluate` 与小样判据共用同一套投影/半开语义。
  若目标终端使用浮点像素判定，可把 rig 标定或 guard 调整为 `T - epsilon`
  思路；结构（分区瓦片 + 互补带 + 分段 TimeSpan + 去重地标）不变。
- 占位 PNG 是脚本用标准库手写的 128×128 RGB 图，仅用于让 `href` 目录
  自洽；生产环境把 `images/` 换成授权源图或影像金字塔即可，`ExtendedData`
  的来源追踪不依赖图片内容。
- 本模块不修改 simplekml 既有类与序列化行为；`tests/test_inspection.py`
  中 `test_ordinary_single_layer_export_still_works` 守护原导出路径。
