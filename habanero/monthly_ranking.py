"""Monthly journal-type ranking reconciliation ("刊型月榜").

The monthly ranking is built from two *disjoint* Crossref catalog partitions.
For every partition the daily report only keeps the ``type-name`` facet of a
``rows=0`` works query together with ``total-results``; some receipts only
carry the top one or two facet rows (the receipt records the *actual* facet
limit that was requested).

Rules implemented here (from the GSB1109 receipt contract):

* A frozen ranking order gives the catalog id, the partitions and the legal
  type list in tie-break order. Every work in the jurisdiction belongs to
  exactly one listed type and the two partitions are disjoint, so partition
  counts add up to the overall counts.
* A facet receipt is ordered by count descending; ties follow the given legal
  type order; zero counts are not listed. The actual facet limit is kept so
  that truncated top-K receipts still bound every type absent from the table.
* Types absent from a value table are never treated as zero: they are solved
  jointly against the total, the exact listed counts and the top-K cut
  constraints.
* Several receipts for the same ``(edition, partition)`` are merged only when
  they are mutually consistent. A conflicting duplicate quarantines the whole
  edition (``status="review"``): evidence from the conflicting records is never
  cherry-picked. Other editions are assessed independently.
* For a requested rank position the module reports every type that can occupy
  it over all jointly-feasible partition shares, together with exact per-type
  count bounds. When the overall order is fixed it is issued; otherwise two
  feasible partition shares that produce different rankings are returned for
  review.

The acquisition layer builds genuine Habanero :class:`~habanero.WorksQuery`
objects (``.facet("type-name", k).limit(0)``) and executes them against any
``Crossref`` client — including an ``httpx2.MockTransport`` offline double.
Only aggregate facet payloads are ever read; works are never downloaded and
counts are never expanded one row per item.

Usage (offline acceptance with a MockTransport double)::

    import httpx2
    from habanero import Crossref
    from habanero.monthly_ranking import (
        RankingOrder, PartitionSpec, FacetRequest, collect_receipts, reconcile,
    )

    order = RankingOrder(
        catalog_id="FROZEN-CATALOG", edition="2026-11", types=("A", "B", "C"),
        partitions=(PartitionSpec("甲", filters={"issn": "1109-0001"}),
                    PartitionSpec("乙", filters={"issn": "1109-0002"})),
    )
    cr = Crossref(client=httpx2.Client(transport=httpx2.MockTransport(handler)))
    collected = collect_receipts(cr, order, [
        FacetRequest("甲", 1), FacetRequest("乙", 1),
        FacetRequest("甲", 2), FacetRequest("乙", 2),
    ])
    report = reconcile(order, [c.receipt for c in collected])
    report.query_rank(1).possible_types   # types that can hold rank 1
    report.bounds                         # exact per-type count intervals
    report.issued_ranking                 # set when the total order is fixed
    report.witnesses                      # two shares with different outcomes

Plain receipt dictionaries work too: ``solve_dict(order_dict, receipts, rank=1)``
returns a JSON-ready report; conflicting same-edition records yield
``report.status == "review"``.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import parse_qs, urlparse

from .crossref import WorksQuery

TYPE_FACET = "type-name"

#: Safety caps for concrete-share enumeration. Bounds themselves are computed
#: exactly with interval arithmetic and are never capped.
SHARE_ENUM_NODE_BUDGET = 200_000
PARTITION_SHARE_CAP = 4096
GLOBAL_SHARE_CAP = 8192


class MonthlyRankingError(ValueError):
    """Base class for monthly ranking input errors."""


class UnknownTypeError(MonthlyRankingError):
    """A receipt mentions a type outside the frozen legal type list."""


class EditionInReviewError(MonthlyRankingError):
    """Ranking was requested for an edition quarantined by conflicting receipts."""


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FacetRow:
    """One ``type-name`` facet row: a legal type and its exact count."""

    type: str
    count: int


@dataclass(frozen=True)
class FacetReceipt:
    """A returned facet reply (回条) for one partition and edition.

    ``rows`` is stored in canonical order: count descending, ties broken by the
    frozen legal type order. Zero-count rows are omitted. ``limit`` is the
    *actual* facet limit requested (the ``type-name:<limit>`` parameter).
    """

    partition: str
    edition: str
    limit: int
    rows: tuple[FacetRow, ...]
    total: int
    receipt_id: str = ""

    @property
    def counts(self) -> dict[str, int]:
        return {row.type: row.count for row in self.rows}


@dataclass(frozen=True)
class PartitionSpec:
    """One disjoint Crossref catalog partition of the frozen catalog."""

    partition: str
    facet_limit: int = 1
    filters: dict[str, Any] | None = None
    query: str | None = None


@dataclass(frozen=True)
class RankingOrder:
    """The frozen receipt order (接收单): catalog, edition, legal types, parts."""

    catalog_id: str
    edition: str
    types: tuple[str, ...]
    partitions: tuple[PartitionSpec, ...]
    facet: str = TYPE_FACET

    def type_index(self, type_name: str) -> int:
        return self.types.index(type_name)


@dataclass(frozen=True)
class FacetRequest:
    """One native rows=0 type-name query to issue for a receipt."""

    partition: str
    limit: int
    edition: str | None = None
    filters: dict[str, Any] | None = None
    query: str | None = None
    receipt_id: str = ""


@dataclass(frozen=True)
class Conflict:
    """A single evidence contradiction that sends an edition back to review."""

    kind: str
    partition: str
    edition: str
    message: str
    receipt_ids: tuple[str, ...] = ()
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Interval:
    """Inclusive integer interval."""

    lo: int
    hi: int

    def contains(self, value: int) -> bool:
        return self.lo <= value <= self.hi


@dataclass(frozen=True)
class FeasibleShare:
    """One complete jointly-feasible allocation of counts to partition types."""

    partitions: dict[str, dict[str, int]]
    totals: dict[str, int]
    ranking: tuple[str, ...]
    complete: bool = True
    kind: str = "enumerated"

    def to_dict(self) -> dict[str, Any]:
        return {
            "partitions": {
                p: dict(sorted(c.items())) for p, c in self.partitions.items()
            },
            "totals": dict(sorted(self.totals.items())),
            "ranking": list(self.ranking),
            "complete": self.complete,
            "kind": self.kind,
        }


@dataclass(frozen=True)
class RankAnswer:
    """Answer to a "which types can hold rank r" query."""

    rank: int
    status: str
    possible_types: tuple[str, ...]
    bounds: dict[str, tuple[int, int]]
    issued_ranking: tuple[str, ...] | None
    witnesses: tuple[FeasibleShare, ...]
    conflicts: tuple[Conflict, ...] = ()
    enumeration_complete: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "status": self.status,
            "possible_types": list(self.possible_types),
            "bounds": {t: list(b) for t, b in self.bounds.items()},
            "issued_ranking": list(self.issued_ranking)
            if self.issued_ranking
            else None,
            "witnesses": [w.to_dict() for w in self.witnesses],
            "conflicts": [c.__dict__ for c in self.conflicts],
            "enumeration_complete": self.enumeration_complete,
        }


@dataclass
class EditionReport:
    """Full reconciliation result for one edition (版)."""

    order: RankingOrder
    edition: str
    status: str  # "issued" | "undetermined" | "review" | "incomplete"
    conflicts: list[Conflict]
    bounds: dict[str, tuple[int, int]]
    rank_possibilities: dict[int, tuple[str, ...]]
    issued_ranking: tuple[str, ...] | None
    shares: list[FeasibleShare]
    witnesses: list[FeasibleShare]
    partition_reports: dict[str, "PartitionReport"]
    enumeration_complete: bool = True

    def query_rank(self, rank: int) -> RankAnswer:
        if rank < 1 or rank > len(self.order.types):
            raise MonthlyRankingError(
                f"rank must be in 1..{len(self.order.types)}, got {rank}"
            )
        if self.status == "review":
            return RankAnswer(
                rank=rank,
                status="review",
                possible_types=(),
                bounds=dict(self.bounds),
                issued_ranking=None,
                witnesses=(),
                conflicts=tuple(self.conflicts),
                enumeration_complete=self.enumeration_complete,
            )
        return RankAnswer(
            rank=rank,
            status=self.status,
            possible_types=tuple(self.rank_possibilities.get(rank, ())),
            bounds=dict(self.bounds),
            issued_ranking=self.issued_ranking,
            witnesses=tuple(self.witnesses),
            conflicts=(),
            enumeration_complete=self.enumeration_complete,
        )

    def require_issued(self) -> tuple[str, ...]:
        if self.status == "review":
            raise EditionInReviewError(
                f"edition {self.edition!r} is under review: "
                + "; ".join(c.message for c in self.conflicts)
            )
        if self.issued_ranking is None:
            raise MonthlyRankingError(
                f"edition {self.edition!r} ranking is not determinable; "
                "inspect the feasible shares"
            )
        return self.issued_ranking

    def to_dict(self, rank: int | None = None) -> dict[str, Any]:
        data: dict[str, Any] = {
            "catalog_id": self.order.catalog_id,
            "edition": self.edition,
            "status": self.status,
            "legal_types": list(self.order.types),
            "partitions": [p.partition for p in self.order.partitions],
            "bounds": {t: list(b) for t, b in self.bounds.items()},
            "rank_possibilities": {
                str(r): list(types)
                for r, types in sorted(self.rank_possibilities.items())
            },
            "issued_ranking": list(self.issued_ranking)
            if self.issued_ranking
            else None,
            "witnesses": [w.to_dict() for w in self.witnesses],
            "shares": [w.to_dict() for w in self.shares],
            "conflicts": [c.__dict__ for c in self.conflicts],
            "enumeration_complete": self.enumeration_complete,
            "partition_reports": {
                pid: pr.to_dict() for pid, pr in self.partition_reports.items()
            },
        }
        if rank is not None:
            data["rank_answer"] = self.query_rank(rank).to_dict()
        return data


@dataclass
class PartitionReport:
    partition: str
    status: str
    total: int | None
    fixed: dict[str, int]
    bounds: dict[str, tuple[int, int]]
    receipt_ids: list[str]
    conflicts: list[Conflict] = field(default_factory=list)
    shares: list[dict[str, int]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "partition": self.partition,
            "status": self.status,
            "total": self.total,
            "fixed": dict(sorted(self.fixed.items())),
            "bounds": {t: list(b) for t, b in self.bounds.items()},
            "receipt_ids": self.receipt_ids,
            "conflicts": [c.__dict__ for c in self.conflicts],
            "shares": [dict(sorted(s.items())) for s in self.shares],
        }


# ---------------------------------------------------------------------------
# Parsing / canonicalization
# ---------------------------------------------------------------------------


def _coerce_row(row: Any, types: Sequence[str]) -> FacetRow:
    if isinstance(row, FacetRow):
        type_name, count = row.type, row.count
    elif isinstance(row, dict):
        type_name = row.get("type", row.get("value", row.get("name")))
        count = row.get("count", row.get("n", 0))
    elif isinstance(row, (tuple, list)) and len(row) == 2:
        type_name, count = row
    else:
        raise MonthlyRankingError(f"cannot interpret facet row: {row!r}")

    if type_name not in types:
        raise UnknownTypeError(
            f"facet type {type_name!r} is not in the frozen legal type list {list(types)}"
        )
    if isinstance(count, bool) or not isinstance(count, int):
        try:
            count = int(count)
        except (TypeError, ValueError) as exc:
            raise MonthlyRankingError(
                f"facet count for {type_name!r} is not an integer: {count!r}"
            ) from exc
    if count < 0:
        raise MonthlyRankingError(f"facet count for {type_name!r} is negative: {count}")
    return FacetRow(type=str(type_name), count=count)


def canonicalize_rows(
    rows: Iterable[Any], types: Sequence[str]
) -> tuple[FacetRow, ...]:
    """Sort facet rows by count desc, ties by the legal type order.

    Zero-count rows are dropped ("零数不列").
    """
    legal = tuple(types)
    index = {name: i for i, name in enumerate(legal)}
    parsed = [_coerce_row(row, legal) for row in rows]
    nonzero = [row for row in parsed if row.count > 0]
    nonzero.sort(key=lambda row: (-row.count, index[row.type]))
    return tuple(nonzero)


def coerce_receipt(
    receipt: FacetReceipt | dict[str, Any], types: Sequence[str]
) -> FacetReceipt:
    """Validate and canonicalize a receipt from an object or plain dict."""
    if isinstance(receipt, FacetReceipt):
        rows = canonicalize_rows(receipt.rows, types)
        return FacetReceipt(
            partition=str(receipt.partition),
            edition=str(receipt.edition),
            limit=int(receipt.limit),
            rows=rows,
            total=int(receipt.total),
            receipt_id=str(receipt.receipt_id or ""),
        )

    partition = receipt["partition"]
    edition = receipt["edition"]
    limit = int(receipt.get("limit", receipt.get("facet_limit", 0)))
    total = int(receipt["total"] if "total" in receipt else receipt["total_results"])
    raw_rows = receipt.get("rows", receipt.get("entries", receipt.get("values", ())))
    rows = canonicalize_rows(raw_rows, types)
    return FacetReceipt(
        partition=str(partition),
        edition=str(edition),
        limit=limit,
        rows=rows,
        total=total,
        receipt_id=str(receipt.get("receipt_id", receipt.get("id", ""))),
    )


def order_from_dict(data: dict[str, Any]) -> RankingOrder:
    """Build a :class:`RankingOrder` from the receipt-order mapping."""
    types = tuple(data["types"] if "types" in data else data["legal_types"])
    if not types or len(set(types)) != len(types):
        raise MonthlyRankingError("legal type list must be non-empty and unique")
    raw_partitions = data.get("partitions", ())
    partitions: list[PartitionSpec] = []
    seen: set[str] = set()
    for item in raw_partitions:
        if isinstance(item, PartitionSpec):
            spec = item
        else:
            spec = PartitionSpec(
                partition=str(item["partition"]),
                facet_limit=int(item.get("facet_limit", item.get("limit", 1))),
                filters=item.get("filters"),
                query=item.get("query"),
            )
        if spec.partition in seen:
            raise MonthlyRankingError(f"duplicate partition id: {spec.partition!r}")
        seen.add(spec.partition)
        if spec.facet_limit < 1:
            raise MonthlyRankingError(
                f"facet limit for {spec.partition!r} must be >= 1"
            )
        partitions.append(spec)
    if not partitions:
        raise MonthlyRankingError("ranking order must name at least one partition")
    return RankingOrder(
        catalog_id=str(data.get("catalog_id", data.get("catalog", ""))),
        edition=str(data.get("edition", "")),
        types=types,
        partitions=tuple(partitions),
        facet=str(data.get("facet", TYPE_FACET)),
    )


def parse_type_facet_response(
    response: dict[str, Any],
    types: Sequence[str],
    limit: int,
    partition: str,
    edition: str,
    receipt_id: str = "",
    facet_name: str = TYPE_FACET,
) -> FacetReceipt:
    """Extract a receipt from a native Crossref ``/works`` envelope.

    Reads only ``message.total-results`` and the ``type-name`` facet values;
    ``message.items`` is never inspected or enumerated.
    """
    message = response.get("message") or {}
    if "total-results" not in message:
        raise MonthlyRankingError("response missing message.total-results")
    total = int(message["total-results"])
    facets = message.get("facets") or {}
    facet = facets.get(facet_name) or {}
    values = facet.get("values") or []
    rows = canonicalize_rows(values, types)
    return FacetReceipt(
        partition=partition,
        edition=edition,
        limit=int(limit),
        rows=rows,
        total=total,
        receipt_id=receipt_id,
    )


# ---------------------------------------------------------------------------
# Exact constraint space for one (edition, partition)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Cut:
    """Top-K cut imposed by a truncated facet receipt.

    The receipt's K-th canonical row is ``(cut_type, cut_count)``; every type
    outside the listed prefix must sort after that key, i.e.
    ``x_u < cut_count`` or (``x_u == cut_count`` and ``index(u) > index(cut)``).
    """

    cut_type: str
    cut_count: int
    cut_index: int
    listed: frozenset[str]
    receipt_id: str


def _intersect_intervals(
    left: Sequence[Interval], right: Sequence[Interval]
) -> tuple[Interval, ...]:
    out: list[Interval] = []
    for a in left:
        for b in right:
            lo = max(a.lo, b.lo)
            hi = min(a.hi, b.hi)
            if lo <= hi:
                out.append(Interval(lo, hi))
    return tuple(_merge_intervals(out))


def _merge_intervals(intervals: Iterable[Interval]) -> list[Interval]:
    ordered = sorted(
        (Interval(max(0, iv.lo), iv.hi) for iv in intervals), key=lambda iv: iv.lo
    )
    merged: list[Interval] = []
    for iv in ordered:
        if iv.hi < iv.lo:
            continue
        if merged and iv.lo <= merged[-1].hi + 1:
            merged[-1] = Interval(merged[-1].lo, max(merged[-1].hi, iv.hi))
        else:
            merged.append(iv)
    return merged


def _achievable_sums(domains: Sequence[Sequence[Interval]]) -> list[Interval]:
    """All integer sums attainable by picking one value per domain union."""
    sums: list[Interval] = [Interval(0, 0)]
    for domain in domains:
        expanded: list[Interval] = []
        for current in sums:
            for interval in domain:
                expanded.append(
                    Interval(current.lo + interval.lo, current.hi + interval.hi)
                )
        sums = _merge_intervals(expanded)
        if not sums:
            return []
    return sums


class PartitionSpace:
    """Exact feasible count space for one partition.

    Variables are the legal types; fixed types carry exact observed counts;
    free types carry interval-union domains derived from the top-K cuts; the
    remaining total is a single equality.
    """

    def __init__(
        self,
        types: Sequence[str],
        total: int,
        fixed: dict[str, int],
        cuts: Sequence[Cut],
        receipt_ids: Sequence[str] = (),
    ) -> None:
        self.types = tuple(types)
        self.index = {name: i for i, name in enumerate(self.types)}
        self.total = total
        self.fixed = dict(fixed)
        self.cuts = tuple(cuts)
        self.receipt_ids = tuple(receipt_ids)
        self.free_types = tuple(t for t in self.types if t not in self.fixed)
        fixed_sum = sum(self.fixed.values())
        self.residual = total - fixed_sum
        self.domains: dict[str, tuple[Interval, ...]] = {}
        for name in self.free_types:
            self.domains[name] = self._domain_for(name)

    def _domain_for(self, name: str) -> tuple[Interval, ...]:
        idx = self.index[name]
        domain: tuple[Interval, ...] = (Interval(0, self.total),)
        for cut in self.cuts:
            if name in cut.listed:
                continue  # this receipt already lists the type exactly
            allowed: list[Interval] = [Interval(0, cut.cut_count - 1)]
            if idx > cut.cut_index:
                # Equal count ties in the cut's favour only when the cut type
                # precedes this type in the frozen order.
                allowed.append(Interval(cut.cut_count, cut.cut_count))
            domain = _intersect_intervals(domain, allowed)
            if not domain:
                break
        return domain

    def fixed_order_violations(self) -> list[Conflict]:
        violations: list[Conflict] = []
        for name, value in self.fixed.items():
            idx = self.index[name]
            for cut in self.cuts:
                if name in cut.listed:
                    continue
                later_or_strict = value < cut.cut_count or (
                    value == cut.cut_count and idx > cut.cut_index
                )
                if not later_or_strict:
                    violations.append(
                        Conflict(
                            kind="ordering_conflict",
                            partition="",
                            edition="",
                            message=(
                                f"type {name!r} count {value} would outrank the "
                                f"top-K cut {cut.cut_type!r}={cut.cut_count} "
                                f"from receipt {cut.receipt_id}"
                            ),
                            receipt_ids=(cut.receipt_id,),
                            detail={
                                "type": name,
                                "count": value,
                                "cut_type": cut.cut_type,
                                "cut_count": cut.cut_count,
                            },
                        )
                    )
        return violations

    def feasible(self) -> bool:
        if self.residual < 0:
            return False
        if not self.free_types:
            return self.residual == 0
        sums = _achievable_sums([self.domains[t] for t in self.free_types])
        return any(interval.contains(self.residual) for interval in sums)

    def coordinate_intervals(self, name: str) -> tuple[Interval, ...]:
        """Exact feasible value set of one type under the sum equality."""
        if name in self.fixed:
            return (Interval(self.fixed[name], self.fixed[name]),)
        others = [t for t in self.free_types if t != name]
        if not others:
            return tuple(
                _intersect_intervals(
                    self.domains[name], (Interval(self.residual, self.residual),)
                )
            )
        achievable_others = _achievable_sums([self.domains[t] for t in others])
        reflected: list[Interval] = []
        for interval in achievable_others:
            reflected.append(
                Interval(self.residual - interval.hi, self.residual - interval.lo)
            )
        return tuple(_intersect_intervals(self.domains[name], reflected))

    def bounds(self, name: str) -> tuple[int, int]:
        intervals = self.coordinate_intervals(name)
        if not intervals:
            return (self.fixed.get(name, 0), self.fixed.get(name, 0))
        return (min(iv.lo for iv in intervals), max(iv.hi for iv in intervals))

    def _choose_intervals(
        self, names: Sequence[str], target: int
    ) -> dict[str, Interval] | None:
        """Pick one domain interval per variable whose ranges cover ``target``."""
        chosen: dict[str, Interval] = {}

        def recurse(pos: int, sum_lo: int, sum_hi: int) -> dict[str, Interval] | None:
            if pos == len(names):
                return dict(chosen) if sum_lo <= target <= sum_hi else None
            name = names[pos]
            remaining_names = names[pos + 1 :]
            rest_lo = sum(min(iv.lo for iv in self.domains[t]) for t in remaining_names)
            rest_hi = sum(max(iv.hi for iv in self.domains[t]) for t in remaining_names)
            for interval in self.domains[name]:
                if not (
                    sum_lo + interval.lo + rest_lo
                    <= target
                    <= sum_hi + interval.hi + rest_hi
                ):
                    continue
                chosen[name] = interval
                result = recurse(pos + 1, sum_lo + interval.lo, sum_hi + interval.hi)
                if result is not None:
                    return result
                del chosen[name]
            return None

        return recurse(0, 0, 0)

    @staticmethod
    def _waterfill(
        chosen: Mapping[str, Interval], target: int, order: Sequence[str]
    ) -> dict[str, int] | None:
        """Allocate ``target`` across chosen intervals, starting at lows."""
        values = {name: interval.lo for name, interval in chosen.items()}
        extra = target - sum(values.values())
        for name in order:
            if extra <= 0:
                break
            interval = chosen[name]
            room = interval.hi - values[name]
            take = min(room, extra)
            values[name] += take
            extra -= take
        return values if extra == 0 else None

    def find_share(self) -> dict[str, int]:
        """Construct one feasible concrete partition share."""
        share = dict(self.fixed)
        if not self.free_types:
            if self.residual != 0:
                raise MonthlyRankingError("partition space is not feasible")
            return share

        chosen = self._choose_intervals(self.free_types, self.residual)
        if chosen is None:
            raise MonthlyRankingError("partition space has no feasible share")
        values = self._waterfill(chosen, self.residual, self.free_types)
        if values is None:
            raise MonthlyRankingError("water-fill failed to construct a share")
        share.update(values)
        return share

    def iter_shares(
        self, cap: int = PARTITION_SHARE_CAP, node_budget: int = SHARE_ENUM_NODE_BUDGET
    ) -> tuple[list[dict[str, int]], bool]:
        """Enumerate concrete shares up to ``cap`` vectors.

        Returns ``(shares, complete)``. Enumeration is bounded by a node
        budget so very large residuals never expand one allocation per item;
        exact bounds remain available via :meth:`bounds`.
        """
        shares: list[dict[str, int]] = []
        budget = node_budget
        free = list(self.free_types)
        domains = {name: self.domains[name] for name in free}
        suffix_min: list[int] = [0] * (len(free) + 1)
        suffix_max: list[int] = [0] * (len(free) + 1)
        for i in range(len(free) - 1, -1, -1):
            suffix_min[i] = suffix_min[i + 1] + min(iv.lo for iv in domains[free[i]])
            suffix_max[i] = suffix_max[i + 1] + max(iv.hi for iv in domains[free[i]])

        assignment: dict[str, int] = {}

        def recurse(pos: int, remaining: int) -> None:
            nonlocal budget
            if len(shares) >= cap or budget <= 0:
                return
            budget -= 1
            if pos == len(free):
                if remaining == 0:
                    share = dict(self.fixed)
                    share.update(assignment)
                    shares.append(share)
                return
            name = free[pos]
            for interval in domains[name]:
                lo = max(interval.lo, remaining - suffix_max[pos + 1])
                hi = min(interval.hi, remaining - suffix_min[pos + 1])
                if lo > hi:
                    continue
                for value in range(lo, hi + 1):
                    if len(shares) >= cap or budget <= 0:
                        return
                    assignment[name] = value
                    recurse(pos + 1, remaining - value)
                    if name in assignment:
                        del assignment[name]

        if not free:
            if self.residual == 0:
                shares.append(dict(self.fixed))
            return shares, True

        recurse(0, self.residual)
        complete = len(shares) < cap and budget > 0
        return shares, complete

    def endpoint_shares(self) -> list[dict[str, int]]:
        """Feasible shares attaining every type's min/max bound."""
        result: list[dict[str, int]] = []
        seen: set[tuple[tuple[str, int], ...]] = set()

        def add(share: dict[str, int]) -> None:
            key = tuple(sorted(share.items()))
            if key not in seen:
                seen.add(key)
                result.append(share)

        add(self.find_share())
        for name in self.free_types:
            for target in self.coordinate_intervals(name):
                # Construct a share with this coordinate at the interval end.
                share = self._share_with_coordinate(name, target.lo)
                if share is not None:
                    add(share)
                share = self._share_with_coordinate(name, target.hi)
                if share is not None:
                    add(share)
        return result

    def _share_with_coordinate(self, name: str, value: int) -> dict[str, int] | None:
        if name in self.fixed:
            return self.find_share() if self.fixed[name] == value else None
        intervals = self.coordinate_intervals(name)
        if not any(iv.contains(value) for iv in intervals):
            return None
        rest = [t for t in self.free_types if t != name]
        target = self.residual - value
        chosen = self._choose_intervals(rest, target)
        if chosen is None:
            return None
        values = self._waterfill(chosen, target, rest)
        if values is None:
            return None
        share = dict(self.fixed)
        share[name] = value
        share.update(values)
        return share


