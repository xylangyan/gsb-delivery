"""Align original segments to a slot schema and resolve a class code table."""

import itertools
from dataclasses import dataclass, field
from typing import Iterable, Mapping, Sequence, Union

from x12.parser.loop import Loop
from x12.parser.segment import Segment
from x12.schema.schema import Segment as SegmentSchema
from x12.schema.schema import Usage

Tokens = Sequence[str]
SegmentInput = Union[str, Segment, Tokens]
CodeTable = Mapping[str, str]


def tokens_of(segment: SegmentInput) -> list[str]:
    """Return the tokens of a string, a parsed segment or a token sequence."""

    if isinstance(segment, Segment):
        return list(segment.elements)
    if isinstance(segment, str):
        return segment.split("*")
    return list(segment)


def translate(
    tokens: Tokens, code_table: CodeTable, element_index: int = 1
) -> list[str]:
    """
    Replace the designated reference element by one simultaneous table lookup.

    The original code is read, replaced and never looked up again, so a
    translation result is not fed into a subsequent replacement.
    """

    translated = list(tokens)
    if element_index < len(translated):
        original = translated[element_index]
        translated[element_index] = code_table.get(original, original)
    return translated


@dataclass(frozen=True)
class TranslationOption:
    """Allowed standard-code candidates for one original code."""

    code: str
    candidates: tuple[str, ...]
    element_index: int = 1

    def __post_init__(self):
        if self.code not in self.candidates:
            object.__setattr__(
                self, "candidates", tuple(self.candidates) + (self.code,)
            )


def translation_options(
    options: Iterable[TranslationOption | tuple[str, Sequence[str]]],
    element_index: int = 1,
) -> list[TranslationOption]:
    """Normalize shorthand ``(code, candidates)`` options."""

    res = []
    for option in options:
        if isinstance(option, TranslationOption):
            res.append(option)
        else:
            code, candidates = option
            res.append(TranslationOption(code, tuple(candidates), element_index))
    return res


@dataclass(frozen=True)
class Alignment:
    """Slot occupied by each original segment, in original segment order."""

    slots: tuple[int, ...]
    slot_names: tuple[str, ...]

    @property
    def positions(self) -> tuple[int, ...]:
        """One-based slot numbers for human readable reports."""

        return tuple(slot + 1 for slot in self.slots)


def _is_required(slot: SegmentSchema) -> bool:
    return slot.usage == Usage.REQUIRED


def _skipped_are_optional(
    slots: Sequence[SegmentSchema], start: int, end: int
) -> bool:
    return all(not _is_required(slots[index]) for index in range(start, end))


def _align_tokens(
    translated: Sequence[Tokens], slots: Sequence[SegmentSchema]
) -> tuple[int, ...] | None:
    """
    Find the lexicographically first valid slot sequence.

    Slots are indexed from zero.  Every segment occupies exactly one slot;
    segment order is preserved.  A required slot must be occupied at least
    once, a unique slot at most once and a non-unique slot any number of
    times.  Returning ``None`` means that no full alignment exists.
    """

    if len(translated) == 0:
        return None if any(_is_required(slot) for slot in slots) else ()

    segment_count = len(translated)
    slot_count = len(slots)
    dead: set[tuple[int, int]] = set()

    def search(segment_index: int, last_slot: int) -> tuple[int, ...] | None:
        state = (segment_index, last_slot)
        if state in dead:
            return None

        if segment_index == segment_count:
            if not _skipped_are_optional(slots, last_slot + 1, slot_count):
                dead.add(state)
                return None
            return ()

        for slot_index in range(max(last_slot, 0), slot_count):
            if slot_index == last_slot:
                if slots[slot_index].unique:
                    continue
            elif not _skipped_are_optional(slots, last_slot + 1, slot_index):
                continue

            if not slots[slot_index].matches(list(translated[segment_index])):
                continue

            suffix = search(segment_index + 1, slot_index)
            if suffix is not None:
                return (slot_index,) + suffix

        dead.add(state)
        return None

    return search(0, -1)


