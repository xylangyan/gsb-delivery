"""Strict reconciliation of supplier roster rows against a registration library.

The :func:`fingerprints.generate` fingerprint is a deliberately loose match:
words are sorted and de-duplicated and company forms are rewritten through an
alias table.  It is good for *recalling* candidate registrations, but it cannot
decide whether a recalled registration number may be written back onto a roster
row.  This module performs that second, strict step.

Design rules (agreed with the calling pipeline):

* Brands are compared on the original wording: case and surplus whitespace are
  ignored, but word order and repeated words are preserved.  Punctuation is
  kept, so a brand is never reduced to a loose fingerprint.
* A trailing word is treated as a registered form only when the chosen
  :class:`TemplateReading` recognises it as one, or when the roster row carries
  an explicit form annotation.  Only tokens confirmed as forms are run through
  the caller-supplied alias table; brand tokens are never aliased.
* A roster row without a registered form may match a registry entry on brand
  alone.
* A supplier template may offer several readings, but every row of one template
  in one roster must be interpreted with the same reading.
* Across template revisions, one supplier legal-entity number always resolves to
  one registration number, and two different legal-entity numbers may never
  occupy the same registration number.
* A registration number is written only when *every* interpretation that
  satisfies all constraints simultaneously points at that same number.  When
  several destinations remain possible, all of them are returned together with
  a piece of evidence that is simultaneously satisfiable.

The module only uses the Python standard library so that it can be exercised
even in environments where the native dependencies of fingerprint generation
are unavailable.
"""

import re
from dataclasses import dataclass
from itertools import product
from typing import Dict, List, Mapping, Optional, Sequence, Set, Tuple

WRITE = "write"
REVIEW = "review"
BLOCKED = "blocked"

NO_REGISTRATION_MATCH = "no_registration_match"
ENTITY_BOUND_ELSEWHERE = "entity_bound_to_other_registration"
REGISTRATION_ALREADY_USED = "registration_already_used"

_WORD_RE = re.compile(r"\S+")


@dataclass(frozen=True)
class Token:
    """One whitespace-delimited word of a name, with its original offsets."""

    text: str
    start: int
    end: int


@dataclass(frozen=True)
class TemplateReading:
    """One accepted way of reading rows produced by a supplier template.

    ``tail_forms`` lists normalized token sequences that this reading treats as
    registered forms when they occur at the end of a name.  An empty sequence
    means the reading leaves every token in the brand (no implicit form).
    """

    key: str
    label: str
    tail_forms: Sequence[Sequence[str]] = ()
    description: str = ""


@dataclass(frozen=True)
class Template:
    """A supplier template version and the readings it permits."""

    template_id: str
    readings: Sequence[TemplateReading]


@dataclass(frozen=True)
class ParsedName:
    """The brand/form split of a name under one reading."""

    text: str
    tokens: Tuple[Token, ...]
    brand_indices: Tuple[int, ...]
    form_indices: Tuple[int, ...]

    def _span(self, indices: Sequence[int]) -> str:
        if not indices:
            return ""
        ordered = sorted(indices)
        return self.text[self.tokens[ordered[0]].start : self.tokens[ordered[-1]].end]

    @property
    def brand_text(self) -> str:
        return self._span(self.brand_indices)

    @property
    def form_text(self) -> Optional[str]:
        if not self.form_indices:
            return None
        return self._span(self.form_indices)

    def brand_key(self) -> Tuple[str, ...]:
        return tuple(normalize_word(self.tokens[i].text) for i in self.brand_indices)

    def form_key(self, aliases: Mapping[str, str]) -> Tuple[str, ...]:
        return tuple(
            canonical_form(self.tokens[i].text, aliases) for i in self.form_indices
        )


