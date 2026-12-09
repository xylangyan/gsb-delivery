# This file is dual licensed under the terms of the Apache License, Version
# 2.0, and the BSD License. See the LICENSE file in the root of this repository
# for complete details.
"""
Acceptance coverage for the package-group approval workflow built on top of
``packaging.dependency_groups``:

* every opened review sheet (window) and every actually occurring dependency
  has an independent trial value;
* includes reached from different scopes and spellings that normalize to the
  same group, plus adjacent identical direct dependencies, stay distinct
  occurrences while still pointing at their original reference locations;
* a cycle encountered after earlier results still raises the original error
  and never poisons opened sheets or caches;
* preview, normal ordered output, original errors and the legacy functional
  interface keep their exact behavior;
* many parallel windows share one loaded case (memory bound) and versioned
  releases keep old versions queryable with stable unaffected-query cost.
"""

from __future__ import annotations

import gc
import re
import tracemalloc
from concurrent.futures import ThreadPoolExecutor

import pytest

from packaging.dependency_groups import (
    ApprovalSheet,
    CyclicDependencyGroup,
    DependencyGroupCatalog,
    DependencyGroupResolver,
    DependencyGroupVersions,
    DependencyOccurrence,
    InvalidDependencyGroupObject,
    ReviewSheet,
    open_review_sheet,
    resolve_dependency_groups,
)
from packaging.errors import ExceptionGroup
from packaging.requirements import InvalidRequirement, Requirement

GroupsTable = dict[str, list[str | dict[str, str]]]


def _group_contains(
    excgroup: ExceptionGroup,
    exc_type: type[BaseException],
    *,
    match: str | re.Pattern[str] | None = None,
) -> bool:
    for exc in excgroup.exceptions:
        if not isinstance(exc, exc_type):
            continue
        if match is not None and not re.search(match, str(exc)):
            continue
        return True
    return False


# The shared scenario graph from the task narrative: two includes reach the
# same declared group through different scopes and different case spellings,
# and identical direct dependencies sit next to those includes.
APPROVAL_GROUPS: GroupsTable = {
    "root": [
        "click",  # root[0]: identical direct dependency
        {"include-group": "Runtime"},  # root[1]: case spelling of "Runtime"
        {"include-group": "other"},  # root[2]: different scope
    ],
    "Runtime": [  # declared key preserves the capitalized spelling
        "click",  # Runtime[0]: same requirement as root[0]
        {"include-group": "Common"},  # Runtime[1]
    ],
    "common": ["shared==1.0"],
    "other": [
        {"include-group": "RUNTIME"},  # other[0]: another case spelling, same group
        "click",  # other[1]: identical direct dependency adjacent to the include
    ],
}

EXPECTED_VALUES = (
    "click",  # root[0] direct
    "click",  # root[1] -> Runtime[0]
    "shared==1.0",  # root[1] -> Runtime[1] -> Common[0]
    "click",  # root[2] -> other[0] -> RUNTIME -> Runtime[0]
    "shared==1.0",  # root[2] -> other[0] -> RUNTIME -> Runtime[1] -> Common
    "click",  # root[2] -> other[1] direct
)


def test_sheet_normal_result_matches_original_ordered_output() -> None:
    catalog = DependencyGroupCatalog(APPROVAL_GROUPS)
    sheet = catalog.open_sheet("root")

    assert isinstance(sheet, ReviewSheet)
    assert isinstance(sheet, ApprovalSheet)
    assert len(sheet) == len(EXPECTED_VALUES)
    assert sheet.values() == EXPECTED_VALUES
    # The legacy functional interface returns exactly the same ordered strings.
    assert resolve_dependency_groups(APPROVAL_GROUPS, "root") == EXPECTED_VALUES
    # The sheet's requirement objects match the stock resolver element-wise.
    resolver = DependencyGroupResolver(APPROVAL_GROUPS)
    assert [str(r) for r in sheet.resolve()] == [
        str(r) for r in resolver.resolve("root")
    ]
    assert sheet.root == "root"


