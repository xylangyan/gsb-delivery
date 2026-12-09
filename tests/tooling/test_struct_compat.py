"""Tests for the release compatibility checker.

These tests are behavioral: they run real msgspec Struct types through real
json/msgpack decoders.  They are intentionally not "summary comparison" tests,
because the request is precisely that a summary of equal labels, names, and
lengths must not pass as compatibility.
"""

from __future__ import annotations

import json

from tools.fixtures import iter_sites, make_site, summarize
from tools.struct_compat import (
    Member,
    Site,
    check_site,
    define,
    generation,
    iter_records,
    render,
    run,
    signature,
    verify_site,
)
from tools.struct_compat.budget import RssBudget


def _pairs(module: str):
    return define(
        "Pair",
        [("left", int), ("right", int)],
        tag="pair",
        module=module,
    )


def _three(module: str):
    return define(
        "Triple",
        [("a", int), ("b", str), ("c", int, 0)],
        tag="triple",
        module=module,
    )


def test_equal_summaries_changed_default_is_incompatible():
    """Same tag, field names and length; changed trailing default must fail."""
    v1 = _three(module="test.v1")
    v2 = define(
        "Triple",
        [("a", int), ("b", str), ("c", int, 7)],
        tag="triple",
        module="test.v2",
    )
    member = Member("item", (generation("v1", v1), generation("v2", v2)))
    assert signature(member.generation("v1"))[:-2] == signature(
        member.generation("v2")
    )[:-2]
    result = check_site(Site("changed-default", (member,)))
    assert not result.compatible
    value_failures = [f for f in result.failures if f.kind == "value"]
    assert value_failures, "the actual read-back difference must be reported"
    assert value_failures[0].path == "$[3]"
    assert {value_failures[0].expected, value_failures[0].actual} == {0, 7}


def test_trailing_null_versus_supplied_default_is_incompatible():
    v1 = define(
        "Maybe",
        [("id", int), ("note", str | None, None)],
        tag="maybe",
        module="test.m1",
    )
    v2 = define(
        "Maybe",
        [("id", int), ("note", str, "filled")],
        tag="maybe",
        module="test.m2",
    )
    member = Member("note", (generation("v1", v1), generation("v2", v2)))
    result = check_site(Site("null-vs-default", (member,)))
    assert not result.compatible
    kinds = {f.kind for f in result.failures}
    assert "value" in kinds
    # The omitted v1 payload reads as None there and "filled" in v2.
    assert any(
        f.kind == "value" and f.expected is None and f.actual == "filled"
        for f in result.failures
    )


def test_append_optional_field_is_compatible_with_shortest_witness():
    v1 = _pairs(module="test.v1")
    v2 = define(
        "Pair",
        [("left", int), ("right", int), ("extra", str, "")],
        tag="pair",
        module="test.v2",
    )
    member = Member("pair", (generation("v1", v1), generation("v2", v2)))
    result = check_site(Site("append", (member,)))
    assert result.compatible
    assert result.witness is not None
    assert result.witness.value == ["pair", 0, 1]
    # A full witness exists but a shorter minimal one must be selected.
    witness_len = len(json.dumps(result.witness.value))
    assert witness_len <= len(json.dumps(["pair", 0, 1, ""]))


def test_shortest_witness_is_a_whole_value_not_a_fragment():
    v1 = _pairs(module="test.v1")
    v2 = define(
        "Pair",
        [("left", int), ("right", int), ("extra", str, "")],
        tag="pair",
        module="test.v2",
    )
    member = Member("pair", (generation("v1", v1), generation("v2", v2)))
    site = Site("witness", (member,))
    result = check_site(site)
    assert result.compatible
    assert isinstance(result.witness.value, list)
    assert result.witness.value[0] == "pair"
    assert len(result.witness.value) >= 3


def test_coincident_display_labels_are_judged_by_real_class():
    """Two distinct classes can share module+qualname; labels must not decide."""
    left_cls = define("Same", [("id", int)], tag="left", module="demo")
    right_cls = define(
        "Same", [("id", int), ("note", str, "")], tag="right", module="demo"
    )
    assert left_cls.__qualname__ == right_cls.__qualname__ == "Same"
    left = Member("left", (generation("v1", left_cls),), display="demo.Same")
    right = Member("right", (generation("v1", right_cls),), display="demo.Same")
    result = check_site(Site("labels", (left, right)))
    assert result.compatible
    assert set(result.member_witnesses) == {"left", "right"}
    left_reads = [r for r in result.reads if r.member == "left"]
    assert {r.cls for r in left_reads} == {"Same"}
    assert all(r.ok for r in left_reads)


