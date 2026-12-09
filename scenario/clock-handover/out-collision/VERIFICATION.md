# 成品独立核验报告

结论：**全部通过**

| 检查 | 结果 | 证据 |
| --- | --- | --- |
| 成品 DTB 与 manifest 存在且哈希一致 (`artifact_files`) | PASS | dtb=scenario/clock-handover/out-collision/receive.handover.dtb sha256=9daf1e052df015cd799239ee35a327718c94a55ee8266f7362e5c35f9e244b7a |
| 输出 DTB 可被 pyfdt 重新解析 (`dtb_parseable`) | PASS |  |
| 接收树原有节点与全部属性（含容量字 17）逐值保持 (`receive_base_untouched`) | PASS |  |
| 输出树内每个 phandle 值唯一（两个提供者不借同一号） (`phandle_unique`) | PASS | {} |
| 每条活动引用恰好出现一次改写并唯一对上获准提供者 (`coverage_bijection`) | PASS | active=4 rewrites=4 |
| 仅授权 phandle 单元被改写，参数单元与其余字原值保留且引用可回查 (`rewrite_cells_exact`) | PASS |  |
| 同源真实时钟的多条引用共享同一接收提供者；提供者其余属性随源保值 (`provider_identity_and_sharing`) | PASS |  |
| 源路径与接收路径在成品 manifest 中双向可回查 (`bidirectional_traceability`) | PASS |  |
| 普通容量字（含恰好等于 17 者）保持原值且未被当作 phandle 改写 (`ordinary_capacity_words`) | PASS | all capacity properties preserved |