@dataclass(frozen=True)
class RegistryEntry:
    """A registration whose library name marks its registered form tokens."""

    reg_id: str
    text: str
    form_token_indices: Sequence[int]

    tokens: Tuple[Token, ...]
    brand_indices: Tuple[int, ...]
    form_indices: Tuple[int, ...]
    parsed: ParsedName

    def __init__(self, reg_id: str, text: str, form_token_indices: Sequence[int]):
        tokens = tuple(tokenize(text))
        form_indices = tuple(sorted(set(form_token_indices)))
        for index in form_indices:
            if index < 0 or index >= len(tokens):
                raise ValueError(
                    "Form token index %d out of range for %r" % (index, text)
                )
        form_set = set(form_indices)
        brand_indices = tuple(i for i in range(len(tokens)) if i not in form_set)
        object.__setattr__(self, "reg_id", reg_id)
        object.__setattr__(self, "text", text)
        object.__setattr__(self, "form_token_indices", tuple(form_token_indices))
        object.__setattr__(self, "tokens", tokens)
        object.__setattr__(self, "form_indices", form_indices)
        object.__setattr__(self, "brand_indices", brand_indices)
        object.__setattr__(
            self,
            "parsed",
            ParsedName(text, tokens, brand_indices, form_indices),
        )

    @property
    def brand_text(self) -> str:
        return self.parsed.brand_text

    @property
    def form_text(self) -> Optional[str]:
        return self.parsed.form_text


@dataclass(frozen=True)
class RosterRow:
    """One supplier roster row handed to the reconciliation step."""

    row_id: str
    entity_id: str
    template_id: str
    text: str
    form_token_indices: Optional[Sequence[int]] = None

    @property
    def annotated(self) -> bool:
        return self.form_token_indices is not None


@dataclass(frozen=True)
class RowEvidence:
    """How one row was read and why it matched one registration."""

    row_id: str
    entity_id: str
    template_id: str
    reading_key: str
    reading_label: str
    annotated: bool
    text: str
    brand_text: str
    brand_token_indices: Tuple[int, ...]
    form_text: Optional[str]
    form_token_indices: Tuple[int, ...]
    reg_id: str
    brand_only: bool


@dataclass(frozen=True)
class Solution:
    """A simultaneously satisfiable interpretation of a whole component."""

    combination: Mapping[str, str]
    assignments: Tuple[RowEvidence, ...]

    def evidence_for(self, row_id: str) -> RowEvidence:
        for evidence in self.assignments:
            if evidence.row_id == row_id:
                return evidence
        raise KeyError(row_id)


@dataclass(frozen=True)
class Destination:
    """One possible registration number and the evidence supporting it."""

    reg_id: str
    solution: Solution


@dataclass(frozen=True)
class Violation:
    """A constraint clash that makes one template-reading combination fail."""

    kind: str
    combination: Mapping[str, str]
    row_ids: Tuple[str, ...]
    reg_ids: Tuple[str, ...]
    detail: str


@dataclass(frozen=True)
class Decision:
    """The reconciliation verdict for one roster row."""

    row_id: str
    entity_id: str
    template_id: str
    status: str
    reg_id: Optional[str]
    destinations: Tuple[Destination, ...]
    violations: Tuple[Violation, ...]


@dataclass(frozen=True)
class ReconcileResult:
    decisions: Tuple[Decision, ...]

    def decision_for(self, row_id: str) -> Decision:
        for decision in self.decisions:
            if decision.row_id == row_id:
                return decision
        raise KeyError(row_id)

    @property
    def writable(self) -> Tuple[Decision, ...]:
        return tuple(d for d in self.decisions if d.status == WRITE)

    @property
    def review(self) -> Tuple[Decision, ...]:
        return tuple(d for d in self.decisions if d.status == REVIEW)

    @property
    def blocked(self) -> Tuple[Decision, ...]:
        return tuple(d for d in self.decisions if d.status == BLOCKED)


def tokenize(text: str) -> List[Token]:
    """Split a name on whitespace while remembering character offsets."""
    return [
        Token(match.group(), match.start(), match.end())
        for match in _WORD_RE.finditer(text)
    ]


def normalize_word(word: str) -> str:
    """Comparison normalization: fold case only, keep wording and punctuation."""
    return word.casefold()


def canonical_form(word: str, aliases: Mapping[str, str]) -> str:
    normalized = normalize_word(word)
    return aliases.get(normalized, normalized)


def parse_name(
    text: str,
    reading: TemplateReading,
    explicit_form_indices: Optional[Sequence[int]],
) -> ParsedName:
    """Split a name into brand tokens and registered-form tokens.

    Without an explicit annotation the chosen reading decides which tail tokens
    are forms.  When the source annotates the form itself, that annotation is
    authoritative and overrides the reading: only the marked tokens are treated
    as forms, so a token such as a trailing ``Limited`` that a reading would
    otherwise claim stays in the brand.  Tokens confirmed as forms (by either
    route) are the only ones ever run through the alias table.
    """
    tokens = tuple(tokenize(text))
    if explicit_form_indices is not None:
        form_indices = tuple(sorted(set(explicit_form_indices)))
        for index in form_indices:
            if index < 0 or index >= len(tokens):
                raise ValueError(
                    "Form token index %d out of range for %r" % (index, text)
                )
    else:
        form_indices = _tail_form_indices(tokens, reading)
    form_set = set(form_indices)
    brand_indices = tuple(i for i in range(len(tokens)) if i not in form_set)
    return ParsedName(text, tokens, brand_indices, form_indices)


