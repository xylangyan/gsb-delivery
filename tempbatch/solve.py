"""Joint format selection and shortest-byte submission search.

The solver never enumerates the full Cartesian product of column formats:

1. Each column's candidate formats are prefiltered independently against
   its per-cell tolerance (the single-cell, single-origin check).
2. Only columns linked through vouchers enter the backtracking search;
   they are split into connected components and picked with a
   minimum-remaining-values heuristic, pruning as soon as a voucher turns
   impossible.
3. Isolated columns (never cross-signed) are solved exactly with a memoized
   dynamic program over the small set of adopted format definitions, so
   header sharing is priced without branching over dozens of columns.

Byte cost is evaluated on the complete rendered manifest, including the
shared format-definition header, column references, separators and ``NA``
tokens.  Ties break by each column's work-order candidate index.
"""

from dataclasses import dataclass
from functools import lru_cache

from .model import FormatSpec
from .render import (
    column_line,
    format_line,
    render_manifest,
    token_cost,
)


class Infeasible(Exception):
    """Raised when no joint assignment satisfies cells and vouchers."""

    def __init__(self, cell_failures, voucher_failures):
        self.cell_failures = cell_failures
        self.voucher_failures = voucher_failures
        super().__init__(self._message())

    def _message(self):
        parts = []
        for cid, rows in sorted(self.cell_failures.items()):
            shown = ", ".join(f"{cid}/{row}" for row in rows)
            parts.append(f"single-cell origins fail in every format: {shown}")
        for vid, detail in sorted(self.voucher_failures.items()):
            parts.append(f"cross-difference voucher {vid} cannot hold: {detail}")
        return "; ".join(parts) or "no feasible joint format assignment"


@dataclass
class Choice:
    spec: FormatSpec
    index: int
    texts: dict
    reread: dict


@dataclass
class Solution:
    assignment: dict
    choices: dict
    manifest: str
    byte_cost: int


def precheck(batch):
    """Return per-column feasible candidate counts and voucher components.

    This is the cheap structural preview used to avoid full combinatorial
    enumeration: it shows which columns are locally feasible and how the
    voucher graph partitions them before any joint search runs.
    """
    feasible, _ = _local_choices(batch)
    components = _build_components(batch)
    return {
        "feasible_counts": {cid: len(options) for cid, options in feasible.items()},
        "components": components,
        "isolated": [
            cid for cid in batch.columns
            if not any(cid in component for component in components)
        ],
    }


def _local_choices(batch):
    """Prefilter formats per column using the per-cell tolerance."""
    feasible = {}
    cell_failures = {}
    for cid, column in batch.columns.items():
        options = []
        for index, spec in enumerate(column.formats):
            texts = {}
            reread = {}
            ok = True
            for row, true_ref in column.readings.items():
                token = spec.render_cell(true_ref)
                texts[row] = token
                if true_ref is None:
                    reread[row] = None
                    continue
                got = spec.reread(token)
                if abs(got - true_ref) > column.tol:
                    ok = False
                    break
                reread[row] = got
            if ok:
                options.append(Choice(spec, index, texts, reread))
        if not options:
            cell_failures[cid] = [r for r, v in column.readings.items() if v is not None]
        feasible[cid] = options
    return feasible, cell_failures


def _build_components(batch):
    """Connected components over columns joined by vouchers."""
    adjacency = {cid: set() for cid in batch.columns}
    voucher_cols = set()
    for voucher in batch.vouchers:
        trio = (voucher.minuend, voucher.subtrahend, voucher.delta)
        voucher_cols.update(trio)
        for cid in trio:
            adjacency[cid].update(other for other in trio if other != cid)
    seen = set()
    components = []
    for start in batch.columns:
        if start in seen or start not in voucher_cols:
            continue
        stack = [start]
        component = []
        while stack:
            cid = stack.pop()
            if cid in seen:
                continue
            seen.add(cid)
            component.append(cid)
            stack.extend(adjacency[cid] - seen)
        components.append(sorted(component))
    return components


def _voucher_ok(voucher, batch, assignment, choices):
    """Check one signed voucher against re-read values and true origins."""
    needed = (voucher.minuend, voucher.subtrahend, voucher.delta)
    if not all(cid in assignment for cid in needed):
        return None
    row = voucher.row
    picked = [choices[cid].reread.get(row) for cid in needed]
    if any(value is None for value in picked):
        return True  # missing origin: nothing signed at this row
    minuend, subtrahend, delta_reread = picked
    delta_true = batch.columns[voucher.delta].readings[row]

    # The delta cell must re-read onto its signed actual origin.
    if abs(delta_reread - delta_true) > voucher.tol:
        return False
    difference = minuend - subtrahend
    # Difference of the two absolute origins must match the signed delta.
    if abs(difference - delta_reread) > voucher.tol:
        return False
    if delta_true != 0 and (difference > 0) != (delta_true > 0):
        return False
    return True


