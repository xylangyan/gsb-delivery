# 目录验收权限感知分流报告

- 批次：`personal-116-20261203 / GSB1109-PERSONAL-43920`
- 生成时间（UTC）：`2026-12-02T17:43:33.681712+00:00`
- 权限声明：`PERM-CAT-ACCEPT-20261203-001`
- 借调规则：`RULE-LOAN-EXTERNAL-END-DATE`
- 凭据来源：`/Users/guo/Documents/GSB/1109/batches/personal-116-20261203/control/questions/GSB1109-PERSONAL-43920/workspace/acceptance_data/credentials/approval_credentials.json`；`/Users/guo/Documents/GSB/1109/batches/personal-116-20261203/control/questions/GSB1109-PERSONAL-43920/workspace/acceptance_data/credentials/no_loan_approval_ENTRY-003.json`
- 已加载凭据：`CRED-APPROVAL-NO-LOAN-ENTRY-003-001`

## 总览

| 条目数 | finding 总数 | 确定违规（交入仓组） | 待核 | 确定通过 |
| --- | --- | --- | --- | --- |
| 4 | 5 | 2 | 1 | 2 |

## 条目分流总表

| 条目 | 原条目文件 | 借调规则判定 | 有证据错误数 | 待核数 | 通过数 | 路由 |
| --- | --- | --- | --- | --- | --- | --- |
| `ENTRY-001` | `ENTRY-001_loan_declared_missing_end_date.xml` | 确定违规（`LOAN_END_DATE_MISSING`） | 1 | 0 | 0 | 交入仓组 |
| `ENTRY-002` | `ENTRY-002_no_loan_end_date_hidden.xml` | 确定通过（`LOAN_NOT_DECLARED`） | 0 | 0 | 1 | 验收通过 |
| `ENTRY-003` | `ENTRY-003_loan_declaration_not_public_pending.xml` | 确定通过（`LOAN_RESOLVED_BY_NO_LOAN_APPROVAL`） | 0 | 0 | 1 | 验收通过 |
| `ENTRY-004` | `ENTRY-004_other_field_violation_plus_pending.xml` | 待核（`LOAN_DECLARATION_NOT_DISCLOSED`） | 1 | 1 | 0 | 交入仓组、退回业务核实（待核） |

## 一、交入仓组：确定违规（有证据，先交付入仓组）

### [确定违规] ENTRY-001 — RULE-LOAN-EXTERNAL-END-DATE

- 代码：`LOAN_END_DATE_MISSING`；通道：`permission_aware_loan`；处置：**交入仓组**
- 说明：条目 ENTRY-001 明确声明馆外借调（loanStatus=external_loan，第 15 行），但借调结束日期字段在授权可见范围内为空/缺失（loanEndDate 第 16 行，交付状态 complete；完整交付声明=是），确属缺少结束日期，违反规则 RULE-LOAN-EXTERNAL-END-DATE，应作为确定错误交入仓组。
- 定位：`/catalogRecord/loanDeclaration/loanEndDate`（源行 16）
- 追溯：原条目 `ENTRY-001`（`ENTRY-001_loan_declared_missing_end_date.xml`）；规则 `RULE-LOAN-EXTERNAL-END-DATE`（`acceptance_data/rules/loan_rule.json`）；权限声明 `PERM-CAT-ACCEPT-20261203-001`
  - 权限字段授权：loan_declaration_status=visible/complete, loan_end_date=visible/complete

### [确定违规] ENTRY-004 — RULE-CAT-TITLE-NONEMPTY

- 代码：`VALIDIFY-0002`；通道：`full_field_structure`；处置：**交入仓组**
- 说明：Element title does not contain any text, although it is not expected to be empty.
- 定位：`/catalogRecord/recordIdentity/title`（源行 14）
- validify 消息：`0002` Element title does not contain any text, although it is not expected to be empty.
- 追溯：原条目 `ENTRY-004`（`ENTRY-004_other_field_violation_plus_pending.xml`）；规则 `RULE-CAT-TITLE-NONEMPTY`（`acceptance_data/rules/catalog_validation_rules.json#title`）；权限声明 `PERM-CAT-ACCEPT-20261203-001`
  - 权限字段授权：title=visible/complete

