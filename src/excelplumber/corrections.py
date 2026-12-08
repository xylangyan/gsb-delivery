"""Apply corrections to the correct physical source cell.

A correction form addresses a displayed cell.  When that coordinate is covered
by a merge, the value physically lives in the merge anchor; writing anywhere
else either has no visible effect or corrupts the wrong source.  This module
resolves the anchor through :class:`~excelplumber.window.WindowReader` and
patches the worksheet XML of a *copy* of the workbook:

* the source workbook is never opened for writing and is never modified;
* the target is always the correction-capable anchor (reported back, including
  the redirection when the requested coordinate was a covered member);
* text corrections are written as inline strings, so the shared-string table
  and every other zip part are copied byte-for-byte;
* merge declarations, hidden dimensions, styles, and all other parts survive.

The resulting copy reopens natively (openpyxl/Excel) and the corrected anchor
value propagates across the merge exactly as the original display did.
"""

from __future__ import annotations

import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from .errors import ConfigError, PendingReviewError
from .reconcile import CorrectionPlan, resolve_correction
from .window import _NS, WindowReader, parse_ref

__all__ = [
    "CorrectionResult",
    "write_correction",
    "apply_mapped_correction",
]

_XML_PREFIX_RE = re.compile(rb'<\w[^>]*?\sxmlns:([A-Za-z0-9_]+)="([^"]+)"')
_DEFAULT_XMLNS_RE = re.compile(rb'<\w[^>]*?\sxmlns="([^"]+)"')


@dataclass(frozen=True)
class CorrectionResult:
    source_path: str
    output_path: str
    sheet: str
    requested_address: str
    target_address: str
    redirected: bool
    value: Any
    plan: CorrectionPlan | None = field(default=None, compare=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_path": self.source_path,
            "output_path": self.output_path,
            "sheet": self.sheet,
            "requested_address": self.requested_address,
            "target_address": self.target_address,
            "correction_target": self.target_address,
            "redirected": self.redirected,
            "value": self.value,
            "plan": self.plan.to_dict() if self.plan is not None else None,
        }


def _register_namespaces(raw_xml: bytes) -> None:
    """Preserve the original prefixes when ElementTree reserializes a part."""
    for prefix, uri in _XML_PREFIX_RE.findall(raw_xml[:4096]):
        ET.register_namespace(prefix.decode("ascii"), uri.decode("utf-8"))
    default = _DEFAULT_XMLNS_RE.search(raw_xml[:4096])
    if default:
        ET.register_namespace("", default.group(1).decode("utf-8"))
    ET.register_namespace("", _NS)


def _cell_value_xml(cell: ET.Element, value: Any) -> None:
    # Drop any previous value/formula/inline content and type.
    for child in list(cell):
        cell.remove(child)
    cell.attrib.pop("t", None)
    if value is None:
        return
    if isinstance(value, bool):
        cell.set("t", "b")
        v = ET.SubElement(cell, f"{{{_NS}}}v")
        v.text = "1" if value else "0"
    elif isinstance(value, int):
        v = ET.SubElement(cell, f"{{{_NS}}}v")
        v.text = str(value)
    elif isinstance(value, float):
        v = ET.SubElement(cell, f"{{{_NS}}}v")
        v.text = repr(value)
    else:
        cell.set("t", "inlineStr")
        is_el = ET.SubElement(cell, f"{{{_NS}}}is")
        t_el = ET.SubElement(is_el, f"{{{_NS}}}t")
        t_el.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
        t_el.text = str(value)


def _patch_sheet_xml(raw: bytes, target_address: str, value: Any) -> bytes:
    _register_namespaces(raw)
    root = ET.fromstring(raw)
    row_num0, col0 = parse_ref(target_address)
    row_number = row_num0 + 1

    sheet_data = root.find(f"{{{_NS}}}sheetData")
    if sheet_data is None:
        sheet_data = ET.SubElement(root, f"{{{_NS}}}sheetData")

    target_row = None
    for row_el in sheet_data.findall(f"{{{_NS}}}row"):
        if row_el.get("r") == str(row_number):
            target_row = row_el
            break

    if target_row is None:
        target_row = ET.Element(f"{{{_NS}}}row", {"r": str(row_number)})
        inserted = False
        for idx, row_el in enumerate(list(sheet_data)):
            r_attr = row_el.get("r")
            try:
                existing = int(r_attr) if r_attr else idx + 1
            except ValueError:
                existing = idx + 1
            if existing > row_number:
                sheet_data.insert(idx, target_row)
                inserted = True
                break
        if not inserted:
            sheet_data.append(target_row)

    target_cell = None
    for cell in target_row.findall(f"{{{_NS}}}c"):
        if cell.get("r") == target_address:
            target_cell = cell
            break

    if target_cell is None:
        target_cell = ET.Element(f"{{{_NS}}}c", {"r": target_address})
        inserted = False
        for idx, cell in enumerate(list(target_row)):
            ref = cell.get("r", "")
            try:
                _r, c = parse_ref(ref)
            except Exception:
                continue
            if c > col0:
                target_row.insert(idx, target_cell)
                inserted = True
                break
        if not inserted:
            target_row.append(target_cell)

    _cell_value_xml(target_cell, value)
    return ET.tostring(root, encoding="UTF-8", xml_declaration=True)


