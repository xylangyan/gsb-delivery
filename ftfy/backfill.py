"""
Backfill preview for records that are cleaned with ftfy before ingest.

Some pipelines keep the original UTF-8 bytes of a field on file, and may only
rewrite a handful of supplier-approved byte ranges (for example, branch codes
left behind by an old harvester). Each editable range comes with a list of
replacement spellings the supplier has signed off on, plus a review cost for
actually using each spelling. Editors have also confirmed the cleaned text
that the whole field should read back as.

:func:`preview_backfill` tries the approved combinations, cheapest first. A
combination "reads back" when its patched bytes decode as strict UTF-8 and a
single :func:`ftfy.fix_and_explain` call with the record's own
TextFixerConfig reproduces the confirmed cleaned text exactly.

- If the cheapest combinations that read back produce one unique byte
  string, the preview is "ready" and carries those backfill bytes and the
  chosen spellings.
- If several distinct byte strings tie at the lowest total review cost, the
  preview is "needs_confirmation" (left for a human to confirm), and it reports
  which ranges disagree and which spellings actually appear in the tied
  combinations.
- If no combination reads back, the preview is "needs_review".

Because the preview is computed from the current inputs only, re-running it
after the supplier issues, revokes, or reprices spellings reflects the
updated list immediately.

    >>> field = 'CafÃ© | I | E'.encode('utf-8')
    >>> config = TextFixerConfig(
    ...     unescape_html=True,
    ...     restore_byte_a0=False,
    ...     replace_lossy_sequences=False,
    ...     decode_inconsistent_utf8=False,
    ... )
    >>> ranges = [
    ...     EditableRange(10, 11, (
    ...         ReplacementOption('&ETH;&#161;', 0),
    ...         ReplacementOption('Ğ¡', 2),
    ...     )),
    ...     EditableRange(14, 15, (
    ...         ReplacementOption('Ğ€', 0),
    ...         ReplacementOption('Ð€', 1),
    ...     )),
    ... ]
    >>> preview = preview_backfill(field, ranges, 'Café | С | Ѐ', config)
    >>> preview.status
    'ready'
    >>> preview.total_cost
    1
    >>> preview.backfill_bytes
    b'Caf\\xc3\\x83\\xc2\\xa9 | &ETH;&#161; | \\xc3\\x90\\xe2\\x82\\xac'
    >>> preview.choices
    ('&ETH;&#161;', 'Ð€')

The cheapest spelling of each range on its own is not always part of the
cheapest working combination: ftfy picks one consistent re-encoding for the
whole field, so the spellings have to be compatible with each other. In this
example, using 'Ğ€' in the second range would force a different decoding
than the '&ETH;&#161;' entity spelling of the first range, so the confirmed
text only reads back with the slightly more expensive 'Ð€'.
"""

from __future__ import annotations

import heapq
import math
from typing import Literal, NamedTuple, Sequence, Union

from ftfy import TextFixerConfig, fix_and_explain

BackfillStatus = Literal["ready", "needs_confirmation", "needs_review"]

#: Status value when the lowest-cost reading-back combinations produce a single
#: unique byte string, which is returned as the backfill bytes.
READY: BackfillStatus = "ready"

#: Status value when several distinct byte strings tie at the lowest total
#: review cost, so a human has to confirm which one to backfill.
NEEDS_CONFIRMATION: BackfillStatus = "needs_confirmation"

#: Status value when no approved combination reads back as the confirmed
#: cleaned text, so the record stays in the to-be-checked state.
NEEDS_REVIEW: BackfillStatus = "needs_review"


class ReplacementOption(NamedTuple):
    """
    One supplier-approved way to rewrite an editable range, and the review
    cost of using it. `replacement` is text; it is encoded as UTF-8 when
    building candidate backfill bytes. `cost` must be a non-negative number.
    """

    replacement: str
    cost: float


class EditableRange(NamedTuple):
    """
    A byte range [start, end) of the original UTF-8 field that may be
    rewritten, together with the approved replacement options. Ranges of one
    record must not overlap.
    """

    start: int
    end: int
    options: tuple[ReplacementOption, ...]


