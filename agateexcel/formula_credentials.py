"""
Formula credential scanning for XLSX workbooks.

The ordinary :func:`agate.Table.from_xlsx` read keeps using the cached values
written by the producing application (via openpyxl ``data_only=True``).  When
formula credentials are requested this module performs a single streaming
scan of each physical worksheet's XML records and records, for every cell:

* the formula literally written in the sheet (normal formulas, shared formula
  master definitions and shared-follower indices),
* the shared index actually written on the cell, the definition cell on the
  same physical page, the definition's original formula and the formula
  displaced to this cell's address,
* the cached value exactly as written (numeric ``0`` and boolean ``false`` are
  real cached values, never treated as "missing"), and
* the physical sheet identity (name, index and worksheet part path).

Formulas are never executed.  Shared indices are interpreted only inside the
physical sheet XML in which they are written.
"""

from __future__ import annotations

import os
import posixpath
import zipfile
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple
from xml.etree import ElementTree as ET

import agate
from openpyxl.formula.translate import Translator
from openpyxl.utils import coordinate_to_tuple, get_column_letter

MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
OFFICE_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


def _main(tag: str) -> str:
    return f"{{{MAIN_NS}}}{tag}"


def _rel_attr(tag: str) -> str:
    return f"{{{OFFICE_REL_NS}}}{tag}"


def normalize_formula_text(raw: Optional[str]) -> Optional[str]:
    """
    Normalize stored formula text to the A1 spelling with a leading ``=``.

    Excel and openpyxl store the formula body without the leading equals sign;
    synthetic workbooks may include it.  The original XML text is preserved
    separately on the credential record.
    """
    if raw is None:
        return None
    text = raw
    if text.startswith("="):
        text = text[1:]
    return "=" + text


def parse_address(address: str) -> Tuple[int, int]:
    row, column = coordinate_to_tuple(address)
    return row, column


def format_address(row: int, column: int) -> str:
    return f"{get_column_letter(column)}{row}"


def translate_formula(master_formula: str, origin: str, destination: str) -> str:
    """
    Displace ``master_formula`` (defined at ``origin``) to ``destination``.

    Relative A1 references move with the cell offset; references carrying
    ``$`` on an axis stay fixed.  This is text translation only -- no formula
    is evaluated.
    """
    return Translator(master_formula, origin).translate_formula(dest=destination)


@dataclass
class SharedDefinition:
    """A shared-formula master definition found on one physical sheet."""

    index: str
    master_address: str
    formula: str
    formula_raw: Optional[str]
    ref: Optional[str] = None


@dataclass
class CellCredential:
    """
    Formula and cache evidence for a single worksheet cell.

    ``has_cache`` (not the truthiness of ``cache_value``) is the authoritative
    marker for whether a readable cache was written.  A formula cell with a
    numeric cache of ``0`` or a boolean cache of ``False`` therefore reports
    ``has_cache=True`` with ``cache_value=0`` / ``cache_value=False``.
    """

    sheet: str
    sheet_index: int
    physical_path: str
    address: str
    row: int
    column: int
    cell_type: str
    has_formula: bool = False
    formula_kind: Optional[str] = None
    formula: Optional[str] = None
    formula_raw: Optional[str] = None
    shared_index: Optional[str] = None
    shared_ref: Optional[str] = None
    is_shared_master: bool = False
    shared_definition: Optional[str] = None
    shared_definition_formula: Optional[str] = None
    effective_formula: Optional[str] = None
    has_cache: bool = False
    cache_value: Any = None
    cache_kind: Optional[str] = None
    value: Any = None
    value_source: str = "empty"

    def to_dict(self) -> Dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class SheetEvidence:
    """The complete one-scan evidence for one physical worksheet."""

    name: str
    index: int
    path: str
    cells: Dict[str, CellCredential] = field(default_factory=dict)
    definitions: Dict[str, SharedDefinition] = field(default_factory=dict)
    addresses: List[str] = field(default_factory=list)

    def cell(self, address: str) -> Optional[CellCredential]:
        return self.cells.get(address)


