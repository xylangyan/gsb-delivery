#!/usr/bin/env python3
"""Run the permission-aware catalog acceptance scenario.

Produces two traceable report sets under the repository root:

* ``acceptance_report.json`` / ``acceptance_report.md``
    Baseline delivery: ENTRY-003's loan declaration is not public and no
    no-loan approval exists -> ENTRY-003 is ``pending_verification``.
* ``acceptance_report_resolved.json`` / ``acceptance_report_resolved.md``
    The same batch after adding the single approval credential
    ``credentials/no_loan_approval_ENTRY-003.json`` ("本次不借调") ->
    ENTRY-003 is determinable as ``pass``.

The script exits non-zero if any of the required scenario assertions fails.
"""

from __future__ import annotations

import sys
from pathlib import Path

from validify.acceptance import (
    DEFAULT_DATA_DIR,
    all_checks_passed,
    run_acceptance,
    run_scenario_checks,
)


REPO_ROOT = Path(__file__).resolve().parent
DATA_DIR = DEFAULT_DATA_DIR if DEFAULT_DATA_DIR.exists() else REPO_ROOT / "acceptance_data"
NO_LOAN_CREDENTIAL = DATA_DIR / "credentials" / "no_loan_approval_ENTRY-003.json"
BASELINE_CREDENTIALS = DATA_DIR / "credentials" / "approval_credentials.json"


def _print_summary(report, title: str) -> None:
    print("\n=== {} ===".format(title))
    summary = report.to_dict()["summary"]
    print("权限声明: {}".format(report.permission_declaration_id))
    print("规则: {}".format(report.loan_rule_id))
    print(
        "汇总: 条目 {entry_count} | finding {finding_count} | 违规(入仓) {violation_count} "
        "| 待核 {pending_count} | 通过 {passed_count}".format(**summary)
    )
    for entry_summary in report.entry_summaries:
        print(
            "  {entry_id}: 借调规则={loan_status}({loan_code}) | 错误={err} 待核={pending} 通过={passed} "
            "| 路由={queues}".format(
                entry_id=entry_summary.entry_id,
                loan_status=entry_summary.loan_status,
                loan_code=entry_summary.loan_code,
                err=entry_summary.evidenced_error_count,
                pending=entry_summary.pending_count,
                passed=entry_summary.passed_count,
                queues="、".join(entry_summary.queues),
            )
        )
    for finding in report.intake_queue:
        print("  [入仓] {} {} {}".format(finding.entry_id, finding.rule_id, finding.code))
    for finding in report.pending_queue:
        question = finding.question or {}
        print(
            "  [待核] {} {} -> 问事实 {}：{}".format(
                finding.entry_id,
                finding.rule_id,
                question.get("fact_id"),
                question.get("fact_label_zh"),
            )
        )
    for finding in report.passed_queue:
        print("  [通过] {} {} {}".format(finding.entry_id, finding.rule_id, finding.code))


def main() -> int:
    baseline = run_acceptance(data_dir=DATA_DIR)
    resolved = run_acceptance(
        data_dir=DATA_DIR,
        credential_files=[BASELINE_CREDENTIALS, NO_LOAN_CREDENTIAL],
    )

    baseline_json = REPO_ROOT / "acceptance_report.json"
    baseline_md = REPO_ROOT / "acceptance_report.md"
    resolved_json = REPO_ROOT / "acceptance_report_resolved.json"
    resolved_md = REPO_ROOT / "acceptance_report_resolved.md"

    baseline.write_json(baseline_json)
    baseline_md.write_text(baseline.render_markdown(), encoding="utf-8")
    resolved.write_json(resolved_json)
    resolved_md.write_text(resolved.render_markdown(), encoding="utf-8")

    _print_summary(baseline, "基线验收结果（未补 ENTRY-003 不借调凭据）")
    _print_summary(resolved, "补一条“本次不借调”批准凭据后的结果")

    checks = run_scenario_checks(baseline, resolved)
    print("\n=== 场景断言 ===")
    for check in checks:
        print("{}  {} {}".format("PASS" if check.passed else "FAIL", check.name, "- " + check.detail if check.detail and not check.passed else ""))

    print("\n报告已写出:")
    for path in (baseline_json, baseline_md, resolved_json, resolved_md):
        print("  {}".format(path))

    if not all_checks_passed(checks):
        print("\n存在未通过的场景断言。", file=sys.stderr)
        return 1
    print("\n全部场景断言通过：可定的已分流交入仓组，不确定项已指明待问事实。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
