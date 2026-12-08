# Copyright (c) 2024, Manfred Moitzi
# License: MIT License
"""Tests for the page-local assembly handover engine (GSB1109-PERSONAL-62309)."""

from __future__ import annotations

import pytest
import ezdxf
from ezdxf.assembly import (
    AssemblySession,
    HandoverArchive,
    audit_handover_file,
    handover,
    select_source,
)


def _build_source(path):
    source = ezdxf.new("R2010")
    source.layers.add("HANDOVER", color=3)
    model = source.modelspace()
    a1 = model.add_line((0, 0), (10, 0), dxfattribs={"layer": "HANDOVER"})
    shared = model.add_line((1, 1), (11, 1), dxfattribs={"layer": "HANDOVER"})
    a2 = model.add_circle((5, 5), 2.0, dxfattribs={"layer": "HANDOVER"})
    b1 = model.add_line((20, 0), (30, 0), dxfattribs={"layer": "HANDOVER"})
    c1 = model.add_line((40, 40), (44, 40))
    c2 = model.add_circle((42, 42), 1.0)
    group_a = source.groups.new("SRC_GROUP_A")
    group_a.set_data([a1, shared, a2])
    group_b = source.groups.new("SRC_GROUP_B")
    group_b.set_data([shared, b1])
    group_c = source.groups.new("SRC_GROUP_C")
    group_c.set_data([c1, c2])
    source.saveas(path)
    return {
        "A": [a1.dxf.handle, shared.dxf.handle, a2.dxf.handle],
        "B": [shared.dxf.handle, b1.dxf.handle],
        "C": [c1.dxf.handle, c2.dxf.handle],
        "shared": shared.dxf.handle,
    }


def _build_target(path):
    target = ezdxf.new("R2010")
    alpha = target.layouts.new("PAGE_ALPHA")
    beta = target.layouts.new("PAGE_BETA")
    fixture_members = [
        alpha.add_line((-100, -100), (-90, -100)).dxf.handle,
        alpha.add_circle((-80, -80), 1.0).dxf.handle,
    ]
    fixture = target.groups.new("SRC_GROUP_A")
    fixture.set_data([target.entitydb.get(h) for h in fixture_members])
    lookalike = alpha.add_line((1, 1), (11, 1))
    beta.add_line((0, -50), (10, -50))
    target.saveas(path)
    return {
        "fixture_group": fixture.dxf.handle,
        "fixture_members": fixture_members,
        "lookalike": lookalike.dxf.handle,
        "alpha_owner": alpha.block_record.dxf.handle,
        "beta_owner": beta.block_record.dxf.handle,
    }


def test_group_member_order_survives_save_reopen(tmp_path):
    path = tmp_path / "group_order.dxf"
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    entities = [msp.add_line((i, 0), (i + 1, 0)) for i in range(5)]
    group = doc.groups.new("ORDERED")
    group.set_data(entities)
    expected = [entity.dxf.handle for entity in entities]
    doc.saveas(path)

    reopened = ezdxf.readfile(path)
    reopened_group = reopened.groups.get("ORDERED")
    assert [entity.dxf.handle for entity in reopened_group] == expected


def test_fanout_overlap_dedup_and_independent_groups(tmp_path):
    source_path = tmp_path / "source.dxf"
    target_path = tmp_path / "target.dxf"
    archive_dir = tmp_path / "archive"
    source_handles = _build_source(source_path)
    fixtures = _build_target(target_path)

    result_a_alpha = handover(
        source_path,
        target_path,
        "PAGE_ALPHA",
        group_names=["SRC_GROUP_A"],
        archive_dir=archive_dir,
        delivery_id="a-alpha",
    )
    result_a_beta = handover(
        source_path,
        target_path,
        "PAGE_BETA",
        group_names=["SRC_GROUP_A"],
        archive_dir=archive_dir,
        delivery_id="a-beta",
    )
    result_b_alpha = handover(
        source_path,
        target_path,
        "PAGE_ALPHA",
        group_names=["SRC_GROUP_B"],
        archive_dir=archive_dir,
        delivery_id="b-alpha",
    )

    assert result_a_alpha.version == 1
    assert result_a_beta.version == 1
    assert result_b_alpha.version == 2

    audit = audit_handover_file(target_path, archive_dir)
    assert audit["ok"], audit

    reopened = ezdxf.readfile(target_path)
    alpha_owner = fixtures["alpha_owner"]
    beta_owner = fixtures["beta_owner"]

    alpha_a = result_a_alpha.group_bindings[0]
    alpha_b = result_b_alpha.group_bindings[0]
    beta_a = result_a_beta.group_bindings[0]

    # Complete ordered membership on both pages.
    assert [m.source_handle for m in alpha_a.members] == source_handles["A"]
    assert [m.source_handle for m in beta_a.members] == source_handles["A"]
    assert [m.target_handle for m in alpha_a.members] == [
        e.dxf.handle for e in reopened.entitydb.get(alpha_a.target_handle)
    ]

    # The same source member has distinct copies on distinct pages.
    shared_alpha = alpha_a.members[1].target_handle
    shared_beta = beta_a.members[1].target_handle
    assert shared_alpha != shared_beta

    # Overlap delivery reuses the alpha copy and adds only B-only member.
    assert result_b_alpha.new_members and len(result_b_alpha.new_members) == 1
    assert alpha_b.members[0].target_handle == shared_alpha
    shared_entity = reopened.entitydb.get(shared_alpha)
    assert alpha_a.target_handle in shared_entity.reactors
    assert alpha_b.target_handle in shared_entity.reactors
    assert alpha_a.target_handle != alpha_b.target_handle

    # Every group member is owned by its page layout.
    for binding in (alpha_a, alpha_b):
        for member in binding.members:
            assert reopened.entitydb.get(member.target_handle).dxf.owner == alpha_owner
    for member in beta_a.members:
        assert reopened.entitydb.get(member.target_handle).dxf.owner == beta_owner

    # Pre-existing same-name group and look-alike are untouched and excluded.
    fixture_group = reopened.groups.get("SRC_GROUP_A")
    assert [e.dxf.handle for e in fixture_group] == fixtures["fixture_members"]
    assert alpha_a.target_name != "SRC_GROUP_A"
    lookalike = reopened.entitydb.get(fixtures["lookalike"])
    assert lookalike.dxf.owner == alpha_owner
    handover_handles = {
        m.target_handle
        for result in (result_a_alpha, result_a_beta, result_b_alpha)
        for group in result.manifest.groups
        for m in group.members
    }
    assert fixtures["lookalike"] not in handover_handles


