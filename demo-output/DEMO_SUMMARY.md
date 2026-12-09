# GSB1109-PERSONAL-62414 双柜 ISBN 兑现 · 离线演示结果

固定时钟：`2026-12-10T08:00:00Z`；验收检查：**17/17 通过**；名单凭据校验：{'main_old': True, 'main_new': True}

## 场景矩阵

| 场景 | 计划状态 | 兑现预约 | 冲突 | 关键事实 |
| --- | --- | --- | --- | --- |
| 主叙事：甲乙书版陷阱/合法合发/979 | `ready_with_conflicts` | 2 | 1 | 陷阱对=edition_conflict 且 T-TRAP-A/B 整票阻断；RES-QW-CO 同源合发、RES-979 兑现；旧汇总误路由 RES-YI←R-TRAP-OLD(ED-JIA) 见 main/legacy-comparison.md |
| 两柜五态分类 | `ready_with_conflicts` | 0 | 1 | 五态均有确定条目 |
| 多获准来源选一 | `ready` | 1 | 0 | 选定 SRC-C1 / R-CH1 |
| 同号争用相冲 | `ready_with_conflicts` | 1 | 1 | CF-NUMBER-001 胜出 T-NC-CO；各方单独可办=True |
| 整批许可争用 | `ready_with_conflicts` | 1 | 1 | CF-GRANT-001 胜出 T-GA |
| 合发身份规则拒绝 | `ready_with_conflicts` | 0 | 1 | COISSUE_IDENTITY_MISMATCH 登记并拒绝合发 |
| 局部撤票与读量局部性 | `withdrawn-local` | 1 | 0 | 撤票闭包 ['R-WD-CO-O', 'R-WD-CO-N', 'R-WD-979']；回退预约 ['RES-WD-979', 'RES-WD-CO']；撤后兑现 ['RES-OTHER']；读量独立=True |

## 产物索引

- 主成品：`main/plan.json`、`main/plan.md`、`main/old-cabinet-list.json`、`main/new-cabinet-list.json`、`main/conflict-report.md`、`main/legacy-comparison.md`
- 分场景：`cases/<case>/{plan.json,plan.md,case-result.json,old-cabinet-list.json,new-cabinet-list.json,conflict-report.md}`
- 局部性证据：`cases/withdrawal-locality/locality-evidence.json`、`cases/withdrawal-locality/withdrawal-result.json`、`cases/withdrawal-locality/plan-after.json`
- 验收回执：`verification.json`；汇总机器可读：`demo-evidence.json`
- 复跑：`.venv/bin/python -m cabinet_isbn.cli demo --out demo-output` 然后 `.venv/bin/python -m cabinet_isbn.cli verify`