def test_every_occurrence_is_a_distinct_editable_item() -> None:
    sheet = DependencyGroupCatalog(APPROVAL_GROUPS).open_sheet("root")

    occurrences = sheet.occurrences
    assert all(isinstance(item, DependencyOccurrence) for item in occurrences)
    # Six actual occurrences, even though only three distinct requirement
    # strings exist.
    assert len(occurrences) == 6
    # Distinct object identity for every occurrence.
    assert len({id(item) for item in occurrences}) == 6
    # Sheet-local ids are the positions and addressable individually.
    assert [item.id for item in occurrences] == ["0", "1", "2", "3", "4", "5"]
    assert sheet.get_occurrence("3") is occurrences[3]
    assert sheet[3] is occurrences[3]
    with pytest.raises(KeyError):
        sheet.get_occurrence("nope")
    with pytest.raises(TypeError):
        sheet.get_occurrence(1.5)  # type: ignore[arg-type]


def test_case_variant_includes_from_different_scopes_keep_origin() -> None:
    catalog = DependencyGroupCatalog(APPROVAL_GROUPS)
    sheet = catalog.open_sheet("root")

    references = [occurrence.reference for occurrence in sheet.occurrences]

    # Exact provenance route for every occurrence, in expansion order:
    # (include spellings on the path, terminal group, terminal index, raw).
    expected_routes = [
        ((), "root", 0, "click"),
        (("Runtime",), "Runtime", 0, "click"),
        (("Runtime", "Common"), "common", 0, "shared==1.0"),
        (("other", "RUNTIME"), "Runtime", 0, "click"),
        (("other", "RUNTIME", "Common"), "common", 0, "shared==1.0"),
        (("other",), "other", 1, "click"),
    ]
    assert len(references) == len(expected_routes)
    for ref, (spellings, terminal_declared, terminal_index, raw) in zip(
        references, expected_routes, strict=True
    ):
        assert tuple(hop.include_group for hop in ref.hops) == spellings
        assert ref.declared_group == terminal_declared
        assert ref.index == terminal_index
        assert ref.raw == raw
        assert ref.source == raw

    # The two case-variant includes converge on the same normalized group.
    variant_sites = [
        hop
        for ref in references
        for hop in ref.hops
        if hop.include_group in {"Runtime", "RUNTIME"}
    ]
    assert {hop.include_group for hop in variant_sites} == {"Runtime", "RUNTIME"}
    assert {hop.target for hop in variant_sites} == {"runtime"}
    assert {hop.target_declared for hop in variant_sites} == {"Runtime"}
    # The variants are sited in different scopes (root vs other).
    variant_scopes = {hop.declared_group for hop in variant_sites}
    assert variant_scopes == {"root", "other"}

    # Every reference points back at the exact raw item in the original table.
    for ref in references:
        raw_group = catalog.groups[ref.group]
        assert raw_group[ref.index] == ref.raw
        assert ref.path[-1] == ref.group
        assert ref.spelling_path[-1] == ref.declared_group

    # The human-readable locations preserve the original spellings/indices.
    assert references[0].location == "root[0] 'click'"
    assert references[1].location == ("root[1] include 'Runtime' -> Runtime[0] 'click'")
    assert references[3].location == (
        "root[2] include 'other' -> other[0] include 'RUNTIME' -> Runtime[0] 'click'"
    )
    assert references[4].location == (
        "root[2] include 'other' -> other[0] include 'RUNTIME' "
        "-> Runtime[1] include 'Common' -> common[0] 'shared==1.0'"
    )


def test_identical_direct_dependency_adjacent_to_include_is_separate() -> None:
    groups: GroupsTable = {
        "root": ["click", {"include-group": "runtime"}],
        "runtime": ["click"],
    }
    sheet = DependencyGroupCatalog(groups).open_sheet("root")
    assert sheet.values() == ("click", "click")

    first, second = sheet.occurrences
    assert first is not second
    assert first.reference != second.reference
    assert first.reference.hops == ()
    assert first.reference.index == 0
    assert second.reference.group == "runtime"
    assert second.reference.hops[0].include_group == "runtime"
    # Same rendered requirement, independent occurrences.
    assert first.value == second.value == "click"


def test_trial_values_are_independent_per_occurrence() -> None:
    groups: GroupsTable = {
        "root": ["same", {"include-group": "dup"}, "same"],
        "dup": ["same"],
    }
    sheet = DependencyGroupCatalog(groups).open_sheet("root")
    assert sheet.values() == ("same", "same", "same")

    sheet.set_trial_value(0, "same[one]")
    sheet.set_trial_value(sheet.occurrences[1], Requirement("same[two]"))
    sheet.set_trial_value("2", None)  # explicit reset of the third (untouched)

    assert sheet.trial_values() == ("same[one]", "same[two]", None)
    assert sheet.preview() == ("same[one]", "same[two]", "same")
    assert sheet.occurrences[0].is_trial
    assert sheet.occurrences[2].trial_value is None

    sheet.reset_trial(0)
    assert sheet.preview() == ("same", "same[two]", "same")
    sheet.reset_trial()
    assert sheet.preview() == sheet.values()
    assert all(not occ.is_trial for occ in sheet.occurrences)