def _isolated_dp(batch, isolated, feasible, adopted_fids):
    """Exact shortest-byte selection for columns outside every voucher.

    State is the set of adopted format definition ids; the catalog is small
    so this is linear in the number of isolated columns, not exponential in
    the column count.  Work-order order is preserved for tie-breaking.
    """
    adopted = frozenset(adopted_fids)

    @lru_cache(maxsize=None)
    def dp(index, adopted_set):
        if index == len(isolated):
            return 0, ()
        cid = isolated[index]
        best_cost = None
        best_pick = None
        for choice in feasible[cid]:
            header_cost = 0
            next_set = adopted_set
            if choice.spec.fid not in adopted_set:
                header_cost = len(format_line(choice.spec).encode("ascii"))
                next_set = frozenset(adopted_set | {choice.spec.fid})
            tail_cost, tail_pick = dp(index + 1, next_set)
            # Each token contributes its own bytes plus one separator byte;
            # the "R <row> " prefix and trailing newline are constants across
            # assignments, so they never change which choice is cheapest.
            row_cost = sum(
                token_cost(choice.texts.get(row, "NA"))
                for row in batch.rows
            )
            cost = (
                header_cost
                + len(column_line(cid, choice.spec).encode("ascii"))
                + row_cost
                + tail_cost
            )
            if best_cost is None or cost < best_cost:
                best_cost = cost
                best_pick = ((cid, choice),) + tail_pick
        return best_cost, best_pick

    _, pick = dp(0, adopted)
    return dict(pick)


def solve(batch, stats=None):
    """Return the shortest-byte :class:`Solution` for ``batch``.

    ``stats``, when given as a dict, receives search diagnostics (nodes
    explored, constrained columns, component sizes).
    """
    feasible, cell_failures = _local_choices(batch)
    if cell_failures:
        raise Infeasible(cell_failures, {})

    components = _build_components(batch)
    constrained = [cid for component in components for cid in component]
    isolated = [cid for cid in batch.columns if cid not in constrained]

    assignment = {}
    choices = {}
    best = None
    nodes = 0
    failed_vouchers = set()

    def branch():
        nonlocal best, nodes
        nodes += 1
        for voucher in batch.vouchers:
            verdict = _voucher_ok(voucher, batch, assignment, choices)
            if verdict is False:
                failed_vouchers.add(voucher.vid)
                return
        unassigned = [cid for cid in constrained if cid not in assignment]
        if not unassigned:
            isolated_pick = _isolated_dp(
                batch, isolated, feasible,
                frozenset(choice.spec.fid for choice in choices.values()),
            )
            full_assignment = dict(assignment)
            full_choices = dict(choices)
            for cid, choice in isolated_pick.items():
                full_assignment[cid] = choice.spec
                full_choices[cid] = choice
            manifest = render_manifest(batch, full_assignment, full_choices)
            candidate = Solution(
                full_assignment, full_choices, manifest,
                len(manifest.encode("ascii")),
            )
            if best is None or _beats(candidate, best, batch):
                best = candidate
            return
        cid = min(unassigned, key=lambda c: (len(feasible[c]), c))
        for choice in feasible[cid]:
            assignment[cid] = choice.spec
            choices[cid] = choice
            branch()
            del assignment[cid]
            del choices[cid]

    branch()

    if stats is not None:
        stats.update({
            "nodes": nodes,
            "constrained_columns": constrained,
            "components": components,
            "isolated_columns": isolated,
        })

    if best is None:
        voucher_failures = {}
        for voucher in batch.vouchers:
            if voucher.vid in failed_vouchers:
                voucher_failures[voucher.vid] = (
                    "no joint format keeps the re-read signed delta on its "
                    f"origin and the absolute difference inside "
                    f"{voucher.tol} delta_degC"
                )
        raise Infeasible(cell_failures, voucher_failures)
    return best


def _beats(candidate, best, batch):
    if candidate.byte_cost != best.byte_cost:
        return candidate.byte_cost < best.byte_cost
    order = list(batch.columns)
    cand_key = tuple(candidate.choices[cid].index for cid in order)
    best_key = tuple(best.choices[cid].index for cid in order)
    return cand_key < best_key
