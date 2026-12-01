# backfill.py - reconciliation-only backfill for broken MOD 97, 10 labels

"""Reconciliation-only backfill entry point for damaged ISO 7064 labels.

Old equipment labels carry ISO 7064 Mod 97, 10 check digits.  Some letter or
digit positions are damaged, but the historical transcription sheets record
that several blanks carrying the same slot name originally held the *same*
character.  This module turns a batch of sample strings (with ``?`` blanks or
``{slot}`` markers) plus finite per-slot character domains into a
reconciliation receipt:

* every reported filling satisfies *all* records of the batch at once with the
  same global character for every occurrence of a slot (repeats inside one
  record and across records are honoured);
* the trailing check digits are never touched -- every produced complete
  sheet is re-read through the library's own
  :func:`stdnum.iso7064.mod_97_10.validate` and
  :func:`stdnum.iso7064.mod_97_10.calc_check_digits`;
* the receipt lists, per slot, only the values that actually occur in at
  least one globally legal filling;
* a slot with a single feasible value is deterministically filled; when
  several values remain the receipt carries at least two complete, directly
  verifiable example sheets;
* an impossible batch reports the minimal set of original rows that truly
  conflict, together with the slot value requirements that clash.

The check arithmetic is evaluated as a stream of precise modulo-97 remainder
states.  Each character is expanded exactly as the library expands it --
``str(int(character, 36))`` per character and concatenated (so ``A`` expands
to ``10``) -- rather than interpreting the whole filled string as one
base-36 number.  Long segments are folded in ``O(length)`` with constant
state; completed strings are only materialised for the few example sheets.

The two synthetic batches from the task specification work as follows:

>>> receipt = reconcile(['?0000?0000000?98', '?10138'], {'?': '17'})
>>> receipt.ok
True
>>> receipt.slots['?'].feasible
['7']
>>> [row.filled for row in receipt.solution.rows]
['7000070000000798', '710138']
>>> conflicted = reconcile(
...     ['?0000?0000000?98', '?10138', '?10193'], {'?': '17'})
>>> conflicted.ok
False
>>> [row.template for row in conflicted.conflicts[0].core]
['?10138', '?10193']
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import json
import re
import sys
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple, Union

from stdnum.iso7064 import mod_97_10

MODULUS = 97
TARGET_REMAINDER = 1
DEFAULT_PLACEHOLDER = '?'
DEFAULT_SLOT_NAME = '?'
_MARKER_RE = re.compile(r'\{([A-Za-z_][A-Za-z0-9_]*)\}')


@contextlib.contextmanager
def _relax_int_digit_limit() -> Iterable[None]:
    """Temporarily lift Python 3.11+'s decimal-int digit cap.

    The library's ``checksum`` reduces ``int(expanded_number)``, which hits
    the 4300-digit conversion limit on very long segments.  The solver itself
    never builds such an integer (it folds remainder states), but the
    unchanged library ``validate``/``calc_check_digits`` are still used as the
    independent re-read, so the cap is relaxed only around those calls and
    restored afterwards.
    """
    setter = getattr(sys, 'set_int_max_str_digits', None)
    getter = getattr(sys, 'get_int_max_str_digits', None)
    if setter is None or getter is None:
        yield
        return
    previous = getter()
    try:
        setter(0)
        yield
    finally:
        setter(previous)

SlotInput = Union[
    Mapping[str, Iterable[str]],
    Sequence[Union['SlotSpec', Tuple[str, Iterable[str]], Mapping[str, Any]]],
    str,
    Iterable[str],
    None,
]
RecordInput = Union[str, 'RecordSpec', Mapping[str, Any]]


class BackfillError(Exception):
    """Base class for all reconciliation/backfill errors."""


class BackfillSpecError(BackfillError):
    """The batch specification is incomplete or inconsistent."""


class BackfillVerificationError(BackfillError):
    """A produced filling failed the library re-read cross-check."""


@dataclasses.dataclass(frozen=True)
class SlotSpec:
    """A named damaged position and its finite permitted characters."""

    name: str
    allowed: Tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.name:
            raise BackfillSpecError('slot names must not be empty')
        chars = _normalize_allowed(self.allowed, owner="slot %r" % self.name)
        object.__setattr__(self, 'allowed', chars)


@dataclasses.dataclass(frozen=True)
class RecordSpec:
    """One sample field.

    ``template`` is the original sample string with ``?`` blanks and/or
    ``{slot_name}`` markers.  ``bindings`` optionally maps a character index
    of a ``?`` blank to a slot name (needed when several distinct slots use
    bare ``?`` markers in the same record).
    """

    template: str
    label: Optional[str] = None
    bindings: Optional[Mapping[int, str]] = None

    def __post_init__(self) -> None:
        if not isinstance(self.template, str) or not self.template:
            raise BackfillSpecError('record template must be a non-empty string')
        if self.bindings is not None:
            if not isinstance(self.bindings, Mapping):
                raise BackfillSpecError(
                    'bindings must map character indices to slot names')
            normalized: Dict[int, str] = {}
            for position, name in self.bindings.items():
                try:
                    normalized[int(position)] = str(name)
                except (TypeError, ValueError) as exc:
                    raise BackfillSpecError(
                        'binding positions must be integer indices') from exc
            object.__setattr__(self, 'bindings', normalized)


@dataclasses.dataclass(frozen=True)
class RowRef:
    """A reference to an original input row."""

    index: int
    label: Optional[str]
    template: str


@dataclasses.dataclass
class SlotReceipt:
    """The reconciliation result for one slot."""

    name: str
    allowed: List[str]
    occurrences: int
    feasible: List[str]

    @property
    def determined(self) -> bool:
        """Whether exactly one fill value survives for this slot."""
        return len(self.feasible) == 1

    @property
    def value(self) -> Optional[str]:
        """The unique fill value, or ``None`` when several survive."""
        return self.feasible[0] if len(self.feasible) == 1 else None


@dataclasses.dataclass(frozen=True)
class VerifiedRow:
    """One completed sample row together with its library re-read result."""

    index: int
    label: Optional[str]
    template: str
    filled: str
    valid: bool
    remainder: int
    check_digits: str
    calc_check_digits: str

    @property
    def check_digits_match(self) -> bool:
        """Whether the untouched trailing digits equal ``calc_check_digits``."""
        return self.check_digits == self.calc_check_digits


@dataclasses.dataclass(frozen=True)
class ExampleSheet:
    """A complete, globally consistent filling of the whole batch."""

    assignment: Dict[str, str]
    rows: List[VerifiedRow]

    @property
    def verified(self) -> bool:
        """Whether every row passes the library ``validate`` re-read."""
        return bool(self.rows) and all(row.valid for row in self.rows)


@dataclasses.dataclass(frozen=True)
class ClashEntry:
    """What one original row locally accepts for a clashing slot."""

    row: RowRef
    values: List[str]


@dataclasses.dataclass(frozen=True)
class SlotClash:
    """A slot whose locally feasible values cannot be shared by core rows."""

    slot: str
    entries: List[ClashEntry]


@dataclasses.dataclass(frozen=True)
class Conflict:
    """A minimal set of original rows that cannot be satisfied together."""

    message: str
    core: List[RowRef]
    clashes: List[SlotClash]


@dataclasses.dataclass
class Receipt:
    """The full reconciliation receipt ("回执")."""

    ok: bool
    placeholder: str
    record_count: int
    slots: Dict[str, SlotReceipt]
    examples: List[ExampleSheet]
    conflicts: List[Conflict]

    @property
    def unique(self) -> bool:
        """Whether the batch has exactly one globally legal filling."""
        return self.ok and all(slot.determined for slot in self.slots.values())

    @property
    def solution(self) -> Optional[ExampleSheet]:
        """The unique complete backfill, when the batch is determined."""
        if self.unique and self.examples:
            return self.examples[0]
        return None

    def slot(self, name: str) -> SlotReceipt:
        """Return the receipt entry for ``name``."""
        return self.slots[name]

    def to_dict(self) -> Dict[str, Any]:
        """Return a JSON-safe plain-data representation of the receipt."""
        return dataclasses.asdict(self)

    def to_json(self, indent: Optional[int] = 2) -> str:
        """Serialise the receipt as JSON (Chinese text is not escaped)."""
        return json.dumps(
            self.to_dict(), ensure_ascii=False, indent=indent, sort_keys=False)

    def format_text(self) -> str:
        """Render a human-readable Chinese reconciliation receipt."""
        return format_receipt_text(self)


# ---------------------------------------------------------------------------
# Remainder-state arithmetic, mirroring stdnum.iso7064.mod_97_10
# ---------------------------------------------------------------------------

def char_transition(character: str) -> Tuple[int, int]:
    """Return the ``(multiplier, addend)`` transition for one character.

    The library expands a character with ``str(int(character, 36))`` and
    concatenates the expansions before reducing modulo 97.  Folding that
    decimal stream with Horner's rule means appending expansion token
    ``value`` of length ``length`` updates the remainder as
    ``r = (r * 10**length + value) mod 97``.  Digits stay one decimal digit;
    letters expand to two digits (``A`` -> ``10`` ... ``Z`` -> ``35``).
    """
    if len(character) != 1:
        raise BackfillSpecError('slot values must be single characters: %r' % character)
    try:
        value = int(character, 36)
    except ValueError as exc:
        raise BackfillSpecError(
            'character %r cannot be expanded by stdnum (expected a digit or '
            'ASCII letter)' % character) from exc
    expansion = str(value)
    return pow(10, len(expansion), MODULUS), value % MODULUS


def stream_checksum(number: str) -> int:
    """Compute the MOD 97-10 remainder of a plain string via stream folding.

    This is an independent implementation of the library's
    :func:`stdnum.iso7064.mod_97_10.checksum` using the same per-character
    expansion, kept here so long segments are folded as precise remainder
    states without building intermediate expanded strings.
    """
    remainder = 0
    for character in number:
        multiplier, addend = char_transition(character)
        remainder = (remainder * multiplier + addend) % MODULUS
    return remainder


# ---------------------------------------------------------------------------
# Specification normalisation and template compilation
# ---------------------------------------------------------------------------

def _normalize_allowed(
    allowed: Iterable[str], owner: str,
) -> Tuple[str, ...]:
    """Normalise a finite domain to a tuple of unique single characters."""
    if isinstance(allowed, (str, bytes)):
        chars = list(allowed)
    else:
        chars = [str(character) for character in allowed]
    result: List[str] = []
    seen = set()
    for character in chars:
        if len(character) != 1:
            raise BackfillSpecError(
                '%s: permitted values must be single characters, got %r'
                % (owner, character))
        char_transition(character)  # validate library-expandability
        if character not in seen:
            seen.add(character)
            result.append(character)
    if not result:
        raise BackfillSpecError('%s: permitted character set is empty' % owner)
    return tuple(result)


def _coerce_slots(slots: SlotInput) -> Dict[str, Tuple[str, ...]]:
    """Normalise any supported slot specification to ``name -> domain``."""
    if slots is None:
        raise BackfillSpecError(
            'no slot domains provided: pass a mapping of slot name to its '
            'finite permitted characters')
    if isinstance(slots, SlotSpec):
        return {slots.name: slots.allowed}
    if isinstance(slots, str):
        return {DEFAULT_SLOT_NAME: _normalize_allowed(slots, 'slot %r' % DEFAULT_SLOT_NAME)}
    if isinstance(slots, Mapping):
        result: Dict[str, Tuple[str, ...]] = {}
        for name, allowed in slots.items():
            name = str(name)
            result[name] = _normalize_allowed(allowed, 'slot %r' % name)
        return result
    if isinstance(slots, Sequence):
        # A plain sequence of single characters is the domain of the default
        # ``?`` slot (e.g. ``['1', '7']`` or ``['A', 'B']``).
        if all(isinstance(item, str) for item in slots):
            return {
                DEFAULT_SLOT_NAME: _normalize_allowed(
                    slots, 'slot %r' % DEFAULT_SLOT_NAME)}
        result = {}
        for item in slots:
            if isinstance(item, SlotSpec):
                name, allowed = item.name, item.allowed
            elif isinstance(item, Mapping):
                name = str(item.get('name') or item.get('slot'))
                allowed = item.get('allowed') or item.get('values') or item.get('chars')
                if allowed is None:
                    raise BackfillSpecError(
                        'slot mapping %r needs an "allowed" key' % (item,))
            elif isinstance(item, tuple) and len(item) == 2:
                name = str(item[0])
                allowed = item[1]
            else:
                raise BackfillSpecError(
                    'unsupported slot specification item: %r' % (item,))
            if not name:
                raise BackfillSpecError('slot names must not be empty')
            result[name] = _normalize_allowed(allowed, 'slot %r' % name)
        if not result:
            raise BackfillSpecError('no slots declared')
        return result
    # Any other iterable of single characters denotes the default ? slot.
    return {DEFAULT_SLOT_NAME: _normalize_allowed(slots, 'slot %r' % DEFAULT_SLOT_NAME)}


def _coerce_record(record: RecordInput, index: int) -> RecordSpec:
    if isinstance(record, RecordSpec):
        return record
    if isinstance(record, str):
        return RecordSpec(template=record)
    if isinstance(record, Mapping):
        template = (
            record.get('template')
            or record.get('number')
            or record.get('text')
            or record.get('sample')
            or record.get('value')
        )
        if not isinstance(template, str):
            raise BackfillSpecError(
                'record #%d is missing a string template (keys: %s)'
                % (index + 1, sorted(record)))
        label = record.get('label') or record.get('name') or record.get('id')
        return RecordSpec(
            template=template,
            label=str(label) if label is not None else None,
            bindings=record.get('bindings') or record.get('positions'),
        )
    raise BackfillSpecError('record #%d has unsupported type %r' % (index + 1, type(record)))


@dataclasses.dataclass(frozen=True)
class _FixedStep:
    multiplier: int
    addend: int


@dataclasses.dataclass(frozen=True)
class _SlotStep:
    slot: str
    transitions: Dict[str, Tuple[int, int]]


Step = Union[_FixedStep, _SlotStep]
Segment = Union[str, 'SlotRef']


@dataclasses.dataclass(frozen=True)
class SlotRef:
    """A render segment that must be replaced by the slot's chosen char."""

    slot: str