@dataclass
class SheetCredentials:
    """
    Credentials aligned with the rows delivered to an :class:`agate.Table`.

    ``rows`` mirrors the table's data rows and column positions: every entry
    is a :class:`CellCredential` for a real worksheet cell iterated by the
    ordinary reader, or ``None`` for a padding/empty position.  ``by_address``
    contains the real delivered cells keyed by their actual A1 address.
    ``evidence`` retains the whole physical page scan, including formula
    definitions located in skipped rows.
    """

    sheet_name: str
    sheet_index: int
    physical_path: str
    selected_rows: Tuple[int, ...]
    rows: List[List[Optional[CellCredential]]]
    by_address: Dict[str, CellCredential]
    evidence: SheetEvidence

    def formula_cells(self) -> List[CellCredential]:
        return [record for record in self.by_address.values() if record.has_formula]

    def __getitem__(self, address: str) -> CellCredential:
        return self.by_address[address]

    def get(self, address: str, default: Optional[CellCredential] = None) -> Optional[CellCredential]:
        return self.by_address.get(address, default)

    def __contains__(self, address: object) -> bool:
        return address in self.by_address

    def __iter__(self):
        return iter(self.by_address.values())

    def __len__(self) -> int:
        return len(self.by_address)

    def cached_formula_cells(self) -> List[CellCredential]:
        return [record for record in self.formula_cells() if record.has_cache]

    def uncomputed_formula_cells(self) -> List[CellCredential]:
        return [record for record in self.formula_cells() if not record.has_cache]

    def to_dicts(self) -> List[Dict[str, Any]]:
        return [record.to_dict() for record in self.by_address.values()]

    def to_agate_table(self):
        """Return the credential records as an agate review table."""
        names = [
            "sheet", "sheet_index", "physical_path", "address", "row", "column",
            "cell_type", "has_formula", "formula_kind", "formula", "formula_raw",
            "shared_index", "shared_ref", "is_shared_master",
            "shared_definition", "shared_definition_formula", "effective_formula",
            "has_cache", "cache_value", "cache_kind", "value", "value_source",
        ]
        table_rows = []
        for record in self.by_address.values():
            table_rows.append(tuple(record.to_dict()[name] for name in names))
        return agate.Table(table_rows, names)


def _is_file_like(source: Any) -> bool:
    return hasattr(source, "read")


def _open_zip(source: Any) -> zipfile.ZipFile:
    if _is_file_like(source):
        try:
            source.seek(0)
        except (AttributeError, OSError, ValueError):
            pass
        return zipfile.ZipFile(source)
    return zipfile.ZipFile(os.fspath(source))


def _resolve_part(base_dir: str, target: str) -> str:
    if target.startswith("/"):
        return target.lstrip("/")
    return posixpath.normpath(posixpath.join(base_dir, target))


def read_workbook_layout(zf: zipfile.ZipFile) -> Tuple[List[Tuple[int, str, str]], int]:
    """
    Return ``(sheets, active_index)`` where sheets is a list of
    ``(index, title, zip_member_path)`` in physical workbook order.
    """
    workbook = ET.fromstring(zf.read("xl/workbook.xml"))
    rels = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))

    rel_targets: Dict[str, str] = {}
    for relationship in rels:
        rel_id = relationship.get("Id")
        target = relationship.get("Target")
        if rel_id is not None and target is not None:
            rel_targets[rel_id] = target

    sheets: List[Tuple[int, str, str]] = []
    sheets_element = workbook.find(_main("sheets"))
    if sheets_element is not None:
        for index, sheet_element in enumerate(sheets_element):
            title = sheet_element.get("name") or f"Sheet{index + 1}"
            relationship_id = sheet_element.get(_rel_attr("id"))
            target = rel_targets.get(relationship_id, f"worksheets/sheet{index + 1}.xml")
            path = _resolve_part("xl", target)
            sheets.append((index, title, path))

    active_index = 0
    book_views = workbook.find(_main("bookViews"))
    if book_views is not None:
        for view in book_views:
            active_tab = view.get("activeTab")
            if active_tab is not None:
                try:
                    active_index = int(active_tab)
                except ValueError:
                    active_index = 0
                break

    if active_index >= len(sheets):
        active_index = 0
    return sheets, active_index


def resolve_sheet_selector(
    sheets: Sequence[Tuple[int, str, str]], active_index: int, sheet: Any
) -> Tuple[int, str, str]:
    if isinstance(sheet, str):
        for entry in sheets:
            if entry[1] == sheet:
                return entry
        raise KeyError(f"Worksheet {sheet!r} not found")
    if isinstance(sheet, int) and not isinstance(sheet, bool):
        return sheets[sheet]
    if sheet is None:
        return sheets[active_index]
    raise TypeError(f"Unsupported sheet selector: {sheet!r}")