# ---------------------------------------------------------------------------
# Per-(edition, partition) evidence assessment
# ---------------------------------------------------------------------------


@dataclass
class PartitionAssessment:
    spec: PartitionSpec
    receipts: list[FacetReceipt]
    conflicts: list[Conflict]
    total: int | None
    fixed: dict[str, int]
    space: PartitionSpace | None
    shares: list[dict[str, int]]
    enumeration_complete: bool
    status: str = "ok"
    receipt_ids: list[str] = field(default_factory=list)


def assess_partition(
    order: RankingOrder,
    partition_id: str,
    edition: str,
    receipts: Sequence[FacetReceipt],
) -> PartitionAssessment:
    spec = next((p for p in order.partitions if p.partition == partition_id), None)
    if spec is None:
        raise MonthlyRankingError(f"partition {partition_id!r} not in ranking order")

    conflicts: list[Conflict] = []
    fixed: dict[str, int] = {}
    first_seen: dict[str, str] = {}
    cuts: list[Cut] = []
    totals: set[int] = set()
    receipt_ids: list[str] = []

    for receipt in receipts:
        rid = receipt.receipt_id or f"{partition_id}:{edition}:{receipt.limit}"
        receipt_ids.append(rid)
        if receipt.partition != partition_id or receipt.edition != edition:
            continue
        totals.add(receipt.total)
        if receipt.limit < 1:
            conflicts.append(
                Conflict(
                    kind="bad_limit",
                    partition=partition_id,
                    edition=edition,
                    message=f"receipt {rid} has non-positive facet limit {receipt.limit}",
                    receipt_ids=(rid,),
                )
            )
        if len(receipt.rows) > receipt.limit:
            conflicts.append(
                Conflict(
                    kind="limit_exceeded",
                    partition=partition_id,
                    edition=edition,
                    message=(
                        f"receipt {rid} carries {len(receipt.rows)} rows but its "
                        f"actual facet limit is {receipt.limit}"
                    ),
                    receipt_ids=(rid,),
                )
            )
        for row in receipt.rows:
            if row.type not in order.types:
                conflicts.append(
                    Conflict(
                        kind="unknown_type",
                        partition=partition_id,
                        edition=edition,
                        message=f"receipt {rid} has illegal type {row.type!r}",
                        receipt_ids=(rid,),
                    )
                )
                continue
            previous = fixed.get(row.type)
            if previous is not None and previous != row.count:
                conflicts.append(
                    Conflict(
                        kind="count_mismatch",
                        partition=partition_id,
                        edition=edition,
                        message=(
                            f"type {row.type!r} count conflicts for partition "
                            f"{partition_id!r} edition {edition!r}: "
                            f"{previous} in receipt {first_seen.get(row.type)!r} "
                            f"vs {row.count} in receipt {rid}"
                        ),
                        receipt_ids=(first_seen.get(row.type, rid), rid),
                        detail={
                            "type": row.type,
                            "counts": [previous, row.count],
                        },
                    )
                )
            else:
                fixed[row.type] = row.count
                first_seen.setdefault(row.type, rid)

        listed = frozenset(row.type for row in receipt.rows)
        if receipt.rows and len(receipt.rows) < receipt.limit:
            # The top-K window reached the zero tail: every unlisted legal
            # type is exactly zero.
            for type_name in order.types:
                if type_name not in listed:
                    if type_name in fixed and fixed[type_name] != 0:
                        conflicts.append(
                            Conflict(
                                kind="count_mismatch",
                                partition=partition_id,
                                edition=edition,
                                message=(
                                    f"receipt {rid} (limit {receipt.limit}, only "
                                    f"{len(receipt.rows)} non-zero rows) forces "
                                    f"{type_name!r}=0 but another receipt gives "
                                    f"{fixed[type_name]}"
                                ),
                                receipt_ids=(rid,),
                                detail={
                                    "type": type_name,
                                    "forced": 0,
                                    "observed": fixed[type_name],
                                },
                            )
                        )
                    else:
                        fixed[type_name] = 0
        elif receipt.rows and len(receipt.rows) == receipt.limit:
            cut_row = receipt.rows[-1]
            cuts.append(
                Cut(
                    cut_type=cut_row.type,
                    cut_count=cut_row.count,
                    cut_index=order.type_index(cut_row.type),
                    listed=listed,
                    receipt_id=rid,
                )
            )

    total = (
        next(iter(totals)) if len(totals) == 1 else (min(totals) if totals else None)
    )
    if len(totals) > 1:
        conflicts.append(
            Conflict(
                kind="total_mismatch",
                partition=partition_id,
                edition=edition,
                message=(
                    f"total-results disagrees across receipts for partition "
                    f"{partition_id!r} edition {edition!r}: {sorted(totals)}"
                ),
                receipt_ids=tuple(receipt_ids),
                detail={"totals": sorted(totals)},
            )
        )

    space: PartitionSpace | None = None
    shares: list[dict[str, int]] = []
    complete = True
    if not conflicts and total is not None:
        space = PartitionSpace(order.types, total, fixed, cuts, receipt_ids)
        for violation in space.fixed_order_violations():
            conflicts.append(
                replace(violation, partition=partition_id, edition=edition)
            )
        if space.residual < 0:
            conflicts.append(
                Conflict(
                    kind="fixed_exceeds_total",
                    partition=partition_id,
                    edition=edition,
                    message=(
                        f"exact facet counts sum to {sum(fixed.values())} but "
                        f"total-results is {total} for partition {partition_id!r}"
                    ),
                    receipt_ids=tuple(receipt_ids),
                    detail={"fixed_sum": sum(fixed.values()), "total": total},
                )
            )
        elif not space.feasible():
            conflicts.append(
                Conflict(
                    kind="infeasible_evidence",
                    partition=partition_id,
                    edition=edition,
                    message=(
                        "same-edition receipts for partition "
                        f"{partition_id!r} cannot be jointly satisfied by the "
                        "legal types, totals and top-K order constraints"
                    ),
                    receipt_ids=tuple(receipt_ids),
                )
            )
        else:
            enumerated, enum_complete = space.iter_shares()
            endpoints = space.endpoint_shares()
            endpoint_keys = {tuple(sorted(s.items())) for s in endpoints}
            if enum_complete:
                # Exhaustive small space: the enumeration already contains
                # every feasible share; merge endpoint constructions defensively.
                seen = {tuple(sorted(s.items())) for s in enumerated}
                for share in endpoints:
                    key = tuple(sorted(share.items()))
                    if key not in seen:
                        seen.add(key)
                        enumerated.append(share)
                shares = enumerated
                complete = len(enumerated) <= PARTITION_SHARE_CAP
            else:
                # Very large residual space: never expand allocations one by
                # one. Keep the exact coordinate-extreme shares (which bound
                # every rank outcome) plus one constructive interior share.
                shares = list(endpoints)
                interior = space.find_share()
                interior_key = tuple(sorted(interior.items()))
                if interior_key not in endpoint_keys:
                    shares.append(interior)
                complete = False

    status = "conflict" if conflicts else "ok"
    return PartitionAssessment(
        spec=spec,
        receipts=list(receipts),
        conflicts=conflicts,
        total=total,
        fixed=dict(fixed),
        space=space,
        shares=shares,
        enumeration_complete=complete,
        status=status,
        receipt_ids=receipt_ids,
    )


