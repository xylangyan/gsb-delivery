"""Old/new workbook correspondence and correction routing.

The handover is delivered twice: an older workbook and a revised one in which
rows were inserted and merge ranges rescoped.  The exported views look identical
because the displayed values are unchanged, but the physical anchor that stores
a header has moved.  A correction form addressed by the old coordinates can
therefore land on the wrong source cell when applied to the new workbook.

This module matches the value-bearing source cells (merge anchors and standalone
cells) of two workbooks by *displayed content plus structural geometry*, never
by raw address alone, and classifies every correspondence:

``same`` / ``shifted``
    One reliable old source cell maps to exactly one new source cell.  A
    coordinate change (row/column insertion) is reported as ``shifted`` with
    both positions and the verified new correction target.
``split``
    One old source corresponds to several new sources (a cell/merge was taken
    apart).  All reliable positions are returned and the result is
    ``pending_review``; no single write target is guessed.
``overlap``
    Declared merges overlap or several candidates claim the same correspondence.
    Positions and candidates are reported and the result is pending review.
``unmapped``
    No valid counterpart exists in the new workbook (the correspondence was
    lost).  The old position is still reported reliably and the result is
    pending review.
``new_only``
    A new source with no old counterpart (reported for completeness).

Every mapping carries the exact physical position and the correction-capable
anchor address on each side, so the read contract's three facts -- physical
location, displayed value, writable source cell -- stay aligned across versions.
"""

from __future__ import annotations

import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from .errors import SourceError
from .window import (
    WindowReader,
    format_ref,
    parse_ref,
)

__all__ = [
    "Relation",
    "ReviewState",
    "Position",
    "Mapping",
    "CorrectionPlan",
    "ReconciliationReport",
    "reconcile_workbooks",
    "reconcile_sheet",
    "resolve_correction",
    "map_address",
]


class Relation(str, Enum):
    SAME = "same"
    SHIFTED = "shifted"
    SPLIT = "split"
    MERGED = "merged"
    OVERLAP = "overlap"
    UNMAPPED = "unmapped"
    NEW_ONLY = "new_only"


class ReviewState(str, Enum):
    VERIFIED = "verified"
    PENDING = "pending_review"


@dataclass(frozen=True)
class Position:
    """A reliable physical source position in one workbook version."""

    sheet: str
    address: str
    row: int  # 1-based, for human-facing output
    col: int  # 1-based
    anchor_address: str  # the writable merge anchor (== address for plain cells)
    display_value: Any = None
    merge_ref: str | None = None
    hidden: bool = False

    @property
    def row0(self) -> int:
        return self.row - 1

    @property
    def col0(self) -> int:
        return self.col - 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "sheet": self.sheet,
            "address": self.address,
            "row": self.row,
            "col": self.col,
            "anchor_address": self.anchor_address,
            "correction_target": self.anchor_address,
            "display_value": _jsonable(self.display_value),
            "merge_ref": self.merge_ref,
            "hidden": self.hidden,
        }


@dataclass(frozen=True)
class Mapping:
    """The old<->new correspondence for one old source entity."""

    key: str
    entity_kind: str
    relation: str
    review: str
    confidence: float
    old: tuple[Position, ...]
    new: tuple[Position, ...]
    correction_target: Position | None
    reasons: tuple[str, ...] = ()

    @property
    def actionable(self) -> bool:
        return self.review == ReviewState.VERIFIED.value and self.correction_target is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "entity_kind": self.entity_kind,
            "relation": self.relation,
            "review": self.review,
            "confidence": self.confidence,
            "old": [p.to_dict() for p in self.old],
            "new": [p.to_dict() for p in self.new],
            "correction_target": self.correction_target.to_dict() if self.correction_target else None,
            "actionable": self.actionable,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class CorrectionPlan:
    """Routing decision for one correction expressed against the old workbook."""

    old_path: str
    new_path: str
    sheet: str
    new_sheet: str
    requested_address: str
    old_source: Position
    relation: str
    review: str
    confidence: float
    target: Position | None
    candidates: tuple[Position, ...]
    reasons: tuple[str, ...]

    @property
    def actionable(self) -> bool:
        return self.review == ReviewState.VERIFIED.value and self.target is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "old_path": self.old_path,
            "new_path": self.new_path,
            "sheet": self.sheet,
            "new_sheet": self.new_sheet,
            "requested_address": self.requested_address,
            "old_source": self.old_source.to_dict(),
            "relation": self.relation,
            "review": self.review,
            "confidence": self.confidence,
            "target": self.target.to_dict() if self.target else None,
            "candidates": [p.to_dict() for p in self.candidates],
            "actionable": self.actionable,
            "reasons": list(self.reasons),
        }