def _tail_form_indices(
    tokens: Sequence[Token], reading: TemplateReading
) -> Tuple[int, ...]:
    normalized = [normalize_word(token.text) for token in tokens]
    best: Tuple[int, ...] = ()
    for tail in reading.tail_forms:
        tail_length = len(tail)
        if tail_length == 0 or tail_length > len(tokens):
            continue
        if tuple(normalized[-tail_length:]) == tuple(tail) and tail_length > len(best):
            best = tuple(range(len(tokens) - tail_length, len(tokens)))
    return best


@dataclass(frozen=True)
class _RowOption:
    reading: TemplateReading
    parsed: ParsedName
    matches: Tuple[str, ...]


def reconcile(
    rows: Sequence[RosterRow],
    registry: Sequence[RegistryEntry],
    templates: Sequence[Template],
    aliases: Mapping[str, str],
) -> ReconcileResult:
    """Reconcile roster rows against the registry under all template readings.

    The result is independent of the order in which ``rows`` are submitted:
    constraints are solved declaratively for each connected component.
    """
    template_map = {template.template_id: template for template in templates}
    _validate_inputs(rows, registry, template_map)

    entry_keys = {
        entry.reg_id: (
            entry.parsed.brand_key(),
            entry.parsed.form_key(aliases),
        )
        for entry in registry
    }

    options: Dict[str, Dict[str, _RowOption]] = {}
    reachable: Dict[str, Set[str]] = {}
    for row in rows:
        row_options: Dict[str, _RowOption] = {}
        row_reachable: Set[str] = set()
        for reading in template_map[row.template_id].readings:
            parsed = parse_name(row.text, reading, row.form_token_indices)
            brand_key = parsed.brand_key()
            form_key = parsed.form_key(aliases)
            matches = tuple(
                sorted(
                    reg_id
                    for reg_id, (entry_brand, entry_form) in entry_keys.items()
                    if entry_brand == brand_key
                    and (not form_key or form_key == entry_form)
                )
            )
            row_options[reading.key] = _RowOption(reading, parsed, matches)
            row_reachable.update(matches)
        options[row.row_id] = row_options
        reachable[row.row_id] = row_reachable

    decisions: List[Decision] = []
    for component_rows in _connected_components(rows, reachable):
        decisions.extend(
            _solve_component(
                component_rows,
                template_map,
                options,
                aliases,
            )
        )

    decisions.sort(key=lambda decision: decision.row_id)
    return ReconcileResult(tuple(decisions))


def _validate_inputs(
    rows: Sequence[RosterRow],
    registry: Sequence[RegistryEntry],
    template_map: Mapping[str, Template],
) -> None:
    seen_rows: Set[str] = set()
    for row in rows:
        if row.row_id in seen_rows:
            raise ValueError("Duplicate roster row id: %r" % row.row_id)
        seen_rows.add(row.row_id)
        if row.template_id not in template_map:
            raise ValueError(
                "Row %r uses unknown template %r" % (row.row_id, row.template_id)
            )
        if not template_map[row.template_id].readings:
            raise ValueError("Template %r defines no readings" % row.template_id)
    seen_regs: Set[str] = set()
    for entry in registry:
        if entry.reg_id in seen_regs:
            raise ValueError("Duplicate registry id: %r" % entry.reg_id)
        seen_regs.add(entry.reg_id)


