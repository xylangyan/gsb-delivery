"""Domain model for label sign-off, ticket issuance and reconciliation.

The vocabulary of this module mirrors the site workflow described in the
task:

* :class:`LabelCategory` rows of the signing table (签发表), each with its
  applicable languages, approval effective date and optional whole-ticket
  alias;
* :class:`Ticket` instruments, each selecting exactly one exact symbol
  replacement and covering one or more explicitly named categories;
* :class:`Credential` is the minimum-ticket evidence bundle of a feasible
  issuance;
* :class:`DifferenceWord` is a shortest, re-checkable disagreement between
  the archived old reading port and the new reading port.
"""

from __future__ import annotations

import dataclasses
import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

#: The printed letter "ɛ" (U+025B LATIN SMALL LETTER OPEN E).
LITERAL_OPEN_E = "ɛ"

#: Canonical name of a real epsilon (empty) transition.
EPSILON_NAME = "epsilon"

#: Sentinel used in replacement maps for a substitution into an empty move.
EPSILON_TARGET = "\x00epsilon\x00"

ISSUANCE_FORMAT = "gsb1109-label-issuance-1"


def to_jsonable(value: Any) -> Any:
    """ Convert dataclasses and sets into JSON-serializable plain data. """
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {key: to_jsonable(item)
                for key, item in dataclasses.asdict(value).items()}
    if isinstance(value, dict):
        return {str(key): to_jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [to_jsonable(item) for item in value]
    return value


def dumps_json(value: Any, indent: int = 2) -> str:
    """ Deterministic-ish JSON dump with UTF-8 and sorted keys off. """
    return json.dumps(to_jsonable(value), ensure_ascii=False, indent=indent)


def write_json(path: str, value: Any) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(dumps_json(value))
        handle.write("\n")


def read_json(path: str) -> Any:
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def symbol_key(symbol: Any) -> Any:
    """ Normalize a pyformlang symbol/word element to its exact value. """
    if hasattr(symbol, "value"):
        return symbol.value
    return symbol


@dataclass(frozen=True)
class SymbolReplacement:
    """ One exact-symbol substitution selected by a ticket.

    Parameters
    ----------
    source : str
        The exact original symbol as printed/registered (e.g. ``"ɛ"``).
    target : Any
        The exact approved replacement symbol.  When ``to_epsilon`` is true the
        edge becomes a genuine epsilon transition and ``target`` is ignored.
    reading : str
        Human readable approved reading, e.g. ``"confirmed_literal"`` or
        ``"epsilon_display"``.
    evidence_id : str, optional
        Identifier of the supplementary evidence backing the reading.
    """

    source: str
    target: Any = None
    to_epsilon: bool = False
    reading: str = "exact"
    evidence_id: Optional[str] = None

    def resolved_target(self) -> Any:
        """ Return the effective target key (epsilon sentinel if empty). """
        if self.to_epsilon:
            return EPSILON_TARGET
        return self.target if self.target is not None else self.source

    def agrees_with(self, other: "SymbolReplacement") -> bool:
        """ Whether two approvals for the same source symbol read alike. """
        if self.source != other.source:
            return True
        return self.resolved_target() == other.resolved_target() \
            and self.to_epsilon == other.to_epsilon


@dataclass
class LabelCategory:
    """ A row of the signing table (签发表). """

    category_id: str
    name: str
    languages: List[str]
    effective_date: str
    symbols: List[str]
    ticket_alias: Optional[str] = None
    scope_graphs: List[str] = field(default_factory=list)
    evidence_class: str = "declared"
    note: str = ""

    def symbol_set(self) -> frozenset:
        return frozenset(self.symbols)

    def active_on(self, iso_date: str) -> bool:
        return self.effective_date <= iso_date


@dataclass
class Ticket:
    """ An issuance ticket (票).

    A ticket selects exactly one :class:`SymbolReplacement` and explicitly
    covers one or more label categories.  A selected ticket is counted once by
    ``ticket_id`` however many categories it covers.
    """

    ticket_id: str
    replacement: SymbolReplacement
    categories: List[str]
    alias: Optional[str] = None
    evidence_ids: List[str] = field(default_factory=list)
    note: str = ""

    def covers(self, category_id: str) -> bool:
        return category_id in self.categories


@dataclass
class VerdictRecord:
    """ One archived old-port accept/reject decision for a probe word. """

    graph: str
    word: List[Any]
    accepted: bool
    note: str = ""


@dataclass
class VerdictArchive:
    """ The archived accept/reject decisions of the old reading port. """

    records: List[VerdictRecord] = field(default_factory=list)

    def for_graph(self, graph: str) -> List[VerdictRecord]:
        return [record for record in self.records if record.graph == graph]


@dataclass
class DifferenceWord:
    """ A shortest word on which two reading ports disagree.

    The word is expressed in the original (old-port) symbol coordinates so
    it can be replayed directly against the archived graph and, after the
    approved replacement map, against the new port.
    """

    word: List[Any]
    symbol_count: int
    old_accepted: bool
    new_accepted: bool
    old_port: str = "archived-old-port"
    new_port: str = "new-reading-port"
    replay: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return to_jsonable(self)


@dataclass
class FeasibilityReport:
    """ Outcome of the minimum-ticket optimization for one issuance. """

    issuance_id: str
    feasible: bool
    required_categories: List[str]
    candidate_ticket_ids: List[str]
    optimal_ticket_ids: Optional[List[str]] = None
    ticket_count: Optional[int] = None
    replacement_map: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    category_coverage: Dict[str, List[str]] = field(default_factory=dict)
    consistency: Dict[str, Any] = field(default_factory=dict)
    gate: Dict[str, Any] = field(default_factory=dict)
    conflicts: List[Dict[str, Any]] = field(default_factory=list)
    reasons: List[str] = field(default_factory=list)
    subsets_evaluated: int = 0
    difference_words: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return to_jsonable(self)