@dataclasses.dataclass
class CompiledRecord:
    ref: RowRef
    segments: Tuple[Segment, ...]
    steps: List[Step]
    slot_names: Tuple[str, ...]


def _resolve_bare_slot(
    index: int,
    record: RecordSpec,
    declared: Mapping[str, Tuple[str, ...]],
    placeholder: str,
) -> str:
    if record.bindings and index in record.bindings:
        name = str(record.bindings[index])
    elif placeholder in declared:
        name = placeholder
    elif len(declared) == 1:
        name = next(iter(declared))
    elif not declared:
        raise BackfillSpecError(
            "record %r position %d has a %r blank but no slots were declared"
            % (record.template, index, placeholder))
    else:
        raise BackfillSpecError(
            'record %r position %d has a bare %r blank but several slots are '
            'declared; bind the position explicitly via RecordSpec.bindings '
            'or use {slot_name} markers' % (record.template, index, placeholder))
    if name not in declared:
        raise BackfillSpecError(
            "record %r position %d references undeclared slot %r"
            % (record.template, index, name))
    return name


def _compile_record(
    record: RecordSpec,
    index: int,
    declared: Mapping[str, Tuple[str, ...]],
    placeholder: str,
) -> CompiledRecord:
    ref = RowRef(index=index, label=record.label, template=record.template)
    segments: List[Segment] = []
    steps: List[Step] = []
    used: List[str] = []
    template = record.template
    cursor = 0
    for match in _MARKER_RE.finditer(template):
        if match.start() > cursor:
            _compile_literal_range(
                template, cursor, match.start(), record, declared,
                placeholder, segments, steps, used)
        name = match.group(1)
        if name not in declared:
            raise BackfillSpecError(
                "record %r uses marker {%s} but slot %r is not declared"
                % (template, name, name))
        segments.append(SlotRef(name))
        steps.append(_make_slot_step(name, declared[name]))
        if name not in used:
            used.append(name)
        cursor = match.end()
    if cursor < len(template):
        _compile_literal_range(
            template, cursor, len(template), record, declared,
            placeholder, segments, steps, used)
    return CompiledRecord(
        ref=ref,
        segments=tuple(segments),
        steps=steps,
        slot_names=tuple(used),
    )


