"""Core data model for CoNLL-U spot-check product assembly.

Scope identity is coordinate based: a document/paragraph marker is identified
by the source archive name, the ordinal of the sentence block that carries
the marker, and the marker line position inside that block.  Display ids
(``# newdoc id = D``) are only labels and may repeat across sources.
"""

from __future__ import annotations

import dataclasses
import hashlib
import typing as T

SCHEMA_LEDGER = "gsb-spotcheck-ledger/1"
SCHEMA_CACHE = "gsb-spotcheck-index-cache/1"
SCHEMA_PREFIX = "gsb-spotcheck-prefix/1"
SCHEMA_REPORT = "gsb-spotcheck-report/1"

NEWDOC = "newdoc"
NEWPAR = "newpar"
SCOPE_KINDS = (NEWDOC, NEWPAR)

ACTION_KEPT = "kept"
ACTION_INJECTED = "injected"
ACTION_REMOVED = "removed"


class SpotCheckError(Exception):
    """Base class for spot-check assembly errors."""


class UnresolvedRef(SpotCheckError):
    """A selection reference cannot be resolved to one source sentence."""

    def __init__(self, code: str, message: str, ref: T.Optional[dict] = None):
        super().__init__(message)
        self.code = code
        self.ref = ref or {}


class HandoffHalted(SpotCheckError):
    """A handoff cannot be applied without touching a frozen prefix."""

    def __init__(self, product_id: str, code: str, message: str, details: T.Optional[dict] = None):
        super().__init__(message)
        self.product_id = product_id
        self.code = code
        self.details = details or {}


@dataclasses.dataclass(frozen=True)
class MarkerKey:
    """Coordinate identity of one scope marker line in the source archive."""

    source: str
    sentence: int
    line: int

    def as_list(self) -> T.List[T.Any]:
        return [self.source, self.sentence, self.line]

    @staticmethod
    def from_list(value: T.Sequence[T.Any]) -> "MarkerKey":
        return MarkerKey(source=str(value[0]), sentence=int(value[1]), line=int(value[2]))

    def as_tuple(self) -> T.Tuple[str, int, int]:
        return (self.source, self.sentence, self.line)


@dataclasses.dataclass
class ScopeMarker:
    """One parsed ``# newdoc`` / ``# newpar`` comment line."""

    key: MarkerKey
    kind: str
    display: T.Optional[str]
    raw: str
    file_line: int

    def to_dict(self) -> dict:
        return {
            "key": self.key.as_list(),
            "kind": self.kind,
            "display": self.display,
            "raw": self.raw,
            "file_line": self.file_line,
        }

    @staticmethod
    def from_dict(data: dict) -> "ScopeMarker":
        return ScopeMarker(
            key=MarkerKey.from_list(data["key"]),
            kind=data["kind"],
            display=data.get("display"),
            raw=data["raw"],
            file_line=int(data["file_line"]),
        )


@dataclasses.dataclass
class ScopeState:
    """Effective document/paragraph anchors at (and after) a sentence."""

    doc: T.Optional[ScopeMarker] = None
    par: T.Optional[ScopeMarker] = None

    @property
    def doc_key(self) -> T.Optional[MarkerKey]:
        return self.doc.key if self.doc is not None else None

    @property
    def par_key(self) -> T.Optional[MarkerKey]:
        return self.par.key if self.par is not None else None

    def to_ref(self) -> dict:
        return {
            "doc": self.doc.to_dict() if self.doc is not None else None,
            "par": self.par.to_dict() if self.par is not None else None,
        }


@dataclasses.dataclass
class SourceSentence:
    """One indexed CoNLL-U sentence block in a source file."""

    source: str
    index: int
    lines: T.List[str]
    start_line: int
    end_line: int
    byte_start: int
    byte_end: int
    sent_id: T.Optional[str]
    markers: T.List[ScopeMarker]
    scope: ScopeState

    @property
    def block(self) -> str:
        return "\n".join(self.lines)

    @property
    def block_sha256(self) -> str:
        return hashlib.sha256(self.block.encode("utf-8")).hexdigest()

    def token_lines(self) -> T.List[str]:
        return [line for line in self.lines if not line.startswith("#")]

    def scope_dict(self) -> dict:
        return {
            "source": self.source,
            "sentence_index": self.index,
            "sent_id": self.sent_id,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
        }