def _connected_components(
    rows: Sequence[RosterRow],
    match_lookup: Mapping[str, Set[str]],
) -> List[List[RosterRow]]:
    parent = {row.row_id: row.row_id for row in rows}

    def find(node: str) -> str:
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def union(left: str, right: str) -> None:
        parent[find(left)] = find(right)

    by_template: Dict[str, List[RosterRow]] = {}
    by_entity: Dict[str, List[RosterRow]] = {}
    for row in rows:
        by_template.setdefault(row.template_id, []).append(row)
        by_entity.setdefault(row.entity_id, []).append(row)
    for grouped in by_template.values():
        for row in grouped[1:]:
            union(grouped[0].row_id, row.row_id)
    for grouped in by_entity.values():
        for row in grouped[1:]:
            union(grouped[0].row_id, row.row_id)

    reg_holders: Dict[str, List[RosterRow]] = {}
    for row in rows:
        for reg_id in match_lookup.get(row.row_id, set()):
            reg_holders.setdefault(reg_id, []).append(row)
    for holders in reg_holders.values():
        for row in holders[1:]:
            union(holders[0].row_id, row.row_id)

    grouped_rows: Dict[str, List[RosterRow]] = {}
    for row in rows:
        grouped_rows.setdefault(find(row.row_id), []).append(row)
    components = list(grouped_rows.values())
    components.sort(key=lambda part: tuple(sorted(row.row_id for row in part)))
    return components


def _solve_component(
    component_rows: Sequence[RosterRow],
    template_map: Mapping[str, Template],
    options: Mapping[str, Mapping[str, _RowOption]],
    aliases: Mapping[str, str],
) -> List[Decision]:
    rows_by_id = {row.row_id: row for row in component_rows}
    row_ids = tuple(sorted(rows_by_id))
    component_templates = sorted({row.template_id for row in component_rows})
    reading_groups = [
        [(template_id, reading) for reading in template_map[template_id].readings]
        for template_id in component_templates
    ]

    feasible_solutions: List[Solution] = []
    violations: List[Violation] = []
    for combination_tuple in product(*reading_groups):
        combination = {
            template_id: reading.key for template_id, reading in combination_tuple
        }
        reading_by_template = dict(combination_tuple)
        match_sets = {
            row_id: options[row_id][
                reading_by_template[rows_by_id[row_id].template_id].key
            ].matches
            for row_id in row_ids
        }

        matchless = tuple(
            sorted(row_id for row_id in row_ids if not match_sets[row_id])
        )
        if matchless:
            violations.append(
                Violation(
                    kind=NO_REGISTRATION_MATCH,
                    combination=dict(combination),
                    row_ids=matchless,
                    reg_ids=(),
                    detail="No registry entry matches under readings %r" % combination,
                )
            )
            continue

        assignments, clashes = _assign(row_ids, rows_by_id, match_sets)
        for kind, clash_rows, clash_regs in clashes:
            violations.append(
                Violation(
                    kind=kind,
                    combination=dict(combination),
                    row_ids=clash_rows,
                    reg_ids=clash_regs,
                    detail="%s under readings %r"
                    % (
                        _clash_detail(kind, clash_rows, clash_regs, rows_by_id),
                        combination,
                    ),
                )
            )
        for assignment in assignments:
            feasible_solutions.append(
                _build_solution(
                    reading_by_template,
                    assignment,
                    rows_by_id,
                    options,
                    aliases,
                )
            )

    if not feasible_solutions:
        return [
            Decision(
                row_id=row.row_id,
                entity_id=row.entity_id,
                template_id=row.template_id,
                status=BLOCKED,
                reg_id=None,
                destinations=(),
                violations=tuple(violations),
            )
            for row in sorted(component_rows, key=lambda item: item.row_id)
        ]

    decisions: List[Decision] = []
    for row in sorted(component_rows, key=lambda item: item.row_id):
        destinations: Dict[str, Solution] = {}
        for solution in feasible_solutions:
            evidence = solution.evidence_for(row.row_id)
            destinations[evidence.reg_id] = solution
        ordered_destinations = tuple(
            Destination(reg_id=reg_id, solution=destinations[reg_id])
            for reg_id in sorted(destinations)
        )
        if len(ordered_destinations) == 1:
            status = WRITE
            reg_id: Optional[str] = ordered_destinations[0].reg_id
        else:
            status = REVIEW
            reg_id = None
        decisions.append(
            Decision(
                row_id=row.row_id,
                entity_id=row.entity_id,
                template_id=row.template_id,
                status=status,
                reg_id=reg_id,
                destinations=ordered_destinations,
                violations=(),
            )
        )
    return decisions