def test_invalid_trial_value_is_atomic() -> None:
    sheet = DependencyGroupCatalog(APPROVAL_GROUPS).open_sheet("root")
    before = sheet.preview()
    with pytest.raises(InvalidRequirement):
        sheet.set_trial_value(1, "this is not a requirement!!!")
    assert sheet.trial_values()[1] is None
    assert sheet.preview() == before
    with pytest.raises(TypeError):
        sheet.set_trial_value(0, 123)  # type: ignore[arg-type]


def test_trial_edit_does_not_leak_to_other_sheets_or_base_case() -> None:
    catalog = DependencyGroupCatalog(APPROVAL_GROUPS)
    window_a = catalog.open_sheet("root", name="window-A")
    window_b = catalog.open_sheet("root", name="window-B")

    window_a.set_trial_value(1, "click[security]")
    window_a.set_trial_value(3, "click[dev]")

    # The editing window shows only its own drafts...
    assert window_a.preview()[1] == "click[security]"
    assert window_a.preview()[3] == "click[dev]"
    # ...the other window still shows the normal ordered output...
    assert window_b.preview() == EXPECTED_VALUES
    assert window_b.trial_values() == (None,) * 6
    # ...and the raw case / functional expansion is untouched.
    assert resolve_dependency_groups(APPROVAL_GROUPS, "root") == EXPECTED_VALUES
    assert catalog.resolve_strings("root") == EXPECTED_VALUES
    # Shared template requirement objects never carry trial mutations.
    for entry in catalog.plan("root").entries:
        assert entry.template.extras == set()

    # Requirement objects handed out per occurrence are private copies.
    req = window_b.occurrences[0].requirement
    req.extras.add("mutated-locally")
    assert window_b.occurrences[0].template.extras == set()
    assert window_a.occurrences[0].template.extras == set()


def test_snapshot_captures_stable_point_in_time() -> None:
    sheet = DependencyGroupCatalog(APPROVAL_GROUPS).open_sheet("root")
    sheet.set_trial_value(0, "click[snapshot]")
    snapshot = sheet.snapshot()

    assert snapshot.root == "root"
    assert snapshot.original_values == EXPECTED_VALUES
    assert snapshot.preview_values[0] == "click[snapshot]"
    assert snapshot.preview()[0] == "click[snapshot]"
    assert len(snapshot.references) == 6

    # Later edits on the same sheet do not reach the snapshot.
    sheet.set_trial_value(0, "click[later]")
    sheet.reset_trial()
    assert snapshot.preview()[0] == "click[snapshot]"
    assert snapshot.values() == EXPECTED_VALUES


def test_cycle_after_earlier_results_keeps_original_error_and_open_sheets() -> None:
    groups: GroupsTable = {
        "normal": ["normal-item"],
        "risky": [
            "first-half-result",  # valid result before the cyclic half
            {"include-group": "cycle-a"},
        ],
        "cycle-a": [{"include-group": "cycle-b"}],
        "cycle-b": [{"include-group": "cycle-a"}],
    }
    catalog = DependencyGroupCatalog(groups)

    # A normal sheet opened before the failed lookup stays usable.
    earlier = catalog.open_sheet("normal")
    assert earlier.values() == ("normal-item",)

    # Opening the cyclic root raises the exact original aggregated error.
    with pytest.raises(ExceptionGroup) as excinfo:
        catalog.open_sheet("risky")
    assert _group_contains(
        excinfo.value,
        CyclicDependencyGroup,
        match=(
            "Cyclic dependency group include while resolving risky: "
            "cycle-a -> cycle-b, cycle-b -> cycle-a"
        ),
    )

    # The error is identical in type sequence and message to the stock
    # resolver's failure (the "original error" contract).
    with pytest.raises(ExceptionGroup) as stock_exc:
        DependencyGroupResolver(groups).resolve("risky")
    assert [type(e) for e in excinfo.value.exceptions] == [
        type(e) for e in stock_exc.value.exceptions
    ]
    assert str(excinfo.value) == str(stock_exc.value)

    # No partial plan or resolution cache was published for the failed root.
    assert "risky" not in catalog._plans
    assert "risky" not in catalog.resolver._resolve_cache

    # The earlier sheet is unaffected by the failed lookup and by edits in a
    # later-opened sheet; a fresh window reads the pristine normal list.
    earlier.set_trial_value(0, "normal-item[draft]")
    assert earlier.preview() == ("normal-item[draft]",)
    fresh = catalog.open_sheet("normal")
    assert fresh.preview() == ("normal-item",)
    assert earlier.preview() == ("normal-item[draft]",)

    # The cyclic root keeps raising the same shape on repeated attempts.
    for _ in range(2):
        with pytest.raises(ExceptionGroup) as retry:
            catalog.open_sheet("risky")
        assert _group_contains(retry.value, CyclicDependencyGroup)


