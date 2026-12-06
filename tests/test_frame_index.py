"""Acceptance tests for the GSB1109 per-frame Thrift indexer.

These tests encode the handoff prompt scenario end to end:

* the local fixture is assembled with thriftpy2 exactly as specified --
  Header(site=A, outer seq 7, zlib) + Compact(msg seq 7), then ordinary
  framed Binary, then a Header for the other site B;
* the CF_MID correction fragment spans the first two frames and supplies the
  real replacement bytes at its true volume range;
* Header outer sequence / keys / transform each keep their own byte-range
  provenance, and the compressed wire range differs from the logical
  decompressed message boundary;
* the plain Binary frame inside the fragment inherits no Header context;
* withdrawing the correction turns the damaged middle slots into gaps while
  the independent Header site-B frame stays locatable at the next signed
  boundary;
* two same-order evidences disagreeing on an overlap mark the involved
  frame ``pending_verification`` and leave independent neighbours readable;
* indexing walks only the signed boundary chain and never scans bad bodies
  for a header-like sequence;
* saved indexes re-acquire the exact original bytes and re-decode the
  message through thriftpy2.
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
import subprocess
import sys
import zlib
from pathlib import Path

import pytest

from thriftpy2.frameindex import (
    ByteRange,
    FrameIndex,
    HandoffError,
    WireParseError,
    build_index,
    main as cli_main,
    parse_wire_frame,
)
from thriftpy2.frameindex_scenario import (
    VOL_CORRECT,
    VOL_PEER_A,
    VOL_PEER_B,
    VOL_PRIMARY,
    build_collection_scenario,
    build_framed,
    write_scenario_files,
)
from thriftpy2.protocol.binary import TBinaryProtocol
from thriftpy2.protocol.compact import TCompactProtocol

REPO_ROOT = Path(__file__).resolve().parents[1]
IDL_PATH = REPO_ROOT / "tests" / "fixtures" / "frame_collection.thrift"


@pytest.fixture(scope="module")
def scenario():
    return build_collection_scenario(idl_path=IDL_PATH)


@pytest.fixture(scope="module")
def evidence_volumes(scenario):
    return {
        VOL_PRIMARY: scenario.primary_roll,
        VOL_CORRECT: scenario.corrected_roll,
        **scenario.conflict_volumes,
    }


@pytest.fixture(scope="module")
def adopted(scenario, evidence_volumes):
    return build_index(
        scenario.handoff,
        volumes={VOL_PRIMARY: scenario.primary_roll,
                 VOL_CORRECT: scenario.corrected_roll},
        idl=scenario.idl_path)


@pytest.fixture(scope="module")
def withdrawn(scenario, evidence_volumes):
    return build_index(
        scenario.handoff_withdrawn,
        volumes={VOL_PRIMARY: scenario.primary_roll,
                 VOL_CORRECT: scenario.corrected_roll},
        idl=scenario.idl_path)


@pytest.fixture(scope="module")
def conflict_index(scenario, evidence_volumes):
    return build_index(
        scenario.conflict_handoff,
        volumes=scenario.conflict_volumes,
        idl=scenario.idl_path)


# ---------------------------------------------------------------------------
# Fixture wire shape (built by thriftpy2, parsed by the range recorder)
# ---------------------------------------------------------------------------


def test_fixture_frames_have_the_required_wire_shapes(scenario):
    f1 = parse_wire_frame(scenario.f1_header_compact_a)
    assert f1.kind == "header"
    assert f1.magic == 0x0FFF
    assert f1.outer_seq == 7
    assert f1.protocol_id == 2  # THeaderSubprotocolID.COMPACT
    assert [t.name for t in f1.transforms] == ["zlib"]
    assert {k.key: k.value for k in f1.keys} == {b"site": b"A",
                                                  b"device": b"D-07"}
    # The on-wire payload is a zlib stream wrapping the Compact message.
    compressed = scenario.f1_header_compact_a[f1.payload_range[0]:
                                              f1.payload_range[1]]
    assert compressed[:2] == b"\x78\x9c"
    # Compact message begin: protocol id 0x82 then VERSION(1) | CALL(1)<<5
    assert zlib.decompress(compressed)[:2] == b"\x82\x21"

    f2 = parse_wire_frame(scenario.f2_framed_binary)
    assert f2.kind == "framed-binary"
    assert f2.message_range == (4, len(scenario.f2_framed_binary))
    # version word is VERSION_1 | TMessageType.CALL(1)
    assert struct.unpack_from("!I", scenario.f2_framed_binary, 4)[0] == \
        0x80010001

    f3 = parse_wire_frame(scenario.f3_header_b)
    assert f3.kind == "header"
    assert f3.outer_seq == 21
    assert f3.protocol_id == 0  # Binary inner
    assert f3.transforms == []
    assert {k.key: k.value for k in f3.keys} == {b"site": b"B",
                                                  b"device": b"D-09"}


def test_fixture_layout_offsets_match_signed_boundaries(scenario):
    offsets = scenario.notes["boundary_offsets"]
    assert offsets["B0"] == 0
    assert offsets["B1"] == len(scenario.f1_header_compact_a)
    assert offsets["B2"] == (len(scenario.f1_header_compact_a)
                             + len(scenario.f2_framed_binary))
    assert offsets["B3"] == len(scenario.primary_roll)
    assert (scenario.fragment_start, scenario.fragment_end) == (
        64, 64 + len(scenario.f1_header_compact_a)
        + len(scenario.f2_framed_binary))
    assert scenario.corrected_roll[
        scenario.fragment_start:scenario.fragment_end] == scenario.good_middle


# ---------------------------------------------------------------------------
# Adopted correction index: commands, seqids, IDL fields, provenance ranges
# ---------------------------------------------------------------------------


def test_adopted_index_has_three_ok_frames(adopted):
    assert [r.frame_id for r in adopted.frames] == ["F0001", "F0002", "F0003"]
    assert [r.status for r in adopted.frames] == ["ok", "ok", "ok"]
    assert adopted.summary()["ok"] == 3


def test_f1_header_a_outer7_zlib_compact_msg7_with_idl_fields(adopted):
    record = adopted.get("F0001")
    assert record.protocol == "header"
    assert record.inner_protocol == "compact"
    assert record.header["outer_seq"] == 7
    assert record.header["protocol_id"] == 2
    assert [t["name"] for t in record.header["transforms"]] == ["zlib"]
    sites = {k["key"]: k["value"] for k in record.header["keys"]}
    assert sites == {"site": "A", "device": "D-07"}

    message = record.message
    assert message["method"] == "appendCapture"
    assert message["seqid"] == 7  # inner Compact message sequence
    assert message["fields"]["record"] == {
        "site": "A",
        "sequence": 7,
        "command_note": "header outer seq 7; compact message seq 7; zlib",
        "tags": ["zlib", "compact", "site-A"],
    }
    assert message["consumed_bytes"] == message["decoded_bytes"] == 96


def test_f1_provenance_ranges_are_real_volume_ranges(adopted, evidence_volumes,
                                                     scenario):
    record = adopted.get("F0001")
    # The adopted bytes are the correction fragment's real slice, not the
    # anchor roll coordinates.
    assert record.frame_range == ByteRange(VOL_CORRECT, 64, 191)
    assert record.adopted.evidence_id == "CF_MID"
    assert record.adopted.order == 2
    assert adopted.raw_frame_bytes("F0001") == (
        evidence_volumes[VOL_CORRECT][64:191])
    assert adopted.raw_frame_bytes("F0001") == scenario.f1_header_compact_a

    volumes = evidence_volumes
    outer_range = record.ranges["outer_seq"]
    assert outer_range == ByteRange(VOL_CORRECT, 72, 76)
    assert struct.unpack("!i", outer_range.read(volumes))[0] == 7

    site_range = record.ranges["header_key:site#0"]
    assert site_range.read(volumes) == b"A"
    device_range = record.ranges["header_key:device#1"]
    assert device_range.read(volumes) == b"D-07"

    transform_range = record.ranges["transform:zlib"]
    assert transform_range.read(volumes) == b"\x01"

    payload_range = record.ranges["wire_payload"]
    wire_bytes = payload_range.read(volumes)
    assert wire_bytes[:2] == b"\x78\x9c"
    frame_wire = parse_wire_frame(scenario.f1_header_compact_a)
    assert wire_bytes == scenario.f1_header_compact_a[
        frame_wire.payload_range[0]:frame_wire.payload_range[1]]
    # Compressed physical span (89) differs from the logical Compact message
    # length after decompression (96); the query must return the real range.
    assert record.message["compressed_bytes"] == 89
    assert record.message["decompressed_bytes"] == 96
    assert record.message["compressed_bytes"] != record.message["decompressed_bytes"]
    assert zlib.decompress(wire_bytes)[:2] == b"\x82\x21"


def test_location_report_is_json_safe_and_complete(adopted):
    report = adopted.locate("F0001")
    encoded = json.dumps(report, ensure_ascii=False)
    assert "VOL_CORRECT" in encoded
    assert report["frame_range"]["start"] == 64
    assert report["ranges"]["wire_payload"]["end"] == 191
    # The query entry also works through the filter API.
    only_f1 = adopted.query(outer_seq=7)
    assert [r.frame_id for r in only_f1] == ["F0001"]
    assert adopted.query(message_seq=7)[0].frame_id == "F0001"
    assert [r.frame_id for r in adopted.query(method="markSwitch")] == ["F0002"]
    assert [r.frame_id for r in adopted.query(site="B")] == ["F0003"]
    assert {r.frame_id for r in adopted.query(site="A")} == {"F0001", "F0002"}


def test_f2_plain_binary_has_no_header_context_carried_over(adopted, scenario):
    record = adopted.get("F0002")
    assert record.protocol == "framed-binary"
    assert record.inner_protocol == "binary"
    assert record.header is None
    assert record.ranges.keys() == {"length_prefix", "message"}
    assert "outer_seq" not in record.ranges
    assert not any(k.startswith("transform:") for k in record.ranges)
    assert record.message["method"] == "markSwitch"
    assert record.message["seqid"] == 8
    assert record.message["fields"]["event"] == {
        "site": "A",
        "from_volume": VOL_PRIMARY,
        "to_volume": VOL_CORRECT,
        "overlap_offset": 0,
    }
    # It is served from the same correction fragment, immediately after F1,
    # but its bytes are parsed as a standalone Binary frame.
    assert record.frame_range == ByteRange(VOL_CORRECT, 191, 273)
    assert adopted.raw_frame_bytes("F0002") == scenario.f2_framed_binary
    assert scenario.f2_framed_binary[4:8] == b"\x80\x01\x00\x01"


def test_f3_other_site_header_is_independent(adopted, scenario):
    record = adopted.get("F0003")
    assert record.protocol == "header"
    assert record.inner_protocol == "binary"
    assert record.header["outer_seq"] == 21
    assert record.header["transforms"] == []
    assert {k["key"]: k["value"] for k in record.header["keys"]} == {
        "site": "B", "device": "D-09"}
    assert record.message["method"] == "announceSite"
    assert record.message["seqid"] == 21
    assert record.message["fields"]["notice"] == {
        "site": "B", "outer_sequence": 21, "role": "relay"}
    assert record.frame_range == ByteRange(VOL_PRIMARY, 209, 303)
    assert adopted.raw_frame_bytes("F0003") == scenario.f3_header_b


def test_correction_gate_requires_whole_range_evidence(adopted):
    gate = next(g for g in adopted.gates if g["fragment_id"] == "CF_MID")
    assert gate["adopted"] is True
    check_names = {c["name"]: c["ok"] for c in gate["checks"]}
    assert check_names["range-within-volume"] is True
    assert check_names["frame-count-matches-boundaries"] is True
    assert check_names["fragment-frames-valid"] is True
    assert check_names["whole-range-compatible-evidence"] is True
    assert gate["frame_count"] == 2


def test_fragment_middle_boundary_runs_past_compressed_payload(adopted):
    f1 = adopted.get("F0001")
    f2 = adopted.get("F0002")
    # In the correction volume the signed F1/F2 split is exactly where the
    # Header frame's compressed payload ends; the boundary accounting must
    # traverse the compressed span rather than assume a midpoint.
    assert f1.ranges["wire_payload"].end == f2.frame_range.start == 191
    assert f1.frame_range.end == f2.frame_range.start
    assert f1.ranges["wire_payload"].length == 89
    assert f1.message["decompressed_bytes"] == 96


def test_correction_bytes_actually_replace_damaged_primary(adopted, scenario):
    primary_f1 = scenario.primary_roll[0:len(scenario.f1_header_compact_a)]
    primary_f2 = scenario.primary_roll[
        len(scenario.f1_header_compact_a):
        len(scenario.f1_header_compact_a) + len(scenario.f2_framed_binary)]
    assert adopted.raw_frame_bytes("F0001") != primary_f1
    assert adopted.raw_frame_bytes("F0002") != primary_f2
    # The untouched third frame still comes from the primary roll.
    assert adopted.raw_frame_bytes("F0003") == scenario.f3_header_b


def test_adopted_bytes_are_not_reencoded(adopted, scenario):
    for frame_id, original in (
            ("F0001", scenario.f1_header_compact_a),
            ("F0002", scenario.f2_framed_binary),
            ("F0003", scenario.f3_header_b)):
        raw = adopted.raw_frame_bytes(frame_id)
        assert raw == original
        assert adopted.get(frame_id).sha256 == \
            hashlib.sha256(original).hexdigest()


# ---------------------------------------------------------------------------
# Withdrawal: gap detection and independent frame relocation
# ---------------------------------------------------------------------------


def test_withdraw_correction_reports_gaps_and_keeps_f3_readable(withdrawn):
    f1, f2, f3 = withdrawn.frames
    assert f1.status == "gap"
    assert f1.reason == "transform_failed"
    assert f1.header is not None  # Header provenance survives body damage
    assert f1.header["outer_seq"] == 7
    assert f2.status == "gap"
    assert f2.reason == "frame_unparseable"
    assert f3.status == "ok"
    assert f3.message["method"] == "announceSite"
    assert f3.header["outer_seq"] == 21
    # The independent frame is still located at the signed B2 boundary.
    assert f3.frame_range == ByteRange(VOL_PRIMARY, 209, 303)


def test_revoked_parameter_matches_withdrawn_sheet(scenario, evidence_volumes):
    via_revoke = build_index(
        scenario.handoff,
        volumes={VOL_PRIMARY: scenario.primary_roll,
                 VOL_CORRECT: scenario.corrected_roll},
        idl=scenario.idl_path, revoked={"CF_MID"})
    assert [r.status for r in via_revoke.frames] == [
        "gap", "gap", "ok"]
    gate = next(g for g in via_revoke.gates if g["fragment_id"] == "CF_MID")
    assert gate["adopted"] is False
    assert any(not c["ok"] and c["name"] == "not-revoked"
               for c in gate["checks"])


def test_withdrawn_index_still_replays_independent_frame(withdrawn):
    message = withdrawn.replay_message("F0003")
    assert message["method"] == "announceSite"
    assert message["seqid"] == 21
    assert message["fields"]["notice"]["site"] == "B"
    with pytest.raises(Exception):
        withdrawn.replay_message("F0001")


# ---------------------------------------------------------------------------
# Same-level conflicting evidence
# ---------------------------------------------------------------------------


def test_same_level_conflict_marks_only_overlap_frames_pending(conflict_index):
    f1, f2, f3 = conflict_index.frames
    assert f1.status == "ok"
    assert f2.status == "pending_verification"
    assert f2.reason == "same_level_conflicting_bytes"
    assert f3.status == "ok"
    assert f2.message is None
    assert len(f2.conflicts) == 2
    orders = {c["order"] for c in f2.conflicts}
    assert orders == {1}  # same confirmation order
    shas = {c["sha256"] for c in f2.conflicts}
    assert len(shas) == 2  # different bytes at the overlap
    ranges = {c["range"]["volume_id"]: c["range"] for c in f2.conflicts}
    assert set(ranges) == {VOL_PEER_A, VOL_PEER_B}
    # Real ranges in each original roll.
    assert ranges[VOL_PEER_A] == {"volume_id": VOL_PEER_A, "start": 92,
                                  "end": 181, "length": 89}
    assert ranges[VOL_PEER_B] == {"volume_id": VOL_PEER_B, "start": 92,
                                  "end": 179, "length": 87}
    # Independent neighbours keep their decoded messages.
    assert f1.message["fields"]["record"]["command_note"] == \
        "independent-before"
    assert f3.message["fields"]["record"]["command_note"] == \
        "independent-after"
    assert [r.frame_id for r in conflict_index.query(
        status="pending_verification")] == ["F0002"]


# ---------------------------------------------------------------------------
# Gate failure and signed-boundary-only walking
# ---------------------------------------------------------------------------


def test_truncated_fragment_covering_two_slots_is_not_adopted(scenario):
    import copy

    handoff = copy.deepcopy(scenario.handoff)
    fragment = handoff["fragments"][0]
    fragment["source_end"] = fragment["source_start"] + len(
        scenario.f1_header_compact_a)  # only one of the two frames
    index = build_index(
        handoff,
        volumes={VOL_PRIMARY: scenario.primary_roll,
                 VOL_CORRECT: scenario.corrected_roll},
        idl=scenario.idl_path)
    gate = next(g for g in index.gates if g["fragment_id"] == "CF_MID")
    assert gate["adopted"] is False
    check = next(c for c in gate["checks"]
                 if c["name"] == "frame-count-matches-boundaries")
    assert check["ok"] is False
    # Fall back to the damaged anchor evidence: middle slots are gaps and
    # the last signed frame remains readable.
    assert [r.status for r in index.frames] == ["gap", "gap", "ok"]


def test_index_never_scans_bad_body_for_header_like_sequence(scenario, tmp_path):
    idl = scenario.idl_module
    before = build_framed(
        TBinaryProtocol, "announceSite", 1,
        idl.CollectionIndexService.announceSite_args(
            notice=idl.SiteNotice(site="A", outer_sequence=1, role="before")))
    after = build_framed(
        TBinaryProtocol, "announceSite", 3,
        idl.CollectionIndexService.announceSite_args(
            notice=idl.SiteNotice(site="C", outer_sequence=3, role="after")))
    # Corrupt middle slot that contains a decoy 0x0FFF header-like word.
    bad_middle = (b"\x00\x00\x00\x20" + b"\x0f\xff\x00\x07"
                  + b"decoy-header-like-sequence-" + b"\x00" * 12)
    anchor = before + bad_middle + after
    offsets = [0, len(before), len(before) + len(bad_middle), len(anchor)]
    handoff = {
        "schema": "gsb-thrift-frame-handoff/1",
        "anchor_volume": "VOL_DECOY",
        "volumes": [{"id": "VOL_DECOY", "confirmation_order": 1,
                      "role": "primary-roll"}],
        "boundaries": [
            {"id": "D0", "offset": offsets[0], "signature": "s0"},
            {"id": "D1", "offset": offsets[1], "signature": "s1"},
            {"id": "D2", "offset": offsets[2], "signature": "s2"},
            {"id": "D3", "offset": offsets[3], "signature": "s3"},
        ],
        "fragments": [],
    }
    index = build_index(handoff, volumes={"VOL_DECOY": anchor},
                        idl=scenario.idl_path)
    assert [r.frame_id for r in index.frames] == ["F0001", "F0002", "F0003"]
    assert index.get("F0001").status == "ok"
    middle = index.get("F0002")
    assert middle.status == "gap"
    assert middle.reason == "frame_unparseable"
    assert middle.error  # concrete parse failure, never a guessed resync
    # The decoy inside the bad body is never promoted to a frame.
    assert all(r.frame_range.volume_id == "VOL_DECOY" for r in index.frames)
    last = index.get("F0003")
    assert last.status == "ok"
    assert last.message["fields"]["notice"]["site"] == "C"
    assert index.raw_frame_bytes("F0003") == after


def test_unsigned_or_unknown_boundary_is_rejected(scenario):
    import copy

    handoff = copy.deepcopy(scenario.handoff)
    handoff["boundaries"][1]["signature"] = ""
    with pytest.raises(HandoffError):
        build_index(handoff,
                    volumes={VOL_PRIMARY: scenario.primary_roll,
                             VOL_CORRECT: scenario.corrected_roll},
                    idl=scenario.idl_path)

    handoff2 = copy.deepcopy(scenario.handoff)
    handoff2["fragments"][0]["from_boundary"] = "BOGUS"
    with pytest.raises(HandoffError):
        build_index(handoff2,
                    volumes={VOL_PRIMARY: scenario.primary_roll,
                             VOL_CORRECT: scenario.corrected_roll},
                    idl=scenario.idl_path)


# ---------------------------------------------------------------------------
# Standalone framed Compact (third wire family)
# ---------------------------------------------------------------------------


def test_standalone_framed_compact_frame_indexes(scenario):
    record = scenario.idl_module.CaptureRecord(
        site="D", sequence=42, command_note="plain framed compact",
        tags=["compact-only"])
    frame = build_framed(
        TCompactProtocol, "appendCapture", 42,
        scenario.idl_module.CollectionIndexService.appendCapture_args(
            record=record))
    handoff = {
        "schema": "gsb-thrift-frame-handoff/1",
        "anchor_volume": "VOL_COMPACT",
        "volumes": [{"id": "VOL_COMPACT", "confirmation_order": 1}],
        "boundaries": [
            {"id": "C0", "offset": 0, "signature": "c0"},
            {"id": "C1", "offset": len(frame), "signature": "c1"},
        ],
        "fragments": [],
    }
    index = build_index(handoff, volumes={"VOL_COMPACT": frame},
                        idl=scenario.idl_path)
    frame_record = index.get("F0001")
    assert frame_record.status == "ok"
    assert frame_record.protocol == "framed-compact"
    assert frame_record.inner_protocol == "compact"
    assert frame_record.message["seqid"] == 42
    assert frame_record.message["fields"]["record"]["tags"] == [
        "compact-only"]


# ---------------------------------------------------------------------------
# File-driven handoff, manifest persistence, old-index replay, CLI
# ---------------------------------------------------------------------------


def test_file_driven_handoff_manifest_roundtrip_and_cli(scenario, tmp_path,
                                                       capsys):
    out = Path(tmp_path) / "collection"
    write_scenario_files(scenario, out)

    index = build_index(out / "handoff.json", idl=out / "frame_collection.thrift")
    assert index.get("F0001").status == "ok"
    manifest = out / "index.json"
    index.save(manifest)

    # Reload the saved ("old") index manifest against the same evidence files.
    reloaded = FrameIndex.load(manifest, idl=out / "frame_collection.thrift")
    assert reloaded.get("F0001").frame_range == ByteRange(VOL_CORRECT, 64, 191)
    assert reloaded.raw_frame_bytes("F0001") == scenario.f1_header_compact_a
    replayed = reloaded.replay_message("F0001")
    assert replayed["method"] == "appendCapture"
    assert replayed["seqid"] == 7
    assert replayed["fields"]["record"]["site"] == "A"
    assert reloaded.replay_message("F0002")["method"] == "markSwitch"

    # The withdrawn manifest reproduces the earlier evidence state.
    withdrawn_index = build_index(
        out / "handoff-withdrawn.json", idl=out / "frame_collection.thrift")
    withdrawn_manifest = out / "index-withdrawn.json"
    withdrawn_index.save(withdrawn_manifest)
    reloaded_withdrawn = FrameIndex.load(
        withdrawn_manifest, idl=out / "frame_collection.thrift")
    assert [r.status for r in reloaded_withdrawn.frames] == [
        "gap", "gap", "ok"]
    assert reloaded_withdrawn.replay_message("F0003")["fields"][
        "notice"]["site"] == "B"

    # In-process CLI query entry.
    cli_main(["query", "--index", str(manifest), "--frame", "F0001"])
    report = json.loads(capsys.readouterr().out)
    assert report["frame_id"] == "F0001"
    assert report["frame_range"]["volume_id"] == VOL_CORRECT
    assert report["ranges"]["wire_payload"]["length"] == 89

    cli_main(["query", "--handoff", str(out / "handoff.json"),
              "--idl", str(out / "frame_collection.thrift"), "--site", "B"])
    reports = json.loads(capsys.readouterr().out)
    if isinstance(reports, dict):
        reports = [reports]  # the CLI unwraps a single match
    assert [r["frame_id"] for r in reports] == ["F0003"]


def test_root_shim_cli_runs_against_generated_manifest(scenario, tmp_path):
    out = Path(tmp_path) / "collection"
    write_scenario_files(scenario, out)
    index = build_index(out / "handoff.json", idl=out / "frame_collection.thrift")
    manifest = out / "index.json"
    index.save(manifest)
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "frame_index.py"),
         "query", "--index", str(manifest), "--frame", "F0002"],
        capture_output=True, text=True, env=env, cwd=str(REPO_ROOT),
        timeout=120)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["frame_id"] == "F0002"
    assert report["protocol"] == "framed-binary"
    assert report["frame_range"] == {
        "volume_id": VOL_CORRECT, "start": 191, "end": 273, "length": 82}
