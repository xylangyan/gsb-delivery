# SPDX-FileCopyrightText: 2026 spdx contributors
#
# SPDX-License-Identifier: Apache-2.0
"""Cross-package reconciliation for legacy verification-code exclusions."""

from __future__ import annotations

import itertools
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Set, Tuple

from spdx_tools.spdx.legacy_verification.exclusions import interpretations_for_revision
from spdx_tools.spdx.legacy_verification.model import (
    AmbiguityCause,
    ExclusionInterpretation,
    PackageRevision,
    ParticipationConflict,
    PathReport,
    PathStatus,
    ReconciliationResult,
    ReconciliationStatus,
    Resolution,
    SameOriginal,
)


@dataclass
class _PackageOptions:
    package_id: str
    revision: PackageRevision
    interpretations: List[ExclusionInterpretation]


def _group_revisions(revisions: Sequence[PackageRevision]) -> Dict[str, List[PackageRevision]]:
    """Group all versions of the same package together.

    A repeated package id is treated as a revision history, not as a second
    package. The order in which the caller passes revisions is the version
    order; the last eligible revision is used for output.
    """
    grouped: Dict[str, List[PackageRevision]] = {}
    for revision in revisions:
        grouped.setdefault(revision.package_id, []).append(revision)
    return grouped


def _group_by_exclusion_list(
    grouped: Dict[str, List[PackageRevision]],
) -> List[List[PackageRevision]]:
    """Group revisions that explicitly sign/reuse the same exclusion list.

    A revision marked ``signed`` continues the exclusion list of the previous
    revision of the same package even when the ticket does not carry a list id.
    This is the "signed as the next version using the same exclusion sheet"
    evidence from the archive. Sibling packages may also sign the same list id
    across package boundaries.
    """
    lineages: Dict[str, List[PackageRevision]] = {}
    for package_id, revisions in grouped.items():
        previous_key: Optional[str] = None
        for index, revision in enumerate(revisions):
            list_id = revision.signed_exclusion_list or revision.exclusion_list_id
            if list_id:
                key = f"list:{list_id}"
            elif revision.signed and previous_key is not None:
                key = previous_key
            else:
                key = f"version:{package_id}:{index}"
            lineages.setdefault(key, []).append(revision)
            previous_key = key
    return list(lineages.values())


def _choose_output_revision(revisions: Sequence[PackageRevision]) -> PackageRevision:
    eligible = [revision for revision in revisions if revision.include_in_output]
    return (eligible or list(revisions))[-1]


def _common_keys(revisions: Sequence[PackageRevision]) -> Optional[Set[Tuple[str, ...]]]:
    common: Optional[Set[Tuple[str, ...]]] = None
    for revision in revisions:
        keys = {interpretation.key for interpretation in interpretations_for_revision(revision)}
        common = keys if common is None else common & keys
    return common


def _ordered_interpretations(
    revision: PackageRevision, allowed: Set[Tuple[str, ...]]
) -> List[ExclusionInterpretation]:
    return [
        interpretation
        for interpretation in interpretations_for_revision(revision)
        if interpretation.key in allowed
    ]