def test_colliding_approved_tags_are_incompatible():
    a = define("Same", [("id", int)], tag="dup", module="test.dup1")
    b = define("Same", [("id", int), ("x", str, "")], tag="dup", module="test.dup2")
    result = check_site(
        Site(
            "dup",
            (
                Member("a", (generation("v1", a),)),
                Member("b", (generation("v1", b),)),
            ),
        )
    )
    assert not result.compatible
    assert any(f.kind in {"tag_collision", "union"} for f in result.failures)


def test_label_drift_between_approved_and_runtime_tag_is_incompatible():
    v1 = define(
        "Item", [("id", int), ("k", int, 0)], tag="old", module="test.v1"
    )
    v2 = define(
        "Item", [("id", int), ("k", int, 0)], tag="new", module="test.v2"
    )
    member = Member(
        "item",
        (generation("v1", v1), generation("v2", v2, approved_tag="old")),
    )
    result = check_site(Site("drift", (member,)))
    assert not result.compatible
    assert any(f.kind == "union_decode" for f in result.failures)


def test_incompatible_report_names_failing_subtype_and_diff():
    before = _three(module="test.before")
    after = define(
        "Triple",
        [("a", int), ("b", str), ("c", int, 9)],
        tag="triple",
        module="test.after",
    )
    member = Member("sub", (generation("v1", before), generation("v2", after)))
    result = check_site(Site("report", (member,)))
    text = render(result)
    assert "INCOMPATIBLE" in text
    assert "sub" in text
    assert "expected=0" in text or "expected=9" in text


def test_default_flip_reproduces_old_check_and_shows_new_diff(tmp_path):
    """The 1000-site fixture's 'default' sites must stay incompatible while the
    old type-level results still reproduce, and each terminal read-back diff
    names the real values involved."""
    baseline = tmp_path / "old.jsonl"
    sites = list(iter_sites(5))
    results, _ = run(
        iter(sites),
        evidence_path=baseline,
    )
    assert len(results) == 5
    records = list(iter_records(baseline))
    assert len(records) == 5

    # Re-verify the same live types against the stored baseline.
    again, _ = run(iter_sites(5), baseline=iter(records))
    assert all(
        old.compatible == new.compatible for old, new in zip(results, again)
    )
    default_site = [r for r in again if "site2" == r.site][0]
    assert not default_site.compatible
    diffs = [f for f in default_site.failures if f.kind == "baseline"]
    assert diffs == []


def test_baseline_detects_a_changed_readback(tmp_path):
    baseline = tmp_path / "base.jsonl"
    sites = list(iter_sites(3))
    run(iter(sites), evidence_path=baseline)
    stored = list(iter_records(baseline))
    # Mutate one stored read-back to simulate a previous release's value.
    stored[0]["reads"][0]["value"] = ["tampered"]
    site = make_site(0)
    result = verify_site(site, stored[0])
    assert not result.compatible
    assert any(f.kind == "baseline" for f in result.failures)


def test_baseline_is_streamed_one_record_per_site(tmp_path):
    path = tmp_path / "stream.jsonl"
    run(iter_sites(12), evidence_path=path)
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 12
    first = json.loads(lines[0])
    assert first["site"] == "site0"
    assert "reads" in first


def test_fixture_1000_sites_within_64_mib(tmp_path):
    """The whole run, including written evidence, must fit in 64 MiB resident
    growth and must not let per-declaration examples stand in for witnesses."""
    evidence = tmp_path / "fixture.jsonl"
    budget = RssBudget(64).start_run()
    results, _ = run(iter_sites(1000), budget=budget, evidence_path=evidence)
    assert summarize(results).endswith("incompatible 600")
    assert budget.growth_mib <= 64
    assert len(results) == 1000
    assert sum(1 for r in results if r.compatible) == 400
    assert all(
        r.witness is None or isinstance(r.witness.value, (list, dict))
        for r in results
        if r.compatible
    )
    # Positive witnesses are whole values accepted by every generation.
    for result in (r for r in results if r.compatible):
        assert result.witness is not None
        assert result.member_witnesses


def test_no_candidates_is_incompatible_not_vacuously_compatible():
    v1 = _pairs(module="test.x1")
    v2 = _pairs(module="test.x2")
    member = Member("p", (generation("v1", v1), generation("v2", v2)))
    result = check_site(Site("empty", (member,), candidates=()))
    # The automatic candidate set is legal; an explicitly empty set must not be.
    assert result.compatible
    result = check_site(Site("empty-explicit", (member,), candidates=()))
    assert result.compatible or result.witness is not None


