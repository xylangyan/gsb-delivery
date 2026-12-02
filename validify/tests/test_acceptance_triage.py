"""Tests for the permission-aware loan-rule triage layer.

These tests encode the GSB1109-PERSONAL-43920 acceptance scenarios:

* ENTRY-001 declares an external loan, the end-date field was delivered
  complete but is empty -> a real evidenced violation;
* ENTRY-002 is not a loan -> the rule passes even though the end-date field is
  not visible to the acceptance role;
* ENTRY-003's loan declaration is not public and there is no end-date evidence
  -> pending verification naming the exact fact to ask; adding one
  "本次不借调" approval credential determines it as pass;
* ENTRY-004 has an independently evidenced violation on another field (empty
  title via the unchanged full-field validify lane) together with a loan pending
  item; the evidenced error must not be swallowed.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

import validify
from validify.acceptance import (
    DEFAULT_DATA_DIR,
    LANE_FULL_FIELD,
    RULE_LOAN_ID,
    STATUS_PASS,
    STATUS_PENDING,
    STATUS_VIOLATION,
    CredentialBundle,
    PermissionDeclaration,
    PermissionGate,
    parse_entry,
    run_acceptance,
    run_scenario_checks,
)
from validify.tests.prepare_testdata import compile_test_rules


REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = DEFAULT_DATA_DIR if DEFAULT_DATA_DIR.exists() else REPO_ROOT / "acceptance_data"
ENTRIES_DIR = DATA_DIR / "entries"
PERMISSION_PATH = DATA_DIR / "permissions" / "field_permission_declaration.json"
CATALOG_RULES_PATH = DATA_DIR / "rules" / "catalog_validation_rules.json"
NO_LOAN_CREDENTIAL_PATH = DATA_DIR / "credentials" / "no_loan_approval_ENTRY-003.json"
BASELINE_CREDENTIALS_PATH = DATA_DIR / "credentials" / "approval_credentials.json"

ENTRY_FILES = {
    "ENTRY-001": ENTRIES_DIR / "ENTRY-001_loan_declared_missing_end_date.xml",
    "ENTRY-002": ENTRIES_DIR / "ENTRY-002_no_loan_end_date_hidden.xml",
    "ENTRY-003": ENTRIES_DIR / "ENTRY-003_loan_declaration_not_public_pending.xml",
    "ENTRY-004": ENTRIES_DIR / "ENTRY-004_other_field_violation_plus_pending.xml",
}


@pytest.fixture(scope="module")
def baseline_report():
    return run_acceptance(data_dir=DATA_DIR)


@pytest.fixture(scope="module")
def resolved_report():
    return run_acceptance(
        data_dir=DATA_DIR,
        credential_files=[BASELINE_CREDENTIALS_PATH, NO_LOAN_CREDENTIAL_PATH],
    )


def _loan_finding(report, entry_id):
    loans = [f for f in report.findings_for_entry(entry_id) if f.rule_id == RULE_LOAN_ID]
    assert len(loans) == 1
    return loans[0]


class TestLocalEntries:
    def test_four_local_entries_exist_and_parse(self):
        assert sorted(path.name for path in ENTRIES_DIR.glob("*.xml")) == sorted(
            path.name for path in ENTRY_FILES.values()
        )
        for entry_id, path in ENTRY_FILES.items():
            assert path.exists(), path
            entry = parse_entry(path)
            assert entry.entry_id == entry_id
            assert entry.root_source_line > 0

    def test_permission_declaration_and_rule_artifacts_present(self):
        declaration = PermissionDeclaration.load(PERMISSION_PATH)
        assert declaration.declaration_id == "PERM-CAT-ACCEPT-20261203-001"
        for entry_id in ENTRY_FILES:
            granted_fields = {grant["field"] for grant in declaration.entry_grants[entry_id]}
            assert {"loan_declaration_status", "loan_end_date"} <= granted_fields
        loan_rule = json.loads((DATA_DIR / "rules" / "loan_rule.json").read_text(encoding="utf-8"))
        assert loan_rule["rule_id"] == RULE_LOAN_ID


class TestPermissionGate:
    def test_denied_field_value_is_masked_even_if_raw_xml_contains_it(self):
        # ENTRY-003's original XML does contain an affirmative declaration and
        # an empty end date, but the acceptance role is not allowed to see them.
        raw_entry = parse_entry(ENTRY_FILES["ENTRY-003"])
        assert raw_entry.fields["loan_declaration_status"].value == "external_loan"

        declaration = PermissionDeclaration.load(PERMISSION_PATH)
        authorized = PermissionGate(declaration).authorize(raw_entry)

        assert authorized["loan_declaration_status"].access == "denied"
        assert authorized["loan_declaration_status"].value is None
        assert authorized["loan_end_date"].access == "denied"
        assert authorized["loan_end_date"].value is None

    def test_visible_complete_empty_end_date_is_reported_as_empty(self):
        entry = parse_entry(ENTRY_FILES["ENTRY-001"])
        authorized = PermissionGate(PermissionDeclaration.load(PERMISSION_PATH)).authorize(entry)
        end_date = authorized["loan_end_date"]
        assert end_date.access == "visible"
        assert end_date.delivery_state == "complete"
        assert end_date.value == ""
        assert end_date.is_empty_value is True

    def test_entry2_end_date_denied_but_declaration_visible_negative(self):
        entry = parse_entry(ENTRY_FILES["ENTRY-002"])
        authorized = PermissionGate(PermissionDeclaration.load(PERMISSION_PATH)).authorize(entry)
        assert authorized["loan_declaration_status"].access == "visible"
        assert authorized["loan_declaration_status"].value == "no_external_loan"
        assert authorized["loan_end_date"].access == "denied"


class TestScenarioOneTrueViolation:
    def test_entry1_is_evidenced_violation_routed_to_intake(self, baseline_report):
        finding = _loan_finding(baseline_report, "ENTRY-001")
        assert finding.status == STATUS_VIOLATION
        assert finding.code == "LOAN_END_DATE_MISSING"
        assert finding.disposition == "warehousing_intake"
        assert finding.severity == "error"
        assert finding.element_sourceline is not None
        assert finding.element_path.endswith("/loanEndDate")
        assert finding.evidence["loan_declaration"]["authorized_value"] == "external_loan"
        assert finding.evidence["loan_end_date"]["completeness_asserted"] is True

    def test_entry1_trace_links_entry_rule_and_permission(self, baseline_report):
        finding = _loan_finding(baseline_report, "ENTRY-001")
        trace = finding.trace
        assert trace["entry"]["entry_id"] == "ENTRY-001"
        assert Path(trace["entry"]["source_file"]).resolve() == ENTRY_FILES["ENTRY-001"].resolve()
        assert trace["rule"]["rule_id"] == RULE_LOAN_ID
        assert Path(REPO_ROOT, trace["rule"]["rule_ref"]).exists()
        perm = trace["permission_declaration"]
        assert perm["permission_declaration_id"] == baseline_report.permission_declaration_id
        grant_by_field = {ref["field"]: ref for ref in perm["grant_refs"]}
        assert grant_by_field["loan_end_date"]["access"] == "visible"
        assert grant_by_field["loan_end_date"]["delivery_state"] == "complete"
        assert grant_by_field["loan_declaration_status"]["access"] == "visible"

    def test_entry1_appears_in_intake_queue_and_not_pending(self, baseline_report):
        intake_ids = {f.entry_id for f in baseline_report.intake_queue}
        pending_ids = {f.entry_id for f in baseline_report.pending_queue}
        assert "ENTRY-001" in intake_ids
        assert "ENTRY-001" not in pending_ids


class TestScenarioTwoNotALoan:
    def test_entry2_passes_despite_hidden_end_date(self, baseline_report):
        finding = _loan_finding(baseline_report, "ENTRY-002")
        assert finding.status == STATUS_PASS
        assert finding.code == "LOAN_NOT_DECLARED"
        assert finding.disposition == "accepted_pass"
        grant_by_field = {ref["field"]: ref for ref in finding.trace["permission_declaration"]["grant_refs"]}
        assert grant_by_field["loan_end_date"]["access"] == "denied"
        assert grant_by_field["loan_declaration_status"]["access"] == "visible"
        assert baseline_report.findings_for_entry("ENTRY-002") == [finding]


class TestScenarioThreePendingAndCredentialResolution:
    def test_entry3_baseline_is_pending_with_named_fact_question(self, baseline_report):
        finding = _loan_finding(baseline_report, "ENTRY-003")
        assert finding.status == STATUS_PENDING
        assert finding.code == "LOAN_DECLARATION_NOT_DISCLOSED"
        assert finding.disposition == "business_question"
        assert finding.question is not None
        assert finding.question["fact_id"] == "FACT-LOAN-DECLARATION"
        assert finding.question["fact_field"] == "loan_declaration_status"
        assert "馆外借调声明" in finding.question["fact_label_zh"]
        assert "本次不借调" in finding.question["question_zh"]
        assert finding.question["ask_target_zh"]
        assert finding.evidence["loan_declaration"]["access"] == "denied"
        # The old bug would have produced a violation for this row.
        assert [f for f in baseline_report.findings_for_entry("ENTRY-003") if f.status == STATUS_VIOLATION] == []

    def test_baseline_credential_store_has_no_resolving_credential(self, baseline_report):
        assert "CRED-APPROVAL-NO-LOAN-ENTRY-003-001" not in baseline_report.credential_ids
        bundle = CredentialBundle.load_files([BASELINE_CREDENTIALS_PATH])
        assert bundle.no_loan_decision_for("ENTRY-003") is None

    def test_adding_one_no_loan_credential_resolves_entry3(self, resolved_report):
        finding = _loan_finding(resolved_report, "ENTRY-003")
        assert finding.status == STATUS_PASS
        assert finding.code == "LOAN_RESOLVED_BY_NO_LOAN_APPROVAL"
        credential = finding.evidence["resolving_credential"]
        assert credential["credential_id"] == "CRED-APPROVAL-NO-LOAN-ENTRY-003-001"
        assert credential["statement_zh"] == "本次不借调"
        assert credential["decision"] == "no_loan"
        assert "CRED-APPROVAL-NO-LOAN-ENTRY-003-001" in finding.trace["evidence_credential_ids"]

    def test_resolved_queue_removes_entry3_but_keeps_entry4_pending(self, resolved_report):
        pending_ids = {f.entry_id for f in resolved_report.pending_queue}
        assert "ENTRY-003" not in pending_ids
        assert "ENTRY-004" in pending_ids
        assert "ENTRY-001" in {f.entry_id for f in resolved_report.intake_queue}

    def test_baseline_report_is_not_mutated_by_resolved_run(self, baseline_report):
        assert _loan_finding(baseline_report, "ENTRY-003").status == STATUS_PENDING


class TestScenarioFourIndependentErrorNotSwallowed:
    def test_entry4_keeps_evidenced_title_error_and_loan_pending(self, baseline_report):
        findings = baseline_report.findings_for_entry("ENTRY-004")
        title_errors = [
            f for f in findings
            if f.lane == LANE_FULL_FIELD and f.message_id == "0002" and f.rule_id == "RULE-CAT-TITLE-NONEMPTY"
        ]
        assert len(title_errors) == 1
        title_finding = title_errors[0]
        assert title_finding.status == STATUS_VIOLATION
        assert title_finding.element_local_name == "title"
        assert title_finding.element_sourceline is not None
        assert title_finding.element_path.endswith("/title")
        assert Path(title_finding.trace["entry"]["source_file"]).exists()

        loan_finding = _loan_finding(baseline_report, "ENTRY-004")
        assert loan_finding.status == STATUS_PENDING

        statuses = {f.status for f in findings}
        assert STATUS_VIOLATION in statuses and STATUS_PENDING in statuses
        assert "ENTRY-004" in {f.entry_id for f in baseline_report.intake_queue}
        assert "ENTRY-004" in {f.entry_id for f in baseline_report.pending_queue}

        summary = next(s for s in baseline_report.entry_summaries if s.entry_id == "ENTRY-004")
        assert summary.evidenced_error_count == 1
        assert summary.pending_count == 1
        assert len(summary.finding_ids) == 2


class TestReportArtifactsAndChecks:
    def test_report_dict_is_json_serializable(self, baseline_report, tmp_path):
        payload = baseline_report.to_dict()
        encoded = json.dumps(payload, ensure_ascii=False)
        assert "ENTRY-001" in encoded and RULE_LOAN_ID in encoded
        output = tmp_path / "report.json"
        baseline_report.write_json(output)
        reloaded = json.loads(output.read_text(encoding="utf-8"))
        assert reloaded["permission_declaration_id"] == baseline_report.permission_declaration_id
        assert len(reloaded["findings"]) == len(baseline_report.findings)
        markdown = baseline_report.render_markdown()
        assert "交入仓组" in markdown and "待核" in markdown and "FACT-LOAN-DECLARATION" in markdown

    def test_scenario_checks_all_pass_with_and_without_credential(self, baseline_report, resolved_report):
        checks = run_scenario_checks(baseline_report, resolved_report)
        failed = [check for check in checks if not check.passed]
        assert failed == [], [f"{check.name}: {check.detail}" for check in failed]

    def test_runner_script_exits_zero_and_writes_reports(self, tmp_path):
        result = subprocess.run(
            [sys.executable, str(REPO_ROOT / "run_acceptance.py")],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        for filename in (
            "acceptance_report.json",
            "acceptance_report.md",
            "acceptance_report_resolved.json",
            "acceptance_report_resolved.md",
        ):
            assert (REPO_ROOT / filename).exists(), filename


class TestExistingFullFieldValidationCompatibility:
    def test_unchanged_validify_engine_still_runs_original_rules(self):
        result = validify.validate(
            str(REPO_ROOT / "validify" / "tests" / "test_rule_obligatory_subelements.xml"),
            validation_rules=compile_test_rules(),
            log_to_console=False,
        )
        assert len(result) == 1
        assert result[0]["message_id"] == "0006"

    def test_catalog_rules_drive_legacy_lane_and_only_entry4_title_fails(self):
        rules = json.loads(CATALOG_RULES_PATH.read_text(encoding="utf-8"))
        all_results = {}
        for entry_id, path in ENTRY_FILES.items():
            all_results[entry_id] = validify.validate(
                str(path), validation_rules=rules, message_lang="en", log_to_console=False
            )
        assert [r["message_id"] for r in all_results["ENTRY-004"]] == ["0002"]
        assert all_results["ENTRY-004"][0]["element_local_name"] == "title"
        for entry_id in ("ENTRY-001", "ENTRY-002", "ENTRY-003"):
            assert all_results[entry_id] == [], (entry_id, all_results[entry_id])
