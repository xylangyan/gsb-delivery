# 裁片归档交付报告

- 生成时间（UTC）：2026-12-09T17:09:08Z
- 审核单：`/Users/guo/Documents/GSB/1109/batches/personal-116-20261210/control/questions/GSB1109-PERSONAL-62368/workspace/examples/demo_run/instance/audit.json`
- 坐标空间：stored（原 JPEG 存储像素网格）
- 版面数：5
- 本期新发行实际 JPEG：**1** （理论最少 1）
- 复用历史卷（不占额度）：2
- 数量限额：3；限额判定：通过
- 交付校验：全部通过

## 共享分组（同一物理档服务的版面）

- `crop_photo-a_x16-y16-w96-h96_o2.jpg` [新 JPEG] 源照 `photo-a` 区域 `[16, 16, 96, 96]` EXIF=2 角序 `[2, 1, 4, 3]` → 版面 L1, L2
- `crop_photo-a_x128-y128-w112-h112_o1.jpg` [历史卷复用] 源照 `photo-a` 区域 `[128, 128, 112, 112]` EXIF=1 角序 `[1, 2, 3, 4]` → 版面 L3, L5
- `crop_photo-a_x0-y160-w64-h64_o1.jpg` [历史卷复用] 源照 `photo-a` 区域 `[0, 160, 64, 64]` EXIF=1 角序 `[1, 2, 3, 4]` → 版面 L4

## 每个版面的出处

| 版面 | 册/页 | 源照 | 原像素区域 | EXIF | 显示角序 | 归档文件 | 占额度 |
|---|---|---|---|---|---|---|---|
| L1 | book-alpha/p01 | photo-a | [16, 16, 96, 96] | 2 | [2, 1, 4, 3] | `jpegs/crop_photo-a_x16-y16-w96-h96_o2.jpg` | 是 |
| L2 | book-alpha/p02 | photo-a | [16, 16, 96, 96] | 2 | [2, 1, 4, 3] | `jpegs/crop_photo-a_x16-y16-w96-h96_o2.jpg` | 是 |
| L3 | book-alpha/p03 | photo-a | [128, 128, 112, 112] | 1 | [1, 2, 3, 4] | `/Users/guo/Documents/GSB/1109/batches/personal-116-20261210/control/questions/GSB1109-PERSONAL-62368/workspace/examples/demo_run/release_v1/jpegs/crop_photo-a_x128-y128-w112-h112_o1.jpg` | 否（历史） |
| L4 | book-beta/p01 | photo-a | [0, 160, 64, 64] | 1 | [1, 2, 3, 4] | `history/vol-2026-11/h1_p4.jpg` | 否（历史） |
| L5 | book-beta/p02 | photo-a | [128, 128, 112, 112] | 1 | [1, 2, 3, 4] | `/Users/guo/Documents/GSB/1109/batches/personal-116-20261210/control/questions/GSB1109-PERSONAL-62368/workspace/examples/demo_run/release_v1/jpegs/crop_photo-a_x128-y128-w112-h112_o1.jpg` | 否（历史） |

## 现成档核对（含角次序反转检出）

- `existing/draft_L3.jpg`：
  - [corner_order] 缺陷：现成档 existing/draft_L3.jpg 角序 [2, 1, 4, 3] 不在版面 L3 允许序列 [[1, 2, 3, 4]] 中
  - [claimed_orientation] 缺陷：claimed orientation 1 != real EXIF 2

## 限额与相冲许可

- **[share_clash]** 版面 L1 与 L3 的允许裁片/方向/角序集合不相交，必须各用独立物理档
- **[share_clash]** 版面 L1 与 L4 的允许裁片/方向/角序集合不相交，必须各用独立物理档
- **[share_clash]** 版面 L1 与 L5 的允许裁片/方向/角序集合不相交，必须各用独立物理档
- **[share_clash]** 版面 L2 与 L3 的允许裁片/方向/角序集合不相交，必须各用独立物理档
- **[share_clash]** 版面 L2 与 L4 的允许裁片/方向/角序集合不相交，必须各用独立物理档
- **[share_clash]** 版面 L2 与 L5 的允许裁片/方向/角序集合不相交，必须各用独立物理档
- **[share_clash]** 版面 L3 与 L4 的允许裁片/方向/角序集合不相交，必须各用独立物理档
- **[share_clash]** 版面 L4 与 L5 的允许裁片/方向/角序集合不相交，必须各用独立物理档

## 真实性校验

- 每个新 JPEG 均重开核验：真实 EXIF Orientation（piexif 与 Pillow 双读）、SOF 像素尺寸等于原像素范围、DCT 系数与源照对应 MCU 块逐一相等（无损裁片）、Pillow 解码区域像素比对、角序重算一致、源照签名哈希不变。
- 源照压缩字节全程只读不改；后到签票仅影响其关联版面，已发行整照与目录保留可查。
