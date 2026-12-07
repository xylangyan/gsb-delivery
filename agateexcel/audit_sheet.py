"""
Audit (审单) workbook builder for formula credential review.

Given the original source workbook and a *work order* naming source cells and
the product (成品) cell each one is placed into, this module writes a new,
reopenable XLSX audit sheet:

* basic text/number/boolean cells are copied with their written value;
* same-sheet ordinary A1 single-cell references in simple ``+``/``-`` formulae
  are followed to the referenced source cell's product position, preserving
  the ``$`` flag on each axis of the original reference;
* formula caches move with their own physical cell, including a missing cache
  and a numeric cache of ``0`` (boolean ``false`` likewise);
* cells coming from one original shared-formula group and landing in
  consecutive cells of one product column are rebuilt as one vertical shared
  segment when the segment definition reproduces every required new formula
  by displacement; otherwise the run is split and single cells are written
  as ordinary formulae (never flattened merely to avoid sharing);
* a 回条 (traceability receipt) sheet records, for every product cell, the
  source page/cell, the original shared index and definition, the actual
  referenced old cells and their destinations, the emitted new formula and the
  new shared definition.

The source workbook is only read, never modified.
"""

from __future__ import annotations

import os
import re
import zipfile
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple
from xml.sax.saxutils import escape

import agate
from openpyxl.formula.tokenizer import Token, Tokenizer
from openpyxl.utils import column_index_from_string, coordinate_to_tuple, get_column_letter

from agateexcel.formula_credentials import (
    CellCredential,
    SheetEvidence,
    format_address,
    scan_sheet_evidence,
    translate_formula,
)

CONTENT_TYPES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/xl/workbook.xml"
    ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
{sheet_overrides}
<Override PartName="/xl/styles.xml"
    ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
</Types>"""

ROOT_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1"
    Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
    Target="xl/workbook.xml"/>
</Relationships>"""