def test_archive_restore_and_incremental_redelivery(tmp_path):
    source_path = tmp_path / "source.dxf"
    target_path = tmp_path / "target.dxf"
    archive_dir = tmp_path / "archive"
    _build_source(source_path)
    _build_target(target_path)

    handover(
        source_path,
        target_path,
        "PAGE_ALPHA",
        group_names=["SRC_GROUP_A"],
        archive_dir=archive_dir,
        delivery_id="v1",
    )
    archive = HandoverArchive.open(archive_dir)
    v1 = archive.latest_manifest("PAGE_ALPHA")
    assert v1.version == 1

    restored = archive.restore_page("PAGE_ALPHA")
    assert restored.exists()
    assert audit_handover_file(restored, archive_dir)["ok"]

    redeliver_path = tmp_path / "redeliver.dxf"
    import shutil

    shutil.copy2(restored, redeliver_path)
    session = AssemblySession.open(redeliver_path, archive_dir)
    source_doc = ezdxf.readfile(source_path)
    selection_c = select_source(source_doc, group_names=["SRC_GROUP_C"])
    result = session.assemble(selection_c, "PAGE_ALPHA", delivery_id="c")
    session.save()

    v2 = archive.latest_manifest("PAGE_ALPHA")
    added_members = {m.target_handle for m in v2.members} - {
        m.target_handle for m in v1.members
    }
    c_group = result.group_bindings[0]
    assert added_members == {m.target_handle for m in c_group.members}
    assert len(c_group.members) == 2
    assert audit_handover_file(redeliver_path, archive_dir)["ok"]


def test_audit_detects_dangling_reactor(tmp_path):
    target_path = tmp_path / "target.dxf"
    _build_target(target_path)
    doc = ezdxf.readfile(target_path)
    alpha = doc.layouts.get("PAGE_ALPHA")
    bad = alpha.add_line((500, 500), (501, 500))
    broken = doc.groups.new("BROKEN")
    broken.set_data([bad])
    bad.append_reactor_handle("FEEE")
    broken_path = tmp_path / "broken.dxf"
    doc.saveas(broken_path)

    report = audit_handover_file(broken_path)
    assert not report["ok"]
    assert any(item["reactor"] == "FEEE" for item in report["dangling_reactors"])


def test_session_cache_avoids_target_reread(tmp_path, monkeypatch):
    source_path = tmp_path / "source.dxf"
    target_path = tmp_path / "big_like.dxf"
    _build_source(source_path)
    _build_target(target_path)

    read_count = {"target": 0}
    original_readfile = ezdxf.readfile

    def counting_readfile(filename, *args, **kwargs):
        if str(filename) == str(target_path):
            read_count["target"] += 1
        return original_readfile(filename, *args, **kwargs)

    monkeypatch.setattr(ezdxf, "readfile", counting_readfile)
    for index in range(3):
        handover(
            source_path,
            target_path,
            "PAGE_ALPHA",
            group_names=["SRC_GROUP_C"],
            archive_dir=None,
            commit_archive=False,
            save_target=False,
            use_cache=True,
            delivery_id=f"cache-{index}",
        )
    assert read_count["target"] == 1


if __name__ == "__main__":
    pytest.main([__file__, "-q"])
