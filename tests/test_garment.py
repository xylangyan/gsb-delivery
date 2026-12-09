"""Behavioral tests for ticket-driven garment composition.

These tests encode the scenario from the task statement:

* two OBJ panels composed from signed transforms, one mirrored;
* ticket pairs are the only authority for shared position indices;
* coincident-but-unticketed corners keep their own indices;
* shared positions keep per-corner UV/normal/material boundaries;
* mirroring reverses winding so normals face outward;
* equal material display names with different configs stay distinct;
* the archive is a standard OBJ+MTL readable by pywavefront with full
  provenance;
* a degenerate new ticket returns the original face and conflicting geometry
  while the last legal assembly stays reopenable;
* local ticket edits touch only the connected seam, adjacent materials and
  session history, even when unrelated duplicate pieces grow tenfold.
"""

import json
import shutil
import time
from pathlib import Path

import pytest

from pywavefront import Wavefront
from pywavefront.garment import (
    DEFAULT_DEMO_SECRET,
    CornerRef,
    DegenerateFaceError,
    GarmentSession,
    SeamPair,
    SeamTicket,
    SignatureError,
    TicketReferenceError,
    inspect_archive,
    make_degenerate_ticket,
    write_demo_project,
)
from pywavefront.garment.builder import (
    LoadedPiece,
    build_garment,
    load_loaded_piece,
    plan_assembly,
)
from pywavefront.garment.demo import build_demo_ticket
from pywavefront.garment.model import PieceSpec, SignedTransform
from pywavefront.garment.math3d import (identity_matrix, matrix_determinant,
                                        mirror_matrix, rotation_z_matrix,
                                        transform_normal)
from pywavefront.garment.source import read_obj_document, trace_reads

FIXTURE_PROJECT = Path(__file__).parent / "fixtures" / "garment" / "project"


@pytest.fixture()
def project_dir(tmp_path):
    destination = tmp_path / "project"
    shutil.copytree(FIXTURE_PROJECT, destination)
    return destination


@pytest.fixture()
def session(project_dir):
    return GarmentSession(project_dir)


@pytest.fixture()
def assembled(session):
    return session.compose()


def _manifest(assembly):
    return assembly.manifest


def test_fixture_project_is_the_canonical_two_panel_case(project_dir):
    manifest = json.loads((project_dir / "project.json").read_text(encoding="utf-8"))
    assert {piece["id"] for piece in manifest["pieces"]} == {
        "panel_left", "panel_right"}
    transforms = {piece["id"]: piece["transform"] for piece in manifest["pieces"]}
    assert transforms["panel_left"]["matrix"][0] == 1.0
    assert transforms["panel_right"]["matrix"][0] == -1.0
    ticket = json.loads((project_dir / "tickets" / "seam_center.json").read_text())
    assert [pair["id"] for pair in ticket["pairs"]] == ["S1-bottom", "S2-top"]


def test_compose_counts_and_shared_groups(assembled):
    counts = _manifest(assembled)["counts"]
    # 5 + 5 source positions; the two ticket pairs each merge one pair.
    assert counts["positions"] == 8
    assert counts["shared_positions"] == 2
    assert counts["uvs"] == 1 + 5 + 5
    assert counts["normals"] == 1 + 1 + 1
    assert counts["materials"] == 2
    assert counts["faces"] == 6
    assert [group["pair_ids"] for group in assembled.shared_groups] == [
        ["S1-bottom"], ["S2-top"]]


def test_only_ticketed_corners_share_position_indices(assembled):
    manifest = _manifest(assembled)
    groups = {group["pair_ids"][0]: group for group in manifest["shared_position_groups"]}

    bottom = groups["S1-bottom"]
    assert bottom["position_index"] == 2
    assert {(m["piece_id"], m["vertex"]) for m in bottom["members"]} == {
        ("panel_left", 2), ("panel_right", 2)}
    assert bottom["coordinate"] == [0.0, 0.0, 0.0]

    top = groups["S2-top"]
    assert top["position_index"] == 3
    assert {(m["piece_id"], m["vertex"]) for m in top["members"]} == {
        ("panel_left", 3), ("panel_right", 3)}
    assert top["coordinate"] == [0.0, 2.0, 0.0]

    # The unticketed middle seam corners coincide after mirroring but must
    # remain two distinct position indices (output 5 and 8).
    positions = manifest["positions"]
    by_source = {
        (member["piece_id"], member["vertex"]): position["index"]
        for position in positions for member in position["members"]
    }
    assert by_source[("panel_left", 5)] == 5
    assert by_source[("panel_right", 5)] == 8
    left_mid = positions[5 - 1]
    right_mid = positions[8 - 1]
    assert left_mid["coordinate"] == right_mid["coordinate"] == [0.0, 1.0, 0.0]
    assert left_mid["shared"] is False
    assert right_mid["shared"] is False


