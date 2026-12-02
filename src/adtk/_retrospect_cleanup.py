"""Cleanup planning for irregularly sampled ledgers audited through Retrospect.

When a device is decommissioned, rows approved for cleanup may be removed
from a ledger (a time series with an irregular DatetimeIndex), as long as
every audited cell of the retrospective reports keeps the value (and, when
signed, the source row) it had before the cleanup. Two report flavors read
the same retained rows through `Retrospect`: the past report feeds the
series in ascending time order, the reverse-lookup report feeds it in
descending time order.

This module provides `plan_retrospect_cleanup`, an entry point that

1. builds the baseline of every audited cell for both reading directions
   from the full ledger,
2. greedily selects, among the approved rows, a set of rows that can be
   deleted together while preserving every audited cell, maximizing freed
   bytes (ties are resolved deterministically by input row order), and
3. returns the retained rows (ready to be fed to the existing reading
   methods through `Retrospect.transform`) together with a report that
   lets an auditor verify the value and the actual source row of every
   audited cell.

The planning never copies the ledger per candidate deletion set and never
re-runs full transforms: baselines are computed once per column/query, and
the effect of deletions is evaluated with an order-statistic (Fenwick)
tree over the retained rows.
"""

from dataclasses import dataclass
from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
)

import numpy as np
import pandas as pd

__all__ = [
    "RetrospectAudit",
    "RetrospectCleanupPlan",
    "plan_retrospect_cleanup",
]

_ASCENDING = "ascending"
_DESCENDING = "descending"

# One audited cell: (direction flag, target position, lag, sign_source,
# baseline source position or None, baseline value, target label, column
# label).
_Cell = Tuple[int, int, int, bool, Optional[int], Any, Any, str]


@dataclass(frozen=True)
class RetrospectAudit:
    """Specification of one audited target row.

    Parameters
    ----------
    direction: str
        Reading direction of the report, either "ascending" (past report)
        or "descending" (reverse-lookup report).

    target: same type as the index of the audited series
        Time label of the row whose retrospective cells are audited. A
        target row is always retained.

    columns: sequence of str or int
        Lag columns produced by the `Retrospect` parameters that this
        audit checks, e.g. ("t-2",) or (2,). Columns not listed here are
        not audited and may drift with the sample.

    sign_source: bool, optional
        If False (default), only the resulting value of each audited cell
        is signed. If True, the identity of the original row the value
        comes from is signed as well; a null produced by an empty
        measurement (existing row with a missing value) is then
        distinguished from a null produced by a nonexistent predecessor.

    """

    direction: str
    target: Any
    columns: Tuple[Union[str, int], ...] = ()
    sign_source: bool = False


@dataclass
class RetrospectCleanupPlan:
    """Result of cleanup planning.

    Attributes
    ----------
    deleted: pandas Index
        Time labels of the rows selected for deletion, in the input row
        order of the ledger.

    freed: float
        Total bytes freed by the selected deletions.

    retained: pandas Series
        The retained rows of the ledger, in the input row order. Feeding
        it (ascending) or its reverse (descending) to
        `Retrospect.transform` reproduces every audited cell.

    report: pandas DataFrame
        One row per audited cell with columns "direction", "target",
        "column", "sign_source", "baseline_value", "baseline_source",
        "planned_value" and "planned_source". A source is the time label
        of the original row the value comes from; it is None only when
        the predecessor truly does not exist.

    """

    deleted: pd.Index
    freed: float
    retained: pd.Series
    report: pd.DataFrame


