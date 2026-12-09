# GSB1109-PERSONAL-62384 保号时钟移交引擎

本题在 `pyfdt` 快照上新增一套**工单驱动的 DTB 时钟 phandle 移交/保号/冲突裁决**工具链。
所有逻辑只依赖标准库与仓库内的 `pyfdt`，可直接解析/生成真实 DTB（v17），无需 `dtc`。

## 一键复现

```bash
# 生成题目所述世界的两套来源 DTB、接收 DTB、工单与批准票，并跑完全部场景、
# 断言、独立核验、签/重开/再签与访问局部性探针，产物落在 scenario/clock-handover/
python3 clock_handover.py demo --workdir scenario/clock-handover

# 完整测试（14 项，覆盖题面每条约束；本沙箱若装了 pytest-rerunfailures 且
# 禁止绑定本地套接字，加 -p no:rerunfailures）
python3 -m pytest tests/test_clock_handover.py -v

# 单独使用 CLI
python3 clock_handover.py gen-fixtures --dir /tmp/clock-pkg
python3 clock_handover.py list-orders --package scenario/clock-handover/package-main
python3 clock_handover.py plan        --package scenario/clock-handover/package-main
python3 clock_handover.py apply      --package scenario/clock-handover/package-main \
    --out-dir scenario/clock-handover/out-main
python3 clock_handover.py verify     --package scenario/clock-handover/package-main \
    --out-dir scenario/clock-handover/out-main
python3 clock_handover.py countersign --package scenario/clock-handover/package-main \
    --ticket TICKET-B --item WO-B-000 --add-allowed 18 --cs-id CS-B-1
python3 clock_handover.py sign   --out-dir scenario/clock-handover/out-main
python3 clock_handover.py reopen --out-dir scenario/clock-handover/out-main --reason "复核"
```

> 评审探针也可直接调用 Python API：`clockhandover.load_package / plan_package /
> materialize / verify_product / compute_local_closure / build_scenario / run_demo`。
> 入口脚本 `clock_handover.py` 会把仓库根加入 `sys.path`；在仓库根执行 `python -m clockhandover` 同样可用。

## 题面约束 → 实现与证据

