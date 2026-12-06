import json
import os

import pytest

from archive_desk.io import native_rdf_available
from archive_desk.model import WorkOrderError, load_work_order
from archive_desk.planner import plan_stages, rewrite_claims
from archive_desk.document_builder import build_document
from archive_desk.rdf_fallback import read_rdf_xml, write_rdf_xml_file

EXAMPLE = os.path.join(
    os.path.dirname(__file__), "..", "..", "examples", "archive_desk", "work_order_uv.json"
)


@pytest.fixture()
def work_order():
    return load_work_order(EXAMPLE)


def test_load_rejects_checksum_mismatch(tmp_path):
    with open(EXAMPLE, encoding="utf-8") as handle:
        raw = json.load(handle)
    raw["candidates"][0]["checksum"]["value"] = "f" * 64
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(WorkOrderError, match="checksum does not match"):
        load_work_order(str(bad))


def test_three_stage_minimum_fee_and_distinct_nodes(work_order):
    plans, _ = plan_stages(work_order)
    assert len(plans) == 3

    stage_one, stage_two, stage_three = plans

    u_one = stage_one.registration_for("U")
    v_one = stage_one.registration_for("V")
    assert u_one.uri == "https://archive.invalid/copies/u-sealed"
    assert v_one.uri == "https://archive.invalid/copies/v-sealed"
    assert v_one.fee == 1 and u_one.fee == 3
    assert u_one.node() != v_one.node()
    assert stage_one.collisions == []
    assert stage_one.total_fee == 6  # U 3 + V 1 + P/Q shared 2

    u_two = stage_two.registration_for("U")
    v_two = stage_two.registration_for("V")
    assert u_two.uri == v_two.uri == "https://archive.invalid/copies/u-sealed"
    assert any("no local same-byte evidence for V" in warning for warning in v_two.warnings)
    collision_nodes = {collision.node for collision in stage_two.collisions}
    assert f"https://archive.invalid/copies/u-sealed#SPDXRef-lib" in collision_nodes
    # distinct DocumentRef names are still emitted per version; renaming alone cannot split the shared RDF node
    assert u_two.document_ref_id != v_two.document_ref_id
    assert v_two.document_ref_id == v_one.document_ref_id

    stage_three = plans[2]
    assert stage_three.registration_for("U") is None
    assert stage_three.registration_for("V") is None
    assert set(stage_three.unfulfillable_claim_ids) == {"rel-U", "rel-V"}
    collision = stage_three.collisions[0]
    assert collision.claim_ids == ["rel-U", "rel-V"]
    assert collision.node == "https://archive.invalid/current#SPDXRef-lib"


def test_physical_identity_shares_one_registration_but_keeps_both_claims(work_order):
    plans, _ = plan_stages(work_order)
    stage_one = plans[0]
    p_reg = stage_one.registration_for("P")
    q_reg = stage_one.registration_for("Q")
    assert p_reg is q_reg
    assert p_reg.versions == ["P", "Q"]

    rewritten = rewrite_claims(work_order, stage_one)
    pq = [row for row in rewritten if row["claim"].claim_id in ("rel-P", "rel-Q")]
    assert {row["claim"].claim_id for row in pq} == {"rel-P", "rel-Q"}
    assert all(row["document_ref_id"] == p_reg.document_ref_id for row in pq)


def test_namespace_shadow_probe_flags_local_resolution(work_order):
    _, shadows = plan_stages(work_order)
    assert len(shadows) == 1
    probe = shadows[0]
    assert probe.label == "shadow-u"
    assert probe.resolved_as_local is True
    assert probe.node == "https://archive.invalid/register/merged#SPDXRef-lib"


def test_document_model_is_valid_for_evidence_stage(work_order):
    plans, _ = plan_stages(work_order)
    document, unredeemable = build_document(work_order, plans[0])
    assert unredeemable == []
    ref_ids = {ref.document_ref_id for ref in document.creation_info.external_document_refs}
    assert len(ref_ids) == 3
    from spdx_tools.spdx.validation.document_validator import validate_full_spdx_document

    assert validate_full_spdx_document(document) == []


