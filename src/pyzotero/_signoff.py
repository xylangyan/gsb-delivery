"""Local sign-off checks for a purchase order's candidate conditions.

A purchase order names the citations that must survive a move from an old
Zotero library to a target library. The old library files citations at the
top level, and its saved search matched a citation when any attachment below
it carried a tag (``测绘`` by default). The target library's candidate
condition, ``tag is 已编目`` by default, looks only at the citation itself.

A required citation blocks sign-off only when the old search matched it and
the target condition did not select it. This module decides that question
from retained evidence, without contacting either library:

* item exports, including attachment coverage;
* count receipts for citation-key sets whose attachments are not fully
  inspected (multiple matching attachments still count as one citation);
* answers to individual citation keys in the current batch.

Every export, receipt and answer carries the server, library type, library
number and export batch that produced it. Evidence from another batch or
library is never used to close the order.

Purchase orders may add conditional requirements: if a main citation was
matched, one supplement is required; if it was not, another is. The planner
asks the cheapest worst-case sequence of citation-key questions that closes
the order within the order's quota.

The module is offline and deterministic.
"""

from __future__ import annotations

import itertools
import json
from collections import defaultdict
from dataclasses import dataclass, field
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Literal

__all__ = [
    "Answer",
    "Attachment",
    "BranchClause",
    "CitationRecord",
    "Export",
    "PurchaseOrder",
    "Receipt",
    "Scope",
    "SignOffCheck",
    "SignOffConflict",
    "SignOffInputError",
    "SignOffResult",
    "check_sign_off",
    "format_result",
    "result_json",
]

OLD_SEARCH_TAG = "测绘"
TARGET_CONDITION_TAG = "已编目"
_INF = 10**9

Verdict = Literal["signable", "blocked", "pending"]
Fact = bool | None


class SignOffInputError(ValueError):
    """Raised when evidence or a purchase order is malformed."""


def _text(value: Any, what: str, *, optional: bool = False) -> str:
    if optional and value is None:
        return ""
    if not isinstance(value, str) or not value.strip():
        msg = f"{what} must be a non-empty string"
        raise SignOffInputError(msg)
    return value.strip()


def _bool(value: Any, what: str) -> bool:
    if not isinstance(value, bool):
        msg = f"{what} must be a boolean"
        raise SignOffInputError(msg)
    return value