class RangeDisagreement(NamedTuple):
    """
    Reports one editable range where the lowest-cost reading-back
    combinations disagree. `range_index` refers to the position of the range
    in the input list, and `replacements` lists the spellings that actually
    appear in those tied combinations.
    """

    range_index: int
    replacements: tuple[str, ...]


class BackfillPreview(NamedTuple):
    """
    The result of :func:`preview_backfill`.

    - `status`: one of "ready", "needs_confirmation", or "needs_review".
    - `total_cost`: the lowest total review cost among combinations that
      read back as the confirmed cleaned text, or None if there are none.
    - `backfill_bytes`: the bytes to backfill when the status is "ready",
      else None.
    - `choices`: the spelling chosen for each input range when the status is
      "ready", aligned with the input order, else None.
    - `disagreements`: one entry per range where the tied lowest-cost
      combinations disagree; empty unless the status is "needs_confirmation".
    """

    status: BackfillStatus
    total_cost: float | None
    backfill_bytes: bytes | None
    choices: tuple[str, ...] | None
    disagreements: tuple[RangeDisagreement, ...]


#: Input forms accepted for a replacement option: a ReplacementOption, or a
#: plain (replacement, cost) pair.
ReplacementOptionLike = Union[ReplacementOption, "tuple[str, float]"]

#: Input forms accepted for an editable range: an EditableRange, or a plain
#: (start, end, options) triple.
EditableRangeLike = Union[
    EditableRange, "tuple[int, int, Sequence[ReplacementOptionLike]]"
]


def _normalize_option(option: ReplacementOptionLike, range_index: int) -> ReplacementOption:
    """
    Accept a ReplacementOption or a (replacement, cost) pair, and validate it.
    """
    try:
        replacement, cost = option
    except (TypeError, ValueError):
        msg = f"option {option!r} in range {range_index} is not a (replacement, cost) pair"
        raise TypeError(msg) from None
    if not isinstance(replacement, str):
        msg = f"replacement {replacement!r} in range {range_index} is not a string"
        raise TypeError(msg)
    if isinstance(cost, bool) or not isinstance(cost, (int, float)):
        msg = f"review cost {cost!r} in range {range_index} is not a number"
        raise TypeError(msg)
    if math.isnan(cost):
        msg = f"review cost {cost!r} in range {range_index} is NaN"
        raise ValueError(msg)
    if cost < 0:
        msg = f"review cost {cost!r} in range {range_index} is negative"
        raise ValueError(msg)
    return ReplacementOption(replacement, cost)


def _normalize_range(editable_range: EditableRangeLike, range_index: int) -> EditableRange:
    """
    Accept an EditableRange or a (start, end, options) triple, and validate it.
    """
    try:
        start, end, options = editable_range
    except (TypeError, ValueError):
        msg = (
            f"editable range {editable_range!r} is not a "
            "(start, end, options) triple"
        )
        raise TypeError(msg) from None
    if isinstance(start, bool) or not isinstance(start, int):
        msg = f"range {range_index} has a non-integer start: {start!r}"
        raise TypeError(msg)
    if isinstance(end, bool) or not isinstance(end, int):
        msg = f"range {range_index} has a non-integer end: {end!r}"
        raise TypeError(msg)
    normalized = tuple(
        _normalize_option(option, range_index) for option in options
    )
    return EditableRange(start, end, normalized)


def _dedupe_options(options: tuple[ReplacementOption, ...]) -> tuple[ReplacementOption, ...]:
    """
    Merge options whose replacements encode to the same UTF-8 bytes (they
    produce identical backfill bytes), keeping the cheapest spelling, and
    sort the remaining options by review cost.
    """
    by_bytes: dict[bytes, ReplacementOption] = {}
    for option in options:
        key = option.replacement.encode("utf-8")
        previous = by_bytes.get(key)
        if previous is None or option.cost < previous.cost:
            by_bytes[key] = option
    return tuple(sorted(by_bytes.values(), key=lambda option: option.cost))