def test_fallback_rdf_roundtrip_preserves_external_targets(work_order, tmp_path):
    plans, _ = plan_stages(work_order)
    document, _ = build_document(work_order, plans[0])
    path = tmp_path / "register.rdf.xml"
    write_rdf_xml_file(document, str(path))
    re_read, targets = read_rdf_xml(str(path))

    re_refs = {ref.document_ref_id: ref for ref in re_read.creation_info.external_document_refs}
    assert set(re_refs) == {ref.document_ref_id for ref in document.creation_info.external_document_refs}
    external_targets = [target for target in targets if ":" in target["resolved_spdx_id"]]
    assert len(external_targets) == 4
    assert all(target["namespace_shadowed"] == "false" for target in external_targets)
    nodes = {target["rdf_node"] for target in external_targets}
    assert "https://archive.invalid/copies/u-sealed#SPDXRef-lib" in nodes
    assert "https://archive.invalid/copies/v-sealed#SPDXRef-lib" in nodes


def test_rdf_same_uri_collapses_to_one_node_despite_distinct_refs(work_order, tmp_path):
    plans, _ = plan_stages(work_order)
    plan = plans[1]
    document, _ = build_document(work_order, plan)
    u_ref = plan.registration_for("U").document_ref_id
    v_ref = plan.registration_for("V").document_ref_id
    assert u_ref != v_ref

    path = tmp_path / "stage2.rdf.xml"
    write_rdf_xml_file(document, str(path))
    _, targets = read_rdf_xml(str(path))
    u_v = [
        target
        for target in targets
        if target["origin"] == "SPDXRef-register" and target["relationship_type"] == "DEPENDS_ON"
    ]
    assert len(u_v) == 2
    # both relationships serialize against the same URI, so the RDF graph holds one node regardless of ref names
    assert {target["rdf_node"] for target in u_v} == {
        "https://archive.invalid/copies/u-sealed#SPDXRef-lib"
    }
    # the single node can only map back to one DocumentRef prefix on re-read: renaming cannot rescue the second
    assert len({target["resolved_spdx_id"] for target in u_v}) == 1


def test_native_rdf_availability_is_reported(work_order):
    assert native_rdf_available() in (True, False)


def test_shadow_candidate_is_never_used_as_a_registration(work_order):
    plans, shadows = plan_stages(work_order)
    shadow_uri = shadows[0].uri
    for plan in plans:
        assert all(registration.uri != shadow_uri for registration in plan.registrations)


def test_reference_graph_projects_shared_uri_collision(work_order):
    from archive_desk.planner import validate_reference_graph

    graph = validate_reference_graph(work_order)
    shared_node = "https://archive.invalid/current#SPDXRef-lib"
    assert graph["ambiguous_nodes"][shared_node] == ["P", "Q", "U", "V"]
    assert graph["namespace_shadow_candidate_labels"] == ["shadow-u"]
    assert graph["findings"] == []


def test_cli_emits_both_formats_and_report(tmp_path):
    from archive_desk.cli import run

    out_dir = tmp_path / "out"
    report = run(EXAMPLE, str(out_dir))
    assert len(report["stages"]) == 3
    for stage in report["stages"]:
        assert os.path.exists(stage["outputs"]["json"])
        assert os.path.exists(stage["outputs"]["rdf"])
    assert os.path.exists(out_dir / "reconciliation-report.json")
    stage_one = report["stages"][0]
    # both readers reconcile every paper claim back to a sealed original
    assert all(row["fulfilled"] for row in stage_one["reconciliation"])
    assert stage_one["read_failures"] == []


def test_plan_only_skips_serialization_and_stage_selection(tmp_path):
    from archive_desk.cli import run

    out_dir = tmp_path / "plan"
    report = run(EXAMPLE, str(out_dir), plan_only=True)
    assert all("outputs" not in stage for stage in report["stages"])
    assert not any((out_dir / d).exists() for d in os.listdir(out_dir) if d.startswith("stage-"))
    assert report["reference_graph_check"]["namespace_shadow_candidate_labels"] == ["shadow-u"]

    selected = run(EXAMPLE, str(tmp_path / "one"), selected_stages=[1])
    assert [stage["stage_number"] for stage in selected["stages"]] == [1]
    assert os.path.exists(selected["stages"][0]["outputs"]["rdf"])
