"""Load Define-XML contracts into :class:`DefineContract` metadata.

The extractor uses ``xml.etree`` with namespace-local tag/attribute names
so it works for both Define-XML 2.0 (``.../def/v2.0``) and 2.1
(``.../def/v2.1``). A lightweight line scan adds concrete source line
numbers for OID-bearing clauses. The :class:`ContractIndex` resolves items
strictly by the actual ItemRef identity ``(contract, ItemGroup OID,
ItemOID)`` — display names are never used for value resolution, which is
what prevents a same-named control item from borrowing another table's
value.
"""

from __future__ import annotations

import os
import re
import xml.etree.ElementTree as ET
from dataclasses import replace
from typing import Any, Optional

from .model import ClauseRef, ContractItem, DefineContract, MethodDefInfo, RangeConstraint

_VERSION_RE = re.compile(rb'def/v(2\.[01])')
_DEFINE_VERSION_ATTR_RE = re.compile(rb'def:DefineVersion="(2\.[01])')
_OID_LINE_RE_TEMPLATE = (
    r"<(?:[A-Za-z_][\w.-]*:)?{tag}\b[^>]*?\bOID=\"([^\"]+)\""
)
_ITEMREF_LINE_RE = re.compile(
    r"<(?:[A-Za-z_][\w.-]*:)?ItemRef\b[^>]*?\bItemOID=\"([^\"]+)\""
)
_RANGECHECK_LINE_RE = re.compile(
    r"<(?:[A-Za-z_][\w.-]*:)?RangeCheck\b[^>]*?"
    r"(?:[A-Za-z_][\w.-]*:)?ItemOID=\"([^\"]+)\""
)
_LEAF_LINE_RE = re.compile(
    r"<(?:[A-Za-z_][\w.-]*:)?leaf\b[^>]*?\bID=\"([^\"]+)\""
)


