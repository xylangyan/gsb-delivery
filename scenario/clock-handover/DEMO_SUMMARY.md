# GSB1109-PERSONAL-62384 保号时钟移交 · 离线演示结果

## 场景矩阵

| 场景 | 结果 | 关键事实 |
| --- | --- | --- |
| 双票同时保 17（未补签） | `conflict` | 冲突 ['PC-17']；两侧 ['DTB-A:/soc/clock-a@3000', 'DTB-B:/other/clock-b@2000'] |
| 单分支 A 单独移交 | verification=PASS | DTB-A:/soc/clock-a@3000 → phandle 17；共享引用条目数 4 |
| 单分支 B 单独移交 | verification=PASS | DTB-B:/other/clock-b@2000 → phandle 17；共享引用条目数 1 |
| 接收树已有未锁同号 17 | `blocked` | 占用节点 `/legacy/clock-old@600` locked=False；阻断出件 |
| 同号冲突 + 局部补签 CS-A-1 | verification=PASS | 批准内替代编号 → 19；影响分支 ['BR-A'] |
| 双分支同时移交 + CS-B-1 | verification=PASS | /soc/clock-a@3000→17(preserved,原票)；/other/clock-b@2000→18(approved_fallback,['CS-B-1']) |
| 签/重开/再签 | state=`signed` | 事件 ['product_produced', 'product_signed', 'product_reopened', 'product_produced', 'product_signed']；归档 ['out-main/products/P1', 'out-main/products/P2'] |
| 无关树枝增长访问量 | independent=True | N=10:child_inspect=81,entered=5,unrelated_touched=0；N=200:child_inspect=81,entered=5,unrelated_touched=0；N=4000:child_inspect=81,entered=5,unrelated_touched=0 |

## 产物索引

- 工单逐条清单：`scenario/clock-handover/reports/work-order-items.md`
- 保号冲突报告：`scenario/clock-handover/out-conflict/conflict-report.md`
- 主成品 DTB/manifest/核验：`scenario/clock-handover/out-main/receive.handover.dtb`、`scenario/clock-handover/out-main/manifest.json`、`out-main/VERIFICATION.md`
- 双向回查表：`out-main/traceability.md`
- 局部补签闭包：`out-main/local-closure.json`、`out-collision/local-closure.json`
- 访问局部性证据：`locality-evidence.json`