def test_shared_position_keeps_each_corners_own_uv(assembled):
    manifest = _manifest(assembled)
    bottom_index = next(
        group["position_index"] for group in manifest["shared_position_groups"]
        if group["pair_ids"] == ["S1-bottom"])

    corners_at_shared = []
    for face in manifest["faces"]:
        for corner in face["output_corners"]:
            if corner["v"] == bottom_index:
                corners_at_shared.append((face["piece_id"], corner["vt"],
                                          tuple(corner["uv"])))
    by_piece = {piece: (vt, list(uv)) for piece, vt, uv in corners_at_shared}
    # Same position index, different texture indices and UV values per boundary.
    assert by_piece["panel_left"] == (3, [1.0, 0.0])
    assert by_piece["panel_right"] == (8, [0.5, 0.0])

    obj_text = assembled.obj_path.read_text(encoding="utf-8")
    assert "f 1/2/2 2/3/2 5/6/2" in obj_text
    assert "f 8/11/3 2/8/3 6/7/3" in obj_text


def test_mirrored_piece_winding_is_corrected_and_normals_outward(assembled):
    manifest = _manifest(assembled)
    orientation = {item["piece_id"]: item for item in manifest["orientation"]}
    assert orientation["panel_left"]["mirrored"] is False
    assert orientation["panel_left"]["winding_reversed"] is False
    assert orientation["panel_right"]["mirrored"] is True
    assert orientation["panel_right"]["winding_reversed"] is True
    assert orientation["panel_right"]["determinant"] < 0

    report = inspect_archive(assembled.output_dir)
    assert report.ok, report.problems
    assert report.inward_faces == []
    for entry in report.winding:
        assert entry["normal_alignment"] > 0.9

    right_faces = [face for face in manifest["faces"] if face["piece_id"] == "panel_right"]
    assert all(face["winding_reversed"] for face in right_faces)
    for face in right_faces:
        assert face["geometric_normal"][2] > 0.9


def test_equal_display_name_materials_with_distinct_configs_stay_separate(assembled):
    manifest = _manifest(assembled)
    fabric_materials = [m for m in manifest["materials"] if m["display_name"] == "fabric"]
    assert len(fabric_materials) == 2
    fingerprints = {m["fingerprint"] for m in fabric_materials}
    assert len(fingerprints) == 2

    by_name = {m["archive_name"]: m for m in manifest["materials"]}
    left = by_name["fabric__panel_left"]
    right = by_name["fabric__panel_right"]
    assert left["config"]["diffuse"][:3] == [0.85, 0.2, 0.18]
    assert left["config"]["shininess"] == 12.0
    assert right["config"]["diffuse"][:3] == [0.18, 0.35, 0.85]
    assert right["config"]["shininess"] == 80.0
    assert {source["piece_id"] for source in left["sources"]} == {"panel_left"}
    assert {source["piece_id"] for source in right["sources"]} == {"panel_right"}

    mtl_text = assembled.mtl_path.read_text(encoding="utf-8")
    assert "newmtl fabric__panel_left" in mtl_text
    assert "newmtl fabric__panel_right" in mtl_text
    assert "config-fingerprint:" in mtl_text


def test_archive_loads_in_plain_pywavefront_reader(assembled):
    scene = Wavefront(str(assembled.obj_path), collect_faces=True)
    assert len(scene.vertices) == 8
    assert set(scene.materials) == {"fabric__panel_left", "fabric__panel_right"}
    assert scene.materials["fabric__panel_left"].diffuse[:3] == pytest.approx(
        [0.85, 0.2, 0.18], abs=1e-6)
    assert scene.materials["fabric__panel_right"].diffuse[:3] == pytest.approx(
        [0.18, 0.35, 0.85], abs=1e-6)
    mesh_names = {mesh.name for mesh in scene.mesh_list}
    assert mesh_names == {"Garment_panel_left", "Garment_panel_right"}
    assert sum(len(mesh.faces) for mesh in scene.mesh_list) == 6
    assert sorted(scene.mtllibs) == ["garment.mtl"]

    # Referenced textures were copied into the archive and MTL paths rewritten.
    assert (assembled.output_dir / "textures" / "01_fabric_red.png").exists()
    assert (assembled.output_dir / "textures" / "02_fabric_blue.png").exists()
    mtl_text = assembled.mtl_path.read_text(encoding="utf-8")
    assert "map_Kd textures/01_fabric_red.png" in mtl_text
    assert "map_Kd textures/02_fabric_blue.png" in mtl_text