STYLES_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
<fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>
<fills count="1"><fill><patternFill patternType="none"/></fill></fills>
<borders count="1"><border/></borders>
<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
<cellXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/></cellXfs>
<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
</styleSheet>"""

MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"

_CELL_REF_RE = re.compile(r"^(\$?[A-Za-z]{1,3})(\$?[1-9][0-9]{0,6})$")


# ---------------------------------------------------------------------------
# Work order
# ---------------------------------------------------------------------------


@dataclass
class Placement:
    """One work-order line: ``source`` cell moves to ``destination`` cell."""

    source: str
    destination: str
    source_sheet: Optional[Any] = None

    @property
    def source_canonical(self) -> str:
        return canonical_address(self.source)

    @property
    def destination_canonical(self) -> str:
        return canonical_address(self.destination)


class WorkOrder:
    """
    The placement list for an audit order.

    Accepted forms for :meth:`coerce` (and the constructor) are:

    * a :class:`WorkOrder`;
    * a mapping ``{source_address: destination_address}``;
    * a sequence of ``(source, destination)`` pairs or
      ``(source, destination, source_sheet)`` triples;
    * a sequence of :class:`Placement` or mapping dicts with keys
      ``source``/``destination`` (and optional ``source_sheet``).
    """

    def __init__(self, entries: Optional[Sequence[Any]] = None):
        self.entries: List[Placement] = [
            _coerce_placement(entry) for entry in (entries or [])
        ]

    def add(self, source: str, destination: str, source_sheet: Optional[Any] = None) -> "WorkOrder":
        self.entries.append(Placement(source, destination, source_sheet))
        return self

    @classmethod
    def coerce(cls, order: Any) -> "WorkOrder":
        if isinstance(order, WorkOrder):
            return order
        if isinstance(order, Placement):
            return cls([order])
        if isinstance(order, dict):
            entries = []
            for key, value in order.items():
                if isinstance(value, dict):
                    entries.append(Placement(
                        value.get("source", key),
                        value["destination"],
                        value.get("source_sheet"),
                    ))
                else:
                    entries.append(Placement(key, value))
            return cls(entries)
        return cls(order)

    def placement_map(self, source_sheet: Any = None) -> Dict[str, str]:
        """Canonical source address -> canonical destination for one page."""
        mapping: Dict[str, str] = {}
        for entry in self.entries:
            if entry.source_sheet is not None and source_sheet is not None:
                if entry.source_sheet != source_sheet:
                    continue
            mapping[entry.source_canonical] = entry.destination_canonical
        return mapping


def _coerce_placement(item: Any) -> Placement:
    if isinstance(item, Placement):
        return item
    if isinstance(item, dict):
        return Placement(item["source"], item["destination"], item.get("source_sheet"))
    if isinstance(item, (tuple, list)):
        if len(item) == 2:
            return Placement(item[0], item[1])
        if len(item) >= 3:
            return Placement(item[0], item[1], item[2])
    raise ValueError(f"Invalid work-order entry: {item!r}")


def canonical_address(address: str) -> str:
    """Return ``A1`` spelling without ``$`` for a valid A1 reference."""
    row, column = coordinate_to_tuple(address)
    return get_column_letter(column) + str(row)


def address_parts(address: str) -> Tuple[str, int, bool, bool]:
    """Return ``(column_letters, row, column_absolute, row_absolute)``."""
    match = _CELL_REF_RE.match(address)
    if not match:
        row, column = coordinate_to_tuple(address)
        return get_column_letter(column), row, False, False
    column_part, row_part = match.group(1), match.group(2)
    column_absolute = column_part.startswith("$")
    row_absolute = row_part.startswith("$")
    column_letters = column_part.lstrip("$")
    row_number = int(row_part.lstrip("$"))
    return column_letters, row_number, column_absolute, row_absolute


def format_reference(column_letters: str, row_number: int,
                     column_absolute: bool, row_absolute: bool) -> str:
    return (
        ("$" if column_absolute else "")
        + column_letters
        + ("$" if row_absolute else "")
        + str(row_number)
    )


# ---------------------------------------------------------------------------
# Remapping
# ---------------------------------------------------------------------------


@dataclass
class ReferenceTrace:
    token: str
    source_address: str
    destination_address: Optional[str]
    column_absolute: bool
    row_absolute: bool
    mapped: bool = True
    neutralized: bool = False


@dataclass
class RemapResult:
    formula: str
    references: List[ReferenceTrace] = field(default_factory=list)
    unresolved: List[ReferenceTrace] = field(default_factory=list)


def remap_formula(formula: str, placement: Dict[str, str]) -> RemapResult:
    """
    Rewrite a same-page A1 single-cell formula through ``placement``.

    Dollar flags of every reference axis are taken from the original token
    and reapplied to the destination coordinate.  References without an
    approved destination are kept as their original token and reported; if that
    literal address would alias a different placed product cell it is replaced
    by ``#REF!`` so the product never contains a valid pointer to another
    source cell.
    """
    destination_owners = {dest: src for src, dest in placement.items()}
    tokenizer = Tokenizer(formula)
    rebuilt: List[str] = []
    references: List[ReferenceTrace] = []
    unresolved: List[ReferenceTrace] = []

    for token in tokenizer.items:
        if token.type == Token.OPERAND and token.subtype == Token.RANGE:
            value = token.value
            is_single_cell = (
                "!" not in value and ":" not in value and _CELL_REF_RE.match(value) is not None
            )
            if is_single_cell:
                column_letters, row_number, col_abs, row_abs = address_parts(value)
                source_canonical = get_column_letter(column_index_from_string(column_letters)) + str(row_number)
                destination = placement.get(source_canonical)
                if destination is not None:
                    dest_row, dest_column = coordinate_to_tuple(destination)
                    new_token = format_reference(
                        get_column_letter(dest_column), dest_row, col_abs, row_abs
                    )
                    references.append(ReferenceTrace(
                        token=value,
                        source_address=source_canonical,
                        destination_address=destination,
                        column_absolute=col_abs,
                        row_absolute=row_abs,
                    ))
                    rebuilt.append(new_token)
                    continue

                trace = ReferenceTrace(
                    token=value,
                    source_address=source_canonical,
                    destination_address=None,
                    column_absolute=col_abs,
                    row_absolute=row_abs,
                    mapped=False,
                )
                unresolved.append(trace)
                references.append(trace)
                if source_canonical in destination_owners:
                    # The untouched token would resolve to a product cell that
                    # holds a different source cell: break the pointer.
                    trace.neutralized = True
                    rebuilt.append("#REF!")
                else:
                    rebuilt.append(value)
                continue

        rebuilt.append(token.value)

    return RemapResult(formula="=" + "".join(rebuilt), references=references, unresolved=unresolved)


# ---------------------------------------------------------------------------
# Product cell plan and shared segments
# ---------------------------------------------------------------------------


@dataclass
class ProductCell:
    placement: Placement
    source: CellCredential
    destination: str
    dest_row: int
    dest_column: int
    required_formula: Optional[str] = None
    remap: Optional[RemapResult] = None
    group_key: Optional[Tuple[Any, ...]] = None
    segment_role: str = "literal"  # literal | plain | shared_master | shared_follower
    segment_index: Optional[int] = None


@dataclass
class SharedSegment:
    new_index: str
    master_address: str
    range_ref: str
    member_addresses: List[str]
    master_formula: str
    source_group: Tuple[Any, ...]


@dataclass
class AuditReceiptEntry:
    product_sheet: str
    product_address: str
    source_sheet: Optional[str]
    source_sheet_index: Optional[int]
    source_physical_path: Optional[str]
    source_address: str
    source_cell_type: str
    is_formula: bool
    source_formula: Optional[str]
    source_formula_raw: Optional[str]
    source_shared_index: Optional[str]
    source_definition: Optional[str]
    source_definition_formula: Optional[str]
    new_formula: Optional[str]
    new_role: str
    new_shared_index: Optional[str]
    new_definition: Optional[str]
    new_range: Optional[str]
    has_cache: bool
    cache_value: Any
    cache_kind: Optional[str]
    references: List[ReferenceTrace]
    unresolved: List[ReferenceTrace]

    def to_dict(self) -> Dict[str, Any]:
        data = dict(self.__dict__)
        data["references"] = [r.__dict__ for r in self.references]
        data["unresolved"] = [r.__dict__ for r in self.unresolved]
        return data


@dataclass
class AuditResult:
    output_path: str
    audit_sheet_name: str
    receipt_sheet_name: str
    entries: List[AuditReceiptEntry]
    segments: List[SharedSegment]
    unresolved: List[ReferenceTrace]
    work_order: WorkOrder

    def entry_for(self, product_address: str) -> Optional[AuditReceiptEntry]:
        canonical = canonical_address(product_address)
        for entry in self.entries:
            if canonical_address(entry.product_address) == canonical:
                return entry
        return None

    def receipt_dicts(self) -> List[Dict[str, Any]]:
        return [entry.to_dict() for entry in self.entries]

    def to_receipt_table(self):
        names = [
            "product_sheet", "product_address", "source_sheet", "source_sheet_index",
            "source_physical_path", "source_address", "source_cell_type", "is_formula",
            "source_formula", "source_formula_raw", "source_shared_index",
            "source_definition", "source_definition_formula", "new_formula", "new_role",
            "new_shared_index", "new_definition", "new_range", "has_cache",
            "cache_value", "cache_kind",
        ]
        rows = []
        for entry in self.entries:
            rows.append(tuple(getattr(entry, name) for name in names))
        return agate.Table(rows, names)


# ---------------------------------------------------------------------------
# Minimal raw XLSX writer (precise control over <f> / <v> / shared attributes)
# ---------------------------------------------------------------------------


def _xml_text(value: Any) -> str:
    return escape("" if value is None else str(value))


def _number_xml(value: Any) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, float):
        return repr(value)
    return str(value)


def encode_output_cell(address: str, *, value: Any = None, is_literal: bool = True,
                       formula: Optional[str] = None, formula_attrs: str = "",
                       cache_present: bool = False, cache_value: Any = None,
                       cache_kind: Optional[str] = None) -> str:
    attributes = [f'r="{address}"']
    cell_type: Optional[str] = None
    inner = ""

    if formula is not None:
        body = formula
        if body.startswith("="):
            body = body[1:]
        attrs = f" {formula_attrs}" if formula_attrs else ""
        if body:
            inner += f"<f{attrs}>{_xml_text(body)}</f>"
        else:
            inner += f"<f{attrs}/>"
        if cache_present:
            if cache_kind == "boolean" or isinstance(cache_value, bool):
                cell_type = "b"
                inner += f"<v>{_number_xml(cache_value)}</v>"
            elif cache_kind == "formula_string" or isinstance(cache_value, str):
                cell_type = "str"
                inner += f"<v>{_xml_text(cache_value)}</v>"
            elif cache_kind == "error":
                cell_type = "e"
                inner += f"<v>{_xml_text(cache_value)}</v>"
            else:
                inner += f"<v>{_number_xml(cache_value)}</v>"
    elif is_literal:
        if isinstance(value, bool):
            cell_type = "b"
            inner += f"<v>{_number_xml(value)}</v>"
        elif isinstance(value, (int, float)):
            inner += f"<v>{_number_xml(value)}</v>"
        elif value is None:
            return f'<c r="{address}"/>'
        else:
            cell_type = "inlineStr"
            inner += f'<is><t xml:space="preserve">{_xml_text(value)}</t></is>'

    if cell_type is not None:
        attributes.append(f't="{cell_type}"')
    return f"<c {' '.join(attributes)}>{inner}</c>"


def _sheet_xml(cell_xml_by_address: Dict[str, str]) -> str:
    rows: Dict[int, List[Tuple[int, str]]] = {}
    min_row = min_col = None
    max_row = max_col = 0
    for address, cell_xml in cell_xml_by_address.items():
        row, column = coordinate_to_tuple(address)
        rows.setdefault(row, []).append((column, cell_xml))
        max_row = max(max_row, row)
        max_col = max(max_col, column)
        min_row = row if min_row is None else min(min_row, row)
        min_col = column if min_col is None else min(min_col, column)

    dimension_ref = (
        f"{get_column_letter(min_col or 1)}{min_row or 1}:"
        f"{get_column_letter(max_col or 1)}{max_row or 1}"
    )
    parts = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        f'<worksheet xmlns="{MAIN_NS}">',
        f'<dimension ref="{dimension_ref}"/>',
        "<sheetData>",
    ]
    for row_number in sorted(rows):
        cells = "".join(xml for _column, xml in sorted(rows[row_number]))
        parts.append(f'<row r="{row_number}">{cells}</row>')
    parts.append("</sheetData></worksheet>")
    return "".join(parts)


def _write_xlsx(path: str, sheet_xmls: Sequence[Tuple[str, str]], active_index: int = 0) -> None:
    sheet_overrides = "\n".join(
        f'<Override PartName="/xl/worksheets/sheet{i + 1}.xml" '
        f'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        for i in range(len(sheet_xmls))
    )
    workbook_sheets = "".join(
        f'<sheet name="{_xml_text(name)}" sheetId="{i + 1}" r:id="rId{i + 1}"/>'
        for i, (name, _xml) in enumerate(sheet_xmls)
    )
    rels_parts = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
                  f'<Relationships xmlns="{PKG_REL_NS}">']
    for i in range(len(sheet_xmls)):
        rels_parts.append(
            f'<Relationship Id="rId{i + 1}" '
            f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{i + 1}.xml"/>'
        )
    rels_parts.append(
        f'<Relationship Id="rId{len(sheet_xmls) + 1}" '
        f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
        f'Target="styles.xml"/>'
    )
    rels_parts.append("</Relationships>")

    workbook_xml = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<workbook xmlns="{MAIN_NS}" xmlns:r="{REL_NS}">'
        f'<bookViews><workbookView activeTab="{active_index}"/></bookViews>'
        f"<sheets>{workbook_sheets}</sheets></workbook>"
    )

    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", CONTENT_TYPES.format(sheet_overrides=sheet_overrides))
        archive.writestr("_rels/.rels", ROOT_RELS)
        archive.writestr("xl/workbook.xml", workbook_xml)
        archive.writestr("xl/_rels/workbook.xml.rels", "".join(rels_parts))
        archive.writestr("xl/styles.xml", STYLES_XML)
        for i, (_name, xml) in enumerate(sheet_xmls):
            archive.writestr(f"xl/worksheets/sheet{i + 1}.xml", xml)


# ---------------------------------------------------------------------------
# Builder
# ---------------------------------------------------------------------------

RECEIPT_HEADERS = [
    "成品页", "成品格", "来源页", "来源页索引", "来源物理页", "原格", "原格类型",
    "是否公式", "原有效公式", "原公式字样", "原共享号", "本页定义格", "定义原文",
    "成品新公式", "新公式形式", "新共享号", "新定义格", "新共享范围",
    "有缓存", "缓存值", "缓存类型", "实际引用旧格", "引用去向", "未解析引用",
]


def _receipt_row(entry: AuditReceiptEntry) -> List[str]:
    references_text = "; ".join(
        f"{ref.token}->{ref.destination_address or '未获准'}" for ref in entry.references
    )
    unresolved_text = "; ".join(ref.token for ref in entry.unresolved)
    cache_value = entry.cache_value
    if isinstance(cache_value, bool):
        cache_text = "true" if cache_value else "false"
    elif cache_value is None:
        cache_text = ""
    else:
        cache_text = str(cache_value)
    return [
        entry.product_sheet,
        entry.product_address,
        entry.source_sheet or "",
        "" if entry.source_sheet_index is None else str(entry.source_sheet_index),
        entry.source_physical_path or "",
        entry.source_address,
        entry.source_cell_type,
        "是" if entry.is_formula else "否",
        entry.source_formula or "",
        entry.source_formula_raw or "",
        entry.source_shared_index or "",
        entry.source_definition or "",
        entry.source_definition_formula or "",
        entry.new_formula or "",
        entry.new_role,
        entry.new_shared_index or "",
        entry.new_definition or "",
        entry.new_range or "",
        "是" if entry.has_cache else "否",
        cache_text,
        entry.cache_kind or "",
        references_text,
        "; ".join(
            f"{ref.source_address}->{ref.destination_address}"
            for ref in entry.references if ref.mapped
        ),
        unresolved_text,
    ]


def build_audit_workbook(
    source: Any,
    work_order: Any,
    output_path: str,
    *,
    source_sheet: Any = None,
    audit_sheet_name: str = "审单",
    receipt_sheet_name: str = "回条",
) -> AuditResult:
    """
    Build the reopenable audit XLSX described by ``work_order``.

    :param source: original source XLSX path or file-like object (never modified).
    :param work_order: a :class:`WorkOrder` or any form accepted by
        :meth:`WorkOrder.coerce`.
    :param output_path: destination path for the audit XLSX.
    :param source_sheet: selector (title or zero-based index) of the physical
        source page holding the named cells when work-order lines do not carry
        their own sheet. Shared indices are interpreted strictly on that page.
    :param audit_sheet_name: title of the arranged product sheet.
    :param receipt_sheet_name: title of the traceability sheet.
    """
    order = WorkOrder.coerce(work_order)
    if not order.entries:
        raise ValueError("work order must contain at least one source->destination placement")

    evidence_cache: Dict[Any, SheetEvidence] = {}

    def evidence_for(selector: Any) -> SheetEvidence:
        key = selector if selector is not None else "__active__"
        if key not in evidence_cache:
            evidence_cache[key] = scan_sheet_evidence(source, sheet=selector)
        return evidence_cache[key]

    default_selector = source_sheet
    if default_selector is None:
        sheet_selectors = {entry.source_sheet for entry in order.entries if entry.source_sheet is not None}
        if len(sheet_selectors) == 1:
            default_selector = next(iter(sheet_selectors))

    maps_by_selector: Dict[Any, Dict[str, str]] = {}

    def placement_map_for(selector: Any) -> Dict[str, str]:
        if selector in maps_by_selector:
            return maps_by_selector[selector]
        mapping: Dict[str, str] = {}
        for entry in order.entries:
            if entry.source_sheet is not None:
                if entry.source_sheet == selector:
                    mapping[entry.source_canonical] = entry.destination_canonical
            elif selector is None or selector == default_selector:
                # Lines without an explicit page belong to the default source page.
                mapping[entry.source_canonical] = entry.destination_canonical
        maps_by_selector[selector] = mapping
        return mapping

    # Resolve every placement to a source credential and a product plan.
    plans: List[ProductCell] = []
    for entry in order.entries:
        selector = entry.source_sheet if entry.source_sheet is not None else default_selector
        evidence = evidence_for(selector)
        source_record = evidence.cells.get(entry.source_canonical)
        if source_record is None:
            raise KeyError(
                f"Work order source cell {entry.source} was not found on physical sheet "
                f"{evidence.name!r} ({evidence.path})"
            )
        dest_row, dest_column = coordinate_to_tuple(entry.destination_canonical)
        plan = ProductCell(
            placement=entry,
            source=source_record,
            destination=entry.destination_canonical,
            dest_row=dest_row,
            dest_column=dest_column,
        )

        source_formula = source_record.effective_formula or source_record.formula
        if source_record.has_formula and source_formula is not None:
            plan.remap = remap_formula(source_formula, placement_map_for(selector))
            plan.required_formula = plan.remap.formula

            if source_record.formula_kind == "shared" and source_record.shared_index is not None \
                    and source_record.shared_definition is not None:
                plan.group_key = (
                    evidence.path,
                    source_record.shared_index,
                    source_record.shared_definition,
                )
            else:
                plan.group_key = None
            plan.segment_role = "plain"
        else:
            plan.segment_role = "literal"

        plans.append(plan)

    # Rebuild vertical shared segments within each original shared group.
    segments: List[SharedSegment] = []
    next_shared_index = 0
    formula_plans = [plan for plan in plans if plan.required_formula is not None]
    grouped: Dict[Tuple[Any, ...], List[ProductCell]] = {}
    for plan in formula_plans:
        if plan.group_key is not None:
            grouped.setdefault(plan.group_key, []).append(plan)

    for group_key, group_plans in grouped.items():
        group_plans.sort(key=lambda item: (item.dest_column, item.dest_row))
        runs: List[List[ProductCell]] = []
        current_run: List[ProductCell] = []
        for plan in group_plans:
            if (
                current_run
                and plan.dest_column == current_run[-1].dest_column
                and plan.dest_row == current_run[-1].dest_row + 1
            ):
                current_run.append(plan)
            else:
                if current_run:
                    runs.append(current_run)
                current_run = [plan]
        if current_run:
            runs.append(current_run)

        for run in runs:
            cursor = 0
            while cursor < len(run):
                master = run[cursor]
                members = [master]
                probe = cursor + 1
                while probe < len(run):
                    candidate = run[probe]
                    displaced = translate_formula(
                        master.required_formula, master.destination, candidate.destination
                    )
                    if displaced == candidate.required_formula:
                        members.append(candidate)
                        probe += 1
                    else:
                        break

                if len(members) >= 2:
                    new_index = str(next_shared_index)
                    next_shared_index += 1
                    master.segment_role = "shared_master"
                    master.segment_index = int(new_index)
                    segment = SharedSegment(
                        new_index=new_index,
                        master_address=master.destination,
                        range_ref=f"{master.destination}:{members[-1].destination}",
                        member_addresses=[member.destination for member in members],
                        master_formula=master.required_formula,
                        source_group=group_key,
                    )
                    segments.append(segment)
                    for member in members[1:]:
                        member.segment_role = "shared_follower"
                        member.segment_index = int(new_index)
                else:
                    master.segment_role = "plain"

                cursor = probe if len(members) >= 2 else cursor + 1

    # Encode the product audit sheet.
    audit_cells: Dict[str, str] = {}
    entries: List[AuditReceiptEntry] = []
    all_unresolved: List[ReferenceTrace] = []

    segment_by_master = {segment.master_address: segment for segment in segments}
    segment_by_member: Dict[str, SharedSegment] = {}
    for segment in segments:
        for address in segment.member_addresses:
            segment_by_member[address] = segment

    for plan in plans:
        source_record = plan.source
        address = plan.destination

        if plan.segment_role == "literal":
            audit_cells[address] = encode_output_cell(
                address, value=source_record.value, is_literal=True
            )
            new_formula = None
            new_role = "literal"
            new_shared_index = None
            new_definition = None
            new_range = None
            references: List[ReferenceTrace] = []
            unresolved: List[ReferenceTrace] = []
        else:
            segment = segment_by_member.get(address)
            if plan.segment_role == "shared_master":
                segment = segment_by_master[address]
                audit_cells[address] = encode_output_cell(
                    address,
                    formula=plan.required_formula,
                    formula_attrs=f't="shared" si="{segment.new_index}" ref="{segment.range_ref}"',
                    cache_present=source_record.has_cache,
                    cache_value=source_record.cache_value,
                    cache_kind=source_record.cache_kind,
                )
                new_formula = plan.required_formula
                new_role = "shared_master"
                new_shared_index = segment.new_index
                new_definition = segment.master_address
                new_range = segment.range_ref
            elif plan.segment_role == "shared_follower":
                audit_cells[address] = encode_output_cell(
                    address,
                    formula="",
                    formula_attrs=f't="shared" si="{segment.new_index}"',
                    cache_present=source_record.has_cache,
                    cache_value=source_record.cache_value,
                    cache_kind=source_record.cache_kind,
                )
                new_formula = plan.required_formula
                new_role = "shared_follower"
                new_shared_index = segment.new_index
                new_definition = segment.master_address
                new_range = segment.range_ref
            else:
                audit_cells[address] = encode_output_cell(
                    address,
                    formula=plan.required_formula,
                    cache_present=source_record.has_cache,
                    cache_value=source_record.cache_value,
                    cache_kind=source_record.cache_kind,
                )
                new_formula = plan.required_formula
                new_role = "plain"
                new_shared_index = None
                new_definition = None
                new_range = None

            assert plan.remap is not None
            references = plan.remap.references
            unresolved = plan.remap.unresolved
            all_unresolved.extend(unresolved)

        entries.append(AuditReceiptEntry(
            product_sheet=audit_sheet_name,
            product_address=address,
            source_sheet=source_record.sheet,
            source_sheet_index=source_record.sheet_index,
            source_physical_path=source_record.physical_path,
            source_address=source_record.address,
            source_cell_type=source_record.cell_type,
            is_formula=source_record.has_formula,
            source_formula=source_record.effective_formula,
            source_formula_raw=source_record.formula_raw,
            source_shared_index=source_record.shared_index,
            source_definition=source_record.shared_definition,
            source_definition_formula=source_record.shared_definition_formula,
            new_formula=new_formula,
            new_role=new_role,
            new_shared_index=new_shared_index,
            new_definition=new_definition,
            new_range=new_range,
            has_cache=source_record.has_cache,
            cache_value=source_record.cache_value,
            cache_kind=source_record.cache_kind,
            references=references,
            unresolved=unresolved,
        ))

    # Encode the receipt sheet (Chinese headers + one row per placement).
    receipt_cells: Dict[str, str] = {}
    for column_index, header in enumerate(RECEIPT_HEADERS, start=1):
        receipt_cells[format_address(1, column_index)] = encode_output_cell(
            format_address(1, column_index), value=header, is_literal=True
        )
    for row_offset, entry in enumerate(entries, start=2):
        values = _receipt_row(entry)
        for column_index, value in enumerate(values, start=1):
            receipt_cells[format_address(row_offset, column_index)] = encode_output_cell(
                format_address(row_offset, column_index), value=value, is_literal=True
            )

    output_parent = os.path.dirname(os.path.abspath(os.fspath(output_path)))
    os.makedirs(output_parent, exist_ok=True)
    _write_xlsx(
        os.fspath(output_path),
        [
            (audit_sheet_name, _sheet_xml(audit_cells)),
            (receipt_sheet_name, _sheet_xml(receipt_cells)),
        ],
        active_index=0,
    )

    return AuditResult(
        output_path=os.fspath(output_path),
        audit_sheet_name=audit_sheet_name,
        receipt_sheet_name=receipt_sheet_name,
        entries=entries,
        segments=segments,
        unresolved=all_unresolved,
        work_order=order,
    )


# Convenience aliases for callers that prefer the "write" / "order" vocabulary.
write_audit_sheet = build_audit_workbook
create_audit_xlsx = build_audit_workbook
build_audit_sheet = build_audit_workbook
create_audit_sheet = build_audit_workbook
audit_xlsx = build_audit_workbook
audit_workbook = build_audit_workbook

agate.Table.from_audit_work_order = classmethod(
    lambda cls, source, work_order, output_path, **kwargs:
        build_audit_workbook(source, work_order, output_path, **kwargs)
)
agate.Table.build_audit_workbook = classmethod(
    lambda cls, source, work_order, output_path, **kwargs:
        build_audit_workbook(source, work_order, output_path, **kwargs)
)
