# 实际相冲报告 · GSB1109-PERSONAL-62414-grant-contention

共登记 1 条冲突。冲突只在联合启用时由真实清单/许可争用产生。

## CF-GRANT-001 · batch_permission_contention

- 争用资源：`BG-WHOLE`
- 处置：`committed_winner_recorded`；胜出 `T-GA`；阻断 ['T-GB']
- 说明：批签 BG-WHOLE 是单一整批许可（exclusive_whole_batch），同时被 2 张票 ['T-GA', 'T-GB'] 启用；各票单独使用均可办，联合启用争用同一份整批许可，登记为实际相冲。
- 当事方：
  - `T-GA`：登记 ['R-GA']；号码 ['7-100-00001-7']；书版 ['ED-GA']；来源 ['SRC-GA']；柜台 ['CAB-OLD']；单独可办=True
  - `T-GB`：登记 ['R-GB']；号码 ['7-5000-0007-3']；书版 ['ED-GB']；来源 ['SRC-GB']；柜台 ['CAB-OLD']；单独可办=True

