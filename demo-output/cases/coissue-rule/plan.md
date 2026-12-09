# 正式兑现计划 · GSB1109-PERSONAL-62414-coissue-rule

- 生成时间：2026-12-10T08:00:00Z
- 计划状态：`ready_with_conflicts`
- 最多完整预约兑现：**0/1**
- 冲突登记：1 条（coissue_identity_mismatch×1）

## 兑现明细

| 预约 | 馆 | 书版 | 方式 | 票 | 批签 | 选定来源 | 号码 |
| --- | --- | --- | --- | --- | --- | --- | --- |

## 未兑现预约

| 预约 | 书版 | 原因码 | 原因 |
| --- | --- | --- | --- |
| RES-RULE-CO | ED-RULE | `coissue_identity_mismatch` | 预约 RES-RULE-CO（书版 ED-RULE）申请旧新号合发；旧新号虽互转（类 9787890000013），但两登记来源 SRC-X 与 SRC-Y 不一致；按规则拒绝合发。 |

## 票结果（按票原子）

| 票 | 批签 | 状态 | 兑现条目 | 说明 |
| --- | --- | --- | --- | --- |
| T-RULE | BG-RULE | `not_committed` | - | 当前预约集合未要求兑现本票清单 |

## 实际相冲登记

### CF-COISSUE-RES-RULE-CO `coissue_identity_mismatch` 资源 `9787890000013`

- 处置：`refused`；胜出票：`None`；让位票：[]；各方单独可办：None
- 事实：预约 RES-RULE-CO（书版 ED-RULE）申请旧新号合发；旧新号虽互转（类 9787890000013），但两登记来源 SRC-X 与 SRC-Y 不一致；按规则拒绝合发。
  - 方：ticket=`T-RULE` regs=['R-CR-O'] sources=['SRC-X'] editions=['ED-RULE'] numbers=['7-89000-001-4'] cabinets=['CAB-OLD'] solo=None
  - 方：ticket=`T-RULE` regs=['R-CR-N'] sources=['SRC-Y'] editions=['ED-RULE'] numbers=['978-7-89000-001-3'] cabinets=['CAB-NEW'] solo=None

