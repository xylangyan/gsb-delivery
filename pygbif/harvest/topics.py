"""Coverage assembly and topic/topic-group publication rules.

A topic is complete only when every page position is covered by receipts that
all carry the same approved revision, and every page digest and every
overlapping/adjoining boundary record agrees.

Receipts may come from several approved sources.  A single source may cover the
whole grid; when no source does, the assembler may join compatible slices from
different sources, but only across seams whose ranges are contiguous and whose
page digests and boundary records agree.  A topic group that requires a common
revision cannot let its members pick mutually incompatible assemblies.
"""

from .receipts import (
    BLOCKING_CONFLICT,
    BLOCKING_DIGEST,
    BLOCKING_GAP,
    BLOCKING_SEAM,
    coverage_gaps,
    coverage_signature,
    effective_range,
    edge_conflicts,
    seam_conflicts,
)


class CompletenessError(RuntimeError):
    """Raised when a topic or topic group cannot lawfully produce a product."""


BLOCKING_KINDS = (BLOCKING_CONFLICT, BLOCKING_DIGEST, BLOCKING_GAP, BLOCKING_SEAM)


def _ordered(receipts):
    return sorted(
        receipts,
        key=lambda item: (
            item["page_start"],
            item["page_end"],
            item["source_id"],
            item["receipt_id"],
        ),
    )


def _problem_key(problem):
    return (
        problem.get("kind"),
        problem.get("page"),
        problem.get("row"),
        problem.get("left_receipt"),
        problem.get("right_receipt"),
        problem.get("reason"),
    )


def _pair_problems(receipts):
    problems = list(edge_conflicts(receipts))
    ordered = _ordered(receipts)
    for index, left in enumerate(ordered):
        for right in ordered[index + 1 :]:
            if right["page_start"] > effective_range(left)[1] + 1:
                break
            problems.extend(seam_conflicts(left, right))
    seen = set()
    unique = []
    for problem in problems:
        key = _problem_key(problem)
        if key in seen:
            continue
        seen.add(key)
        unique.append(problem)
    return unique


def assess_receipts(receipts, page_count):
    """Assess one source's receipts as a standalone slice."""
    ranges = [effective_range(receipt) for receipt in receipts]
    gaps = coverage_gaps(ranges, page_count)
    problems = _pair_problems(receipts)
    blocking = [
        problem for problem in problems if problem.get("kind") in BLOCKING_KINDS
    ]
    return {
        "gaps": gaps,
        "problems": problems,
        "blocking": blocking,
        "complete": not gaps and not blocking,
        "coverage_signature": coverage_signature(receipts),
    }


def _part(receipt):
    return {
        "source_id": receipt["source_id"],
        "receipt_id": receipt["receipt_id"],
        "revision_ids": receipt["revision_ids"],
        "page_start": receipt["page_start"],
        "page_end": receipt["page_end"],
        "last_confirmed_page": receipt["last_confirmed_page"],
        "counter_signature": receipt.get("counter_signature"),
        "coverage_signature": coverage_signature([receipt]),
    }


def assemble_cover(receipts, page_count):
    """Greedily join compatible receipts into a full cover, or return ``None``.

    ``receipts`` may come from several sources.  A candidate receipt is taken
    only when it does not disagree with any already chosen receipt and when its
    effective range is contiguous with the current cover frontier.  A gap that
    no later receipt fills makes the assembly fail.
    """
    if page_count <= 0:
        return {"parts": [], "sources": [], "pages": [], "gaps": []}
    ordered = _ordered(receipts)
    chosen = []
    cursor = 0
    for receipt in ordered:
        start, end = effective_range(receipt)
        if end < cursor or start > cursor:
            continue
        candidate = chosen + [receipt]
        problems = _pair_problems(candidate)
        if any(problem.get("kind") in BLOCKING_KINDS for problem in problems):
            continue
        chosen.append(receipt)
        cursor = max(cursor, end + 1)
        if cursor >= page_count:
            break
    if cursor < page_count:
        return None
    parts = [_part(receipt) for receipt in _ordered(chosen)]
    return {
        "parts": parts,
        "sources": sorted({part["source_id"] for part in parts}),
        "pages": sorted(
            {
                page
                for receipt in chosen
                for page in range(*_range_bounds(effective_range(receipt), page_count))
            }
        ),
        "gaps": [],
        "coverage_signature": coverage_signature(chosen),
    }