def test_cycle_error_uses_requested_root_path_like_stock_resolver() -> None:
    groups: GroupsTable = {
        "a": [{"include-group": "b"}],
        "b": [{"include-group": "a"}],
    }
    catalog = DependencyGroupCatalog(groups)
    with pytest.raises(ExceptionGroup) as excinfo:
        catalog.open_sheet("a")
    assert _group_contains(
        excinfo.value,
        CyclicDependencyGroup,
        match="while resolving a: a -> b, b -> a",
    )
    # A later lookup rooted at b reports the path as seen from b, exactly like
    # the stock resolver's per-call cycle diagnostics.
    with pytest.raises(ExceptionGroup) as excinfo_b:
        catalog.open_sheet("b")
    assert _group_contains(
        excinfo_b.value,
        CyclicDependencyGroup,
        match="while resolving b: b -> a, a -> b",
    )


def test_invalid_table_and_bad_requirement_still_raise_original_groups() -> None:
    duplicate: GroupsTable = {"test": ["pytest"], "TEST": ["nose2"]}
    with pytest.raises(ExceptionGroup, match=r"\[dependency-groups\] data was invalid"):
        DependencyGroupCatalog(duplicate)

    malformed: GroupsTable = {
        "all": [{}, "this is not a valid requirement!!!"],
    }
    catalog = DependencyGroupCatalog(malformed)
    with pytest.raises(
        ExceptionGroup, match=r"data for 'all' was malformed"
    ) as excinfo:
        catalog.open_sheet("all")
    assert _group_contains(excinfo.value, InvalidRequirement)
    assert _group_contains(excinfo.value, InvalidDependencyGroupObject)


def test_open_review_sheet_convenience_entry() -> None:
    sheet = open_review_sheet(APPROVAL_GROUPS, "Root", name="quick")
    assert isinstance(sheet, ReviewSheet)
    assert sheet.root == "root"  # requested spelling normalized for lookup
    assert sheet.name == "quick"
    assert sheet.values() == EXPECTED_VALUES

    capitalized = open_review_sheet({"TestGroup": ["pytest"]}, "TESTGROUP")
    assert capitalized.root == "testgroup"
    assert capitalized.values() == ("pytest",)


def test_fifteen_parallel_windows_share_plan_but_isolate_trials() -> None:
    groups: GroupsTable = {
        "root": [{"include-group": "shared"}],
        "shared": ["alpha", "beta", "gamma"],
    }
    catalog = DependencyGroupCatalog(groups)

    def open_window(window: int) -> ReviewSheet:
        sheet = catalog.open_sheet("root", name=f"window-{window}")
        sheet.set_trial_value(0, f"alpha[win{window}]")
        return sheet

    with ThreadPoolExecutor(max_workers=15) as pool:
        sheets = list(pool.map(open_window, range(15)))

    assert len(sheets) == 15
    for window, sheet in enumerate(sheets):
        assert sheet.preview() == (f"alpha[win{window}]", "beta", "gamma")
        assert sheet.name == f"window-{window}"

    # The expansion skeleton and its reference objects are shared across
    # windows (one plan for the root), while occurrences are per sheet.
    first_ref = sheets[0].occurrences[0].reference
    for sheet in sheets[1:]:
        assert sheet.occurrences[0].reference is first_ref
        assert sheet.occurrences[0] is not sheets[0].occurrences[0]
    assert len(catalog._plans) == 1


