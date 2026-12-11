"""Slice-based re-review for the external cabinet (裁片复查).

The ordinary :func:`validify.validate` call validates a complete XML roll and
returns the unchanged Validify receipt.  The slice entry point in this module
serves a different delivery shape: the reviewer receives only the named
sub-slice (the actual selected element subtree) together with a *credential*
that certifies the original context which the slice no longer contains:

* the real qualified ancestor names (namespace aware),
* the certified ancestor attributes,
* the fixed ancestor depth (``preceding_elements`` counts from the slice root
  as level 0; credential ancestors are ordered nearest parent first),
* stable original node ids that allow tracing nodes across slices,
* the number of same-qualified-name children under the real parent (used for
  ``max_occurence``),
* optionally the cut time and the ancestor attribute timeline for rounds.

Condition evaluation follows the real Validify semantics of
``assess_element_structure`` but adds a third outcome for credential evidence:

* ``apply``    - every condition is concretely satisfied -> the ruleset is
                  evaluated exactly as in a whole-document run;
* ``skip``     - a condition is deterministically false (missing the required
                  fixed level, a qualified-name mismatch or a concrete attribute
                  value mismatch) -> the ruleset is not applied, exactly like
                  Validify's ``continue``;
* ``pending``  - the required level exists and its name matches, but the
                  required ancestor attribute has no concrete certified value
                  (absent evidence, ``None``, an alternative-value list or an
                  unresolved time interval) -> the check is recorded as
                  *pending verification* (待核); it is neither passed nor
                  reported as a confirmed defect.

Confirmed findings use the same message ids and formatted texts as
``validify.validate`` and are anchored to the admitted slice node only.
"""

from __future__ import annotations

import copy
import json
import re
import uuid
from datetime import datetime, timezone

from lxml import etree
from loguru import logger

from validify.helpers import normalize_space
from validify.helpers.cleanup_compare_strings import get_compare_value
from validify.helpers.messages import get_message_by_id
from validify.tests.prepare_testdata import compile_test_rules


REVIEW_STATE_CONFIRMED = "confirmed"
REVIEW_STATE_PENDING = "pending"

STATUS_VALID = "valid"
STATUS_VIOLATIONS = "confirmed_violations"
STATUS_PENDING = "pending_review"
STATUS_ERROR = "error"

PENDING_ATTRIBUTE_UNEVIDENCED = "ATTRIBUTE_UNEVIDENCED"
PENDING_ATTRIBUTE_AMBIGUOUS = "ATTRIBUTE_AMBIGUOUS"
PENDING_TIME_UNRESOLVED = "TIME_UNRESOLVED"
PENDING_SIBLING_COUNT_UNEVIDENCED = "SIBLING_COUNT_UNEVIDENCED"


class SliceReviewError(ValueError):
    """Raised when a slice request or credential is malformed."""


class SliceCredential(dict):
    """Dict-like credential with a :meth:`normalized` view.

    Plain dictionaries are accepted everywhere; this subclass only adds a
    readable constructor for callers that prefer an explicit credential type.
    """

    @classmethod
    def create(cls, node_id=None, ancestors=None, same_name_children=None,
               cut_at=None, round_id=None, name=None, namespace=None,
               **extra):
        credential = cls()
        if node_id is not None:
            credential["node_id"] = node_id
        if name is not None:
            credential["name"] = name
        if namespace is not None:
            credential["namespace"] = namespace
        if ancestors is not None:
            credential["ancestors"] = ancestors
        if same_name_children is not None:
            credential["same_name_children"] = same_name_children
        if cut_at is not None:
            credential["cut_at"] = cut_at
        if round_id is not None:
            credential["round_id"] = round_id
        credential.update(extra)
        return credential

    def normalized(self) -> dict:
        return normalize_credential(self)


def _log(message: str, level: str, log_to_console: bool, log_debug: bool = False) -> None:
    if not log_to_console:
        return
    if level == "debug":
        if log_debug:
            logger.debug(message)
    elif level == "info":
        logger.info(message)
    elif level == "warn":
        logger.warning(message)
    elif level == "error":
        logger.error(message)


def qualified_tag(name, namespace=None) -> str:
    """Return the lxml Clark notation for a name/local-name/namespace pair."""
    if name is None:
        return None
    if isinstance(name, str) and name.startswith("{"):
        return name
    if namespace:
        return "{{{}}}{}".format(namespace, name)
    return name


def local_name_of(tag) -> str:
    if tag is None:
        return None
    return etree.QName(tag).localname