def align_tokens(
    translated: Sequence[Tokens], slots: Sequence[SegmentSchema]
) -> Alignment | None:
    """Align already translated segment tokens against a slot table."""

    indices = _align_tokens(translated, slots)
    if indices is None:
        return None
    return Alignment(indices, tuple(slots[index].name for index in indices))


def align_segments(
    segments: Sequence[SegmentInput],
    slots: Sequence[SegmentSchema],
    code_table: CodeTable | None = None,
    element_index: int = 1,
) -> Alignment | None:
    """Align original segments against a slot table under a code table."""

    code_table = code_table or {}
    return align_tokens(
        [
            translate(tokens_of(segment), code_table, element_index)
            for segment in segments
        ],
        slots,
    )


@dataclass(frozen=True)
class Transaction:
    """One transaction's ordered original segments."""

    id: str
    segments: tuple[SegmentInput, ...]
    style: str | None = None


@dataclass(frozen=True)
class PendingReason:
    """A slot or missing-slot position that blocks completion."""

    slot_index: int
    slot_name: str
    detail: str

    @property
    def position(self) -> int:
        return self.slot_index + 1


@dataclass(frozen=True)
class Accepted:
    transaction: Transaction
    alignment: Alignment


@dataclass(frozen=True)
class Pending:
    transaction: Transaction
    reason: PendingReason


@dataclass
class BatchResult:
    code_table: dict[str, str]
    accepted: list[Accepted] = field(default_factory=list)
    pending: list[Pending] = field(default_factory=list)

    @property
    def corrections(self) -> dict[str, str]:
        """Only the original codes that the chosen table translates."""

        return {
            original: standard
            for original, standard in self.code_table.items()
            if original != standard
        }

    @property
    def accepted_ids(self) -> list[str]:
        return [item.transaction.id for item in self.accepted]

    @property
    def pending_ids(self) -> list[str]:
        return [item.transaction.id for item in self.pending]

    def report(self) -> str:
        """Render the class table, approved slots and pending blocks."""

        res = [
            "code table: "
            + (", ".join(f"{old}->{new}" for old, new in self.code_table.items()))
            if self.code_table
            else "code table: none",
            "approved: " + ", ".join(self.accepted_ids),
        ]
        for item in self.accepted:
            slots = " ".join(
                f"{segment}+{position}"
                for segment, position in zip(
                    item.alignment.slot_names, item.alignment.positions
                )
            )
            res.append(f"  {item.transaction.id}: {slots}")
        res.append("pending: " + (", ".join(self.pending_ids) or "none"))
        for item in self.pending:
            res.append(f"  {item.transaction.id}: {item.reason.detail}")
        return "\n".join(res)


def _style_key(transaction: Transaction) -> tuple[str, tuple]:
    """
    Shape of a transaction independent of its original codes.

    Repeated shapes share this key even when their code positions carry
    different original codes.
    """

    if transaction.style is not None:
        return ("style", transaction.style)
    shape = tuple(
        tuple(
            "{}" if index == 1 else token
            for index, token in enumerate(tokens_of(segment)))
        for segment in transaction.segments
    )
    return ("shape", shape)


def _translated(
    transaction: Transaction, table: CodeTable, element_index: int
) -> tuple[tuple[str, ...], ...]:
    return tuple(
        tuple(translate(tokens_of(segment), table, element_index))
        for segment in transaction.segments
    )