# ---------------------------------------------------------------------------
# Reconciler / report
# ---------------------------------------------------------------------------


def canonical_ranking(
    totals: Mapping[str, int], types: Sequence[str] = ()
) -> tuple[str, ...]:
    """Rank types by total count desc, ties by the legal order."""
    index = {name: i for i, name in enumerate(types)}
    return tuple(
        sorted(types, key=lambda name: (-int(totals.get(name, 0)), index[name]))
    )


def _global_shares(
    order: RankingOrder, assessments: dict[str, PartitionAssessment]
) -> tuple[list[FeasibleShare], bool]:
    pools: list[list[dict[str, int]]] = []
    complete = True
    for spec in order.partitions:
        assessment = assessments[spec.partition]
        if assessment.space is None:
            return [], False
        pool = assessment.shares or [assessment.space.find_share()]
        pools.append(pool)
        complete = complete and assessment.enumeration_complete

    global_shares: list[FeasibleShare] = []

    def combine(pos: int, current: dict[str, dict[str, int]]) -> None:
        nonlocal complete
        if len(global_shares) >= GLOBAL_SHARE_CAP:
            complete = False
            return
        if pos == len(pools):
            totals = {t: 0 for t in order.types}
            for partition_counts in current.values():
                for type_name, count in partition_counts.items():
                    totals[type_name] = totals.get(type_name, 0) + count
            ranking = canonical_ranking(totals, order.types)
            share = FeasibleShare(
                partitions={pid: dict(counts) for pid, counts in current.items()},
                totals=totals,
                ranking=ranking,
                complete=complete,
                kind="joint",
            )
            global_shares.append(share)
            return
        pid = order.partitions[pos].partition
        for counts in pools[pos]:
            current[pid] = counts
            combine(pos + 1, current)
            if len(global_shares) >= GLOBAL_SHARE_CAP:
                complete = False
                return

    combine(0, {})
    # Deduplicate identical global allocations (endpoint pools may overlap).
    deduped: list[FeasibleShare] = []
    seen_alloc: set[tuple[tuple[str, tuple[tuple[str, int], ...]], ...]] = set()
    for share in global_shares:
        key = tuple(
            (pid, tuple(sorted(counts.items())))
            for pid, counts in sorted(share.partitions.items())
        )
        if key in seen_alloc:
            continue
        seen_alloc.add(key)
        deduped.append(share)
    return deduped, complete


