"""A 1000-site fixture of real array-Struct declaration locations.

Each site has multiple generations and usually multiple members, with legally
varied representations: full values, minimal prefixes, omitted tails, explicit
nulls, and empty payloads.  The matrix mixes:

* stable sites (compatible),
* appended optional fields (compatible),
* changed trailing defaults (incompatible, concrete read-back diff),
* null-vs-default evolution (incompatible at the same byte offset),
* approved/runtime label drift (incompatible selection).

Sites are yielded one at a time.  ``build`` can verify against a stored baseline
and emit fresh baseline records without ever holding the whole matrix.

The ``flip_default`` helper rebuilds one kind's generations with a different
trailing default.  It is used to demonstrate that a release change which old
type-level checks already rejected is still rejected, while the *new* measured
read-back difference is what the terminal prints.
"""

from __future__ import annotations

from typing import Iterator

from ..struct_compat import baseline as _baseline
from ..struct_compat.budget import RssBudget
from ..struct_compat.checker import check_site, leftover_baseline, verify_site
from ..struct_compat.introspect import spec_of
from ..struct_compat.model import Generation, Member, Site, SiteResult
from ..struct_compat.naming import define

SITE_COUNT = 1000
KINDS = ("stable", "append", "default", "null", "drift")


def _fields(kind: str):
    if kind == "default":
        return [("id", int), ("key", str), ("level", int, 1)]
    if kind == "null":
        return [("id", int), ("key", str), ("extra", str | None, None)]
    if kind == "drift":
        return [("id", int), ("key", str), ("count", int, 0)]
    return [("id", int), ("key", str), ("note", str, "")]


def _gen(version, fields, *, tag, module, approved=None):
    cls = define("Slot", fields, tag=tag, module=module)
    return Generation(version=version, spec=spec_of(cls), approved_tag=approved)


def _member(
    index: int, slot: int, kind: str, module: str, *, default: int | None = None
) -> Member:
    tag = f"t{index}-{slot}"
    base = _fields(kind)
    gens = [_gen("v1", base, tag=tag, module=module)]
    if kind == "append":
        gens.append(_gen("v2", [*base, ("added", str, "new")], tag=tag, module=module))
        gens.append(
            _gen(
                "v3",
                [*base, ("added", str, "new"), ("more", int, 0)],
                tag=tag,
                module=module,
            )
        )
    elif kind == "default":
        level = 1 if default is None else default
        gens.append(
            _gen("v2", [*base[:-1], ("level", int, level)], tag=tag, module=module)
        )
        gens.append(
            _gen("v3", [*base[:-1], ("level", int, level + 1)], tag=tag, module=module)
        )
    elif kind == "null":
        gens.append(
            _gen(
                "v2",
                [*base[:-1], ("extra", str, "defaulted")],
                tag=tag,
                module=module,
            )
        )
    elif kind == "drift":
        gens.append(
            _gen(
                "v2",
                [*base[:-1], ("count", int, 0)],
                tag=f"{tag}-next",
                module=module + ".next",
                approved=tag,
            )
        )
    else:
        gens.append(_gen("v2", base, tag=tag, module=module))
        gens.append(_gen("v3", [*base, ("opt", int, 0)], tag=tag, module=module))
    return Member(f"m{slot}", tuple(gens), display=f"Site{index}Shared")


def make_site(index: int, *, default: int | None = None) -> Site:
    kind = KINDS[index % len(KINDS)]
    module = f"fixture.site{index}"
    members = [_member(index, 0, kind, module, default=default)]
    if index % 3 == 0:
        second = "stable" if kind != "stable" else "append"
        members.append(_member(index, 1, second, module + ".other", default=default))
    return Site(name=f"site{index}", members=tuple(members))


def iter_sites(count: int = SITE_COUNT) -> Iterator[Site]:
    for index in range(count):
        yield make_site(index)


def flip_default(site: Site) -> Site:
    """A release mutation: change the trailing default of a ``default`` site.

    This models a one-version release flipping a default item in place.  Old
    checks that rejected it must still reject it; the measured read-back diff
    must now name the new real value.
    """
    index = int(site.name.removeprefix("site"))
    if KINDS[index % len(KINDS)] != "default":
        return site
    return make_site(index, default=4)


def build(
    count: int = SITE_COUNT,
    *,
    baseline_path=None,
    out_path=None,
    budget: RssBudget | None = None,
    mutate=None,
) -> list[SiteResult]:
    """Stream the matrix, optionally verifying and writing baselines."""
    stored = _baseline.iter_records(baseline_path) if baseline_path else None
    results: list[SiteResult] = []
    out = None
    try:
        if out_path is not None:
            from pathlib import Path

            out_path = Path(out_path)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out = out_path.with_suffix(out_path.suffix + ".tmp").open(
                "w", encoding="utf-8"
            )
        for site in iter_sites(count):
            if mutate is not None:
                site = mutate(site)
            if stored is not None:
                try:
                    record = next(stored)
                except StopIteration:
                    result = check_site(site)
                else:
                    result = verify_site(site, record)
            else:
                result = check_site(site)
            if out is not None:
                import json

                out.write(
                    json.dumps(
                        _baseline.record(result), sort_keys=True, ensure_ascii=False
                    )
                )
                out.write("\n")
            results.append(result)
            if budget is not None:
                budget.sample()
        if stored is not None:
            leftover = leftover_baseline(stored)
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
        if out is not None:
            out.close()
            import os

            os.replace(out_path.with_suffix(out_path.suffix + ".tmp"), out_path)
            out = None
    finally:
        if out is not None:
            out.close()
    return results


def summarize(results: list[SiteResult]) -> str:
    bad = [r for r in results if not r.compatible]
    return (
        f"fixture: {len(results)} sites | compatible "
        f"{len(results) - len(bad)} | incompatible {len(bad)}"
    )