def test_inspect_report_exposes_welds_and_provenance(assembled):
    report = inspect_archive(assembled.output_dir)
    assert report.ok
    assert report.problems == []
    assert report.provenance_complete is True
    assert report.pywavefront["loaded"] is True
    assert report.pywavefront["vertex_count"] == 8

    weld_by_index = {w["position_index"]: w for w in report.welds}
    assert set(weld_by_index) == {2, 3}
    for weld in report.welds:
        assert len(weld["referenced_by_object_sections"]) == 2

    manifest = _manifest(assembled)
    for face in manifest["faces"]:
        assert face["source_file"].endswith(".obj")
        assert isinstance(face["face_ordinal"], int)
        assert face["line_number"] > 0
        assert face["source_tokens"]
        for corner in face["output_corners"]:
            assert corner["source_corner"]["v"] >= 1
            assert "world_position" in corner


def test_direct_builder_api_with_documents(project_dir, tmp_path):
    manifest = json.loads((project_dir / "project.json").read_text())
    pieces = [
        LoadedPiece(
            spec=PieceSpec(
                piece_id=item["id"], obj_path=item["obj"],
                transform=SignedTransform.from_dict(item["transform"])),
            document=read_obj_document(project_dir / item["obj"]))
        for item in manifest["pieces"]
    ]
    ticket = SeamTicket.from_json(
        (project_dir / "tickets" / "seam_center.json").read_text(encoding="utf-8"))
    output = tmp_path / "direct-archive"
    assembly = build_garment(pieces, [ticket], output, project_id="direct")
    assert assembly.manifest["counts"]["positions"] == 8
    assert inspect_archive(output).ok


def test_unknown_ticket_reference_raises_structured_error(project_dir):
    left = load_loaded_piece(
        PieceSpec(piece_id="panel_left", obj_path="pieces/panel_left.obj"),
        project_dir)
    right = load_loaded_piece(
        PieceSpec(piece_id="panel_right", obj_path="pieces/panel_right.obj"),
        project_dir)
    bad_ticket = SeamTicket(
        ticket_id="TKT-bad-ref", seam_id="seam_center",
        pairs=[SeamPair(id="X", first=CornerRef("panel_left", 99),
                        second=CornerRef("panel_right", 2))])
    with pytest.raises(TicketReferenceError) as exc_info:
        plan_assembly([left, right], [bad_ticket])
    assert exc_info.value.ticket_id == "TKT-bad-ref"
    assert exc_info.value.details["missing"]["vertex"] == 99


def test_degenerate_new_ticket_reports_original_face_and_conflict(session, project_dir):
    first = session.compose()
    assert first.manifest["counts"]["positions"] == 8

    bad = make_degenerate_ticket()
    (project_dir / "tickets" / "seam_center.json").write_text(
        bad.to_json(), encoding="utf-8")

    with pytest.raises(DegenerateFaceError) as exc_info:
        session.compose()
    error = exc_info.value
    face = error.original_face
    assert face["piece_id"] == "panel_left"
    assert face["face_ordinal"] == 1
    assert face["line_number"] == 17
    assert face["source_file"].endswith("panel_left.obj")
    assert face["tokens"] == ["1/1/1", "2/2/1", "5/5/1"]
    assert [corner["v"] for corner in face["corners"]] == [1, 2, 5]

    conflict = error.conflicting_geometry
    involved = {pair["id"] for pair in conflict["involved_pairs"]}
    assert "S3-bad-collapse" in involved
    sources = {(c["source"]["piece"], c["source"]["vertex"])
               for c in conflict["corner_geometry"]}
    assert ("panel_left", 1) in sources and ("panel_left", 2) in sources
    assert conflict["coordinate_conflicts"]
    # The error is JSON-serializable for the control plane.
    json.dumps(error.to_dict(), ensure_ascii=False)


