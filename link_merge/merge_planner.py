"""Planner for merging checked HTML fragments into one local Markdown volume.

The frozen html2text converter is never modified.  This module only *simulates*
its reference-link bookkeeping (the exact rules in
html2text/__init__.py: previousIndex / acount / the ``self.a`` flush logic) so
that the cheapest admissible shared href literal can be chosen before any
conversion happens.  Numbers are never assigned by hand: every number in the
plan comes out of the simulated ``acount`` allocation, and the chosen merged
HTML is afterwards re-checked through the real converter.

Facts modelled from the sign-off sheets:
  * each original link keeps its own position, visible text and fixed title;
  * only the approved alternative href writings are candidates, each with an
    edit cost, and every candidate must resolve (urljoin against the merged
    base URL) to the link's original target;
  * some links carry signed constraints (actual reference number, total
    footnote cap, already-emitted in-paragraph footnote position).

The planner reuses a fragment-start state snapshot (next acount, live pending
footnotes, already-emitted counts) through memoisation, so a whole volume is
never rendered once per combination.
"""

from copy import deepcopy
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple, Union
import urllib.parse as urlparse


# --------------------------------------------------------------------------- #
# Input model
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Variant:
    """One approved way to write the href, in sign-off (approval) order."""

    href: str
    cost: int
    approval_index: int


@dataclass
class Link:
    link_id: str
    fragment: str
    position: int                       # global reading order across the volume
    visible_text: str
    original_target: str                # urljoin of the original href, verified
    variants: List[Variant]
    title: Optional[str] = None         # None == no title attribute at all
    forced_number: Optional[int] = None
    forced_emit_label: Optional[str] = None
    forced_footnote_ordinal: Optional[int] = None


@dataclass(frozen=True)
class Flush:
    """A paragraph boundary that really emits pending footnotes when the
    conversion uses links_each_paragraph=True."""

    label: str
    position: int


Event = Union["Link", "Flush"]


@dataclass
class Constraint:
    max_footnote_count: Optional[int] = None


# --------------------------------------------------------------------------- #
# Converter-state simulation (mirrors the frozen html2text logic)
# --------------------------------------------------------------------------- #
def title_key(title: Optional[str]) -> str:
    # previousIndex distinguishes "no title attribute" from an actual title.
    return "__NO_TITLE__" if title is None else title


def dedup_key(href: str, title: Optional[str]) -> Tuple[str, str]:
    return href, title_key(title)


@dataclass
class Record:
    count: int
    href: str
    title: Optional[str]
    emit_label: Optional[str] = None
    emit_ordinal: Optional[int] = None
    members: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class State:
    acount: int
    # (dedup key, count, member link ids) in insertion order
    pending: Tuple[Tuple[Tuple[str, str], int, Tuple[str, ...]], ...]
    emitted: Tuple[int, ...]            # counts already flushed
    ordinal: int                        # footnotes emitted so far

    def fingerprint(self) -> Tuple:
        # Exact snapshot of the converter's numbering / active-footnote state;
        # reusable at a fragment start without rendering the volume again.
        return self.acount, self.pending, self.emitted, self.ordinal


class SimulationFailure(Exception):
    """Raised when a signed fact cannot be held; category says which one."""

    def __init__(self, category: str, detail: str):
        super().__init__(f"{category}: {detail}")
        self.category = category
        self.detail = detail