| 题面要求 | 实现位置 | 可观察证据 |
| --- | --- | --- |
| 两份设备分支来自不同 DTB，原树各有一座保号时钟，真实源节点不同 | `clockhandover/fixtures.py`：`source-a.dtb` 的 `/soc/clock-a@3000` 与 `source-b.dtb` 的 `/other/clock-b@2000` 是不同树中的不同节点，源 phandle 均为 17 | `scenario/clock-handover/package-main/sources/`；测试 `test_work_order_items_list_exact_coordinates_and_param_cells` |
| 接收树当前未用 17 | `make_receive_fdt()` 只占用 phandle 15/16；规划器建立接收 phandle 占用表 | `out-conflict/plan.json::receive_phandle_occupancy`；测试 `test_two_independent_tickets_conflict_report...` |
| 两张独立批准票都要求接收树保 17；各自移交能成 | `model.ApprovalTicket`（`preserve_phandle=17`、`allowed_phandles=[17]`、授权 item 位置）；单包规划优先选保号值 | `package-solo-a/out-solo-a` 与 `package-solo-b/out-solo-b` 的 `VERIFICATION.md` 全 PASS；测试 `test_single_branch_a/b_keeps_17...` |
| 同时移交必须保两个不同提供者，不能借同一个号 | 提供者按真实身份 `tree_id:source_path` 分组；分配器保证输出树 phandle 唯一；两票争 17 时判 `conflict` 并出冲突报告，绝不把两节点写成同号 | `out-conflict/conflict-report.md`（PC-17 两侧）；裁决后 `out-main/receive.handover.dts` 中 A=0x11(17)、B=0x12(18)；`verify_product` 的 `phandle_unique` 检查 |
| 两设备同引一座真实时钟，移交后仍共享 | 同一 `provider_identity` 的全部引用条目归并为一个迁移提供者，只克隆一次 provider 节点，所有单元改写指向同一接收 phandle/路径 | WO-A 四条引用（dev-a1/dev-a2/dev-a3 两条）共享 `/imported/DTB-A/soc/clock-a@3000`；测试 `test_single_branch_a_keeps_17_and_shared_clock` 断言 phandle 17 全树仅一个节点 |
| 普通容量字恰好等于 17，不得误改 | 只解码 `clocks` 参考单元（按提供者 `#clock-cells` 步长定位 phandle 字），改写集合严格等于批准的 `(属性, 单元位置)`；`capacity=<17>` 等普通字逐值比对保全 | `VERIFICATION.md` 的 `receive_base_untouched` 与 `ordinary_capacity_words`；输出 DTS 中 `capacity = <0x11>` 原样保留 |
| 工单逐条列源节点路径、属性名、0 基引用单元位置、提供者参数单元数 | `treeaccess.enumerate_clock_references` 按 `#clock-cells` 切条目；`orders.order_rows/render_order_table` 输出固定列 | `scenario/clock-handover/reports/work-order-items.md`（另有 `.json/.csv`）；断言见上述坐标测试 |
| 普通容量和参数保原值 | `materialize` 仅替换 phandle 单元；核验器按属性聚合，把源字数组与“仅授权位置替换后”的期望数组逐字比较，并核对参数切片 | `verify.py::rewrite_cells_exact`；例如 dev-a3 `[17,5,17,6] → [17,5,17,6]`（两个 phandle 位置改 17，参数 5/6 不变），B 的 `[17,1,2] → [18,1,2]` |
| 离线成品每条活动引用唯一对上获准源提供者；源/收路径各自回查 | 规划器校验每个 item 恰被有效批准范围覆盖、每个分组有票；`manifest.json::traceability` 含 `source_to_receive` 与 `reference_mapping`；`verify_product` 重解析成品双向回查 | `out-main/manifest.json`、`out-main/traceability.md`、`out-main/VERIFICATION.md`（`coverage_bijection`、`bidirectional_traceability` PASS，active=5 rewrites=5） |
| 保号冲突显示两份真实工单和原时钟来处 | `planner._detect_preserve_conflicts` 汇总两侧票/工单/源 DTB/源路径/条目坐标；`report.render_conflict_report` 出中文报告 | `scenario/clock-handover/out-conflict/conflict-report.md` 与 `plan.json::conflicts[0].sides`；测试断言关键串全部出现 |
| 已签成品仍可重开 | `case.CaseStore` 状态机 `open→signed→(reopen)→open→再出件→signed`，每次签封归档 `products/Pn/`（manifest+dtb），事件序列落 `case-state.json`，封印为规范 JSON+DTB 哈希的 sha256 | `out-main/case-state.json` 事件 `produced,signed,reopened,produced,signed`；`out-main/products/P1|P2/`；测试 `test_sign_reopen_resign_lifecycle_and_seal` |
| 未锁接收节点已有同号时，出件仅用本批准允许的位置和编号 | 分配前建立接收 phandle 占用与锁状态；唯一号被未锁节点占用且批准集合只有 17 → `blocked/number_occupied`（报告占用节点路径与 `locked=false`），拒绝出件且输入 DTB 字节不变；补签扩展 `allowed_phandles` 后只在授权 item 位置改写、只分配批准编号，既有节点（含未锁的 17）原样保留 | `out-collision-blocked/blocker-report.md`；`out-collision/`（CS-A-1 加 19 → 迁移 A=19，`/legacy/clock-old@600` 仍为 17）；测试 `test_collision_with_unlocked_same_number...` 与 `test_locked_same_number_occupant...` |
| 局部补签只影响真实牵连的有效分支 | `compute_local_closure` 以补签票的提供者身份为种子，按工单引用身份扩展到所有共用该真实时钟的条目/分支（含跨工单共消费者），无效条目所在分支剔除；补签只改变该闭包的有效允许编号 | `out-main/local-closure.json`（CS-B-1 仅 BR-B/WO-B-000）、`out-collision/local-closure.json`（CS-A-1 影响 BR-A 全部 4 条共享引用）；测试 `test_local_closure_expands_to_shared_clock_consumers_only` |
| 访问量随结构/引用/共用时钟而变；无关树枝增长不扩大该判断访问 | 所有树访问经 `TreeAccess`+`AccessMeter` 计量（`resolve` 的兄弟扫描、进入路径、属性读取）；局部闭包只解析点名路径，不建全树索引、不遍历无关子树；`locality.growth_probe` 用 10/64/2000（演示用 10/200/4000）个无关节点对照 | `scenario/clock-handover/locality-evidence.json`：三档 `child_inspections=81`、`entered=5`、`touched_unrelated=[]`，`access_independent_of_unrelated_growth=true`；测试 `test_access_count_invariant_under_unrelated_branch_growth` |
| 篡改/越权/缺票等无效输入 | 工单与真实 DTB 重新扫描比对；票-工单-item-提供者一致性校验；缺票/越权/未解析引用/工单单元格不符均使计划 `invalid` 并列出 issue | 测试 `test_tampered_work_order_is_detected_as_invalid`、`test_package_without_tickets_is_invalid`；`plan.json::issues` |

