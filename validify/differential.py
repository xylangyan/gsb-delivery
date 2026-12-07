"""Offline differential validation entry point for catalog XML batches.

The catalog library receives XML batches with small changes (items moved in or
out of a branch, same-named children reordered, original content edited). The
duty desk only acts on Validify hints that are *newly raised* or *withdrawn* by
a batch, so this module compares two document versions and reports the true
difference.

Stable hint identity
--------------------
A validation hint is matched across versions by :func:`finding_key`, which is
built from:

* the stable ``rule_id`` of the ruleset that produced the hint (or message id
  plus the fully qualified element name),
* the Validify message id,
* the **complete** element name in Clark notation (``{namespace}local``), so a
  same-local-name element from another namespace is never conflated,
* the original document registration number (``reg-no`` by default) of the
  anchored node,
* the structured constraint name (attribute or subelement).

The key deliberately excludes the current source line, the positional ordinal
in an XPath (``catalogItem[2]``) and the localized message text. Reordering
same-named children, re-emitting the file with new line numbers or switching
``message_lang`` therefore keeps the same hint identity.

Two execution modes
-------------------
* ``mode="full"`` (default): both versions are validated with the regular full
  :func:`validify.validate` entry. The tiny comparison sample is verified this
  way as the oracle.
* ``mode="incremental"``: structural changes are detected from the stable
  registration index; only the parent domains touched by the change (the parent
  element plus all of its direct children) are re-assessed with the real rule
  engine. Structural rules such as ``max_occurence`` are evaluated for *every*
  sibling in the domain, so an old child affected by a new sibling is re-checked
  instead of only validating the incoming row. Recomputed domain findings are
  merged with the untouched baseline list. This is the path intended for large
  warehouse ingestion; the ordinary :func:`validify.validate` entry is unchanged.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os

from lxml import etree

from validify.helpers import normalize_space
from validify.validify import assess_element_structure, assess_root_element, validate

DEFAULT_REGISTRATION_ATTRIBUTE = "reg-no"

MODE_FULL = "full"
MODE_INCREMENTAL = "incremental"


# ---------------------------------------------------------------------------
# Stable locations and fingerprints
# ---------------------------------------------------------------------------

def positional_xpath(element: etree.Element) -> str:
    """Return a readable positional XPath for an element.

    Example: ``/catalogBatch[1]/library[1]/branch[1]/catalogItem[2]``.

    The numeric predicates are location data only: they shift when same-named
    siblings are reordered and must never be part of the stable hint identity.
    """

    steps = []
    node = element
    while node is not None and isinstance(node.tag, str):
        parent = node.getparent()
        if parent is None:
            same_tag_siblings = [node]
        else:
            same_tag_siblings = [
                sibling for sibling in parent
                if isinstance(sibling.tag, str) and sibling.tag == node.tag
            ]
        position = same_tag_siblings.index(node) + 1
        steps.append("{0}[{1}]".format(etree.QName(node.tag).localname, position))
        node = parent
    return "/" + "/".join(reversed(steps))


def content_fingerprint(element: etree.Element) -> str:
    """Deterministic fingerprint of an element's name, attributes and content.

    Whitespace in text is normalized so pretty-printing differences do not look
    like content edits. The element's own source line and positional position
    are intentionally not part of the fingerprint.
    """

    digest = hashlib.sha1()

    def update_node(node: etree.Element) -> None:
        digest.update(node.tag.encode("utf-8"))
        digest.update(b"\x00")
        for attribute_name, attribute_value in sorted(node.attrib.items()):
            digest.update(attribute_name.encode("utf-8"))
            digest.update(b"=")
            digest.update(attribute_value.encode("utf-8"))
            digest.update(b"\x00")
        digest.update(" ".join((node.text or "").split()).encode("utf-8"))
        digest.update(b"\x00")
        for child in node:
            if isinstance(child.tag, str):
                update_node(child)
        digest.update(b"\x01")

    update_node(element)
    return digest.hexdigest()


def _location_record(record: dict) -> dict:
    """Project a node index record to a JSON-serializable location."""

    return {
        "registration": record.get("registration"),
        "element_name": record.get("tag"),
        "element_local_name": record.get("local_name"),
        "namespace": record.get("namespace"),
        "sourceline": record.get("sourceline"),
        "xpath_positional": record.get("xpath_positional"),
        "domain_key": record.get("domain_key"),
    }


def build_node_index(tree, registration_attribute: str = DEFAULT_REGISTRATION_ATTRIBUTE) -> dict:
    """Index every element of a document by its stable registration number.

    The index records the fully qualified tag (Clark notation), source line,
    positional XPath, parent domain, sibling positions and content fingerprints.
    Elements without the registration attribute are still recorded for location
    lookup, but they cannot serve as stable identity anchors.
    """

    root = tree.getroot() if hasattr(tree, "getroot") else tree
    nodes_by_registration = {}
    element_records = []
    domains = {}

    for element in root.iter():
        if not isinstance(element.tag, str):
            continue

        parent = element.getparent()
        registration = element.get(registration_attribute)
        parent_registration = parent.get(registration_attribute) if parent is not None else None

        if parent is None:
            domain_key = "root:{0}".format(element.tag)
        elif parent_registration:
            domain_key = "reg:{0}".format(parent_registration)
        else:
            domain_key = "tag:{0}".format(parent.tag)

        order_index = 0
        same_tag_index = 0
        if parent is not None:
            element_children = [child for child in parent if isinstance(child.tag, str)]
            order_index = element_children.index(element)
            same_tag_siblings = [child for child in element_children if child.tag == element.tag]
            same_tag_index = same_tag_siblings.index(element)

        record = {
            "registration": registration,
            "tag": element.tag,
            "local_name": etree.QName(element.tag).localname,
            "namespace": etree.QName(element.tag).namespace,
            "sourceline": element.sourceline,
            "xpath_positional": positional_xpath(element),
            "domain_key": domain_key,
            "parent_registration": parent_registration,
            "parent_tag": parent.tag if parent is not None else None,
            "order_index": order_index,
            "same_tag_index": same_tag_index,
            "attributes": dict(element.attrib),
            "attribute_signature": hashlib.sha1(
                repr(sorted(element.attrib.items())).encode("utf-8")
            ).hexdigest(),
            "content_signature": content_fingerprint(element),
            "element": element,
        }
        element_records.append(record)
        if registration is not None:
            nodes_by_registration[registration] = record

        domain = domains.setdefault(domain_key, {
            "domain_key": domain_key,
            "parent_element": parent,
            "parent_registration": parent_registration,
            "parent_tag": record["parent_tag"],
            "children": [],
            "child_registrations": [],
        })
        domain["children"].append(element)
        if registration is not None:
            domain["child_registrations"].append(registration)

    return {
        "tree": tree,
        "root": root,
        "registration_attribute": registration_attribute,
        "nodes": nodes_by_registration,
        "elements": element_records,
        "domains": domains,
    }


def detect_changes(old_index: dict, new_index: dict):
    """Classify structural/content changes between two indexed versions.

    Matching is by the stable registration number. The returned change records
    cover additions, removals, parent moves, full element-name (namespace)
    changes, attribute/content edits and reordering. The second return value is
    the sorted list of affected parent-domain keys for incremental reassessment.
    """

    old_nodes = old_index["nodes"]
    new_nodes = new_index["nodes"]
    changes = []
    affected_domain_keys = set()

    for registration, new_record in new_nodes.items():
        old_record = old_nodes.get(registration)
        if old_record is None:
            affected_domain_keys.add(new_record["domain_key"])
            changes.append({
                "change": "added",
                "aspects": ["added"],
                "registration": registration,
                "old_location": None,
                "new_location": _location_record(new_record),
                "affected_domain_keys": [new_record["domain_key"]],
            })
            continue

        aspects = []
        if old_record["domain_key"] != new_record["domain_key"]:
            aspects.append("moved_parent")
        if old_record["tag"] != new_record["tag"]:
            aspects.append("full_element_name_changed")
        if old_record["attribute_signature"] != new_record["attribute_signature"]:
            aspects.append("attributes_changed")
        if old_record["content_signature"] != new_record["content_signature"]:
            aspects.append("content_changed")
        if old_record["order_index"] != new_record["order_index"]:
            aspects.append("reordered")

        if aspects:
            domain_keys = {old_record["domain_key"], new_record["domain_key"]}
            affected_domain_keys.update(domain_keys)
            changes.append({
                "change": aspects[0],
                "aspects": aspects,
                "registration": registration,
                "old_location": _location_record(old_record),
                "new_location": _location_record(new_record),
                "affected_domain_keys": sorted(domain_keys),
                "reordered": "reordered" in aspects,
                "namespace_move": "full_element_name_changed" in aspects,
                "old_element_name": old_record["tag"],
                "new_element_name": new_record["tag"],
            })

    for registration, old_record in old_nodes.items():
        if registration not in new_nodes:
            affected_domain_keys.add(old_record["domain_key"])
            changes.append({
                "change": "removed",
                "aspects": ["removed"],
                "registration": registration,
                "old_location": _location_record(old_record),
                "new_location": None,
                "affected_domain_keys": [old_record["domain_key"]],
            })

    for domain_key in sorted(set(old_index["domains"]) | set(new_index["domains"])):
        old_sequence = old_index["domains"].get(domain_key, {}).get("child_registrations", [])
        new_sequence = new_index["domains"].get(domain_key, {}).get("child_registrations", [])
        if old_sequence != new_sequence:
            affected_domain_keys.add(domain_key)
            changes.append({
                "change": "domain_child_order_or_membership_changed",
                "aspects": ["reordered" if sorted(old_sequence) == sorted(new_sequence) else "membership_changed"],
                "domain_key": domain_key,
                "old_sequence": old_sequence,
                "new_sequence": new_sequence,
                "affected_domain_keys": [domain_key],
            })

    return changes, sorted(affected_domain_keys)


# ---------------------------------------------------------------------------
# Stable finding identity and diff assembly
# ---------------------------------------------------------------------------

def finding_key(finding: dict) -> tuple:
    """Return the language/position-independent identity of a validation hint."""

    return (
        finding.get("rule_id") or "",
        finding.get("message_id") or "",
        finding.get("element_name") or "",
        finding.get("node_registration") or "",
        finding.get("attribute_name") or finding.get("subelement_name") or "",
    )


def finding_location(finding: dict) -> dict:
    """Extract the original-document position data carried by a finding."""

    return {
        "registration": finding.get("node_registration"),
        "element_name": finding.get("element_name"),
        "element_local_name": finding.get("element_local_name"),
        "sourceline": finding.get("element_sourceline"),
        "element_path": finding.get("element_path"),
        "xpath_positional": finding.get("xpath_positional"),
        "source": finding.get("source"),
    }


def annotate_locations(findings: list, index: dict, source_label: str) -> list:
    """Attach positional XPath and source label to result dicts (copies)."""

    xpath_by_registration = {
        registration: record["xpath_positional"]
        for registration, record in index["nodes"].items()
    }
    xpath_by_tag_line = {
        (record["tag"], record["sourceline"]): record["xpath_positional"]
        for record in index["elements"]
    }

    annotated = []
    for finding in findings:
        enriched = dict(finding)
        enriched["source"] = source_label
        xpath = None
        registration = finding.get("node_registration")
        if registration is not None and registration in xpath_by_registration:
            xpath = xpath_by_registration[registration]
        else:
            tag = finding.get("element_name")
            line = finding.get("element_sourceline")
            if isinstance(line, int) and (tag, line) in xpath_by_tag_line:
                xpath = xpath_by_tag_line[(tag, line)]
        if xpath is not None:
            enriched["xpath_positional"] = xpath
        annotated.append(enriched)
    return annotated


def _keyed_findings(findings: list) -> dict:
    keyed = {}
    for finding in findings:
        key = finding_key(finding)
        keyed.setdefault(key, finding)
    return keyed


def _build_entry(kind: str, key: tuple, finding: dict, previous_finding: dict = None) -> dict:
    entry = {
        "identity_key": list(key),
        "rule_id": key[0] or None,
        "message_id": key[1],
        "element_name": key[2],
        "registration": key[3] or None,
        "constraint_name": key[4] or None,
    }
    if kind == "persisted":
        old_location = finding_location(previous_finding)
        new_location = finding_location(finding)
        entry["old"] = {"finding": previous_finding, "location": old_location}
        entry["new"] = {"finding": finding, "location": new_location}
        entry["position_changed"] = (
            old_location["sourceline"] != new_location["sourceline"]
            or old_location["xpath_positional"] != new_location["xpath_positional"]
            or old_location["element_path"] != new_location["element_path"]
        )
        entry["message_text_changed"] = previous_finding.get("message_text") != finding.get("message_text")
    else:
        entry["finding"] = finding
        entry["location"] = finding_location(finding)
    return entry


def diff_findings(old_findings: list, new_findings: list) -> dict:
    """Classify enriched findings into added, revoked and persisted identities."""

    old_keyed = _keyed_findings(old_findings)
    new_keyed = _keyed_findings(new_findings)

    added = [
        _build_entry("added", finding_key(finding), finding)
        for finding in new_findings
        if finding_key(finding) not in old_keyed
    ]
    revoked = [
        _build_entry("revoked", finding_key(finding), finding)
        for finding in old_findings
        if finding_key(finding) not in new_keyed
    ]
    persisted = [
        _build_entry("persisted", finding_key(finding), finding, old_keyed[finding_key(finding)])
        for finding in new_findings
        if finding_key(finding) in old_keyed
    ]

    return {"added": added, "revoked": revoked, "persisted": persisted}


# ---------------------------------------------------------------------------
# Source handling and scoped incremental reassessment
# ---------------------------------------------------------------------------

def prepare_source(source, label: str = None) -> dict:
    """Normalize a path / ElementTree / Element input into a parseable source."""

    if isinstance(source, (str, os.PathLike)):
        path = os.fspath(source)
        tree = etree.parse(path)
        return {"kind": "file", "path": path, "tree": tree, "label": label or path}
    if isinstance(source, etree.ElementTree):
        return {"kind": "tree", "path": None, "tree": source, "label": label or "<ElementTree>"}
    if isinstance(source, etree._Element):
        return {"kind": "element", "path": None, "tree": etree.ElementTree(source),
                "label": label or "<Element>"}
    raise TypeError("source must be a file path, an etree.ElementTree or an etree.Element")


def _run_full_validation(source: dict, validation_rules: dict, message_lang: str,
                         registration_attribute: str, xmlns_def: dict) -> list:
    if source["kind"] == "file":
        return validate(input_file=source["path"], xmlns_def=xmlns_def,
                        validation_rules=validation_rules, message_lang=message_lang,
                        log_to_console=False, registration_attribute=registration_attribute)
    return validate(input_elementtree=source["tree"], xmlns_def=xmlns_def,
                   validation_rules=validation_rules, message_lang=message_lang,
                   log_to_console=False, registration_attribute=registration_attribute)


def _affected_scope(new_index: dict, affected_domain_keys: list):
    """Return the ordered elements to reassess for the affected parent domains.

    A domain is the immediate-child scope of one parent element: the parent
    itself (its own attribute/content/subelement rules) plus every direct child
    (each child's rules, including sibling-count structural rules that emit on
    every over-limit child).
    """

    scope_element_ids = set()
    scope_elements = []
    domain_infos = []
    covered_registrations = set()

    for domain_key in affected_domain_keys:
        domain = new_index["domains"].get(domain_key)
        if domain is None:
            continue
        parent = domain["parent_element"]
        members = []
        if parent is not None:
            members.append(parent)
            parent_registration = parent.get(new_index["registration_attribute"])
            if parent_registration:
                covered_registrations.add(parent_registration)
        for child in domain["children"]:
            members.append(child)
            child_registration = child.get(new_index["registration_attribute"])
            if child_registration:
                covered_registrations.add(child_registration)

        for member in members:
            if id(member) not in scope_element_ids:
                scope_element_ids.add(id(member))
                scope_elements.append(member)

        domain_infos.append({
            "domain_key": domain_key,
            "parent_registration": domain["parent_registration"],
            "parent_element_name": domain["parent_tag"],
            "child_registrations": list(domain["child_registrations"]),
            "child_element_count": len(domain["children"]),
        })

    document_ordered = [
        record["element"] for record in new_index["elements"]
        if id(record["element"]) in scope_element_ids
    ]
    root_included = new_index["root"] in scope_elements or id(new_index["root"]) in scope_element_ids
    if root_included and document_ordered and document_ordered[0] is not new_index["root"]:
        document_ordered = [new_index["root"]] + [
            element for element in document_ordered if element is not new_index["root"]
        ]
    return document_ordered, domain_infos, covered_registrations


def _run_scoped_validation(new_index: dict, scope_elements: list, validation_rules: dict,
                           message_lang: str, registration_attribute: str, xmlns_def: dict) -> list:
    messages = []
    results = []
    if new_index["root"] in scope_elements:
        assess_root_element(new_index["root"], validation_rules, messages, results, message_lang)
    for element in scope_elements:
        if element is new_index["root"]:
            continue
        element_sourceline = element.sourceline
        normalize_space.parse_xml_content(element)
        assess_element_structure(
            element, element_sourceline, xmlns_def or {}, validation_rules,
            messages, results, message_lang, False, False,
            registration_attribute=registration_attribute,
        )
    return results


def _rules_catalog(validation_rules: dict) -> dict:
    catalog = {}
    for element_name, rulesets in validation_rules.items():
        if not isinstance(rulesets, list):
            continue
        for ruleset in rulesets:
            rule_id = ruleset.get("rule_id")
            if rule_id:
                catalog[rule_id] = ruleset
    return catalog


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def validate_diff(old, new, validation_rules: dict, *, old_lang: str = "de", new_lang: str = "de",
                  registration_attribute: str = DEFAULT_REGISTRATION_ATTRIBUTE,
                  xmlns_def: dict = None, mode: str = MODE_FULL,
                  baseline_findings: list = None,
                  old_label: str = None, new_label: str = None) -> dict:
    """Compare two catalog XML versions and return the offline differential report.

    Parameters
    ----------
    old, new:
        File path (str/Path), ``etree.ElementTree`` or ``etree.Element`` of the
        previous and current batch state.
    validation_rules:
        The same rules dictionary accepted by :func:`validify.validate`; rulesets
        may carry a stable ``rule_id``.
    old_lang, new_lang:
        Message language (``de``/``en``) used for each side. Identity matching is
        language independent, so a language switch never creates false diffs.
    registration_attribute:
        Attribute holding the original document registration number of a node.
    mode:
        ``"full"`` validates both versions with the regular full entry (the small
        sample's oracle path). ``"incremental"`` re-assesses only the affected
        parent domains in the new version and merges with the baseline list.
    baseline_findings:
        Optional already-validated old-side findings (e.g. a stored warehouse
        baseline). When omitted the old version is fully validated here.

    Returns
    -------
    dict with ``current_findings`` (current validation list), ``previous_findings``,
    ``added`` / ``revoked`` / ``persisted`` differential entries (each persisted
    entry carries both versions' positions and texts), structural ``changes`` and,
    for incremental mode, the ``scope`` of re-evaluation.
    """

    if mode not in (MODE_FULL, MODE_INCREMENTAL):
        raise ValueError("mode must be 'full' or 'incremental', got {0!r}".format(mode))
    if xmlns_def is None:
        xmlns_def = {}

    old_source = prepare_source(old, label=old_label)
    new_source = prepare_source(new, label=new_label)

    old_index = build_node_index(old_source["tree"], registration_attribute)
    new_index = build_node_index(new_source["tree"], registration_attribute)
    changes, affected_domain_keys = detect_changes(old_index, new_index)

    if baseline_findings is not None:
        old_findings = [dict(finding) for finding in baseline_findings]
    else:
        old_findings = _run_full_validation(
            old_source, validation_rules, old_lang, registration_attribute, xmlns_def)
    old_findings = annotate_locations(old_findings, old_index, old_source["label"])

    scope_info = None
    if mode == MODE_FULL:
        new_findings = _run_full_validation(
            new_source, validation_rules, new_lang, registration_attribute, xmlns_def)
    else:
        scope_elements, domain_infos, covered_registrations = _affected_scope(
            new_index, affected_domain_keys)
        scoped_findings = _run_scoped_validation(
            new_index, scope_elements, validation_rules, new_lang,
            registration_attribute, xmlns_def)
        scoped_findings = annotate_locations(scoped_findings, new_index, new_source["label"])
        retained_findings = [
            finding for finding in old_findings
            if not finding.get("node_registration")
            or finding["node_registration"] not in covered_registrations
        ]
        new_findings = retained_findings + scoped_findings
        scope_info = {
            "mode": MODE_INCREMENTAL,
            "affected_domain_keys": affected_domain_keys,
            "domains": domain_infos,
            "reassessed_element_count": len(scope_elements),
            "total_element_count": len(new_index["elements"]),
            "reassessed_registrations": sorted(
                registration for registration in covered_registrations if registration),
            "scoped_finding_count": len(scoped_findings),
            "retained_baseline_finding_count": len(retained_findings),
        }

    new_findings = annotate_locations(new_findings, new_index, new_source["label"])
    diff = diff_findings(old_findings, new_findings)

    report = {
        "entry": "validify.differential.validate_diff",
        "mode": mode,
        "old_source": old_source["label"],
        "new_source": new_source["label"],
        "message_lang": {"old": old_lang, "new": new_lang},
        "registration_attribute": registration_attribute,
        "summary": {
            "previous_count": len(old_findings),
            "current_count": len(new_findings),
            "added_count": len(diff["added"]),
            "revoked_count": len(diff["revoked"]),
            "persisted_count": len(diff["persisted"]),
            "added_keys": [entry["identity_key"] for entry in diff["added"]],
            "revoked_keys": [entry["identity_key"] for entry in diff["revoked"]],
        },
        "current_findings": new_findings,
        "previous_findings": old_findings,
        "added": diff["added"],
        "revoked": diff["revoked"],
        "persisted": diff["persisted"],
        "changes": changes,
        "scope": scope_info,
        "rules": _rules_catalog(validation_rules),
    }
    return report


# ---------------------------------------------------------------------------
# Text rendering and command line entry
# ---------------------------------------------------------------------------

def _format_location(location: dict, indent: str = "      ") -> str:
    registration = location.get("registration") or "-"
    line = location.get("sourceline") if location.get("sourceline") not in (None, "") else "-"
    xpath = location.get("xpath_positional") or location.get("element_path") or "-"
    return "{indent}注册号={reg} 行号={line} 位置XPath={xpath}".format(
        indent=indent, reg=registration, line=line, xpath=xpath)


def render_diff_report(report: dict, title: str = None) -> str:
    """Render a Chinese duty-desk style text report from a differential report."""

    lines = []
    separator = "=" * 78
    lines.append(separator)
    lines.append("Validify 离线差量校验报告" + ("：{0}".format(title) if title else ""))
    lines.append("旧版：{0}（提示语言 {1}）".format(report["old_source"], report["message_lang"]["old"]))
    lines.append("新版：{0}（提示语言 {1}）".format(report["new_source"], report["message_lang"]["new"]))
    lines.append("身份键：规则 rule_id + message_id + 完整元素名(Clark) + 原件注册号 + 约束名")
    lines.append("校验模式：{0}".format(report["mode"]))
    summary = report["summary"]
    lines.append(
        "列表计数：旧版 {previous_count} 条 / 当前 {current_count} 条；"
        "真正新增 {added_count}；撤销 {revoked_count}；身份延续 {persisted_count}".format(**summary)
    )
    lines.append("-" * 78)

    lines.append("【当前校验列表】（新版全部提示）")
    if not report["current_findings"]:
        lines.append("  （无提示）")
    for finding in report["current_findings"]:
        lines.append("  [{0}] rule={1} reg={2}".format(
            finding.get("message_id"), finding.get("rule_id") or "-",
            finding.get("node_registration") or "-"))
        lines.append("    {0}".format(finding.get("message_text")))
        lines.append("    " + _format_location(finding_location(finding), indent=""))

    lines.append("-" * 78)
    lines.append("【真正新增】本批新出现的提示（{0} 条）".format(len(report["added"])))
    if not report["added"]:
        lines.append("  （无）")
    for entry in report["added"]:
        lines.append("  + [{message_id}] rule={rule_id} reg={registration} element={element_name}".format(**entry))
        lines.append("    {0}".format(entry["finding"].get("message_text")))
        lines.append("    " + _format_location(entry["location"], indent=""))

    lines.append("【撤销】本批消失的提示（{0} 条）".format(len(report["revoked"])))
    if not report["revoked"]:
        lines.append("  （无）")
    for entry in report["revoked"]:
        lines.append("  - [{message_id}] rule={rule_id} reg={registration} element={element_name}".format(**entry))
        lines.append("    {0}".format(entry["finding"].get("message_text")))
        lines.append("    " + _format_location(entry["location"], indent=""))

    lines.append("【身份延续】同一原节点同一规则，仅显示/位置变化（{0} 条）".format(len(report["persisted"])))
    if not report["persisted"]:
        lines.append("  （无）")
    for entry in report["persisted"]:
        lines.append("  = [{message_id}] rule={rule_id} reg={registration} element={element_name}".format(**entry))
        lines.append("    旧版位置：")
        lines.append("    " + _format_location(entry["old"]["location"], indent=""))
        lines.append("    旧版提示：{0}".format(entry["old"]["finding"].get("message_text")))
        lines.append("    新版位置：")
        lines.append("    " + _format_location(entry["new"]["location"], indent=""))
        lines.append("    新版提示：{0}".format(entry["new"]["finding"].get("message_text")))
        lines.append("    位置变化={0}；显示文本变化={1}".format(
            "是" if entry["position_changed"] else "否",
            "是" if entry["message_text_changed"] else "否"))

    if report.get("changes"):
        lines.append("-" * 78)
        lines.append("【结构/内容变更】")
        for change in report["changes"]:
            if change["change"] in ("added", "removed"):
                lines.append("  {0}: reg={1} 域={2}".format(
                    change["change"], change["registration"],
                    change["affected_domain_keys"][0] if change["affected_domain_keys"] else "-"))
            elif change["change"] == "domain_child_order_or_membership_changed":
                lines.append("  域序列变更: {0} {1} -> {2}".format(
                    change["domain_key"], change["old_sequence"], change["new_sequence"]))
            else:
                detail = "reg={0} aspects={1}".format(change["registration"], ",".join(change["aspects"]))
                if change.get("namespace_move"):
                    detail += " 完整名 {0} -> {1}".format(
                        change["old_element_name"], change["new_element_name"])
                lines.append("  节点变更: " + detail)

    if report.get("scope"):
        scope = report["scope"]
        lines.append("-" * 78)
        lines.append("【增量重评估范围】模式={0}；重评元素 {1}/{2}；受影响父域 {3}".format(
            scope["mode"], scope["reassessed_element_count"], scope["total_element_count"],
            ", ".join(scope["affected_domain_keys"]) or "-"))
        for domain in scope["domains"]:
            lines.append("  域 {domain_key}: 父={parent_registration}({parent_element_name}); 孩子注册号={child_registrations}".format(**domain))

    lines.append(separator)
    return "\n".join(lines)


def load_rules_from_path(rules_path: str) -> dict:
    """Load a rules dictionary from a Python file.

    The module may expose ``build_catalog_rules``/``build_rules``/
    ``build_validation_rules`` callables or a ``validation_rules``/``RULES``
    dictionary.
    """

    rules_path = str(rules_path)
    module_name = "validify_diff_rules_{0}".format(abs(hash(rules_path)))
    spec = importlib.util.spec_from_file_location(module_name, rules_path)
    if spec is None or spec.loader is None:
        raise ImportError("cannot load rules module from {0}".format(rules_path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    for factory_name in ("build_catalog_rules", "build_rules", "build_validation_rules"):
        factory = getattr(module, factory_name, None)
        if callable(factory):
            return factory()
    for attribute_name in ("validation_rules", "RULES", "rules"):
        rules = getattr(module, attribute_name, None)
        if isinstance(rules, dict):
            return rules
    raise AttributeError("no rules dictionary or build_* factory found in {0}".format(rules_path))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Offline differential Validify entry: compare two catalog XML versions.")
    parser.add_argument("--old", required=True, help="path to the previous XML version")
    parser.add_argument("--new", required=True, help="path to the current XML version")
    parser.add_argument("--rules", default=None,
                        help="Python file exposing build_catalog_rules/build_rules or a rules dict; "
                             "defaults to the tiny catalog sample rules")
    parser.add_argument("--old-lang", default="de", choices=["de", "en"])
    parser.add_argument("--new-lang", default="de", choices=["de", "en"])
    parser.add_argument("--id-attr", default=DEFAULT_REGISTRATION_ATTRIBUTE,
                        help="attribute holding the stable original registration number")
    parser.add_argument("--incremental", action="store_true",
                        help="reassess only affected parent domains instead of full validation")
    parser.add_argument("--json", action="store_true", help="print the full JSON report")
    parser.add_argument("--title", default=None, help="optional report title")
    args = parser.parse_args(argv)

    if args.rules:
        validation_rules = load_rules_from_path(args.rules)
    else:
        from validify.diff_catalog.catalog_rules import build_catalog_rules
        validation_rules = build_catalog_rules()

    report = validate_diff(
        args.old, args.new, validation_rules,
        old_lang=args.old_lang, new_lang=args.new_lang,
        registration_attribute=args.id_attr,
        mode=MODE_INCREMENTAL if args.incremental else MODE_FULL,
    )

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_diff_report(report, title=args.title))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


# Alternative entry names for callers that prefer a "diff" naming convention.
diff_validate = validate_diff
differential_validate = validate_diff
