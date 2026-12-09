# 实际相冲报告 · GSB1109-PERSONAL-62414-number-contention

共登记 1 条冲突。冲突只在联合启用时由真实清单/许可争用产生。

## CF-NUMBER-001 · number_contention

- 争用资源：`9787302123453`
- 处置：`committed_winner_recorded`；胜出 `T-NC-CO`；阻断 ['T-NC-SOLO']
- 说明：号类 9787302123453 同时出现在 2 张可办票 ['T-NC-CO', 'T-NC-SOLO'] 的清单中；各票单独办理均可兑现，联合兑现会争用同一合法编号身份，登记为实际相冲。
- 当事方：
  - `T-NC-CO`：登记 ['R-NC-CO-O', 'R-NC-CO-N']；号码 ['7-302-12345-4', '978-7-302-12345-3']；书版 ['ED-NC']；来源 ['SRC-NC-CO']；柜台 ['CAB-NEW', 'CAB-OLD']；单独可办=True
  - `T-NC-SOLO`：登记 ['R-NC-DUP']；号码 ['978-7-302-12345-3']；书版 ['ED-NC']；来源 ['SRC-NC-DUP']；柜台 ['CAB-NEW']；单独可办=True