def preview_backfill(
    original_bytes: bytes | bytearray,
    editable_ranges: Sequence[EditableRangeLike],
    cleaned_text: str,
    config: TextFixerConfig | None = None,
) -> BackfillPreview:
    """
    Preview how a field could be backfilled with supplier-approved
    replacement spellings, choosing the cheapest combination that ftfy reads
    back as the confirmed cleaned text.

    - `original_bytes`: the original UTF-8 bytes of the field, as signed
      into the holdings manifest.
    - `editable_ranges`: the non-overlapping byte ranges that may be
      rewritten. Each range is an :class:`EditableRange` or a
      ``(start, end, options)`` triple, where each option is a
      :class:`ReplacementOption` or a ``(replacement, cost)`` pair.
    - `cleaned_text`: the editor-confirmed cleaned text of the whole field.
    - `config`: the record's own TextFixerConfig. If omitted, the default
      configuration is used.

    Every combination of approved spellings is turned into candidate bytes
    by splicing the UTF-8 encoding of the chosen spellings into the original
    bytes, leaving all bytes outside the ranges untouched. A combination
    "reads back" when the candidate decodes as strict UTF-8 and one
    :func:`fix_and_explain` call with `config` returns text equal to
    `cleaned_text`.

    Returns a :class:`BackfillPreview`; see its fields for the possible
    outcomes. Combinations are enumerated in increasing total review cost,
    so records with hundreds of editable ranges are usually decided after
    checking only a handful of combinations.
    """
    if isinstance(original_bytes, str):
        msg = (
            "preview_backfill takes the original field as UTF-8 bytes, "
            "not as decoded text"
        )
        raise TypeError(msg)
    if not isinstance(original_bytes, (bytes, bytearray)):
        msg = f"original_bytes must be bytes, not {type(original_bytes).__name__}"
        raise TypeError(msg)
    if not isinstance(cleaned_text, str):
        msg = f"cleaned_text must be a string, not {type(cleaned_text).__name__}"
        raise TypeError(msg)
    if config is None:
        config = TextFixerConfig()

    original = bytes(original_bytes)
    ranges = [
        _normalize_range(editable_range, range_index)
        for range_index, editable_range in enumerate(editable_ranges)
    ]

    # Validate the byte ranges: in bounds and non-overlapping.
    for range_index, editable_range in enumerate(ranges):
        if not 0 <= editable_range.start <= editable_range.end <= len(original):
            msg = (
                f"range {range_index} [{editable_range.start}, {editable_range.end}) "
                f"is out of bounds for a field of {len(original)} bytes"
            )
            raise ValueError(msg)
    spliced_order = sorted(range(len(ranges)), key=lambda i: ranges[i].start)
    previous_end = 0
    for i in spliced_order:
        if ranges[i].start < previous_end:
            msg = (
                f"editable ranges overlap: [{ranges[i].start}, {ranges[i].end}) "
                f"starts before byte {previous_end}"
            )
            raise ValueError(msg)
        previous_end = ranges[i].end

    # Prepare the options of each range: deduplicated by the bytes they
    # produce, sorted by review cost.
    spellings: list[tuple[str, ...]] = []
    byte_options: list[tuple[bytes, ...]] = []
    costs: list[tuple[float, ...]] = []
    for editable_range in ranges:
        options = _dedupe_options(editable_range.options)
        spellings.append(tuple(option.replacement for option in options))
        byte_options.append(
            tuple(option.replacement.encode("utf-8") for option in options)
        )
        costs.append(tuple(option.cost for option in options))

    num_ranges = len(ranges)
    if any(len(options) == 0 for options in byte_options):
        # A range with no approved spellings can never be filled in.
        return BackfillPreview(NEEDS_REVIEW, None, None, None, ())

    def build_bytes(state: tuple[int, ...]) -> bytes:
        parts = []
        pos = 0
        for i in spliced_order:
            parts.append(original[pos : ranges[i].start])
            parts.append(byte_options[i][state[i]])
            pos = ranges[i].end
        parts.append(original[pos:])
        return b"".join(parts)

    def read_back(state: tuple[int, ...]) -> bytes | None:
        """
        If this combination reads back as the confirmed cleaned text, return
        its candidate bytes; otherwise return None.
        """
        candidate = build_bytes(state)
        try:
            decoded = candidate.decode("utf-8")
        except UnicodeDecodeError:
            return None
        if fix_and_explain(decoded, config).text == cleaned_text:
            return candidate
        return None

    # Enumerate combinations in increasing total review cost, best first.
    # From each visited combination, the successors raise one range's choice
    # to the next-cheapest spelling, so every combination is reachable and
    # total costs pop off the heap in non-decreasing order. The first
    # combination that reads back therefore has the lowest possible cost.
    #
    # Once that lowest cost is known, the remaining work is the tie
    # analysis: finding every spelling that appears in a reading-back
    # combination of the lowest cost. A spelling can only appear if its
    # extra cost over the cheapest spelling of its range fits in the
    # remaining slack, and combinations whose spellings have all been
    # observed already cannot change the analysis, so both are skipped.
    base_state = (0,) * num_ranges
    base_cost: float = sum(option_costs[0] for option_costs in costs)
    # Heap entries are (total cost, covers-new flag, counter, state). The
    # flag makes combinations that could add a new spelling to the tie
    # analysis pop before combinations that cannot.
    heap: list[tuple[float, int, int, tuple[int, ...]]] = [(base_cost, 0, 0, base_state)]
    seen = {base_state}
    counter = 1
    best_cost: float | None = None
    first_state: tuple[int, ...] | None = None
    first_candidate: bytes | None = None
    # The spellings seen in reading-back combinations of the lowest cost,
    # per range, as UTF-8 bytes.
    observed: list[set[bytes]] = [set() for _unused in ranges]
    # The spellings that could possibly appear in a combination of the
    # lowest cost, per range, as UTF-8 bytes. Computed once the lowest cost
    # is known.
    possible: list[set[bytes]] = []

    def covers_new(state: tuple[int, ...]) -> bool:
        return any(
            byte_options[i][state[i]] not in observed[i] for i in range(num_ranges)
        )

    while heap:
        cost, _flag, _count, state = heapq.heappop(heap)
        if best_cost is not None:
            if cost > best_cost:
                break
            if not covers_new(state):
                # This combination cannot add a spelling to the tie
                # analysis, so skip it entirely, successors included: any
                # combination that would add a new spelling is also
                # reachable through combinations that add that spelling.
                continue
        candidate = read_back(state)
        if candidate is not None:
            if best_cost is None:
                best_cost = cost
                slack = best_cost - base_cost
                possible = [
                    {
                        byte_options[i][j]
                        for j in range(len(costs[i]))
                        if costs[i][j] - costs[i][0] <= slack
                    }
                    for i in range(num_ranges)
                ]
            if first_state is None:
                first_state = state
                first_candidate = candidate
            for i in range(num_ranges):
                observed[i].add(byte_options[i][state[i]])
            if all(observed[i] >= possible[i] for i in range(num_ranges)):
                # Every spelling that could appear in a lowest-cost
                # combination has already been seen in a reading-back one,
                # so the tie analysis cannot change anymore.
                break
        for i in range(num_ranges):
            if state[i] + 1 < len(costs[i]):
                next_cost = cost + costs[i][state[i] + 1] - costs[i][state[i]]
                if best_cost is not None and next_cost > best_cost:
                    continue
                next_state = state[:i] + (state[i] + 1,) + state[i + 1 :]
                if next_state not in seen:
                    seen.add(next_state)
                    flag = 0 if best_cost is None or covers_new(next_state) else 1
                    heapq.heappush(heap, (next_cost, flag, counter, next_state))
                    counter += 1

    if best_cost is None or first_state is None or first_candidate is None:
        return BackfillPreview(NEEDS_REVIEW, None, None, None, ())

    if all(len(used) == 1 for used in observed):
        # All lowest-cost reading-back combinations produce the same bytes
        # (after deduplication, that also means they are the same
        # combination), so the backfill bytes are unique.
        choices = tuple(spellings[i][first_state[i]] for i in range(num_ranges))
        return BackfillPreview(READY, best_cost, first_candidate, choices, ())

    # Several distinct byte strings tie at the lowest cost. Report the
    # ranges where they disagree, listing the spellings that actually appear
    # in the tied combinations.
    disagreements = []
    for i in range(num_ranges):
        if len(observed[i]) > 1:
            tied_spellings = tuple(
                spelling
                for spelling, spelling_bytes in zip(spellings[i], byte_options[i])
                if spelling_bytes in observed[i]
            )
            disagreements.append(RangeDisagreement(i, tied_spellings))
    return BackfillPreview(
        NEEDS_CONFIRMATION, best_cost, None, None, tuple(disagreements)
    )