def _compile_literal_range(
    text: str,
    start: int,
    end: int,
    record: RecordSpec,
    declared: Mapping[str, Tuple[str, ...]],
    placeholder: str,
    segments: List[Segment],
    steps: List[Step],
    used: List[str],
) -> None:
    for index in range(start, end):
        character = text[index]
        if character == placeholder:
            name = _resolve_bare_slot(index, record, declared, placeholder)
            segments.append(SlotRef(name))
            steps.append(_make_slot_step(name, declared[name]))
            if name not in used:
                used.append(name)
        else:
            segments.append(character)
            multiplier, addend = char_transition(character)
            steps.append(_FixedStep(multiplier, addend))


def _make_slot_step(name: str, domain: Tuple[str, ...]) -> _SlotStep:
    return _SlotStep(
        slot=name,
        transitions={character: char_transition(character) for character in domain},
    )


def _render(segments: Sequence[Segment], assignment: Mapping[str, str]) -> str:
    return ''.join(
        assignment[segment.slot] if isinstance(segment, SlotRef) else segment
        for segment in segments
    )


# ---------------------------------------------------------------------------
# Exact remainder-state solving
# ---------------------------------------------------------------------------

def _advance_states(
    states: Set[int],
    step: Step,
    assigned: Mapping[str, str],
    domains: Mapping[str, Tuple[str, ...]],
) -> Set[int]:
    if isinstance(step, _FixedStep):
        multiplier, addend = step.multiplier, step.addend
        return {(remainder * multiplier + addend) % MODULUS for remainder in states}
    if step.slot in assigned:
        multiplier, addend = step.transitions[assigned[step.slot]]
        return {(remainder * multiplier + addend) % MODULUS for remainder in states}
    next_states: Set[int] = set()
    for character in domains[step.slot]:
        multiplier, addend = step.transitions[character]
        next_states.update(
            (remainder * multiplier + addend) % MODULUS for remainder in states)
    return next_states