class _Fenwick:
    """Fenwick tree over retained-row indicators (1 = retained)."""

    def __init__(self, n: int) -> None:
        self.n = n
        self.tree = [0] * (n + 1)
        for i in range(1, n + 1):
            self.tree[i] = i & (-i)
        self.total = n

    def add(self, pos: int, delta: int) -> None:
        self.total += delta
        i = pos + 1
        while i <= self.n:
            self.tree[i] += delta
            i += i & (-i)

    def sum(self, end: int) -> int:
        """Number of retained rows at positions [0, end)."""
        result = 0
        i = end
        while i > 0:
            result += self.tree[i]
            i -= i & (-i)
        return result

    def select(self, rank: int) -> int:
        """Position of the rank-th retained row (rank is 1-based)."""
        idx = 0
        bitmask = 1 << self.n.bit_length()
        while bitmask:
            nxt = idx + bitmask
            if nxt <= self.n and self.tree[nxt] < rank:
                idx = nxt
                rank -= self.tree[nxt]
            bitmask >>= 1
        return idx


def _is_missing(value: Any) -> bool:
    if value is None:
        return True
    try:
        return bool(pd.isna(value))
    except (TypeError, ValueError):
        return False


def _values_match(first: Any, second: Any) -> bool:
    first_na = _is_missing(first)
    second_na = _is_missing(second)
    if first_na or second_na:
        return first_na and second_na
    try:
        return bool(first == second)
    except (TypeError, ValueError):
        return False


def _normalize_column(
    column: Union[str, int], lag_labels: Dict[str, int]
) -> int:
    """Resolve a lag column (label "t-k" or int k) to its lag step k."""
    if isinstance(column, str):
        if column not in lag_labels:
            raise ValueError(
                "Audited column '{}' is not among the columns produced by "
                "the given Retrospect parameters: {}.".format(
                    column, sorted(lag_labels)
                )
            )
        return lag_labels[column]
    label = "t-{}".format(column)
    if label not in lag_labels:
        raise ValueError(
            "Audited lag {} is not among the columns produced by the "
            "given Retrospect parameters: {}.".format(
                column, sorted(lag_labels)
            )
        )
    return lag_labels[label]