## 二、待核：不确定部分，指明需要问哪个事实

### [待核] ENTRY-004 — RULE-LOAN-EXTERNAL-END-DATE

- 代码：`LOAN_DECLARATION_NOT_DISCLOSED`；通道：`permission_aware_loan`；处置：**退回业务核实（待核）**
- 说明：条目 ENTRY-004 的馆外借调声明未对验收角色公开（访问状态 denied，交付状态 not_public），且无借调结束日期证据、无“本次不借调”批准凭据；不能判定规则 RULE-LOAN-EXTERNAL-END-DATE，旧逻辑在此类行上误报“缺结束日期”，现列待核并指明需核实的事实 FACT-LOAN-DECLARATION。
- 定位：`/catalogRecord/loanDeclaration/loanStatus`（源行 17）
- **待问事实**：`FACT-LOAN-DECLARATION`（馆外借调声明），向 条目著录责任人与馆外借调审批岗 核实
  - 问题：该条目本次是否存在馆外借调？请核实并补充公开的借调声明字段；若本次不借调，请补交一条“本次不借调”批准凭据；若确有馆外借调，请补充借调结束日期。
  - 需要的证据：公开的馆外借调声明；“本次不借调”批准凭据；馆外借调结束日期
- 追溯：原条目 `ENTRY-004`（`ENTRY-004_other_field_violation_plus_pending.xml`）；规则 `RULE-LOAN-EXTERNAL-END-DATE`（`acceptance_data/rules/loan_rule.json`）；权限声明 `PERM-CAT-ACCEPT-20261203-001`
  - 权限字段授权：loan_declaration_status=denied/not_public, loan_end_date=denied/not_disclosed

## 三、确定通过

### [确定通过] ENTRY-002 — RULE-LOAN-EXTERNAL-END-DATE

- 代码：`LOAN_NOT_DECLARED`；通道：`permission_aware_loan`；处置：**验收通过**
- 说明：条目 ENTRY-002 的借调声明字段可见且值为“no_external_loan”（本次不借调），规则 RULE-LOAN-EXTERNAL-END-DATE 的前件“声明馆外借调”不成立；结束日期字段访问状态为 denied，无需该字段即可判定通过。
- 定位：`/catalogRecord/loanDeclaration/loanStatus`（源行 14）
- 追溯：原条目 `ENTRY-002`（`ENTRY-002_no_loan_end_date_hidden.xml`）；规则 `RULE-LOAN-EXTERNAL-END-DATE`（`acceptance_data/rules/loan_rule.json`）；权限声明 `PERM-CAT-ACCEPT-20261203-001`
  - 权限字段授权：loan_declaration_status=visible/complete, loan_end_date=denied/not_disclosed

### [确定通过] ENTRY-003 — RULE-LOAN-EXTERNAL-END-DATE

- 代码：`LOAN_RESOLVED_BY_NO_LOAN_APPROVAL`；通道：`permission_aware_loan`；处置：**验收通过**
- 说明：条目 ENTRY-003 的馆外借调声明对验收角色不可见，但已补充批准凭据 CRED-APPROVAL-NO-LOAN-ENTRY-003-001（本次不借调），以权威否定事实确定本次不借调，规则 RULE-LOAN-EXTERNAL-END-DATE 前件不成立，判定通过。
- 定位：`/catalogRecord/loanDeclaration/loanStatus`（源行 18）
- 追溯：原条目 `ENTRY-003`（`ENTRY-003_loan_declaration_not_public_pending.xml`）；规则 `RULE-LOAN-EXTERNAL-END-DATE`（`acceptance_data/rules/loan_rule.json`）；权限声明 `PERM-CAT-ACCEPT-20261203-001`
  - 权限字段授权：loan_declaration_status=denied/not_public, loan_end_date=denied/not_disclosed
  - 关联凭据：CRED-APPROVAL-NO-LOAN-ENTRY-003-001

## 复现方式

```bash
.venv/bin/python run_acceptance.py
```

基线报告为 `acceptance_report.json` / `acceptance_report.md`；
补充 `credentials/no_loan_approval_ENTRY-003.json` 后的报告为
`acceptance_report_resolved.json` / `acceptance_report_resolved.md`。