def _batch_reachable_ok(
    compiled: Sequence[CompiledRecord],
    assigned: Mapping[str, str],
    domains: Mapping[str, Tuple[str, ...]],
) -> bool:
    """Sound pruning: can the target remainder still be reached per record?

    For unassigned slots the state set unions over every permitted value at
    every occurrence (an occurrence-local relaxation of the shared-slot
    constraint), so absence of the target remainder is a definitive
    impossibility filter using precise modulo-97 states along the segment.
    """
    for record in compiled:
        states = {0}
        for step in record.steps:
            states = _advance_states(states, step, assigned, domains)
        if TARGET_REMAINDER not in states:
            return False
    return True


def _fold_record(record: CompiledRecord, assignment: Mapping[str, str]) -> int:
    remainder = 0
    for step in record.steps:
        if isinstance(step, _FixedStep):
            multiplier, addend = step.multiplier, step.addend
        else:
            multiplier, addend = step.transitions[assignment[step.slot]]
        remainder = (remainder * multiplier + addend) % MODULUS
    return remainder


def _search(
    compiled: Sequence[CompiledRecord],
    slot_order: Sequence[str],
    domains: Mapping[str, Tuple[str, ...]],
    limit: int,
    fixed: Optional[Mapping[str, str]] = None,
) -> List[Dict[str, str]]:
    """Depth-first search over global slot assignments.

    Only compact assignments are kept; no completed strings are stored here.
    The remainder-state reachability filter prunes branches while scanning the
    compiled segments.  Returns at most ``limit`` distinct assignments.
    """
    assigned: Dict[str, str] = dict(fixed or {})
    free_order = [name for name in slot_order if name not in assigned]
    solutions: List[Dict[str, str]] = []

    def dfs(position: int) -> None:
        if len(solutions) >= limit:
            return
        if position == len(free_order):
            if all(
                _fold_record(record, assigned) == TARGET_REMAINDER
                for record in compiled
            ):
                solutions.append(dict(assigned))
            return
        name = free_order[position]
        for character in domains[name]:
            assigned[name] = character
            if _batch_reachable_ok(compiled, assigned, domains):
                dfs(position + 1)
        assigned.pop(name, None)

    dfs(0)
    return solutions