def _diagnose(
    translated: Sequence[Tokens],
    slots: Sequence[SegmentSchema],
) -> PendingReason:
    """Return one slot or missing-slot position that blocks completion."""

    for slot_index, slot in enumerate(slots):
        if not _is_required(slot):
            continue
        if not any(slot.matches(list(tokens)) for tokens in translated):
            return PendingReason(
                slot_index,
                slot.name,
                f"required slot {slot_index + 1} ({slot.name}) has no matching segment",
            )

    for slot_index, slot in enumerate(slots):
        if not _is_required(slot):
            continue
        relaxed = list(slots)
        relaxed[slot_index] = SegmentSchema(
            slot.name, Usage.OPTIONAL, slot.predicate, slot.unique
        )
        if _align_tokens(translated, relaxed) is not None:
            return PendingReason(
                slot_index,
                slot.name,
                f"required slot {slot_index + 1} ({slot.name}) is left empty",
            )

    relaxed = [
        SegmentSchema(slot.name, Usage.OPTIONAL, slot.predicate, slot.unique)
        for slot in slots
    ]
    indices = _align_tokens(translated, relaxed)
    if indices is None:
        return PendingReason(
            0,
            slots[0].name if slots else "",
            "original segments cannot be placed in slot order",
        )

    occupied = set(indices)
    for slot_index, slot in enumerate(slots):
        if _is_required(slot) and slot_index not in occupied:
            return PendingReason(
                slot_index,
                slot.name,
                f"required slot {slot_index + 1} ({slot.name}) cannot be filled "
                "together with the other required slots",
            )

    slot_index = min(len(slots) - 1, max(indices, default=0))
    return PendingReason(
        slot_index,
        slots[slot_index].name if slots else "",
        f"required slot {slot_index + 1} remains unfilled",
    )


def transaction_from_loop(
    transaction_id: str,
    loop: Loop,
    style: str | None = None,
) -> Transaction:
    """Build a transaction from a parsed loop whose segment slots apply."""

    return Transaction(
        transaction_id,
        tuple(tuple(segment.elements) for segment in loop.segments),
        style,
    )


def resolve_batch(
    transactions: Sequence[Transaction],
    slots: Sequence[SegmentSchema],
    options: Iterable[TranslationOption | tuple[str, Sequence[str]]],
    element_index: int = 1,
) -> BatchResult:
    """
    Choose one class-wide code table and align every transaction.

    The table maximizes approved transactions, then minimizes the number of
    original codes translated away from themselves.  Remaining ties are
    resolved by the handover order of original codes and their candidate
    order, taking the first table encountered.
    """

    normalized = translation_options(options, element_index)
    occurring = {
        tokens_of(segment)[option.element_index]
        for transaction in transactions
        for segment in transaction.segments
        for option in normalized
        if option.element_index < len(tokens_of(segment))
    }
    usable = [option for option in normalized if option.code in occurring]
    identity = {option.code: option.code for option in normalized}

    style_keys = {
        id(transaction): _style_key(transaction) for transaction in transactions
    }
    grouped: dict[tuple, list[Transaction]] = {}
    for transaction in transactions:
        grouped.setdefault(style_keys[id(transaction)], []).append(transaction)

    best_table: dict[str, str] | None = None
    best_score: tuple[int, int] | None = None
    cache: dict[tuple, Alignment | None] = {}

    combinations = itertools.product(
        *(option.candidates for option in usable)
    ) if usable else [()]
    for combination in combinations:
        table = dict(identity)
        for option, candidate in zip(usable, combination):
            table[option.code] = candidate

        approved = 0
        for members in grouped.values():
            for member in members:
                translated = _translated(member, table, element_index)
                cache_key = (style_keys[id(member)], translated)
                if cache_key not in cache:
                    cache[cache_key] = align_tokens(translated, slots)
                if cache[cache_key] is not None:
                    approved += 1

        changed = sum(1 for option in usable if table[option.code] != option.code)
        score = (approved, -changed)
        if best_score is None or score > best_score:
            best_score = score
            best_table = table

        if best_score == (len(transactions), 0):
            break

    final_table = dict(identity)
    if best_table is not None:
        final_table = {option.code: best_table[option.code] for option in usable}
    result = BatchResult(final_table)
    final_cache: dict[tuple, Alignment | None] = {}
    for transaction in transactions:
        style = style_keys[id(transaction)]
        translated = _translated(transaction, final_table, element_index)
        cache_key = (style, translated)
        if cache_key not in final_cache:
            final_cache[cache_key] = align_tokens(translated, slots)
        alignment = final_cache[cache_key]
        if alignment is not None:
            result.accepted.append(Accepted(transaction, alignment))
        else:
            result.pending.append(
                Pending(transaction, _diagnose(translated, slots))
            )
    return result