def _package_options(
    grouped: Dict[str, List[PackageRevision]],
) -> Dict[str, _PackageOptions]:
    allowed_by_revision: Dict[int, Set[Tuple[str, ...]]] = {}
    for revisions in _group_by_exclusion_list(grouped):
        if len(revisions) < 2:
            continue
        # A signed exclusion list is evidence that the *ordered paths* are the
        # same, not that every package must choose the same split. Intersect
        # only within each package's own revision line; cross-package list ids
        # are still checked through the same-original participation evidence.
        by_package: Dict[str, List[PackageRevision]] = {}
        for revision in revisions:
            by_package.setdefault(revision.package_id, []).append(revision)
        for package_revisions in by_package.values():
            if len(package_revisions) < 2:
                continue
            common = _common_keys(package_revisions)
            if common is None:
                continue
            for revision in package_revisions:
                allowed_by_revision[id(revision)] = common

    options: Dict[str, _PackageOptions] = {}
    for package_id, revisions in grouped.items():
        output_revision = _choose_output_revision(revisions)
        allowed = allowed_by_revision.get(id(output_revision))
        if allowed is None and len(allowed_by_revision) > 0:
            # A signed revision of this package may have narrowed the list even
            # if the latest output revision itself did not carry the list id.
            inherited = [
                allowed_by_revision[id(revision)]
                for revision in revisions
                if id(revision) in allowed_by_revision
            ]
            if inherited:
                allowed = set.intersection(*inherited)
        if allowed is None:
            interpretations = interpretations_for_revision(output_revision)
        else:
            interpretations = _ordered_interpretations(output_revision, allowed)
        if not interpretations:
            continue
        options[package_id] = _PackageOptions(
            package_id=package_id,
            revision=output_revision,
            interpretations=interpretations,
        )
    return options


def _included_paths(revision: PackageRevision, excluded_paths: Tuple[str, ...]) -> Tuple[str, ...]:
    excluded = set(excluded_paths)
    return tuple(path for path in revision.paths if path not in excluded)


def _solution(option: _PackageOptions, interpretation: ExclusionInterpretation) -> Resolution:
    return Resolution(
        package_id=option.package_id,
        excluded_paths=interpretation.excluded_paths,
        included_paths=_included_paths(option.revision, interpretation.excluded_paths),
        source_id=option.revision.source_id,
        revision=option.revision.revision,
        verification_code=option.revision.verification_code,
        package=option.revision.package,
        creation_info=option.revision.creation_info,
    )


def _build_solution(
    options: Sequence[_PackageOptions], choice: Sequence[int]
) -> Dict[str, Resolution]:
    return {
        option.package_id: _solution(option, option.interpretations[index])
        for option, index in zip(options, choice)
    }


def _included_count(solution: Dict[str, Resolution], original: SameOriginal) -> int:
    count = 0
    for package_id, path in original.occurrences:
        resolution = solution.get(package_id)
        if resolution is not None and path in resolution.included_paths:
            count += 1
    return count


def _is_feasible(
    solution: Dict[str, Resolution],
    originals: Sequence[SameOriginal],
    require_exactly_once: bool,
) -> bool:
    for original in originals:
        count = _included_count(solution, original)
        if require_exactly_once and count != 1:
            return False
        if not require_exactly_once and count > 1:
            return False
    return True


def _path_report(solutions: Sequence[Dict[str, Resolution]]) -> PathReport:
    """Classify each path across all surviving solutions.

    Package-qualified entries in ``provable`` preserve context. The plain
    ``must_exclude``/``must_include``/``unresolved`` lists are only populated
    when a path has that status in every package where it occurs.
    """
    report = PathReport()
    package_paths: Dict[Tuple[str, str], List[bool]] = {}
    for solution in solutions:
        for package_id, resolution in solution.items():
            included = set(resolution.included_paths)
            for path in resolution.included_paths + resolution.excluded_paths:
                package_paths.setdefault((package_id, path), []).append(path in included)

    path_values: Dict[str, List[bool]] = {}
    for (package_id, path), values in package_paths.items():
        path_values.setdefault(path, []).extend(values)
        if all(values):
            status, included = PathStatus.MUST_INCLUDE, True
        elif not any(values):
            status, included = PathStatus.MUST_EXCLUDE, False
        else:
            status, included = PathStatus.UNRESOLVED, False
        report.provable[f"{package_id}:{path}"] = (status, included)

    for path, values in path_values.items():
        if all(values):
            report.add(path, PathStatus.MUST_INCLUDE, True)
        elif not any(values):
            report.add(path, PathStatus.MUST_EXCLUDE, False)
        else:
            report.add(path, PathStatus.UNRESOLVED, False)
    return report