def test_previous_legal_total_remains_reopenable_after_rejected_ticket(session, project_dir):
    first = session.compose()
    archive_obj = (project_dir / "archive" / "garment.obj").read_bytes()
    assert (project_dir / "project.json").read_text().count('"current_version": 1') == 1

    bad = make_degenerate_ticket()
    (project_dir / "tickets" / "seam_center.json").write_text(
        bad.to_json(), encoding="utf-8")
    with pytest.raises(DegenerateFaceError):
        session.compose()

    # The published archive was not overwritten by the failed build.
    assert (project_dir / "archive" / "garment.obj").read_bytes() == archive_obj
    manifest = json.loads((project_dir / "project.json").read_text())
    assert manifest["current_version"] == 1

    last_valid = session.reopen_last_valid()
    assert last_valid.manifest["counts"]["positions"] == 8
    assert len(last_valid.shared_groups) == 2
    assert inspect_archive(project_dir / "archive").ok

    version_one = session.reopen_version(1)
    assert version_one.manifest["counts"]["faces"] == 6

    operations = [(entry["op"], entry.get("version")) for entry in session.history()]
    assert ("compose_ok", 1) in operations
    assert any(op == "compose_rejected" for op, _ in operations)


def test_local_edit_rejects_degenerate_pair_without_writing_ticket(session, project_dir):
    session.compose()
    ticket_file = project_dir / "tickets" / "seam_center.json"
    before = ticket_file.read_text(encoding="utf-8")

    bad_pair = SeamPair(id="S-bad-local",
                        first=CornerRef("panel_left", 1),
                        second=CornerRef("panel_left", 2))
    with pytest.raises(DegenerateFaceError):
        session.edit_seam("seam_center", add_pairs=[bad_pair])

    assert ticket_file.read_text(encoding="utf-8") == before
    ticket_on_disk = SeamTicket.from_json(before)
    assert [pair.id for pair in ticket_on_disk.pairs] == ["S1-bottom", "S2-top"]
    assert inspect_archive(project_dir / "archive").ok


def test_local_edit_scope_is_bounded_to_connected_seam_and_adjacent_materials(
        project_dir, tmp_path):
    # Ten unrelated panels, each large and coordinate-identical across copies.
    extra_obj = """o {pid}
mtllib {pid}.mtl
usemtl dupfabric
v -2 0 0
v 0 0 0
v 0 2 0
v -2 2 0
v 0 1 0
vt 0 0
vt 1 0
vt 1 1
vt 0 1
vt 1 0.5
vn 0 0 1
f 1/1/1 2/2/1 5/5/1
f 1/1/1 5/5/1 4/4/1
f 5/5/1 3/3/1 4/4/1
"""
    manifest_path = project_dir / "project.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for index in range(10):
        pid = "extra_%02d" % index
        (project_dir / "pieces" / ("%s.obj" % pid)).write_text(
            extra_obj.format(pid=pid), encoding="utf-8")
        (project_dir / "pieces" / ("%s.mtl" % pid)).write_text(
            "newmtl dupfabric\nKd 0.5 0.5 0.5\n", encoding="utf-8")
        manifest["pieces"].append({
            "id": pid, "obj": "pieces/%s.obj" % pid,
            "mtl": "pieces/%s.mtl" % pid, "role": "unrelated",
            "display_name": pid,
            "transform": {"matrix": [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1],
                          "units": "cm"},
        })
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    session = GarmentSession(project_dir)
    started = time.perf_counter()
    result = session.edit_seam(
        "seam_center",
        add_pairs=[SeamPair(id="S4-mid", first=CornerRef("panel_left", 5),
                            second=CornerRef("panel_right", 5))],
        actor="test", note="ticket the middle coincidence")
    elapsed = time.perf_counter() - started

    assert elapsed < 5.0
    read_paths = [Path(path) for path in result.reads]
    assert not any("extra_" in path.name for path in read_paths)
    read_names = {path.name for path in read_paths}
    assert {"project.json", "seam_center.json", "panel_left.obj",
            "panel_left.mtl", "panel_right.obj", "panel_right.mtl"} <= read_names
    write_names = {Path(path).name for path in result.writes}
    assert write_names == {"seam_center.json", "session.jsonl"}
    assert result.connected_seams == ["seam_center"]
    assert len(result.adjacent_faces) == 6
    material_displays = {item["display_name"] for item in result.materials}
    assert material_displays == {"fabric"}
    fingerprints = {item["fingerprint"] for item in result.materials}
    assert len(fingerprints) == 2
    assert result.history_entry["op"] == "ticket_edit"
    assert result.ticket.version == 2
    assert [pair.id for pair in result.ticket.pairs] == [
        "S1-bottom", "S2-top", "S4-mid"]

    # The persisted local edit is now part of the legal total; all 12 pieces
    # compose and the unrelated duplicates keep their own indices.
    assembly = session.compose()
    assert assembly.manifest["counts"]["positions"] == 57
    assert len(assembly.shared_groups) == 3
    report = inspect_archive(project_dir / "archive")
    assert report.ok, report.problems