class MergePlanner:
    def __init__(
        self,
        base_url: str,
        events: Sequence[Event],
        links_each_paragraph: bool,
        constraint: Optional[Constraint] = None,
    ):
        self.base_url = base_url
        self.events = events
        self.links_each_paragraph = links_each_paragraph
        self.constraint = constraint or Constraint()
        self.link_index = {
            e.link_id: e for e in events if isinstance(e, Link)
        }
        self._memo: Dict[Tuple, Optional[dict]] = {}

    # -- target integrity: a candidate is real only if urljoin holds -------- #
    def resolved(self, href: str) -> str:
        return urlparse.urljoin(self.base_url, href)

    def _admissible_variants(self, link: Link) -> List[Variant]:
        ok = [
            v for v in link.variants
            if self.resolved(v.href) == link.original_target
        ]
        if not ok:
            # URL shape similarity is not a fact: the joined target must be
            # exactly the original one.
            raise SimulationFailure(
                "original-target-unholdable",
                f"link {link.link_id}: no approved href resolves to "
                f"{link.original_target}",
            )
        return ok

    # -- simulation --------------------------------------------------------- #
    @staticmethod
    def _initial_state() -> State:
        return State(0, (), (), 0)

    def _close_anchor(
        self, state: State, records: Dict[int, Record], link: Link, href: str
    ) -> Tuple[State, int]:
        """Mirror handle_tag('a', start=False): previousIndex then acount++."""
        key = dedup_key(href, link.title)
        for pkey, count, _members in state.pending:
            if pkey == key:
                records[count].members.append(link.link_id)
                if (link.forced_number is not None
                        and count != link.forced_number):
                    raise SimulationFailure(
                        "number-allocation",
                        f"link {link.link_id}: signed number "
                        f"{link.forced_number} but literal {href!r} "
                        f"allocates {count}",
                    )
                return state, count

        count = state.acount + 1
        records[count] = Record(count, href, link.title, members=[link.link_id])
        pending = state.pending + ((key, count, (link.link_id,)),)
        new_state = State(count, pending, state.emitted, state.ordinal)
        if (link.forced_number is not None
                and count != link.forced_number):
            raise SimulationFailure(
                "number-allocation",
                f"link {link.link_id}: signed number {link.forced_number} "
                f"but literal {href!r} allocates {count}",
            )
        return new_state, count

    def _flush(
        self, state: State, records: Dict[int, Record], label: str
    ) -> State:
        if not self.links_each_paragraph or not state.pending:
            return state
        emitted = list(state.emitted)
        ordinal = state.ordinal
        for _key, count, members in state.pending:   # insertion == number order
            required = {
                self.link_index[m].forced_emit_label
                for m in members
                if self.link_index[m].forced_emit_label is not None
            }
            if required and label not in required:
                raise SimulationFailure(
                    "footnote-emission",
                    f"record [{count}] signed for emission at "
                    f"{sorted(required)} but boundary {label!r} emits it",
                )
            ordinal += 1
            record = records[count]
            record.emit_label = label
            record.emit_ordinal = ordinal
            emitted.append(count)
        # A real paragraph flush emits every live footnote: none stay pending.
        return State(state.acount, (), tuple(emitted), ordinal)

    def _emit_at_end(self, state: State, records: Dict[int, Record]) -> int:
        ordinal = state.ordinal
        for _key, count, members in state.pending:
            required = {
                self.link_index[m].forced_emit_label
                for m in members
                if self.link_index[m].forced_emit_label is not None
            }
            if required and "end" not in required:
                raise SimulationFailure(
                    "footnote-emission",
                    f"record [{count}] signed for {sorted(required)} but only "
                    f"the end-of-volume flush remains",
                )
            ordinal += 1
            record = records[count]
            record.emit_label = "end"
            record.emit_ordinal = ordinal
        return ordinal

    def _check_ordinals_and_cap(self, records: Dict[int, Record],
                                total: int) -> None:
        if (self.constraint.max_footnote_count is not None
                and total > self.constraint.max_footnote_count):
            raise SimulationFailure(
                "footnote-cap",
                f"{total} footnotes emitted, sheet allows "
                f"{self.constraint.max_footnote_count}",
            )
        for link in self.link_index.values():
            if link.forced_footnote_ordinal is None:
                continue
            count = next(c for c, r in records.items()
                         if link.link_id in r.members)
            actual = records[count].emit_ordinal
            if actual != link.forced_footnote_ordinal:
                raise SimulationFailure(
                    "footnote-emission",
                    f"link {link.link_id}: signed footnote ordinal "
                    f"{link.forced_footnote_ordinal}, got {actual}",
                )

    # -- search ------------------------------------------------------------- #
    def memo_signature(self, records: Dict[int, Record]) -> Tuple:
        return tuple(
            (
                count,
                records[count].emit_ordinal,
                tuple(sorted(
                    self.link_index[m].forced_footnote_ordinal
                    for m in records[count].members
                    if self.link_index[m].forced_footnote_ordinal is not None
                )),
            )
            for count in sorted(records)
        )

    _REASON_PRIORITY = (
        "number-allocation",
        "footnote-emission",
        "footnote-cap",
        "original-target-unholdable",
        "infeasible",
    )

    def _rank(self, category: str) -> int:
        return (
            self._REASON_PRIORITY.index(category)
            if category in self._REASON_PRIORITY
            else len(self._REASON_PRIORITY)
        )

    def solve(self) -> dict:
        for event in self.events:
            if isinstance(event, Link):
                self._admissible_variants(event)

        def dfs(idx: int, state: State, records: Dict[int, Record]):
            """Return (solution_or_None, list of blocking failures)."""
            if idx == len(self.events):
                final_records = deepcopy(records)
                try:
                    total = self._emit_at_end(state, final_records)
                    self._check_ordinals_and_cap(final_records, total)
                except SimulationFailure as exc:
                    return None, [exc]
                return {
                    "cost": 0,
                    "choices": {},
                    "numbers": {},
                    "records": final_records,
                }, []

            event = self.events[idx]
            if isinstance(event, Flush):
                flushed_records = deepcopy(records)
                try:
                    new_state = self._flush(state, flushed_records, event.label)
                except SimulationFailure as exc:
                    return None, [exc]
                return dfs(idx + 1, new_state, flushed_records)

            key = (idx, state.fingerprint(), self.memo_signature(records))
            if key in self._memo:
                return self._memo[key]

            link = event
            candidates = sorted(
                self._admissible_variants(link),
                key=lambda v: (v.cost, v.approval_index),
            )
            best = None
            reasons = []
            for variant in candidates:
                branch_records = deepcopy(records)
                try:
                    new_state, count = self._close_anchor(
                        state, branch_records, link, variant.href
                    )
                except SimulationFailure as exc:
                    reasons.append(exc)
                    continue
                suffix, suffix_reasons = dfs(
                    idx + 1, new_state, branch_records
                )
                reasons.extend(suffix_reasons)
                if suffix is None:
                    continue
                candidate = {
                    "cost": variant.cost + suffix["cost"],
                    "choices": {link.link_id: variant, **suffix["choices"]},
                    "numbers": {link.link_id: count, **suffix["numbers"]},
                    "records": suffix["records"],
                }
                if best is None or self._better(candidate, best):
                    best = candidate
            self._memo[key] = (best, reasons)
            return best, reasons

        result, reasons = dfs(0, self._initial_state(), {})
        if result is None:
            binding = min(reasons, key=lambda exc: self._rank(exc.category))
            raise SimulationFailure(binding.category, binding.detail)
        return result

    def _better(self, candidate: dict, best: dict) -> bool:
        if candidate["cost"] != best["cost"]:
            return candidate["cost"] < best["cost"]
        # Tie: approval order at the original positions, in reading order.
        ordered_ids = [
            e.link_id for e in self.events
            if isinstance(e, Link) and e.link_id in candidate["choices"]
        ]

        def approval_tuple(solution: dict) -> Tuple[int, ...]:
            return tuple(
                solution["choices"][link_id].approval_index
                for link_id in ordered_ids
            )

        return approval_tuple(candidate) < approval_tuple(best)