class MonthlyRanking:
    """Ledger of facet receipts and reconciler for a frozen :class:`RankingOrder`."""

    def __init__(self, order: RankingOrder) -> None:
        self.order = order
        self.receipts: list[FacetReceipt] = []

    def add(self, receipt: FacetReceipt | dict[str, Any]) -> FacetReceipt:
        parsed = coerce_receipt(receipt, self.order.types)
        self.receipts.append(parsed)
        return parsed

    def add_many(
        self, receipts: Iterable[FacetReceipt | dict[str, Any]]
    ) -> list[FacetReceipt]:
        return [self.add(receipt) for receipt in receipts]

    def assess(self, edition: str | None = None) -> EditionReport:
        edition = edition or self.order.edition
        edition_receipts = [r for r in self.receipts if r.edition == edition]

        assessments: dict[str, PartitionAssessment] = {}
        all_conflicts: list[Conflict] = []
        for spec in self.order.partitions:
            part_receipts = [
                r for r in edition_receipts if r.partition == spec.partition
            ]
            assessment = assess_partition(
                self.order, spec.partition, edition, part_receipts
            )
            assessments[spec.partition] = assessment
            all_conflicts.extend(assessment.conflicts)

        missing = [
            spec.partition
            for spec in self.order.partitions
            if not [r for r in edition_receipts if r.partition == spec.partition]
        ]

        bounds: dict[str, tuple[int, int]] = {t: (0, 0) for t in self.order.types}
        enumeration_complete = True
        for pid, assessment in assessments.items():
            if assessment.space is not None:
                for type_name in self.order.types:
                    lo, hi = assessment.space.bounds(type_name)
                    bounds[type_name] = (
                        bounds[type_name][0] + lo,
                        bounds[type_name][1] + hi,
                    )
                enumeration_complete = (
                    enumeration_complete and assessment.enumeration_complete
                )
            else:
                bounds = {t: (0, 0) for t in self.order.types}
                break

        partition_reports = {
            pid: PartitionReport(
                partition=a.spec.partition,
                status=a.status,
                total=a.total,
                fixed=a.fixed,
                bounds=(
                    {t: a.space.bounds(t) for t in self.order.types}
                    if a.space is not None
                    else {}
                ),
                receipt_ids=a.receipt_ids,
                conflicts=a.conflicts,
                shares=a.shares,
            )
            for pid, a in assessments.items()
        }

        if all_conflicts:
            return EditionReport(
                order=self.order,
                edition=edition,
                status="review",
                conflicts=all_conflicts,
                bounds={},
                rank_possibilities={},
                issued_ranking=None,
                shares=[],
                witnesses=[],
                partition_reports=partition_reports,
                enumeration_complete=enumeration_complete,
            )

        if missing:
            return EditionReport(
                order=self.order,
                edition=edition,
                status="incomplete",
                conflicts=[
                    Conflict(
                        kind="missing_partition_receipt",
                        partition=pid,
                        edition=edition,
                        message=f"no facet receipt for partition {pid!r} in edition {edition!r}",
                    )
                    for pid in missing
                ],
                bounds=bounds,
                rank_possibilities={},
                issued_ranking=None,
                shares=[],
                witnesses=[],
                partition_reports=partition_reports,
                enumeration_complete=enumeration_complete,
            )

        shares, pool_complete = _global_shares(self.order, assessments)
        enumeration_complete = enumeration_complete and pool_complete

        rank_possibilities: dict[int, set[str]] = {
            rank: set() for rank in range(1, len(self.order.types) + 1)
        }
        for share in shares:
            for position, type_name in enumerate(share.ranking, start=1):
                rank_possibilities[position].add(type_name)
        rank_possibilities_tuple = {
            rank: tuple(t for t in self.order.types if t in holders)
            for rank, holders in rank_possibilities.items()
        }

        distinct_rankings: list[tuple[str, ...]] = []
        for share in shares:
            if share.ranking not in distinct_rankings:
                distinct_rankings.append(share.ranking)

        issued: tuple[str, ...] | None = None
        unique_totals = all(lo == hi for lo, hi in bounds.values())
        if unique_totals:
            totals = {t: bounds[t][0] for t in self.order.types}
            issued = canonical_ranking(totals, self.order.types)
        elif enumeration_complete and len(distinct_rankings) == 1:
            issued = distinct_rankings[0]

        witnesses = (
            _select_witnesses(shares, self.order.types) if issued is None else []
        )

        status = "issued" if issued is not None else "undetermined"
        return EditionReport(
            order=self.order,
            edition=edition,
            status=status,
            conflicts=[],
            bounds=bounds,
            rank_possibilities=rank_possibilities_tuple,
            issued_ranking=issued,
            shares=shares,
            witnesses=witnesses,
            partition_reports=partition_reports,
            enumeration_complete=enumeration_complete,
        )

    def query_rank(self, rank: int, edition: str | None = None) -> RankAnswer:
        return self.assess(edition).query_rank(rank)