def _conflicts(
    solutions: Sequence[Dict[str, Resolution]], originals: Sequence[SameOriginal]
) -> List[ParticipationConflict]:
    conflicts: List[ParticipationConflict] = []
    for original in originals:
        counts = [_included_count(solution, original) for solution in solutions]
        if not counts:
            continue
        if all(count == 0 for count in counts):
            conflicts.append(
                ParticipationConflict(
                    path=original.paths[0],
                    package_ids=original.package_ids,
                    included_count=0,
                    reason="excluded_in_every_package",
                    original_label=original.label,
                )
            )
        elif all(count > 1 for count in counts):
            conflicts.append(
                ParticipationConflict(
                    path=original.paths[0],
                    package_ids=original.package_ids,
                    included_count=counts[0],
                    reason="included_in_multiple_packages",
                    original_label=original.label,
                )
            )
        elif any(count != 1 for count in counts):
            conflicts.append(
                ParticipationConflict(
                    path=original.paths[0],
                    package_ids=original.package_ids,
                    included_count=counts[0],
                    reason="participation_not_unique",
                    original_label=original.label,
                )
            )
    return conflicts


def _cause_groups(
    options: Sequence[_PackageOptions],
    solutions: Sequence[Dict[str, Resolution]],
    originals: Sequence[SameOriginal],
) -> Dict[str, List[AmbiguityCause]]:
    segmentation: List[AmbiguityCause] = []
    for option in options:
        if len(option.interpretations) <= 1:
            continue
        paths: List[str] = []
        for interpretation in option.interpretations:
            for path in interpretation.excluded_paths:
                if path not in paths:
                    paths.append(path)
        segmentation.append(
            AmbiguityCause(
                kind="segmentation",
                paths=tuple(paths),
                package_ids=(option.package_id,),
                message=(
                    f"{option.package_id}: the old space-separated exclusion text admits "
                    f"{len(option.interpretations)} code-consistent interpretations"
                ),
            )
        )

    identity: List[AmbiguityCause] = []
    for original in originals:
        counts = {_included_count(solution, original) for solution in solutions}
        if len(counts) > 1:
            identity.append(
                AmbiguityCause(
                    kind="identity",
                    paths=original.paths,
                    package_ids=original.package_ids,
                    message="same-original evidence admits more than one exactly-once assignment",
                )
            )
    return {"segmentation": segmentation, "identity": identity}


def reconcile_revisions(
    revisions: Sequence[PackageRevision],
    same_originals: Sequence[SameOriginal] = (),
    require_exactly_once: bool = True,
) -> ReconciliationResult:
    """Reconcile legacy exclusion evidence across package revisions.

    Each package contributes its code-consistent exclusion interpretations.
    Revisions that sign/reuse the same exclusion list intersect those
    interpretations. The Cartesian product is filtered by the same-original
    exactly-once evidence. Only a unique solution may produce a supplement.
    """
    revisions = list(revisions)
    originals = list(same_originals)
    grouped = _group_revisions(revisions)
    options = list(_package_options(grouped).values())

    if not options:
        diagnostics = []
        for package_id, package_revisions in grouped.items():
            for revision in package_revisions:
                if not interpretations_for_revision(revision):
                    diagnostics.append(
                        f"{package_id}/{revision.revision or ''}: no exclusion split "
                        f"matches trusted verification code {revision.verification_code}"
                    )
        return ReconciliationResult(
            status=ReconciliationStatus.IMPOSSIBLE,
            revisions=revisions,
            diagnostics=diagnostics
            or ["no revision has an exclusion interpretation matching its trusted verification code"],
        )

    choices = [range(len(option.interpretations)) for option in options]
    feasible: List[Dict[str, Resolution]] = []
    raw: List[Dict[str, Resolution]] = []
    for choice in itertools.product(*choices):
        candidate = _build_solution(options, choice)
        raw.append(candidate)
        if _is_feasible(candidate, originals, require_exactly_once):
            feasible.append(candidate)

    if not feasible:
        conflicts = _conflicts(raw, originals)
        status = ReconciliationStatus.CONFLICT if conflicts else ReconciliationStatus.IMPOSSIBLE
        return ReconciliationResult(
            status=status,
            revisions=revisions,
            conflicts=conflicts,
            path_report=_path_report(raw),
            causes=_cause_groups(options, raw, originals),
            diagnostics=[
                "no assignment satisfies the same-original exactly-once requirement"
                if conflicts
                else "the supplied evidence is internally inconsistent"
            ],
        )

    result = ReconciliationResult(
        status=ReconciliationStatus.UNIQUE if len(feasible) == 1 else ReconciliationStatus.AMBIGUOUS,
        revisions=revisions,
        solutions=feasible,
        path_report=_path_report(feasible),
        causes=_cause_groups(options, feasible, originals),
    )
    result.resolutions = feasible[0]
    for resolution in result.resolutions.values():
        if resolution.creation_info is not None and result.creation_info is None:
            result.creation_info = resolution.creation_info
            break
    if result.status == ReconciliationStatus.AMBIGUOUS:
        result.diagnostics.append(
            "more than one assignment satisfies all evidence; no supplement may be issued"
        )
    return result