def _assign(
    row_ids: Sequence[str],
    rows_by_id: Mapping[str, RosterRow],
    match_sets: Mapping[str, Tuple[str, ...]],
) -> Tuple[
    List[Dict[str, str]],
    List[Tuple[str, Tuple[str, ...], Tuple[str, ...]]],
]:
    solutions: List[Dict[str, str]] = []
    clashes: List[Tuple[str, Tuple[str, ...], Tuple[str, ...]]] = []
    entity_reg: Dict[str, str] = {}
    reg_entity: Dict[str, str] = {}
    assignment: Dict[str, str] = {}

    def backtrack(index: int) -> None:
        if index == len(row_ids):
            solutions.append(dict(assignment))
            return
        row_id = row_ids[index]
        entity_id = rows_by_id[row_id].entity_id
        for reg_id in match_sets[row_id]:
            bound_reg = entity_reg.get(entity_id)
            bound_entity = reg_entity.get(reg_id)
            if bound_reg is not None and bound_reg != reg_id:
                clashes.append(
                    (
                        ENTITY_BOUND_ELSEWHERE,
                        tuple(sorted((row_id,))),
                        tuple(sorted((bound_reg, reg_id))),
                    )
                )
                continue
            if bound_entity is not None and bound_entity != entity_id:
                blockers = tuple(
                    sorted(
                        other
                        for other in row_ids
                        if other != row_id
                        and rows_by_id[other].entity_id == bound_entity
                        and assignment.get(other) == reg_id
                    )
                )
                clashes.append(
                    (
                        REGISTRATION_ALREADY_USED,
                        tuple(sorted((row_id,) + blockers)),
                        (reg_id,),
                    )
                )
                continue

            owns_entity_binding = bound_reg is None
            owns_reg_binding = bound_entity is None
            if owns_entity_binding:
                entity_reg[entity_id] = reg_id
            if owns_reg_binding:
                reg_entity[reg_id] = entity_id
            assignment[row_id] = reg_id
            backtrack(index + 1)
            del assignment[row_id]
            if owns_reg_binding:
                del reg_entity[reg_id]
            if owns_entity_binding:
                del entity_reg[entity_id]

    backtrack(0)
    return solutions, _dedupe_clashes(clashes)


def _clash_detail(
    kind: str,
    clash_rows: Sequence[str],
    clash_regs: Sequence[str],
    rows_by_id: Mapping[str, RosterRow],
) -> str:
    if kind == ENTITY_BOUND_ELSEWHERE:
        entities = sorted({rows_by_id[row_id].entity_id for row_id in clash_rows})
        return "Legal entity %r would need both registrations %s" % (
            entities[0],
            " and ".join(clash_regs),
        )
    if kind == REGISTRATION_ALREADY_USED:
        return "Registration %s cannot be shared by rows %s" % (
            clash_regs[0],
            " and ".join(clash_rows),
        )
    return "Constraint clash on rows %s" % " and ".join(clash_rows)


def _dedupe_clashes(
    clashes: Sequence[Tuple[str, Tuple[str, ...], Tuple[str, ...]]],
) -> List[Tuple[str, Tuple[str, ...], Tuple[str, ...]]]:
    seen: Set[Tuple[str, Tuple[str, ...], Tuple[str, ...]]] = set()
    unique: List[Tuple[str, Tuple[str, ...], Tuple[str, ...]]] = []
    for clash in clashes:
        key = (clash[0], tuple(sorted(clash[1])), tuple(sorted(clash[2])))
        if key not in seen:
            seen.add(key)
            unique.append(clash)
    return unique


def _build_solution(
    reading_by_template: Mapping[str, TemplateReading],
    assignment: Mapping[str, str],
    rows_by_id: Mapping[str, RosterRow],
    options: Mapping[str, Mapping[str, _RowOption]],
    aliases: Mapping[str, str],
) -> Solution:
    combination = {
        template_id: reading.key for template_id, reading in reading_by_template.items()
    }
    evidences: List[RowEvidence] = []
    for row_id in sorted(assignment):
        row = rows_by_id[row_id]
        reading = reading_by_template[row.template_id]
        option = options[row_id][reading.key]
        parsed = option.parsed
        evidences.append(
            RowEvidence(
                row_id=row.row_id,
                entity_id=row.entity_id,
                template_id=row.template_id,
                reading_key=reading.key,
                reading_label=reading.label,
                annotated=row.annotated,
                text=row.text,
                brand_text=parsed.brand_text,
                brand_token_indices=parsed.brand_indices,
                form_text=parsed.form_text,
                form_token_indices=parsed.form_indices,
                reg_id=assignment[row_id],
                brand_only=not parsed.form_key(aliases),
            )
        )
    return Solution(combination=combination, assignments=tuple(evidences))