def _int(value: Any, what: str, *, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        msg = f"{what} must be an integer"
        raise SignOffInputError(msg)
    if minimum is not None and value < minimum:
        msg = f"{what} must be at least {minimum}"
        raise SignOffInputError(msg)
    return value


def _tags(value: Any, what: str) -> tuple[str, ...]:
    """Normalise tags, accepting Zotero's ``{"tag": "..."}`` objects."""
    if value is None:
        return ()
    if isinstance(value, str):
        return (_text(value, what),)
    if not isinstance(value, Sequence):
        msg = f"{what} must be a sequence of strings"
        raise SignOffInputError(msg)
    names: list[str] = []
    for entry in value:
        name = _pick(entry, "tag", "name") if isinstance(entry, Mapping) else entry
        names.append(_text(name, what))
    return tuple(names)


def _keys(value: Any, what: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str) or not isinstance(value, Sequence):
        msg = f"{what} must be a sequence of citation keys"
        raise SignOffInputError(msg)
    return tuple(_text(key, what) for key in value)


def _pick(raw: Mapping[str, Any], *names: str, default: Any = None) -> Any:
    for name in names:
        if name in raw:
            return raw[name]
    return default


@dataclass(frozen=True)
class Scope:
    """The server, library and export batch that evidence belongs to."""

    server: str
    library_type: str
    library_id: str
    batch: str

    def __post_init__(self) -> None:
        for name in ("server", "library_type", "library_id", "batch"):
            _text(getattr(self, name), f"Scope.{name}")

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Scope:
        """Build a scope from JSON-like data."""
        return cls(
            server=_text(_pick(raw, "server", "server_id"), "scope server"),
            library_type=_text(
                _pick(raw, "library_type", "type", "libraryType"),
                "scope library_type",
            ),
            library_id=_text(
                _pick(raw, "library_id", "id", "libraryID"), "scope library_id"
            ),
            batch=_text(_pick(raw, "batch", "export_batch", "batch_id"), "scope batch"),
        )

    def as_dict(self) -> dict[str, str]:
        """Return the scope as a JSON-ready mapping."""
        return {
            "server": self.server,
            "library_type": self.library_type,
            "library_id": self.library_id,
            "batch": self.batch,
        }


@dataclass(frozen=True)
class Attachment:
    """One attachment below a citation in the old library."""

    key: str
    tags: tuple[str, ...] = ()
    inspected: bool = True

    def __post_init__(self) -> None:
        _text(self.key, "attachment key")

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Attachment:
        """Build an attachment from JSON-like data."""
        key = _text(_pick(raw, "key", "attachment_key"), "attachment key")
        return cls(
            key=key,
            tags=_tags(raw.get("tags"), f"tags of attachment {key}"),
            inspected=_bool(raw.get("inspected", True), f"inspected of {key}"),
        )


@dataclass(frozen=True)
class CitationRecord:
    """What one export says about one citation.

    ``attachments_complete`` says whether the export lists every attachment
    below the citation. When it is false and no inspected attachment carries
    the old-search tag, the old-search result stays unknown.
    """

    key: str
    scope: Scope
    target_tags: tuple[str, ...] = ()
    attachments: tuple[Attachment, ...] = ()
    attachments_complete: bool = False
    in_old_library: bool = True
    in_target_library: bool = True

    def __post_init__(self) -> None:
        _text(self.key, "citation key")

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> CitationRecord:
        """Build a citation record from JSON-like data."""
        key = _text(_pick(raw, "key", "citation_key"), "citation key")
        scope_raw = raw.get("scope")
        if not isinstance(scope_raw, Mapping):
            msg = f"Citation {key!r} has no scope"
            raise SignOffInputError(msg)
        attachments_raw = raw.get("attachments") or ()
        if isinstance(attachments_raw, Mapping) or not isinstance(
            attachments_raw, Sequence
        ):
            msg = f"Citation {key!r} attachments must be a sequence"
            raise SignOffInputError(msg)
        attachments: list[Attachment] = []
        for item in attachments_raw:
            if not isinstance(item, Mapping):
                msg = f"Each attachment of {key!r} must be a mapping"
                raise SignOffInputError(msg)
            attachments.append(Attachment.from_dict(item))
        return cls(
            key=key,
            scope=Scope.from_dict(scope_raw),
            target_tags=_tags(
                _pick(raw, "target_tags", "tags", "citation_tags"),
                f"target_tags of {key}",
            ),
            attachments=tuple(attachments),
            attachments_complete=_bool(
                _pick(
                    raw,
                    "attachments_complete",
                    "complete",
                    "attachments_checked",
                )
                or False,
                f"attachments_complete of {key}",
            ),
            in_old_library=_bool(
                raw.get("in_old_library", True), f"in_old_library of {key}"
            ),
            in_target_library=_bool(
                raw.get("in_target_library", True), f"in_target_library of {key}"
            ),
        )


@dataclass(frozen=True)
class Export:
    """One item export, tied to the scope that produced it.

    ``role`` is ``"old"`` for an old-library export (attachments), ``"target"``
    for a target-library export (citation tags), or ``"both"`` when one
    export supplies both. When it is None, the scope decides: an export that
    matches the old scope supplies old evidence, one that matches the target
    scope supplies target evidence, and a single-scope order uses both.
    """

    scope: Scope
    citations: tuple[CitationRecord, ...] = ()
    role: str | None = None
    id: str | None = None

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Export:
        """Build an export from JSON-like data."""
        scope_raw = raw.get("scope")
        if not isinstance(scope_raw, Mapping):
            msg = "Export has no scope"
            raise SignOffInputError(msg)
        scope = Scope.from_dict(scope_raw)
        citations_raw = _pick(raw, "citations", "items", "records", default=())
        if isinstance(citations_raw, Mapping) or not isinstance(
            citations_raw, Sequence
        ):
            msg = "Export citations must be a sequence"
            raise SignOffInputError(msg)
        citations: list[CitationRecord] = []
        for item in citations_raw:
            if not isinstance(item, Mapping):
                msg = "Each exported citation must be a mapping"
                raise SignOffInputError(msg)
            # A raw Zotero item carries its fields under ``data``.
            source = item
            if isinstance(item.get("data"), Mapping):
                source = {
                    **item["data"],
                    **{k: v for k, v in item.items() if k != "data"},
                }
            entry = (
                source if "scope" in source else {**source, "scope": scope.as_dict()}
            )
            citation = CitationRecord.from_dict(entry)
            if citation.scope != scope:
                msg = (
                    f"Citation {citation.key!r} has scope "
                    f"{citation.scope.as_dict()}, but its export has "
                    f"{scope.as_dict()}"
                )
                raise SignOffInputError(msg)
            citations.append(citation)
        role = raw.get("role") or raw.get("library_role")
        if role is not None and role not in ("old", "target", "both"):
            msg = "Export role must be 'old', 'target' or 'both'"
            raise SignOffInputError(msg)
        return cls(
            scope=scope,
            citations=tuple(citations),
            role=role,
            id=raw.get("id") or raw.get("label"),
        )


@dataclass(frozen=True)
class Receipt:
    """A count receipt for a set of citation keys.

    ``hits`` is the number of distinct citations among ``keys`` that the old
    search matched. Several matching attachments below one citation still
    count as one hit.
    """

    keys: frozenset[str]
    hits: int
    scope: Scope
    id: str | None = None

    def __post_init__(self) -> None:
        _int(self.hits, "Receipt hits", minimum=0)
        if self.hits > len(self.keys):
            msg = (
                f"Receipt hits ({self.hits}) must be between 0 and the number "
                f"of keys ({len(self.keys)})"
            )
            raise SignOffInputError(msg)
        for key in self.keys:
            _text(key, "receipt key")

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Receipt:
        """Build a receipt from JSON-like data."""
        keys = _pick(raw, "keys", "citation_keys", "key_set")
        if isinstance(keys, str) or not isinstance(keys, Sequence):
            msg = "Receipt keys must be a sequence of citation keys"
            raise SignOffInputError(msg)
        scope_raw = raw.get("scope")
        if not isinstance(scope_raw, Mapping):
            msg = "Receipt has no scope"
            raise SignOffInputError(msg)
        return cls(
            keys=frozenset(_keys(keys, "receipt key")),
            hits=_int(
                _pick(raw, "hits", "hit_count", "count", "matched"),
                "Receipt hits",
                minimum=0,
            ),
            scope=Scope.from_dict(scope_raw),
            id=raw.get("id") or raw.get("label"),
        )


@dataclass(frozen=True)
class Answer:
    """A librarian's answer about one citation key in the current batch.

    The answer says only whether the old search matched that one citation.
    """

    key: str
    hit: bool
    scope: Scope
    id: str | None = None

    def __post_init__(self) -> None:
        _text(self.key, "answer key")
        _bool(self.hit, "Answer hit")

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Answer:
        """Build an answer from JSON-like data."""
        scope_raw = raw.get("scope")
        if not isinstance(scope_raw, Mapping):
            msg = "Answer has no scope"
            raise SignOffInputError(msg)
        return cls(
            key=_text(_pick(raw, "key", "citation_key"), "answer key"),
            hit=_bool(_pick(raw, "hit", "matched", "old_hit"), "Answer hit"),
            scope=Scope.from_dict(scope_raw),
            id=raw.get("id") or raw.get("label"),
        )


@dataclass(frozen=True)
class BranchClause:
    """A conditional requirement in a purchase order.

    If the old search matched ``main``, ``if_hit`` becomes required;
    otherwise ``if_miss`` does.
    """

    main: str
    if_hit: str
    if_miss: str

    def __post_init__(self) -> None:
        for name in ("main", "if_hit", "if_miss"):
            _text(getattr(self, name), f"branch {name}")

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> BranchClause:
        """Build a branch clause from JSON-like data."""
        return cls(
            main=_text(_pick(raw, "main", "if_main", "main_key"), "branch main"),
            if_hit=_text(_pick(raw, "if_hit", "when_hit", "hit_key"), "branch if_hit"),
            if_miss=_text(
                _pick(raw, "if_miss", "when_miss", "miss_key"), "branch if_miss"
            ),
        )


@dataclass
class PurchaseOrder:
    """What must survive the migration, and how much checking is allowed.

    ``required`` lists the citation keys that the order must keep. Branches
    add conditional required keys. ``checkable`` lists the keys that the
    librarian may answer one at a time. ``quota`` is the number of such
    answers allowed for this order; None means no stated limit.
    """

    required: tuple[str, ...] = ()
    branches: tuple[BranchClause, ...] = ()
    checkable: tuple[str, ...] = ()
    quota: int | None = None
    old_tag: str = OLD_SEARCH_TAG
    target_tag: str = TARGET_CONDITION_TAG
    old_scope: Scope | None = None
    target_scope: Scope | None = None
    scope: Scope | None = None
    id: str | None = None

    def __post_init__(self) -> None:
        self.required = tuple(
            dict.fromkeys(_text(key, "required key") for key in self.required)
        )
        self.checkable = tuple(
            dict.fromkeys(_text(key, "checkable key") for key in self.checkable)
        )
        if self.quota is not None:
            _int(self.quota, "PurchaseOrder quota", minimum=0)
        _text(self.old_tag, "purchase order old_tag")
        _text(self.target_tag, "purchase order target_tag")
        for name in ("old_scope", "target_scope", "scope"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, Scope):
                msg = f"PurchaseOrder {name} must be a Scope"
                raise SignOffInputError(msg)
        # ``scope`` is the shorthand for one library that supplies both roles.
        if self.scope is not None and self.old_scope is None:
            self.old_scope = self.scope
        if self.scope is not None and self.target_scope is None:
            self.target_scope = self.scope

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> PurchaseOrder:
        """Build a purchase order from JSON-like data."""
        scope_raw = raw.get("scope")
        old_raw = _pick(raw, "old_scope", "source_scope")
        target_raw = _pick(raw, "target_scope", "destination_scope")
        branches_raw = _pick(raw, "branches", "clauses", "branch_clauses", default=())
        if isinstance(branches_raw, Mapping) or not isinstance(branches_raw, Sequence):
            msg = "PurchaseOrder branches must be a sequence"
            raise SignOffInputError(msg)
        return cls(
            required=_keys(
                _pick(raw, "required", "required_keys", "must_keep"),
                "required key",
            ),
            branches=tuple(BranchClause.from_dict(item) for item in branches_raw),
            checkable=_keys(
                _pick(raw, "checkable", "checkable_keys", "askable", "allowed"),
                "checkable key",
            ),
            quota=_pick(raw, "quota", "limit", "budget", "allowance"),
            old_tag=_text(
                _pick(raw, "old_tag", "old_search_tag", default=OLD_SEARCH_TAG),
                "purchase order old_tag",
            ),
            target_tag=_text(
                _pick(
                    raw,
                    "target_tag",
                    "target_condition_tag",
                    default=TARGET_CONDITION_TAG,
                ),
                "purchase order target_tag",
            ),
            old_scope=Scope.from_dict(old_raw) if old_raw else None,
            target_scope=Scope.from_dict(target_raw) if target_raw else None,
            scope=Scope.from_dict(scope_raw) if scope_raw else None,
            id=raw.get("id") or raw.get("label"),
        )


@dataclass
class SignOffConflict:
    """Evidence that cannot all be true at once."""

    kind: str
    keys: tuple[str, ...]
    detail: str
    materials: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        """Return the conflict as a JSON-ready mapping."""
        return {
            "kind": self.kind,
            "keys": list(self.keys),
            "detail": self.detail,
            "materials": list(self.materials),
        }


@dataclass
class SignOffResult:
    """The outcome of checking one purchase order."""

    verdict: Verdict
    next_key: str | None
    remaining_quota: int | None
    required: tuple[str, ...]
    statuses: dict[str, dict[str, str]]
    blockers: tuple[str, ...]
    conflicts: tuple[SignOffConflict, ...] = ()
    can_guarantee: bool = False
    worst_case_questions: int | None = None
    possible_blockers: tuple[str, ...] = ()
    pending_keys: tuple[str, ...] = ()
    answered_keys: tuple[str, ...] = ()
    ignored_evidence: tuple[str, ...] = ()
    closing_answers: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()

    @property
    def signable(self) -> bool:
        """Return whether the order can be signed now."""
        return self.verdict == "signable"

    @property
    def blocked(self) -> bool:
        """Return whether the order is blocked now."""
        return self.verdict == "blocked"

    @property
    def pending(self) -> bool:
        """Return whether the order still needs checking."""
        return self.verdict == "pending"

    def as_dict(self) -> dict[str, Any]:
        """Return the result as a JSON-ready mapping."""
        return {
            "verdict": self.verdict,
            "next_key": self.next_key,
            "remaining_quota": self.remaining_quota,
            "required": list(self.required),
            "statuses": self.statuses,
            "blockers": list(self.blockers),
            "possible_blockers": list(self.possible_blockers),
            "pending_keys": list(self.pending_keys),
            "answered_keys": list(self.answered_keys),
            "conflicts": [conflict.as_dict() for conflict in self.conflicts],
            "can_guarantee": self.can_guarantee,
            "worst_case_questions": self.worst_case_questions,
            "ignored_evidence": list(self.ignored_evidence),
            "closing_answers": list(self.closing_answers),
            "notes": list(self.notes),
        }

    def to_dict(self) -> dict[str, Any]:
        """Alias for :meth:`as_dict`."""
        return self.as_dict()


@dataclass(frozen=True)
class _Constraint:
    keys: frozenset[str]
    hits: int
    material: str


@dataclass(frozen=True)
class _Case:
    mains: Mapping[str, bool]
    required: tuple[str, ...]
    no_block_possible: bool
    block_possible: bool
    certain_blockers: tuple[str, ...]


@dataclass
class SignOffCheck:
    """All evidence for one purchase order, and the solver over it.

    Build it with :meth:`from_dict`, or pass an ``order`` and add evidence
    with :meth:`add_export`, :meth:`add_receipt` and :meth:`add_answer`.
    :meth:`resolve` may be called after every answer.
    """

    order: PurchaseOrder
    exports: list[Export] = field(default_factory=list)
    receipts: list[Receipt] = field(default_factory=list)
    answers: list[Answer] = field(default_factory=list)
    _old_facts: dict[str, bool] = field(default_factory=dict, init=False)
    _new_facts: dict[str, bool] = field(default_factory=dict, init=False)
    _constraints: list[_Constraint] = field(default_factory=list, init=False)
    _answer_keys: dict[str, bool] = field(default_factory=dict, init=False)
    _fact_sources: dict[tuple[int, str], str] = field(default_factory=dict, init=False)
    _conflicts: list[SignOffConflict] = field(default_factory=list, init=False)
    _ignored: list[str] = field(default_factory=list, init=False)
    _last_unknown_target_block: bool = field(default=False, init=False)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> SignOffCheck:
        """Build a check from a JSON-like mapping."""
        order_raw = raw.get("order")
        if not isinstance(order_raw, Mapping):
            msg = "Input has no purchase order"
            raise SignOffInputError(msg)
        check = cls(order=PurchaseOrder.from_dict(order_raw))
        for item in raw.get("exports") or ():
            if not isinstance(item, Mapping):
                msg = "Each export must be a mapping"
                raise SignOffInputError(msg)
            check.add_export(Export.from_dict(item))
        for item in raw.get("receipts") or ():
            if not isinstance(item, Mapping):
                msg = "Each receipt must be a mapping"
                raise SignOffInputError(msg)
            check.add_receipt(Receipt.from_dict(item))
        for item in raw.get("answers") or ():
            if not isinstance(item, Mapping):
                msg = "Each answer must be a mapping"
                raise SignOffInputError(msg)
            check.add_answer(Answer.from_dict(item))
        return check

    def _export_roles(self, export: Export) -> set[str]:
        roles: set[str] = set()
        if export.role in ("old", "both") and (
            self.order.old_scope is None or export.scope == self.order.old_scope
        ):
            roles.add("old")
        if export.role in ("target", "both") and (
            self.order.target_scope is None or export.scope == self.order.target_scope
        ):
            roles.add("target")
        if export.role is not None:
            return roles
        if self.order.old_scope is None or export.scope == self.order.old_scope:
            roles.add("old")
        if self.order.target_scope is None or export.scope == self.order.target_scope:
            roles.add("target")
        return roles

    def _citation_roles(self, citation: CitationRecord) -> set[str]:
        roles: set[str] = set()
        if self.order.old_scope is None or citation.scope == self.order.old_scope:
            roles.add("old")
        if self.order.target_scope is None or citation.scope == self.order.target_scope:
            roles.add("target")
        return roles

    def _old_scope(self) -> Scope | None:
        """Return the scope that old-search evidence must carry."""
        return self.order.old_scope or self.order.scope

    def _receipt_in_scope(self, scope: Scope) -> bool:
        """Return whether a count receipt can describe the old search."""
        return self._old_scope() is None or scope == self._old_scope()

    def _scope_note(self, kind: str, ident: str | None, scope: Scope) -> str:
        name = ident or kind
        return (
            f"{name} from {scope.server}/{scope.library_type}/"
            f"{scope.library_id}/batch {scope.batch} was ignored"
        )

    def add_export(self, export: Export) -> None:
        """Add an item export. An export from another scope is ignored."""
        roles = self._export_roles(export)
        if not roles:
            self._ignored.append(self._scope_note("export", export.id, export.scope))
            return
        self.exports.append(export)
        for citation in export.citations:
            self._absorb_citation(citation, export.id, roles)

    def add_citation(self, citation: CitationRecord) -> None:
        """Add one citation record directly."""
        roles = self._citation_roles(citation)
        if not roles:
            self._ignored.append(
                self._scope_note("citation", citation.key, citation.scope)
            )
            return
        self._absorb_citation(citation, citation.key, roles)

    def add_receipt(self, receipt: Receipt) -> None:
        """Add a count receipt. A receipt from another scope is ignored.

        Receipts carry old-search counts, so they belong to the old scope.
        A receipt from the target library cannot establish an old hit.
        """
        if not self._receipt_in_scope(receipt.scope):
            self._ignored.append(self._scope_note("receipt", receipt.id, receipt.scope))
            return
        self.receipts.append(receipt)
        material = f"receipt {receipt.id or len(self.receipts)}"
        self._constraints.append(
            _Constraint(keys=receipt.keys, hits=receipt.hits, material=material)
        )

    def add_answer(self, answer: Answer) -> None:
        """Add a librarian's answer. An answer from another scope is ignored.

        An answer reports an old-search hit, so it must come from the old
        scope and the current batch. The order also limits which keys may be
        asked about, and how many answers may be used: an extra answer is
        recorded in ``ignored_evidence`` and cannot close the order.
        """
        if not self._receipt_in_scope(answer.scope):
            self._ignored.append(
                self._scope_note("answer", answer.id or answer.key, answer.scope)
            )
            return
        if self.order.checkable and answer.key not in self.order.checkable:
            self._ignored.append(
                f"answer {answer.id or answer.key} asks about "
                f"{answer.key}, which is not checkable for this order"
            )
            return
        answering_new_key = answer.key not in self._answer_keys
        if (
            self.order.quota is not None
            and answering_new_key
            and len(self._answer_keys) >= self.order.quota
        ):
            self._ignored.append(
                f"answer {answer.id or answer.key} exceeds the "
                f"{self.order.quota}-answer quota"
            )
            return
        self.answers.append(answer)
        self._answer_keys[answer.key] = answer.hit
        self._set_fact(
            self._old_facts,
            answer.key,
            answer.hit,
            "answer",
            f"answer {answer.id or answer.key}",
        )

    def _set_fact(
        self,
        facts: dict[str, bool],
        key: str,
        value: bool,
        kind: str,
        material: str,
    ) -> None:
        previous = facts.get(key)
        if previous is None:
            facts[key] = value
            self._fact_sources.setdefault((id(facts), key), material)
        elif previous != value:
            earlier = self._fact_sources.get((id(facts), key), "earlier evidence")
            self._conflicts.append(
                SignOffConflict(
                    kind=kind,
                    keys=(key,),
                    detail=f"Evidence disagrees about citation {key}",
                    materials=(earlier, material),
                )
            )
        else:
            self._fact_sources.setdefault((id(facts), key), material)

    def _absorb_citation(
        self,
        citation: CitationRecord,
        material: str | None,
        roles: Iterable[str],
    ) -> None:
        roles = set(roles)
        label = f"export {material or citation.key}"
        if "old" in roles:
            old = self._old_value(citation)
            if old is not None:
                self._set_fact(
                    self._old_facts,
                    citation.key,
                    old,
                    "export",
                    label,
                )
        if "target" in roles:
            if not citation.in_target_library:
                new = False
            else:
                new = self.order.target_tag in citation.target_tags
            self._set_fact(
                self._new_facts,
                citation.key,
                new,
                "export",
                label,
            )

    def _old_value(self, citation: CitationRecord) -> Fact:
        if not citation.in_old_library:
            return False
        tagged = any(
            self.order.old_tag in attachment.tags
            for attachment in citation.attachments
            if attachment.inspected
        )
        if tagged:
            return True
        if citation.attachments_complete and all(
            attachment.inspected for attachment in citation.attachments
        ):
            return False
        return None

    # ------------------------------------------------------------------
    # Relevant keys and satisfiability
    # ------------------------------------------------------------------

    def _seed_keys(self) -> set[str]:
        keys = set(self.order.required)
        for branch in self.order.branches:
            keys |= {branch.main, branch.if_hit, branch.if_miss}
        return keys

    def closure(self) -> tuple[set[str], list[_Constraint]]:
        """Return relevant keys and the receipts connected to them.

        A receipt joins every key it names. Receipts that name no relevant
        key are handled by the separate consistency audit.
        """
        relevant = set(self._seed_keys())
        constraints: list[_Constraint] = []
        changed = True
        while changed:
            changed = False
            for constraint in self._constraints:
                if constraint.keys & relevant and constraint not in constraints:
                    constraints.append(constraint)
                    if not constraint.keys <= relevant:
                        relevant |= constraint.keys
                        changed = True
        return relevant, constraints

    def _unrelated_constraints(self) -> list[_Constraint]:
        relevant, _ = self.closure()
        return [
            constraint
            for constraint in self._constraints
            if not constraint.keys & relevant
        ]

    def _base_pins(self) -> dict[str, bool] | None:
        pins = dict(self._old_facts)
        for key, value in self._answer_keys.items():
            if key in pins and pins[key] != value:
                return None
            pins[key] = value
        return pins

    def _sat(
        self, constraints: Sequence[_Constraint], pins: Mapping[str, bool]
    ) -> bool:
        """Return whether exact-count constraints admit ``pins``."""
        variables: set[str] = set(pins)
        for constraint in constraints:
            variables |= constraint.keys
        if not variables:
            return True
        parent = {key: key for key in variables}

        def find(key: str) -> str:
            while parent[key] != key:
                parent[key] = parent[parent[key]]
                key = parent[key]
            return key

        def union(a: str, b: str) -> None:
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra

        for constraint in constraints:
            ordered = sorted(constraint.keys)
            for key in ordered[1:]:
                union(ordered[0], key)
        groups: dict[str, set[str]] = defaultdict(set)
        for key in variables:
            groups[find(key)].add(key)
        for group in groups.values():
            local = [
                constraint for constraint in constraints if constraint.keys & group
            ]
            local_pins = {key: value for key, value in pins.items() if key in group}
            if not _solve_component(group, local, local_pins):
                return False
        return True

    def _possible(self, key: str, pins: Mapping[str, bool]) -> set[bool]:
        _, constraints = self.closure()
        values: set[bool] = set()
        for value in (False, True):
            if key in pins and pins[key] != value:
                continue
            if self._sat(constraints, {**pins, key: value}):
                values.add(value)
        return values

    # ------------------------------------------------------------------
    # Branch cases
    # ------------------------------------------------------------------

    def _mains(self) -> list[str]:
        return list(dict.fromkeys(branch.main for branch in self.order.branches))

    def _branch_combos(self, pins: Mapping[str, bool]) -> list[dict[str, bool]]:
        mains = self._mains()
        if not mains:
            return [{}]
        choices: list[list[bool]] = []
        for key in mains:
            values = self._possible(key, pins)
            if not values:
                return []
            choices.append(sorted(values))
        return [
            dict(zip(mains, values, strict=True))
            for values in itertools.product(*choices)
        ]

    def _required_for(self, mains: Mapping[str, bool]) -> tuple[str, ...]:
        required = list(self.order.required)
        for branch in self.order.branches:
            if mains.get(branch.main, False):
                required.append(branch.if_hit)
            else:
                required.append(branch.if_miss)
        return tuple(dict.fromkeys(required))

    def _analyse(  # noqa: PLR0912, PLR0915
        self, assumptions: Mapping[str, bool] | None = None
    ) -> tuple[bool, bool, bool, list[_Case], set[str], set[str]]:
        """Return (no-block possible, block possible, consistent, cases, ...).

        ``no-block possible`` means some completion has no blocker.
        ``block possible`` means some completion has a blocker. When both
        are true the order is pending; when the first is false every
        completion is blocked.
        """
        assumptions = assumptions or {}
        base_pins = self._base_pins()
        if base_pins is None:
            return False, False, False, [], set(), set()
        pins = {**base_pins, **assumptions}
        for key, value in base_pins.items():
            if key in assumptions and assumptions[key] != value:
                return False, False, False, [], set(), set()
        _, constraints = self.closure()
        combos = self._branch_combos(pins)
        if not combos:
            return False, False, False, [], set(), set()
        cases: list[_Case] = []
        no_block = False
        block = False
        possible_blockers: set[str] = set()
        certain_blockers: set[str] = set()
        # A pinned old hit whose target selection is still unknown cannot be
        # cleared by a question: answers carry only old-search hits. Such a
        # possibility keeps the verdict pending even when every known blocker
        # can be ruled out.
        unknown_target_block = False
        for mains in combos:
            case_pins = {**pins, **mains}
            if not self._sat(constraints, case_pins):
                continue
            required = self._required_for(mains)
            no_block_pins = dict(case_pins)
            no_block_possible = True
            for key in required:
                new_value = self._new_facts.get(key)
                if new_value is True or new_value is None:
                    # An unknown target selection may still select the key,
                    # so it never rules out a completion with no blocker.
                    continue
                if case_pins.get(key) is True:
                    no_block_possible = False
                    break
                no_block_pins[key] = False
            case_no_block = no_block_possible and self._sat(constraints, no_block_pins)
            case_block = False
            case_possible: set[str] = set()
            case_certain: set[str] = set()
            case_unknown_target = False
            for key in required:
                new_value = self._new_facts.get(key)
                if new_value is True:
                    continue
                if case_pins.get(key) is False:
                    continue
                if not self._sat(constraints, {**case_pins, key: True}):
                    continue
                case_block = True
                case_possible.add(key)
                if new_value is False:
                    if case_pins.get(key) is True or not self._sat(
                        constraints, {**case_pins, key: False}
                    ):
                        case_certain.add(key)
                elif new_value is None:
                    case_unknown_target = True
            if case_unknown_target and not case_certain:
                # Only a case with no certain blocker is left unresolved by
                # the target library. A certain blocker settles it regardless.
                unknown_target_block = True
            no_block = no_block or case_no_block
            block = block or case_block
            possible_blockers |= case_possible
            certain_blockers |= case_certain
            cases.append(
                _Case(
                    mains=mains,
                    required=required,
                    no_block_possible=case_no_block,
                    block_possible=case_block,
                    certain_blockers=tuple(sorted(case_certain)),
                )
            )
        consistent = bool(cases)
        self._last_unknown_target_block = unknown_target_block
        return (
            no_block,
            block,
            consistent,
            cases,
            possible_blockers,
            certain_blockers,
        )

    # ------------------------------------------------------------------
    # Public result
    # ------------------------------------------------------------------

    def resolve(self) -> SignOffResult:
        """Classify the order under all evidence currently available."""
        conflicts = list(self._conflicts)
        conflicts.extend(self._consistency_conflicts())
        no_block, block, consistent, cases, possible, certain = self._analyse()
        if not consistent and not conflicts:
            conflicts.append(
                SignOffConflict(
                    kind="receipt",
                    keys=tuple(sorted(self.closure()[0])),
                    detail=(
                        "The receipts and citation facts for these keys cannot "
                        "all be true"
                    ),
                    materials=self._materials(self.closure()[1]),
                )
            )
        if conflicts:
            verdict: Verdict = "pending"
        elif not no_block:
            verdict = "blocked"
        elif not block:
            verdict = "signable"
        else:
            verdict = "pending"

        quota = self.order.quota
        answered = tuple(dict.fromkeys(a.key for a in self.answers))
        remaining = None if quota is None else max(0, quota - len(answered))
        plan_cost: int | None = None
        next_key: str | None = None
        can_guarantee = False
        target_gap = self._last_unknown_target_block and verdict == "pending"
        if not conflicts and verdict == "pending" and not target_gap:
            plan_cost, next_key = self._plan(remaining)
            can_guarantee = plan_cost is not None and (
                remaining is None or plan_cost <= remaining
            )
        elif not conflicts and verdict != "pending":
            can_guarantee = True
            plan_cost = 0

        statuses = self._statuses(cases)
        required = tuple(dict.fromkeys(key for case in cases for key in case.required))
        live_required = set(required)
        live_required |= {branch.main for branch in self.order.branches}
        pending_keys = tuple(
            key
            for key in self.order.checkable
            if key in live_required
            and self._possible(key, self._base_pins() or {}) == {False, True}
        )
        closing_answers = tuple(
            key
            for key in pending_keys
            if self._answer_closes(key, True) or self._answer_closes(key, False)
        )
        notes: list[str] = []
        if target_gap:
            notes.append(
                "A required citation may be selected by the target condition, "
                "but no export confirms it; citation-key answers carry only "
                "old-search hits, so this order cannot yet be guaranteed."
            )
        if conflicts:
            notes.append("Conflicting evidence is listed; this order stays pending.")
        if (
            quota is not None
            and verdict == "pending"
            and not can_guarantee
            and not conflicts
            and not target_gap
        ):
            notes.append(
                "No guaranteed plan fits in the remaining quota; the next "
                "answer may not be enough to close the order."
            )
        if self._ignored:
            notes.append(
                f"{len(self._ignored)} item(s) of evidence were ignored; "
                "see ignored_evidence for the reason."
            )
        return SignOffResult(
            verdict=verdict,
            next_key=next_key,
            remaining_quota=remaining,
            required=required,
            statuses=statuses,
            blockers=tuple(sorted(certain)),
            possible_blockers=tuple(sorted(possible)),
            pending_keys=pending_keys,
            answered_keys=answered,
            conflicts=tuple(conflicts),
            can_guarantee=can_guarantee,
            worst_case_questions=plan_cost,
            ignored_evidence=tuple(self._ignored),
            closing_answers=closing_answers,
            notes=tuple(notes),
        )

    def _answer_closes(self, key: str, value: bool) -> bool:
        """Return whether answering ``key`` this way closes the order."""
        assumptions = {**(self._base_pins() or {}), key: value}
        no_block, block, consistent, _, _, _ = self._analyse(assumptions)
        return consistent and not (no_block and block)

    def _materials(self, constraints: Sequence[_Constraint]) -> tuple[str, ...]:
        return tuple(dict.fromkeys(c.material for c in constraints))

    def ask(self) -> str | None:
        """Return the next citation key to ask about, or None."""
        result = self.resolve()
        return result.next_key if result.can_guarantee else None

    def answer(self, key: str, hit: bool, *, id: str | None = None) -> SignOffResult:
        """Record one answer in the order's batch and return the new result.

        This is the incremental entry point for a duty librarian: call
        :meth:`ask`, relay its key, then call this method with the answer.
        """
        scope = self._old_scope()
        if scope is None:
            msg = "The order has no old scope, so an answer cannot be attributed"
            raise SignOffInputError(msg)
        self.add_answer(Answer(key=key, hit=hit, scope=scope, id=id))
        return self.resolve()

    def _consistency_conflicts(self) -> list[SignOffConflict]:
        """Audit receipts that no required citation connects to.

        Receipts for hundreds of disjoint two-key groups are checked one
        component at a time, so unrelated bibliographic records need not be
        expanded.
        """
        conflicts: list[SignOffConflict] = []
        constraints = self._unrelated_constraints()
        if constraints:
            variables = {key for c in constraints for key in c.keys}
            parent = {key: key for key in variables}

            def find(key: str) -> str:
                while parent[key] != key:
                    parent[key] = parent[parent[key]]
                    key = parent[key]
                return key

            def union(a: str, b: str) -> None:
                ra, rb = find(a), find(b)
                if ra != rb:
                    parent[rb] = ra

            for constraint in constraints:
                ordered = sorted(constraint.keys)
                for key in ordered[1:]:
                    union(ordered[0], key)
            groups: dict[str, set[str]] = defaultdict(set)
            for key in variables:
                groups[find(key)].add(key)
            for group in groups.values():
                local = [c for c in constraints if c.keys & group]
                pins = {
                    key: value for key, value in self._old_facts.items() if key in group
                }
                if _solve_component(group, local, pins):
                    continue
                core = _minimal_core(group, local)
                conflicts.append(
                    SignOffConflict(
                        kind="receipt",
                        keys=tuple(sorted(group)),
                        detail=("These count receipts cannot all be true at once"),
                        materials=self._materials(core),
                    )
                )
        return conflicts

    def _statuses(self, cases: Sequence[_Case]) -> dict[str, dict[str, str]]:
        pins = self._base_pins() or {}
        keys = set(self._seed_keys())
        keys |= set(self._old_facts) | set(self._new_facts)
        for case in cases:
            keys |= set(case.required)
        statuses: dict[str, dict[str, str]] = {}
        for key in sorted(keys):
            old_values = self._possible(key, pins)
            new_value = self._new_facts.get(key)
            required = [key in case.required for case in cases] or [
                key in self.order.required
            ]
            if all(required):
                requiredness = "always"
            elif any(required):
                requiredness = "conditional"
            else:
                requiredness = "never"
            if new_value is False and old_values == {True} and requiredness == "always":
                blocking = "certain"
            elif (
                new_value is not True and requiredness != "never" and True in old_values
            ):
                blocking = "possible"
            else:
                blocking = "no"
            statuses[key] = {
                "old_hit": _fact_text(old_values),
                "target_selected": _fact_text(
                    {new_value} if new_value is not None else {False, True}
                ),
                "required": requiredness,
                "blocking": blocking,
            }
        return statuses

    # ------------------------------------------------------------------
    # Minimax questioning
    # ------------------------------------------------------------------

    def _candidates(self, assumptions: Mapping[str, bool]) -> list[str]:
        pins = {**(self._base_pins() or {}), **assumptions}
        relevant, _ = self.closure()
        return [
            key
            for key in self.order.checkable
            if key in relevant and self._possible(key, pins) == {False, True}
        ]

    def _plan(self, remaining: int | None) -> tuple[int | None, str | None]:
        if self._base_pins() is None:
            return None, None
        cache: dict[tuple[tuple[str, bool], ...], tuple[int, str | None]] = {}
        limit = remaining if remaining is not None else len(self.order.checkable)

        def search(
            assumptions: dict[str, bool], asked: frozenset[str], depth: int
        ) -> tuple[int, str | None]:
            state = tuple(sorted(assumptions.items()))
            if state in cache:
                return cache[state]
            no_block, block, consistent, _, _, _ = self._analyse(assumptions)
            if not consistent or (no_block != block):
                cache[state] = (0, None)
                return cache[state]
            if depth >= limit:
                cache[state] = (_INF, None)
                return cache[state]
            candidates = [
                key for key in self._candidates(assumptions) if key not in asked
            ]
            best_cost = _INF
            best_key: str | None = None
            best_balance = -1
            for key in candidates:
                values = self._possible(
                    key, {**(self._base_pins() or {}), **assumptions}
                )
                child_costs: list[int] = []
                for value in sorted(values):
                    cost, _ = search(
                        {**assumptions, key: value}, asked | {key}, depth + 1
                    )
                    child_costs.append(cost)
                if not child_costs:
                    continue
                worst = (
                    _INF
                    if any(c >= _INF for c in child_costs)
                    else 1 + max(child_costs)
                )
                balance = min(child_costs)
                if worst < best_cost or (worst == best_cost and balance > best_balance):
                    best_cost = worst
                    best_key = key
                    best_balance = balance
            cache[state] = (best_cost, best_key)
            return cache[state]

        cost, key = search({}, frozenset(), 0)
        if cost >= _INF:
            return None, key
        return cost, key


# ----------------------------------------------------------------------
# Exact-count solver
# ----------------------------------------------------------------------


def _solve_component(
    variables: set[str],
    constraints: Sequence[_Constraint],
    pins: Mapping[str, bool],
) -> bool:
    """Return whether a component's exact-count constraints admit ``pins``."""
    if not constraints:
        return True
    variables = {key for c in constraints for key in c.keys} | set(pins)
    constraints = [c for c in constraints if c.keys]
    for constraint in constraints:
        if constraint.hits < 0 or constraint.hits > len(constraint.keys):
            return False
    assignment = dict(pins)
    # A pin outside the component cannot affect these constraints.
    for key in list(assignment):
        if key not in variables:
            del assignment[key]
    return _backtrack(variables, constraints, assignment, {})


def _backtrack(
    variables: set[str],
    constraints: Sequence[_Constraint],
    assignment: dict[str, bool],
    cache: dict[tuple[Any, ...], bool],
) -> bool:
    unassigned = variables - set(assignment)
    if not unassigned:
        return all(
            sum(1 for key in c.keys if assignment.get(key, False)) == c.hits
            for c in constraints
        )
    for constraint in constraints:
        assigned_true = sum(1 for key in constraint.keys if assignment.get(key) is True)
        unknown = sum(1 for key in constraint.keys if key not in assignment)
        if assigned_true > constraint.hits:
            return False
        if assigned_true + unknown < constraint.hits:
            return False
    key = max(
        unassigned,
        key=lambda item: sum(1 for c in constraints if item in c.keys),
    )
    for value in (False, True):
        assignment[key] = value
        if _backtrack(variables, constraints, assignment, cache):
            del assignment[key]
            return True
    del assignment[key]
    return False


def _minimal_core(
    variables: set[str], constraints: Sequence[_Constraint]
) -> list[_Constraint]:
    """Return a small unsatisfiable subset of constraints, by deletion."""
    core = list(constraints)
    index = 0
    while index < len(core):
        candidate = core[:index] + core[index + 1 :]
        if not _solve_component(variables, candidate, {}):
            core = candidate
        else:
            index += 1
    return core


def _fact_text(values: set[bool]) -> str:
    if values == {True}:
        return "true"
    if values == {False}:
        return "false"
    return "unknown"


# ----------------------------------------------------------------------
# Public helpers
# ----------------------------------------------------------------------


def check_sign_off(
    raw: Mapping[str, Any] | None = None,
    *,
    order: PurchaseOrder | None = None,
    exports: Iterable[Export | Mapping[str, Any]] = (),
    receipts: Iterable[Receipt | Mapping[str, Any]] = (),
    answers: Iterable[Answer | Mapping[str, Any]] = (),
) -> SignOffResult:
    """Check one purchase order against local evidence.

    ``raw`` is a mapping with ``order``, ``exports``, ``receipts`` and
    ``answers``. Alternatively pass ``order`` and any evidence directly.
    """
    if raw is not None:
        check = SignOffCheck.from_dict(raw)
    else:
        if order is None:
            msg = "check_sign_off needs an order"
            raise SignOffInputError(msg)
        check = SignOffCheck(order=order)
        for item in exports:
            check.add_export(
                Export.from_dict(item) if isinstance(item, Mapping) else item
            )
        for item in receipts:
            check.add_receipt(
                Receipt.from_dict(item) if isinstance(item, Mapping) else item
            )
        for item in answers:
            check.add_answer(
                Answer.from_dict(item) if isinstance(item, Mapping) else item
            )
    return check.resolve()


def format_result(result: SignOffResult) -> str:
    """Format a result for a person reading a terminal."""
    lines = [f"Verdict: {result.verdict}"]
    if result.next_key:
        lines.append(f"Next citation to ask about: {result.next_key}")
    if result.remaining_quota is not None:
        lines.append(f"Questions left in this batch: {result.remaining_quota}")
    if result.blockers:
        lines.append("Blocking citations: " + ", ".join(result.blockers))
    elif result.possible_blockers:
        lines.append(
            "Possible blocking citations: " + ", ".join(result.possible_blockers)
        )
    if result.required:
        lines.append("Required citations: " + ", ".join(result.required))
    if result.pending_keys and result.verdict == "pending":
        lines.append("Still unchecked: " + ", ".join(result.pending_keys))
    for conflict in result.conflicts:
        lines.append(f"Conflict ({conflict.kind}): {conflict.detail}")
        if conflict.materials:
            lines.append("  Materials: " + ", ".join(conflict.materials))
    lines.extend(result.notes)
    return "\n".join(lines)


def result_json(result: SignOffResult) -> str:
    """Serialise a result as indented JSON."""
    return json.dumps(result.as_dict(), ensure_ascii=False, indent=2)
