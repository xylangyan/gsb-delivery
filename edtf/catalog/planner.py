"""Minimal-row delivery planning for catalog recipients."""

from __future__ import annotations

from dataclasses import dataclass, field

from edtf.catalog.calendar import from_ordinal
from edtf.catalog.labels import Coverage, expand_edtf
from edtf.catalog.model import Catalog, Label, RetainedRow


def _iso(ordinal: int) -> str:
    year, month, day = from_ordinal(ordinal)
    return f"{year:04d}-{month:02d}-{day:02d}"


def _ranges(coverage: Coverage) -> list[dict[str, str]]:
    return [
        {"start": _iso(start), "end": _iso(end)} for start, end in coverage.intervals
    ]


@dataclass(frozen=True)
class Candidate:
    label: Label
    coverage: Coverage
    approval: int

    @property
    def start(self) -> int:
        return self.coverage.intervals[0][0]


@dataclass
class PlanRow:
    row_id: str
    label_id: str | None
    signature: str | None
    edtf: str
    coverage: Coverage
    approval: int | None
    retained: bool = False
    payload: dict | None = None

    def to_json(self) -> dict:
        if self.payload is not None:
            return dict(self.payload)
        return {
            "row_id": self.row_id,
            "label": self.label_id,
            "signature": self.signature,
            "edtf": self.edtf,
            "coverage": _ranges(self.coverage),
            "approval": self.approval,
            "retained": self.retained,
        }


@dataclass
class RecipientPlan:
    recipient: str
    rows: list[PlanRow]
    gaps: list[dict[str, str]] = field(default_factory=list)
    conflicts: list[dict] = field(default_factory=list)
    warnings: list[dict] = field(default_factory=list)
    complete: bool = True

    @property
    def row_count(self) -> int:
        return len(self.rows)

    @property
    def new_row_count(self) -> int:
        return sum(1 for row in self.rows if not row.retained)

    def to_json(self) -> dict:
        return {
            "recipient": self.recipient,
            "row_count": self.row_count,
            "new_row_count": self.new_row_count,
            "complete": self.complete,
            "rows": [row.to_json() for row in self.rows],
            "gaps": self.gaps,
            "conflicts": self.conflicts,
            "warnings": self.warnings,
        }


def _retained_plan_row(
    row: RetainedRow,
    archive: tuple[int, int] | None,
) -> PlanRow:
    coverage = row.coverage
    if archive:
        coverage = coverage.intersection(Coverage.between(*archive))
    return PlanRow(
        row_id=row.row_id,
        label_id=row.label,
        signature=row.signature,
        edtf=row.edtf,
        coverage=coverage,
        approval=None,
        retained=True,
        payload=row.to_json(),
    )


def _candidate_coverage(label: Label, target: Coverage) -> Coverage:
    expanded = expand_edtf(label.edtf)
    # A row is the whole original label. Clipping it to the signed scope would
    # claim only part of the signature and silently drop the rest, so an
    # out-of-scope label is unusable instead.
    return expanded if expanded.is_subset(target) else Coverage()


def _candidate_coverage_cached(
    label: Label, target: Coverage, cache: dict | None
) -> Coverage:
    if cache is None:
        return _candidate_coverage(label, target)
    raw = cache.get(("raw", label.edtf))
    if raw is None:
        raw = expand_edtf(label.edtf)
        cache[("raw", label.edtf)] = raw
    if raw.is_subset(target):
        return raw
    key = ("indivisible", label.edtf)
    coverage = cache.get(key)
    if coverage is None:
        coverage = _candidate_coverage(label, target)
        cache[key] = coverage
    return coverage


def _choice_key(choice: tuple[Candidate, ...]):
    return (
        len(choice),
        tuple(sorted(candidate.approval for candidate in choice)),
        tuple(sorted(candidate.label.id for candidate in choice)),
        tuple(sorted(candidate.label.signature for candidate in choice)),
    )