def parse_time(value):
    """Parse an ISO-8601 timestamp (including a trailing ``Z``) to datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z") or text.endswith("z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _normalize_ancestor(entry, index):
    if not isinstance(entry, dict):
        raise SliceReviewError("Credential ancestor #{} must be a mapping.".format(index + 1))
    raw_name = entry.get("name", entry.get("element_name", entry.get("tag", entry.get("qualified_name"))))
    namespace = entry.get("namespace")
    tag = qualified_tag(raw_name, namespace)
    attributes = entry.get("attributes", entry.get("attrib", {}))
    if attributes is None:
        attributes = {}
    if not isinstance(attributes, dict):
        raise SliceReviewError("Credential ancestor #{} attributes must be a mapping.".format(index + 1))
    unverified = entry.get("unverified_attributes", entry.get("undisclosed_attributes", []))
    if unverified is None:
        unverified = []
    history = entry.get("attribute_history", entry.get("history", [])) or []
    explicit_level = entry.get("level")
    return {
        "node_id": entry.get("node_id", entry.get("id")),
        "level": int(explicit_level) if explicit_level is not None else index + 1,
        "level_explicit": explicit_level is not None,
        "tag": tag,
        "local_name": entry.get("local_name") or local_name_of(tag),
        "namespace": namespace or (etree.QName(tag).namespace if tag and tag.startswith("{") else None),
        "attributes": dict(attributes),
        "unverified_attributes": list(unverified),
        "attribute_history": list(history),
        "same_name_children": entry.get("same_name_children", entry.get("sibling_count")),
    }


def normalize_credential(credential) -> dict:
    """Validate and normalize a credential mapping into the internal shape."""
    if credential is None:
        credential = {}
    if isinstance(credential, str):
        try:
            credential = json.loads(credential)
        except json.JSONDecodeError as exc:
            raise SliceReviewError("Credential string is not valid JSON.") from exc
    if not isinstance(credential, dict):
        raise SliceReviewError("Credential must be a mapping (dict or SliceCredential).")
    normalized_source = copy.deepcopy(dict(credential))

    raw_ancestors = (normalized_source.get("ancestors")
                     or normalized_source.get("ancestor_chain")
                     or normalized_source.get("levels")
                     or [])
    if isinstance(raw_ancestors, dict):
        raw_ancestors = [raw_ancestors]
    ancestors = [_normalize_ancestor(entry, index) for index, entry in enumerate(raw_ancestors)]
    ancestors.sort(key=lambda ancestor: ancestor["level"])
    if ancestors and not any(ancestor["level_explicit"] for ancestor in ancestors):
        for index, ancestor in enumerate(ancestors):
            ancestor["level"] = index + 1

    raw_name = normalized_source.get("name", normalized_source.get("element_name",
                                             normalized_source.get("tag")))
    namespace = normalized_source.get("namespace")
    tag = qualified_tag(raw_name, namespace)

    sibling_count = normalized_source.get(
        "same_name_children",
        normalized_source.get("same_name_siblings",
                             normalized_source.get("sibling_count",
                                                   normalized_source.get("same_tag_children"))))
    if sibling_count is not None:
        sibling_count = int(sibling_count)

    cut_at = normalized_source.get("cut_at",
                                   normalized_source.get("cut_time",
                                                        normalized_source.get("cut_timestamp")))
    return {
        "node_id": normalized_source.get("node_id", normalized_source.get("slice_node_id")),
        "tag": tag,
        "local_name": normalized_source.get("local_name") or local_name_of(tag),
        "namespace": namespace or (etree.QName(tag).namespace if tag and tag.startswith("{") else None),
        "cut_at": cut_at,
        "cut_dt": parse_time(cut_at),
        "round_id": normalized_source.get("round_id", normalized_source.get("round")),
        "same_name_children": sibling_count,
        "ancestors": ancestors,
        "source": normalized_source.get("source"),
    }


def coerce_slice_element(slice_input):
    """Coerce a slice path, XML string/bytes, Element or ElementTree to Element."""
    if slice_input is None:
        raise SliceReviewError("A slice (XML element, XML string/bytes or file path) is required.")
    if isinstance(slice_input, etree._Element):
        return slice_input
    if isinstance(slice_input, etree.ElementTree):
        return slice_input.getroot()
    if isinstance(slice_input, (bytes, bytearray)):
        return etree.fromstring(bytes(slice_input))
    if isinstance(slice_input, str):
        stripped = slice_input.strip()
        if stripped.startswith("<"):
            return etree.fromstring(slice_input.encode("utf-8"))
        return etree.parse(slice_input).getroot()
    if hasattr(slice_input, "read"):
        return etree.parse(slice_input).getroot()
    raise SliceReviewError("Unsupported slice input type: {}".format(type(slice_input).__name__))


def _resolve_reference_attribute(ancestor, attribute_name, cut_dt):
    """Resolve one certified ancestor attribute at the cut instant.

    Returns ``(state, value, alternatives)`` where state is one of
    ``concrete``, ``ambiguous`` or ``unevidenced``.
    """
    attributes = ancestor["attributes"]
    if attribute_name in attributes:
        evidence_value = attributes[attribute_name]
        if evidence_value is None:
            return "unevidenced", None, []
        if isinstance(evidence_value, (list, tuple)):
            alternatives = [str(item) for item in evidence_value]
            return "ambiguous", None, alternatives
        return "concrete", str(evidence_value), []

    if attribute_name in ancestor["unverified_attributes"]:
        return "unevidenced", None, []

    history_entries = [entry for entry in ancestor["attribute_history"]
                       if isinstance(entry, dict)
                       and entry.get("attribute_name", entry.get("attribute")) == attribute_name]
    if history_entries:
        if cut_dt is None:
            return "unevidenced", None, [str(entry.get("value")) for entry in history_entries if entry.get("value") is not None]
        active = []
        for entry in history_entries:
            valid_from = parse_time(entry.get("valid_from", entry.get("from")))
            valid_to = parse_time(entry.get("valid_to", entry.get("to")))
            if valid_from is not None and cut_dt < valid_from:
                continue
            if valid_to is not None and cut_dt >= valid_to:
                continue
            if entry.get("value") is not None:
                active.append(str(entry["value"]))
        if len(active) == 1:
            return "concrete", active[0], []
        if len(active) > 1:
            return "ambiguous", None, sorted(set(active))
        return "unevidenced", None, [str(entry.get("value")) for entry in history_entries if entry.get("value") is not None]

    return "unevidenced", None, []


def _condition_pending(entry, reason, reference=None, alternatives=None):
    pending = {
        "check": "rule_condition_reference_attribute",
        "reason": reason,
        "detail": "Required reference attribute has no concrete certified value at the fixed depth.",
        "reference": reference or {},
        "alternatives": alternatives or [],
    }
    return pending


def _ancestor_at_depth(credential, depth):
    """Return the credential ancestor at the fixed ``preceding_elements`` depth.

    Explicit per-ancestor ``level`` certificates are matched exactly (which also
    supports sparse chains); otherwise the nearest-parent-first list is indexed
    positionally (depth 1 is the immediate parent).
    """
    ancestors = credential["ancestors"]
    if any(ancestor["level_explicit"] for ancestor in ancestors):
        for ancestor in ancestors:
            if ancestor["level"] == depth:
                return ancestor
    if 1 <= depth <= len(ancestors):
        return ancestors[depth - 1]
    return None


def evaluate_conditions(element, ruleset, credential):
    """Evaluate a ruleset's conditions against the slice plus credential chain.

    Mirrors the boolean evaluation in
    :func:`validify.validify.assess_element_structure`, with the credential
    chain replacing live ancestors and a third ``pending`` outcome for
    unevidenced but existing fixed-level references.
    """
    pending_checks = []
    trace = []
    cut_dt = credential["cut_dt"]

    for condition in ruleset.get("rule_conditions", []):
        if len(condition.get("text_values", [])) > 0:
            if element.text not in condition["text_values"]:
                trace.append({"condition": "text_values", "outcome": "skip",
                               "reason": "TEXT_VALUE_MISMATCH"})
                return {"outcome": "skip", "reason": "TEXT_VALUE_MISMATCH",
                        "pending": [], "trace": trace}

        for attribute in condition.get("attribute_def", []):
            attribute_name = attribute["attribute_name"]
            allowed_values = attribute.get("allowed_values", [])
            if attribute_name not in element.attrib:
                trace.append({"condition": "attribute_def", "attribute_name": attribute_name,
                               "outcome": "skip", "reason": "OWN_ATTRIBUTE_ABSENT"})
                return {"outcome": "skip", "reason": "OWN_ATTRIBUTE_ABSENT",
                        "pending": [], "trace": trace}
            if element.attrib[attribute_name] not in allowed_values:
                trace.append({"condition": "attribute_def", "attribute_name": attribute_name,
                               "outcome": "skip", "reason": "OWN_ATTRIBUTE_VALUE_MISMATCH"})
                return {"outcome": "skip", "reason": "OWN_ATTRIBUTE_VALUE_MISMATCH",
                        "pending": [], "trace": trace}

        for reference in condition.get("reference_elements", []):
            depth = int(reference.get("preceding_elements", 1))
            expected_tag = qualified_tag(reference["element_name"])
            reference_attributes = reference.get("attribute_def", [])

            if depth <= 0:
                target_node_id = credential["node_id"]
                target_level = 0
            else:
                ancestor = _ancestor_at_depth(credential, depth)
                if ancestor is None:
                    trace.append({"condition": "reference_elements", "level": depth,
                                   "expected_tag": expected_tag, "outcome": "skip",
                                   "reason": "LEVEL_MISSING",
                                   "available_levels": [a["level"] for a in credential["ancestors"]]})
                    return {"outcome": "skip", "reason": "LEVEL_MISSING",
                            "pending": [], "trace": trace}
                target_node_id = ancestor["node_id"]
                target_level = depth
                if ancestor["tag"] != expected_tag:
                    trace.append({"condition": "reference_elements", "level": depth,
                                   "expected_tag": expected_tag, "actual_tag": ancestor["tag"],
                                   "outcome": "skip", "reason": "TAG_MISMATCH"})
                    return {"outcome": "skip", "reason": "TAG_MISMATCH",
                            "pending": [], "trace": trace}

            for attribute in reference_attributes:
                attribute_name = attribute["attribute_name"]
                allowed_values = attribute.get("allowed_values", [])
                if depth <= 0:
                    if attribute_name not in element.attrib:
                        return {"outcome": "skip", "reason": "REFERENCE_ATTRIBUTE_ABSENT",
                                "pending": [], "trace": trace}
                    if element.attrib[attribute_name] not in allowed_values:
                        return {"outcome": "skip", "reason": "REFERENCE_ATTRIBUTE_VALUE_MISMATCH",
                                "pending": [], "trace": trace}
                    continue

                state, value, alternatives = _resolve_reference_attribute(ancestor, attribute_name, cut_dt)
                reference_coord = {
                    "element_name": expected_tag,
                    "local_name": local_name_of(expected_tag),
                    "level": target_level,
                    "node_id": target_node_id,
                    "attribute_name": attribute_name,
                    "cut_at": credential["cut_at"],
                    "round_id": credential["round_id"],
                }
                if state == "unevidenced":
                    candidates = alternatives or list(allowed_values)
                    pending_checks.append(_condition_pending(
                        attribute, PENDING_ATTRIBUTE_UNEVIDENCED, reference_coord, candidates))
                    trace.append({"condition": "reference_elements", "level": depth,
                                   "attribute_name": attribute_name, "outcome": "pending",
                                   "reason": PENDING_ATTRIBUTE_UNEVIDENCED})
                    continue
                if state == "ambiguous":
                    pending_checks.append(_condition_pending(
                        attribute, PENDING_ATTRIBUTE_AMBIGUOUS, reference_coord, alternatives))
                    trace.append({"condition": "reference_elements", "level": depth,
                                   "attribute_name": attribute_name, "outcome": "pending",
                                   "reason": PENDING_ATTRIBUTE_AMBIGUOUS,
                                   "alternatives": alternatives})
                    continue
                if value not in allowed_values:
                    trace.append({"condition": "reference_elements", "level": depth,
                                   "attribute_name": attribute_name, "value": value,
                                   "allowed_values": allowed_values, "outcome": "skip",
                                   "reason": "REFERENCE_ATTRIBUTE_VALUE_MISMATCH"})
                    return {"outcome": "skip", "reason": "REFERENCE_ATTRIBUTE_VALUE_MISMATCH",
                            "pending": [], "trace": trace}
                trace.append({"condition": "reference_elements", "level": depth,
                               "attribute_name": attribute_name, "value": value,
                               "outcome": "satisfied"})

    if pending_checks:
        return {"outcome": "pending", "reason": PENDING_ATTRIBUTE_UNEVIDENCED,
                "pending": pending_checks, "trace": trace}
    return {"outcome": "apply", "reason": None, "pending": [], "trace": trace}


def _make_result(message_id, message_text, element, element_path, extra=None):
    result = {
        "message_id": message_id,
        "message_text": message_text,
        "element_name": element.tag,
        "element_local_name": etree.QName(element).localname,
        "element_sourceline": element.sourceline,
        "element_path": element_path,
        "review_state": REVIEW_STATE_CONFIRMED,
        "scope": "slice-root",
    }
    if extra:
        result.update(extra)
    return result


def _root_element_path(element, credential):
    ancestor_names = [ancestor["local_name"] or local_name_of(ancestor["tag"])
                      for ancestor in reversed(credential["ancestors"])]
    slice_local = etree.QName(element).localname
    if ancestor_names:
        return "/" + "/".join(ancestor_names + [slice_local])
    return "/" + slice_local


def _apply_root_checks(element, ruleset, credential, message_lang, slice_id, node_id):
    """Apply one satisfied ruleset to the admitted slice root.

    This mirrors every check in ``assess_element_structure`` so slice re-review
    has the same Validify semantics, while max occurrence is sourced from the
    credential's certified same-name child count.
    """
    findings = []
    element_name = element.tag
    element_path = _root_element_path(element, credential)
    element_attributes = element.attrib
    element_subelements = [subelement.tag for subelement in element]
    anchor = {"slice_id": slice_id, "node_id": node_id}

    def add(message_id, template_args, extra=None):
        message_text = get_message_by_id(message_id, message_lang).format(*template_args)
        result_extra = dict(anchor)
        if extra:
            result_extra.update(extra)
        findings.append(_make_result(message_id, message_text, element, element_path, result_extra))

    if not ruleset["element_children_optional"]:
        if len(element) == 0:
            add("0001", [element_name])

    if not ruleset["element_content_optional"]:
        if get_compare_value(element) == "":
            add("0002", [element_name])

    for element_attribute in element_attributes:
        if (element_attribute not in ruleset["optional_attributes"]
                and element_attribute not in ruleset["obligatory_attributes"]):
            add("0003", [element_name, element_attribute], {"attribute_name": element_attribute})

    for obligatory_attribute in ruleset["obligatory_attributes"]:
        if obligatory_attribute not in element_attributes:
            add("0004", [element_name, obligatory_attribute],
                {"attribute_name": obligatory_attribute, "check": "obligatory_attributes"})

    for element_subelement in element_subelements:
        if (element_subelement not in ruleset["optional_subelements"]
                and element_subelement not in ruleset["obligatory_subelements"]):
            if str(element_subelement).startswith("<cyfunction Comment"):
                continue
            add("0005", [element_name, element_subelement])

    for obligatory_subelement in ruleset["obligatory_subelements"]:
        if obligatory_subelement not in element_subelements:
            add("0006", [element_name, obligatory_subelement])

    if ruleset["max_occurence"] is not None:
        sibling_count = credential["same_name_children"]
        if sibling_count is None and credential["ancestors"]:
            sibling_count = credential["ancestors"][0].get("same_name_children")
        if sibling_count is None:
            findings_pending_marker = {
                "check": "max_occurence",
                "reason": PENDING_SIBLING_COUNT_UNEVIDENCED,
                "detail": "The credential does not certify the same-name child count under the real parent.",
                "element_name": element_name,
                "element_local_name": etree.QName(element).localname,
                "max_occurence": ruleset["max_occurence"],
                "slice_id": slice_id,
                "node_id": node_id,
            }
            return findings, [findings_pending_marker]
        if sibling_count > ruleset["max_occurence"]:
            add("0007", [element_name, sibling_count, ruleset["max_occurence"]],
                {"occurrence_count": sibling_count,
                 "max_occurence": ruleset["max_occurence"],
                 "check": "max_occurence"})

    if ruleset["text_character_content_allowed"] is False:
        if element.text is not None and element.text != "":
            add("0008", [element_name])
    if ruleset["tail_character_content_allowed"] is False:
        if element.tail is not None and element.tail != "":
            add("0009", [element_name])

    if len(ruleset["allowed_values"]) > 0:
        if element.text is not None:
            if element.text not in ruleset["allowed_values"]:
                add("0010", [element_name, element.text, ", ".join(ruleset["allowed_values"])])

    if len(ruleset["allowed_patterns"]) > 0:
        valid_value = False
        if element.text is not None:
            for pattern in ruleset["allowed_patterns"]:
                if re.compile(pattern).match(element.text):
                    valid_value = True
                    break
        if not valid_value:
            add("0011", [element_name, element.text, ", ".join(ruleset["allowed_patterns"])])

    for attribute_definition in ruleset["attribute_def"]:
        attribute_name = attribute_definition["attribute_name"]
        if attribute_name in element.attrib:
            if len(attribute_definition["allowed_values"]) > 0:
                if element.attrib[attribute_name] not in attribute_definition["allowed_values"]:
                    add("0012", [element_name, attribute_name,
                                 element.attrib[attribute_name],
                                 ", ".join(attribute_definition["allowed_values"])],
                        {"attribute_name": attribute_name})
            if len(attribute_definition["allowed_patterns"]) > 0:
                valid_value = False
                for pattern in attribute_definition["allowed_patterns"]:
                    if re.compile(pattern).match(element.attrib[attribute_name]):
                        valid_value = True
                        break
                if not valid_value:
                    add("0013", [element_name, attribute_name,
                                 element.attrib[attribute_name],
                                 ", ".join(attribute_definition["allowed_patterns"])],
                        {"attribute_name": attribute_name})

    return findings, []


def _assess_descendants(slice_element, validation_rules, message_lang, slice_id):
    """Run the untouched Validify assessor on elements inside the slice."""
    from validify.validify import assess_element_structure

    descendant_findings = []
    for descendant in slice_element.findall(".//{*}*"):
        normalize_space.parse_xml_content(descendant)
        descendant_results = []
        assess_element_structure(
            descendant, descendant.sourceline, {}, validation_rules,
            [], descendant_results, message_lang, False, False)
        for result in descendant_results:
            result["review_state"] = REVIEW_STATE_CONFIRMED
            result["scope"] = "slice-descendant"
            result["slice_id"] = slice_id
            result["node_id"] = None
            descendant_findings.append(result)
    return descendant_findings


def _aggregate_status(findings, pending_checks):
    if pending_checks:
        return STATUS_PENDING
    if findings:
        return STATUS_VIOLATIONS
    return STATUS_VALID


def review_slice(slice_input=None, credential=None, validation_rules=None,
                 message_lang=None, log_to_console=False, log_debug=False,
                 slice_id=None, rules=None):
    """Re-review one named sub-slice against Validify rules plus its credential.

    Returns a JSON-serializable receipt dict.  Confirmed Validify-shaped
    findings are in ``receipt["findings"]``; evidence gaps that must be checked
    externally are in ``receipt["pending_checks"]``.  Use
    :func:`validate_slice` for the findings list only.
    """
    if validation_rules is None:
        validation_rules = rules
    if validation_rules is None:
        validation_rules = compile_test_rules()
        _log("No validation rules defined; using example rules for slice review.",
             "warn", log_to_console)
    if message_lang is None:
        message_lang = "de"
    elif message_lang not in ("de", "en"):
        message_lang = "de"

    normalized_credential = normalize_credential(credential)
    slice_element = coerce_slice_element(slice_input)
    normalize_space.parse_xml_content(slice_element)

    resolved_slice_id = slice_id or normalized_credential["node_id"] or "slice-1"
    node_id = normalized_credential["node_id"] or resolved_slice_id

    receipt_id = "rcpt_{}".format(uuid.uuid4().hex[:12])
    findings = []
    pending_checks = []
    condition_trace = []

    rulesets = validation_rules.get(slice_element.tag, []) if isinstance(validation_rules, dict) else []
    if slice_element.tag not in validation_rules:
        _log("No ruleset for slice element {}".format(slice_element.tag),
             "debug", log_to_console, log_debug)

    for ruleset_index, ruleset in enumerate(rulesets):
        verdict = evaluate_conditions(slice_element, ruleset, normalized_credential)
        for trace_entry in verdict["trace"]:
            trace_entry["ruleset_index"] = ruleset_index
            condition_trace.append(trace_entry)

        if verdict["outcome"] == "skip":
            _log("Slice ruleset {} skipped: {}".format(ruleset_index, verdict["reason"]),
                 "debug", log_to_console, log_debug)
            continue
        if verdict["outcome"] == "pending":
            for pending_entry in verdict["pending"]:
                pending_entry["ruleset_index"] = ruleset_index
                pending_entry["slice_id"] = resolved_slice_id
                pending_entry["node_id"] = node_id
                pending_checks.append(pending_entry)
            continue

        root_findings, root_pending = _apply_root_checks(
            slice_element, ruleset, normalized_credential, message_lang,
            resolved_slice_id, node_id)
        for pending_entry in root_pending:
            pending_entry["ruleset_index"] = ruleset_index
            pending_entry["slice_id"] = resolved_slice_id
            pending_entry["node_id"] = node_id
            pending_checks.append(pending_entry)
        findings.extend(root_findings)

    findings.extend(_assess_descendants(slice_element, validation_rules,
                                        message_lang, resolved_slice_id))

    status = _aggregate_status(findings, pending_checks)
    receipt_credential = {key: value for key, value in normalized_credential.items()
                          if key != "cut_dt"}
    receipt = {
        "receipt_type": "slice",
        "receipt_id": receipt_id,
        "status": status,
        "slice_id": resolved_slice_id,
        "node_id": node_id,
        "element_name": slice_element.tag,
        "element_local_name": etree.QName(slice_element).localname,
        "element_sourceline": slice_element.sourceline,
        "element_path": _root_element_path(slice_element, normalized_credential),
        "round_id": normalized_credential["round_id"],
        "cut_at": normalized_credential["cut_at"],
        "credential": receipt_credential,
        "slice_xml": etree.tostring(slice_element, encoding="unicode"),
        "validation_rules": validation_rules,
        "message_lang": message_lang,
        "findings": findings,
        "pending_checks": pending_checks,
        "condition_trace": condition_trace,
        "reopened_from": None,
        "reopen_count": 0,
    }
    _log("Slice receipt {} for {}: {} confirmed findings, {} pending checks.".format(
        receipt_id, slice_element.tag, len(findings), len(pending_checks)),
        "info", log_to_console)
    return receipt


def validate_slice(slice_input=None, credential=None, validation_rules=None,
                   message_lang=None, log_to_console=False, log_debug=False,
                   slice_id=None, rules=None):
    """Return only the confirmed Validify-shaped findings for one slice."""
    receipt = review_slice(
        slice_input=slice_input, credential=credential,
        validation_rules=validation_rules if validation_rules is not None else rules,
        message_lang=message_lang,
        log_to_console=log_to_console, log_debug=log_debug, slice_id=slice_id)
    return receipt["findings"]


def _normalize_request(request, index):
    if isinstance(request, (tuple, list)) and len(request) == 2:
        slice_input, credential = request
        slice_id = None
    elif isinstance(request, dict):
        slice_input = request.get("slice", request.get("slice_input",
                                  request.get("xml", request.get("input"))))
        credential = request.get("credential", request.get("voucher"))
        slice_id = request.get("slice_id") or request.get("id")
    else:
        raise SliceReviewError(
            "Batch requests must be (slice, credential) pairs or mappings; got {}".format(
                type(request).__name__))
    return slice_input, credential, slice_id


def _candidate_values_from_rules(validation_rules, expected_tag, attribute_name, depth):
    candidates = []
    for rulesets in validation_rules.values():
        if not isinstance(rulesets, list):
            continue
        for ruleset in rulesets:
            if not isinstance(ruleset, dict):
                continue
            for condition in ruleset.get("rule_conditions", []):
                for reference in condition.get("reference_elements", []):
                    if int(reference.get("preceding_elements", 1)) != depth:
                        continue
                    if qualified_tag(reference["element_name"]) != expected_tag:
                        continue
                    for attribute in reference.get("attribute_def", []):
                        if attribute["attribute_name"] == attribute_name:
                            for value in attribute.get("allowed_values", []):
                                if value not in candidates:
                                    candidates.append(value)
    return candidates


def _patch_credential_assignment(credential, coordinate, value):
    patched = copy.deepcopy(credential)
    ancestors = patched["ancestors"]
    target_index = coordinate["level"] - 1
    target = None
    for ancestor in ancestors:
        if coordinate.get("node_id") and ancestor.get("node_id") == coordinate["node_id"]:
            target = ancestor
            break
    if target is None and 0 <= target_index < len(ancestors):
        target = ancestors[target_index]
    if target is None:
        raise SliceReviewError("Cannot project assignment onto missing credential level.")
    target["attributes"][coordinate["attribute_name"]] = value
    target["unverified_attributes"] = [
        name for name in target.get("unverified_attributes", [])
        if name != coordinate["attribute_name"]]
    return patched


def _correlate_batch(requests, receipts, validation_rules, message_lang, log_to_console):
    groups = {}
    group_order = []
    for request, receipt in zip(requests, receipts):
        for pending_entry in receipt["pending_checks"]:
            reference = pending_entry.get("reference")
            if not reference:
                continue
            key = (reference.get("element_name"), reference.get("node_id"),
                   reference.get("level"), reference.get("attribute_name"),
                   receipt.get("round_id"), _time_key(receipt.get("cut_at")))
            if key not in groups:
                groups[key] = {"key": key, "coordinates": reference,
                               "round_id": receipt.get("round_id"),
                               "cut_at": receipt.get("cut_at"),
                               "slice_ids": [], "pending_entries": []}
                group_order.append(key)
            group = groups[key]
            if receipt["slice_id"] not in group["slice_ids"]:
                group["slice_ids"].append(receipt["slice_id"])
            group["pending_entries"].append(pending_entry)

    correlation_groups = []
    ambiguities = []
    for key in group_order:
        group = groups[key]
        coordinate = group["coordinates"]
        candidates = []
        for pending_entry in group["pending_entries"]:
            for alternative in pending_entry.get("alternatives", []):
                if alternative not in candidates:
                    candidates.append(alternative)
        if not candidates:
            candidates = _candidate_values_from_rules(
                validation_rules, coordinate.get("element_name"),
                coordinate.get("attribute_name"), int(coordinate.get("level", 1)))

        member_requests = {}
        for request, receipt in zip(requests, receipts):
            if receipt["slice_id"] in group["slice_ids"]:
                member_requests[receipt["slice_id"]] = request

        worlds = []
        for candidate in candidates:
            assignment = {coordinate["attribute_name"]: candidate}
            world_slice_findings = {}
            for slice_id in group["slice_ids"]:
                original_slice_input, original_credential, _ = member_requests[slice_id]
                base_credential = normalize_credential(original_credential)
                patched_credential = _patch_credential_assignment(
                    base_credential, coordinate, candidate)
                world_receipt = review_slice(
                    slice_input=original_slice_input, credential=patched_credential,
                    validation_rules=validation_rules, message_lang=message_lang,
                    log_to_console=False, slice_id=slice_id)
                world_slice_findings[slice_id] = [
                    {"message_id": finding["message_id"],
                     "attribute_name": finding.get("attribute_name"),
                     "element_name": finding["element_name"],
                     "message_text": finding["message_text"]}
                    for finding in world_receipt["findings"]
                    if finding.get("scope") == "slice-root"
                ]
            missing_classes = sorted({
                finding.get("attribute_name")
                for findings in world_slice_findings.values()
                for finding in findings
                if finding["message_id"] == "0004" and finding.get("attribute_name")
            })
            culprit_ids = sorted({
                slice_id for slice_id, findings in world_slice_findings.items()
                for finding in findings if finding["message_id"] == "0004"
            })
            worlds.append({
                "assignment": assignment,
                "slice_findings": world_slice_findings,
                "missing_attribute_classes": missing_classes,
                "culprit_slice_ids": culprit_ids,
            })

        culprit_profiles = {tuple(world["culprit_slice_ids"]) for world in worlds}
        ambiguous_culprit = len(culprit_profiles) > 1
        evidence_reasons = {pending_entry.get("reason")
                            for pending_entry in group["pending_entries"]}
        evidence_state = ("ambiguous" if PENDING_ATTRIBUTE_AMBIGUOUS in evidence_reasons
                          else "unevidenced")
        group_report = {
            "group_id": "context-{}".format(len(correlation_groups) + 1),
            "coordinates": coordinate,
            "round_id": group["round_id"],
            "cut_at": group["cut_at"],
            "slice_ids": group["slice_ids"],
            "evidence_state": evidence_state,
            "candidate_values": candidates,
            "worlds": worlds,
            "ambiguous_culprit": ambiguous_culprit,
            "conclusion": STATUS_PENDING if ambiguous_culprit or len(candidates) != 1 else "reviewable",
        }
        correlation_groups.append(group_report)
        if ambiguous_culprit:
            ambiguities.append({
                "kind": "EXCLUSIVE_CONDITIONAL_DEFECT",
                "coordinates": coordinate,
                "slice_ids": group["slice_ids"],
                "candidate_values": candidates,
                "world_culprits": [world["culprit_slice_ids"] for world in worlds],
                "message": (
                    "The shared ancestor attribute {attr} at level {level} is certified only as one of "
                    "{values}; the batch has exactly one conditional missing-attribute class per possible "
                    "world, but the responsible slice cannot be assigned without concrete evidence."
                ).format(attr=coordinate.get("attribute_name"), level=coordinate.get("level"),
                         values=candidates),
            })

    return {"groups": correlation_groups, "ambiguities": ambiguities}


def _time_key(value):
    parsed = parse_time(value)
    return parsed.isoformat() if parsed is not None else value


def review_slices(requests, validation_rules=None, message_lang=None,
                  log_to_console=False, log_debug=False, batch_id=None, rules=None):
    """Re-review a batch of ``(slice, credential)`` requests.

    Each slice gets its own receipt; the batch receipt additionally correlates
    slices that share a real ancestor node, cut time and unresolved attribute
    evidence, enumerating the mutually exclusive reviewable worlds without
    guessing which slice carries a conditional defect.
    """
    if validation_rules is None:
        validation_rules = rules
    if validation_rules is None:
        validation_rules = compile_test_rules()
    if message_lang is None:
        message_lang = "de"
    elif message_lang not in ("de", "en"):
        message_lang = "de"

    normalized_requests = [_normalize_request(request, index)
                           for index, request in enumerate(requests)]
    coerced_requests = []
    receipts = []
    for index, (slice_input, credential, slice_id) in enumerate(normalized_requests):
        if not slice_id and isinstance(credential, dict):
            slice_id = credential.get("node_id")
        if not slice_id:
            slice_id = "slice-{}".format(index + 1)
        element = coerce_slice_element(slice_input)
        coerced_requests.append((element, credential, slice_id))
        receipts.append(review_slice(
            slice_input=element, credential=credential,
            validation_rules=validation_rules, message_lang=message_lang,
            log_to_console=log_to_console, log_debug=log_debug, slice_id=slice_id))

    correlation = _correlate_batch(coerced_requests, receipts, validation_rules,
                                   message_lang, log_to_console)

    confirmed_count = sum(len(receipt["findings"]) for receipt in receipts)
    pending_count = sum(len(receipt["pending_checks"]) for receipt in receipts)
    if pending_count > 0 or correlation["ambiguities"]:
        status = STATUS_PENDING
    elif confirmed_count > 0:
        status = STATUS_VIOLATIONS
    else:
        status = STATUS_VALID

    batch_receipt = {
        "receipt_type": "batch",
        "receipt_id": "batch_{}".format(uuid.uuid4().hex[:12]),
        "batch_id": batch_id or "batch_{}".format(uuid.uuid4().hex[:10]),
        "status": status,
        "message_lang": message_lang,
        "validation_rules": validation_rules,
        "slice_count": len(receipts),
        "findings": [finding for receipt in receipts for finding in receipt["findings"]],
        "pending_checks": [pending for receipt in receipts for pending in receipt["pending_checks"]],
        "slices": receipts,
        "batch": correlation,
        "summary": {
            "slice_count": len(receipts),
            "confirmed_findings": confirmed_count,
            "pending_checks": pending_count,
            "ambiguity_groups": len(correlation["ambiguities"]),
        },
        "reopened_from": None,
        "reopen_count": 0,
    }
    _log("Batch {} reviewed: {} slices, {} confirmed findings, {} pending checks.".format(
        batch_receipt["batch_id"], len(receipts), confirmed_count, pending_count),
        "info", log_to_console)
    return batch_receipt


review_batch = review_slices
review_cuts = review_slices
review_cut = review_slice
validate_cut = validate_slice


def _deep_merge_credential(base, updates):
    merged = copy.deepcopy(base)
    if not isinstance(updates, dict):
        return merged
    for key, value in updates.items():
        if key == "ancestors" and isinstance(value, list):
            existing = merged.setdefault("ancestors", [])
            for update_ancestor in value:
                if not isinstance(update_ancestor, dict):
                    existing.append(update_ancestor)
                    continue
                matched = None
                if update_ancestor.get("node_id") is not None:
                    matched = next((ancestor for ancestor in existing
                                    if ancestor.get("node_id") == update_ancestor["node_id"]), None)
                if matched is None and update_ancestor.get("level") is not None:
                    index = int(update_ancestor["level"]) - 1
                    if 0 <= index < len(existing):
                        matched = existing[index]
                if matched is None:
                    existing.append(copy.deepcopy(update_ancestor))
                else:
                    for ancestor_key, ancestor_value in update_ancestor.items():
                        if ancestor_key == "attributes" and isinstance(ancestor_value, dict):
                            matched.setdefault("attributes", {}).update(ancestor_value)
                        else:
                            matched[ancestor_key] = copy.deepcopy(ancestor_value)
        elif key == "attributes" and isinstance(value, dict):
            merged.setdefault("attributes", {}).update(value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def reopen_receipt(receipt, slice_input=None, credential=None, credential_updates=None,
                   validation_rules=None, message_lang=None, log_to_console=False):
    """Re-open a prior slice or batch receipt from its stored coordinates.

    A receipt embeds the delivered slice XML, the normalized credential
    (real parent nodes, fixed levels, cut time and same-name counts) and the
    rules, so it can be re-reviewed later with the same round coordinates or
    with supplementary evidence that resolves prior ``pending`` checks.
    """
    if not isinstance(receipt, dict) or "receipt_type" not in receipt:
        raise SliceReviewError("A slice or batch receipt returned by review_slice/review_slices is required.")

    rules = validation_rules if validation_rules is not None else receipt.get("validation_rules")
    language = message_lang or receipt.get("message_lang") or "en"

    if receipt["receipt_type"] == "batch":
        requests = []
        updates_by_slice = credential_updates if isinstance(credential_updates, dict) else {}
        for slice_receipt in receipt.get("slices", []):
            stored_credential = copy.deepcopy(slice_receipt.get("credential") or {})
            update = updates_by_slice.get(slice_receipt.get("slice_id")) \
                or updates_by_slice.get(slice_receipt.get("node_id"))
            if update:
                stored_credential = _deep_merge_credential(stored_credential, update)
            requests.append({
                "slice": slice_receipt.get("slice_xml"),
                "credential": credential if credential is not None and len(receipt.get("slices", [])) == 1
                else stored_credential,
                "slice_id": slice_receipt.get("slice_id"),
            })
        new_receipt = review_slices(
            requests, validation_rules=rules, message_lang=language,
            log_to_console=log_to_console, batch_id=receipt.get("batch_id"))
        new_receipt["reopened_from"] = receipt.get("receipt_id")
        new_receipt["reopen_count"] = receipt.get("reopen_count", 0) + 1
        return new_receipt

    stored_credential = copy.deepcopy(receipt.get("credential") or {})
    if credential is not None:
        effective_credential = credential
    elif credential_updates:
        effective_credential = _deep_merge_credential(stored_credential, credential_updates)
    else:
        effective_credential = stored_credential
    effective_slice = slice_input if slice_input is not None else receipt.get("slice_xml")

    new_receipt = review_slice(
        slice_input=effective_slice, credential=effective_credential,
        validation_rules=rules, message_lang=language,
        log_to_console=log_to_console, slice_id=receipt.get("slice_id"))
    new_receipt["reopened_from"] = receipt.get("receipt_id")
    new_receipt["reopen_count"] = receipt.get("reopen_count", 0) + 1
    return new_receipt
