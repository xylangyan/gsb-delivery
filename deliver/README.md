# 离线地图回退与 UTFGrid 校验交付

此目录包含一个可被旧版终端与系统 `sqlite3` 直接打开的标准 MBTiles
（经典 `map/images/grid_utfgrid/grid_key/keymap` 规范化布局，外加
`tiles/grids/grid_data` 兼容视图）。

## 文件

- `offline-zoom-fallback.mbtiles` — 基线底图；4 个图片正文，共 1666 B；
  10 条 map 行；6 个 UTFGrid；无 WAL，`journal_mode=delete`。
- `offline-zoom-fallback.spec.json` — 由设计表生成、独立于读回器的
  预期像素/命中/父图裁片清单，以及反例说明。
- `offline-zoom-fallback.deleted.mbtiles` — 删除单独一个 `z2/1/0` 后
  的副本；用于同一序列内的父层裁片核对。
- `offline-zoom-fallback.approved.mbtiles` — 只改一个位置 `z3/1/0` 的
  批准画面副本；其余探针仍按原档逐字节复现。
- `offline-zoom-fallback.image-keyed.mbtiles` — 反例：把 UTFGrid 按
  “共享图片正文”缓存/绑定，而非按各自 tile；用于点名实际冲突。
- `report.json` — 上述文件的读回、父图裁片、删除、批准回归、反例像素/
  点击、空白网格/无网格分类、`sqlite3 .dump` 兼容性，以及 301 MB 大库
  视窗读取（4 个正文、1.05 MB）与 33 MB 峰值内存证据。

## 复现

```
python -m mbutil.offline_tool build deliver/offline-zoom-fallback.mbtiles deliver/offline-zoom-fallback.spec.json
python -m mbutil.offline_tool delete deliver/offline-zoom-fallback.mbtiles deliver/offline-zoom-fallback.deleted.mbtiles
python -m mbutil.offline_tool patch deliver/offline-zoom-fallback.mbtiles deliver/offline-zoom-fallback.approved.mbtiles
python -m mbutil.offline_tool control image-keyed-grid deliver/offline-zoom-fallback.mbtiles deliver/offline-zoom-fallback.image-keyed.mbtiles
python -m mbutil.offline_tool check deliver/offline-zoom-fallback.mbtiles deliver/offline-zoom-fallback.spec.json --deleted deliver/offline-zoom-fallback.deleted.mbtiles --patched deliver/offline-zoom-fallback.approved.mbtiles --control deliver/offline-zoom-fallback.image-keyed.mbtiles
python -m mbutil.offline_tool stress /path/to/stress-300mb.mbtiles --target-mb 300 --probe
```

## 语义

- 屏幕像素先查当前瓦片图片；缺失时退到最近且 `images` 中实际存在的父图，
  只在父图中裁出对应子块。
- UTFGrid 绑定在 map 行上，而非图片正文：两个子块可以共用同一张图片，
  但必须各自命中自己的格。
- 空网格与无网格分开：`grid_id` 存在但 `grid_key` 为空，是真实空网格；
  `grid_id` 为 NULL，是没有网格。
- 旧终端可直接 `sqlite3 offline-zoom-fallback.mbtiles` 查询；
  `sqlite3 .dump | sqlite3` 往返无损。
