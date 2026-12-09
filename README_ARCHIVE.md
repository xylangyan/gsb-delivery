# GSB1109-PERSONAL-62368 — 裁片 / EXIF 方向 / 共用档数优化工具

本题要求把同一张（或两张）已签名 JPEG 的局部裁片，按审核单中每个版面允许的
EXIF 方向、编号角次序（手性）与原像素范围，生产成**可重开核验的真实 JPEG 归档**，
并让多个版面尽量共用同一个物理档、保留每个版面的出处、在额度不足时指出相冲许可、
支持历史卷复用与后到签票的增量更新。

本目录在 `piexif` 仓库之上新增了一个自包含工具包 `croparchive/`（仅依赖标准库、
Pillow 与仓库自带的 `piexif`），并配有 18 项端到端/单元测试与一个忠实于题面结构的
合成实例 `examples/demo_run/`。

## 一条命令复现完整场景

```bash
.venv/bin/python crop_archive.py demo --out examples/demo_run
.venv/bin/python -m pytest tests_croparchive/ -q
.venv/bin/python crop_archive.py verify-bundle --bundle examples/demo_run/release_v1
```

`demo` 会生成带编号角标记的两张源照、一份审核单（含额度 3 与额度 2 两个版本）、
一个已发布历史卷 H1、一个角次序反了的现成档 `existing/draft_L3.jpg` 和一张后到签票
`T1`，然后：

1. 生成 `release_v1/`：最少 **3** 个新 JPEG（L1→P1/o1、L2→P1/o5、L3+L5 共用
   P2/o1），L4 复用历史卷 H1（不占额度）；自动检出现成档 L3 的角序
   `[2,1,4,3]` 与要求 `[1,2,3,4]` 不符。
2. 应用签票 T1（仅把 L2 的角序改为 `[2,1,4,3]`=EXIF 5→2 态）后生成
   `release_v2/`：**只新增 1 个** `P1/o2` 文件，L1 与 L2 共用；L3/L5 继续引用
   v1 已发行的 P2 文件，L4 继续引用 H1；v1 字节与目录原样保留。

`release_v1/report.md` 是中文交付报告；`delivery_manifest.json`、`provenance.json`、
`conflicts.json`、`verify_report.json` 是机器可读证据。

## 对真实审核单运行

本 worker 的沙箱（seatbelt  profile）只允许读写 `workspace/` 与 worker 自身目录，
题目目录 `control/questions/GSB1109-PERSONAL-62368/`（含真实审核单与签名 JPEG）
对本会话进程返回 `EPERM`，因此无法直接消费真实实例。工具本身不依赖合成数据，
拿到审核单后在有题目录访问权限的环境执行：

```bash
# 基础发行（审核单路径可指向题目录内的 audit 清单；源图路径按清单相对其目录解析）
.venv/bin/python crop_archive.py build \
  --audit /abs/path/to/GSB1109-PERSONAL-62368/audit.json \
  --out delivery/release_v1

# 后到签票（可重复 --ticket，按顺序应用；只影响 ticket.affects 中的版面）
.venv/bin/python crop_archive.py build \
  --audit .../audit.json --out delivery/release_v2 \
  --ticket .../tickets/T1.json

# 重开冻结产物独立核验
.venv/bin/python crop_archive.py verify-bundle --bundle delivery/release_v1
```

`build` 在存在硬冲突（某版面无任何可行候选）或额度不足时退出码为 `2`，但仍写出
最小方案与 `conflicts.json`，供指出相冲许可。

## 审核单 Schema（`croparchive/manifest.py`）

规范 JSON（字段同时接受常见中文别名，如 `限额`/`版面`/`原照`/`像素位置`/
`允许的EXIF方向`/`角序`/`编号角`/`历史卷`/`现成档`/`签票`）：

```json
{
  "quota_new_jpegs": 3,
  "coordinate_space": "stored",
  "sources": {
    "photo-a": {"path": "sources/photo_a.jpg", "sha256": "<源压缩字节签名>",
                "orientation": null}
  },
  "crops": {
    "P1": {"source": "photo-a", "rect": [16, 16, 96, 96],
           "corners": {"1": "tl", "2": "tr", "3": "br", "4": "bl"}}
  },
  "layouts": [
    {"id": "L1", "book": "book-alpha", "page": "p01",
     "source_id": "photo-a", "rect": [16,16,96,96],
     "corners": {"1":"tl","2":"tr","3":"br","4":"bl"},
     "allowed_orientations": [1, 2]},
    {"id": "L2",
     "source_id": "photo-a", "rect": [16,16,96,96],
     "corners": {"1":"tl","2":"tr","3":"br","4":"bl"},
     "allowed_orientations": [1,2,3,4,5,6,7,8],
     "corner_order": [[1,4,3,2]]},
    {"id": "L4",
     "candidates": [
       {"source_id": "photo-b", "rect": [32,32,128,128],
        "corners": {...}, "allowed_orientations": [1], "corner_order": [[1,2,3,4]]},
       {"source_id": "photo-a", "rect": [0,160,64,64],
        "corners": {...}, "allowed_orientations": [1], "corner_order": [[1,2,3,4]]}
     ]}
  ],
  "historical_catalog": [
    {"id": "H1", "path": "history/vol-2026-11/h1.jpg", "source_id": "photo-a",
     "rect": [0,160,64,64], "orientation": 1, "layouts": ["L4"], "sha256": "..."}
  ],
  "existing_archive": [
    {"path": "existing/draft_L3.jpg", "layout_id": "L3",
     "claimed_orientation": 1, "sha256": "..."}
  ],
  "tickets": []
}
```