def _order_slots(
    declared: Mapping[str, Tuple[str, ...]],
    compiled: Sequence[CompiledRecord],
) -> List[str]:
    occurrences = {name: 0 for name in declared}
    records_seen = {name: 0 for name in declared}
    for record in compiled:
        for name in record.slot_names:
            occurrences[name] += sum(
                1 for step in record.steps
                if isinstance(step, _SlotStep) and step.slot == name)
            records_seen[name] += 1
    return sorted(
        declared,
        key=lambda name: (
            len(declared[name]),
            -records_seen[name],
            -occurrences[name],
            name,
        ),
    )


# ---------------------------------------------------------------------------
# Library re-read cross-check
# ---------------------------------------------------------------------------

def _verify_row(record: CompiledRecord, assignment: Mapping[str, str], index: int) -> VerifiedRow:
    filled = _render(record.segments, assignment)
    with _relax_int_digit_limit():
        try:
            mod_97_10.validate(filled)
            valid = True
        except Exception:  # noqa: B902 - any library rejection means not verifiable
            valid = False
        remainder = mod_97_10.checksum(filled)
        check_digits = filled[-2:]
        calc_digits = mod_97_10.calc_check_digits(filled[:-2])
    if not valid or remainder != TARGET_REMAINDER or check_digits != calc_digits:
        raise BackfillVerificationError(
            'internal cross-check failed for filling %r (valid=%s, '
            'remainder=%d, check digits=%r, calc=%r)'
            % (filled, valid, remainder, check_digits, calc_digits))
    return VerifiedRow(
        index=index,
        label=record.ref.label,
        template=record.ref.template,
        filled=filled,
        valid=valid,
        remainder=remainder,
        check_digits=check_digits,
        calc_check_digits=calc_digits,
    )


def _build_sheet(
    compiled: Sequence[CompiledRecord],
    assignment: Mapping[str, str],
) -> ExampleSheet:
    rows = [
        _verify_row(record, assignment, record.ref.index)
        for record in compiled
    ]
    return ExampleSheet(assignment=dict(assignment), rows=rows)


# ---------------------------------------------------------------------------
# Conflict diagnosis
# ---------------------------------------------------------------------------

def _record_locally_accepts(
    record: CompiledRecord,
    slot_order: Sequence[str],
    domains: Mapping[str, Tuple[str, ...]],
    slot: str,
    character: str,
) -> bool:
    order = [name for name in slot_order if name in record.slot_names]
    return bool(_search(
        [record], order, domains, limit=1, fixed={slot: character}))


