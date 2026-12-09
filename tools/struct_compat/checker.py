"""End-to-end orchestration for the array-Struct compatibility checker."""

from __future__ import annotations

import dataclasses
import json
import os
from pathlib import Path
from typing import Iterable

from . import baseline as _baseline
from .budget import RssBudget
from .candidates import candidates_across_generations
from .model import Failure, Site, SiteResult
from .probe import decoder as _decoder_impl
from .probe import encode as _encode_impl
from .probe import probe
from .structural import check_generations, check_union
from .witness import shortest, shortest_per_member


def prepare(site: Site) -> Site:
    """Fill in whole-value candidates and drop ones their source generation
    itself cannot decode.

    A candidate must be a legal value of its own source generation; otherwise
    its failure describes a broken fixture, not an incompatibility.  Failing in
    a *different* generation is exactly what the probe must catch.
    """
    if not site.candidates:
        candidates = []
        for member in site.members:
            candidates.extend(candidates_across_generations(member))
        site = dataclasses.replace(site, candidates=tuple(candidates))
    legal = []
    for candidate in site.candidates:
        member = site.member(candidate.member)
        source = member.generation(candidate.source_version)
        ok = True
        for protocol in site.representations:
            try:
                buf = _encode_impl(protocol, candidate.value)
                _decoder_impl(protocol, source.cls).decode(buf)
            except Exception:
                ok = False
                break
        if ok:
            legal.append(candidate)
    return dataclasses.replace(site, candidates=tuple(legal))


def check_site(site: Site) -> SiteResult:
    site = prepare(site)
    failures: list[Failure] = []
    failures.extend(check_union(site))
    for member in site.members:
        for older, newer in zip(member.generations, member.generations[1:]):
            failures.extend(check_generations(site, older, newer))

    reads, probe_failures = probe(site)
    failures.extend(probe_failures)

    witness = None
    member_witnesses: dict = {}
    if not failures:
        witness = shortest(site, reads)
        member_witnesses = shortest_per_member(site, reads)
        if witness is None:
            failures.append(
                Failure(
                    "witness",
                    "no single whole value reopens under every generation",
                    site=site.name,
                    member=",".join(m.name for m in site.members),
                )
            )
        missing = [m.name for m in site.members if m.name not in member_witnesses]
        if missing:
            failures.append(
                Failure(
                    "witness",
                    "no whole-value witness reaches the common contract",
                    site=site.name,
                    member=",".join(missing),
                )
            )
    return SiteResult(
        site=site.name,
        compatible=not failures,
        failures=failures,
        witness=witness,
        member_witnesses=member_witnesses,
        reads=reads,
    )


def verify_site(site: Site, stored: dict) -> SiteResult:
    """Re-probe the live site, then diff fresh read-backs against a record."""
    result = check_site(site)
    diffs = _baseline.compare_record(stored, result)
    if not diffs:
        return result
    return dataclasses.replace(
        result,
        compatible=False,
        failures=[*result.failures, *diffs],
        witness=None,
    )


def run(
    sites: Iterable[Site],
    *,
    budget: RssBudget | None = None,
    baseline=None,
    evidence_path=None,
    collect_evidence: bool = False,
):
    """Evaluate sites one at a time.

    With ``baseline`` (an iterable of stored records in the same order), each
    fresh result is compared to its record and record order is checked.

    Raw read-backs are streamed as newline-delimited JSON records to
    ``evidence_path`` when given, and are always dropped from the returned
    results.  This is what keeps a 1000-site run inside a 64 MiB resident
    budget: only verdicts, failures, and witnesses are retained.
    """
    results: list[SiteResult] = []
    evidence: dict[str, list] = {}
    stored_iter = iter(baseline) if baseline is not None else None
    handle = None
    temp_path = None

    if evidence_path is not None:
        evidence_path = Path(evidence_path)
        evidence_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = evidence_path.with_suffix(evidence_path.suffix + ".tmp")
        handle = temp_path.open("w", encoding="utf-8")

    try:
        for site in sites:
            if stored_iter is not None:
                try:
                    stored = next(stored_iter)
                except StopIteration:
                    result = check_site(site)
                    result = dataclasses.replace(
                        result,
                        compatible=False,
                        failures=[
                            *result.failures,
                            Failure(
                                "baseline",
                                "site is missing from the stored baseline",
                                site=site.name,
                            ),
                        ],
                        witness=None,
                    )
                else:
                    result = verify_site(site, stored)
            else:
                result = check_site(site)
            if handle is not None:
                handle.write(
                    json.dumps(
                        _baseline.record(result), sort_keys=True, ensure_ascii=False
                    )
                )
                handle.write("\n")
            if collect_evidence:
                evidence[result.site] = result.reads
            results.append(dataclasses.replace(result, reads=[]))
            if budget is not None:
                budget.sample()
        if stored_iter is not None:
            leftover = leftover_baseline(stored_iter)
            if leftover:
                results.append(
                    SiteResult(
                        site="<baseline>",
                        compatible=False,
                        failures=leftover,
                        witness=None,
                        member_witnesses={},
                        reads=[],
                    )
                )
    finally:
        if handle is not None:
            handle.close()
            os.replace(temp_path, evidence_path)
    return results, evidence


def leftover_baseline(stored_iter) -> list[Failure]:
    """Records past the end of the live site matrix."""
    failures = []
    for stored in stored_iter:
        failures.append(
            Failure(
                "baseline",
                "baseline has a site that no longer exists",
                site=stored.get("site", "?"),
            )
        )
    return failures


def render(result: SiteResult, *, max_failures: int = 6) -> str:
    """Plain-text report for one site."""
    status = "COMPATIBLE" if result.compatible else "INCOMPATIBLE"
    lines = [f"[{status}] {result.site}"]
    if result.compatible and result.witness is not None:
        lines.append(f"  witness: {result.witness.source} -> {result.witness.value!r}")
        for member, candidate in result.member_witnesses.items():
            lines.append(
                f"  witness[{member}]: {candidate.source} -> {candidate.value!r}"
            )
    else:
        lines.append(
            "  failing subtypes: "
            + (", ".join(result.failing_members()) or "<none>")
        )
        for index, failure in enumerate(result.failures):
            if index >= max_failures:
                lines.append(f"  ... and {len(result.failures) - max_failures} more")
                break
            lines.append("  " + failure.summary())
    return "\n".join(lines)


def render_many(results: list[SiteResult], *, max_site_failures: int = 3) -> str:
    total = len(results)
    bad = [r for r in results if not r.compatible]
    lines = [
        f"sites: {total} | compatible: {total - len(bad)} | incompatible: {len(bad)}"
    ]
    for result in bad[:max_site_failures]:
        lines.append(render(result))
    if len(bad) > max_site_failures:
        lines.append(f"... and {len(bad) - max_site_failures} more incompatible sites")
    return "\n".join(lines)


def summarize_results(results: list[SiteResult]) -> str:
    total = len(results)
    bad = [r for r in results if not r.compatible]
    return (
        f"summary: {total} sites | compatible {total - len(bad)} | "
        f"incompatible {len(bad)}"
    )