def _load_shared_strings(zf: zipfile.ZipFile) -> List[Any]:
    try:
        root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    except KeyError:
        return []
    strings: List[Any] = []
    for shared_item in root.findall(_main("si")):
        text_parts = [node.text or "" for node in shared_item.iter(_main("t"))]
        strings.append("".join(text_parts))
    return strings


def _cast_number(raw: str) -> Any:
    stripped = raw.strip()
    try:
        if any(marker in stripped for marker in (".", "e", "E")):
            return float(stripped)
        return int(stripped)
    except ValueError:
        return raw


def _interpret_cache(
    cell_element: ET.Element,
    cell_type: str,
    shared_strings: Sequence[Any],
) -> Tuple[bool, Any, Optional[str]]:
    value_element = cell_element.find(_main("v"))
    if value_element is None:
        return False, None, None
    raw = value_element.text
    if raw is None or raw == "":
        return False, None, None

    if cell_type == "b":
        try:
            return True, bool(int(raw.strip())), "boolean"
        except ValueError:
            return True, raw, "boolean"
    if cell_type == "s":
        try:
            return True, shared_strings[int(raw.strip())], "shared_string"
        except (ValueError, IndexError):
            return True, raw, "shared_string"
    if cell_type == "str":
        return True, raw, "formula_string"
    if cell_type == "e":
        return True, raw, "error"
    if cell_type == "d":
        return True, raw, "date"
    return True, _cast_number(raw), "number"


def _inline_string(cell_element: ET.Element) -> Optional[str]:
    inline = cell_element.find(_main("is"))
    if inline is None:
        return None
    return "".join(node.text or "" for node in inline.iter(_main("t")))


def _parse_cell(
    cell_element: ET.Element,
    sheet_name: str,
    sheet_index: int,
    physical_path: str,
    shared_strings: Sequence[Any],
    definitions: Dict[str, SharedDefinition],
) -> Optional[CellCredential]:
    address = cell_element.get("r")
    if not address:
        return None
    row, column = parse_address(address)
    cell_type = cell_element.get("t", "n")

    formula_element = cell_element.find(_main("f"))
    has_formula = formula_element is not None

    record = CellCredential(
        sheet=sheet_name,
        sheet_index=sheet_index,
        physical_path=physical_path,
        address=address,
        row=row,
        column=column,
        cell_type=cell_type,
        has_formula=has_formula,
    )

    if has_formula:
        formula_type = formula_element.get("t")
        shared_index = formula_element.get("si")
        formula_ref = formula_element.get("ref")
        raw_formula = formula_element.text

        record.formula_raw = raw_formula
        record.formula = normalize_formula_text(raw_formula)
        record.shared_ref = formula_ref

        if formula_type == "shared":
            record.formula_kind = "shared"
            record.shared_index = shared_index
            has_body = raw_formula is not None and raw_formula != ""
            if has_body and shared_index is not None:
                # This cell is the shared-formula definition (master).
                record.is_shared_master = True
                definition = SharedDefinition(
                    index=shared_index,
                    master_address=address,
                    formula=record.formula or "",
                    formula_raw=raw_formula,
                    ref=formula_ref,
                )
                definitions[shared_index] = definition
                record.shared_definition = address
                record.shared_definition_formula = definition.formula
                record.effective_formula = definition.formula
        elif formula_type == "array":
            record.formula_kind = "array"
            record.effective_formula = record.formula
        elif formula_type == "dataTable":
            record.formula_kind = "dataTable"
            record.effective_formula = record.formula
        else:
            record.formula_kind = "normal"
            record.effective_formula = record.formula

    has_cache, cache_value, cache_kind = _interpret_cache(cell_element, cell_type, shared_strings)
    record.has_cache = has_cache
    record.cache_value = cache_value
    record.cache_kind = cache_kind

    if has_formula:
        if has_cache:
            record.value = cache_value
            record.value_source = "formula_cache"
        else:
            record.value = None
            record.value_source = "formula_uncomputed"
    elif cell_type == "inlineStr":
        text = _inline_string(cell_element)
        record.value = text
        record.value_source = "literal" if text is not None else "empty"
    elif has_cache:
        record.value = cache_value
        record.value_source = "literal"
    else:
        record.value = None
        record.value_source = "empty"

    return record


