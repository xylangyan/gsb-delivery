# 巡检复核产物摘要

## 场景一：矩形测区面积分组

### 原始许可（A1-B1/A1-B2/A2-B1）
```
S1
窗 [x0,x1) x [y0,y1) = [0,10) x [0,1)
按最多独立组数统计面积（精确分数）:
  0 组: 3  (小数 3.000000)
  1 组: 5  (小数 5.000000)
  2 组: 2  (小数 2.000000)
  0 组合并带: [0,2)x[0,1); [9,10)x[0,1)
  1 组合并带: [2,6)x[0,1); [8,9)x[0,1)；规范配对 A1-B1
  2 组合并带: [6,8)x[0,1)；规范配对 A1-B2, A2-B1
Rtree 条目: {'order_entries': 4, 'permission_entries': 3, 'revocation_entries': 0}
```

点查 (9, 1/2)：inside=True, groups=0, rtree 原始候选=['A2', 'B1', 'B2']

### 仅在 [7,8)x[0,1) 撤销 A1-B2
```
S1-revoked
窗 [x0,x1) x [y0,y1) = [0,10) x [0,1)
按最多独立组数统计面积（精确分数）:
  0 组: 3  (小数 3.000000)
  1 组: 6  (小数 6.000000)
  2 组: 1  (小数 1.000000)
  0 组合并带: [0,2)x[0,1); [9,10)x[0,1)
  1 组合并带: [2,6)x[0,1); [7,9)x[0,1)；规范配对 A1-B1
  2 组合并带: [6,7)x[0,1)；规范配对 A1-B2, A2-B1
Rtree 条目: {'order_entries': 4, 'permission_entries': 3, 'revocation_entries': 1}
```

撤销后台账点查 (9, 1/2)：groups=0

## 场景二：y=1/2 路线交接（x:0 -> 9）

### 无备单 C：应判走不通
```
路线 y=1/2, x:0 -> 9: (0, 1/2) -> (9, 1/2)；固定组数 K=2
起点实有配对: A1-B1, A2-B2
结论: 走不通（交件应判不可执行）
首个无可继续实有配对的原子: #4 (point) 位置 (7, 1/2)
从该范围起沿路线的不可继续后缀: (7, 1/2) -> (9, 1/2)
诊断: 路线各点都能单独配齐固定组数，但不存在从起点实有配对出发、每次只换一组且沿途持续合法的交接链；从首个不可达原子对应的位置起，沿路线到终点没有可继续的实有配对。
各原子合法配对 / 可达配对:
  #0 point    @(0, 1/2) legal=[{A1-B1, A2-B2}] reachable=[{A1-B1, A2-B2}]
  #1 interval @(3/2, 1/2) legal=[{A1-B1, A2-B2}] reachable=[{A1-B1, A2-B2}]
  #2 point    @(3, 1/2) legal=[{A1-B1, A2-B2} | {A1-B2, A2-B1}] reachable=[{A1-B1, A2-B2}]
  #3 interval @(5, 1/2) legal=[{A1-B1, A2-B2} | {A1-B2, A2-B1}] reachable=[{A1-B1, A2-B2}]
  #4 point    @(7, 1/2) legal=[{A1-B2, A2-B1}] reachable=[∅]
  #5 interval @(8, 1/2) legal=[{A1-B2, A2-B1}] reachable=[∅]
  #6 point    @(9, 1/2) legal=[{A1-B2, A2-B1}] reachable=[∅]
```

### 加入施工备单 C=[4,6)（C-B1 仅 [4,6)）
```
路线 y=1/2, x:0 -> 9: (0, 1/2) -> (9, 1/2)；固定组数 K=2
起点实有配对: A1-B1, A2-B2
结论: 可走通；终点配对 A1-B2, A2-B1
可执行交接（同一位置可连办多笔，每笔只换一组）:
  #1 位置 (4, 1/2) [atom=point#4]
      旧整组: A1-B1, A2-B2
      新整组: A2-B2, C-B1
      替换组: A1-B1 -> C-B1；新旧整组在该位置均合法=True
  #2 位置 (4, 1/2) [atom=point#4]
      旧整组: A2-B2, C-B1
      新整组: A1-B2, C-B1
      替换组: A2-B2 -> A1-B2；新旧整组在该位置均合法=True
  #3 位置 (4, 1/2) [atom=point#4]
      旧整组: A1-B2, C-B1
      新整组: A1-B2, A2-B1
      替换组: C-B1 -> A2-B1；新旧整组在该位置均合法=True
```

## 产物文件

- `s1_areas.json`
- `s1_point_x9.json`
- `s1_revoked_areas.json`
- `s1_revoked_point_x9.json`
- `route_blocked.json`
- `route_c_handover.json`
- `route_c_point_x6_boundary.json`
- `route_c_point_x4_boundary.json`