def write_correction(
    source_path: str | Path,
    sheet: str,
    address: str,
    value: Any,
    out_path: str | Path | None = None,
    *,
    resolve_anchor: bool = True,
    overwrite_source: bool = False,
) -> CorrectionResult:
    """Write ``value`` to the resolved source cell in a copy of the workbook.

    Parameters
    ----------
    source_path:
        Read-only source workbook; it is never modified.
    sheet:
        Sheet name.
    address:
        The correction's A1 coordinate (may be a covered merge member).
    value:
        New value (text, number, bool, or None to clear).
    out_path:
        Destination copy.  Defaults to ``<source>.corrected.xlsx`` next to the
        source.  Writing back over the source is refused unless
        ``overwrite_source=True``.
    resolve_anchor:
        When True (default), a coordinate covered by a merge is redirected to
        the merge anchor -- the only cell whose value is displayed and stored.
    """
    source_path = Path(source_path)
    if not source_path.is_file():
        raise ConfigError(f"source workbook not found: {source_path}")
    if out_path is None:
        out_path = source_path.with_name(source_path.name + ".corrected.xlsx")
    out_path = Path(out_path)
    if not overwrite_source and out_path.resolve() == source_path.resolve():
        raise ConfigError(
            "refusing to overwrite the source workbook; pass a distinct out_path "
            "or set overwrite_source=True"
        )

    with WindowReader(source_path) as reader:
        cell = reader.cell(sheet, address)
        member = reader.sheet_info(sheet).target
        if member is None:
            raise ConfigError(f"sheet {sheet!r} has no worksheet part")
        if resolve_anchor and cell.merged and cell.anchor_address:
            target_address = cell.anchor_address
            redirected = target_address.upper() != address.replace("$", "").upper()
        else:
            target_address = cell.address
            redirected = False

    patched = False
    with zipfile.ZipFile(source_path, "r") as zin:
        names = set(zin.namelist())
        if member not in names:
            raise ConfigError(f"worksheet part {member} missing from {source_path.name}")
        raw_sheet = zin.read(member)
        new_sheet_xml = _patch_sheet_xml(raw_sheet, target_address, value)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(out_path, "w") as zout:
            for info in zin.infolist():
                data = new_sheet_xml if info.filename == member else zin.read(info.filename)
                zout.writestr(info, data)
        patched = True

    return CorrectionResult(
        source_path=str(source_path),
        output_path=str(out_path),
        sheet=sheet,
        requested_address=address,
        target_address=target_address,
        redirected=redirected,
        value=value,
    )


def apply_mapped_correction(
    old_path: str | Path,
    new_path: str | Path,
    sheet: str,
    old_address: str,
    value: Any,
    out_path: str | Path,
    *,
    new_sheet: str | None = None,
) -> CorrectionResult:
    """Route a correction from an old coordinate to the verified new anchor.

    Resolves the old source through the old workbook, maps it to the new
    workbook via :func:`resolve_correction`, and writes the value to the
    verified new anchor in a copy of the new workbook.  Split/overlap/lost
    correspondences raise :class:`PendingReviewError` instead of guessing.
    """
    plan = resolve_correction(old_path, new_path, sheet, old_address, new_sheet=new_sheet)
    if not plan.actionable or plan.target is None:
        raise PendingReviewError(
            f"correction for {sheet}!{old_address} is not uniquely mappable "
            f"(relation={plan.relation}, review={plan.review}); "
            f"candidates: {[p.anchor_address for p in plan.candidates]}",
            plan=plan,
        )
    result = write_correction(
        new_path,
        plan.new_sheet,
        plan.target.anchor_address,
        value,
        out_path,
        resolve_anchor=False,
    )
    return CorrectionResult(
        source_path=result.source_path,
        output_path=result.output_path,
        sheet=plan.new_sheet,
        requested_address=old_address,
        target_address=result.target_address,
        redirected=result.redirected or plan.target.address != plan.old_source.anchor_address,
        value=value,
        plan=plan,
    )