def _select_witnesses(
    shares: Sequence[FeasibleShare], types: Sequence[str]
) -> list[FeasibleShare]:
    """Pick two feasible shares with different rank-1 outcomes.

    For each possible rank-1 holder the share that makes that holder win by the
    largest margin is chosen (extreme allocation, easy to review). The two
    returned witnesses follow the frozen legal type order so the pair is stable.
    """
    if not shares:
        return []
    by_ranking: dict[tuple[str, ...], FeasibleShare] = {}
    for share in shares:
        by_ranking.setdefault(share.ranking, share)
    if len(by_ranking) == 1:
        return [next(iter(by_ranking.values()))]

    best_for_holder: dict[str, FeasibleShare] = {}
    best_score: dict[str, tuple[int, int]] = {}
    for share in shares:
        holder = share.ranking[0]
        totals = share.totals
        holder_count = totals.get(holder, 0)
        runner_up = max(
            (count for other, count in totals.items() if other != holder),
            default=0,
        )
        score = (holder_count, holder_count - runner_up)
        if holder not in best_for_holder or score > best_score[holder]:
            best_for_holder[holder] = share
            best_score[holder] = score

    ordered_holders = [t for t in types if t in best_for_holder]
    ordered_holders += sorted(t for t in best_for_holder if t not in types)
    if len(ordered_holders) >= 2:
        return [
            best_for_holder[ordered_holders[0]],
            best_for_holder[ordered_holders[1]],
        ]

    best_pair = (shares[0], shares[1])
    best_distance = -1
    for i, left in enumerate(shares):
        for right in shares[i + 1 :]:
            distance = sum(a != b for a, b in zip(left.ranking, right.ranking))
            if distance > best_distance:
                best_distance = distance
                best_pair = (left, right)
    return [best_pair[0], best_pair[1]]