def _link_shared_followers(evidence: SheetEvidence) -> None:
    for record in evidence.cells.values():
        if record.formula_kind != "shared" or record.is_shared_master:
            continue
        if record.shared_index is None:
            continue
        definition = evidence.definitions.get(record.shared_index)
        if definition is None:
            # The index is only meaningful on this physical page; a missing
            # definition means the page record is incomplete, never that a
            # definition from another page may be borrowed.
            record.shared_definition = None
            record.shared_definition_formula = None
            record.effective_formula = None
            continue
        record.shared_definition = definition.master_address
        record.shared_definition_formula = definition.formula
        try:
            record.effective_formula = translate_formula(
                definition.formula, definition.master_address, record.address
            )
        except Exception:
            # Translation is a best-effort textual displacement; the stored
            # definition and raw index remain authoritative.
            record.effective_formula = definition.formula


def scan_sheet_evidence(source: Any, sheet: Any = None) -> SheetEvidence:
    """
    Scan one physical worksheet of ``source`` (a path or file-like object) in a
    single streaming pass and return :class:`SheetEvidence`.

    ``sheet`` uses the same selector rules as :meth:`agate.Table.from_xlsx`:
    a sheet title string, a zero-based integer index, or ``None`` for the
    workbook's active sheet.
    """
    zf = _open_zip(source)
    try:
        layouts, active_index = read_workbook_layout(zf)
        sheet_index, sheet_name, physical_path = resolve_sheet_selector(
            layouts, active_index, sheet
        )
        shared_strings = _load_shared_strings(zf)

        evidence = SheetEvidence(
            name=sheet_name, index=sheet_index, path=physical_path
        )
        stream = zf.open(physical_path)
        try:
            for _event, element in ET.iterparse(stream, events=("end",)):
                if element.tag != _main("c"):
                    continue
                record = _parse_cell(
                    element,
                    sheet_name=sheet_name,
                    sheet_index=sheet_index,
                    physical_path=physical_path,
                    shared_strings=shared_strings,
                    definitions=evidence.definitions,
                )
                if record is not None:
                    evidence.cells[record.address] = record
                    evidence.addresses.append(record.address)
                element.clear()
        finally:
            stream.close()
    finally:
        zf.close()

    _link_shared_followers(evidence)
    return evidence


def scan_workbook_evidence(source: Any) -> List[SheetEvidence]:
    """Scan every physical worksheet of ``source``, one pass per sheet."""
    zf = _open_zip(source)
    try:
        layouts, _active = read_workbook_layout(zf)
    finally:
        zf.close()
    return [scan_sheet_evidence(source, sheet=index) for index, _name, _path in layouts]


def align_credentials(
    evidence: SheetEvidence,
    row_cells: Sequence[Sequence[Any]],
    selected_rows: Sequence[int],
) -> SheetCredentials:
    """
    Align scanned evidence with the cells actually yielded by the ordinary
    reader for the selected data rows.

    ``row_cells`` is one sequence per delivered table row, in column order;
    each entry is the openpyxl cell (which exposes ``coordinate``) or a
    padding placeholder without a coordinate.
    """
    rows: List[List[Optional[CellCredential]]] = []
    by_address: Dict[str, CellCredential] = {}

    for row in row_cells:
        credential_row: List[Optional[CellCredential]] = []
        for cell in row:
            coordinate = getattr(cell, "coordinate", None)
            record = evidence.cells.get(coordinate) if coordinate else None
            credential_row.append(record)
            if record is not None:
                by_address[record.address] = record
        rows.append(credential_row)

    return SheetCredentials(
        sheet_name=evidence.name,
        sheet_index=evidence.index,
        physical_path=evidence.path,
        selected_rows=tuple(selected_rows),
        rows=rows,
        by_address=by_address,
        evidence=evidence,
    )


def plan_data_rows(
    skip_lines: int,
    header: bool,
    row_limit: Optional[int],
) -> Tuple[int, Optional[int], Optional[int]]:
    """
    Compute the physical-row plan for the data read.

    ``skip_lines`` rows are skipped first; when ``header`` is enabled one more
    physical row (the header) is consumed.  ``row_limit`` is the maximum
    number of actual data rows after that.  A limit of ``0`` (or a negative
    value) selects no data rows.

    Returns ``(first_data_row, last_data_row_or_None, requested_count)`` where
    ``requested_count`` is the number of rows the reader must occupy.
    """
    first_data = 1 + int(skip_lines) + (1 if header else 0)
    if row_limit is None:
        return first_data, None, None  # type: ignore[return-value]
    limit = int(row_limit)
    if limit <= 0:
        return first_data, first_data - 1, 0
    return first_data, first_data + limit - 1, limit
