# 目录验收 · 馆外借调结束日期规则（GSB1109-PERSONAL-43920）

本目录是 `validify` 上的一个**权限感知分流**业务场景夹具与规则资产。
场景背景：目录验收只允许查看部分 XML 字段（由权限声明授权）。业务规则
`RULE-LOAN-EXTERNAL-END-DATE` 要求“声明馆外借调则必须有借调结束日期”。
旧实现看不到借调声明字段时，把所有行都报成“缺结束日期”；新实现按
**违规 / 通过 / 待核** 三态判定，能定的交入仓组，不确定的指出需要问哪个事实，
并接受批准凭据补证。

## 四条本地条目

| 条目 | 文件 | 场景 | 基线判定 |
| --- | --- | --- | --- |
| `ENTRY-001` | `entries/ENTRY-001_loan_declared_missing_end_date.xml` | 声明馆外借调（`loanStatus=external_loan`），`loanEndDate` 为空；权限声明明确结束日期字段 `visible/complete`（已完整交付） | `violation` / `LOAN_END_DATE_MISSING`，交入仓组 |
| `ENTRY-002` | `entries/ENTRY-002_no_loan_end_date_hidden.xml` | 借调声明可见且为 `no_external_loan`（不符合借调）；结束日期字段 `denied`（不可见） | `pass` / `LOAN_NOT_DECLARED` |
| `ENTRY-003` | `entries/ENTRY-003_loan_declaration_not_public_pending.xml` | 借调声明与结束日期均 `denied`（声明未公开、无结束日期证据），基线无批准凭据 | `pending_verification` / `LOAN_DECLARATION_NOT_DISCLOSED`，问事实 `FACT-LOAN-DECLARATION` |
| `ENTRY-004` | `entries/ENTRY-004_other_field_violation_plus_pending.xml` | 同一行：`title` 为空被现有全字段校验判 `0002`（`RULE-CAT-TITLE-NONEMPTY`）；借调字段同样不可见 | 同时有 `violation`（空题名，交入仓组）与 `pending_verification`（借调待核），两条 finding 并存 |

## 权限声明与凭据

- `permissions/field_permission_declaration.json` — 权限声明
  `PERM-CAT-ACCEPT-20261203-001`：定义每个 XML 字段的 XPath、中文标签，以及
  每个条目的字段授权（`access=visible|denied`）与交付状态
  （`delivery_state=complete|not_disclosed|not_public`）。判定层只通过
  `validify.acceptance.PermissionGate` 读字段，被拒字段的值不会进入判定。
- `credentials/approval_credentials.json` — 基线凭据库（空）。
- `credentials/no_loan_approval_ENTRY-003.json` — 场景三要求补充的**唯一一条**
  批准凭据：`loan_decision_approval` / `decision=no_loan` / 声明“本次不借调”，
  指向 `ENTRY-003`。加载后 `ENTRY-003` 由待核确定为 `pass`
  （`LOAN_RESOLVED_BY_NO_LOAN_APPROVAL`）。

## 规则资产

- `rules/loan_rule.json` — 借调规则的机器可读规格：规则编号、前件/后件字段、
  三态决策表、待问事实模板与凭据消解方式。
- `rules/catalog_validation_rules.json` — 直接传给 `validify.validate` 的
  全字段结构规则（与 README 中的规则字典格式一致），驱动兼容 lane；
  在本批夹具上仅 `ENTRY-004` 的空 `title` 产生一条 `0002`。
- `rules/rule_registry.json` — 把 `validify` 的 `message_id` 绑定到业务规则编号、
  中文标题与处置队列，保证结果可追溯到规则。

## 运行与验证

```bash
# 端到端：生成 acceptance_report.{json,md} 与 acceptance_report_resolved.{json,md}，
# 并执行 13 条场景断言（失败时退出码非 0）
.venv/bin/python run_acceptance.py

# 测试（原有 20 条 validify 测试 + 新增 20 条验收分流测试）
.venv/bin/python -m pytest validify/tests -q
```

## 结果追溯

每条 finding 的 `trace` 都包含：

- `entry`：`entry_id`、原条目 XML 绝对路径、根元素与源行；finding 自身带
  `element_path` 与 `element_sourceline`；
- `rule`：业务规则编号（如 `RULE-LOAN-EXTERNAL-END-DATE`）与规则规格文件引用；
- `permission_declaration`：权限声明编号 `PERM-CAT-ACCEPT-20261203-001` 及
  本次判定实际使用的字段授权明细（字段、XPath、access、delivery_state）；
- `evidence_credential_ids`：消解所用批准凭据（如有）；
- `validation_lane`：`permission_aware_loan`（三态借调规则）或
  `full_field_structure`（未改动的 `validify.validate` 全字段校验）。

报告按三个队列组织：`warehousing_intake`（交入仓组）、
`business_question`（待核，含 `question` 指明事实、责任人与所需证据）、
`accepted_pass`（确定通过）。