def _diagnose_conflict(
    compiled: Sequence[CompiledRecord],
    slot_order: Sequence[str],
    domains: Mapping[str, Tuple[str, ...]],
) -> Conflict:
    # Deletion-based inclusion-minimal unsat core over original rows.
    core = list(range(len(compiled)))
    for index in range(len(compiled)):
        trial = [j for j in core if j != index]
        if not _search(
            [compiled[j] for j in trial], slot_order, domains, limit=1):
            core = trial

    core_records = [compiled[index] for index in core]
    clashes: List[SlotClash] = []
    for name in slot_order:
        entries: List[ClashEntry] = []
        for record in core_records:
            if name not in record.slot_names:
                continue
            values = [
                character
                for character in domains[name]
                if _record_locally_accepts(
                    record, slot_order, domains, name, character)
            ]
            entries.append(ClashEntry(row=record.ref, values=values))
        if len(entries) >= 2:
            common = set(entries[0].values)
            for entry in entries[1:]:
                common &= set(entry.values)
            if not common:
                clashes.append(SlotClash(slot=name, entries=entries))

    message = _format_conflict_message(core_records, clashes)
    return Conflict(
        message=message,
        core=[record.ref for record in core_records],
        clashes=clashes,
    )


def _format_row_ref(row: RowRef) -> str:
    prefix = '[%d]' % (row.index + 1)
    if row.label:
        return '%s %s (%s)' % (prefix, row.template, row.label)
    return '%s %s' % (prefix, row.template)


def _format_conflict_message(
    core_records: Sequence[CompiledRecord],
    clashes: Sequence[SlotClash],
) -> str:
    lines = [
        '没有对所有样本条同时合法的槽位填法；最小冲突核心包含 %d 条原行：'
        % len(core_records)
    ]
    for record in core_records:
        lines.append('  - 原行 %s' % _format_row_ref(record.ref))
    for clash in clashes:
        requirements = '；'.join(
            '%s 只接受 %s' % (
                _format_row_ref(entry.row),
                '/'.join(entry.values) if entry.values else '无')
            for entry in clash.entries
        )
        lines.append(
            '槽位 %r 的共享字符无法同时满足：%s。' % (clash.slot, requirements))
    if not clashes:
        lines.append(
            '核心行之间存在多槽联动冲突，单槽投影均有候选，但不存在联合赋值。')
    return '\n'.join(lines)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def reconcile(
    records: Iterable[RecordInput],
    slots: SlotInput = None,
    *,
    placeholder: str = DEFAULT_PLACEHOLDER,
    max_examples: int = 2,
) -> Receipt:
    """Reconcile a damaged MOD 97-10 sample batch and return a receipt.

    Parameters
    ----------
    records:
        Sample templates as strings (``?`` blanks and/or ``{slot}``
        markers), :class:`RecordSpec` objects, or mappings with keys
        ``template``/``label``/``bindings``.
    slots:
        Finite domains for the named slots.  Accepts a mapping
        ``{name: allowed_chars}`` (a string is treated as its character
        sequence), a sequence of :class:`SlotSpec`/``(name, allowed)``/
        mapping items, a single domain string/iterable for the default
        ``?`` slot, or a single :class:`SlotSpec`.
    placeholder:
        Character treated as a bare blank (default ``?``).
    max_examples:
        Maximum number of complete example sheets to retain when several
        global solutions exist; at least two are always returned for an
        ambiguous batch.
    """
    if not isinstance(placeholder, str) or len(placeholder) != 1:
        raise BackfillSpecError('placeholder must be a single character')
    if max_examples < 1:
        raise BackfillSpecError('max_examples must be >= 1')

    declared = _coerce_slots(slots)
    record_list = list(records)
    if not record_list:
        raise BackfillSpecError('no sample records provided')
    specs = [_coerce_record(record, index) for index, record in enumerate(record_list)]
    compiled = [
        _compile_record(spec, index, declared, placeholder)
        for index, spec in enumerate(specs)
    ]

    referenced = {name for record in compiled for name in record.slot_names}
    undeclared = referenced - set(declared)
    if undeclared:
        raise BackfillSpecError('referenced but undeclared slots: %s' % sorted(undeclared))
    unused = set(declared) - referenced
    if unused:
        raise BackfillSpecError(
            'declared slots never appear in any record: %s; every slot needs '
            'at least one damaged position' % sorted(unused))

    domains: Dict[str, Tuple[str, ...]] = dict(declared)
    slot_order = _order_slots(domains, compiled)

    # Exact globally-feasible value sets: a value is reported only if some
    # complete assignment over ALL records uses it.
    feasible: Dict[str, List[str]] = {}
    for name in slot_order:
        values: List[str] = []
        for character in domains[name]:
            witness = _search(
                compiled, slot_order, domains, limit=1,
                fixed={name: character})
            if witness:
                values.append(character)
        feasible[name] = values

    slot_receipts = {
        name: SlotReceipt(
            name=name,
            allowed=list(domains[name]),
            occurrences=sum(
                1 for record in compiled
                for step in record.steps
                if isinstance(step, _SlotStep) and step.slot == name),
            feasible=feasible[name],
        )
        for name in slot_order
    }

    any_solution = all(feasible[name] for name in slot_order)
    if not any_solution:
        conflict = _diagnose_conflict(compiled, slot_order, domains)
        return Receipt(
            ok=False,
            placeholder=placeholder,
            record_count=len(compiled),
            slots=slot_receipts,
            examples=[],
            conflicts=[conflict],
        )

    if all(len(values) == 1 for values in feasible.values()):
        assignment = {name: values[0] for name, values in feasible.items()}
        sheet = _build_sheet(compiled, assignment)
        examples = [sheet]
        conflicts: List[Conflict] = []
    else:
        wanted = max(2, max_examples)
        assignments = _search(compiled, slot_order, domains, limit=wanted)
        if len(assignments) < 2:  # exact feasible sets guarantee two witnesses
            raise BackfillVerificationError(
                'ambiguous batch produced fewer than two example sheets')
        examples = [_build_sheet(compiled, assignment) for assignment in assignments]
        conflicts = []

    return Receipt(
        ok=True,
        placeholder=placeholder,
        record_count=len(compiled),
        slots=slot_receipts,
        examples=examples,
        conflicts=conflicts,
    )