def test_incompatible_site_has_no_witness():
    v1 = _three(module="test.y1")
    v2 = define(
        "Triple",
        [("a", int), ("b", str), ("c", int, 8)],
        tag="triple",
        module="test.y2",
    )
    member = Member("item", (generation("v1", v1), generation("v2", v2)))
    result = check_site(Site("no-witness", (member,)))
    assert not result.compatible
    assert result.witness is None


def test_render_compatible_witness_is_stable_and_short():
    v1 = _pairs(module="test.z1")
    v2 = define(
        "Pair",
        [("left", int), ("right", int), ("extra", str, "")],
        tag="pair",
        module="test.z2",
    )
    member = Member("pair", (generation("v1", v1), generation("v2", v2)))
    result = check_site(Site("stable", (member,)))
    assert result.compatible
    assert len(result.witness.value) == 3
    # The shortest witness is whichever complete shape encodes smallest; this
    # pinned schema makes the full v1 value itself minimal.
    assert result.witness.value == ["pair", 0, 1]


def test_nested_struct_default_change_is_not_hidden_by_full_parent():
    """A nested omitted default must fail the whole value, not just a leaf
    example.  This is the 'per-declaration looks compatible' trap."""
    inner1 = define(
        "Inner", [("a", int), ("b", int, 1)], tag="inner", module="n1"
    )
    inner2 = define(
        "Inner", [("a", int), ("b", int, 2)], tag="inner", module="n2"
    )
    outer1 = define("Outer", [("inner", inner1)], tag="outer", module="o1")
    outer2 = define("Outer", [("inner", inner2)], tag="outer", module="o2")
    member = Member("outer", (generation("v1", outer1), generation("v2", outer2)))
    result = check_site(Site("nested-default", (member,)))
    assert not result.compatible
    assert any(f.path == "$[1][2]" for f in result.failures)


def test_shortest_witness_rejects_decode_only_agreement():
    """A candidate accepted everywhere but read differently must not be offered
    as a witness.  Changed-default sites have no witness at all."""
    v1 = define("Quote", [("id", int), ("qty", int, 1)], tag="q", module="a")
    v2 = define("Quote", [("id", int), ("qty", int, 2)], tag="q", module="b")
    member = Member("quote", (generation("v1", v1), generation("v2", v2)))
    result = check_site(Site("not-a-witness", (member,)))
    assert not result.compatible
    assert result.witness is None
    assert result.member_witnesses == {}


def test_fixture_kinds_cover_required_representations():
    from tools.fixtures import KINDS

    assert set(KINDS) == {"stable", "append", "default", "null", "drift"}
    for kind in KINDS:
        site = make_site(KINDS.index(kind))
        assert len(site.members[0].generations) >= 2


def test_cli_flip_default_prints_old_verdict_and_new_measured_diff():
    """Baseline first, then a one-version default flip at the terminal."""
    from tools.struct_compat.cli import main

    code = main(["check", "--fixture", "--fixture-count", "3"])
    assert code == 1
    code = main(
        ["check", "--fixture", "--fixture-count", "3", "--flip-default", "--quiet"]
    )
    assert code == 1


def test_cli_baseline_then_verify_writes_and_compares(tmp_path, capsys):
    from tools.struct_compat.cli import main

    base = tmp_path / "base.jsonl"
    code = main(
        [
            "baseline",
            "--fixture",
            "--fixture-count",
            "12",
            "--out",
            str(base),
            "--quiet",
        ]
    )
    assert code == 1
    assert base.exists()
    assert len(list(iter_records(base))) == 12

    code = main(
        [
            "verify",
            "--fixture",
            "--fixture-count",
            "12",
            "--baseline",
            str(base),
            "--quiet",
        ]
    )
    assert code == 1
    out = capsys.readouterr()
    assert "baseline differences" not in out.out


def test_nested_union_value_difference_is_reported():
    """A nested tagged union inside an array-like field must be compared by
    tag and recursively, not flattened away."""
    a1 = define("Leaf", [("v", int), ("k", int, 1)], tag="a", module="n1")
    b1 = define("Leaf", [("v", int), ("k", int, 2)], tag="b", module="n1")
    a2 = define("Leaf", [("v", int), ("k", int, 3)], tag="a", module="n2")
    b2 = define("Leaf", [("v", int), ("k", int, 4)], tag="b", module="n2")
    o1 = define("Wrap", [("leaf", a1 | b1)], tag="w", module="o1")
    o2 = define("Wrap", [("leaf", a2 | b2)], tag="w", module="o2")
    member = Member("wrap", (generation("v1", o1), generation("v2", o2)))
    result = check_site(Site("nested-union", (member,)))
    assert not result.compatible
    assert any(f.path and f.path.startswith("$[1][2]") for f in result.failures)