def test_versioned_releases_keep_old_version_and_share_unchanged_graph() -> None:
    v1: GroupsTable = {
        "stable-root": [{"include-group": "stable-core"}],
        "stable-core": [f"stable-pkg-{i}" for i in range(200)],
        "branch-root": [{"include-group": "branch-core"}],
        "branch-core": ["branch-old"],
    }
    v2: GroupsTable = {
        **v1,
        "branch-core": ["branch-new", "branch-added"],
    }

    versions = DependencyGroupVersions()
    catalog_v1 = versions.publish("v1", v1)
    catalog_v2 = versions.publish("v2", v2)

    assert versions.versions == ("v1", "v2")
    assert versions.current == "v2"
    assert versions["v1"] is catalog_v1
    assert "v2" in versions
    with pytest.raises(KeyError):
        versions.get("missing")
    with pytest.raises(ValueError, match="already published"):
        versions.publish("v1", v1)

    # Old release stays fully queryable with its old branch contents.
    assert catalog_v1.open_sheet("branch-root").values() == ("branch-old",)
    # New release reflects only the changed branch.
    assert catalog_v2.open_sheet("branch-root").values() == (
        "branch-new",
        "branch-added",
    )
    # Unaffected root gives identical ordered output in both releases.
    assert (
        catalog_v1.open_sheet("stable-root").values()
        == catalog_v2.open_sheet("stable-root").values()
    )

    # Unchanged group contents reuse the same parsed tuple/templates through
    # the content-addressed pool; the changed branch is re-parsed.
    assert (
        catalog_v1.resolver._parsed_groups["stable-core"]
        is catalog_v2.resolver._parsed_groups["stable-core"]
    )
    assert (
        catalog_v1.resolver._parsed_groups["branch-core"]
        is not catalog_v2.resolver._parsed_groups["branch-core"]
    )


def _build_shared_case(group_count: int) -> GroupsTable:
    leaf_count = group_count - 17
    groups: GroupsTable = {f"leaf-{i}": [f"pkg-{i}"] for i in range(leaf_count)}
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


def test_shared_windows_memory_is_under_half_of_independent_loads() -> None:
    group_count = 4_000
    groups = _build_shared_case(group_count)
    roots = ("root", "root-alt")
    window_count = 15

    gc.collect()
    tracemalloc.start()
    try:
        independent_resolvers = []
        for _ in range(window_count):
            resolver = DependencyGroupResolver(groups)
            for root in roots:
                resolver.resolve(root)
            independent_resolvers.append(resolver)
        independent_current, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    del independent_resolvers
    gc.collect()

    gc.collect()
    tracemalloc.start()
    try:
        catalog = DependencyGroupCatalog(groups)

        def open_window(window: int) -> ReviewSheet:
            sheet = catalog.open_sheet(roots[window % len(roots)])
            sheet.set_trial_value(0, f"pkg-0[win{window}]")
            return sheet

        with ThreadPoolExecutor(max_workers=window_count) as pool:
            sheets = list(pool.map(open_window, range(window_count)))
        shared_current, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert len(sheets) == window_count
    # The shared catalog plus 15 per-window sheet states must cost less than
    # half the memory of 15 independently loaded full cases.
    assert shared_current < 0.5 * independent_current, (
        f"shared={shared_current} bytes, independent={independent_current} bytes, "
        f"ratio={shared_current / independent_current:.3f}"
    )


def test_reference_equality_and_repr_are_stable() -> None:
    sheet = DependencyGroupCatalog(APPROVAL_GROUPS).open_sheet("root")
    ref = sheet.occurrences[1].reference
    assert repr(ref) == f"DependencyReference({ref.location!r})"
    assert ref == ref
    assert hash(ref) == hash(ref)
    assert ref != object()
    hop = ref.hops[0]
    assert hop == hop
    assert hash(hop) == hash(hop)
    assert "Runtime" in repr(hop)


def test_sheet_iteration_and_length_contract() -> None:
    sheet = open_review_sheet({"g": ["a", {"include-group": "h"}], "h": ["b"]}, "g")
    assert [occ.id for occ in sheet] == ["0", "1"]
    assert len(list(sheet)) == 2
    assert sheet.find("B") == (sheet.occurrences[1],)
    assert sheet.find("missing") == ()
    assert repr(sheet).startswith("ReviewSheet(root='g'")
    assert "ReviewSnapshot(" in repr(sheet.snapshot())