# Descriptive alias for callers that prefer the task vocabulary.
backfill = reconcile


def reconcile_batch(spec: Mapping[str, Any], *, max_examples: Optional[int] = None) -> Receipt:
    """Reconcile a batch described by a JSON-safe mapping.

    Accepted keys: ``records`` (or ``samples``/``rows``), ``slots``,
    ``placeholder`` and ``max_examples`` (or ``examples``).
    """
    if not isinstance(spec, Mapping):
        raise BackfillSpecError('batch specification must be a mapping')
    records = spec.get('records') or spec.get('samples') or spec.get('rows')
    if records is None:
        raise BackfillSpecError(
            'batch spec needs a "records" (or "samples") list')
    slots = spec.get('slots')
    placeholder = spec.get('placeholder', DEFAULT_PLACEHOLDER)
    limit = max_examples or spec.get('max_examples') or spec.get('examples') or 2
    return reconcile(
        records,
        slots,
        placeholder=placeholder,
        max_examples=int(limit),
    )


# Batch-spec alias kept alongside the functional entry point.
backfill_batch = reconcile_batch


# ---------------------------------------------------------------------------
# Human-readable receipt rendering
# ---------------------------------------------------------------------------

def format_receipt_text(receipt: Receipt) -> str:
    """Render the receipt as a concise Chinese plain-text report."""
    out: List[str] = []
    out.append('核账回填回执 · ISO 7064 MOD 97-10（末尾校验位保持原样）')
    out.append(
        '批次：%d 条样本，%d 个槽位；整体合法性：%s'
        % (receipt.record_count,
           len(receipt.slots),
           '存在对所有条同时合法的填法' if receipt.ok else '无全局合法填法'))
    out.append('')

    for slot in receipt.slots.values():
        allowed = ''.join(slot.allowed)
        out.append(
            "槽位 %r（出现 %d 次）许可字符：[%s]"
            % (slot.name, slot.occurrences, allowed))
        if slot.feasible:
            out.append('  真正出现过的可填值：[%s]' % ''.join(slot.feasible))
            if slot.determined:
                out.append('  => 只剩一个字符，确定性回填：%s' % slot.value)
            else:
                out.append(
                    '  => 仍有多种可能，下面给出 %d 份完整例单，均可直接用 '
                    'stdnum 校验' % len(receipt.examples))
        else:
            out.append('  真正出现过的可填值：[]（该槽没有任何全局合法取值）')
    out.append('')

    if receipt.ok:
        for number, sheet in enumerate(receipt.examples, start=1):
            assignment_text = ', '.join(
                '%s=%s' % (name, value)
                for name, value in sorted(sheet.assignment.items()))
            out.append('完整例单 %d（槽位赋值 %s；全部经库 validate 重读通过）：'
                       % (number, assignment_text))
            for row in sheet.rows:
                label = ' (%s)' % row.label if row.label else ''
                out.append(
                    '  [%d]%s %s -> %s'
                    % (row.index + 1, label, row.template, row.filled))
                out.append(
                    '       余数=%d（应为 1），校验位=%s 未改，'
                    'calc_check_digits(前缀)=%s，重读 valid=%s'
                    % (row.remainder, row.check_digits,
                       row.calc_check_digits, row.valid))
            out.append('')
    else:
        for conflict in receipt.conflicts:
            out.append(conflict.message)
            out.append('')

    return '\n'.join(out).rstrip() + '\n'