def _range_bounds(bounds, page_count):
    start, end = bounds
    return max(0, start), min(page_count - 1, end) + 1


def enumerate_candidates(revision_ids, sources_by_receipts, page_count):
    """Enumerate deterministic candidates for one topic."""
    revisions = sorted(str(item) for item in revision_ids)
    candidates = []
    for source_id, receipts in sorted(sources_by_receipts.items()):
        if not receipts:
            continue
        if any(receipt["revision_ids"] != revisions for receipt in receipts):
            continue
        assessment = assess_receipts(receipts, page_count)
        if not assessment["complete"]:
            continue
        parts = [_part(receipt) for receipt in _ordered(receipts)]
        candidates.append(
            {
                "kind": "single_source",
                "source_id": source_id,
                "sources": [source_id],
                "parts": parts,
                "pages": list(range(page_count)),
                "gaps": [],
                "coverage_signature": assessment["coverage_signature"],
            }
        )
    if not candidates:
        pool = [
            receipt
            for receipts in sources_by_receipts.values()
            for receipt in receipts
            if receipt["revision_ids"] == revisions
        ]
        assembly = assemble_cover(pool, page_count)
        if assembly is not None:
            assembly["kind"] = "composite"
            candidates.append(assembly)
    candidates.sort(
        key=lambda item: (
            0 if item["kind"] == "single_source" else 1,
            len(item["sources"]),
            item["sources"],
            item["coverage_signature"],
        )
    )
    return candidates


def assess_topic(topic_id, revision_ids, sources_by_receipts, page_count):
    revisions = sorted(str(item) for item in revision_ids)
    candidates = enumerate_candidates(revisions, sources_by_receipts, page_count)
    source_reports = {}
    for source_id, receipts in sorted(sources_by_receipts.items()):
        source_reports[source_id] = {
            "receipt_count": len(receipts),
            "assessment": assess_receipts(receipts, page_count),
            "revisions": sorted(
                {",".join(receipt["revision_ids"]) for receipt in receipts}
            ),
        }
    return {
        "topic_id": topic_id,
        "revision_ids": revisions,
        "page_count": page_count,
        "sources": source_reports,
        "candidates": candidates,
        "complete": bool(candidates),
        "candidate": candidates[0] if candidates else None,
        "alternates": candidates[1:],
    }


def assess_group(group, member_assessments):
    revisions = sorted(
        str(item) for item in group.get("approved_revision_ids", [])
    )
    requires_common = bool(group.get("requires_common_revision", True))
    failures = []
    if requires_common and not revisions:
        failures.append({"reason": "topic group has no common approved revision"})
    for topic_id, assessment in sorted(member_assessments.items()):
        if not assessment.get("complete"):
            failures.append({"topic_id": topic_id, "reason": "topic is not complete"})
            continue
        for part in assessment["candidate"]["parts"]:
            if requires_common and revisions and part["revision_ids"] != revisions:
                failures.append(
                    {
                        "topic_id": topic_id,
                        "reason": "candidate uses an incompatible revision",
                    }
                )
                break
    return {
        "topic_group_id": group.get("topic_group_id"),
        "approved_revision_ids": revisions,
        "requires_common_revision": requires_common,
        "members": [
            {
                "topic_id": topic_id,
                "complete": bool(assessment.get("complete")),
                "candidate": assessment.get("candidate"),
                "sources": assessment.get("sources"),
            }
            for topic_id, assessment in sorted(member_assessments.items())
        ],
        "failures": failures,
        "ready": not failures,
    }


def assert_complete(assessment):
    if not assessment.get("complete"):
        raise CompletenessError(
            "topic %s is not complete: no agreeing full-cover candidate"
            % assessment.get("topic_id")
        )
    return assessment["candidate"]


def assert_group_ready(assessment):
    if assessment.get("requires_common_revision") and not assessment.get("ready"):
        reasons = "; ".join(
            failure.get("reason", "unknown") for failure in assessment["failures"]
        )
        raise CompletenessError(
            "topic group %s cannot co-publish: %s"
            % (assessment.get("topic_group_id"), reasons)
        )
    return assessment
