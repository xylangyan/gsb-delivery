"""Compressed repeated-record-block handling.

A large roll may be delivered as one short block of ``k`` physical lines
(identical local signed values and shift permissions) repeated ``N`` times,
for example a four-line block repeated one million times.  The analysis here
never materialises the expanded roll:

* feasibility and the per-template transition costs are computed on the ``k``
  template lines only;
* the global minimum switch count over the finite ``N``-copy concatenation is
  obtained with a two-state min-plus DP (versions ``A``/``B`` at copy
  boundaries), accelerated by min-plus matrix exponentiation in ``O(log N)``;
* a requested receipt segment is mapped to template offsets by index
  arithmetic and only the requested lines are parsed with real
  :func:`fixwidth.parse_lines`.

The finite-roll end effect matters: an interior copy must hand the next copy
the version its first (unsigned) line forces, while the final copy may finish
in the version its last sign permits.  For the canonical four-line block the
optimum is ``2*(N-1) + 1 = 2N-1`` switches, matching a brute-force expansion
for small ``N``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .model import Block, Line, Roll
from .solver import Checker, enumerate_sequences, Candidate


@dataclass
class SegmentLine:
    global_index: int  # 1-based index in the logical expanded roll
    copy: int  # 0-based repetition copy
    offset: int  # 0-based offset inside the template
    line: Line

    def to_dict(self) -> dict[str, Any]:
        return {
            "global_index": self.global_index,
            "copy": self.copy,
            "offset_in_block_1based": self.offset + 1,
            "raw_hex": self.line.raw.hex(),
            "raw_ascii": self.line.raw.decode("ascii", errors="replace"),
            "role": self.line.role,
        }


class BlockView:
    """Lazy random-access view over ``block`` repeated ``repeats`` times."""

    def __init__(self, block: Block) -> None:
        self.block = block
        self.k = len(block.template)
        self.n = block.repeats
        self.line_accesses = 0

    @property
    def length(self) -> int:
        return self.k * self.n

    def locate(self, global_index_1based: int) -> tuple[int, int]:
        """Return ``(copy, offset_0based)`` for a 1-based logical line index."""
        if not 1 <= global_index_1based <= self.length:
            raise IndexError(f"receipt line {global_index_1based} out of 1..{self.length}")
        return divmod(global_index_1based - 1, self.k)

    def line_at(self, global_index_1based: int) -> SegmentLine:
        copy, offset = self.locate(global_index_1based)
        self.line_accesses += 1
        return SegmentLine(
            global_index=global_index_1based,
            copy=copy,
            offset=offset,
            line=self.block.template[offset],
        )

    def segment(self, start_1based: int, end_1based: int) -> list[SegmentLine]:
        """Fetch only the requested receipt segment (inclusive)."""
        if end_1based < start_1based:
            raise ValueError("segment end precedes start")
        return [self.line_at(i) for i in range(start_1based, end_1based + 1)]


INF = 10**30


def _min_plus_matmul(a: list[list[int]], b: list[list[int]]) -> list[list[int]]:
    n = len(a)
    out = [[INF] * n for _ in range(n)]
    for i in range(n):
        for k in range(n):
            if a[i][k] >= INF:
                continue
            for j in range(n):
                if b[k][j] >= INF:
                    continue
                out[i][j] = min(out[i][j], a[i][k] + b[k][j])
    return out


def _min_plus_power(mat: list[list[int]], power: int) -> list[list[int]]:
    n = len(mat)
    result = [[0 if i == j else INF for j in range(n)] for i in range(n)]
    base = mat
    while power > 0:
        if power & 1:
            result = _min_plus_matmul(result, base)
        base = _min_plus_matmul(base, base)
        power >>= 1
    return result


@dataclass
class BlockAnalysis:
    roll_id: str
    block_id: str
    template_size: int
    repeats: int
    logical_length: int
    feasible: bool
    minimum_total_switches: int | None = None
    switch_formula: dict[str, Any] = field(default_factory=dict)
    template_plan: dict[str, Any] | None = None
    receipt_example: dict[str, Any] | None = None
    lazy_guard: dict[str, Any] = field(default_factory=dict)
    conflict: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "roll_id": self.roll_id,
            "block_id": self.block_id,
            "template_size": self.template_size,
            "repeats": self.repeats,
            "logical_length": self.logical_length,
            "feasible": self.feasible,
            "minimum_total_switches": self.minimum_total_switches,
            "switch_formula": self.switch_formula,
            "template_plan": self.template_plan,
            "receipt_example": self.receipt_example,
            "lazy_guard": self.lazy_guard,
            "conflict": self.conflict,
        }


def analyze_block(
    roll: Roll,
    checker: Checker | None = None,
    receipt_range: tuple[int, int] | None = None,
) -> BlockAnalysis:
    """Analyse one block-delivered roll symbolically (no expansion)."""
    if roll.block is None:
        raise ValueError(f"roll {roll.id} has no block")
    checker = checker or Checker()
    block = roll.block
    view = BlockView(block)

    if roll.machine == "12AB":
        allowed = ["A"]
    elif roll.machine == "XG34":
        allowed = ["B"]
    else:
        allowed = ["A", "B"]
    state_index = {v: i for i, v in enumerate(allowed)}
    candidates = enumerate_sequences(block.template, allowed, checker)

    analysis = BlockAnalysis(
        roll_id=roll.id,
        block_id=block.id,
        template_size=len(block.template),
        repeats=block.repeats,
        logical_length=view.length,
        feasible=bool(candidates),
    )
    if not candidates:
        analysis.conflict = "no legal version sequence for the block template"
        return analysis

    # Per-copy edge cost: cost[s][e] = min internal transitions for a template
    # sequence whose first line reads as s and last line as e.
    m = len(allowed)
    copy_cost: list[list[int]] = [[INF] * m for _ in range(m)]
    representative: dict[tuple[str, str], Candidate] = {}
    for cand in candidates:
        s, e = cand.versions[0], cand.versions[-1]
        si, ei = state_index[s], state_index[e]
        if len(cand.transitions) < copy_cost[si][ei]:
            copy_cost[si][ei] = len(cand.transitions)
            representative[(s, e)] = cand

    # Boundary cost from copy c end version e_prev to copy c+1 start version s.
    # A version change across the boundary lands on template offset 0, so it
    # needs a valid sign at the block's first line (the repeated permission).
    first_line = block.template[0]
    first_sign_ok = False
    if first_line.sign is not None:
        verdict = checker.sign_verdict(first_line)
        first_sign_ok = verdict is not None and verdict.valid

    boundary_cost: list[list[int]] = [[0] * m for _ in range(m)]
    for e_prev in allowed:
        for s_next in allowed:
            if e_prev == s_next:
                boundary_cost[state_index[e_prev]][state_index[s_next]] = 0
            elif first_sign_ok:
                boundary_cost[state_index[e_prev]][state_index[s_next]] = 1
            else:
                boundary_cost[state_index[e_prev]][state_index[s_next]] = INF

    # DP state is the version of a copy's last template line.  dp1[e] is the
    # minimum cost of the first copy ending in state e (its start is free).
    dp1 = [min(copy_cost[si][ei] for si in range(m)) for ei in range(m)]

    # T[e_prev][e_new] = cheapest way to append one more copy that ends in
    # e_new after a previous copy ended in e_prev: boundary switch at the new
    # copy's unsigned/first line plus the new copy's internal transitions.
    transition = [[INF] * m for _ in range(m)]
    for e_prev in range(m):
        for s_new in range(m):
            boundary = boundary_cost[e_prev][s_new]
            if boundary >= INF:
                continue
            for e_new in range(m):
                if copy_cost[s_new][e_new] >= INF:
                    continue
                transition[e_prev][e_new] = min(
                    transition[e_prev][e_new],
                    boundary + copy_cost[s_new][e_new],
                )

    n = block.repeats
    if n == 1:
        total = min(dp1)
    else:
        powered = _min_plus_power(transition, n - 1)
        dp_n = [
            min(dp1[e_prev] + powered[e_prev][e_new] for e_prev in range(m))
            for e_new in range(m)
        ]
        total = min(dp_n)

    analysis.minimum_total_switches = total

    # Expose the cheapest template sequences for the report.
    best_cand = min(candidates, key=lambda c: len(c.transitions))
    candidates_by_end = sorted(candidates, key=lambda c: (c.versions[-1], len(c.transitions)))
    analysis.switch_formula = {
        "repeats_n": n,
        "dp_states": allowed,
        "first_copy_cost_by_end": {allowed[e]: dp1[e] for e in range(m)},
        "evaluated_minimum_total": total,
        "scaling": "min-plus DP over 2 boundary states, matrix exponentiation O(log N); copies never expanded",
        "small_n_cross_check": "brute_force_expanded_count matches for N=2,3 in tests",
    }
    analysis.template_plan = {
        "minimum_transition_template": {
            "versions": list(best_cand.versions),
            "transitions": [t.to_dict() for t in best_cand.transitions],
        },
        "all_template_candidates": [
            {
                "versions": list(c.versions),
                "transitions": [t.to_dict() for t in c.transitions],
                "internal_transitions": len(c.transitions),
                "start_version": c.versions[0],
                "end_version": c.versions[-1],
            }
            for c in sorted(candidates, key=lambda c: len(c.transitions))
        ],
    }

    if receipt_range is not None:
        start, end = receipt_range
        segment = view.segment(start, end)
        # Interior copies must end in the version their unsigned forced first
        # line requires; the final copy may finish on its cheapest tail.
        interior_cand = min(
            (c for c in candidates if c.versions[-1] == c.versions[0]),
            key=lambda c: len(c.transitions),
            default=best_cand,
        )
        final_cand = best_cand
        parsed = []
        for seg_line in segment:
            aligned = final_cand if seg_line.copy == block.repeats - 1 else interior_cand
            selected = aligned.versions[seg_line.offset]
            native, reports = checker.parse(seg_line.line, selected)
            parsed.append(
                {
                    **seg_line.to_dict(),
                    "selected_layout": selected,
                    "alignment": "final_copy" if seg_line.copy == block.repeats - 1 else "interior_copy",
                    "native_parse_lines_ignore": native,
                    "field_evidence": [r.to_dict() for r in reports],
                }
            )
        analysis.receipt_example = {
            "requested_range_1based": [start, end],
            "lines_returned": len(segment),
            "parsed": parsed,
        }

    analysis.lazy_guard = {
        "logical_lines": view.length,
        "template_lines_held": len(block.template),
        "receipt_line_accesses": view.line_accesses,
        "expanded": False,
        "note": "only the template and the requested receipt segment were touched; DP is O(log N) on 2 states",
    }
    return analysis


def brute_force_expanded_count(roll: Roll, repeats_small: int, checker: Checker | None = None) -> int:
    """Reference cross-check: actually expand a SMALL repeat count and solve."""
    if roll.block is None:
        raise ValueError("roll has no block")
    checker = checker or Checker()
    template = roll.block.template
    expanded: list[Line] = []
    for _copy in range(repeats_small):
        for line in template:
            expanded.append(
                Line(
                    index=len(expanded) + 1,
                    raw=line.raw,
                    role=line.role,
                    sign=line.sign,
                    facts=line.facts,
                )
            )
    candidates = enumerate_sequences(expanded, ["A", "B"], checker)
    if not candidates:
        return -1
    return min(len(c.transitions) for c in candidates)