# ---------------------------------------------------------------------------
# Built-in synthetic scenario and command line entry point
# ---------------------------------------------------------------------------

DEMO_RECORDS_A = ['?0000?0000000?98', '?10138']
DEMO_RECORDS_B = DEMO_RECORDS_A + ['?10193']
DEMO_SLOTS = {'?': ['1', '7']}


def run_demo(*, as_json: bool = False) -> str:
    """Run the two synthetic batches from the task statement."""
    first = reconcile(DEMO_RECORDS_A, DEMO_SLOTS)
    second = reconcile(DEMO_RECORDS_B, DEMO_SLOTS)
    if as_json:
        return json.dumps(
            {'batch_one': first.to_dict(), 'batch_two': second.to_dict()},
            ensure_ascii=False, indent=2)
    sections = [
        '=== 试批一：?0000?0000000?98 + ?10138（四个问号同一槽，许可 1/7）===',
        format_receipt_text(first),
        '=== 试批二：再加入 ?10193 ===',
        format_receipt_text(second),
        '结论：批一所有问号统一填 7（长号填 1/7 均过，短号 ?10138 只接受 7）；'
        '批二出现真正冲突原行 ?10138（需 7）与 ?10193（需 1）。',
    ]
    return '\n'.join(sections)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='python -m stdnum.backfill',
        description='只核账的 ISO 7064 MOD 97-10 破损样本回填入口：'
                    '求共享槽位的全局合法填法并出具回执。不带参数时运行任务'
                    '给出的两条纯合成样本场景（等价于 --demo）。')
    parser.add_argument(
        'records', nargs='*',
        help='样本模板，例如 ?0000?0000000?98 ?10138（裸 ? 为默认槽）')
    parser.add_argument(
        '--slot', action='append', default=[], metavar='NAME=CHARS',
        help='声明一个槽位的许可字符，可重复，例如 ?=17 或 main=0123456789')
    parser.add_argument(
        '--allow', default=None,
        help='为默认 ? 槽指定许可字符（等价于 --slot ?=CHARS），例如 17')
    parser.add_argument(
        '--input', '-i', default=None,
        help='JSON 批次文件；用 - 从标准输入读取。JSON 形如 '
             '{"records": ["?10138"], "slots": {"?": ["1","7"]}}')
    parser.add_argument(
        '--json', action='store_true', help='以 JSON 输出回执')
    parser.add_argument(
        '--demo', action='store_true',
        help='运行任务给出的两条纯合成样本场景并打印回执')
    parser.add_argument(
        '--max-examples', type=int, default=2,
        help='多解时最多保留的完整例单数（至少 2 份）')
    return parser


def _slots_from_args(args: argparse.Namespace) -> Dict[str, List[str]]:
    slots: Dict[str, List[str]] = {}
    if args.allow is not None:
        slots[DEFAULT_SLOT_NAME] = list(args.allow)
    for specification in args.slot:
        if '=' not in specification:
            raise BackfillSpecError(
                '--slot 需要 NAME=CHARS 形式，得到 %r' % specification)
        name, chars = specification.split('=', 1)
        name = name.strip()
        if not name:
            raise BackfillSpecError('--slot 的槽名不能为空')
        slots[name] = list(chars)
    return slots


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Command line entry point; returns a process exit code."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        if args.demo:
            output = run_demo(as_json=args.json)
            print(output)
            return 0

        if args.input is not None:
            if args.input == '-':
                spec = json.loads(sys.stdin.read())
            else:
                with open(args.input, 'r', encoding='utf-8') as handle:
                    spec = json.load(handle)
            receipt = reconcile_batch(spec, max_examples=args.max_examples)
        elif args.records:
            slots = _slots_from_args(args)
            if not slots:
                raise BackfillSpecError(
                    '需要通过 --allow 或 --slot 提供各槽位的有限许可字符')
            receipt = reconcile(
                args.records, slots, max_examples=args.max_examples)
        else:
            # Bare invocation: showcase and verify the task's synthetic batch.
            output = run_demo(as_json=args.json)
            print(output)
            return 0

        if args.json:
            print(receipt.to_json())
        else:
            print(receipt.format_text(), end='')
        return 0 if receipt.ok else 3
    except (BackfillError, json.JSONDecodeError, OSError) as exc:
        print('backfill: %s' % exc, file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