def test_trace_reads_context_records_source_files(project_dir):
    with trace_reads() as records:
        read_obj_document(project_dir / "pieces" / "panel_left.obj")
    assert any(path.endswith("panel_left.obj") for path in records)
    assert any(path.endswith("panel_left.mtl") for path in records)


def test_signed_transforms_and_tickets_verify_with_secret(project_dir):
    session = GarmentSession(project_dir, signing_secret=DEFAULT_DEMO_SECRET,
                            verify_signatures=True)
    assembly = session.compose()
    assert assembly.manifest["counts"]["faces"] == 6


def test_bad_signature_is_rejected(project_dir):
    session = GarmentSession(project_dir, signing_secret="wrong-secret",
                             verify_signatures=True)
    with pytest.raises(SignatureError):
        session.compose()


def test_demo_generator_and_bad_ticket_helper(tmp_path):
    root = write_demo_project(tmp_path / "fresh-demo")
    session = GarmentSession(root)
    assembly = session.compose()
    assert assembly.manifest["counts"]["positions"] == 8
    ticket = build_demo_ticket()
    assert ticket.verify(DEFAULT_DEMO_SECRET)
    bad = make_degenerate_ticket(secret=DEFAULT_DEMO_SECRET)
    assert bad.verify(DEFAULT_DEMO_SECRET)
    assert any(pair.id == "S3-bad-collapse" for pair in bad.pairs)


def test_cli_demo_build_inspect_history(tmp_path, capsys):
    from pywavefront.garment.cli import main

    project = tmp_path / "cli-project"
    assert main(["demo", "--out", str(project)]) == 0
    assert main(["build", "--project", str(project)]) == 0
    assert main(["inspect", "--archive", str(project / "archive")]) == 0
    assert main(["history", "--project", str(project)]) == 0

    bad = make_degenerate_ticket()
    (project / "tickets" / "seam_center.json").write_text(bad.to_json(), encoding="utf-8")
    assert main(["build", "--project", str(project)]) == 3
    # The CLI failure must not destroy the previous legal archive.
    assert inspect_archive(project / "archive").ok


def test_math_mirror_orientation():
    assert matrix_determinant(identity_matrix()) == pytest.approx(1.0)
    mirror = mirror_matrix("x")
    assert matrix_determinant(mirror) == pytest.approx(-1.0)
    assert transform_normal(mirror, (0.0, 0.0, 1.0)) == [0.0, 0.0, 1.0]
    rotated = rotation_z_matrix(3.141592653589793)
    assert matrix_determinant(rotated) == pytest.approx(1.0, abs=1e-9)


def test_identical_material_configuration_is_shared_across_pieces(tmp_path):
    root = write_demo_project(tmp_path / "same-mtl")
    # Make the right MTL configuration identical to the left (same display name
    # and same fingerprint) while keeping the two source files.
    same_mtl = (root / "pieces" / "panel_left.mtl").read_text(encoding="utf-8")
    (root / "pieces" / "panel_right.mtl").write_text(same_mtl, encoding="utf-8")
    session = GarmentSession(root)
    assembly = session.compose()
    fabric = [m for m in assembly.manifest["materials"]
              if m["display_name"] == "fabric"]
    assert len(fabric) == 1
    assert len(fabric[0]["sources"]) == 2
    assert fabric[0]["archive_name"] == "fabric"
    scene = Wavefront(str(assembly.obj_path))
    assert "fabric" in scene.materials


def test_unregistered_new_ticket_file_is_also_loaded(project_dir):
    session = GarmentSession(project_dir)
    session.compose()
    # A brand-new ticket dropped into tickets/ without a project.json seam
    # registration is still part of the ticket book for a full compose.
    new_ticket = SeamTicket(
        ticket_id="TKT-extra", seam_id="seam_extra", version=1,
        pairs=[SeamPair(id="E1", first=CornerRef("panel_left", 1),
                        second=CornerRef("panel_right", 1))])
    (project_dir / "tickets" / "seam_extra.json").write_text(
        new_ticket.to_json(), encoding="utf-8")
    # Pair panel_left#v1 (-2,0) with panel_right#v1 (mirrored to +2,0) conflicts
    # in coordinates but does not collapse a face; the structured mismatch error
    # proves the new ticket was read and validated.
    from pywavefront.garment import TicketGeometryMismatchError
    with pytest.raises(TicketGeometryMismatchError):
        session.compose()