def local_name(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def attr_local(element: ET.Element, name: str) -> str:
    for key, value in element.attrib.items():
        if local_name(key) == name:
            return value or ""
    return ""


def children_named(element: Optional[ET.Element], name: str) -> list[ET.Element]:
    if element is None:
        return []
    return [child for child in list(element) if local_name(child.tag) == name]


def child_named(element: Optional[ET.Element], name: str) -> Optional[ET.Element]:
    for child in children_named(element, name):
        return child
    return None


def descendants_named(element: ET.Element, name: str) -> list[ET.Element]:
    return [node for node in element.iter() if local_name(node.tag) == name]


def element_text(element: Optional[ET.Element]) -> str:
    if element is None:
        return ""
    parts: list[str] = []
    if element.text and element.text.strip():
        parts.append(element.text.strip())
    for node in element.iter():
        if node is element:
            continue
        if node.text and node.text.strip():
            parts.append(node.text.strip())
    return " ".join(parts)


def detect_define_version(path: str) -> str:
    """Return ``"2.0"`` or ``"2.1"`` from the contract bytes."""
    try:
        with open(path, "rb") as handle:
            head = handle.read(65536)
    except OSError:
        return ""
    match = _DEFINE_VERSION_ATTR_RE.search(head)
    if match:
        return match.group(1).decode("ascii")
    match = _VERSION_RE.search(head)
    if match:
        return match.group(1).decode("ascii")
    return ""


def scan_oid_lines(path: str) -> dict[tuple[str, str], int]:
    """Map ``(local_tag, OID/ItemOID/ID)`` to 1-based source line numbers."""
    lines: dict[tuple[str, str], int] = {}
    patterns = {
        "ItemDef": re.compile(_OID_LINE_RE_TEMPLATE.format(tag="ItemDef")),
        "ItemGroupDef": re.compile(_OID_LINE_RE_TEMPLATE.format(tag="ItemGroupDef")),
        "MethodDef": re.compile(_OID_LINE_RE_TEMPLATE.format(tag="MethodDef")),
        "WhereClauseDef": re.compile(_OID_LINE_RE_TEMPLATE.format(tag="WhereClauseDef")),
        "CommentDef": re.compile(_OID_LINE_RE_TEMPLATE.format(tag="CommentDef")),
    }
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line_number, line in enumerate(handle, start=1):
                for tag, pattern in patterns.items():
                    match = pattern.search(line)
                    if match and (tag, match.group(1)) not in lines:
                        lines[(tag, match.group(1))] = line_number
                for regex, key_tag in (
                    (_ITEMREF_LINE_RE, "ItemRef"),
                    (_RANGECHECK_LINE_RE, "RangeCheck"),
                    (_LEAF_LINE_RE, "leaf"),
                ):
                    match = regex.search(line)
                    if match and (key_tag, match.group(1)) not in lines:
                        lines[(key_tag, match.group(1))] = line_number
    except OSError:
        return {}
    return lines


def _clause_for_item(
    *,
    document: str,
    version: str,
    group_oid: str,
    group_name: str,
    item_oid: str,
    item_name: str,
    item_def_line: Optional[int],
    item_ref_line: Optional[int],
) -> ClauseRef:
    path = (
        f"ODM/Study/MetaDataVersion/ItemGroupDef[@OID='{group_oid}']"
        f"/ItemRef[@ItemOID='{item_oid}']"
    )
    return ClauseRef(
        document=document,
        define_version=version,
        item_group_oid=group_oid,
        item_oid=item_oid,
        tag="ItemRef/ItemDef",
        element_path=path + f" -> ItemDef[@OID='{item_oid}']",
        source_line=item_ref_line or item_def_line,
        detail=f"table={group_name or group_oid}; variable={item_name or item_oid}",
    )


def load_define_contract(
    path: str,
    contract_id: Optional[str] = None,
    document_label: Optional[str] = None,
) -> DefineContract:
    """Parse one Define-XML 2.0/2.1 file into a :class:`DefineContract`."""
    contract_id = contract_id or os.path.splitext(os.path.basename(path))[0]
    document = document_label or os.path.basename(path)
    version = detect_define_version(path)
    line_map = scan_oid_lines(path)

    tree = ET.parse(path)
    root = tree.getroot()
    namespace_uri = root.tag.split("}", 1)[0].lstrip("{") if root.tag.startswith("{") else ""

    mdv = None
    for node in root.iter():
        if local_name(node.tag) == "MetaDataVersion":
            mdv = node
            break
    if mdv is None:
        raise ValueError(f"no MetaDataVersion found in Define-XML contract: {path}")

    mdv_oid = attr_local(mdv, "OID")
    define_version_attr = attr_local(mdv, "DefineVersion")
    if not version and define_version_attr:
        version = "2.1" if define_version_attr.startswith("2.1") else "2.0"
    if not version and "/def/v2.1" in namespace_uri:
        version = "2.1"
    elif not version and "/def/v2.0" in namespace_uri:
        version = "2.0"

    file_oid = attr_local(root, "FileOID")

    leaves: dict[str, dict[str, str]] = {}
    for leaf in descendants_named(root, "leaf"):
        leaf_id = attr_local(leaf, "ID")
        if not leaf_id:
            continue
        title_node = child_named(leaf, "title")
        leaves[leaf_id] = {
            "href": attr_local(leaf, "href"),
            "title": element_text(title_node),
            "line": str(line_map.get(("leaf", leaf_id), "")),
        }

    methods: dict[str, MethodDefInfo] = {}
    for method in descendants_named(mdv, "MethodDef"):
        method_oid = attr_local(method, "OID")
        if not method_oid:
            continue
        expressions: list[dict[str, str]] = []
        for expr in children_named(method, "FormalExpression"):
            expressions.append({
                "context": attr_local(expr, "Context"),
                "expression": element_text(expr),
            })
        clauses: list[ClauseRef] = []
        for doc_ref in descendants_named(method, "DocumentRef"):
            leaf_id = attr_local(doc_ref, "leafID")
            pages: list[str] = []
            for page_ref in children_named(doc_ref, "PDFPageRef"):
                page_type = attr_local(page_ref, "Type")
                page_refs = attr_local(page_ref, "PageRefs")
                first = attr_local(page_ref, "FirstPage")
                last = attr_local(page_ref, "LastPage")
                pages.append(page_refs or f"{first}-{last}" if first or last else page_type)
            leaf = leaves.get(leaf_id, {})
            clauses.append(ClauseRef(
                document=document,
                define_version=version,
                method_oid=method_oid,
                tag="MethodDef/DocumentRef",
                element_path=f"MethodDef[@OID='{method_oid}']/def:DocumentRef[@leafID='{leaf_id}']",
                source_line=line_map.get(("MethodDef", method_oid)),
                leaf_href=leaf.get("href", ""),
                pages=";".join(p for p in pages if p),
                detail=f"leaf={leaf_id} {leaf.get('title', '')}".strip(),
            ))
        description = element_text(child_named(method, "Description"))
        if description and not expressions:
            expressions.append({"context": "Description", "expression": description})
        methods[method_oid] = MethodDefInfo(
            oid=method_oid,
            name=attr_local(method, "Name"),
            source_line=line_map.get(("MethodDef", method_oid)),
            expressions=expressions,
            clauses=clauses,
        )

    ranges: list[RangeConstraint] = []
    for wc in descendants_named(mdv, "WhereClauseDef"):
        wc_oid = attr_local(wc, "OID")
        for check in children_named(wc, "RangeCheck"):
            item_oid = attr_local(check, "ItemOID")
            values = [element_text(check_value) for check_value in children_named(check, "CheckValue")]
            ranges.append(RangeConstraint(
                comparator=attr_local(check, "Comparator") or "",
                item_oid=item_oid,
                values=[value for value in values if value != ""],
                where_clause_oid=wc_oid,
                source_line=line_map.get(("RangeCheck", item_oid)) if item_oid else None,
                document=document,
            ))

    item_defs: dict[str, ET.Element] = {}
    for item_def in descendants_named(mdv, "ItemDef"):
        item_oid = attr_local(item_def, "OID")
        if item_oid:
            item_defs[item_oid] = item_def

    items: list[ContractItem] = []
    name_occurrences: dict[str, list[dict[str, Any]]] = {}

    for group in children_named(mdv, "ItemGroupDef"):
        group_oid = attr_local(group, "OID")
        group_name = attr_local(group, "Name")
        structure = attr_local(group, "Structure")
        group_class = attr_local(group, "Class")
        if not group_class:
            class_node = child_named(group, "Class")
            group_class = attr_local(class_node, "Name") if class_node is not None else ""
        archive_location = attr_local(group, "ArchiveLocationID")
        group_line = line_map.get(("ItemGroupDef", group_oid))

        for item_ref in children_named(group, "ItemRef"):
            item_oid = attr_local(item_ref, "ItemOID")
            if not item_oid:
                continue
            item_def = item_defs.get(item_oid)
            item_name = attr_local(item_def, "Name") if item_def is not None else ""
            data_type = attr_local(item_def, "DataType") if item_def is not None else ""
            length_raw = attr_local(item_def, "Length") if item_def is not None else ""
            sd_raw = attr_local(item_def, "SignificantDigits") if item_def is not None else ""
            sas_field = attr_local(item_def, "SASFieldName") if item_def is not None else ""
            item_def_line = line_map.get(("ItemDef", item_oid))
            item_ref_line = line_map.get(("ItemRef", item_oid))

            origins: list[str] = []
            origin_clauses: list[ClauseRef] = []
            if item_def is not None:
                for origin in children_named(item_def, "Origin"):
                    origin_type = attr_local(origin, "Type")
                    origin_source = attr_local(origin, "Source")
                    origins.append("/".join(part for part in (origin_type, origin_source) if part))
                    for doc_ref in descendants_named(origin, "DocumentRef"):
                        leaf_id = attr_local(doc_ref, "leafID")
                        pages = []
                        for page_ref in children_named(doc_ref, "PDFPageRef"):
                            page_refs = attr_local(page_ref, "PageRefs")
                            pages.append(page_refs or attr_local(page_ref, "Type"))
                        leaf = leaves.get(leaf_id, {})
                        origin_clauses.append(ClauseRef(
                            document=document,
                            define_version=version,
                            item_group_oid=group_oid,
                            item_oid=item_oid,
                            tag="ItemDef/Origin/DocumentRef",
                            element_path=f"ItemDef[@OID='{item_oid}']/def:Origin/def:DocumentRef[@leafID='{leaf_id}']",
                            source_line=item_def_line,
                            leaf_href=leaf.get("href", ""),
                            pages=";".join(p for p in pages if p),
                            detail=f"Origin {origin_type}/{origin_source} leaf={leaf_id}",
                        ))

            ref_method = attr_local(item_ref, "MethodOID")
            method_info = methods.get(ref_method) if ref_method else None
            method_clauses: list[ClauseRef] = []
            if method_info is not None:
                for clause in method_info.clauses:
                    method_clauses.append(replace(clause, item_group_oid=group_oid, item_oid=item_oid))
                if not method_clauses and method_info.expressions:
                    expression = method_info.expressions[0]
                    method_clauses.append(ClauseRef(
                        document=document,
                        define_version=version,
                        item_group_oid=group_oid,
                        item_oid=item_oid,
                        method_oid=method_info.oid,
                        tag="MethodDef/FormalExpression",
                        element_path=f"MethodDef[@OID='{method_info.oid}']/FormalExpression",
                        source_line=method_info.source_line,
                        expression_context=expression.get("context", ""),
                        expression=expression.get("expression", ""),
                    ))

            item_ranges = [
                RangeConstraint(**{**rng.to_dict(), "document": document})
                for rng in ranges if rng.item_oid == item_oid
            ]
            range_clauses = [
                ClauseRef(
                    document=document,
                    define_version=version,
                    item_group_oid=group_oid,
                    item_oid=item_oid,
                    tag="RangeCheck",
                    element_path=(
                        f"MetaDataVersion/WhereClauseDef[@OID='{rng.where_clause_oid}']"
                        f"/RangeCheck[@def:ItemOID='{item_oid}']"
                    ),
                    source_line=rng.source_line,
                    detail=f"{rng.comparator} {','.join(rng.values)}",
                )
                for rng in item_ranges
            ]

            primary_clause = _clause_for_item(
                document=document,
                version=version,
                group_oid=group_oid,
                group_name=group_name,
                item_oid=item_oid,
                item_name=item_name,
                item_def_line=item_def_line,
                item_ref_line=item_ref_line,
            )
            clauses = [primary_clause, *range_clauses, *origin_clauses, *method_clauses]

            item = ContractItem(
                contract_id=contract_id,
                define_version=version,
                document=document,
                group_oid=group_oid,
                group_name=group_name,
                item_ref_line=item_ref_line,
                item_oid=item_oid,
                name=item_name or item_oid,
                data_type=data_type or "text",
                length=int(length_raw) if length_raw.isdigit() else None,
                significant_digits=int(sd_raw) if sd_raw.isdigit() else None,
                sas_field_name=sas_field,
                order_number=int(attr_local(item_ref, "OrderNumber"))
                if attr_local(item_ref, "OrderNumber").isdigit() else None,
                mandatory=attr_local(item_ref, "Mandatory"),
                method_oid=ref_method,
                item_def_line=item_def_line,
                origin_types=origins,
                clauses=clauses,
                ranges=item_ranges,
            )
            items.append(item)

            if item_name:
                name_occurrences.setdefault(item_name.strip().lower(), []).append({
                    "name": item_name,
                    "contract_id": contract_id,
                    "document": document,
                    "group_oid": group_oid,
                    "group_name": group_name,
                    "item_oid": item_oid,
                    "source_line": item_ref_line or item_def_line,
                    "structure": structure,
                    "class": group_class,
                    "archive_location_id": archive_location,
                })

    collisions = [
        {"name": occurrences[0]["name"], "occurrences": occurrences}
        for occurrences in name_occurrences.values()
        if len({(occ["group_oid"], occ["item_oid"], occ["contract_id"]) for occ in occurrences}) > 1
    ]

    return DefineContract(
        contract_id=contract_id,
        path=path,
        define_version=version,
        namespace_uri=namespace_uri,
        file_oid=file_oid,
        mdv_oid=mdv_oid,
        items=items,
        methods=methods,
        leaves=leaves,
        ranges=ranges,
        name_collisions=collisions,
    )


def load_contracts_from_directory(directory: str) -> list[DefineContract]:
    """Load every ``*.xml`` contract directly in ``directory``."""
    contracts: list[DefineContract] = []
    if not os.path.isdir(directory):
        return contracts
    for filename in sorted(os.listdir(directory)):
        if filename.lower().endswith(".xml"):
            contracts.append(load_define_contract(os.path.join(directory, filename)))
    return contracts


class ContractIndex:
    """OID-based lookup over loaded contracts; names are never keys."""

    def __init__(self, contracts: list[DefineContract]):
        self.contracts = {contract.contract_id: contract for contract in contracts}
        self._item_index: dict[tuple[str, str, str], ContractItem] = {}
        self._item_oid_index: dict[tuple[str, str], list[ContractItem]] = {}
        for contract in contracts:
            for item in contract.items:
                self._item_index[(contract.contract_id, item.group_oid, item.item_oid)] = item
                self._item_oid_index.setdefault((contract.contract_id, item.item_oid), []).append(item)

    def contract(self, contract_id: str) -> Optional[DefineContract]:
        return self.contracts.get(contract_id)

    def resolve(
        self,
        contract_id: str,
        table_oid: str,
        item_ref: str,
    ) -> tuple[Optional[ContractItem], str]:
        """Resolve an actual ItemRef.

        Returns ``(item, reason)``; ``reason`` is empty on success. A name
        match is deliberately unavailable: a same-named item in another
        table must never be substituted.
        """
        contract = self.contracts.get(contract_id)
        if contract is None:
            return None, "unknown_contract"
        if not item_ref:
            return None, "missing_item_ref"
        if table_oid:
            exact = self._item_index.get((contract_id, table_oid, item_ref))
            if exact is not None:
                return exact, ""
            same_oid_other_table = self._item_oid_index.get((contract_id, item_ref), [])
            if same_oid_other_table:
                other = same_oid_other_table[0]
                return None, (
                    f"item_ref {item_ref} belongs to table {other.group_oid}, "
                    f"not {table_oid}; refusing cross-table value borrow"
                )
            return None, f"item_ref {item_ref} not found in table {table_oid}"
        candidates = self._item_oid_index.get((contract_id, item_ref), [])
        if len(candidates) == 1:
            return candidates[0], ""
        if len(candidates) > 1:
            return None, f"item_ref {item_ref} is ambiguous across tables: " + ",".join(
                candidate.group_oid for candidate in candidates
            )
        return None, f"item_ref {item_ref} not found in contract {contract_id}"

    def all_name_collisions(self) -> list[dict[str, Any]]:
        collisions: list[dict[str, Any]] = []
        for contract in self.contracts.values():
            collisions.extend(contract.name_collisions)
        return collisions