- `rect = [x, y, w, h]`，默认坐标空间是**源 JPEG 存储码流像素网格**
  （`coordinate_space:"stored"`）；`"display"` 可按源自身 EXIF 方向换算。
- `corners` 把编号角标签绑定到裁片四角角色 `tl/tr/br/bl`；也支持
  `{"1": [x, y]}` 源像素坐标。
- `corner_order` 是允许的显示角序集合（顺时针自显示左上角起），既可写单个
  `[1,2,3,4]` 也可写 `[[...], [...]]`；`chirality:"cw"|"ccw"` 可只约束手性。
- 同一版面可用 `candidates` 给出多张不同原照/裁区的备选。
- `tickets[].affects` 为版面 id 列表（或 `["*"]`），`patch` 合并到对应版面。

## 核心语义与实现

- **物理档身份**：`(source_id, rect, EXIF Orientation)` 唯一确定一个实际 JPEG；
  同一身份被多个版面接受即共用一个文件（`planner.ArtifactSig`）。
- **角序/手性**：`geometry.py` 给出 EXIF 1–8 的存储角→显示角置换表，已用
  Pillow `ImageOps.exif_transpose` 对真实写了 EXIF 的 JPEG 逐方向比对一致；
  并计算显示顺时针角序与 `cw/ccw` 手性。
- **最小档数**：`planner.plan` 枚举每个版面的全部可行签名，用 MRV + 分支限界
  求最小权集合覆盖（新档成本 1，验证通过的历史卷成本 0），输出确定性最优分组、
  每版面指派、`min_new_count` 与配额判定；配额不足时给出 `quota_exceeded`
  （缺口数 + 不可共用版面偶对）和全部 `share_clash` 许可冲突。
- **真实无损裁片**：`jpeg_codec.py` 是纯 Python 基线 JPEG MCU 裁剪器——解析
  DQT/DHT/SOF/SOS，完整熵解码出每个 DCT 块系数，保留裁区内 MCU，用原量化表/
  Huffman 表重新打包（每行一个 RST 区间）。测试逐系数比对源与成品
  （demo 中 13,824 / 18,816 个系数 0 差异），证明不是近似重画。矩形必须
  MCU 对齐（审核单的原像素位置按此给出）；渐进式 JPEG 会显式报错而非近似处理。
  源文件字节只读不改，签名哈希在报告中核对。
- **真实 EXIF**：`exif_ops.py` 用仓库 `piexif` 写入 `Orientation`（经 BytesIO
  sink 适配本快照的 `insert` 行为），验证时 piexif 与 Pillow 双读。
- **独立核验**：`verify.py` 重开源照/成品，检查签名哈希、SOF 尺寸=原像素范围、
  EXIF 双读一致、DCT 系数无损、Pillow 区域像素（对 4:2:0 边界色度上采样上下文
  差异用均值/精确率门限，系数级比对才是严格无损证明）、角序重算；并对
  `existing_archive` 做缺陷检出（demo 中成功定位反序角裁片）。
- **增量签票**：`manifest.apply_ticket` 只重建受影响版面；生产者把上一期
  `delivery_manifest.json` 经 `catalog_from_delivery` 转为历史目录后重规划，
  未变签名复用已发行文件，新需求才产生新 JPEG；旧文件与目录不被改写。
- **交付物**：`build_bundle` 写出
  `jpegs/`（实际 JPEG）、`delivery_manifest.json`（每文件哈希/源签名/区域/方向/
  角序/服务版面/逐项校验）、`provenance.json`（每版面出处）、`conflicts.json`、
  `verify_report.json`、`report.md`。

## 测试

```bash
.venv/bin/python -m pytest tests_croparchive/ -q
# 18 passed：编解码系数无损、MCU 对齐拒绝、8 方向 EXIF 往返、Pillow 角映射、
# 最优共用/配额冲突/反序缺陷检出、v1  bundle 与 CLI 核验、紧配额退出码 2、
# 签票增量与旧档不可变、中文别名 schema。
```

注：仓库自带的 `tests/s_test.py` 在本机 Python 3.12 下有 3 个与本次改动无关的
旧库兼容失败（`piexif/_common.pack_byte` 不接受浮点参数，52 项通过）；本工具
只使用整数 `Orientation` 标签的 dump/insert/load 路径，全部测试通过。

## 目录

```
crop_archive.py            # 根入口（python crop_archive.py ...）
croparchive/
  jpeg_codec.py            # 纯 Python 无损 MCU 裁剪 + 系数级证明
  geometry.py              # EXIF 方向角置换、角序、手性、矩形/MCU
  exif_ops.py              # piexif 写/读 Orientation + Pillow 独立读
  manifest.py              # 审核单模型、中英别名 tolerant loader、签票合并
  planner.py               # 可行签名枚举 + 最小档数集合覆盖 + 冲突/配额
  verify.py                # 源签名、现成档缺陷、成品重开核验
  producer.py              # 生成 bundle / provenance / conflicts / report
  fixture.py               # 忠实合成实例（demo 与测试共用）
  cli.py                   # demo / build / verify-bundle
tests_croparchive/         # 18 项测试
examples/demo_run/         # 已生成的 v1/v2 真实产物与报告（合成实例）
```