def reconcile_packages(
    revisions: Sequence[PackageRevision],
    same_originals: Sequence[SameOriginal] = (),
    require_exactly_once: bool = True,
) -> ReconciliationResult:
    """Package-oriented alias for :func:`reconcile_revisions`."""
    return reconcile_revisions(revisions, same_originals, require_exactly_once)


def reconcile_incremental(
    base: ReconciliationResult,
    revision: PackageRevision,
    same_originals: Sequence[SameOriginal] = (),
    require_exactly_once: bool = True,
) -> ReconciliationResult:
    """Add one package revision to an existing reconciliation.

    Only the new revision's paths are examined. Existing solutions are reused
    from ``base``; unrelated package originals are never re-read. This is the
    intended entry point when a supplement is extended by one package whose
    proof covers only some paths.
    """
    if base.status not in (ReconciliationStatus.UNIQUE, ReconciliationStatus.AMBIGUOUS):
        raise ValueError("an incremental proof needs a unique or ambiguous base result")

    base_solutions = base.solutions or [base.resolutions]
    interpretations = interpretations_for_revision(revision)
    if not interpretations:
        return ReconciliationResult(
            status=ReconciliationStatus.IMPOSSIBLE,
            revisions=list(base.revisions) + [revision],
            diagnostics=[
                f"{revision.package_id}: no exclusion split matches trusted verification code "
                f"{revision.verification_code}"
            ],
        )

    option = _PackageOptions(
        package_id=revision.package_id,
        revision=revision,
        interpretations=interpretations,
    )
    feasible: List[Dict[str, Resolution]] = []
    raw: List[Dict[str, Resolution]] = []
    for base_solution in base_solutions:
        for interpretation in interpretations:
            candidate = dict(base_solution)
            candidate[revision.package_id] = _solution(option, interpretation)
            raw.append(candidate)
            if _is_feasible(candidate, same_originals, require_exactly_once):
                feasible.append(candidate)

    revisions = list(base.revisions) + [revision]
    if not feasible:
        conflicts = _conflicts(raw, same_originals)
        return ReconciliationResult(
            status=ReconciliationStatus.CONFLICT if conflicts else ReconciliationStatus.IMPOSSIBLE,
            revisions=revisions,
            conflicts=conflicts,
            path_report=_path_report(raw),
            causes=_cause_groups([], raw, same_originals),
            diagnostics=["the new package cannot satisfy the exactly-once requirement"],
        )

    result = ReconciliationResult(
        status=ReconciliationStatus.UNIQUE if len(feasible) == 1 else ReconciliationStatus.AMBIGUOUS,
        revisions=revisions,
        solutions=feasible,
        path_report=_path_report(feasible),
        causes=_cause_groups([], feasible, same_originals),
    )
    result.resolutions = feasible[0]
    result.creation_info = base.creation_info
    return result