@dataclasses.dataclass
class SelectionItem:
    """One review-sheet entry: an ordered reference to a source sentence."""

    source: str
    sentence_index: T.Optional[int] = None
    sent_id: T.Optional[str] = None
    note: T.Optional[str] = None

    @staticmethod
    def from_dict(data: dict) -> "SelectionItem":
        if "sentence_index" in data and data["sentence_index"] is not None:
            index = int(data["sentence_index"])
        elif "sentence" in data and data["sentence"] is not None:
            index = int(data["sentence"])
        elif "ordinal_1based" in data and data["ordinal_1based"] is not None:
            index = int(data["ordinal_1based"]) - 1
        else:
            index = None
        return SelectionItem(
            source=str(data["source"]),
            sentence_index=index,
            sent_id=data.get("sent_id"),
            note=data.get("note"),
        )

    def to_dict(self) -> dict:
        return {
            "source": self.source,
            "sentence_index": self.sentence_index,
            "sent_id": self.sent_id,
            **({"note": self.note} if self.note else {}),
        }


@dataclasses.dataclass
class PendingIssue:
    """A record of something that needs human verification (待核)."""

    code: str
    message: str
    product: T.Optional[str] = None
    position: T.Optional[int] = None
    ref: T.Optional[dict] = None
    details: T.Dict[str, T.Any] = dataclasses.field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "code": self.code,
            "message": self.message,
            "product": self.product,
            "position": self.position,
            "ref": self.ref,
            "details": self.details,
        }


@dataclasses.dataclass
class MarkerAction:
    """One scope-marker line decision while assembling an output block."""

    action: str
    kind: str
    display: T.Optional[str]
    raw: str
    anchor: MarkerKey
    reason: str
    target_line_index: T.Optional[int] = None
    source_line_index: T.Optional[int] = None

    def to_dict(self) -> dict:
        return {
            "action": self.action,
            "kind": self.kind,
            "display": self.display,
            "raw": self.raw,
            "anchor": self.anchor.as_list(),
            "reason": self.reason,
            "target_line_index": self.target_line_index,
            "source_line_index": self.source_line_index,
        }

    @staticmethod
    def from_dict(data: dict) -> "MarkerAction":
        return MarkerAction(
            action=data["action"],
            kind=data["kind"],
            display=data.get("display"),
            raw=data["raw"],
            anchor=MarkerKey.from_list(data["anchor"]),
            reason=data["reason"],
            target_line_index=data.get("target_line_index"),
            source_line_index=data.get("source_line_index"),
        )


@dataclasses.dataclass
class PositionPlan:
    """The fully resolved assembly plan for one output sentence."""

    position: int
    source_sentence: SourceSentence
    intended_scope: ScopeState
    emitted_lines: T.List[str]
    actions: T.List[MarkerAction]
    state_after: ScopeState
    issues: T.List[PendingIssue] = dataclasses.field(default_factory=list)

    @property
    def text(self) -> str:
        return "\n".join(self.emitted_lines)


@dataclasses.dataclass
class ProductBlock:
    position: int
    plan: PositionPlan

    @property
    def text(self) -> str:
        return self.plan.text


@dataclasses.dataclass
class LedgerEntry:
    position: int
    item: SelectionItem
    source: dict
    intended_scope: dict
    actions: T.List[MarkerAction]
    block_sha256: str
    issues: T.List[PendingIssue]

    def to_dict(self) -> dict:
        return {
            "position": self.position,
            "selection": self.item.to_dict(),
            "source_range": self.source,
            "intended_scope": self.intended_scope,
            "marker_actions": [action.to_dict() for action in self.actions],
            "block_sha256": self.block_sha256,
            "issues": [issue.to_dict() for issue in self.issues],
        }


@dataclasses.dataclass
class ProductBuild:
    product_id: str
    blocks: T.List[ProductBlock]
    ledger_entries: T.List[LedgerEntry]
    issues: T.List[PendingIssue]
    selection: T.List[SelectionItem]

    @property
    def text(self) -> str:
        return render_blocks([block.text for block in self.blocks])

    def ledger_dict(self, sources_meta: T.Optional[dict] = None) -> dict:
        selected = [item.to_dict() for item in self.selection]
        return {
            "schema": SCHEMA_LEDGER,
            "product": self.product_id,
            "sources": sources_meta or {},
            "selection": selected,
            "entries": [entry.to_dict() for entry in self.ledger_entries],
            "issues": [issue.to_dict() for issue in self.issues],
        }


def render_blocks(block_texts: T.Sequence[str]) -> str:
    """Render output blocks as a normal CoNLL-U stream (blank line separated)."""

    return "\n\n".join(block_texts) + "\n\n"


def selected_coordinate_set(selection: T.Sequence[SelectionItem]) -> T.Set[T.Tuple[str, int]]:
    return {(item.source, int(item.sentence_index)) for item in selection if item.sentence_index is not None}