@dataclass
class ReconciliationReport:
    old_path: str
    new_path: str
    sheet_pairs: tuple[tuple[str, str], ...]
    mappings: list[Mapping] = field(default_factory=list)
    shifts: dict[str, tuple[int, int]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    @property
    def pending(self) -> list[Mapping]:
        return [m for m in self.mappings if m.review == ReviewState.PENDING.value]

    @property
    def verified(self) -> list[Mapping]:
        return [m for m in self.mappings if m.review == ReviewState.VERIFIED.value]

    def mapping_for(self, sheet: str, address: str) -> Mapping | None:
        """Find the mapping owning an old address or its merge anchor."""
        wanted = address.replace("$", "").upper()
        for m in self.mappings:
            for p in m.old:
                if p.sheet == sheet and (p.address.upper() == wanted or p.anchor_address.upper() == wanted):
                    return m
        return None

    def correction_for(self, sheet: str, old_address: str) -> CorrectionPlan | None:
        m = self.mapping_for(sheet, old_address)
        if m is None:
            return None
        new_sheet = next((ns for os_, ns in self.sheet_pairs if os_ == sheet), sheet)
        return CorrectionPlan(
            old_path=self.old_path,
            new_path=self.new_path,
            sheet=sheet,
            new_sheet=new_sheet,
            requested_address=old_address,
            old_source=m.old[0],
            relation=m.relation,
            review=m.review,
            confidence=m.confidence,
            target=m.correction_target,
            candidates=m.new,
            reasons=m.reasons,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "old_path": self.old_path,
            "new_path": self.new_path,
            "sheet_pairs": [list(p) for p in self.sheet_pairs],
            "row_col_shifts": {k: list(v) for k, v in self.shifts.items()},
            "summary": {
                "total": len(self.mappings),
                "verified": len(self.verified),
                "pending_review": len(self.pending),
                "by_relation": dict(Counter(m.relation for m in self.mappings)),
            },
            "warnings": list(self.warnings),
            "mappings": [m.to_dict() for m in self.mappings],
        }


# ---------------------------------------------------------------------------
# Matching helpers
# ---------------------------------------------------------------------------

def _jsonable(value: Any) -> Any:
    if hasattr(value, "isoformat"):
        try:
            return value.isoformat()
        except Exception:
            return str(value)
    return value


def value_key(value: Any) -> tuple[str, str]:
    """Stable comparable identity for a displayed value."""
    if value is None:
        return ("null", "")
    if isinstance(value, bool):
        return ("bool", "1" if value else "0")
    if isinstance(value, (int, float)):
        return ("num", _number_canonical(value))
    text = unicodedata.normalize("NFKC", str(value)).strip()
    return ("str", text)


def _number_canonical(value: int | float) -> str:
    if isinstance(value, int):
        return str(value)
    if float(value).is_integer():
        return str(int(value))
    return repr(float(value))


def _position_from_entity(entity: dict[str, Any], sheet_name: str) -> Position:
    region = entity.get("merge_region")
    if region is not None:
        r1, c1, _r2, _c2 = region
        anchor_addr = format_ref(r1, c1)
        merge_ref = entity.get("merge", {}).get("ref") if entity.get("merge") else None
    else:
        anchor_addr = entity["address"]
        merge_ref = None
    return Position(
        sheet=sheet_name,
        address=entity["address"],
        row=entity["row"] + 1,
        col=entity["col"] + 1,
        anchor_address=anchor_addr,
        display_value=entity.get("value"),
        merge_ref=merge_ref,
        hidden=bool(entity.get("hidden")),
    )


def _estimate_shift(old_ents: list[dict[str, Any]], new_ents: list[dict[str, Any]]) -> tuple[int, int]:
    """Modal (row_shift, col_shift) from equal-value source pairs."""
    new_by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for e in new_ents:
        new_by_key.setdefault(value_key(e.get("value")), []).append(e)
    votes: Counter[tuple[int, int]] = Counter()
    for oe in old_ents:
        for ne in new_by_key.get(value_key(oe.get("value")), []):
            votes[(ne["row"] - oe["row"], ne["col"] - oe["col"])] += 1
    if not votes:
        return 0, 0
    # Prefer the most common shift; ties broken by smaller magnitude then
    # deterministic tuple order.
    return sorted(votes.items(), key=lambda kv: (-kv[1], abs(kv[0][0]) + abs(kv[0][1]), kv[0]))[0][0]


def _entity_rect(entity: dict[str, Any]) -> tuple[int, int, int, int] | None:
    region = entity.get("merge_region")
    return tuple(region) if region else None  # type: ignore[return-value]


def _rects_overlap(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    r1, c1, r2, c2 = a
    x1, y1, x2, y2 = b
    return not (r2 < x1 or r1 > x2 or c2 < y1 or c1 > y2)


def reconcile_sheet(
    old_reader: WindowReader,
    new_reader: WindowReader,
    old_sheet: str,
    new_sheet: str | None = None,
) -> tuple[list[Mapping], tuple[int, int], list[str]]:
    """Reconcile one paired sheet and return mappings, shift, and warnings."""
    new_sheet = new_sheet or old_sheet
    old_info = old_reader.sheet_info(old_sheet)
    new_info = new_reader.sheet_info(new_sheet)
    old_ents = old_reader.collect_entities(old_sheet)
    new_ents = new_reader.collect_entities(new_sheet)
    warnings: list[str] = []

    dr, dc = _estimate_shift(old_ents, new_ents)
    if dr or dc:
        warnings.append(
            f"{old_sheet!r}->{new_sheet!r}: estimated physical shift "
            f"row {dr:+d}, column {dc:+d} from matching values"
        )

    new_by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for e in new_ents:
        new_by_key.setdefault(value_key(e.get("value")), []).append(e)
    new_index = new_info.merge_index()
    old_index = old_info.merge_index()
    old_overlap_anchors: set[tuple[int, int]] = set()
    for a, b in old_index.overlap_pairs():
        old_overlap_anchors.add(a.anchor)
        old_overlap_anchors.add(b.anchor)
    new_overlap_anchors: set[tuple[int, int]] = set()
    for a, b in new_index.overlap_pairs():
        new_overlap_anchors.add(a.anchor)
        new_overlap_anchors.add(b.anchor)

    claimed_new: set[tuple[str, int, int]] = set()
    mappings: list[Mapping] = []

    def pos(e: dict[str, Any], sheet: str) -> Position:
        return _position_from_entity(e, sheet)

    for oe in old_ents:
        o_pos = pos(oe, old_sheet)
        key = value_key(oe.get("value"))
        reasons: list[str] = []
        old_rect = _entity_rect(oe)
        candidates: list[dict[str, Any]] = []
        seen_coords: set[tuple[int, int]] = set()

        def add_candidate(e: dict[str, Any]) -> None:
            coord = (e["row"], e["col"])
            if coord not in seen_coords:
                seen_coords.add(coord)
                candidates.append(e)

        # 1) Content identity matches (the dominant signal for same-view edits).
        for ne in new_by_key.get(key, []):
            add_candidate(ne)

        # 2) Geometry: shift the old rectangle/coordinate and intersect new
        #    merge structure (catches rescoped ranges whose anchor text moved).
        if old_rect is not None:
            sr1, sc1, sr2, sc2 = (
                old_rect[0] + dr,
                old_rect[1] + dc,
                old_rect[2] + dr,
                old_rect[3] + dc,
            )
            predicted = (sr1, sc1, sr2, sc2)
            for m in new_index.intersecting(predicted):
                anchor_ent = next(
                    (e for e in new_ents if e["kind"] == "merge_anchor" and (e["row"], e["col"]) == m.anchor),
                    None,
                )
                if anchor_ent is not None:
                    add_candidate(anchor_ent)
        else:
            shifted = (oe["row"] + dr, oe["col"] + dc)
            for ne in new_ents:
                if (ne["row"], ne["col"]) == shifted:
                    add_candidate(ne)

        # 3) If the old source itself sits in an overlapping merge, flag it.
        old_anchor_coord = (o_pos.row0, o_pos.col0)
        old_self_overlap = old_anchor_coord in old_overlap_anchors

        cand_positions = [pos(e, new_sheet) for e in candidates]
        for e in candidates:
            claimed_new.add((new_sheet, e["row"], e["col"]))

        # Classify.
        relation = Relation.UNMAPPED.value
        review = ReviewState.PENDING.value
        confidence = 0.9
        target: Position | None = None

        if not candidates:
            relation = Relation.UNMAPPED.value
            reasons.append(
                f"no new source with value {oe.get('value')!r} or geometry near "
                f"shifted {format_ref(oe['row'] + dr, oe['col'] + dc)}"
            )
            confidence = 0.95
        elif len(candidates) == 1:
            ne = candidates[0]
            n_pos = cand_positions[0]
            same_coord = (ne["row"], ne["col"]) == (oe["row"], oe["col"])
            same_shape = True
            if old_rect is not None:
                nr = _entity_rect(ne)
                same_shape = nr is not None and nr == old_rect
            value_match = value_key(ne.get("value")) == key
            if old_self_overlap or (ne["row"], ne["col"]) in new_overlap_anchors:
                relation = Relation.OVERLAP.value
                reasons.append("merge ranges overlap on one or both versions")
                confidence = 0.6
            elif not value_match:
                relation = Relation.SHIFTED.value
                review = ReviewState.PENDING.value
                reasons.append("geometry matched but displayed value differs; verify before correcting")
                confidence = 0.5
            elif same_coord and same_shape:
                relation = Relation.SAME.value
                review = ReviewState.VERIFIED.value
                target = n_pos
                confidence = 0.99
            else:
                relation = Relation.SHIFTED.value
                review = ReviewState.VERIFIED.value
                target = n_pos
                confidence = 0.95 if value_match else 0.7
                moved = []
                if (ne["row"], ne["col"]) != (oe["row"], oe["col"]):
                    moved.append(f"anchor {o_pos.anchor_address} -> {n_pos.anchor_address}")
                if not same_shape:
                    moved.append("merge extent rescoped")
                reasons.append("; ".join(moved) or "structure changed")
        else:
            # One old source -> several new sources.
            cand_rects = [_entity_rect(e) for e in candidates]
            overlap_pair = False
            for i in range(len(cand_rects)):
                for j in range(i + 1, len(cand_rects)):
                    a, b = cand_rects[i], cand_rects[j]
                    if a is not None and b is not None and _rects_overlap(a, b):
                        overlap_pair = True
            if overlap_pair or any((e["row"], e["col"]) in new_overlap_anchors for e in candidates):
                relation = Relation.OVERLAP.value
                reasons.append(f"{len(candidates)} overlapping new candidates claim the old source")
                confidence = 0.55
            else:
                relation = Relation.SPLIT.value
                reasons.append(
                    f"one old source {o_pos.anchor_address} corresponds to "
                    f"{len(candidates)} new source(s); correction must choose or split the change"
                )
                confidence = 0.8
            review = ReviewState.PENDING.value

        if old_self_overlap and relation not in (Relation.OVERLAP.value,):
            relation = Relation.OVERLAP.value
            review = ReviewState.PENDING.value
            reasons.append("old workbook declares overlapping merges at this source")

        mappings.append(
            Mapping(
                key=f"{old_sheet}!{o_pos.anchor_address}:{key[1][:40]}",
                entity_kind=oe["kind"],
                relation=relation,
                review=review,
                confidence=confidence,
                old=(o_pos,),
                new=tuple(cand_positions),
                correction_target=target,
                reasons=tuple(reasons),
            )
        )

    # New-only sources (merge anchors always; standalone cells when they carry
    # a value not claimed by any old mapping).
    for ne in new_ents:
        coord = (new_sheet, ne["row"], ne["col"])
        if coord in claimed_new:
            continue
        n_pos = pos(ne, new_sheet)
        mappings.append(
            Mapping(
                key=f"{new_sheet}!{n_pos.anchor_address}:new",
                entity_kind=ne["kind"],
                relation=Relation.NEW_ONLY.value,
                review=ReviewState.VERIFIED.value,
                confidence=0.8,
                old=(),
                new=(n_pos,),
                correction_target=n_pos if ne["kind"] == "merge_anchor" else None,
                reasons=("source exists only in the new workbook",),
            )
        )

    mappings.sort(key=lambda m: (m.old[0].sheet if m.old else m.new[0].sheet,
                                 m.old[0].row if m.old else m.new[0].row,
                                 m.old[0].col if m.old else m.new[0].col,
                                 m.key))
    return mappings, (dr, dc), warnings


def _pair_sheets(
    old_reader: WindowReader,
    new_reader: WindowReader,
    sheets: list[str] | dict[str, str] | None,
) -> list[tuple[str, str]]:
    old_names = old_reader.sheet_names
    new_names = new_reader.sheet_names
    if isinstance(sheets, dict):
        return [(o, n) for o, n in sheets.items() if o in old_names and n in new_names]
    if sheets:
        pairs = []
        for name in sheets:
            if name in old_names and name in new_names:
                pairs.append((name, name))
            elif name in old_names:
                raise SourceError(f"sheet {name!r} missing from new workbook")
            else:
                raise SourceError(f"sheet {name!r} missing from old workbook")
        return pairs
    common = [n for n in old_names if n in new_names]
    if common:
        return [(n, n) for n in common]
    if len(old_names) == 1 and len(new_names) == 1:
        return [(old_names[0], new_names[0])]
    raise SourceError(
        "no common sheet names between workbooks and neither has exactly one sheet; "
        f"old={old_names} new={new_names}; pass sheets={{old: new}} explicitly"
    )


def reconcile_workbooks(
    old_path: str | Path,
    new_path: str | Path,
    *,
    sheets: list[str] | dict[str, str] | None = None,
) -> ReconciliationReport:
    """Build the full old->new correspondence report for two workbooks."""
    old_path = Path(old_path)
    new_path = Path(new_path)
    report = ReconciliationReport(old_path=str(old_path), new_path=str(new_path), sheet_pairs=[])
    with WindowReader(old_path) as old_reader, WindowReader(new_path) as new_reader:
        pairs = _pair_sheets(old_reader, new_reader, sheets)
        report.sheet_pairs = tuple(pairs)
        for old_sheet, new_sheet in pairs:
            mappings, shift, warnings = reconcile_sheet(old_reader, new_reader, old_sheet, new_sheet)
            report.mappings.extend(mappings)
            report.shifts[old_sheet] = shift
            report.warnings.extend(warnings)
    return report


def resolve_correction(
    old_path: str | Path,
    new_path: str | Path,
    sheet: str,
    old_address: str,
    *,
    new_sheet: str | None = None,
) -> CorrectionPlan:
    """Resolve a correction referenced by an old address to its new source.

    ``old_address`` may be any coordinate inside a merged box; the plan always
    resolves it to the old merge anchor first, then maps that source to the
    correct new anchor.  When the correspondence is not uniquely verified the
    returned plan is ``pending_review`` with candidate positions and
    :attr:`CorrectionPlan.actionable` is False.
    """
    old_path = Path(old_path)
    new_path = Path(new_path)
    with WindowReader(old_path) as old_reader, WindowReader(new_path) as new_reader:
        old_cell = old_reader.cell(sheet, old_address)
        old_source_addr = old_cell.anchor_address or old_cell.address
        # Find the entity backing the resolved old source.
        old_ents = old_reader.collect_entities(sheet)
        old_entity = next(
            (
                e
                for e in old_ents
                if format_ref(e["row"], e["col"]) == old_source_addr
            ),
            None,
        )
        if old_entity is None:
            # Empty/unrepresented source: synthesize a plain entity from the
            # resolved coordinate so the mapper still returns reliable positions.
            r0, c0 = parse_ref(old_source_addr)
            old_entity = {
                "kind": "cell",
                "sheet": sheet,
                "row": r0,
                "col": c0,
                "address": old_source_addr,
                "value": old_cell.value,
                "merge_region": old_cell.merge_range,
                "merge": {"ref": old_cell.merge_ref} if old_cell.merge_ref else None,
                "hidden": old_cell.hidden_row or old_cell.hidden_col,
            }
        target_new_sheet = new_sheet or sheet
        mappings, _shift, _warnings = reconcile_sheet(
            old_reader, new_reader, sheet, target_new_sheet
        )
        mapping = next(
            (m for m in mappings if m.old and m.old[0].anchor_address == old_source_addr),
            None,
        )
        if mapping is None:
            raise SourceError(
                f"could not reconcile old source {sheet}!{old_source_addr} "
                f"between {old_path.name} and {new_path.name}"
            )
        return CorrectionPlan(
            old_path=str(old_path),
            new_path=str(new_path),
            sheet=sheet,
            new_sheet=target_new_sheet,
            requested_address=old_address,
            old_source=mapping.old[0],
            relation=mapping.relation,
            review=mapping.review,
            confidence=mapping.confidence,
            target=mapping.correction_target,
            candidates=mapping.new,
            reasons=mapping.reasons,
        )


def map_address(
    old_path: str | Path,
    new_path: str | Path,
    sheet: str,
    old_address: str,
    *,
    new_sheet: str | None = None,
) -> dict[str, Any]:
    """Dict-form convenience wrapper around :func:`resolve_correction`."""
    return resolve_correction(
        old_path, new_path, sheet, old_address, new_sheet=new_sheet
    ).to_dict()
