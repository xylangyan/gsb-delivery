#!/usr/bin/env python3
"""
Independent acceptance check for the package-group approval service built on
``packaging.dependency_groups``.

This script exercises the behavior described by the task prompt end to end and
prints one PASS line per acceptance criterion, including the two quantitative
bounds (shared-memory ratio at 50,000 groups / 15 windows and version-release
query latency ratio). It needs no pytest and no network access.

Run from the workspace root:

    .venv/bin/python approval_service_check.py          # full 50k-group benchmark
    .venv/bin/python approval_service_check.py --quick   # small/fast smoke scale

Exit code is 0 only when every check passes.
"""
from __future__ import annotations

import gc
import os
import sys
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "src")
if os.path.isdir(SRC) and SRC not in sys.path:
    sys.path.insert(0, SRC)

from packaging.dependency_groups import (  # noqa: E402
    CyclicDependencyGroup,
    DependencyGroupCatalog,
    DependencyGroupResolver,
    DependencyGroupVersions,
    open_review_sheet,
    resolve_dependency_groups,
)
from packaging.errors import ExceptionGroup  # noqa: E402
from packaging.requirements import InvalidRequirement, Requirement  # noqa: E402

QUICK = "--quick" in sys.argv

CHECKS: list[tuple[str, str, object]] = []


def check(check_id: str, description: str):
    def register(fn):
        CHECKS.append((check_id, description, fn))
        return fn

    return register


APPROVAL_GROUPS = {
    "root": [
        "click",
        {"include-group": "Runtime"},
        {"include-group": "other"},
    ],
    "Runtime": [
        "click",
        {"include-group": "Common"},
    ],
    "common": ["shared==1.0"],
    "other": [
        {"include-group": "RUNTIME"},
        "click",
    ],
}
EXPECTED = (
    "click",
    "click",
    "shared==1.0",
    "click",
    "shared==1.0",
    "click",
)


@check("AC1", "normal ordered output equals the legacy functional expansion")
def ac1() -> str:
    sheet = DependencyGroupCatalog(APPROVAL_GROUPS).open_sheet("root")
    assert sheet.values() == EXPECTED
    assert resolve_dependency_groups(APPROVAL_GROUPS, "root") == EXPECTED
    resolver = DependencyGroupResolver(APPROVAL_GROUPS)
    assert [str(r) for r in sheet.resolve()] == [
        str(r) for r in resolver.resolve("root")
    ]
    return f"{len(sheet)} occurrences, order and duplicates preserved"


@check("AC2", "case-variant includes from different scopes keep original references")
def ac2() -> str:
    catalog = DependencyGroupCatalog(APPROVAL_GROUPS)
    sheet = catalog.open_sheet("root")
    routes = [
        tuple(h.include_group for h in occ.reference.hops)
        for occ in sheet.occurrences
    ]
    assert routes == [
        (),
        ("Runtime",),
        ("Runtime", "Common"),
        ("other", "RUNTIME"),
        ("other", "RUNTIME", "Common"),
        ("other",),
    ], routes
    # Every reference resolves back to the exact raw item in the held table.
    for occ in sheet.occurrences:
        ref = occ.reference
        raw_group = catalog.groups[ref.group]
        assert raw_group[ref.index] == ref.raw
        assert ref.source == ref.raw
    assert sheet.occurrences[3].reference.location == (
        "root[2] include 'other' -> other[0] include 'RUNTIME' "
        "-> Runtime[0] 'click'"
    )
    variants = [
        hop
        for occ in sheet.occurrences
        for hop in occ.reference.hops
        if hop.include_group in {"Runtime", "RUNTIME"}
    ]
    assert {h.target for h in variants} == {"runtime"}
    assert {h.declared_group for h in variants} == {"root", "other"}
    return "both spellings converge on normalized 'runtime' with full provenance"


@check("AC3", "every occurrence has an independent trial value")
def ac3() -> str:
    catalog = DependencyGroupCatalog(APPROVAL_GROUPS)
    window_a = catalog.open_sheet("root", name="window-A")
    window_b = catalog.open_sheet("root", name="window-B")
    window_a.set_trial_value(1, "click[security]")
    window_a.set_trial_value(3, Requirement("click[dev]"))
    assert window_a.preview() == (
        "click",
        "click[security]",
        "shared==1.0",
        "click[dev]",
        "shared==1.0",
        "click",
    )
    assert window_b.preview() == EXPECTED
    assert resolve_dependency_groups(APPROVAL_GROUPS, "root") == EXPECTED
    assert all(entry.template.extras == set() for entry in catalog.plan("root").entries)
    before = window_a.preview()
    try:
        window_a.set_trial_value(0, "!!! not a requirement")
    except InvalidRequirement:
        pass
    else:
        raise AssertionError("invalid trial value was accepted")
    assert window_a.preview() == before
    window_a.reset_trial()
    assert window_a.preview() == EXPECTED
    return "edits isolated per occurrence and per sheet; base case unchanged"