def _minimum_exact_cover(
    candidates: list[Candidate],
    remaining: Coverage,
    blocked_signatures: set[str],
    allow_shared_signature: bool = False,
    max_nodes: int = 250_000,
):
    """Return ``(choice, covered, exact)`` for the best available cover.

    Rows can span several disjoint date intervals (an X-year leap-day label
    claims only real February 29ths), so the search fills the earliest
    uncovered date and branches over labels that claim it. A lower bound on the
    remaining row count stops exploration once a minimum is proven.
    """

    if not remaining:
        return [], Coverage(), True

    unique: dict[tuple[str, tuple], Candidate] = {}
    for candidate in candidates:
        if candidate.label.signature in blocked_signatures:
            continue
        key = (candidate.label.signature, candidate.coverage.intervals)
        previous = unique.get(key)
        if previous is None or (candidate.approval, candidate.label.id) < (
            previous.approval,
            previous.label.id,
        ):
            unique[key] = candidate
    usable = list(unique.values())

    by_point: dict[int, list[Candidate]] = {}
    for candidate in usable:
        for point in candidate.coverage:
            by_point.setdefault(point, []).append(candidate)
    for group in by_point.values():
        group.sort(key=lambda item: (item.approval, item.label.id))

    max_span = max((len(candidate.coverage) for candidate in usable), default=1)
    best: list[Candidate] | None = None
    best_key = None
    visited = 0

    def lower_bound(uncovered: Coverage) -> int:
        return (len(uncovered) + max_span - 1) // max_span

    def search(
        uncovered: Coverage, chosen: list[Candidate], used_signatures: frozenset[str]
    ):
        nonlocal best, best_key, visited
        visited += 1
        if visited > max_nodes:
            return
        if not uncovered:
            key = _choice_key(tuple(chosen))
            if (
                best is None
                or len(chosen) < len(best)
                or (len(chosen) == len(best) and key < best_key)
            ):
                best = list(chosen)
                best_key = key
            return
        if best is not None and len(chosen) + lower_bound(uncovered) > len(best):
            # No continuation can beat the incumbent's row count.
            return
        point = uncovered.intervals[0][0]
        options = [
            candidate
            for candidate in by_point.get(point, ())
            if (
                allow_shared_signature
                or candidate.label.signature not in used_signatures
            )
            and candidate.coverage.is_subset(uncovered)
        ]
        if not options:
            return
        for candidate in options:
            if best is not None and len(chosen) + 1 > len(best):
                continue
            next_used = (
                used_signatures
                if allow_shared_signature
                else used_signatures | {candidate.label.signature}
            )
            search(
                uncovered.difference(candidate.coverage),
                chosen + [candidate],
                next_used,
            )
            if visited > max_nodes:
                return

    search(remaining, [], frozenset())
    if (
        best is not None
        and remaining.difference(
            Coverage.from_intervals(
                [
                    interval
                    for candidate in best
                    for interval in candidate.coverage.intervals
                ]
            )
        )
        == Coverage()
    ):
        return best, remaining, True

    partial, covered = _partial_cover(usable, remaining, allow_shared_signature)
    return partial, covered, False


def _cover_rank(solution):
    return (solution[0], _choice_key(solution[1]))


def _partial_cover(
    usable: list[Candidate],
    remaining: Coverage,
    allow_shared_signature: bool,
) -> tuple[list[Candidate], Coverage]:
    """Greedily cover prefixes so the remaining gap can be reported."""

    partial: list[Candidate] = []
    uncovered = remaining
    used_signatures: set[str] = set()
    while uncovered:
        point = uncovered.intervals[0][0]
        options = [
            candidate
            for candidate in usable
            if candidate.coverage.contains(point)
            and candidate.coverage.is_subset(uncovered)
            and (
                allow_shared_signature
                or candidate.label.signature not in used_signatures
            )
        ]
        if not options:
            break
        options.sort(
            key=lambda item: (
                -len(item.coverage),
                item.approval,
                item.label.id,
            )
        )
        candidate = options[0]
        partial.append(candidate)
        uncovered = uncovered.difference(candidate.coverage)
        if not allow_shared_signature:
            used_signatures.add(candidate.label.signature)
    covered = remaining.difference(uncovered)
    return partial, covered


