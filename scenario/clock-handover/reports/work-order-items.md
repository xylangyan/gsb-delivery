# 工单逐条引用清单

每行对应工单中一条实际时钟引用；`引用单元位置` 是 phandle 单元在属性 u32 字数组中从零开始的下标，`提供者参数单元数` 为提供者 `#clock-cells` （phandle 之后的参数字数）。普通容量字与参数值均保持原值。

| 工单 | 源树 | 源 DTB | 实际引用源节点路径(真实提供者) | 引用设备节点路径 | 属性名 | 引用单元位置(从零计数) | 条目序号(0基) | 提供者参数单元数 | 源 phandle | 参数原值 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| WO-A | DTB-A | sources/source-a.dtb | /soc/clock-a@3000 | /soc/dev-a1@1000 | clocks | 0 | 0 | 1 | 17 | [3] |
| WO-A | DTB-A | sources/source-a.dtb | /soc/clock-a@3000 | /soc/dev-a2@1100 | clocks | 0 | 0 | 1 | 17 | [4] |
| WO-A | DTB-A | sources/source-a.dtb | /soc/clock-a@3000 | /soc/dev-a3@1200 | clocks | 0 | 0 | 1 | 17 | [5] |
| WO-A | DTB-A | sources/source-a.dtb | /soc/clock-a@3000 | /soc/dev-a3@1200 | clocks | 2 | 1 | 1 | 17 | [6] |
| WO-B | DTB-B | sources/source-b.dtb | /other/clock-b@2000 | /other/dev-b@200 | clocks | 0 | 0 | 2 | 17 | [1, 2] |
