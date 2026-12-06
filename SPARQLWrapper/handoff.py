# -*- coding: utf-8 -*-

"""
Local handoff exit for SPARQL ``SELECT`` JSON results.

The module is built around the exact shape returned by
:meth:`SPARQLWrapper.Wrapper.QueryResult._convertJSON` (the same payload that
:class:`SPARQLWrapper.SmartWrapper.Bindings` decodes):

* ``head.vars`` gives the result column order;
* ``results.bindings`` is an ordered list of row occurrences (duplicates are
  real occurrences and are never collapsed);
* every cell is a dictionary with ``type`` (``uri``, ``literal``,
  ``typed-literal`` or ``bnode``), ``value`` and optional ``xml:lang`` and
  ``datatype``;
* a variable that is genuinely unbound (typically via ``OPTIONAL``) is absent
  from the binding dictionary.

A handoff bundle (:class:`HandoffDocument`) serializes sheets (one JSON
response per answer sheet) together with named receipts (:class:`Receipt`).
Blank node labels such as ``b0`` are only meaningful inside their own sheet
scope: two unrelated answer sheets may both contain ``b0`` and still denote
different objects. A cross-sheet correspondence is only computed when a named
receipt proves that an old handed-off sheet and a newly fetched continuation
belong to the same answer-sheet chain.

The reconciliation (:func:`reconcile`) turns the corroborating overlap rows
carried by such receipts into hard constraints on a one-to-one old-label to
new-label permutation. Every legal correspondence is enumerated; rows whose
cells resolve identically under every legal correspondence are reported as
confirmed rows first, while the specific original cells whose resolution
changes between correspondences carry one alternative per candidate mapping
for later review. Plain literals (including a plain string whose lexical form
is ``"b0"``) never participate in a blank-node identity mapping.

The bundle can be written to a local JSON file and read back later; an already
handed-off old version is replayed with its original blank-node numbering and
all original row occurrences.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Set, Tuple, Union

HANDOFF_FORMAT = "sparqlwrapper-handoff"
HANDOFF_VERSION = "1.0"

URI = "uri"
LITERAL = "literal"
TYPED_LITERAL = "typed-literal"
BNODE = "bnode"
UNBOUND = "unbound"

TERM_KINDS = (URI, LITERAL, TYPED_LITERAL, BNODE)

ROLE_OVERLAP = "overlap"
ROLE_CROSS_REF = "cross-ref"

STATUS_UNIQUE = "unique"
STATUS_AMBIGUOUS = "ambiguous"
STATUS_NO_SOLUTIONS = "no-solutions"
STATUS_UNLINKED = "unlinked"
STATUS_CONFLICT = "conflict"

CELL_CONFIRMED = "confirmed"
CELL_AMBIGUOUS = "ambiguous"
CELL_UNBOUND = "unbound"


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _as_json_dict(data: Any) -> Dict[str, Any]:
    if not isinstance(data, dict):
        raise TypeError("SPARQL JSON result must be a JSON object, got %r" % type(data))
    return data


def _load_json_object(source: Any) -> Dict[str, Any]:
    """Load a SPARQL JSON payload from a dict, JSON text, path or file-like."""
    if isinstance(source, dict):
        return _as_json_dict(source)
    if hasattr(source, "read"):
        return _as_json_dict(json.loads(source.read()))
    if isinstance(source, (bytes, bytearray)):
        return _as_json_dict(json.loads(bytes(source).decode("utf-8")))
    if isinstance(source, os.PathLike):
        with open(source, "r", encoding="utf-8") as handle:
            return _as_json_dict(json.load(handle))
    if isinstance(source, str):
        if os.path.exists(source):
            with open(source, "r", encoding="utf-8") as handle:
                return _as_json_dict(json.load(handle))
        return _as_json_dict(json.loads(source))
    raise TypeError("unsupported JSON source: %r" % type(source))


class Term(object):
    """A normalized RDF term cell.

    The attribute vocabulary mirrors
    :class:`SPARQLWrapper.SmartWrapper.Value`: ``kind`` holds the SPARQL JSON
    ``type`` (one of :data:`URI`, :data:`LITERAL`, :data:`TYPED_LITERAL` or
    :data:`BNODE`), ``lang`` comes from ``xml:lang`` and ``datatype`` from the
    ``datatype`` key.
    """

    def __init__(
        self,
        variable: str,
        kind: str,
        value: str,
        lang: Optional[str] = None,
        datatype: Optional[str] = None,
    ) -> None:
        self.variable = variable
        self.kind = kind
        self.value = value
        self.lang = lang
        self.datatype = datatype

    @classmethod
    def from_binding(cls, variable: str, binding: Dict[str, Any]) -> "Term":
        """Build a term from one SPARQL JSON binding cell."""
        if not isinstance(binding, dict) or "type" not in binding or "value" not in binding:
            raise ValueError("invalid SPARQL JSON binding for variable %r: %r" % (variable, binding))
        return cls(
            variable=variable,
            kind=str(binding["type"]),
            value=str(binding["value"]),
            lang=binding.get("xml:lang"),
            datatype=binding.get("datatype"),
        )

    @classmethod
    def from_cell_doc(cls, doc: Dict[str, Any], variable: Optional[str] = None) -> "Term":
        """Build a term from a serialized handoff cell document."""
        return cls(
            variable=variable if variable is not None else str(doc.get("variable", "")),
            kind=str(doc["type"]),
            value=str(doc["value"]),
            lang=doc.get("xml:lang"),
            datatype=doc.get("datatype"),
        )

    def to_cell_doc(self) -> Dict[str, Any]:
        """Serialize as a bound handoff cell document."""
        doc: Dict[str, Any] = {"bound": True, "type": self.kind, "value": self.value}
        if self.lang is not None:
            doc["xml:lang"] = self.lang
        if self.datatype is not None:
            doc["datatype"] = self.datatype
        return doc

    def binding_shape(self) -> Dict[str, Any]:
        """Return the original SPARQL JSON binding-cell dictionary."""
        doc: Dict[str, Any] = {"type": self.kind, "value": self.value}
        if self.lang is not None:
            doc["xml:lang"] = self.lang
        if self.datatype is not None:
            doc["datatype"] = self.datatype
        return doc

    @property
    def is_bnode(self) -> bool:
        return self.kind == BNODE

    def same_term(self, other: "Term") -> bool:
        """Full RDF term equality including language tag and datatype."""
        return (
            self.kind == other.kind
            and self.value == other.value
            and self.lang == other.lang
            and self.datatype == other.datatype
        )

    def __repr__(self) -> str:
        if self.kind == LITERAL and self.lang is not None:
            return "Term(%s:%r@%s)" % (self.kind, self.value, self.lang)
        if self.kind == TYPED_LITERAL and self.datatype is not None:
            return "Term(%s:%r^^<%s>)" % (self.kind, self.value, self.datatype)
        return "Term(%s:%r)" % (self.kind, self.value)

    def __eq__(self, other: Any) -> bool:
        if not isinstance(other, Term):
            return NotImplemented
        return self.variable == other.variable and self.same_term(other)

    def __hash__(self) -> int:
        return hash((self.kind, self.value, self.lang, self.datatype))


def unbound_cell_doc(variable: str) -> Dict[str, Any]:
    """Serialize a cell whose variable was genuinely not bound."""
    return {"bound": False, "type": UNBOUND, "variable": variable}


class Row(object):
    """One actual result row occurrence.

    ``cells`` is aligned positionally with :attr:`Sheet.vars`; a ``None``
    entry means the variable was absent from that binding (genuinely unbound),
    which is distinct from a bound empty literal such as ``""``.
    """

    def __init__(self, index: int, cells: List[Optional[Term]]) -> None:
        self.index = index
        self.cells = cells

    def to_doc(self, variables: Sequence[str]) -> Dict[str, Any]:
        cell_docs: List[Dict[str, Any]] = []
        for position, term in enumerate(self.cells):
            if term is None:
                cell_docs.append(unbound_cell_doc(variables[position]))
            else:
                cell_docs.append(term.to_cell_doc())
        return {"row": self.index, "cells": cell_docs}

    @classmethod
    def from_doc(cls, doc: Dict[str, Any]) -> "Row":
        cells: List[Optional[Term]] = []
        for cell_doc in doc["cells"]:
            if cell_doc.get("bound") is False or cell_doc.get("type") == UNBOUND:
                cells.append(None)
            else:
                cells.append(Term.from_cell_doc(cell_doc))
        return cls(int(doc["row"]), cells)

    def __repr__(self) -> str:
        return "Row(index=%r, cells=%r)" % (self.index, self.cells)


class Sheet(object):
    """One SPARQL SELECT JSON response treated as an isolated answer sheet.

    The ``sheet_id`` is the identity scope of every blank node label in the
    sheet: two sheets with the same label ``b0`` hold unrelated objects until
    a named receipt links them as a continuation chain.
    """

    def __init__(
        self,
        sheet_id: str,
        variables: Sequence[str],
        rows: Sequence[Row],
        source: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.sheet_id = sheet_id
        self.vars: List[str] = list(variables)
        self.rows: List[Row] = list(rows)
        self.source: Dict[str, Any] = dict(source or {"kind": "inline"})
        self._var_positions: Dict[str, int] = {name: position for position, name in enumerate(self.vars)}

    @classmethod
    def from_json(cls, payload: Any, sheet_id: Optional[str] = None, source_name: Optional[str] = None) -> "Sheet":
        """Build a sheet from a SPARQL SELECT JSON dict (or a SmartWrapper
        :class:`~SPARQLWrapper.SmartWrapper.Bindings` / ``QueryResult``)."""
        if hasattr(payload, "fullResult"):
            payload = payload.fullResult
        elif hasattr(payload, "_convertJSON"):
            payload = payload._convertJSON()
        if not isinstance(payload, dict):
            raise TypeError("a SPARQL SELECT JSON object is required, got %r" % type(payload))

        head = payload.get("head") or {}
        variables = [str(name) for name in (head.get("vars") or [])]
        bindings = (payload.get("results") or {}).get("bindings") or []

        rows: List[Row] = []
        for row_index, binding in enumerate(bindings):
            cells: List[Optional[Term]] = []
            for variable in variables:
                cell_binding = binding.get(variable) if isinstance(binding, dict) else None
                if cell_binding is None:
                    cells.append(None)
                else:
                    cells.append(Term.from_binding(variable, cell_binding))
            rows.append(Row(row_index, cells))

        resolved_id = sheet_id or source_name or "sheet-1"
        source = {"kind": "sparql-json", "name": source_name or sheet_id or "inline"}
        return cls(resolved_id, variables, rows, source)

    @classmethod
    def from_doc(cls, doc: Dict[str, Any]) -> "Sheet":
        variables = [str(name) for name in doc["vars"]]
        rows = [Row.from_doc(row_doc) for row_doc in doc["rows"]]
        return cls(str(doc["sheet_id"]), variables, rows, doc.get("source") or {"kind": "handoff"})

    def to_doc(self) -> Dict[str, Any]:
        return {
            "sheet_id": self.sheet_id,
            "source": self.source,
            "vars": list(self.vars),
            "rows": [row.to_doc(self.vars) for row in self.rows],
            "bnode_labels": self.bnode_labels(),
        }

    def position_of(self, variable: str) -> int:
        return self._var_positions[variable]

    def cell(self, row_index: int, variable: str) -> Optional[Term]:
        """Return the term at ``(row_index, variable)`` or ``None`` when the
        variable is genuinely unbound in that occurrence."""
        return self.rows[row_index].cells[self._var_positions[variable]]

    def bnode_labels(self) -> List[str]:
        """Blank-node labels in first-occurrence order (the original numbering
        as emitted by the endpoint)."""
        labels: List[str] = []
        seen = set()
        for row in self.rows:
            for term in row.cells:
                if term is not None and term.is_bnode and term.value not in seen:
                    seen.add(term.value)
                    labels.append(term.value)
        return labels

    def bnode_set(self) -> Set[str]:
        return set(self.bnode_labels())

    def iter_bnode_occurrences(self) -> Iterator[Dict[str, Any]]:
        for row in self.rows:
            for position, term in enumerate(row.cells):
                if term is not None and term.is_bnode:
                    yield {
                        "sheet_id": self.sheet_id,
                        "source": self.source.get("name"),
                        "row": row.index,
                        "variable": self.vars[position],
                        "label": term.value,
                    }

    def iter_term_occurrences(self) -> Iterator[Dict[str, Any]]:
        for row in self.rows:
            for position, term in enumerate(row.cells):
                if term is None:
                    yield {
                        "sheet_id": self.sheet_id,
                        "source": self.source.get("name"),
                        "row": row.index,
                        "variable": self.vars[position],
                        "bound": False,
                        "term": None,
                    }
                else:
                    yield {
                        "sheet_id": self.sheet_id,
                        "source": self.source.get("name"),
                        "row": row.index,
                        "variable": self.vars[position],
                        "bound": True,
                        "term": term.to_cell_doc(),
                    }

    def __repr__(self) -> str:
        return "Sheet(sheet_id=%r, vars=%r, rows=%d)" % (self.sheet_id, self.vars, len(self.rows))


class RowLink(object):
    """A named correspondence between one old row occurrence and one new row
    occurrence, carried by a :class:`Receipt`."""

    def __init__(
        self,
        old_row: int,
        new_row: int,
        role: str = ROLE_OVERLAP,
        receipt_id: Optional[str] = None,
        evidence: Optional[str] = None,
    ) -> None:
        self.old_row = int(old_row)
        self.new_row = int(new_row)
        self.role = role
        self.receipt_id = receipt_id
        self.evidence = evidence

    def to_dict(self) -> Dict[str, Any]:
        doc: Dict[str, Any] = {
            "old_row": self.old_row,
            "new_row": self.new_row,
            "role": self.role,
        }
        if self.receipt_id is not None:
            doc["receipt_id"] = self.receipt_id
        if self.evidence is not None:
            doc["evidence"] = self.evidence
        return doc

    @classmethod
    def from_dict(cls, doc: Dict[str, Any]) -> "RowLink":
        return cls(
            old_row=doc["old_row"],
            new_row=doc["new_row"],
            role=doc.get("role", ROLE_OVERLAP),
            receipt_id=doc.get("receipt_id"),
            evidence=doc.get("evidence"),
        )

    def __repr__(self) -> str:
        return "RowLink(old_row=%d, new_row=%d, role=%r)" % (self.old_row, self.new_row, self.role)


class Receipt(object):
    """A named receipt proving that two sheets are the same answer-sheet
    continuation.

    The receipt carries the corroborating overlap row links (and optionally
    later cross-reference links). A cross-sheet blank-node mapping is only
    considered for sheets connected by at least one receipt.
    """

    def __init__(
        self,
        receipt_id: str,
        old_sheet_id: str,
        new_sheet_id: str,
        links: Optional[Sequence[RowLink]] = None,
        title: Optional[str] = None,
        note: Optional[str] = None,
    ) -> None:
        self.receipt_id = receipt_id
        self.old_sheet_id = old_sheet_id
        self.new_sheet_id = new_sheet_id
        self.links: List[RowLink] = list(links or [])
        self.title = title
        self.note = note
        for link in self.links:
            if link.receipt_id is None:
                link.receipt_id = receipt_id

    @property
    def overlap_links(self) -> List[RowLink]:
        return [link for link in self.links if link.role == ROLE_OVERLAP]

    @property
    def cross_ref_links(self) -> List[RowLink]:
        return [link for link in self.links if link.role == ROLE_CROSS_REF]

    def to_dict(self) -> Dict[str, Any]:
        doc: Dict[str, Any] = {
            "receipt_id": self.receipt_id,
            "old_sheet_id": self.old_sheet_id,
            "new_sheet_id": self.new_sheet_id,
            "links": [link.to_dict() for link in self.links],
        }
        if self.title is not None:
            doc["title"] = self.title
        if self.note is not None:
            doc["note"] = self.note
        return doc

    @classmethod
    def from_dict(cls, doc: Dict[str, Any]) -> "Receipt":
        return cls(
            receipt_id=str(doc["receipt_id"]),
            old_sheet_id=str(doc["old_sheet_id"]),
            new_sheet_id=str(doc["new_sheet_id"]),
            links=[RowLink.from_dict(link_doc) for link_doc in doc.get("links", [])],
            title=doc.get("title"),
            note=doc.get("note"),
        )

    def __repr__(self) -> str:
        return "Receipt(%r: %s -> %s, links=%d)" % (
            self.receipt_id,
            self.old_sheet_id,
            self.new_sheet_id,
            len(self.links),
        )


def receipts_from_data(data: Any) -> List[Receipt]:
    """Parse receipts from a list, a single receipt dict, or an envelope with
    a ``receipts`` list."""
    if isinstance(data, Receipt):
        return [data]
    if isinstance(data, list):
        return [Receipt.from_dict(item) for item in data]
    if isinstance(data, dict):
        if "receipts" in data:
            return receipts_from_data(data["receipts"])
        if "receipt_id" in data:
            return [Receipt.from_dict(data)]
    raise TypeError("cannot parse receipts from %r" % type(data))


class HandoffDocument(object):
    """A local handoff bundle: ordered sheets plus named continuation
    receipts. This is the durable export/import unit of the handoff exit."""

    def __init__(
        self,
        sheets: Optional[Sequence[Sheet]] = None,
        receipts: Optional[Sequence[Receipt]] = None,
        generated_at: Optional[str] = None,
        format: str = HANDOFF_FORMAT,
        version: str = HANDOFF_VERSION,
    ) -> None:
        self.format = format
        self.version = version
        self.generated_at = generated_at or _now_iso()
        self.sheets: List[Sheet] = list(sheets or [])
        self.receipts: List[Receipt] = list(receipts or [])

    def sheet(self, sheet_id: str) -> Sheet:
        for sheet in self.sheets:
            if sheet.sheet_id == sheet_id:
                return sheet
        raise KeyError("unknown sheet_id: %r" % sheet_id)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "format": self.format,
            "version": self.version,
            "generated_at": self.generated_at,
            "sheets": [sheet.to_doc() for sheet in self.sheets],
            "receipts": [receipt.to_dict() for receipt in self.receipts],
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    def write(self, path: Union[str, os.PathLike[str]]) -> None:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(self.to_json())

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "HandoffDocument":
        if not isinstance(data, dict):
            raise TypeError("handoff document must be a JSON object, got %r" % type(data))
        sheets = [Sheet.from_doc(sheet_doc) for sheet_doc in data.get("sheets", [])]
        receipts = [Receipt.from_dict(receipt_doc) for receipt_doc in data.get("receipts", [])]
        return cls(
            sheets=sheets,
            receipts=receipts,
            generated_at=data.get("generated_at"),
            format=data.get("format", HANDOFF_FORMAT),
            version=data.get("version", HANDOFF_VERSION),
        )

    @classmethod
    def from_json(cls, text: str) -> "HandoffDocument":
        return cls.from_dict(json.loads(text))

    @classmethod
    def read(cls, source: Any) -> "HandoffDocument":
        """Read a handoff bundle from a :class:`HandoffDocument`, a dict, a
        JSON string, a path or a file-like object."""
        if isinstance(source, HandoffDocument):
            return source
        if isinstance(source, dict):
            return cls.from_dict(source)
        if hasattr(source, "read"):
            return cls.from_json(source.read())
        if isinstance(source, (bytes, bytearray)):
            return cls.from_json(bytes(source).decode("utf-8"))
        if isinstance(source, os.PathLike):
            with open(source, "r", encoding="utf-8") as handle:
                return cls.from_json(handle.read())
        if isinstance(source, str):
            if os.path.exists(source):
                with open(source, "r", encoding="utf-8") as handle:
                    return cls.from_json(handle.read())
            return cls.from_json(source)
        raise TypeError("unsupported handoff source: %r" % type(source))


def export_handoff(
    sheets: Union[Sheet, Sequence[Sheet]],
    receipts: Optional[Sequence[Receipt]] = None,
    path: Optional[Union[str, os.PathLike[str]]] = None,
    generated_at: Optional[str] = None,
) -> HandoffDocument:
    """Build a handoff bundle from one or more sheets and optional receipts,
    and optionally write it to ``path`` as UTF-8 JSON."""
    if isinstance(sheets, Sheet):
        sheet_list: List[Sheet] = [sheets]
    else:
        sheet_list = list(sheets)
    document = HandoffDocument(sheet_list, list(receipts or []), generated_at=generated_at)
    if path is not None:
        document.write(path)
    return document


def load_handoff(source: Any) -> HandoffDocument:
    """Read a previously exported handoff bundle, preserving original blank
    node numbering and every row occurrence."""
    return HandoffDocument.read(source)


def sheet_from_json(
    source: Any,
    sheet_id: Optional[str] = None,
    source_name: Optional[str] = None,
) -> Sheet:
    """Import one SPARQL SELECT JSON response (file path, JSON text, dict or
    SmartWrapper result) as a :class:`Sheet`."""
    payload = _load_json_object(source) if not hasattr(source, "fullResult") and not hasattr(source, "_convertJSON") else source
    return Sheet.from_json(payload, sheet_id=sheet_id, source_name=source_name)


class CandidateMapping(object):
    """One legal old-label -> new-label one-to-one correspondence."""

    def __init__(self, index: int, mapping: Dict[str, str]) -> None:
        self.index = index
        self.mapping: Dict[str, str] = dict(mapping)

    @property
    def inverse(self) -> Dict[str, str]:
        return {new_label: old_label for old_label, new_label in self.mapping.items()}

    def to_dict(self) -> Dict[str, Any]:
        return {"index": self.index, "mapping": dict(sorted(self.mapping.items()))}

    def __repr__(self) -> str:
        return "CandidateMapping(index=%d, mapping=%r)" % (self.index, self.mapping)


class CellAnalysis(object):
    """Reconciliation result for one original cell of the old sheet."""

    def __init__(
        self,
        row: int,
        variable: str,
        status: str,
        term: Optional[Term],
        resolution: Optional[Dict[str, Any]] = None,
        alternatives: Optional[List[Dict[str, Any]]] = None,
        candidate_indices: Optional[List[int]] = None,
    ) -> None:
        self.row = row
        self.variable = variable
        self.status = status
        self.term = term
        self.resolution = resolution
        self.alternatives = alternatives or []
        self.candidate_indices = candidate_indices or []

    @classmethod
    def unbound(cls, row: int, variable: str) -> "CellAnalysis":
        return cls(row, variable, CELL_UNBOUND, None)

    @classmethod
    def confirmed(cls, row: int, variable: str, term: Term, resolution: Optional[Dict[str, Any]]) -> "CellAnalysis":
        return cls(row, variable, CELL_CONFIRMED, term, resolution=resolution)

    @classmethod
    def ambiguous(
        cls,
        row: int,
        variable: str,
        term: Term,
        alternatives: List[Dict[str, Any]],
    ) -> "CellAnalysis":
        return cls(row, variable, CELL_AMBIGUOUS, term, alternatives=alternatives)

    def to_dict(self) -> Dict[str, Any]:
        doc: Dict[str, Any] = {
            "row": self.row,
            "variable": self.variable,
            "status": self.status,
            "original": self.term.to_cell_doc() if self.term is not None else unbound_cell_doc(self.variable),
        }
        if self.resolution is not None:
            doc["resolution"] = self.resolution
        if self.alternatives:
            doc["alternatives"] = self.alternatives
        if self.candidate_indices:
            doc["candidate_indices"] = self.candidate_indices
        return doc


class RowAnalysis(object):
    """Reconciliation result for one original row occurrence, in occurrence
    order (duplicate rows stay separate)."""

    def __init__(self, row: int, cells: List[CellAnalysis]) -> None:
        self.row = row
        self.cells = cells

    @property
    def is_confirmed(self) -> bool:
        return all(cell.status in (CELL_CONFIRMED, CELL_UNBOUND) for cell in self.cells)

    @property
    def ambiguous_cells(self) -> List[CellAnalysis]:
        return [cell for cell in self.cells if cell.status == CELL_AMBIGUOUS]

    def to_dict(self) -> Dict[str, Any]:
        return {"row": self.row, "confirmed": self.is_confirmed, "cells": [cell.to_dict() for cell in self.cells]}


class ConstraintRecord(object):
    """A comparison constraint extracted from a receipt row link."""

    def __init__(self, kind: str, evidence: Dict[str, Any], detail: Dict[str, Any]) -> None:
        self.kind = kind
        self.evidence = evidence
        self.detail = detail

    def to_dict(self) -> Dict[str, Any]:
        return {"kind": self.kind, "evidence": self.evidence, "detail": self.detail}


class ReconciliationReport(object):
    """Outcome of reconciling one old sheet with one continuation sheet."""

    def __init__(
        self,
        old_sheet_id: str,
        new_sheet_id: str,
        linked: bool,
        status: str,
        receipt_ids: Sequence[str],
        candidates: Optional[List[CandidateMapping]] = None,
        rows: Optional[List[RowAnalysis]] = None,
        constraints: Optional[List[ConstraintRecord]] = None,
        conflicts: Optional[List[Dict[str, Any]]] = None,
        warnings: Optional[List[str]] = None,
        truncated: bool = False,
        bijection: bool = True,
    ) -> None:
        self.old_sheet_id = old_sheet_id
        self.new_sheet_id = new_sheet_id
        self.linked = linked
        self.status = status
        self.receipt_ids: List[str] = list(receipt_ids)
        self.candidates: List[CandidateMapping] = candidates or []
        self.rows: List[RowAnalysis] = rows or []
        self.constraints: List[ConstraintRecord] = constraints or []
        self.conflicts: List[Dict[str, Any]] = conflicts or []
        self.warnings: List[str] = warnings or []
        self.truncated = truncated
        self.bijection = bijection

    @property
    def unique_candidate(self) -> Optional[CandidateMapping]:
        if self.status == STATUS_UNIQUE and len(self.candidates) == 1:
            return self.candidates[0]
        return None

    def confirmed_rows(self) -> List[RowAnalysis]:
        return [row for row in self.rows if row.is_confirmed]

    def ambiguous_cells(self) -> List[CellAnalysis]:
        return [cell for row in self.rows for cell in row.ambiguous_cells]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "old_sheet_id": self.old_sheet_id,
            "new_sheet_id": self.new_sheet_id,
            "linked": self.linked,
            "status": self.status,
            "receipt_ids": list(self.receipt_ids),
            "bijection": self.bijection,
            "truncated": self.truncated,
            "candidate_count": len(self.candidates),
            "candidates": [candidate.to_dict() for candidate in self.candidates],
            "confirmed_rows": [row.to_dict() for row in self.confirmed_rows()],
            "rows": [row.to_dict() for row in self.rows],
            "ambiguous_cells": [cell.to_dict() for cell in self.ambiguous_cells()],
            "constraints": [constraint.to_dict() for constraint in self.constraints],
            "conflicts": list(self.conflicts),
            "warnings": list(self.warnings),
        }

    def report_text(self) -> str:
        lines = [
            "Handoff reconciliation: %s -> %s" % (self.old_sheet_id, self.new_sheet_id),
            "  status: %s" % self.status,
            "  receipts: %s" % (", ".join(self.receipt_ids) if self.receipt_ids else "(none)"),
            "  legal correspondences: %d%s" % (len(self.candidates), " (truncated)" if self.truncated else ""),
            "  confirmed row occurrences: %d / %d" % (len(self.confirmed_rows()), len(self.rows)),
            "  ambiguous original cells: %d" % len(self.ambiguous_cells()),
            "  conflicts: %d" % len(self.conflicts),
        ]
        for candidate in self.candidates:
            lines.append("  candidate #%d: %s" % (candidate.index, " ".join("%s->%s" % item for item in sorted(candidate.mapping.items()))))
        for cell in self.ambiguous_cells():
            alternatives = ", ".join("%s@c%s" % (alt.get("new_label"), alt.get("candidate")) for alt in cell.alternatives)
            lines.append(
                "  ambiguous %s row %d var %s (%s): %s"
                % (self.old_sheet_id, cell.row, cell.variable, cell.term.value if cell.term else "?", alternatives)
            )
        for conflict in self.conflicts:
            lines.append("  conflict: %s" % conflict.get("reason"))
        return "\n".join(lines)


def _enumerate_bijections(
    old_labels: Sequence[str],
    new_labels: Sequence[str],
    equalities: Sequence[Tuple[str, str]],
    max_solutions: int,
) -> Tuple[List[Dict[str, str]], List[str]]:
    """Enumerate one-to-one old-label -> new-label maps satisfying equalities.

    With equal label-set cardinalities the maps are permutations (bijections);
    otherwise they are injective maps. Equality collisions are reported as
    errors instead of being silently ignored.
    """
    errors: List[str] = []
    forced: Dict[str, str] = {}
    for old_label, new_label in equalities:
        if old_label in forced and forced[old_label] != new_label:
            errors.append("contradictory constraints for old blank node %r: %r vs %r" % (old_label, forced[old_label], new_label))
        forced[old_label] = new_label
    forced_images = list(forced.values())
    if len(set(forced_images)) != len(forced_images):
        errors.append("constraints violate one-to-one correspondence: %r" % forced)
    if errors:
        return [], errors

    solutions: List[Dict[str, str]] = []
    assigned: Dict[str, str] = dict(forced)
    used_new = set(forced_images)
    free_old = [label for label in old_labels if label not in assigned]
    free_new = [label for label in new_labels if label not in used_new]

    if len(free_old) > len(free_new):
        return [], ["more old blank nodes (%d) than new labels (%d); one-to-one mapping impossible" % (len(old_labels), len(new_labels))]

    def backtrack(position: int) -> None:
        if len(solutions) >= max_solutions:
            return
        if position == len(free_old):
            solutions.append(dict(assigned))
            return
        old_label = free_old[position]
        for new_label in free_new:
            if new_label in used_new:
                continue
            assigned[old_label] = new_label
            used_new.add(new_label)
            backtrack(position + 1)
            used_new.discard(new_label)
            del assigned[old_label]
            if len(solutions) >= max_solutions:
                return

    backtrack(0)
    return solutions, errors


def reconcile(
    old_sheet: Sheet,
    new_sheet: Sheet,
    receipts: Optional[Sequence[Receipt]] = None,
    receipt_ids: Optional[Sequence[str]] = None,
    max_solutions: int = 10000,
) -> ReconciliationReport:
    """Reconcile an old handed-off sheet with a newly fetched continuation.

    Only receipts that name both sheets as ``old_sheet_id``/``new_sheet_id``
    are used. Without such a named receipt the sheets stay in unrelated scopes
    and the report is ``unlinked``; blank-node labels are never matched across
    unrelated sheets merely because their label text is equal.
    """
    receipt_list = list(receipts or [])
    wanted = set(receipt_ids) if receipt_ids is not None else None
    selected: List[Receipt] = []
    for receipt in receipt_list:
        if receipt.old_sheet_id == old_sheet.sheet_id and receipt.new_sheet_id == new_sheet.sheet_id:
            if wanted is None or receipt.receipt_id in wanted:
                selected.append(receipt)

    if not selected:
        return ReconciliationReport(
            old_sheet_id=old_sheet.sheet_id,
            new_sheet_id=new_sheet.sheet_id,
            linked=False,
            status=STATUS_UNLINKED,
            receipt_ids=[],
            warnings=["no named receipt links %r and %r; their blank-node scopes stay unrelated" % (old_sheet.sheet_id, new_sheet.sheet_id)],
            bijection=len(old_sheet.bnode_labels()) == len(new_sheet.bnode_labels()),
        )

    constraints: List[ConstraintRecord] = []
    conflicts: List[Dict[str, Any]] = []
    warnings: List[str] = []
    equalities: List[Tuple[str, str]] = []

    old_vars = set(old_sheet.vars)
    new_vars = set(new_sheet.vars)
    if old_vars != new_vars:
        warnings.append(
            "variable sets differ: only common/old columns are aligned (old-only=%s, new-only=%s)"
            % (sorted(old_vars - new_vars), sorted(new_vars - old_vars))
        )

    for receipt in selected:
        for link in receipt.links:
            evidence = {
                "receipt_id": receipt.receipt_id,
                "role": link.role,
                "old_row": link.old_row,
                "new_row": link.new_row,
                "evidence": link.evidence,
            }
            if not (0 <= link.old_row < len(old_sheet.rows)):
                conflicts.append(dict(evidence, reason="old row index out of range: %d" % link.old_row))
                continue
            if not (0 <= link.new_row < len(new_sheet.rows)):
                conflicts.append(dict(evidence, reason="new row index out of range: %d" % link.new_row))
                continue

            for variable in old_sheet.vars:
                cell_evidence = dict(evidence, variable=variable)
                if variable not in new_sheet._var_positions:
                    conflicts.append(dict(cell_evidence, reason="variable absent from new sheet column order"))
                    continue
                old_term = old_sheet.cell(link.old_row, variable)
                new_term = new_sheet.cell(link.new_row, variable)

                if old_term is None and new_term is None:
                    constraints.append(ConstraintRecord("unbound-match", cell_evidence, {}))
                    continue
                if old_term is None or new_term is None:
                    conflicts.append(
                        {
                            **cell_evidence,
                            "reason": "unbound status differs across the corroborating row pair",
                            "old": None if old_term is None else old_term.to_cell_doc(),
                            "new": None if new_term is None else new_term.to_cell_doc(),
                        }
                    )
                    continue

                if old_term.is_bnode and new_term.is_bnode:
                    equalities.append((old_term.value, new_term.value))
                    constraints.append(
                        ConstraintRecord(
                            BNODE,
                            cell_evidence,
                            {"old_label": old_term.value, "new_label": new_term.value},
                        )
                    )
                elif old_term.is_bnode or new_term.is_bnode:
                    conflicts.append(
                        {
                            **cell_evidence,
                            "reason": "blank node cannot share an identity mapping with a literal/URI cell",
                            "old": old_term.to_cell_doc(),
                            "new": new_term.to_cell_doc(),
                        }
                    )
                elif old_term.same_term(new_term):
                    constraints.append(
                        ConstraintRecord(
                            "term-match",
                            cell_evidence,
                            {"value": old_term.to_cell_doc()},
                        )
                    )
                else:
                    conflicts.append(
                        {
                            **cell_evidence,
                            "reason": "concrete term differs in the corroborating row pair",
                            "old": old_term.to_cell_doc(),
                            "new": new_term.to_cell_doc(),
                        }
                    )

    old_labels = old_sheet.bnode_labels()
    new_labels = new_sheet.bnode_labels()
    bijection = len(old_labels) == len(new_labels)
    solutions, solver_errors = _enumerate_bijections(old_labels, new_labels, equalities, max_solutions)
    for error in solver_errors:
        conflicts.append({"reason": error})

    truncated = len(solutions) >= max_solutions and len(solutions) > 0
    candidates = [CandidateMapping(index, mapping) for index, mapping in enumerate(solutions)]

    rows_analysis: List[RowAnalysis] = []
    for old_row in old_sheet.rows:
        cell_analyses: List[CellAnalysis] = []
        for position, variable in enumerate(old_sheet.vars):
            term = old_row.cells[position]
            if term is None:
                cell_analyses.append(CellAnalysis.unbound(old_row.index, variable))
                continue
            if not term.is_bnode:
                cell_analyses.append(
                    CellAnalysis.confirmed(
                        old_row.index,
                        variable,
                        term,
                        {"scope": old_sheet.sheet_id, "cell": term.to_cell_doc()},
                    )
                )
                continue

            resolutions = [(candidate.index, candidate.mapping.get(term.value)) for candidate in candidates]
            distinct_new_labels = sorted({new_label for _, new_label in resolutions if new_label is not None})
            if not candidates or len(distinct_new_labels) > 1:
                alternatives = [
                    {
                        "candidate": candidate_index,
                        "new_sheet_id": new_sheet.sheet_id,
                        "new_label": new_label,
                    }
                    for candidate_index, new_label in resolutions
                ]
                cell_analyses.append(CellAnalysis.ambiguous(old_row.index, variable, term, alternatives))
            else:
                resolved_label = distinct_new_labels[0]
                cell_analyses.append(
                    CellAnalysis.confirmed(
                        old_row.index,
                        variable,
                        term,
                        {
                            "scope": new_sheet.sheet_id,
                            "type": BNODE,
                            "value": resolved_label,
                            "coordinated": "%s:%s~%s:%s" % (old_sheet.sheet_id, term.value, new_sheet.sheet_id, resolved_label),
                        },
                    )
                )
                cell_analyses[-1].candidate_indices = [candidate.index for candidate in candidates]
        rows_analysis.append(RowAnalysis(old_row.index, cell_analyses))

    if conflicts:
        status = STATUS_CONFLICT
    elif not candidates:
        status = STATUS_NO_SOLUTIONS
    elif len(candidates) == 1:
        status = STATUS_UNIQUE
    else:
        status = STATUS_AMBIGUOUS

    return ReconciliationReport(
        old_sheet_id=old_sheet.sheet_id,
        new_sheet_id=new_sheet.sheet_id,
        linked=True,
        status=status,
        receipt_ids=[receipt.receipt_id for receipt in selected],
        candidates=candidates,
        rows=rows_analysis,
        constraints=constraints,
        conflicts=conflicts,
        warnings=warnings,
        truncated=truncated,
        bijection=bijection,
    )


class LinkEvaluation(object):
    """Result of checking one receipt row link against one candidate mapping."""

    def __init__(self, link: RowLink, satisfied: bool, checks: List[Dict[str, Any]]) -> None:
        self.link = link
        self.satisfied = satisfied
        self.checks = checks

    def to_dict(self) -> Dict[str, Any]:
        return {
            "link": self.link.to_dict(),
            "satisfied": self.satisfied,
            "checks": self.checks,
        }


def evaluate_link(
    mapping: Union[CandidateMapping, Dict[str, str]],
    old_sheet: Sheet,
    new_sheet: Sheet,
    link: RowLink,
) -> LinkEvaluation:
    """Check whether a candidate correspondence satisfies a row link.

    Every aligned variable is checked: bnode cells must follow the mapping on
    both (or all) variables at once, non-bnode terms must be exactly equal and
    unbound status must agree. This is the conjunctive two-variable
    cross-reference test used to pick between otherwise legal correspondences.
    """
    candidate_map = mapping.mapping if isinstance(mapping, CandidateMapping) else mapping
    checks: List[Dict[str, Any]] = []
    satisfied = True

    if not (0 <= link.old_row < len(old_sheet.rows)) or not (0 <= link.new_row < len(new_sheet.rows)):
        return LinkEvaluation(link, False, [{"reason": "row index out of range"}])

    for variable in old_sheet.vars:
        if variable not in new_sheet._var_positions:
            checks.append({"variable": variable, "ok": False, "reason": "variable absent from new sheet"})
            satisfied = False
            continue
        old_term = old_sheet.cell(link.old_row, variable)
        new_term = new_sheet.cell(link.new_row, variable)
        check: Dict[str, Any] = {"variable": variable}

        if old_term is None and new_term is None:
            check.update({"kind": UNBOUND, "ok": True})
        elif old_term is None or new_term is None:
            check.update({"ok": False, "reason": "unbound mismatch"})
            satisfied = False
        elif old_term.is_bnode and new_term.is_bnode:
            mapped_label = candidate_map.get(old_term.value)
            ok = mapped_label == new_term.value
            check.update(
                {
                    "kind": BNODE,
                    "old_label": old_term.value,
                    "mapped_new_label": mapped_label,
                    "new_label": new_term.value,
                    "ok": ok,
                }
            )
            satisfied = satisfied and ok
        elif old_term.is_bnode or new_term.is_bnode:
            check.update({"ok": False, "reason": "bnode/literal boundary"})
            satisfied = False
        else:
            ok = old_term.same_term(new_term)
            check.update({"kind": old_term.kind, "old": old_term.to_cell_doc(), "new": new_term.to_cell_doc(), "ok": ok})
            satisfied = satisfied and ok
        checks.append(check)

    return LinkEvaluation(link, satisfied, checks)


def collect_bnode_provenance(sheets: Iterable[Sheet]) -> List[Dict[str, Any]]:
    """Coordinates of every blank-node occurrence: sheet scope, source name,
    row occurrence index, variable and original label."""
    occurrences: List[Dict[str, Any]] = []
    for sheet in sheets:
        occurrences.extend(sheet.iter_bnode_occurrences())
    return occurrences


def collect_datatype_provenance(sheets: Iterable[Sheet]) -> List[Dict[str, Any]]:
    """Coordinates of every typed-literal cell, including datatype URIs from
    domains that no receipt has linked."""
    occurrences: List[Dict[str, Any]] = []
    for sheet in sheets:
        for occurrence in sheet.iter_term_occurrences():
            term_doc = occurrence.get("term")
            if occurrence.get("bound") and term_doc and term_doc.get("type") == TYPED_LITERAL:
                occurrences.append(
                    {
                        "sheet_id": occurrence["sheet_id"],
                        "source": occurrence["source"],
                        "row": occurrence["row"],
                        "variable": occurrence["variable"],
                        "value": term_doc.get("value"),
                        "datatype": term_doc.get("datatype"),
                    }
                )
    return occurrences


class DocumentAnalysis(object):
    """Scope-aware analysis of a whole handoff bundle."""

    def __init__(
        self,
        document: HandoffDocument,
        reports: Sequence[ReconciliationReport],
        unlinked_sheets: Sequence[Sheet],
    ) -> None:
        self.document = document
        self.reports: List[ReconciliationReport] = list(reports)
        self.unlinked_sheets: List[Sheet] = list(unlinked_sheets)

    def to_dict(self) -> Dict[str, Any]:
        linked_ids = set()
        for receipt in self.document.receipts:
            linked_ids.add(receipt.old_sheet_id)
            linked_ids.add(receipt.new_sheet_id)
        return {
            "format": self.document.format,
            "version": self.document.version,
            "sheets": [
                {
                    "sheet_id": sheet.sheet_id,
                    "source": sheet.source,
                    "vars": list(sheet.vars),
                    "row_count": len(sheet.rows),
                    "bnode_labels": sheet.bnode_labels(),
                    "linked_by_receipt": sheet.sheet_id in linked_ids,
                }
                for sheet in self.document.sheets
            ],
            "unlinked_sheets": [sheet.sheet_id for sheet in self.unlinked_sheets],
            "bnode_provenance": collect_bnode_provenance(self.document.sheets),
            "datatype_provenance": collect_datatype_provenance(self.document.sheets),
            "reconciliations": [report.to_dict() for report in self.reports],
        }


def analyze_document(document: HandoffDocument) -> DocumentAnalysis:
    """Reconcile every receipt-linked sheet pair and list sheets that no
    receipt connects (independent scopes / unknown domains)."""
    pair_ids: List[Tuple[str, str]] = []
    for receipt in document.receipts:
        pair = (receipt.old_sheet_id, receipt.new_sheet_id)
        if pair not in pair_ids:
            pair_ids.append(pair)

    reports: List[ReconciliationReport] = []
    linked_ids = set()
    for old_id, new_id in pair_ids:
        linked_ids.add(old_id)
        linked_ids.add(new_id)
        reports.append(reconcile(document.sheet(old_id), document.sheet(new_id), document.receipts))

    unlinked = [sheet for sheet in document.sheets if sheet.sheet_id not in linked_ids]
    return DocumentAnalysis(document, reports, unlinked)


def compare_with_bindings(sheet: Sheet, bindings: Any) -> List[Dict[str, Any]]:
    """Compare a normalized :class:`Sheet` against a SmartWrapper
    :class:`~SPARQLWrapper.SmartWrapper.Bindings` result (or its
    ``bindings`` list).

    Returns a list of mismatch records; an empty list means the handoff export
    reproduces SmartWrapper's actual ``type``/``value``/``lang``/``datatype``
    for every cell, including the absence of genuinely unbound variables.
    """
    smart_rows = getattr(bindings, "bindings", bindings)
    mismatches: List[Dict[str, Any]] = []

    for row_index, row in enumerate(sheet.rows):
        smart_row = smart_rows[row_index] if row_index < len(smart_rows) else {}
        for position, variable in enumerate(sheet.vars):
            term = row.cells[position]
            smart_value = smart_row.get(variable) if isinstance(smart_row, dict) else None

            if term is None:
                if smart_value is not None:
                    mismatches.append(
                        {
                            "row": row_index,
                            "variable": variable,
                            "reason": "handoff marks unbound but SmartWrapper has a Value",
                        }
                    )
                continue
            if smart_value is None:
                mismatches.append(
                    {
                        "row": row_index,
                        "variable": variable,
                        "reason": "SmartWrapper has no Value while handoff is bound",
                        "handoff": term.to_cell_doc(),
                    }
                )
                continue

            comparisons = (
                ("type", "kind"),
                ("value", "value"),
                ("lang", "lang"),
                ("datatype", "datatype"),
            )
            for smart_attr, term_attr in comparisons:
                smart_attribute = getattr(smart_value, smart_attr, None)
                term_attribute = getattr(term, term_attr)
                if smart_attribute != term_attribute:
                    mismatches.append(
                        {
                            "row": row_index,
                            "variable": variable,
                            "attribute": smart_attr,
                            "smartwrapper": smart_attribute,
                            "handoff": term_attribute,
                        }
                    )
    return mismatches


class Handoff(object):
    """Convenience facade for the local handoff exit."""

    @staticmethod
    def sheet(source: Any, sheet_id: Optional[str] = None, source_name: Optional[str] = None) -> Sheet:
        return sheet_from_json(source, sheet_id=sheet_id, source_name=source_name)

    @staticmethod
    def export(
        sheets: Union[Sheet, Sequence[Sheet]],
        receipts: Optional[Sequence[Receipt]] = None,
        path: Optional[Union[str, os.PathLike[str]]] = None,
    ) -> HandoffDocument:
        return export_handoff(sheets, receipts=receipts, path=path)

    @staticmethod
    def read(source: Any) -> HandoffDocument:
        return load_handoff(source)

    @staticmethod
    def reconcile(
        old_sheet: Sheet,
        new_sheet: Sheet,
        receipts: Optional[Sequence[Receipt]] = None,
        receipt_ids: Optional[Sequence[str]] = None,
    ) -> ReconciliationReport:
        return reconcile(old_sheet, new_sheet, receipts=receipts, receipt_ids=receipt_ids)

    @staticmethod
    def analyze(document: HandoffDocument) -> DocumentAnalysis:
        return analyze_document(document)

    @staticmethod
    def compare_smart(sheet: Sheet, bindings: Any) -> List[Dict[str, Any]]:
        return compare_with_bindings(sheet, bindings)


HandoffExporter = Handoff
handoff_export = export_handoff
handoff_import = load_handoff


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m SPARQLWrapper.handoff",
        description="Local handoff export and blank-node reconciliation for SPARQL SELECT JSON.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    export_parser = subparsers.add_parser("export", help="Export SPARQL SELECT JSON files into a handoff bundle.")
    export_parser.add_argument(
        "--sheet",
        action="append",
        required=True,
        metavar="ID=PATH",
        help="A sheet id and the path to its SPARQL SELECT JSON file; repeat for several sheets.",
    )
    export_parser.add_argument("--receipts", help="Optional JSON file containing named receipts.")
    export_parser.add_argument("-o", "--output", required=True, help="Destination handoff JSON file.")

    reconcile_parser = subparsers.add_parser("reconcile", help="Reconcile two sheets in a handoff bundle.")
    reconcile_parser.add_argument("--handoff", required=True, help="Path to a handoff bundle JSON file.")
    reconcile_parser.add_argument("--old", required=True, help="Old handed-off sheet id.")
    reconcile_parser.add_argument("--new", required=True, help="New continuation sheet id.")
    reconcile_parser.add_argument("--receipt", action="append", default=None, help="Limit to a receipt id; repeatable.")
    reconcile_parser.add_argument("--out", help="Optional path for the JSON reconciliation report.")

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "export":
            sheets: List[Sheet] = []
            for specification in args.sheet:
                if "=" not in specification:
                    parser.error("--sheet expects ID=PATH, got %r" % specification)
                sheet_id, path = specification.split("=", 1)
                sheets.append(sheet_from_json(path, sheet_id=sheet_id, source_name=os.path.basename(path)))
            receipts = receipts_from_data(_load_json_object(args.receipts)) if args.receipts else []
            document = export_handoff(sheets, receipts=receipts, path=args.output)
            print(
                "handoff exported: %d sheet(s), %d receipt(s) -> %s"
                % (len(document.sheets), len(document.receipts), args.output)
            )
            return 0

        document = load_handoff(args.handoff)
        report = reconcile(document.sheet(args.old), document.sheet(args.new), document.receipts, receipt_ids=args.receipt)
        if args.out:
            with open(args.out, "w", encoding="utf-8") as handle:
                json.dump(report.to_dict(), handle, ensure_ascii=False, indent=2)
        print(report.report_text())
        if args.out:
            print("reconciliation report written -> %s" % args.out)
        return 0
    except (OSError, KeyError, ValueError, json.JSONDecodeError) as exc:
        print("handoff error: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
