"""Permission-aware acceptance triage for catalog XML deliveries.

The legacy :func:`validify.validate` engine checks a complete XML tree against
structure rules and always reports problems it can see.  Catalog acceptance,
however, is only allowed to inspect a declared subset of XML fields
(see ``acceptance_data/permissions/field_permission_declaration.json``).

For the business rule ``RULE-LOAN-EXTERNAL-END-DATE`` ("a declared off-site
loan requires a loan end date") this module implements a three-state decision
that the old all-fields path could not express:

* ``violation``           - the rule antecedent is visibly affirmative and the
                             required fact is provably missing;
* ``pass``                 - the antecedent is visibly negative, the required
                             fact is present, or an authoritative approval
                             credential resolves the uncertainty;
* ``pending_verification``- the decisive field is not disclosed to the
                             acceptance role and no resolving evidence exists;
                             the finding names the exact fact to ask for.

Every finding carries traceability back to the original entry (file, entry id,
source line/path), the rule (id and spec reference) and the permission
declaration (id plus the exact field grants used).  The unchanged full-field
validation engine runs as a second lane so evidenced errors on other fields are
never swallowed by a pending loan item on the same row.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, asdict, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .validify import validate as run_validify
from .validify import get_element_path


REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATA_DIR = REPO_ROOT / "acceptance_data"

PERMISSION_DECLARATION_PATH = Path("permissions") / "field_permission_declaration.json"
LOAN_RULE_PATH = Path("rules") / "loan_rule.json"
CATALOG_RULES_PATH = Path("rules") / "catalog_validation_rules.json"
RULE_REGISTRY_PATH = Path("rules") / "rule_registry.json"
DEFAULT_CREDENTIALS_PATH = Path("credentials") / "approval_credentials.json"

RULE_LOAN_ID = "RULE-LOAN-EXTERNAL-END-DATE"

STATUS_VIOLATION = "violation"
STATUS_PASS = "pass"
STATUS_PENDING = "pending_verification"

STATUS_LABELS_ZH = {
    STATUS_VIOLATION: "确定违规",
    STATUS_PASS: "确定通过",
    STATUS_PENDING: "待核",
}

DISPOSITION_INTAKE = "warehousing_intake"
DISPOSITION_QUESTION = "business_question"
DISPOSITION_PASS = "accepted_pass"

DISPOSITION_LABELS_ZH = {
    DISPOSITION_INTAKE: "交入仓组",
    DISPOSITION_QUESTION: "退回业务核实（待核）",
    DISPOSITION_PASS: "验收通过",
}

LANE_LOAN = "permission_aware_loan"
LANE_FULL_FIELD = "full_field_structure"

#: Relative ElementPath bindings for the local catalog entry schema.
FIELD_XPATHS: Dict[str, str] = {
    "catalog_record_id": "@entryId",
    "catalog_id": "recordIdentity/catalogId",
    "title": "recordIdentity/title",
    "loan_declaration_status": "loanDeclaration/loanStatus",
    "loan_end_date": "loanDeclaration/loanEndDate",
}

ELEMENT_TO_FIELD_KEY: Dict[str, str] = {
    "catalogRecord": "catalog_record_id",
    "catalogId": "catalog_id",
    "title": "title",
    "loanStatus": "loan_declaration_status",
    "loanEndDate": "loan_end_date",
}


def load_json(path: Path) -> Any:
    """Load a UTF-8 JSON artifact."""
    return json.loads(Path(path).read_text(encoding="utf-8"))


@dataclass
class FieldObservation:
    """Raw observation of one field in the original local entry XML."""

    key: str
    xpath: str
    xml_present: bool
    value: Optional[str]
    source_line: Optional[int]
    element_path: Optional[str]


@dataclass
class EntryRecord:
    """A local catalog entry parsed from its original XML file."""

    entry_id: str
    source_path: Path
    root_tag: str
    root_source_line: int
    fields: Dict[str, FieldObservation] = field(default_factory=dict)


def parse_entry(source_path: Path) -> EntryRecord:
    """Parse one entry XML file and observe the bound fields with source lines."""
    from lxml import etree

    source_path = Path(source_path)
    tree = etree.parse(str(source_path))
    root = tree.getroot()

    entry_id = root.get("entryId") or source_path.stem.split("_")[0]
    observations: Dict[str, FieldObservation] = {}

    for field_key, binding in FIELD_XPATHS.items():
        if binding.startswith("@"):
            attribute_name = binding[1:]
            attribute_present = attribute_name in root.attrib
            root_local_name = etree.QName(root).localname
            observations[field_key] = FieldObservation(
                key=field_key,
                xpath="/{}@{}".format(root_local_name, attribute_name),
                xml_present=attribute_present,
                value=root.get(attribute_name),
                source_line=root.sourceline,
                element_path="/{}/@{}".format(root_local_name, attribute_name),
            )
            continue

        element = root.find(binding)
        if element is None:
            observations[field_key] = FieldObservation(
                key=field_key,
                xpath=binding,
                xml_present=False,
                value=None,
                source_line=None,
                element_path=None,
            )
        else:
            text_value = element.text
            observations[field_key] = FieldObservation(
                key=field_key,
                xpath=binding,
                xml_present=True,
                value=text_value.strip() if text_value is not None else "",
                source_line=element.sourceline,
                element_path=get_element_path(element),
            )

    return EntryRecord(
        entry_id=entry_id,
        source_path=source_path,
        root_tag=root.tag,
        root_source_line=root.sourceline,
        fields=observations,
    )


@dataclass
class AuthorizedField:
    """A field as seen through the permission declaration gate.

    Denied fields never carry their raw value: ``value`` is always ``None``
    for ``access != "visible"`` so the loan decision cannot peek.
    """

    key: str
    label_zh: str
    xpath: str
    access: str
    delivery_state: str
    value: Optional[str]
    source_line: Optional[int]
    element_path: Optional[str]
    grant: Optional[Dict[str, Any]]

    @property
    def is_visible(self) -> bool:
        return self.access == "visible"

    @property
    def is_empty_value(self) -> bool:
        return self.is_visible and (self.value is None or self.value.strip() == "")


class PermissionDeclaration:
    """Loaded field-permission declaration (the authority for field visibility)."""

    def __init__(self, data: Dict[str, Any]):
        self.data = data
        self.declaration_id: str = data["permission_declaration_id"]
        self.title_zh: str = data.get("title_zh", "")
        self.role: str = data.get("role", "")
        self.default_access: str = data.get("default_access", "deny")
        self.field_definitions: Dict[str, Any] = data.get("field_definitions", {})
        self.entry_grants: Dict[str, List[Dict[str, Any]]] = data.get("entry_grants", {})

    @classmethod
    def load(cls, path: Path) -> "PermissionDeclaration":
        return cls(load_json(path))

    def grant_for(self, entry_id: str, field_key: str) -> Optional[Dict[str, Any]]:
        for grant in self.entry_grants.get(entry_id, []):
            if grant.get("field") == field_key:
                return grant
        return None

    def xpath_for(self, field_key: str) -> str:
        definition = self.field_definitions.get(field_key, {})
        return definition.get("xpath") or FIELD_XPATHS.get(field_key, field_key)

    def label_for(self, field_key: str) -> str:
        definition = self.field_definitions.get(field_key, {})
        return definition.get("label_zh") or field_key


class PermissionGate:
    """Project an :class:`EntryRecord` onto the fields granted to the acceptance role."""

    def __init__(self, declaration: PermissionDeclaration):
        self.declaration = declaration

    def authorize(self, entry: EntryRecord) -> Dict[str, AuthorizedField]:
        authorized: Dict[str, AuthorizedField] = {}
        for field_key, observation in entry.fields.items():
            grant = self.declaration.grant_for(entry.entry_id, field_key)
            access = grant.get("access", self.declaration.default_access) if grant else self.declaration.default_access
            delivery_state = grant.get("delivery_state", "undeclared") if grant else "undeclared"
            value = observation.value if access == "visible" else None
            authorized[field_key] = AuthorizedField(
                key=field_key,
                label_zh=self.declaration.label_for(field_key),
                xpath=observation.xpath if field_key in FIELD_XPATHS else self.declaration.xpath_for(field_key),
                access=access,
                delivery_state=delivery_state,
                value=value,
                source_line=observation.source_line,
                element_path=observation.element_path,
                grant=grant,
            )
        return authorized


@dataclass
class Credential:
    """An approval credential that can supply a missing fact."""

    credential_id: str
    entry_id: str
    credential_type: str
    decision: str
    fact_asserted: str
    statement_zh: str
    evidence_ref: str
    source_file: str
    raw: Dict[str, Any]


class CredentialBundle:
    """Collection of approval credentials loaded from one or more JSON stores."""

    def __init__(self, credentials: Sequence[Credential], source_files: Sequence[str] = ()):
        self.credentials = list(credentials)
        self.source_files = list(source_files)

    @classmethod
    def load_files(cls, credential_files: Sequence[Path]) -> "CredentialBundle":
        credentials: List[Credential] = []
        source_files: List[str] = []
        for credential_file in credential_files:
            credential_file = Path(credential_file)
            source_files.append(str(credential_file))
            data = load_json(credential_file)
            items = data.get("credentials", [data]) if isinstance(data, dict) else data
            for item in items:
                credentials.append(
                    Credential(
                        credential_id=item.get("credential_id", ""),
                        entry_id=item.get("entry_id", ""),
                        credential_type=item.get("credential_type", ""),
                        decision=item.get("decision", ""),
                        fact_asserted=item.get("fact_asserted", ""),
                        statement_zh=item.get("statement_zh", ""),
                        evidence_ref=item.get("evidence_ref", ""),
                        source_file=str(credential_file),
                        raw=item,
                    )
                )
        return cls(credentials, source_files)

    def for_entry(self, entry_id: str) -> List[Credential]:
        return [credential for credential in self.credentials if credential.entry_id == entry_id]

    def no_loan_decision_for(self, entry_id: str) -> Optional[Credential]:
        for credential in self.for_entry(entry_id):
            if credential.credential_type == "loan_decision_approval" and credential.decision == "no_loan":
                return credential
        return None

    def ids_for_entry(self, entry_id: str) -> List[str]:
        return [credential.credential_id for credential in self.for_entry(entry_id)]


@dataclass
class Finding:
    """One traceable validation/triage result for one entry and one rule."""

    finding_id: str
    entry_id: str
    rule_id: str
    rule_title_zh: str
    lane: str
    status: str
    code: str
    severity: str
    disposition: str
    message_text: str
    message_id: Optional[str] = None
    element_local_name: Optional[str] = None
    element_path: Optional[str] = None
    element_sourceline: Optional[int] = None
    evidence: Dict[str, Any] = field(default_factory=dict)
    question: Optional[Dict[str, Any]] = None
    trace: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        result = asdict(self)
        result["status_label_zh"] = STATUS_LABELS_ZH.get(self.status, self.status)
        result["disposition_label_zh"] = DISPOSITION_LABELS_ZH.get(self.disposition, self.disposition)
        return result


@dataclass
class EntrySummary:
    """Per-entry rollup that keeps multiple independent findings alive."""

    entry_id: str
    source_file: str
    loan_status: Optional[str]
    loan_code: Optional[str]
    loan_finding_id: Optional[str]
    evidenced_error_count: int
    pending_count: int
    passed_count: int
    finding_ids: List[str]
    queues: List[str]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ScenarioCheck:
    name: str
    passed: bool
    detail: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _grant_ref(field: AuthorizedField) -> Dict[str, Any]:
    grant = field.grant or {}
    return {
        "field": field.key,
        "label_zh": field.label_zh,
        "xpath": field.xpath,
        "access": field.access,
        "delivery_state": field.delivery_state,
        "grant_present": field.grant is not None,
        "completeness_assertion_zh": grant.get("completeness_assertion_zh"),
    }


def _build_trace(
    entry: EntryRecord,
    rule_id: str,
    rule_ref: str,
    declaration: PermissionDeclaration,
    grant_fields: Sequence[AuthorizedField],
    credential_ids: Sequence[str],
    lane: str,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    trace: Dict[str, Any] = {
        "entry": {
            "entry_id": entry.entry_id,
            "source_file": str(entry.source_path),
            "source_file_name": entry.source_path.name,
            "root_element": entry.root_tag,
            "root_sourceline": entry.root_source_line,
        },
        "rule": {
            "rule_id": rule_id,
            "rule_ref": rule_ref,
        },
        "permission_declaration": {
            "permission_declaration_id": declaration.declaration_id,
            "declaration_title_zh": declaration.title_zh,
            "role": declaration.role,
            "default_access": declaration.default_access,
            "grant_refs": [_grant_ref(field) for field in grant_fields],
        },
        "evidence_credential_ids": list(credential_ids),
        "validation_lane": lane,
    }
    if extra:
        trace.update(extra)
    return trace


def _build_question(
    rule_spec: Dict[str, Any],
    entry_id: str,
    fact_field: str,
    fact_label_zh: str,
    question_zh: str,
    needed_evidence_zh: Sequence[str],
    missing_fact_id: str,
) -> Dict[str, Any]:
    template = rule_spec.get("pending_question", {})
    return {
        "question_id": "{}-{}".format(template.get("question_id_prefix", "Q-FACT"), entry_id),
        "fact_id": missing_fact_id,
        "fact_field": fact_field,
        "fact_label_zh": fact_label_zh,
        "ask_target_zh": template.get("ask_target_zh", "条目责任人"),
        "question_zh": question_zh,
        "needed_evidence_zh": list(needed_evidence_zh),
        "resolution": {
            "if_no_loan": "补交一条 credential_type=loan_decision_approval、decision=no_loan、"
                          "statement_zh='本次不借调' 且 entry_id 指向该条目的批准凭据",
            "if_external_loan": "公开借调声明并补充非空借调结束日期（YYYY-MM-DD）",
        },
    }


def evaluate_loan_rule(
    entry: EntryRecord,
    authorized: Dict[str, AuthorizedField],
    credentials: CredentialBundle,
    rule_spec: Dict[str, Any],
    declaration: PermissionDeclaration,
) -> Finding:
    """Apply ``RULE-LOAN-EXTERNAL-END-DATE`` under the permission view.

    Returns exactly one :class:`Finding` with status violation/pass/pending.
    The decision only reads :class:`AuthorizedField` values, which are masked
    for denied fields.
    """

    rule_id = rule_spec["rule_id"]
    rule_ref = "acceptance_data/rules/loan_rule.json"
    rule_title = rule_spec.get("title_zh", rule_id)
    declaration_field = authorized["loan_declaration_status"]
    end_date_field = authorized["loan_end_date"]
    entry_credentials = credentials.for_entry(entry.entry_id)
    credential_ids = [credential.credential_id for credential in entry_credentials]
    no_loan_credential = credentials.no_loan_decision_for(entry.entry_id)

    def build_finding(
        status: str,
        code: str,
        severity: str,
        disposition: str,
        message_text: str,
        evidence: Dict[str, Any],
        question: Optional[Dict[str, Any]] = None,
        source_field: Optional[AuthorizedField] = None,
    ) -> Finding:
        trace = _build_trace(
            entry=entry,
            rule_id=rule_id,
            rule_ref=rule_ref,
            declaration=declaration,
            grant_fields=[declaration_field, end_date_field],
            credential_ids=credential_ids,
            lane=LANE_LOAN,
        )
        trace["decision_basis"] = code
        anchor = source_field or end_date_field
        return Finding(
            finding_id="F-{}-{}-{}".format(entry.entry_id, rule_id, code),
            entry_id=entry.entry_id,
            rule_id=rule_id,
            rule_title_zh=rule_title,
            lane=LANE_LOAN,
            status=status,
            code=code,
            severity=severity,
            disposition=disposition,
            message_text=message_text,
            element_local_name="loanEndDate" if anchor.key == "loan_end_date" else "loanStatus",
            element_path=anchor.element_path,
            element_sourceline=anchor.source_line,
            evidence=evidence,
            question=question,
            trace=trace,
        )

    affirmative = set(rule_spec.get("antecedent_affirmative_values", ["external_loan"]))
    negative = set(rule_spec.get("antecedent_negative_values", ["no_external_loan", "no_loan"]))
    declaration_value = declaration_field.value.strip() if declaration_field.is_visible and declaration_field.value else None

    # 1) An authoritative "no loan this time" approval resolves a hidden/uncertain
    #    declaration. It must not override a visibly affirmative declaration
    #    (that conflict is handled as an unrecognized/conflicting case below).
    if no_loan_credential is not None and declaration_value not in affirmative:
        evidence = {
            "loan_declaration": {
                "access": declaration_field.access,
                "delivery_state": declaration_field.delivery_state,
                "authorized_value": declaration_value,
                "source_line": declaration_field.source_line,
            },
            "loan_end_date": {
                "access": end_date_field.access,
                "delivery_state": end_date_field.delivery_state,
                "authorized_value": end_date_field.value if end_date_field.is_visible else None,
            },
            "resolving_credential": {
                "credential_id": no_loan_credential.credential_id,
                "credential_type": no_loan_credential.credential_type,
                "decision": no_loan_credential.decision,
                "statement_zh": no_loan_credential.statement_zh,
                "evidence_ref": no_loan_credential.evidence_ref,
                "source_file": no_loan_credential.source_file,
            },
        }
        return build_finding(
            status=STATUS_PASS,
            code="LOAN_RESOLVED_BY_NO_LOAN_APPROVAL",
            severity="info",
            disposition=DISPOSITION_PASS,
            message_text=(
                "条目 {entry} 的馆外借调声明对验收角色不可见，但已补充批准凭据 {cred}"
                "（{statement}），以权威否定事实确定本次不借调，规则 {rule} 前件不成立，判定通过。".format(
                    entry=entry.entry_id,
                    cred=no_loan_credential.credential_id,
                    statement=no_loan_credential.statement_zh,
                    rule=rule_id,
                )
            ),
            evidence=evidence,
            source_field=declaration_field,
        )

    # 2) The declaration is visibly negative: the rule antecedent is false and
    #    the end-date field is irrelevant even when it is not visible.
    if declaration_field.is_visible and declaration_value in negative:
        evidence = {
            "loan_declaration": {
                "access": declaration_field.access,
                "delivery_state": declaration_field.delivery_state,
                "authorized_value": declaration_value,
                "source_line": declaration_field.source_line,
            },
            "loan_end_date": {
                "access": end_date_field.access,
                "delivery_state": end_date_field.delivery_state,
                "authorized_value": end_date_field.value if end_date_field.is_visible else None,
                "note": "规则前件为“不借调”，结束日期是否可见不影响判定",
            },
        }
        return build_finding(
            status=STATUS_PASS,
            code="LOAN_NOT_DECLARED",
            severity="info",
            disposition=DISPOSITION_PASS,
            message_text=(
                "条目 {entry} 的借调声明字段可见且值为“{value}”（本次不借调），"
                "规则 {rule} 的前件“声明馆外借调”不成立；结束日期字段访问状态为 {end_access}，"
                "无需该字段即可判定通过。".format(
                    entry=entry.entry_id,
                    value=declaration_value,
                    rule=rule_id,
                    end_access=end_date_field.access,
                )
            ),
            evidence=evidence,
            source_field=declaration_field,
        )

    # 3) The declaration is visibly affirmative: the end-date consequent must
    #    be satisfied from an authorized, evidenced value.
    if declaration_field.is_visible and declaration_value in affirmative:
        if end_date_field.is_visible and not end_date_field.is_empty_value:
            evidence = {
                "loan_declaration": {
                    "access": declaration_field.access,
                    "delivery_state": declaration_field.delivery_state,
                    "authorized_value": declaration_value,
                    "source_line": declaration_field.source_line,
                },
                "loan_end_date": {
                    "access": end_date_field.access,
                    "delivery_state": end_date_field.delivery_state,
                    "authorized_value": end_date_field.value.strip(),
                    "source_line": end_date_field.source_line,
                },
            }
            return build_finding(
                status=STATUS_PASS,
                code="LOAN_END_DATE_PRESENT",
                severity="info",
                disposition=DISPOSITION_PASS,
                message_text=(
                    "条目 {entry} 声明馆外借调（loanStatus={value}，第 {decl_line} 行），"
                    "且授权可见的借调结束日期为 {end_value}（第 {end_line} 行），规则 {rule} 满足。".format(
                        entry=entry.entry_id,
                        value=declaration_value,
                        decl_line=declaration_field.source_line,
                        end_value=end_date_field.value.strip(),
                        end_line=end_date_field.source_line,
                        rule=rule_id,
                    )
                ),
                evidence=evidence,
                source_field=end_date_field,
            )

        if end_date_field.is_visible:
            completeness_asserted = (end_date_field.grant or {}).get("delivery_state") == "complete"
            evidence = {
                "loan_declaration": {
                    "access": declaration_field.access,
                    "delivery_state": declaration_field.delivery_state,
                    "authorized_value": declaration_value,
                    "source_line": declaration_field.source_line,
                },
                "loan_end_date": {
                    "access": end_date_field.access,
                    "delivery_state": end_date_field.delivery_state,
                    "authorized_value": end_date_field.value,
                    "source_line": end_date_field.source_line,
                    "empty_in_authorized_view": True,
                    "completeness_asserted": completeness_asserted,
                    "completeness_note_zh": (end_date_field.grant or {}).get("completeness_assertion_zh"),
                },
            }
            return build_finding(
                status=STATUS_VIOLATION,
                code="LOAN_END_DATE_MISSING",
                severity="error",
                disposition=DISPOSITION_INTAKE,
                message_text=(
                    "条目 {entry} 明确声明馆外借调（loanStatus={value}，第 {decl_line} 行），"
                    "但借调结束日期字段在授权可见范围内为空/缺失（loanEndDate 第 {end_line} 行，"
                    "交付状态 {delivery}；完整交付声明={complete}），确属缺少结束日期，"
                    "违反规则 {rule}，应作为确定错误交入仓组。".format(
                        entry=entry.entry_id,
                        value=declaration_value,
                        decl_line=declaration_field.source_line,
                        end_line=end_date_field.source_line,
                        delivery=end_date_field.delivery_state,
                        complete="是" if completeness_asserted else "否",
                        rule=rule_id,
                    )
                ),
                evidence=evidence,
                source_field=end_date_field,
            )

        # Affirmative declaration visible, but the end-date field is denied:
        # the consequent cannot be verified from the acceptance view.
        question = _build_question(
            rule_spec,
            entry.entry_id,
            fact_field="loan_end_date",
            fact_label_zh=end_date_field.label_zh,
            question_zh=(
                "条目 {entry} 的馆外借调声明可见，但借调结束日期字段未向验收角色公开。"
                "请补充可核验的借调结束日期（YYYY-MM-DD）；若该次借调已取消，请补交“本次不借调”批准凭据。".format(
                    entry=entry.entry_id
                )
            ),
            needed_evidence_zh=["借调结束日期（loanEndDate，YYYY-MM-DD）", "或“本次不借调”批准凭据"],
            missing_fact_id="FACT-LOAN-END-DATE",
        )
        evidence = {
            "loan_declaration": {
                "access": declaration_field.access,
                "authorized_value": declaration_value,
                "source_line": declaration_field.source_line,
            },
            "loan_end_date": {"access": end_date_field.access, "delivery_state": end_date_field.delivery_state},
        }
        return build_finding(
            status=STATUS_PENDING,
            code="LOAN_END_DATE_NOT_VISIBLE",
            severity="warning",
            disposition=DISPOSITION_QUESTION,
            message_text=(
                "条目 {entry} 声明馆外借调，但结束日期字段不可见，无法确认规则 {rule} 是否满足，"
                "列待核并向事实责任人索要借调结束日期。".format(entry=entry.entry_id, rule=rule_id)
            ),
            evidence=evidence,
            question=question,
            source_field=end_date_field,
        )

    # 4) The declaration is not disclosed (or carries an unrecognized value)
    #    and no resolving no-loan credential exists: genuinely undetermined.
    unrecognized = declaration_field.is_visible and declaration_value is not None
    question = _build_question(
        rule_spec,
        entry.entry_id,
        fact_field="loan_declaration_status",
        fact_label_zh=declaration_field.label_zh,
        question_zh=rule_spec.get("pending_question", {}).get(
            "question_zh",
            "请核实该条目是否存在馆外借调声明，并补充借调结束日期或不借调批准凭据。",
        ),
        needed_evidence_zh=rule_spec.get("pending_question", {}).get(
            "needed_evidence_zh",
            ["公开的馆外借调声明", "“本次不借调”批准凭据", "馆外借调结束日期"],
        ),
        missing_fact_id=rule_spec.get("pending_question", {}).get("fact_id", "FACT-LOAN-DECLARATION"),
    )
    evidence = {
        "loan_declaration": {
            "access": declaration_field.access,
            "delivery_state": declaration_field.delivery_state,
            "authorized_value": declaration_value,
            "unrecognized_value": unrecognized,
            "source_line": declaration_field.source_line,
        },
        "loan_end_date": {
            "access": end_date_field.access,
            "delivery_state": end_date_field.delivery_state,
            "authorized_value": end_date_field.value if end_date_field.is_visible else None,
            "end_date_evidence": "none" if not end_date_field.is_visible else ("present" if not end_date_field.is_empty_value else "empty"),
        },
        "resolving_credentials_available": credential_ids,
    }
    return build_finding(
        status=STATUS_PENDING,
        code="LOAN_DECLARATION_NOT_DISCLOSED",
        severity="warning",
        disposition=DISPOSITION_QUESTION,
        message_text=(
            "条目 {entry} 的馆外借调声明未对验收角色公开（访问状态 {access}，交付状态 {delivery}），"
            "且无借调结束日期证据、无“本次不借调”批准凭据；不能判定规则 {rule}，"
            "旧逻辑在此类行上误报“缺结束日期”，现列待核并指明需核实的事实 {fact}。".format(
                entry=entry.entry_id,
                access=declaration_field.access,
                delivery=declaration_field.delivery_state,
                rule=rule_id,
                fact=question["fact_id"],
            )
        ),
        evidence=evidence,
        question=question,
        source_field=declaration_field,
    )


def _match_registry_rule(registry: Dict[str, Any], element_local_name: Optional[str], message_id: str) -> Optional[Dict[str, Any]]:
    for rule in registry.get("rules", []):
        match = rule.get("match")
        if not match:
            continue
        if match.get("element_local_name") == element_local_name and message_id in match.get("message_ids", []):
            return rule
    return None


def convert_legacy_finding(
    entry: EntryRecord,
    result: Dict[str, Any],
    registry: Dict[str, Any],
    declaration: PermissionDeclaration,
    rules_ref: str,
) -> Finding:
    """Adapt one :func:`validify.validate` result into a traceable Finding."""
    message_id = result.get("message_id", "") or ""
    element_local_name = result.get("element_local_name") or None
    registry_rule = _match_registry_rule(registry, element_local_name, message_id)
    rule_id = registry_rule["rule_id"] if registry_rule else "{}{}".format(
        registry.get("fallback_rule_id_prefix", "RULE-VALIDIFY-MESSAGE-"), message_id
    )
    rule_title = registry_rule.get("title_zh", "validify 内置校验消息 {}".format(message_id)) if registry_rule else rule_id
    severity = (registry_rule or {}).get("severity", "error")
    disposition = (registry_rule or {}).get("disposition", DISPOSITION_INTAKE)

    field_key = ELEMENT_TO_FIELD_KEY.get(element_local_name or "")
    grant_fields: List[AuthorizedField] = []
    if field_key and field_key in entry.fields:
        grant = declaration.grant_for(entry.entry_id, field_key)
        if grant is not None:
            grant_fields.append(
                AuthorizedField(
                    key=field_key,
                    label_zh=declaration.label_for(field_key),
                    xpath=declaration.xpath_for(field_key),
                    access=grant.get("access", declaration.default_access),
                    delivery_state=grant.get("delivery_state", "undeclared"),
                    value=None,
                    source_line=result.get("element_sourceline"),
                    element_path=result.get("element_path"),
                    grant=grant,
                )
            )

    trace = _build_trace(
        entry=entry,
        rule_id=rule_id,
        rule_ref=registry_rule.get("rule_ref", rules_ref) if registry_rule else rules_ref,
        declaration=declaration,
        grant_fields=grant_fields,
        credential_ids=[],
        lane=LANE_FULL_FIELD,
        extra={"validation_engine": "validify.validate", "validify_message_id": message_id},
    )

    source_line = result.get("element_sourceline")
    finding_id = "F-{}-{}-{}-L{}".format(entry.entry_id, rule_id, message_id, source_line or "NA")
    return Finding(
        finding_id=finding_id,
        entry_id=entry.entry_id,
        rule_id=rule_id,
        rule_title_zh=rule_title,
        lane=LANE_FULL_FIELD,
        status=STATUS_VIOLATION,
        code="VALIDIFY-{}".format(message_id),
        severity=severity,
        disposition=disposition,
        message_text=result.get("message_text", ""),
        message_id=message_id or None,
        element_local_name=element_local_name,
        element_path=result.get("element_path") or None,
        element_sourceline=int(source_line) if isinstance(source_line, int) else None,
        evidence={
            "engine_result": {
                key: result.get(key)
                for key in ("message_id", "message_text", "element_name", "element_local_name",
                            "element_sourceline", "element_path")
            }
        },
        question=None,
        trace=trace,
    )


@dataclass
class AcceptanceReport:
    """Complete triage result for a batch of local entries."""

    batch_id: str
    generated_at: str
    data_dir: str
    permission_declaration_id: str
    loan_rule_id: str
    credential_sources: List[str]
    credential_ids: List[str]
    findings: List[Finding]
    entry_summaries: List[EntrySummary]

    def findings_for_entry(self, entry_id: str) -> List[Finding]:
        return [finding for finding in self.findings if finding.entry_id == entry_id]

    def queue(self, status: str) -> List[Finding]:
        return [finding for finding in self.findings if finding.status == status]

    @property
    def intake_queue(self) -> List[Finding]:
        return self.queue(STATUS_VIOLATION)

    @property
    def pending_queue(self) -> List[Finding]:
        return self.queue(STATUS_PENDING)

    @property
    def passed_queue(self) -> List[Finding]:
        return self.queue(STATUS_PASS)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "report_type": "catalog_acceptance_permission_aware_triage_report",
            "batch_id": self.batch_id,
            "generated_at": self.generated_at,
            "data_dir": self.data_dir,
            "permission_declaration_id": self.permission_declaration_id,
            "loan_rule_id": self.loan_rule_id,
            "credential_sources": self.credential_sources,
            "credential_ids": self.credential_ids,
            "summary": {
                "entry_count": len(self.entry_summaries),
                "finding_count": len(self.findings),
                "violation_count": len(self.intake_queue),
                "pending_count": len(self.pending_queue),
                "passed_count": len(self.passed_queue),
                "intake_queue_zh": "交入仓组（确定违规，有证据）",
                "pending_queue_zh": "待核（需向指定事实责任人提问）",
                "passed_queue_zh": "确定通过",
            },
            "queues": {
                DISPOSITION_INTAKE: [finding.to_dict() for finding in self.intake_queue],
                DISPOSITION_QUESTION: [finding.to_dict() for finding in self.pending_queue],
                DISPOSITION_PASS: [finding.to_dict() for finding in self.passed_queue],
            },
            "entry_summaries": [summary.to_dict() for summary in self.entry_summaries],
            "findings": [finding.to_dict() for finding in self.findings],
        }

    def write_json(self, output_path: Path) -> Path:
        output_path = Path(output_path)
        output_path.write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return output_path

    def render_markdown(self) -> str:
        """Render a Chinese, business-group-facing Markdown report."""
        lines: List[str] = []
        lines.append("# 目录验收权限感知分流报告")
        lines.append("")
        lines.append("- 批次：`{}`".format(self.batch_id))
        lines.append("- 生成时间（UTC）：`{}`".format(self.generated_at))
        lines.append("- 权限声明：`{}`".format(self.permission_declaration_id))
        lines.append("- 借调规则：`{}`".format(self.loan_rule_id))
        lines.append("- 凭据来源：{}".format("；".join("`{}`".format(path) for path in self.credential_sources) or "无"))
        lines.append("- 已加载凭据：{}".format("、".join("`{}`".format(cid) for cid in self.credential_ids) or "无"))
        lines.append("")
        summary = self.to_dict()["summary"]
        lines.append("## 总览")
        lines.append("")
        lines.append("| 条目数 | finding 总数 | 确定违规（交入仓组） | 待核 | 确定通过 |")
        lines.append("| --- | --- | --- | --- | --- |")
        lines.append(
            "| {entry_count} | {finding_count} | {violation_count} | {pending_count} | {passed_count} |".format(
                **summary
            )
        )
        lines.append("")
        lines.append("## 条目分流总表")
        lines.append("")
        lines.append("| 条目 | 原条目文件 | 借调规则判定 | 有证据错误数 | 待核数 | 通过数 | 路由 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- |")
        for entry_summary in self.entry_summaries:
            loan_label = STATUS_LABELS_ZH.get(entry_summary.loan_status or "", entry_summary.loan_status or "-")
            lines.append(
                "| `{entry_id}` | `{source_file}` | {loan_label}（`{loan_code}`） | {err} | {pending} | {passed} | {queues} |".format(
                    entry_id=entry_summary.entry_id,
                    source_file=Path(entry_summary.source_file).name,
                    loan_label=loan_label,
                    loan_code=entry_summary.loan_code or "-",
                    err=entry_summary.evidenced_error_count,
                    pending=entry_summary.pending_count,
                    passed=entry_summary.passed_count,
                    queues="、".join(entry_summary.queues),
                )
            )
        lines.append("")

        def render_finding(finding: Finding) -> List[str]:
            block: List[str] = []
            block.append("### [{}] {} — {}".format(
                STATUS_LABELS_ZH[finding.status],
                finding.entry_id,
                finding.rule_id,
            ))
            block.append("")
            block.append("- 代码：`{}`；通道：`{}`；处置：**{}**".format(
                finding.code, finding.lane, DISPOSITION_LABELS_ZH[finding.disposition]
            ))
            block.append("- 说明：{}".format(finding.message_text))
            if finding.element_path:
                block.append("- 定位：`{}`（源行 {}）".format(finding.element_path, finding.element_sourceline))
            if finding.message_id:
                block.append("- validify 消息：`{}` {}".format(finding.message_id, finding.message_text))
            if finding.question:
                question = finding.question
                block.append("- **待问事实**：`{fact_id}`（{fact_label}），向 {target} 核实".format(
                    fact_id=question["fact_id"], fact_label=question["fact_label_zh"], target=question["ask_target_zh"]
                ))
                block.append("  - 问题：{}".format(question["question_zh"]))
                block.append("  - 需要的证据：{}".format("；".join(question["needed_evidence_zh"])))
            trace = finding.trace
            perm_trace = trace.get("permission_declaration", {})
            block.append("- 追溯：原条目 `{entry}`（`{source}`）；规则 `{rule}`（`{rule_ref}`）；权限声明 `{perm}`".format(
                entry=trace.get("entry", {}).get("entry_id"),
                source=trace.get("entry", {}).get("source_file_name"),
                rule=trace.get("rule", {}).get("rule_id"),
                rule_ref=trace.get("rule", {}).get("rule_ref"),
                perm=perm_trace.get("permission_declaration_id"),
            ))
            grant_text = ", ".join(
                "{}={}/{}".format(ref.get("field"), ref.get("access"), ref.get("delivery_state"))
                for ref in perm_trace.get("grant_refs", [])
            )
            if grant_text:
                block.append("  - 权限字段授权：{}".format(grant_text))
            if trace.get("evidence_credential_ids"):
                block.append("  - 关联凭据：{}".format("、".join(trace["evidence_credential_ids"])))
            block.append("")
            return block

        lines.append("## 一、交入仓组：确定违规（有证据，先交付入仓组）")
        lines.append("")
        if self.intake_queue:
            for finding in self.intake_queue:
                lines.extend(render_finding(finding))
        else:
            lines.append("无。")
            lines.append("")

        lines.append("## 二、待核：不确定部分，指明需要问哪个事实")
        lines.append("")
        if self.pending_queue:
            for finding in self.pending_queue:
                lines.extend(render_finding(finding))
        else:
            lines.append("无待核项。")
            lines.append("")

        lines.append("## 三、确定通过")
        lines.append("")
        if self.passed_queue:
            for finding in self.passed_queue:
                lines.extend(render_finding(finding))
        else:
            lines.append("无。")
            lines.append("")

        lines.append("## 复现方式")
        lines.append("")
        lines.append("```bash")
        lines.append(".venv/bin/python run_acceptance.py")
        lines.append("```")
        lines.append("")
        lines.append("基线报告为 `acceptance_report.json` / `acceptance_report.md`；")
        lines.append("补充 `credentials/no_loan_approval_ENTRY-003.json` 后的报告为")
        lines.append("`acceptance_report_resolved.json` / `acceptance_report_resolved.md`。")
        lines.append("")
        return "\n".join(lines)


def run_acceptance(
    data_dir: Optional[Path] = None,
    credential_files: Optional[Sequence[Path]] = None,
) -> AcceptanceReport:
    """Run the full permission-aware acceptance triage over the local entries."""
    data_dir = Path(data_dir or DEFAULT_DATA_DIR).resolve()

    declaration = PermissionDeclaration.load(data_dir / PERMISSION_DECLARATION_PATH)
    loan_spec = load_json(data_dir / LOAN_RULE_PATH)
    catalog_rules = load_json(data_dir / CATALOG_RULES_PATH)
    registry = load_json(data_dir / RULE_REGISTRY_PATH)

    if credential_files is None:
        credential_files = [data_dir / DEFAULT_CREDENTIALS_PATH]
    credential_bundle = CredentialBundle.load_files([Path(path) for path in credential_files])

    entries_directory = data_dir / "entries"
    entry_paths = sorted(entries_directory.glob("*.xml"), key=lambda path: path.name)

    findings: List[Finding] = []
    summaries: List[EntrySummary] = []

    for entry_path in entry_paths:
        entry = parse_entry(entry_path)
        gate = PermissionGate(declaration)
        authorized = gate.authorize(entry)

        entry_findings: List[Finding] = []

        # Lane 1: the unchanged, full-field validify engine (compatibility lane).
        legacy_results = run_validify(
            input_file=str(entry_path),
            validation_rules=catalog_rules,
            message_lang="en",
            log_to_console=False,
        )
        for legacy_result in legacy_results:
            entry_findings.append(
                convert_legacy_finding(
                    entry=entry,
                    result=legacy_result,
                    registry=registry,
                    declaration=declaration,
                    rules_ref=str(CATALOG_RULES_PATH),
                )
            )

        # Lane 2: permission-aware three-state loan rule.
        entry_findings.append(
            evaluate_loan_rule(
                entry=entry,
                authorized=authorized,
                credentials=credential_bundle,
                rule_spec=loan_spec,
                declaration=declaration,
            )
        )

        findings.extend(entry_findings)
        loan_findings = [finding for finding in entry_findings if finding.lane == LANE_LOAN]
        loan_finding = loan_findings[0] if loan_findings else None
        summaries.append(
            EntrySummary(
                entry_id=entry.entry_id,
                source_file=str(entry_path),
                loan_status=loan_finding.status if loan_finding else None,
                loan_code=loan_finding.code if loan_finding else None,
                loan_finding_id=loan_finding.finding_id if loan_finding else None,
                evidenced_error_count=len([f for f in entry_findings if f.status == STATUS_VIOLATION]),
                pending_count=len([f for f in entry_findings if f.status == STATUS_PENDING]),
                passed_count=len([f for f in entry_findings if f.status == STATUS_PASS]),
                finding_ids=[finding.finding_id for finding in entry_findings],
                queues=sorted({DISPOSITION_LABELS_ZH[f.disposition] for f in entry_findings}),
            )
        )

    batch_id = declaration.data.get("batch_id", "local-batch")

    return AcceptanceReport(
        batch_id=batch_id,
        generated_at=datetime.now(timezone.utc).isoformat(),
        data_dir=str(data_dir),
        permission_declaration_id=declaration.declaration_id,
        loan_rule_id=loan_spec["rule_id"],
        credential_sources=credential_bundle.source_files,
        credential_ids=[credential.credential_id for credential in credential_bundle.credentials],
        findings=findings,
        entry_summaries=summaries,
    )


def run_scenario_checks(
    baseline: AcceptanceReport,
    resolved: Optional[AcceptanceReport] = None,
) -> List[ScenarioCheck]:
    """Assert the four required scenarios and traceability guarantees."""
    checks: List[ScenarioCheck] = []

    def check(name: str, condition: bool, detail: str = "") -> None:
        checks.append(ScenarioCheck(name=name, passed=bool(condition), detail=detail))

    by_entry = {summary.entry_id: baseline.findings_for_entry(summary.entry_id) for summary in baseline.entry_summaries}
    entry_ids = set(by_entry)

    check(
        "四条本地条目齐备",
        entry_ids == {"ENTRY-001", "ENTRY-002", "ENTRY-003", "ENTRY-004"},
        "实际条目：{}".format(sorted(entry_ids)),
    )

    def loan_finding(report: AcceptanceReport, entry_id: str) -> Optional[Finding]:
        loans = [f for f in report.findings_for_entry(entry_id) if f.rule_id == RULE_LOAN_ID]
        return loans[0] if loans else None

    # Scenario 1: ENTRY-001 true violation.
    e1_loan = loan_finding(baseline, "ENTRY-001")
    e1_grants = {ref["field"]: ref for ref in (e1_loan.trace["permission_declaration"]["grant_refs"] if e1_loan else [])}
    check(
        "ENTRY-001 声明借调且结束日期完整交付仍为空 -> 真正违规",
        e1_loan is not None
        and e1_loan.status == STATUS_VIOLATION
        and e1_loan.code == "LOAN_END_DATE_MISSING"
        and e1_loan.disposition == DISPOSITION_INTAKE
        and e1_grants.get("loan_end_date", {}).get("access") == "visible"
        and e1_grants.get("loan_end_date", {}).get("delivery_state") == "complete"
        and e1_loan.evidence["loan_declaration"]["authorized_value"] == "external_loan",
        "status={}, code={}".format(e1_loan.status if e1_loan else None, e1_loan.code if e1_loan else None),
    )
    check(
        "ENTRY-001 违规结果可追溯原条目/规则/权限声明",
        e1_loan is not None
        and e1_loan.trace["entry"]["entry_id"] == "ENTRY-001"
        and Path(e1_loan.trace["entry"]["source_file"]).exists()
        and e1_loan.trace["rule"]["rule_id"] == RULE_LOAN_ID
        and e1_loan.trace["permission_declaration"]["permission_declaration_id"] == baseline.permission_declaration_id
        and e1_loan.element_sourceline is not None,
        json.dumps(e1_loan.trace if e1_loan else {}, ensure_ascii=False)[:300],
    )

    # Scenario 2: ENTRY-002 not a loan -> pass even though end date hidden.
    e2_loan = loan_finding(baseline, "ENTRY-002")
    e2_grants = {ref["field"]: ref for ref in (e2_loan.trace["permission_declaration"]["grant_refs"] if e2_loan else [])}
    e2_violations = [f for f in baseline.findings_for_entry("ENTRY-002") if f.status == STATUS_VIOLATION]
    check(
        "ENTRY-002 不符合借调 -> 规则通过（结束日期不可见也不报错）",
        e2_loan is not None
        and e2_loan.status == STATUS_PASS
        and e2_loan.code == "LOAN_NOT_DECLARED"
        and e2_grants.get("loan_end_date", {}).get("access") == "denied"
        and len(e2_violations) == 0,
        "status={}, code={}, end_access={}, violations={}".format(
            e2_loan.status if e2_loan else None,
            e2_loan.code if e2_loan else None,
            e2_grants.get("loan_end_date", {}).get("access"),
            len(e2_violations),
        ),
    )

    # Scenario 3 (baseline): ENTRY-003 pending with a named fact question.
    e3_loan = loan_finding(baseline, "ENTRY-003")
    e3_grants = {ref["field"]: ref for ref in (e3_loan.trace["permission_declaration"]["grant_refs"] if e3_loan else [])}
    e3_violations = [f for f in baseline.findings_for_entry("ENTRY-003") if f.status == STATUS_VIOLATION]
    check(
        "ENTRY-003 借调声明未公开且无结束日期证据 -> 列待核并指明事实",
        e3_loan is not None
        and e3_loan.status == STATUS_PENDING
        and e3_loan.code == "LOAN_DECLARATION_NOT_DISCLOSED"
        and e3_loan.question is not None
        and e3_loan.question["fact_field"] == "loan_declaration_status"
        and "本次不借调" in e3_loan.question["question_zh"]
        and e3_grants.get("loan_declaration_status", {}).get("access") == "denied"
        and len(e3_violations) == 0,
        "status={}, code={}, question_fact={}, violations={}".format(
            e3_loan.status if e3_loan else None,
            e3_loan.code if e3_loan else None,
            e3_loan.question["fact_field"] if e3_loan and e3_loan.question else None,
            len(e3_violations),
        ),
    )
    check(
        "基线凭据库不含 ENTRY-003 的不借调批准凭据",
        "CRED-APPROVAL-NO-LOAN-ENTRY-003-001" not in baseline.credential_ids,
        "credentials={}".format(baseline.credential_ids),
    )

    # Scenario 4: ENTRY-004 independent evidenced error + pending loan survives.
    e4_findings = baseline.findings_for_entry("ENTRY-004")
    e4_title_error = [
        f for f in e4_findings
        if f.lane == LANE_FULL_FIELD and f.message_id == "0002" and f.rule_id == "RULE-CAT-TITLE-NONEMPTY"
    ]
    e4_loan = loan_finding(baseline, "ENTRY-004")
    check(
        "ENTRY-004 另一字段（空题名）已有全字段校验的确凿违约",
        len(e4_title_error) == 1
        and e4_title_error[0].element_local_name == "title"
        and e4_title_error[0].element_sourceline is not None
        and Path(e4_title_error[0].trace["entry"]["source_file"]).exists(),
        "title_errors={}".format([f.finding_id for f in e4_title_error]),
    )
    check(
        "ENTRY-004 同一行另有借调待核，且原错误未被吞掉（两条 finding 并存）",
        e4_loan is not None and e4_loan.status == STATUS_PENDING
        and len(e4_title_error) == 1
        and {f.status for f in e4_findings} >= {STATUS_VIOLATION, STATUS_PENDING}
        and "ENTRY-004" in [f.entry_id for f in baseline.intake_queue]
        and "ENTRY-004" in [f.entry_id for f in baseline.pending_queue],
        "entry_statuses={}".format([(f.rule_id, f.status) for f in e4_findings]),
    )

    # Queue routing.
    intake_entries = {f.entry_id for f in baseline.intake_queue}
    pending_entries = {f.entry_id for f in baseline.pending_queue}
    passed_entries = {f.entry_id for f in baseline.passed_queue}
    check(
        "队列分流正确：入仓={ENTRY-001,ENTRY-004}，待核={ENTRY-003,ENTRY-004}，通过含 ENTRY-002",
        intake_entries == {"ENTRY-001", "ENTRY-004"}
        and pending_entries == {"ENTRY-003", "ENTRY-004"}
        and "ENTRY-002" in passed_entries
        and "ENTRY-001" not in pending_entries
        and "ENTRY-003" not in intake_entries,
        "intake={}, pending={}, passed={}".format(sorted(intake_entries), sorted(pending_entries), sorted(passed_entries)),
    )

    # Universal traceability.
    trace_ok = all(
        f.trace.get("entry", {}).get("entry_id") == f.entry_id
        and f.trace.get("rule", {}).get("rule_id")
        and f.trace.get("permission_declaration", {}).get("permission_declaration_id") == baseline.permission_declaration_id
        and Path(f.trace.get("entry", {}).get("source_file", "")).exists()
        for f in baseline.findings
    )
    check("全部 finding 均可追溯原条目、规则与权限声明", trace_ok, "finding_count={}".format(len(baseline.findings)))

    if resolved is not None:
        r_e3 = loan_finding(resolved, "ENTRY-003")
        check(
            "补一条“本次不借调”批准凭据后 ENTRY-003 确定为通过",
            r_e3 is not None
            and r_e3.status == STATUS_PASS
            and r_e3.code == "LOAN_RESOLVED_BY_NO_LOAN_APPROVAL"
            and "CRED-APPROVAL-NO-LOAN-ENTRY-003-001" in r_e3.trace["evidence_credential_ids"]
            and r_e3.evidence["resolving_credential"]["statement_zh"] == "本次不借调",
            "status={}, code={}, creds={}".format(
                r_e3.status if r_e3 else None,
                r_e3.code if r_e3 else None,
                r_e3.trace.get("evidence_credential_ids") if r_e3 else None,
            ),
        )
        check(
            "解析后待核队列不再含 ENTRY-003，但 ENTRY-004 待核与 ENTRY-001 违规保持不变",
            "ENTRY-003" not in {f.entry_id for f in resolved.pending_queue}
            and "ENTRY-004" in {f.entry_id for f in resolved.pending_queue}
            and "ENTRY-001" in {f.entry_id for f in resolved.intake_queue}
            and loan_finding(resolved, "ENTRY-002").status == STATUS_PASS,
            "resolved_pending={}, resolved_intake={}".format(
                sorted({f.entry_id for f in resolved.pending_queue}),
                sorted({f.entry_id for f in resolved.intake_queue}),
            ),
        )
        check(
            "基线报告不被凭据补证污染（ENTRY-003 仍待核）",
            loan_finding(baseline, "ENTRY-003").status == STATUS_PENDING,
            "",
        )

    return checks


def all_checks_passed(checks: Sequence[ScenarioCheck]) -> bool:
    return all(check.passed for check in checks)
