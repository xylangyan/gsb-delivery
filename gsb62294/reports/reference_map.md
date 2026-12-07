# 本机原 Flow 复核：两个成品的真实引用图

## 旧口成品卷（`gsb62294/deliverables/old_port`）

- DataFlows `load + validate` 重开：通过；`dump_to_path` 二次转存重开：通过。
- 卷内资源与实际行数：`{"qc_order": 2, "D": 1, "unit": 1}`
- 真正被非空外键引用的资源：`D, unit`
- 外键边明细：
  - `qc_order[A].dict_ref = None` → `D.id` — **real_null**
  - `qc_order[C].dict_ref = 8` → `D.id` — **resolved**
  - `D[8].unit_id = 1` → `unit.id` — **resolved**
- 实际置空的外键单元格（CSV 空值经 schema 转型为 null）：`qc_order[A].dict_ref`

## 改版口成品卷（`gsb62294/deliverables/new_port`）

- DataFlows `load + validate` 重开：通过；`dump_to_path` 二次转存重开：通过。
- 卷内资源与实际行数：`{"qc_order": 2}`
- 真正被非空外键引用的资源：`无（所有外键单元格均为真实 null）`
- 外键边明细：
  - `qc_order[A].dict_ref = None` → `D.id` — **real_null**
  - `qc_order[B].dict_ref = None` → `D.id` — **real_null**
- 实际置空的外键单元格（CSV 空值经 schema 转型为 null）：`qc_order[A].dict_ref`; `qc_order[B].dict_ref`

## 跨口一致性

- 共同原行 A 在旧口与改版口成品中均为 `{order_id: 'A', dict_ref: None}`，逐列一致（同一正式空值决定）。
- 旧口真正引用 `D`（D8）与 `unit`（U）；改版口最优卷无任何非空外键边，不含 D/unit 行。
- 两个成品均不含同名旧资源 `legacy_D`（字符串键 `"7"`）。