def reconcile(
    order: RankingOrder | dict[str, Any],
    receipts: Iterable[FacetReceipt | dict[str, Any]],
    edition: str | None = None,
) -> EditionReport:
    """Convenience entry point: build the ledger, ingest receipts, assess."""
    if isinstance(order, dict):
        order = order_from_dict(order)
    ledger = MonthlyRanking(order)
    ledger.add_many(receipts)
    return ledger.assess(edition)


def query_rank(
    order: RankingOrder | dict[str, Any],
    rank: int,
    receipts: Iterable[FacetReceipt | dict[str, Any]] = (),
    edition: str | None = None,
) -> RankAnswer:
    return reconcile(order, receipts, edition).query_rank(rank)


def solve_dict(
    order: dict[str, Any],
    receipts: list[dict[str, Any]],
    rank: int = 1,
    edition: str | None = None,
) -> dict[str, Any]:
    """Dict-in / dict-out entry point for acceptance harnesses."""
    report = reconcile(order, receipts, edition)
    return report.to_dict(rank=rank)


# ---------------------------------------------------------------------------
# Habanero native query acquisition against an offline or live client
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CollectedFacet:
    request: FacetRequest
    query: WorksQuery
    response: dict[str, Any]
    receipt: FacetReceipt
    url: str
    params: dict[str, str]


