"""Constraint recovery over version plans.

A plan assigns every physical line of every explicit roll one layout version
(``A`` or ``B``).  The rules implemented here are the brief's rules, kept as
named checks so the correspondence is explicit:

1. Machine admissibility: ``12AB`` rolls only use ``A``; ``XG34`` rolls only
   use ``B`` (``Package.machine_layouts`` carries the table).
2. Signed switching: a version change between consecutive lines is legal only
   when the new line carries a sign whose raw bytes validate under
   :func:`rollrecover.core.evaluate_sign`.
3. Bad numbers stay bad: a parcel line whose numeric slice is non-blank but
   fails conversion under ``type_errors='ignore'`` is infeasible under that
   version.  Genuine original blanks are the only attestation of an empty
   number.
4. Shared shift-``H`` procedure: rolls of one cohort (same machine/shift
   procedure) must make the coordinated first ``A→B`` choice together at the
   aligned ``H`` line; the ``H`` sign's original line must match across every
   roll and validate.  A roll with an ``A``-only field adjacent to ``H`` may
   defer only when it possesses a later explicit independent switch sign;
   per-roll secret choices at ``H`` are rejected.
5. Objective: minimise the number of *common* coordinated switch events first
   (one per active cohort procedure), then the number of independent
   per-roll switches.  Every plan attaining the optimum is retained so cell
   values can be certified across all minimum plans.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import product
from typing import Any

from .core import parse_cell, evaluate_sign
from .model import Package, Roll, Line, Cohort

NUMERIC_DTYPES = {"int", "float"}


@dataclass
class Transition:
    pos: int
    from_version: str
    to_version: str
    scope: str
    kind: str
    marker: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "pos": self.pos,
            "from": self.from_version,
            "to": self.to_version,
            "scope": self.scope,
            "kind": self.kind,
            "marker": self.marker,
        }


@dataclass
class Candidate:
    roll_id: str
    versions: tuple[str, ...]
    transitions: list[Transition]

    def transition_at(self, pos: int) -> Transition | None:
        for t in self.transitions:
            if t.pos == pos:
                return t
        return None

    @property
    def independent_count(self) -> int:
        return sum(1 for t in self.transitions if t.kind == "independent")

    def to_dict(self) -> dict[str, Any]:
        return {
            "roll_id": self.roll_id,
            "versions": list(self.versions),
            "transitions": [t.to_dict() for t in self.transitions],
            "independent_count": self.independent_count,
        }


@dataclass
class Conflict:
    code: str
    restriction: str
    rolls: list[str]
    fields: list[dict[str, Any]] = field(default_factory=list)
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "restriction": self.restriction,
            "rolls": self.rolls,
            "fields": self.fields,
            "detail": self.detail,
        }


@dataclass
class SolveResult:
    feasible: bool
    package_name: str
    common_switch_count: int = 0
    independent_switch_count: int = 0
    minimum_plan_count: int = 0
    plans: list[dict[str, Any]] = field(default_factory=list)
    cells: list[dict[str, Any]] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    cohort_reports: list[dict[str, Any]] = field(default_factory=list)
    roll_candidates: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "package": self.package_name,
            "feasible": self.feasible,
            "objective": {
                "common_switch_count": self.common_switch_count,
                "independent_switch_count": self.independent_switch_count,
                "minimum_plan_count": self.minimum_plan_count,
            },
            "plans": self.plans,
            "certified_cells": self.cells,
            "conflicts": self.conflicts,
            "cohort_reports": self.cohort_reports,
            "roll_candidates": self.roll_candidates,
        }


class Checker:
    """Cached raw-byte / parse evidence for lines."""

    def __init__(self) -> None:
        self._parse_cache: dict[tuple[str, str], tuple[dict, list]] = {}
        self._sign_cache: dict[int, Any] = {}

    def parse(self, line: Line, version: str):
        key = (line.raw.hex(), version)
        if key not in self._parse_cache:
            self._parse_cache[key] = parse_cell(line.raw, version)
        return self._parse_cache[key]

    def sign_verdict(self, line: Line):
        if line.sign is None:
            return None
        key = id(line)
        if key not in self._sign_cache:
            self._sign_cache[key] = evaluate_sign(line.raw, line.sign)
        return self._sign_cache[key]

    def line_ok(self, line: Line, version: str) -> tuple[bool, list[str]]:
        _native, reports = self.parse(line, version)
        reasons: list[str] = []

        if line.role != "sign":
            for rep in reports:
                if rep.dtype in NUMERIC_DTYPES and rep.classification == "bad":
                    reasons.append(
                        f"{version}:{rep.name} bytes {rep.raw_hex} is bad {rep.dtype} "
                        f"({rep.error}); ignore-None is still a bad field"
                    )

        for fact in line.facts:
            ok, reason = self._check_fact(line, fact)
            if not ok:
                reasons.append(f"fact {fact.get('op')} failed: {reason}")

        return (len(reasons) == 0), reasons

    def _check_fact(self, line: Line, fact: dict[str, Any]) -> tuple[bool, str]:
        op = fact.get("op")
        if op == "raw_blank":
            s, e = int(fact["span"][0]), int(fact["span"][1])
            slice_raw = line.raw[s:e]
            if all(b == 0x20 for b in slice_raw) and slice_raw:
                return True, ""
            return False, f"span {s}:{e} raw={slice_raw.hex()} is not all spaces"
        if op == "raw_hex":
            s, e = int(fact["span"][0]), int(fact["span"][1])
            expected = bytes.fromhex(fact["hex"])
            if line.raw[s:e] == expected:
                return True, ""
            return False, f"span {s}:{e} raw={line.raw[s:e].hex()} expected {fact['hex']}"
        if op in ("parsed_eq", "field_class"):
            layout = fact.get("layout", "A")
            _native, reports = self.parse(line, layout)
            target = next((r for r in reports if r.name == fact.get("field")), None)
            if target is None:
                return False, f"field {fact.get('field')} absent under layout {layout}"
            if op == "parsed_eq":
                if target.native_value == fact.get("value"):
                    return True, ""
                return False, f"{layout}.{target.name}={target.native_value!r} != {fact.get('value')!r}"
            wanted = fact.get("cls")
            if target.classification == wanted:
                return True, ""
            return False, f"{layout}.{target.name} class={target.classification} != {wanted}"
        return False, f"unknown fact op {op!r}"


def enumerate_sequences(
    lines: list[Line],
    allowed: list[str],
    checker: Checker,
) -> list[Candidate]:
    """Enumerate every legal version sequence for one roll/template."""
    results: list[Candidate] = []
    n = len(lines)

    def rec(i: int, prev: str | None, versions: list[str], transitions: list[Transition]) -> None:
        if i == n:
            results.append(Candidate(roll_id="", versions=tuple(versions), transitions=list(transitions)))
            return
        line = lines[i]
        for version in allowed:
            if prev is None or version == prev:
                ok, _reasons = checker.line_ok(line, version)
                if ok:
                    versions.append(version)
                    rec(i + 1, version, versions, transitions)
                    versions.pop()
                continue
            verdict = checker.sign_verdict(line)
            if line.sign is None or verdict is None or not verdict.valid:
                continue
            ok, _reasons = checker.line_ok(line, version)
            if not ok:
                continue
            transition = Transition(
                pos=line.index,
                from_version=prev,
                to_version=version,
                scope=str(line.sign.get("scope", "independent")),
                kind=str(line.sign.get("kind", "independent")),
                marker=line.sign.get("marker"),
            )
            versions.append(version)
            transitions.append(transition)
            rec(i + 1, version, versions, transitions)
            transitions.pop()
            versions.pop()

    rec(0, None, [], [])
    return results


def has_later_independent_sign(roll: Roll, h_line: int, checker: Checker) -> bool:
    for line in roll.lines:
        if line.index > h_line and line.sign is not None and line.sign.get("kind") == "independent":
            verdict = checker.sign_verdict(line)
            if verdict is not None and verdict.valid:
                return True
    return False


def cohort_h_evidence(pkg: Package, cohort: Cohort, checker: Checker) -> dict[str, Any]:
    members = [pkg.roll_by_id(rid) for rid in cohort.rolls]
    per_roll = []
    raws = []
    signs_ok = True
    for roll in members:
        if cohort.h_line < 1 or cohort.h_line > len(roll.lines):
            per_roll.append({"roll_id": roll.id, "error": f"h_line {cohort.h_line} out of range"})
            signs_ok = False
            continue
        line = roll.lines[cohort.h_line - 1]
        verdict = checker.sign_verdict(line) if line.sign else None
        raws.append(line.raw)
        if verdict is None or not verdict.valid:
            signs_ok = False
        per_roll.append(
            {
                "roll_id": roll.id,
                "line": line.index,
                "raw_hex": line.raw.hex(),
                "raw_ascii": line.raw.decode("ascii", errors="replace"),
                "sign": line.sign,
                "sign_verdict": verdict.to_dict() if verdict else None,
            }
        )
    match = len(set(raws)) == 1 if raws else False
    return {
        "cohort_id": cohort.id,
        "h_line": cohort.h_line,
        "signs_valid": signs_ok,
        "raw_lines_match": match,
        "h_available": signs_ok and (match if cohort.raw_match else True),
        "members": per_roll,
    }


def _a_only_field_evidence(checker: Checker, line: Line) -> list[dict[str, Any]]:
    """Fields readable/valid under A but bad (or differently placed) under B."""
    out = []
    _na, reps_a = checker.parse(line, "A")
    _nb, reps_b = checker.parse(line, "B")
    b_by_name = {r.name: r for r in reps_b}
    for rep_a in reps_a:
        rep_b = b_by_name.get(rep_a.name)
        if rep_a.classification == "valid" and rep_b is not None and rep_b.classification == "bad":
            out.append(
                {
                    "line": line.index,
                    "raw_hex": line.raw.hex(),
                    "raw_ascii": line.raw.decode("ascii", errors="replace"),
                    "a_field": rep_a.to_dict(),
                    "b_field": rep_b.to_dict(),
                    "issue": (
                        f"A reading {rep_a.name}={rep_a.converted_value!r} is valid at bytes "
                        f"[{rep_a.start}:{rep_a.end}], while the B reading of the same original "
                        f"range is bad: {rep_b.error}; parse_lines(ignore) yields None for B"
                    ),
                }
            )
    return out


def _build_conflicts(
    pkg: Package,
    candidates: dict[str, list[Candidate]],
    checker: Checker,
    cohort_evidence: dict[str, dict[str, Any]],
) -> list[Conflict]:
    conflicts: list[Conflict] = []

    for roll in pkg.rolls:
        if roll.is_block:
            continue
        if not candidates.get(roll.id):
            bad_lines = []
            for line in roll.lines:
                for version in pkg.allowed_versions(roll.machine):
                    ok, reasons = checker.line_ok(line, version)
                    if not ok:
                        bad_lines.append(
                            {"roll_id": roll.id, "line": line.index, "version": version, "reasons": reasons,
                             "raw_hex": line.raw.hex()}
                        )
            conflicts.append(
                Conflict(
                    code="ROLL_UNRESOLVABLE",
                    restriction=(
                        f"Roll {roll.id} (machine {roll.machine}) has no legal version sequence: "
                        "every candidate plan violates signed facts or leaves a bad numeric field."
                    ),
                    rolls=[roll.id],
                    fields=bad_lines[:20],
                    detail="No plan satisfies the local signed fields under any allowed layout.",
                )
            )

    for cohort in pkg.cohorts:
        ev = cohort_evidence[cohort.id]
        if not ev["h_available"]:
            fields = [m for m in ev["members"]]
            conflicts.append(
                Conflict(
                    code="H_SIGN_UNAVAILABLE",
                    restriction=(
                        f"Cohort {cohort.id}: the first coordinated A→B switch requires a valid "
                        f"shift-H sign at line {cohort.h_line} whose original line matches every "
                        "roll in the cohort."
                    ),
                    rolls=list(cohort.rolls),
                    fields=fields,
                    detail=(
                        f"signs_valid={ev['signs_valid']}, raw_lines_match={ev['raw_lines_match']}"
                    ),
                )
            )

        h_capable: dict[str, bool] = {}
        for rid in cohort.rolls:
            capable = any(
                (c.transition_at(cohort.h_line) is not None
                 and c.transition_at(cohort.h_line).scope == f"cohort:{cohort.id}")
                for c in candidates.get(rid, [])
            )
            h_capable[rid] = capable

        forced_switch_rolls = [rid for rid, cap in h_capable.items() if cap]
        deferring = []
        for rid in cohort.rolls:
            if rid in forced_switch_rolls:
                continue
            roll = pkg.roll_by_id(rid)
            if not has_later_independent_sign(roll, cohort.h_line, checker):
                deferring.append(rid)

        if forced_switch_rolls and deferring:
            field_evidence: list[dict[str, Any]] = []
            for rid in deferring:
                roll = pkg.roll_by_id(rid)
                for line in roll.lines:
                    if abs(line.index - cohort.h_line) <= 1 and line.role == "parcel":
                        field_evidence.extend(_a_only_field_evidence(checker, line))
            conflicts.append(
                Conflict(
                    code="H_PROCEDURE_DEADLOCK",
                    restriction=(
                        f"Cohort {cohort.id} (same machine/shift {cohort.shift or 'H'}): the shared "
                        "pickup procedure must choose one new version at shift H. Rolls that can take "
                        "the H A→B switch force the common procedure; a roll whose fields around H "
                        "only recognise A cannot secretly stay on A at H unless it subsequently has "
                        "an explicit independent version-switch sign."
                    ),
                    rolls=sorted(set(cohort.rolls) & set(forced_switch_rolls + deferring)),
                    fields=field_evidence + [
                        {
                            "roll_id": rid,
                            "h_line": cohort.h_line,
                            "has_later_independent_sign": has_later_independent_sign(
                                pkg.roll_by_id(rid), cohort.h_line, checker
                            ),
                        }
                        for rid in deferring
                    ],
                    detail=(
                        f"H-switch-capable rolls={forced_switch_rolls}; "
                        f"rolls blocked at H without later independent sign={deferring}"
                    ),
                )
            )

    return conflicts


def _certify(pkg: Package, optimal_combos: list[dict[str, Candidate]], checker: Checker) -> list[dict]:
    cells: list[dict[str, Any]] = []
    for roll in pkg.rolls:
        if roll.is_block:
            continue
        roll_combos = [combo[roll.id] for combo in optimal_combos]
        for line in roll.lines:
            versions = [c.versions[line.index - 1] for c in roll_combos]
            layouts_selected = sorted(set(versions))
            layout_certified = len(layouts_selected) == 1
            field_rows: list[dict[str, Any]] = []
            for layout in layouts_selected:
                _native, reports = checker.parse(line, layout)
                plans_using = [i for i, v in enumerate(versions) if v == layout]
                for rep in reports:
                    observations = []
                    for pi in plans_using:
                        observations.append(
                            {
                                "plan": pi,
                                "native_value": rep.native_value,
                                "classification": rep.classification,
                                "converted_value": rep.converted_value,
                            }
                        )
                    values = [o["native_value"] for o in observations]
                    classes = [o["classification"] for o in observations]
                    provable = len(set(map(_stable, values))) == 1 and len(set(classes)) == 1
                    field_rows.append(
                        {
                            "layout": layout,
                            "field": rep.name,
                            "dtype": rep.dtype,
                            "byte_range": [rep.start, rep.end],
                            "raw_hex": rep.raw_hex,
                            "raw_ascii": rep.raw_ascii,
                            "values_across_minimum_plans": values,
                            "classifications": classes,
                            "provable": provable,
                            "provable_value": values[0] if provable else None,
                        }
                    )
            cells.append(
                {
                    "roll_id": roll.id,
                    "machine": roll.machine,
                    "shift": roll.shift,
                    "line": line.index,
                    "role": line.role,
                    "raw_hex": line.raw.hex(),
                    "raw_ascii": line.raw.decode("ascii", errors="replace"),
                    "layouts_selected_in_minimum_plans": layouts_selected,
                    "layout_certified": layout_certified,
                    "fields": field_rows,
                }
            )
    return cells


def _stable(value: Any) -> Any:
    try:
        import json

        return json.dumps(value, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return repr(value)


def solve_package(pkg: Package) -> SolveResult:
    checker = Checker()

    explicit_rolls = [r for r in pkg.rolls if not r.is_block]
    candidates: dict[str, list[Candidate]] = {}
    for roll in explicit_rolls:
        allowed = pkg.allowed_versions(roll.machine)
        cands = enumerate_sequences(roll.lines, allowed, checker)
        for c in cands:
            c.roll_id = roll.id
        candidates[roll.id] = cands

    cohort_evidence = {c.id: cohort_h_evidence(pkg, c, checker) for c in pkg.cohorts}

    if any(not candidates[r.id] for r in explicit_rolls):
        conflicts = _build_conflicts(pkg, candidates, checker, cohort_evidence)
        return SolveResult(
            feasible=False,
            package_name=pkg.name,
            conflicts=[c.to_dict() for c in conflicts],
            cohort_reports=list(cohort_evidence.values()),
            roll_candidates={rid: [c.to_dict() for c in cands[:12]] for rid, cands in candidates.items()},
        )

    combo_lists = [candidates[r.id] for r in explicit_rolls]
    roll_ids = [r.id for r in explicit_rolls]

    best_key: tuple[int, int] | None = None
    optimal_combos: list[dict[str, Candidate]] = []
    best_cohort_active: set[str] = set()

    for combo_tuple in product(*combo_lists):
        combo = {rid: cand for rid, cand in zip(roll_ids, combo_tuple)}
        active_cohorts: set[str] = set()
        rejected = False
        for cohort in pkg.cohorts:
            ev = cohort_evidence[cohort.id]
            h_transitions = {}
            for rid in cohort.rolls:
                cand = combo.get(rid)
                if cand is None:
                    rejected = True
                    break
                h_transitions[rid] = cand.transition_at(cohort.h_line)
            if rejected:
                break
            active_members = [
                rid
                for rid, t in h_transitions.items()
                if t is not None and t.scope == f"cohort:{cohort.id}"
            ]
            if active_members:
                if not ev["h_available"]:
                    rejected = True
                    break
                for rid in cohort.rolls:
                    if rid in active_members:
                        continue
                    roll = pkg.roll_by_id(rid)
                    if not has_later_independent_sign(roll, cohort.h_line, checker):
                        rejected = True
                        break
                if rejected:
                    break
                active_cohorts.add(cohort.id)
        if rejected:
            continue

        common = len(active_cohorts)
        independent = sum(combo[rid].independent_count for rid in roll_ids)
        key = (common, independent)
        if best_key is None or key < best_key:
            best_key = key
            optimal_combos = [combo]
            best_cohort_active = active_cohorts
        elif key == best_key:
            optimal_combos.append(combo)

    if best_key is None:
        conflicts = _build_conflicts(pkg, candidates, checker, cohort_evidence)
        return SolveResult(
            feasible=False,
            package_name=pkg.name,
            conflicts=[c.to_dict() for c in conflicts],
            cohort_reports=list(cohort_evidence.values()),
            roll_candidates={rid: [c.to_dict() for c in cands[:12]] for rid, cands in candidates.items()},
        )

    cells = _certify(pkg, optimal_combos, checker)

    plans = []
    for pi, combo in enumerate(optimal_combos):
        plans.append(
            {
                "plan_index": pi,
                "common_switch_cohorts": sorted(best_cohort_active) if pi == 0 else None,
                "objective": {"common": best_key[0], "independent": best_key[1]},
                "rolls": [combo[rid].to_dict() for rid in roll_ids],
            }
        )

    result = SolveResult(
        feasible=True,
        package_name=pkg.name,
        common_switch_count=best_key[0],
        independent_switch_count=best_key[1],
        minimum_plan_count=len(optimal_combos),
        plans=plans,
        cells=cells,
        cohort_reports=list(cohort_evidence.values()),
        roll_candidates={rid: [c.to_dict() for c in cands[:12]] for rid, cands in candidates.items()},
    )
    return result