@check("AC4", "opened sheets and snapshots do not observe later edits")
def ac4() -> str:
    sheet = DependencyGroupCatalog(APPROVAL_GROUPS).open_sheet("root")
    sheet.set_trial_value(0, "click[draft]")
    snapshot = sheet.snapshot()
    sheet.set_trial_value(0, "click[later]")
    sheet.set_trial_value(1, "click[other]")
    assert snapshot.preview()[0] == "click[draft]"
    assert snapshot.original_values == EXPECTED

    normal_groups = {"normal": ["normal-item"]}
    earlier = DependencyGroupCatalog(normal_groups).open_sheet("normal")
    earlier.set_trial_value(0, "normal[draft]")
    reopened = DependencyGroupCatalog(normal_groups).open_sheet("normal")
    assert reopened.preview() == ("normal-item",)
    assert earlier.preview() == ("normal[draft]",)
    return "snapshot frozen; an earlier sheet keeps its own draft"


@check("AC5", "a cycle later in the path raises the original error and leaks no state")
def ac5() -> str:
    groups = {
        "normal": ["normal-item"],
        "risky": ["first-half-result", {"include-group": "cycle-a"}],
        "cycle-a": [{"include-group": "cycle-b"}],
        "cycle-b": [{"include-group": "cycle-a"}],
    }
    catalog = DependencyGroupCatalog(groups)
    earlier = catalog.open_sheet("normal")
    try:
        catalog.open_sheet("risky")
    except ExceptionGroup as exc:
        cycles = [e for e in exc.exceptions if isinstance(e, CyclicDependencyGroup)]
        assert cycles, exc
        assert "while resolving risky: cycle-a -> cycle-b, cycle-b -> cycle-a" in str(
            cycles[0]
        )
        try:
            DependencyGroupResolver(groups).resolve("risky")
        except ExceptionGroup as stock:
            assert str(exc) == str(stock)
        else:
            raise AssertionError("stock resolver did not raise on the cycle")
    else:
        raise AssertionError("cyclic root did not raise")
    assert "risky" not in catalog._plans
    assert "risky" not in catalog.resolver._resolve_cache
    assert earlier.values() == ("normal-item",)
    assert catalog.open_sheet("normal").preview() == ("normal-item",)
    return "same ExceptionGroup/message as stock resolver; no partial cache"


@check("AC6", "fifteen parallel windows share the plan but keep isolated trials")
def ac6() -> str:
    groups = {"root": [{"include-group": "shared"}], "shared": ["alpha", "beta", "gamma"]}
    catalog = DependencyGroupCatalog(groups)

    def window(index: int) -> tuple[str, tuple[str, ...]]:
        sheet = catalog.open_sheet("root", name=f"w{index}")
        sheet.set_trial_value(0, f"alpha[win{index}]")
        return sheet.name, sheet.preview()

    with ThreadPoolExecutor(max_workers=15) as pool:
        results = list(pool.map(window, range(15)))
    for index, (name, preview) in enumerate(results):
        assert name == f"w{index}"
        assert preview == (f"alpha[win{index}]", "beta", "gamma")
    assert len(catalog._plans) == 1
    return "15 threads, 15 independent drafts, one shared expansion plan"


@check("AC7", "a new release on one branch keeps the old version queryable")
def ac7() -> str:
    v1 = {
        "stable-root": [{"include-group": "stable-core"}],
        "stable-core": [f"stable-pkg-{i}" for i in range(200)],
        "branch-root": [{"include-group": "branch-core"}],
        "branch-core": ["branch-old"],
    }
    v2 = {**v1, "branch-core": ["branch-new", "branch-added"]}
    versions = DependencyGroupVersions()
    old = versions.publish("v1", v1)
    new = versions.publish("v2", v2)
    assert old.open_sheet("branch-root").values() == ("branch-old",)
    assert new.open_sheet("branch-root").values() == ("branch-new", "branch-added")
    assert old.open_sheet("stable-root").values() == new.open_sheet(
        "stable-root"
    ).values()
    assert (
        old.resolver._parsed_groups["stable-core"]
        is new.resolver._parsed_groups["stable-core"]
    )
    assert versions.get("v1") is old
    return "v1 and v2 coexist; unchanged stable graph shares parsed templates"