def _request_params_from_url(url: str) -> dict[str, str]:
    parsed = urlparse(url)
    query = parse_qs(parsed.query, keep_blank_values=True)
    return {key: values[-1] for key, values in query.items()}


def build_type_facet_query(
    cr: Any, order: RankingOrder, request: FacetRequest
) -> WorksQuery:
    """Build the native ``WorksQuery`` that sends ``rows=0`` + ``type-name:K``."""
    spec = next((p for p in order.partitions if p.partition == request.partition), None)
    filters = (
        dict(request.filters)
        if request.filters is not None
        else (dict(spec.filters) if spec is not None and spec.filters else {})
    )
    query_text = (
        request.query
        if request.query is not None
        else (spec.query if spec is not None else None)
    )

    query = WorksQuery(cr)
    if query_text:
        query = query.query(query_text)
    if filters:
        query = query.filters(**filters)
    query = query.facet(order.facet, request.limit).limit(0)
    return query


def collect_facet(
    cr: Any, order: RankingOrder, request: FacetRequest
) -> CollectedFacet:
    """Issue one native query and parse its facet evidence.

    The request always carries ``rows=0``; only the aggregate envelope is
    read. Works with a real :class:`~habanero.Crossref` or one wired to an
    ``httpx2.MockTransport`` offline double.
    """
    query = build_type_facet_query(cr, order, request)
    url = query.url
    response = query.execute()
    edition = request.edition or order.edition
    receipt = parse_type_facet_response(
        response,
        order.types,
        request.limit,
        request.partition,
        edition,
        receipt_id=request.receipt_id,
        facet_name=order.facet,
    )
    return CollectedFacet(
        request=request,
        query=query,
        response=response,
        receipt=receipt,
        url=url,
        params=_request_params_from_url(url),
    )


def collect_receipts(
    cr: Any, order: RankingOrder, requests: Sequence[FacetRequest]
) -> list[CollectedFacet]:
    """Issue several native facet queries and return their collected evidence."""
    return [collect_facet(cr, order, request) for request in requests]


__all__ = [
    "TYPE_FACET",
    "MonthlyRankingError",
    "UnknownTypeError",
    "EditionInReviewError",
    "FacetRow",
    "FacetReceipt",
    "PartitionSpec",
    "RankingOrder",
    "FacetRequest",
    "Conflict",
    "Interval",
    "FeasibleShare",
    "RankAnswer",
    "EditionReport",
    "PartitionReport",
    "PartitionSpace",
    "CollectedFacet",
    "canonicalize_rows",
    "coerce_receipt",
    "order_from_dict",
    "parse_type_facet_response",
    "canonical_ranking",
    "MonthlyRanking",
    "assess_partition",
    "reconcile",
    "query_rank",
    "solve_dict",
    "build_type_facet_query",
    "collect_facet",
    "collect_receipts",
]
