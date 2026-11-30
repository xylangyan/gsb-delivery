"""Cell provenance and stored-output reuse analysis.

Notebooks are often copied from one reporting period to the next.  The code
cells are then reordered, ids are repaired or regenerated, and some stored
outputs are still valid while others are not.  This module keeps the evidence
needed to answer a narrow question:

    Given an old notebook and a new notebook, which stored outputs may be
    carried over, which must be recomputed, and why?

The rules are deliberately conservative:

* A cell is only matched when there is explicit identity evidence: a stable
  provenance identity or a cell id that is unique in *both* notebooks.
* Matching on identical source alone is never enough to reuse an output.  It
  is reported as a candidate, but it is rejected (and reported as ambiguous
  when several cells share it).
* Provenance is read from cell metadata under ``metadata.provenance``.  A
  record is split into a stable identity (``source_id``/``dataset_id``/... or
  a source label) and its full state.  A changed record keeps the cell
  identity, but invalidates its stored outputs.
* ``normalize_with_lineage()`` wraps :func:`nbformat.validator.normalize` and
  records the original id (including duplicate ids) before normalization
  repairs it.  The lineage is kept in ``metadata.nbformat_lineage`` and in the
  returned mapping, so a repaired id does not erase where a cell came from.

The module also provides a small command line interface::

    python -m nbformat.provenance old.ipynb new.ipynb \\
        --json report.json --markdown report.md

It does not execute any notebook code.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import warnings
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

from . import reader
from .notebooknode import NotebookNode, from_dict
from .validator import normalize
from .warnings import DuplicateCellId, MissingIDFieldWarning

__all__ = [
    "CellLineage",
    "CellMapping",
    "CellRef",
    "DuplicateIdGroup",
    "NormalizationResult",
    "OutputDecision",
    "PROVENANCE_KEY",
    "LINEAGE_KEY",
    "ReuseReport",
    "analyze_reuse",
    "apply_reuse",
    "canonical_source",
    "map_cells",
    "normalize_with_lineage",
    "provenance_identity",
    "provenance_record",
    "read_notebook",
    "write_notebook",
]

PROVENANCE_KEY = "provenance"
LINEAGE_KEY = "nbformat_lineage"

_PROVENANCE_KEYS = (PROVENANCE_KEY, "nbformat_provenance")
_IDENTITY_FIELDS = ("source_id", "dataset_id", "lineage_id", "origin_id")
_LABEL_FIELDS = ("source", "dataset", "name")

_REASON_TEXT = {
    "matched_by_provenance": "matched by unique provenance identity",
    "matched_by_cell_id": "matched by a cell id that is unique in both notebooks",
    "code_unchanged": "cell source is unchanged",
    "code_changed": "cell source changed",
    "provenance_unchanged": "provenance record is unchanged",
    "provenance_record_changed": "provenance record changed while the source identity stayed the same",
    "provenance_added": "provenance was added in the new notebook, so there is nothing to verify against",
    "provenance_missing_in_new": "the new notebook has no provenance for this cell",
    "provenance_absent": "neither notebook carries a provenance record; the unique cell id is the only evidence",
    "provenance_identity_conflict": "the two provenance identities disagree",
    "cell_type_changed": "cell type changed",
    "old_cell_id_duplicate": "the old cell id is not unique",
    "old_cell_id_missing": "the old cell has no id",
    "no_provenance_evidence": "there is no provenance evidence",
    "content_match_without_identity": "source matches, but there is no identity evidence to support reuse",
    "ambiguous_identical_content": "several cells share the same source and there is no identity evidence",
    "no_matching_cell": "no candidate cell with a usable identity",
    "non_code_cell": "non-code cells have no stored outputs to reuse",
    "non_code_source_changed": "non-code source changed; no outputs are affected",
    "cell_identity_conflict": "cell identity conflicts, so stored outputs are rejected",
    "new_cell_only": "new cell has no old counterpart",
    "stored_output_retained": "stored output is still valid",
    "stored_output_recompute": "stored output must be recomputed",
    "stored_output_rejected": "stored output cannot be carried over",
    "no_outputs": "the old cell has no stored outputs",
}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _as_text(source: Any) -> str:
    if isinstance(source, list):
        return "".join(str(part) for part in source)
    if source is None:
        return ""
    return str(source)


def canonical_source(source: Any) -> str:
    """Return the source text used for fingerprints.

    Line endings and trailing whitespace are normalized.  Interior whitespace
    is deliberately kept: re-indenting code can change its meaning.  Markdown
    reflow changes the source text, but markdown cells have no stored outputs,
    so it cannot invalidate a code cell's result.
    """
    text = _as_text(source).replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in text.split("\n")]
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)


def _source_digest(cell_type: str, source: Any) -> str:
    payload = f"{cell_type}\0{canonical_source(source)}".encode("utf-8")
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _cell_id(cell: Mapping[str, Any]) -> str | None:
    value = cell.get("id")
    if isinstance(value, str) and value:
        return value
    return None


def _output_types(cell: Mapping[str, Any]) -> tuple[str, ...]:
    if cell.get("cell_type") != "code":
        return ()
    result = []
    for output in cell.get("outputs", []) or []:
        output_type = output.get("output_type", "unknown")
        result.append(str(output_type))
    return tuple(result)


def provenance_record(cell: Mapping[str, Any]) -> dict[str, Any]:
    """Return the provenance record attached to a cell, if any.

    ``metadata.provenance`` is canonical.  The legacy
    ``metadata.nbformat_provenance`` and ``metadata.jupyter.provenance``
    locations are accepted for compatibility.
    """
    metadata = cell.get("metadata") or {}
    if not isinstance(metadata, Mapping):
        return {}
    for key in _PROVENANCE_KEYS:
        value = metadata.get(key)
        if isinstance(value, Mapping):
            return dict(value)
    jupyter = metadata.get("jupyter")
    if isinstance(jupyter, Mapping):
        value = jupyter.get(PROVENANCE_KEY)
        if isinstance(value, Mapping):
            return dict(value)
    return {}


def provenance_identity(record: Mapping[str, Any] | None) -> str | None:
    """Return the stable identity encoded by a provenance record.

    Stable id fields win over a human-readable source label.  The returned
    string is suitable for grouping cells, not for display.
    """
    if not record:
        return None
    for key in _IDENTITY_FIELDS:
        value = record.get(key)
        if value not in (None, ""):
            return f"{key}:{value}"
    for key in _LABEL_FIELDS:
        value = record.get(key)
        if value not in (None, ""):
            return f"{key}:{value}"
    return None


def _provenance_state(record: Mapping[str, Any] | None) -> str | None:
    """Serialize the full provenance state for an exact comparison."""
    if not record:
        return None
    # These fields are bookkeeping from normalization, not input state.
    state = {key: value for key, value in record.items() if key not in {"origin_id"}}
    return json.dumps(state, sort_keys=True, separators=(",", ":"), default=str)


def _provenance_changes(
    old: Mapping[str, Any] | None, new: Mapping[str, Any] | None
) -> list[dict[str, Any]]:
    """Return a field-by-field diff of two provenance records.

    The diff is audit output only.  The reuse decision uses the complete
    serialized record, so a nested change is still detected even if this
    flat diff cannot name it.
    """
    old_record = dict(old or {})
    new_record = dict(new or {})
    changes = []
    for key in sorted(set(old_record) | set(new_record)):
        if old_record.get(key) != new_record.get(key):
            changes.append(
                {
                    "field": key,
                    "old": old_record.get(key),
                    "new": new_record.get(key),
                }
            )
    return changes


# ---------------------------------------------------------------------------
# Read / write without implicit normalization
# ---------------------------------------------------------------------------


def read_notebook(source: str | Path | Any) -> NotebookNode:
    """Read a notebook without validating or repairing it first.

    ``nbformat.read`` validates and, for v4.5+, may repair duplicate ids.  That
    loses the very evidence this module needs, so use the lower-level reader
    and let :func:`normalize_with_lineage` perform an explicit normalization.
    """
    if hasattr(source, "read"):
        text = source.read()
    else:
        text = Path(source).read_text(encoding="utf-8")
    if isinstance(text, bytes):
        text = text.decode("utf-8")
    return reader.reads(text)


def write_notebook(nb: Mapping[str, Any], path: str | Path) -> None:
    """Write a notebook without validating/normalizing it again."""
    from .v4.nbjson import writes  # noqa: PLC0415

    Path(path).write_text(writes(nb), encoding="utf-8")


# ---------------------------------------------------------------------------
# Normalization with lineage
# ---------------------------------------------------------------------------


@dataclass
class CellLineage:
    """The pre-normalization identity of one cell."""

    index: int
    cell_type: str
    origin_id: str | None
    origin_id_unique: bool
    id_repaired: bool
    source_digest: str
    provenance_identity: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "cell_type": self.cell_type,
            "origin_id": self.origin_id,
            "origin_id_unique": self.origin_id_unique,
            "id_repaired": self.id_repaired,
            "source_digest": self.source_digest,
            "provenance_identity": self.provenance_identity,
        }


@dataclass
class DuplicateIdGroup:
    """Cells that shared an id before normalization."""

    cell_id: str | None
    indices: list[int]
    repaired_indices: list[int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.cell_id,
            "indices": list(self.indices),
            "repaired_indices": list(self.repaired_indices),
        }


@dataclass
class NormalizationResult:
    """Result of normalizing a notebook while keeping origin ids."""

    changes: int
    notebook: NotebookNode
    lineage: list[CellLineage]
    duplicate_groups: list[DuplicateIdGroup]
    source_notebook: NotebookNode | None = None
    warnings: list[str] = field(default_factory=list)
    missing_id_indices: list[int] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "changes": self.changes,
            "lineage": [item.to_dict() for item in self.lineage],
            "duplicate_groups": [group.to_dict() for group in self.duplicate_groups],
            "missing_id_indices": list(self.missing_id_indices),
            "warnings": list(self.warnings),
        }


def _raw_id_counts(cells: Iterable[Mapping[str, Any]]) -> Counter[str]:
    return Counter(cell_id for cell in cells if (cell_id := _cell_id(cell)) is not None)


def normalize_with_lineage(
    nb: Mapping[str, Any],
    *,
    version: int | None = None,
    version_minor: int | None = None,
    relax_add_props: bool = False,
    strip_invalid_metadata: bool = False,
    annotate: bool = True,
) -> NormalizationResult:
    """Normalize a notebook and retain its pre-normalization cell identity.

    The wrapped :func:`nbformat.validator.normalize` regenerates duplicate or
    missing ids.  This function snapshots the original ids first and records
    them in each normalized cell under ``metadata.nbformat_lineage``.  That
    metadata is separate from ``metadata.provenance`` and does not affect the
    provenance comparison itself.

    The input notebook is not modified; normalization already returns a deep
    copy.
    """
    source_nb = from_dict(deepcopy(dict(nb)))
    cells = list(source_nb.get("cells", []))
    id_counts = _raw_id_counts(cells)
    before = []
    for index, cell in enumerate(cells):
        record = provenance_record(cell)
        cell_id = _cell_id(cell)
        before.append(
            (
                cell_id,
                bool(cell_id is not None and id_counts[cell_id] == 1),
                str(cell.get("cell_type", "")),
                _source_digest(str(cell.get("cell_type", "")), cell.get("source", "")),
                provenance_identity(record),
            )
        )

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        changes, normalized = normalize(
            source_nb,
            version,
            version_minor,
            relax_add_props=relax_add_props,
            strip_invalid_metadata=strip_invalid_metadata,
        )
    normalization_warnings = [
        str(item.message)
        for item in caught
        if issubclass(item.category, (DuplicateCellId, MissingIDFieldWarning))
    ]
    normalized_cells = list(normalized.get("cells", []))
    if len(normalized_cells) != len(before):
        msg = "normalization changed the number of cells; lineage cannot be aligned"
        raise ValueError(msg)

    lineage: list[CellLineage] = []
    for index, (cell, original) in enumerate(zip(normalized_cells, before, strict=True)):
        origin_id, origin_unique, cell_type, digest, identity = original
        new_id = _cell_id(cell)
        id_repaired = new_id != origin_id
        item = CellLineage(
            index=index,
            cell_type=cell_type,
            origin_id=origin_id,
            origin_id_unique=origin_unique,
            id_repaired=id_repaired,
            source_digest=digest,
            provenance_identity=identity,
        )
        lineage.append(item)
        if annotate:
            metadata = cell.setdefault("metadata", NotebookNode())
            metadata[LINEAGE_KEY] = NotebookNode(
                {
                    "origin_index": index,
                    "origin_id": origin_id,
                    "origin_id_unique": origin_unique,
                    "id_repaired": id_repaired,
                    "source_digest": digest,
                }
            )

    duplicate_groups = []
    for cell_id, count in id_counts.items():
        if count > 1:
            indices = [
                index
                for index, (before_id, *_rest) in enumerate(before)
                if before_id == cell_id
            ]
            duplicate_groups.append(
                DuplicateIdGroup(
                    cell_id=cell_id,
                    indices=indices,
                    repaired_indices=[i for i in indices if lineage[i].id_repaired],
                )
            )
    missing_indices = [index for index, item in enumerate(lineage) if item.origin_id is None]

    return NormalizationResult(
        changes=changes,
        notebook=normalized,
        lineage=lineage,
        duplicate_groups=duplicate_groups,
        source_notebook=source_nb,
        warnings=normalization_warnings,
        missing_id_indices=missing_indices,
    )


# ---------------------------------------------------------------------------
# Cell references and matching
# ---------------------------------------------------------------------------


@dataclass
class CellRef:
    """The evidence extracted from one cell."""

    index: int
    cell_id: str | None
    origin_id: str | None
    id_unique: bool
    cell_type: str
    source_digest: str
    source_preview: str
    provenance: dict[str, Any]
    identity: str | None
    identity_unique: bool
    provenance_state: str | None
    output_types: tuple[str, ...]

    @property
    def has_outputs(self) -> bool:
        return bool(self.output_types)

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "id": self.cell_id,
            "origin_id": self.origin_id,
            "id_unique": self.id_unique,
            "cell_type": self.cell_type,
            "source_digest": self.source_digest,
            "source_preview": self.source_preview,
            "provenance_identity": self.identity,
            "provenance_identity_unique": self.identity_unique,
            "provenance_record": self.provenance,
            "output_types": list(self.output_types),
        }


def _make_refs(
    nb: Mapping[str, Any],
    lineage: list[CellLineage] | None = None,
) -> list[CellRef]:
    cells = list(nb.get("cells", []))
    raw_ids = [_cell_id(cell) for cell in cells]
    id_counts = Counter(cell_id for cell_id in raw_ids if cell_id is not None)
    records = [provenance_record(cell) for cell in cells]
    identities = [provenance_identity(record) for record in records]
    identity_counts = Counter(item for item in identities if item is not None)

    refs = []
    for index, cell in enumerate(cells):
        cell_id = raw_ids[index]
        if lineage is not None and index < len(lineage):
            origin_id = lineage[index].origin_id
            id_unique = lineage[index].origin_id_unique
        else:
            origin_id = cell_id
            id_unique = bool(cell_id is not None and id_counts[cell_id] == 1)
        identity = identities[index]
        cell_type = str(cell.get("cell_type", ""))
        refs.append(
            CellRef(
                index=index,
                cell_id=cell_id,
                origin_id=origin_id,
                id_unique=id_unique,
                cell_type=cell_type,
                source_digest=_source_digest(cell_type, cell.get("source", "")),
                source_preview=canonical_source(cell.get("source", "")).splitlines()[0][:120]
                if canonical_source(cell.get("source", ""))
                else "",
                provenance=records[index],
                identity=identity,
                identity_unique=bool(
                    identity is not None and identity_counts[identity] == 1
                ),
                provenance_state=_provenance_state(records[index]),
                output_types=_output_types(cell),
            )
        )
    return refs


@dataclass
class OutputDecision:
    """What to do with one stored output."""

    old_output_index: int
    output_type: str
    action: str
    reasons: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "old_output_index": self.old_output_index,
            "output_type": self.output_type,
            "action": self.action,
            "reasons": list(self.reasons),
            "explanation": "; ".join(_REASON_TEXT.get(reason, reason) for reason in self.reasons),
        }


@dataclass
class CellMapping:
    """The mapping (or explicit non-mapping) for one cell."""

    old: CellRef | None
    new: CellRef | None
    basis: str | None
    status: str
    reasons: list[str]
    outputs: list[OutputDecision] = field(default_factory=list)
    old_normalized_id: str | None = None
    new_normalized_id: str | None = None
    provenance_changes: list[dict[str, Any]] = field(default_factory=list)

    @property
    def explanation(self) -> str:
        return "; ".join(_REASON_TEXT.get(reason, reason) for reason in self.reasons)

    def to_dict(self) -> dict[str, Any]:
        old = self.old
        new = self.new
        return {
            "old_index": old.index if old else None,
            "old_id": old.origin_id if old else None,
            "old_normalized_id": self.old_normalized_id,
            "old_cell_type": old.cell_type if old else None,
            "new_index": new.index if new else None,
            "new_id": new.origin_id if new else None,
            "new_normalized_id": self.new_normalized_id,
            "new_cell_type": new.cell_type if new else None,
            "cell_type": (old or new).cell_type if (old or new) else None,
            "match_basis": self.basis,
            "status": self.status,
            "reasons": list(self.reasons),
            "explanation": self.explanation,
            "old_source_preview": old.source_preview if old else None,
            "new_source_preview": new.source_preview if new else None,
            "old_provenance": old.provenance if old else None,
            "new_provenance": new.provenance if new else None,
            "provenance_changes": list(self.provenance_changes),
            "old_output_types": list(old.output_types) if old else [],
            "new_output_types": list(new.output_types) if new else [],
            "outputs": [output.to_dict() for output in self.outputs],
        }


def _output_decisions(old: CellRef, status: str, reasons: list[str]) -> list[OutputDecision]:
    if old.cell_type != "code" or not old.output_types:
        return []
    if status == "retained":
        action = "retain"
        output_reasons = ["stored_output_retained"]
    elif status == "recompute":
        action = "recompute"
        output_reasons = ["stored_output_recompute", *reasons]
    else:
        action = "reject"
        output_reasons = ["stored_output_rejected", *reasons]
    return [
        OutputDecision(
            old_output_index=index,
            output_type=output_type,
            action=action,
            reasons=output_reasons,
        )
        for index, output_type in enumerate(old.output_types)
    ]


def _mapping_for_match(old: CellRef, new: CellRef, basis: str) -> CellMapping:
    reasons: list[str] = [f"matched_by_{basis}"]
    status = "retained"
    if old.cell_type != new.cell_type:
        status = "rejected"
        reasons.append("cell_type_changed")
    else:
        if old.identity is not None and new.identity is not None and old.identity != new.identity:
            status = "rejected"
            reasons.append("provenance_identity_conflict")
        if old.cell_type != "code":
            status = "no_outputs"
            if old.source_digest != new.source_digest:
                reasons.append("non_code_source_changed")
            reasons.append("non_code_cell")
        else:
            code_changed = old.source_digest != new.source_digest
            if code_changed:
                reasons.append("code_changed")
                status = "recompute"
            else:
                reasons.append("code_unchanged")

            if old.provenance and new.provenance:
                if old.provenance_state == new.provenance_state:
                    reasons.append("provenance_unchanged")
                else:
                    reasons.append("provenance_record_changed")
                    status = "recompute"
            elif old.provenance and not new.provenance:
                reasons.append("provenance_missing_in_new")
                status = "recompute"
            elif not old.provenance and new.provenance:
                reasons.append("provenance_added")
                status = "recompute"
            else:
                reasons.append("provenance_absent")

    if status == "rejected":
        reasons.append("cell_identity_conflict")
    output_reasons = [reason for reason in reasons if reason != f"matched_by_{basis}"]
    outputs = _output_decisions(old, status, output_reasons)
    if old.cell_type == "code" and not old.output_types:
        reasons.append("no_outputs")
    return CellMapping(
        old=old,
        new=new,
        basis=basis,
        status=status,
        reasons=reasons,
        outputs=outputs,
        old_normalized_id=old.cell_id,
        new_normalized_id=new.cell_id,
        provenance_changes=_provenance_changes(old.provenance, new.provenance),
    )


def _unmatched_old_mapping(old: CellRef, reason: str) -> CellMapping:
    reasons = [reason]
    if old.cell_type == "code":
        if old.origin_id is None:
            reasons.append("old_cell_id_missing")
        elif not old.id_unique:
            reasons.append("old_cell_id_duplicate")
        if not old.provenance:
            reasons.append("no_provenance_evidence")
        status = "rejected"
        outputs = _output_decisions(old, status, reasons)
    else:
        status = "unmatched"
        outputs = []
    return CellMapping(
        old=old,
        new=None,
        basis=None,
        status=status,
        reasons=reasons,
        outputs=outputs,
        old_normalized_id=old.cell_id,
    )


def _unmatched_new_mapping(new: CellRef, reason: str) -> CellMapping:
    reasons = [reason, "new_cell_only"]
    if not new.provenance:
        reasons.append("no_provenance_evidence")
    return CellMapping(
        old=None,
        new=new,
        basis=None,
        status="unmatched",
        reasons=reasons,
        outputs=[],
        new_normalized_id=new.cell_id,
    )


def _group_by_identity(refs: Iterable[CellRef]) -> dict[str, list[CellRef]]:
    grouped: dict[str, list[CellRef]] = defaultdict(list)
    for ref in refs:
        if ref.identity is not None:
            grouped[ref.identity].append(ref)
    return grouped


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


@dataclass
class ReuseReport:
    """Inspectable mapping between two notebooks and output decisions."""

    old_refs: list[CellRef]
    new_refs: list[CellRef]
    mappings: list[CellMapping]
    content_groups: list[dict[str, Any]] = field(default_factory=list)
    old_path: str | None = None
    new_path: str | None = None
    old_normalization: NormalizationResult | None = None
    new_normalization: NormalizationResult | None = None

    @property
    def retained_cells(self) -> list[CellMapping]:
        return [m for m in self.mappings if m.status == "retained"]

    @property
    def recompute_cells(self) -> list[CellMapping]:
        return [m for m in self.mappings if m.status == "recompute"]

    @property
    def rejected_cells(self) -> list[CellMapping]:
        return [m for m in self.mappings if m.status == "rejected"]

    def summary(self) -> dict[str, int]:
        status_counts = Counter(mapping.status for mapping in self.mappings)
        output_counts = Counter(
            output.action for mapping in self.mappings for output in mapping.outputs
        )
        return {
            "old_cells": len(self.old_refs),
            "new_cells": len(self.new_refs),
            "retained_cells": status_counts.get("retained", 0),
            "recompute_cells": status_counts.get("recompute", 0),
            "rejected_cells": status_counts.get("rejected", 0),
            "no_output_cells": status_counts.get("no_outputs", 0),
            "unmatched_cells": status_counts.get("unmatched", 0),
            "outputs_retained": output_counts.get("retain", 0),
            "outputs_recompute": output_counts.get("recompute", 0),
            "outputs_rejected": output_counts.get("reject", 0),
        }

    def to_dict(self) -> dict[str, Any]:
        old_mappings = [m for m in self.mappings if m.old is not None]
        new_mappings = [m for m in self.mappings if m.new is not None and m.old is None]
        return {
            "schema_version": 1,
            "old": {
                "path": self.old_path,
                "cell_count": len(self.old_refs),
                "normalization": self.old_normalization.to_dict()
                if self.old_normalization
                else None,
            },
            "new": {
                "path": self.new_path,
                "cell_count": len(self.new_refs),
                "normalization": self.new_normalization.to_dict()
                if self.new_normalization
                else None,
            },
            "summary": self.summary(),
            "content_groups": list(self.content_groups),
            "mappings": [mapping.to_dict() for mapping in self.mappings],
            "unmatched_old": [
                mapping.to_dict()
                for mapping in old_mappings
                if mapping.new is None and mapping.status != "no_outputs"
            ],
            "unmatched_new": [mapping.to_dict() for mapping in new_mappings],
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=False, ensure_ascii=False) + "\n"

    def to_markdown(self) -> str:
        summary = self.summary()
        lines = [
            "# Cell reuse report",
            "",
            f"- Old notebook: `{self.old_path or '<memory>'}`",
            f"- New notebook: `{self.new_path or '<memory>'}`",
            f"- Old cells: {summary['old_cells']}",
            f"- New cells: {summary['new_cells']}",
            "",
            "## Summary",
            "",
            "| Retained cells | Recompute cells | Rejected cells | Retained outputs | Recompute outputs | Rejected outputs |",
            "| ---: | ---: | ---: | ---: | ---: | ---: |",
            (
                f"| {summary['retained_cells']} | {summary['recompute_cells']} | "
                f"{summary['rejected_cells']} | {summary['outputs_retained']} | "
                f"{summary['outputs_recompute']} | {summary['outputs_rejected']} |"
            ),
            "",
            "## Cell mapping",
            "",
            "| Old index | Old id | New index | New id | Type | Status | Basis | Explanation |",
            "| ---: | --- | ---: | --- | --- | --- | --- | --- |",
        ]
        for mapping in self.mappings:
            old = mapping.old
            new = mapping.new
            lines.append(
                "| {} | {} | {} | {} | {} | {} | {} | {} |".format(
                    old.index if old else "",
                    _format_id(old.origin_id if old else None),
                    new.index if new else "",
                    _format_id(new.origin_id if new else None),
                    _escape_table((old or new).cell_type if (old or new) else ""),
                    mapping.status,
                    mapping.basis or "",
                    _escape_table(mapping.explanation),
                )
            )

        output_rows = [
            (mapping, output)
            for mapping in self.mappings
            for output in mapping.outputs
        ]
        lines += [
            "",
            "## Output decisions",
            "",
            "| Old cell | New cell | Output index | Output type | Action | Explanation |",
            "| ---: | ---: | ---: | --- | --- | --- |",
        ]
        for mapping, output in output_rows:
            lines.append(
                "| {} | {} | {} | {} | {} | {} |".format(
                    mapping.old.index if mapping.old else "",
                    mapping.new.index if mapping.new else "",
                    output.old_output_index,
                    _escape_table(output.output_type),
                    output.action,
                    _escape_table(
                        "; ".join(_REASON_TEXT.get(reason, reason) for reason in output.reasons)
                    ),
                )
            )

        if self.content_groups:
            lines += ["", "## Content-only candidates", ""]
            for group in self.content_groups:
                lines.append(
                    "- `{cell_type}` digest `{digest}`: old indices {old_indices}, "
                    "new indices {new_indices} -> {status}".format(
                        cell_type=group.get("cell_type"),
                        digest=str(group.get("source_digest", ""))[:23] + "...",
                        old_indices=group.get("old_indices"),
                        new_indices=group.get("new_indices"),
                        status=group.get("status"),
                    )
                )
        lines.append("")
        return "\n".join(lines)


def _escape_table(value: Any) -> str:
    text = "" if value is None else str(value)
    return text.replace("|", "\\|").replace("\n", " ")


def _format_id(cell_id: str | None) -> str:
    if cell_id is None:
        return "*(none)*"
    return "`" + _escape_table(cell_id) + "`"


def _content_groups(old: list[CellRef], new: list[CellRef]) -> list[dict[str, Any]]:
    old_groups: dict[tuple[str, str], list[CellRef]] = defaultdict(list)
    new_groups: dict[tuple[str, str], list[CellRef]] = defaultdict(list)
    for ref in old:
        old_groups[(ref.cell_type, ref.source_digest)].append(ref)
    for ref in new:
        new_groups[(ref.cell_type, ref.source_digest)].append(ref)

    groups = []
    for key in sorted(set(old_groups) & set(new_groups)):
        old_refs = old_groups[key]
        new_refs = new_groups[key]
        ambiguous = len(old_refs) > 1 or len(new_refs) > 1
        groups.append(
            {
                "cell_type": key[0],
                "source_digest": key[1],
                "old_indices": [ref.index for ref in old_refs],
                "new_indices": [ref.index for ref in new_refs],
                "status": "ambiguous" if ambiguous else "content_only",
                "reason": "ambiguous_identical_content"
                if ambiguous
                else "content_match_without_identity",
            }
        )
    return groups


def _match_notebooks(
    old_nb: Mapping[str, Any],
    new_nb: Mapping[str, Any],
    *,
    old_lineage: list[CellLineage] | None = None,
    new_lineage: list[CellLineage] | None = None,
) -> tuple[list[CellRef], list[CellRef], list[CellMapping], list[dict[str, Any]]]:
    old_refs = _make_refs(old_nb, old_lineage)
    new_refs = _make_refs(new_nb, new_lineage)

    used_old: set[int] = set()
    used_new: set[int] = set()
    mappings: list[CellMapping] = []

    # 1. Stable provenance identity.  Only unambiguous groups are used.
    old_by_identity = _group_by_identity(old_refs)
    new_by_identity = _group_by_identity(new_refs)
    for identity in sorted(set(old_by_identity) & set(new_by_identity)):
        old_group = old_by_identity[identity]
        new_group = new_by_identity[identity]
        if len(old_group) == 1 and len(new_group) == 1:
            old_ref = old_group[0]
            new_ref = new_group[0]
            if old_ref.index in used_old or new_ref.index in used_new:
                continue
            used_old.add(old_ref.index)
            used_new.add(new_ref.index)
            mappings.append(_mapping_for_match(old_ref, new_ref, "provenance"))

    # 2. Cell ids that are unique in both notebooks.
    old_by_id = {
        ref.cell_id: ref
        for ref in old_refs
        if ref.id_unique and ref.cell_id is not None and ref.index not in used_old
    }
    new_by_id = {
        ref.cell_id: ref
        for ref in new_refs
        if ref.id_unique and ref.cell_id is not None and ref.index not in used_new
    }
    for cell_id in sorted(set(old_by_id) & set(new_by_id)):
        old_ref = old_by_id[cell_id]
        new_ref = new_by_id[cell_id]
        if old_ref.index in used_old or new_ref.index in used_new:
            continue
        used_old.add(old_ref.index)
        used_new.add(new_ref.index)
        mappings.append(_mapping_for_match(old_ref, new_ref, "cell_id"))

    remaining_old = [ref for ref in old_refs if ref.index not in used_old]
    remaining_new = [ref for ref in new_refs if ref.index not in used_new]
    content_groups = _content_groups(remaining_old, remaining_new)

    ambiguous_keys = {
        (group["cell_type"], group["source_digest"])
        for group in content_groups
        if group["status"] == "ambiguous"
    }
    content_only_keys = {
        (group["cell_type"], group["source_digest"])
        for group in content_groups
        if group["status"] == "content_only"
    }

    for old_ref in remaining_old:
        key = (old_ref.cell_type, old_ref.source_digest)
        if key in ambiguous_keys:
            reason = "ambiguous_identical_content"
        elif key in content_only_keys:
            reason = "content_match_without_identity"
        else:
            reason = "no_matching_cell"
        mappings.append(_unmatched_old_mapping(old_ref, reason))

    for new_ref in remaining_new:
        key = (new_ref.cell_type, new_ref.source_digest)
        if key in ambiguous_keys:
            reason = "ambiguous_identical_content"
        elif key in content_only_keys:
            reason = "content_match_without_identity"
        else:
            reason = "no_matching_cell"
        mappings.append(_unmatched_new_mapping(new_ref, reason))

    # Keep old cells in old order, then new-only cells in new order.
    mappings.sort(
        key=lambda mapping: (
            mapping.old.index if mapping.old is not None else len(old_refs) + (
                mapping.new.index if mapping.new is not None else 0
            )
        )
    )
    return old_refs, new_refs, mappings, content_groups


def analyze_reuse(
    old_nb: Mapping[str, Any],
    new_nb: Mapping[str, Any],
    *,
    old_path: str | None = None,
    new_path: str | None = None,
    normalize: bool = True,
    relax_add_props: bool = False,
) -> ReuseReport:
    """Map old cells to new cells and decide which outputs may be reused.

    ``old_nb`` and ``new_nb`` should be unnormalized notebooks.  By default
    both are passed through :func:`normalize_with_lineage` first, so duplicate
    ids are repaired while their origin ids remain available to the mapping.
    """
    old_norm: NormalizationResult | None = None
    new_norm: NormalizationResult | None = None
    if normalize:
        old_norm = normalize_with_lineage(
            old_nb, relax_add_props=relax_add_props, annotate=False
        )
        new_norm = normalize_with_lineage(
            new_nb, relax_add_props=relax_add_props, annotate=False
        )
        old_source = old_norm.notebook
        new_source = new_norm.notebook
        old_lineage = old_norm.lineage
        new_lineage = new_norm.lineage
    else:
        old_source = from_dict(deepcopy(dict(old_nb)))
        new_source = from_dict(deepcopy(dict(new_nb)))
        old_lineage = None
        new_lineage = None

    old_refs, new_refs, mappings, content_groups = _match_notebooks(
        old_source,
        new_source,
        old_lineage=old_lineage,
        new_lineage=new_lineage,
    )
    return ReuseReport(
        old_refs=old_refs,
        new_refs=new_refs,
        mappings=mappings,
        content_groups=content_groups,
        old_path=old_path,
        new_path=new_path,
        old_normalization=old_norm,
        new_normalization=new_norm,
    )


map_cells = analyze_reuse


def apply_reuse(
    report: ReuseReport,
    old_nb: Mapping[str, Any],
    new_nb: Mapping[str, Any],
    *,
    clear_non_reused: bool = False,
) -> NotebookNode:
    """Return a copy of ``new_nb`` with retained outputs carried over.

    Only cells whose mapping status is ``retained`` contribute outputs.  Cells
    that were not matched, conflicted, or changed never claim an old output.
    Set ``clear_non_reused`` to clear output lists on code cells that were not
    retained (useful when the new notebook contains placeholders copied from
    the old one).
    """
    old_source = report.old_normalization.notebook if report.old_normalization else old_nb
    new_source = report.new_normalization.notebook if report.new_normalization else new_nb
    old_cells = list(old_source.get("cells", []))
    result = from_dict(deepcopy(dict(new_source)))
    new_cells = list(result.get("cells", []))

    for mapping in report.mappings:
        if mapping.new is None or mapping.new.index >= len(new_cells):
            continue
        new_cell = new_cells[mapping.new.index]
        if mapping.status == "retained" and mapping.old is not None:
            if mapping.old.index < len(old_cells):
                old_cell = old_cells[mapping.old.index]
                if old_cell.get("cell_type") == "code":
                    new_cell["outputs"] = deepcopy(list(old_cell.get("outputs", [])))
                    new_cell["execution_count"] = old_cell.get("execution_count")
        elif clear_non_reused and new_cell.get("cell_type") == "code":
            new_cell["outputs"] = []
            new_cell["execution_count"] = None
    return result


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m nbformat.provenance",
        description="Map cells between notebooks and report which stored outputs may be reused.",
    )
    parser.add_argument("old", help="old/source notebook (.ipynb)")
    parser.add_argument("new", help="new/target notebook (.ipynb)")
    parser.add_argument("--json", dest="json_path", help="write the JSON report here")
    parser.add_argument("--markdown", dest="markdown_path", help="write the Markdown report here")
    parser.add_argument(
        "--write-reused",
        dest="write_reused",
        help="write a copy of the new notebook with retained outputs carried over",
    )
    parser.add_argument(
        "--no-normalize",
        action="store_true",
        help="use notebooks as supplied instead of normalizing ids first",
    )
    parser.add_argument(
        "--relax-add-props",
        action="store_true",
        help="pass relax_add_props=True to normalization",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    old_nb = read_notebook(args.old)
    new_nb = read_notebook(args.new)
    report = analyze_reuse(
        old_nb,
        new_nb,
        old_path=args.old,
        new_path=args.new,
        normalize=not args.no_normalize,
        relax_add_props=args.relax_add_props,
    )

    if args.json_path:
        Path(args.json_path).write_text(report.to_json(), encoding="utf-8")
    if args.markdown_path:
        Path(args.markdown_path).write_text(report.to_markdown(), encoding="utf-8")
    if args.write_reused:
        reused = apply_reuse(report, old_nb, new_nb)
        write_notebook(reused, args.write_reused)

    summary = report.summary()
    sys.stdout.write(
        "retained cells={retained_cells} recompute cells={recompute_cells} "
        "rejected cells={rejected_cells} retained outputs={outputs_retained} "
        "recompute outputs={outputs_recompute} rejected outputs={outputs_rejected}\n".format(
            **summary
        )
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