def plan_recipient(
    catalog: Catalog,
    recipient_id: str,
    coverage_cache: dict | None = None,
) -> RecipientPlan:
    if recipient_id not in catalog.recipients:
        raise KeyError(f"unknown recipient: {recipient_id}")
    recipient = catalog.recipients[recipient_id]
    scope = recipient.scope()
    target = recipient.target()
    if catalog.archive:
        scope = scope.intersection(Coverage.between(*catalog.archive))
        target = target.intersection(Coverage.between(*catalog.archive))

    rows: list[PlanRow] = []
    conflicts: list[dict] = []
    warnings: list[dict] = []
    retained_coverage = Coverage()
    pinned_signatures: set[str] = set()

    for row in recipient.retained:
        if row.retired:
            continue
        plan_row = _retained_plan_row(row, catalog.archive)
        if not plan_row.coverage:
            warnings.append({"kind": "retained_outside_archive", "row_id": row.row_id})
            continue
        rows.append(plan_row)
        outside = plan_row.coverage.difference(scope)
        if outside:
            warnings.append(
                {
                    "kind": "retained_outside_scope",
                    "row_id": row.row_id,
                    "coverage": _ranges(outside),
                }
            )
        overlap = retained_coverage.intersection(plan_row.coverage)
        if overlap:
            conflicts.append(
                {
                    "kind": "duplicate_retained_claim",
                    "row_id": row.row_id,
                    "signature": row.signature,
                    "coverage": _ranges(overlap),
                }
            )
        retained_coverage = retained_coverage.union(plan_row.coverage)
        if row.signature:
            if row.signature in pinned_signatures:
                conflicts.append(
                    {
                        "kind": "duplicate_retained_signature",
                        "signature": row.signature,
                        "row_id": row.row_id,
                    }
                )
            pinned_signatures.add(row.signature)

    remaining = target.difference(retained_coverage)

    candidates: list[Candidate] = []
    for label in catalog.labels.values():
        if not label.available_for(recipient_id):
            continue
        approval = label.approvals[recipient_id]
        coverage = _candidate_coverage_cached(label, target, coverage_cache)
        if not coverage:
            continue
        if label.signature in pinned_signatures:
            conflicts.append(
                {
                    "kind": "signature_already_retained",
                    "label": label.id,
                    "signature": label.signature,
                }
            )
            continue
        overlap = coverage.intersection(retained_coverage)
        if overlap:
            conflicts.append(
                {
                    "kind": "approved_label_overlaps_retained",
                    "label": label.id,
                    "signature": label.signature,
                    "coverage": _ranges(overlap),
                }
            )
            continue
        candidates.append(Candidate(label, coverage, approval))

    # First try a cover where each usable original signature appears once.
    chosen, covered_by_choice, exact = _minimum_exact_cover(
        candidates, remaining, pinned_signatures
    )

    if not exact:
        relaxed, relaxed_covered, relaxed_exact = _minimum_exact_cover(
            candidates,
            remaining,
            pinned_signatures,
            allow_shared_signature=True,
        )
        if relaxed_exact:
            signatures: dict[str, list[Candidate]] = {}
            for candidate in relaxed:
                signatures.setdefault(candidate.label.signature, []).append(candidate)
            for signature, claims in signatures.items():
                if len(claims) > 1:
                    conflicts.append(
                        {
                            "kind": "duplicate_signature_claim",
                            "signature": signature,
                            "labels": sorted(claim.label.id for claim in claims),
                            "coverage": _ranges(
                                Coverage.from_intervals(
                                    [
                                        interval
                                        for claim in claims
                                        for interval in claim.coverage.intervals
                                    ]
                                )
                            ),
                            "reason": "one original signature would be claimed by several rows",
                        }
                    )
            if any(item["kind"] == "duplicate_signature_claim" for item in conflicts):
                chosen = []
                exact = False
            else:
                chosen, exact = relaxed, True
        else:
            reachable = Coverage()
            for candidate in candidates:
                reachable = reachable.union(candidate.coverage)
            missing = remaining.difference(reachable)
            if missing:
                conflicts.append(
                    {
                        "kind": "uncovered_gap",
                        "coverage": _ranges(missing),
                        "reason": "no usable approved original label claims these dates",
                    }
                )
            else:
                conflicts.append(
                    {
                        "kind": "no_exact_tiling",
                        "coverage": _ranges(remaining),
                        "reason": "approved labels cannot tile the remaining scope without overlap",
                    }
                )

    chosen.sort(key=lambda item: (item.approval, item.label.id))
    for index, candidate in enumerate(chosen, start=1):
        rows.append(
            PlanRow(
                row_id=f"{recipient_id}:new:{index}",
                label_id=candidate.label.id,
                signature=candidate.label.signature,
                edtf=candidate.label.edtf,
                coverage=candidate.coverage,
                approval=candidate.approval,
                retained=False,
            )
        )

    # Independent product check: rows must not overlap, must stay in scope where
    # retained rows allow it, and must cover the recipient's target exactly.
    claimed = Coverage()
    for row in rows:
        overlap = claimed.intersection(row.coverage)
        if overlap:
            conflicts.append(
                {
                    "kind": "row_overlap",
                    "row_id": row.row_id,
                    "coverage": _ranges(overlap),
                }
            )
        claimed = claimed.union(row.coverage)
    missing = target.difference(claimed)
    if missing:
        for item in _ranges(missing):
            conflicts.append(
                {
                    "kind": "missing_dates",
                    "coverage": [item],
                }
            )

    fatal_kinds = {
        "duplicate_retained_claim",
        "duplicate_retained_signature",
        "approved_label_overlaps_retained",
        "duplicate_signature_claim",
        "uncovered_gap",
        "no_exact_tiling",
        "row_overlap",
        "missing_dates",
    }
    complete = not any(item["kind"] in fatal_kinds for item in conflicts)
    gaps = _ranges(missing) if missing else []
    return RecipientPlan(
        recipient=recipient_id,
        rows=rows,
        gaps=gaps,
        conflicts=conflicts,
        warnings=warnings,
        complete=complete,
    )


def plan_catalog(catalog: Catalog, recipient_ids: list[str] | None = None) -> dict:
    ids = list(recipient_ids) if recipient_ids is not None else list(catalog.recipients)
    result = {
        "version": catalog.version,
        "archive": (
            {"start": _iso(catalog.archive[0]), "end": _iso(catalog.archive[1])}
            if catalog.archive
            else None
        ),
        "recipients": {},
        "complete": True,
    }
    coverage_cache: dict = {}
    for recipient_id in ids:
        plan = plan_recipient(catalog, recipient_id, coverage_cache)
        result["recipients"][recipient_id] = plan.to_json()
        if not plan.complete:
            result["complete"] = False
    return result