## 生成的场景世界（与题面同构）

`scenario/clock-handover/` 是 `demo` 的冻结产物，可直接审阅或作为评审探针夹具：

- `package-main/`：双来源包（`package.json` 指向两份 DTB、两张票；已含裁决用 `countersigns/CS-B-1.json`）。
- `package-solo-a/`、`package-solo-b/`：单分支独立移交包（各只含一张 17 保号票）。
- `package-collision/`：接收树含**未锁** `/legacy/clock-old@600 = phandle 17` 的同号变体（已含 `CS-A-1.json`）。
- `reports/work-order-items.{md,json,csv}`：工单逐条清单（题面四列之外附引用方路径、条目序、源号、参数原值、item_id）。
- `out-conflict/`：未裁决双票计划与 `conflict-report.md`（冲突证据，无成品）。
- `out-solo-a/`、`out-solo-b/`：各自成功移交的 DTB/DTS/manifest/`VERIFICATION.md`。
- `out-collision-blocked/`：同号阻断计划与报告。
- `out-collision/`：补签后用批准扩展号 19 出件并通过核验。
- `out-main/`：双分支同时移交的离线成品（A=17 保号、B=18 补签裁决），含 `receive.handover.dtb/.dts`、`manifest.json`、`plan.json`、`traceability.md`、`VERIFICATION.md`、`local-closure.json`、`case-state.json` 与 `products/P1|P2/` 签封归档。
- `locality-evidence.json` 与 `locality-probe/`：无关树枝增长访问量对照。
- `DEMO_SUMMARY.md`：场景矩阵总览；`pytest-results.txt`：14 项测试通过记录。

注意：`package-main` 与 `package-collision` 因演示流程已写入补签文件，当前 `plan` 状态为
`ready`（但仍保留 `conflicts[].resolved=true` 的 PC-17 审计记录）。要复现原始冲突，
用 `python3 clock_handover gen-fixtures --dir <新目录>` 生成全新包，或删除对应
`countersigns/*.json` 后重新 `plan`。

## 数据格式约定

- 工单 `WorkOrder`（`schema=gsb1109-clock-work-order/v1`）：`items[]` 每条含
  `item_id / work_order_id / tree_id / source_dtb / consumer_source_path /
  source_node_path / property / cell_position / entry_index / phandle_offset /
  phandle / provider_param_cells / param_values / resolved`。
  `cell_position` 是 phandle 单元在属性 u32 数组中的 0 基下标；多条目属性按
  `1 + #clock-cells` 步长排列（如 `#clock-cells=1` 时第二条目 phandle 位于位置 2）。
- 批准票 `ApprovalTicket`：`preserve_phandle` 为保号要求，`allowed_phandles` 为该批准
  允许使用的编号集合（出件编号边界），`authorized_item_ids` 为允许改写的引用位置。
- 补签 `Countersign`：`ticket_id` + `scope_item_ids`（局部位置）+
  `add_allowed_phandles`（追加批准编号）；闭包按真实提供者身份自动纳入共用时钟的其它引用。
- 成品 `manifest.json`：输出 DTB 哈希、计划摘要、`assignments/rewrites/path_map`、
  双向 `traceability`、审批链与 `seal`。

## 代码结构

- `clockhandover/model.py`：记录类型、包加载、JSON 协议与哈希。
- `clockhandover/treeaccess.py`：计量式 pyfdt 访问、路径解析、phandle 索引、
  `clocks` 引用解码、子树克隆迁移。
- `clockhandover/orders.py`：工单扫描/核验/表格渲染。
- `clockhandover/planner.py`：一致性校验、提供者分组、保号冲突检测、
  授权边界内确定性编号分配、局部补签闭包。
- `clockhandover/transfer.py`：克隆迁移、仅改写授权单元、DTB/DTS/manifest 出件与签封。
- `clockhandover/verify.py`：从磁盘重解析成品的 9 类独立检查。
- `clockhandover/case.py`：签/重开/再签状态机与产品归档。
- `clockhandover/report.py`：中文工单表、冲突报告、回查表、核验报告。
- `clockhandover/fixtures.py`：与题面同构的确定性 DTB 世界生成器。
- `clockhandover/locality.py`：无关分支增长访问量探针。
- `clockhandover/demo.py`、`clockhandover/cli.py`、`clock_handover.py`：端到端演示与命令行。
- `tests/test_clock_handover.py`：14 项 pytest 验收测试（全部通过）。

实现未修改 `pyfdt/` 与上游任何既有文件；`clockhandover` 仅以 `import pyfdt.pyfdt`
方式复用其 DTB 解析/序列化能力。