def plan_retrospect_cleanup(
    s: pd.Series,
    audits: Sequence[Union[RetrospectAudit, Mapping[str, Any]]],
    approved_costs: Union[Mapping[Any, float], pd.Series],
    retrospect: Optional[Any] = None,
    n_steps: int = 1,
    step_size: int = 1,
    till: int = 0,
    anchors: Optional[Iterable[Any]] = None,
) -> RetrospectCleanupPlan:
    """Plan which approved rows of a ledger may be deleted together.

    Parameters
    ----------
    s: pandas Series
        The ledger: a time series with a monotonic (increasing or
        decreasing), unique, irregular DatetimeIndex. It is never
        modified; times are never changed, no placeholder is inserted,
        and the row order of each reading direction is never rearranged.

    audits: sequence of RetrospectAudit or dict
        The audits to preserve. Each audit marks one target row, the
        reading direction of its report, the lag columns (among those
        produced by `retrospect`) it checks, and whether the source row
        is signed in addition to the value.

    approved_costs: dict or pandas Series
        Bytes freed by deleting each approved row, keyed by time label.
        Rows not listed here are not approved and always retained, as
        are audit target rows and `anchors`.

    retrospect: object, optional
        The `Retrospect` transformer whose parameters define the lag
        columns. If given, its `n_steps`, `step_size` and `till`
        attributes are used and the corresponding keyword arguments are
        ignored.

    n_steps, step_size, till: int, optional
        The `Retrospect` parameters that define the lag columns. Only
        used when `retrospect` is not given. Defaults match the defaults
        of `Retrospect`.

    anchors: iterable, optional
        Time labels of frequency anchor rows that must always be
        retained.

    Returns
    -------
    RetrospectCleanupPlan
        The selected deletions (maximizing freed bytes, ties resolved by
        input row order), the retained rows ready for the existing
        reading methods, and a verification report of every audited
        cell.

    """
    if retrospect is not None:
        n_steps = retrospect.n_steps
        step_size = retrospect.step_size
        till = retrospect.till
    if not isinstance(s, pd.Series):
        raise TypeError("The ledger must be a pandas Series. ")
    if not isinstance(s.index, pd.DatetimeIndex):
        raise TypeError("The ledger must have a DatetimeIndex. ")
    if not s.index.is_unique:
        raise ValueError("The ledger index must not contain duplicates. ")
    if not (
        s.index.is_monotonic_increasing or s.index.is_monotonic_decreasing
    ):
        raise ValueError("The ledger must have a monotonic time index. ")
    n = len(s)
    if n == 0:
        raise ValueError("The ledger must not be empty. ")

    # Normalize to ascending positional order; remember the input row
    # order of every position for deterministic tie-breaking and outputs.
    if s.index.is_monotonic_increasing:
        ascending_index = s.index
        ascending_values = s.to_numpy()
        input_rank = list(range(n))
    else:
        ascending_index = s.index[::-1]
        ascending_values = s.to_numpy()[::-1]
        input_rank = [n - 1 - i for i in range(n)]

    # Lag columns produced by the Retrospect parameters.
    lags = list(range(till, till + n_steps * step_size, step_size))
    lag_labels = {"t-{}".format(k): k for k in lags}

    def locate(label: Any, what: str) -> int:
        try:
            pos = ascending_index.get_loc(label)
        except KeyError:
            raise ValueError(
                "{} {!r} is not a time label of the ledger. ".format(
                    what, label
                )
            )
        return int(pos)

    # Normalize audits into per-cell constraints and compute baselines
    # once per column/query, following the actual row order Retrospect
    # would see in each reading direction.
    audit_specs: List[Tuple[str, Any, Tuple[Union[str, int], ...], bool]] = []
    for audit in audits:
        if isinstance(audit, Mapping):
            audit = RetrospectAudit(**audit)
        direction = audit.direction
        if direction not in (_ASCENDING, _DESCENDING):
            raise ValueError(
                "Audit direction must be '{}' or '{}', got {!r}. ".format(
                    _ASCENDING, _DESCENDING, direction
                )
            )
        columns = audit.columns
        if isinstance(columns, (str, int)):
            columns = (columns,)
        audit_specs.append(
            (direction, audit.target, tuple(columns), bool(audit.sign_source))
        )

    # Each cell: (direction, target pos, lag k, sign_source, baseline
    # source pos or None, baseline value, audit target label, column
    # label). Baseline source positions follow Retrospect's actual row
    # order: ascending reads shift toward earlier rows, descending reads
    # (the reversed series) shift toward later rows.
    cells: List[_Cell] = []
    target_positions: Set[int] = set()
    for direction, target, columns, sign_source in audit_specs:
        p = locate(target, "Audit target")
        target_positions.add(p)
        for column in columns:
            k = _normalize_column(column, lag_labels)
            if direction == _ASCENDING:
                base_src: Optional[int] = p - k if p - k >= 0 else None
                dir_flag = 0
            else:
                base_src = p + k if p + k < n else None
                dir_flag = 1
            base_val = (
                ascending_values[base_src] if base_src is not None else np.nan
            )
            cells.append(
                (
                    dir_flag,
                    p,
                    k,
                    sign_source,
                    base_src,
                    base_val,
                    target,
                    "t-{}".format(k),
                )
            )

    # Approved rows and their freed bytes.
    if isinstance(approved_costs, pd.Series):
        approved_items = approved_costs.items()
    else:
        approved_items = dict(approved_costs).items()
    approved: Dict[int, float] = {}
    for label, cost in approved_items:
        approved[locate(label, "Approved row")] = cost

    anchor_positions = {
        locate(label, "Anchor row") for label in (anchors or [])
    }

    # Target rows, non-approved rows and anchor rows are always retained.
    deletable = [
        pos
        for pos in approved
        if pos not in target_positions and pos not in anchor_positions
    ]
    # Deterministic greedy order: higher freed bytes first, ties broken
    # by input row order. Non-positive costs can never improve the plan.
    deletable.sort(key=lambda pos: (-approved[pos], input_rank[pos]))
    deletable = [pos for pos in deletable if approved[pos] > 0]

    def cell_source(
        dir_flag: int, p: int, k: int, tree: _Fenwick
    ) -> Optional[int]:
        if dir_flag == 0:
            before = tree.sum(p)
            if before < k:
                return None
            return tree.select(before - k + 1)
        after = tree.total - tree.sum(p + 1)
        if after < k:
            return None
        return tree.select(tree.sum(p + 1) + k)

    # Greedy selection. For every cell we track the source position under
    # the deletions accepted so far. A tentative deletion at pos can only
    # change a cell if pos lies between the cell's current source and its
    # target (source included); every other cell is skipped in O(1), and
    # affected cells are re-evaluated with an order-statistic tree over
    # the retained rows instead of re-running a full transform.
    tree = _Fenwick(n)
    cur_src: List[Optional[int]] = [cell[4] for cell in cells]
    deleted_positions: List[int] = []
    freed = 0.0
    for pos in deletable:
        tree.add(pos, -1)
        touched: List[Tuple[int, Optional[int]]] = []
        ok = True
        for i, cell in enumerate(cells):
            dir_flag, p, k = cell[0], cell[1], cell[2]
            src = cur_src[i]
            if dir_flag == 0:
                if pos > p or src is None or pos < src:
                    continue
            else:
                if pos < p or src is None or pos > src:
                    continue
            new_src = cell_source(dir_flag, p, k, tree)
            touched.append((i, src))
            cur_src[i] = new_src
            if cell[3]:
                if new_src != cell[4]:
                    ok = False
                    break
            else:
                val = (
                    ascending_values[new_src]
                    if new_src is not None
                    else np.nan
                )
                if not _values_match(val, cell[5]):
                    ok = False
                    break
        if ok:
            deleted_positions.append(pos)
            freed += approved[pos]
        else:
            tree.add(pos, 1)
            for i, src in touched:
                cur_src[i] = src

    # Verification report: value and actual source row of every audited
    # cell, before (baseline) and after (planned) the cleanup. A source
    # is None only when the predecessor truly does not exist.
    report_rows = []
    for i, cell in enumerate(cells):
        dir_flag, p, k, sign_source, base_src, base_val, target, label = cell
        planned_src = cur_src[i]
        planned_val = (
            ascending_values[planned_src]
            if planned_src is not None
            else np.nan
        )
        report_rows.append(
            {
                "direction": _ASCENDING if dir_flag == 0 else _DESCENDING,
                "target": target,
                "column": label,
                "sign_source": sign_source,
                "baseline_value": base_val,
                "baseline_source": (
                    ascending_index[base_src] if base_src is not None else None
                ),
                "planned_value": planned_val,
                "planned_source": (
                    ascending_index[planned_src]
                    if planned_src is not None
                    else None
                ),
            }
        )
    report = pd.DataFrame(
        report_rows,
        columns=[
            "direction",
            "target",
            "column",
            "sign_source",
            "baseline_value",
            "baseline_source",
            "planned_value",
            "planned_source",
        ],
    )
    # Keep the no-source marker an explicit None (not NaT) so auditors can
    # tell a nonexistent predecessor apart from an existing source row.
    for source_column in ("baseline_source", "planned_source"):
        report[source_column] = (
            report[source_column]
            .astype(object)
            .where(report[source_column].notna(), None)
        )

    deleted_labels = sorted(
        (ascending_index[pos] for pos in deleted_positions),
        key=lambda label: input_rank[ascending_index.get_loc(label)],
    )
    retained = s.drop(labels=list(deleted_labels))
    return RetrospectCleanupPlan(
        deleted=pd.DatetimeIndex(deleted_labels),
        freed=freed,
        retained=retained,
        report=report,
    )