def build_large_case(group_count: int) -> dict:
    leaf_count = group_count - 17
    groups: dict[str, list] = {
        f"leaf-{i}": [f"pkg-{i}"] for i in range(leaf_count)
    }
    hubs = 16
    per = leaf_count // hubs
    for hub in range(hubs):
        start = hub * per
        end = leaf_count if hub == hubs - 1 else (hub + 1) * per
        groups[f"hub-{hub}"] = [
            {"include-group": f"leaf-{i}"} for i in range(start, end)
        ]
    groups["root"] = [{"include-group": f"hub-{h}"} for h in range(hubs)]
    groups["root-alt"] = [{"include-group": f"hub-{h}"} for h in range(8)]
    return groups


@check("AC8", "shared memory for 15 windows is at most half of 15 full loads")
def ac8() -> str:
    group_count = 4_000 if QUICK else 50_000
    groups = build_large_case(group_count)
    roots = ("root", "root-alt")
    windows = 15

    gc.collect()
    tracemalloc.start()
    try:
        independent = []
        for _ in range(windows):
            resolver = DependencyGroupResolver(groups)
            for root in roots:
                resolver.resolve(root)
            independent.append(resolver)
        independent_bytes, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    del independent
    gc.collect()

    gc.collect()
    tracemalloc.start()
    try:
        catalog = DependencyGroupCatalog(groups)

        def open_window(index: int) -> object:
            sheet = catalog.open_sheet(roots[index % len(roots)])
            sheet.set_trial_value(0, f"pkg-0[win{index}]")
            return sheet

        with ThreadPoolExecutor(max_workers=windows) as pool:
            sheets = list(pool.map(open_window, range(windows)))
        shared_bytes, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    ratio = shared_bytes / independent_bytes
    assert len(sheets) == windows
    assert ratio <= 0.5, f"memory ratio {ratio:.3f} exceeds 0.5"
    return (
        f"{group_count} groups: shared {shared_bytes / 1e6:.1f} MB vs "
        f"15 independent loads {independent_bytes / 1e6:.1f} MB "
        f"(ratio {ratio:.3f}, bound 0.5)"
    )


def _time_open(catalog: DependencyGroupCatalog, root: str) -> float:
    start = time.perf_counter()
    catalog.open_sheet(root)
    return time.perf_counter() - start


@check("AC9", "unaffected-root latency after a branch-only release is <= 2x")
def ac9() -> str:
    stable_size = 2_000 if QUICK else 20_000
    v1 = {
        "stable-root": [{"include-group": "stable-core"}],
        "stable-core": [f"stable-pkg-{i}" for i in range(stable_size)],
        "branch-root": [{"include-group": "branch-core"}],
        "branch-core": ["branch-old-pkg"],
    }
    v2 = {**v1, "branch-core": ["branch-new-pkg"]}
    versions = DependencyGroupVersions()
    before = versions.publish("v1", v1)

    cold_before = _time_open(before, "stable-root")
    warm_before = min(_time_open(before, "stable-root") for _ in range(5))

    after = versions.publish("v2", v2)
    cold_after = _time_open(after, "stable-root")
    warm_after = min(_time_open(after, "stable-root") for _ in range(5))

    assert after.open_sheet("stable-root").values() == before.open_sheet(
        "stable-root"
    ).values()
    assert cold_after <= 2.0 * cold_before + 0.02, (
        f"cold ratio {cold_after / cold_before:.2f}"
    )
    assert warm_after <= 2.0 * warm_before + 0.005, (
        f"warm ratio {warm_after / warm_before:.2f}"
    )
    return (
        f"cold {cold_before * 1000:.1f}ms -> {cold_after * 1000:.1f}ms "
        f"(ratio {cold_after / cold_before:.2f}); warm best "
        f"{warm_before * 1000:.2f}ms -> {warm_after * 1000:.2f}ms "
        f"(ratio {warm_after / warm_before:.2f})"
    )


@check("AC10", "convenience entry and legacy APIs remain usable")
def ac10() -> str:
    groups = {
        "G": ["pytest", {"include-group": "R"}],
        "R": ["click"],
    }
    sheet = open_review_sheet(groups, "g")
    assert sheet.root == "g"
    assert sheet.values() == ("pytest", "click")
    assert resolve_dependency_groups(groups, "G", "R") == ("pytest", "click", "click")
    return f"open_review_sheet -> {sheet.values()}"


def main() -> int:
    print(f"approval service acceptance check (quick={QUICK})")
    print("=" * 78)
    failures = 0
    for check_id, description, fn in CHECKS:
        try:
            detail = fn()
        except Exception as exc:  # noqa: BLE001 - report and continue
            failures += 1
            print(f"FAIL {check_id}  {description}")
            print(f"     {type(exc).__name__}: {exc}")
            import traceback

            traceback.print_exc()
        else:
            print(f"PASS {check_id}  {description}" + (f"  -- {detail}" if detail else ""))
    print("=" * 78)
    if failures:
        print(f"{failures} CHECK(S) FAILED")
        return 1
    print(f"ALL {len(CHECKS)} ACCEPTANCE CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
