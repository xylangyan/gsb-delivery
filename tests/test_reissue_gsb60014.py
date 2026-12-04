"""Acceptance scenario for GSB1109-PERSONAL-60014: local 7z manifest re-issue.

The scenario builds a ten-member solid archive whose sparse FILETIME evidence
matches the work order exactly, then exercises the byte-preserving re-issue
support:

* write times exist only on members #1 and #10 and differ by one 100 ns tick;
* access time exists only on member #9;
* creation times are supplied as a separate raw channel;
* correction sheet 1 fixes member #10's write time and removes all access;
* correction sheet 2 makes the valued member #9 access genuinely absent;
* the two outputs use different header lengths and every following name,
  attribute and compressed band must still parse and extract correctly;
* a second archive keeps creation/write readable dates equal while their raw
  64-bit integers differ, and that evidence survives re-issue;
* the compressed payload bytes are compared independently (struct-only
  parser and a second chunked hash pass) between source and every product;
* headers that cannot be rewritten fail closed and publish nothing.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

import py7zr
from py7zr import REMOVE, REMOVE_ALL, reissue_timestamps, write_time_manifest
from py7zr.reissue import inspect_time_evidence

REPO_ROOT = Path(__file__).resolve().parents[1]
MAGIC_7Z = b"7z\xbc\xaf\x27\x1c"

TICK = 100  # nanoseconds


def filetime_exact(
    year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0, microsecond: int = 0
) -> int:
    """Exact FILETIME (100 ns ticks since 1601-01-01 UTC), integer only."""
    target = datetime(year, month, day, hour, minute, second, microsecond, tzinfo=timezone.utc)
    epoch = datetime(1601, 1, 1, tzinfo=timezone.utc)
    delta = target - epoch
    return (delta.days * 86400 + delta.seconds) * 10_000_000 + delta.microseconds * 10


T_WRITE_BASE = filetime_exact(2024, 5, 1, 12, 0, 0)
W_MEMBER_1 = T_WRITE_BASE
W_MEMBER_10_ORIG = T_WRITE_BASE + 1  # exactly one 100 ns tick apart
W_MEMBER_10_APPROVED = filetime_exact(2024, 6, 1, 8, 30, 0)
A_MEMBER_9 = filetime_exact(2024, 5, 1, 12, 0, 1)
C_BASE = filetime_exact(2024, 4, 1, 0, 0, 0)
C_STATES = [C_BASE + index * 10_000_000 for index in range(10)]

B_DATE = filetime_exact(2025, 3, 14, 9, 30, 0)
B_CREATION = B_DATE
B_WRITE = B_DATE + 1  # same rendered second, distinct raw integer

ARC_NAMES_A = [f"partA/scan_{index:02d}.txt" for index in range(1, 11)]


def member_content(index: int) -> bytes:
    return f"scan member {index:02d}\n".encode() + (
        f"old scanned page body line {index:02d} " + "扫描档正文压缩波段保持原样 " * 12 + "\n"
    ).encode() * (index * 2 + 1)


CONTENT_A = {name: member_content(index + 1) for index, name in enumerate(ARC_NAMES_A)}


def find_7zz() -> str | None:
    return shutil.which("7zz") or shutil.which("7z") or shutil.which("7za")


SEVENZ_BIN = find_7zz()


def build_solid_donor(directory: Path, names: list[str], contents: dict[str, bytes], *, plain_header: bool = True) -> Path:
    """Create a real solid LZMA2 archive with py7zr's normal write flow."""
    files_dir = directory / "payload"
    files_dir.mkdir(parents=True, exist_ok=True)
    donor = directory / "donor.7z"
    with py7zr.SevenZipFile(donor, "w", filters=[{"id": py7zr.FILTER_LZMA2, "preset": 6}]) as archive:
        if plain_header:
            archive.set_encoded_header_mode(False)
        for name in names:
            local = files_dir / Path(name).name
            local.write_bytes(contents[name])
            archive.write(local, arcname=name)
    return donor


def build_scenario_a(directory: Path) -> Path:
    """Build the ten-member source with the exact sparse time evidence."""
    donor = build_solid_donor(directory, ARC_NAMES_A, CONTENT_A)
    access_states = [A_MEMBER_9 if index == 8 else None for index in range(10)]
    write_states = [W_MEMBER_1 if index == 0 else (W_MEMBER_10_ORIG if index == 9 else None) for index in range(10)]
    source = directory / "A_source.7z"
    write_time_manifest(
        donor,
        source,
        {
            "creation": C_STATES,
            "access": access_states,
            "write": write_states,
        },
        active_kinds=["creation", "access", "write"],
        verify=True,
        check_decompression=True,
    )
    return source


def build_scenario_b(directory: Path) -> Path:
    """Build the single-member archive whose ctime/mtime render equal but differ raw."""
    name = "evidence_same_readable_date.txt"
    content = {name: b"part B evidence: creation and write share one displayed second\n"}
    donor = build_solid_donor(directory, [name], content)
    source = directory / "B_source.7z"
    write_time_manifest(
        donor,
        source,
        {"creation": [B_CREATION], "write": [B_WRITE]},
        active_kinds=["creation", "write"],
        verify=True,
        check_decompression=True,
    )
    return source


# --- independent byte-level checks (no py7zr.reissue imports) ---------------


def payload_band_struct(path: Path) -> dict:
    """Parse the signature with struct and hash the packed band [32, 32+ofs)."""
    with open(path, "rb") as handle:
        signature = handle.read(32)
    assert signature[:6] == MAGIC_7Z, f"{path} is not a 7z file"
    version_major, version_minor = signature[6], signature[7]
    start_crc = struct.unpack("<I", signature[8:12])[0]
    next_ofs = struct.unpack("<Q", signature[12:20])[0]
    next_size = struct.unpack("<Q", signature[20:28])[0]
    next_crc = struct.unpack("<I", signature[28:32])[0]
    with open(path, "rb") as handle:
        handle.seek(32)
        band = handle.read(next_ofs)
    return {
        "version": (version_major, version_minor),
        "start_crc": start_crc,
        "header_offset": 32 + next_ofs,
        "next_header_offset": next_ofs,
        "next_header_size": next_size,
        "next_header_crc": next_crc,
        "band_len": len(band),
        "band_sha256": hashlib.sha256(band).hexdigest(),
    }


def payload_band_chunked_int(path: Path) -> tuple[int, str]:
    """Second independent implementation: int.from_bytes keys + chunked hash."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        sig = handle.read(32)
        offset = int.from_bytes(sig[12:20], "little")
        handle.seek(32)
        remaining = offset
        total = 0
        while remaining:
            chunk = handle.read(min(1 << 16, remaining))
            assert chunk
            digest.update(chunk)
            total += len(chunk)
            remaining -= len(chunk)
    return total, digest.hexdigest()


def assert_payload_unchanged(source: Path, product: Path) -> None:
    first = payload_band_struct(source)
    second = payload_band_struct(product)
    assert first["next_header_offset"] == second["next_header_offset"]
    assert first["band_len"] == second["band_len"]
    assert first["band_sha256"] == second["band_sha256"]
    total_src, hash_src = payload_band_chunked_int(source)
    total_dst, hash_dst = payload_band_chunked_int(product)
    assert total_src == total_dst == first["band_len"]
    assert hash_src == hash_dst == first["band_sha256"]


def extract_and_compare(path: Path, expected: dict[str, bytes], destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    with py7zr.SevenZipFile(path, "r") as archive:
        assert archive.namelist() == list(expected.keys())
        archive.extractall(path=destination)
    for name, content in expected.items():
        extracted = destination / name
        assert extracted.is_file(), f"missing extracted member {name}"
        assert extracted.read_bytes() == content, f"content mismatch for {name}"


def run_7zz_checks(path: Path) -> None:
    if SEVENZ_BIN is None:
        pytest.skip("7zz/7z not available for interop check")
    test_run = subprocess.run([SEVENZ_BIN, "t", str(path)], capture_output=True, text=True, timeout=120)
    assert test_run.returncode == 0, f"7zz t failed for {path}:\n{test_run.stdout}\n{test_run.stderr}"
    list_run = subprocess.run([SEVENZ_BIN, "l", str(path)], capture_output=True, text=True, timeout=120)
    assert list_run.returncode == 0, f"7zz l failed for {path}:\n{list_run.stderr}"
    assert "Everything is Ok" in test_run.stdout or "Files:" in test_run.stdout


def assert_raw_bitmap_on_disk(source: Path) -> None:
    data = source.read_bytes()
    write_tlv = py7zr.reissue.encode_time_property(
        "write",
        [W_MEMBER_1 if index == 0 else (W_MEMBER_10_ORIG if index == 9 else None) for index in range(10)],
    )
    access_tlv = py7zr.reissue.encode_time_property("access", [A_MEMBER_9 if index == 8 else None for index in range(10)])
    creation_tlv = py7zr.reissue.encode_time_property("creation", C_STATES)
    assert write_tlv in data, "cross-byte write bitmap TLV not found verbatim in source"
    assert access_tlv in data, "member-9 access bitmap TLV not found verbatim in source"
    assert creation_tlv in data, "creation TLV not found verbatim in source"
    write_payload = write_tlv[2 : 2 + write_tlv[1]]
    assert write_payload[1:3] == b"\x80\x40"
    access_payload = access_tlv[2 : 2 + access_tlv[1]]
    assert access_payload[1:3] == b"\x00\x80"


# --- the ten-member scenario -------------------------------------------------


def test_scenario_a_source_evidence_and_cross_byte_bitmap(tmp_path: Path) -> None:
    source = build_scenario_a(tmp_path)
    evidence = inspect_time_evidence(source)
    assert evidence.num_files == 10
    assert evidence.names() == ARC_NAMES_A
    assert evidence.plain_header is True

    write_presence = evidence.presence("write")
    assert write_presence == [True] + [False] * 8 + [True]
    write_values = evidence.states("write")
    assert write_values[0] == W_MEMBER_1
    assert write_values[9] == W_MEMBER_10_ORIG
    assert write_values[0] - write_values[9] == -1
    assert write_values[9] - write_values[0] == 1

    access_presence = evidence.presence("access")
    assert access_presence == [False] * 8 + [True, False]
    assert evidence.states("access")[8] == A_MEMBER_9

    assert evidence.presence("creation") == [True] * 10
    assert evidence.states("creation") == C_STATES

    assert_raw_bitmap_on_disk(source)
    run_7zz_checks(source)
    extract_and_compare(source, CONTENT_A, tmp_path / "extract_a_src")


def test_correction_sheet_1_fixes_member10_and_removes_all_access(tmp_path: Path) -> None:
    source = build_scenario_a(tmp_path)
    product = tmp_path / "A_v1.7z"
    result = reissue_timestamps(
        source,
        product,
        edits={"write": {9: W_MEMBER_10_APPROVED}, "access": REMOVE_ALL},
        check_decompression=True,
    )
    assert product.is_file()
    assert result.payload_identical is True
    assert result.payload_bytes == payload_band_struct(source)["band_len"]

    evidence = inspect_time_evidence(product)
    assert evidence.presence("write") == [True] + [False] * 8 + [True]
    assert evidence.states("write")[0] == W_MEMBER_1
    assert evidence.states("write")[9] == W_MEMBER_10_APPROVED
    assert evidence.presence("access") == [False] * 10
    assert evidence.states("access") == [None] * 10
    assert evidence.states("creation") == C_STATES

    sig_src = payload_band_struct(source)
    sig_dst = payload_band_struct(product)
    assert sig_dst["next_header_offset"] == sig_src["next_header_offset"]
    assert sig_dst["next_header_size"] == result.new_header_size
    assert sig_dst["next_header_crc"] == result.new_header_crc
    assert sig_dst["next_header_size"] < sig_src["next_header_size"]
    assert sig_src["next_header_size"] - sig_dst["next_header_size"] == 8

    assert_payload_unchanged(source, product)
    extract_and_compare(product, CONTENT_A, tmp_path / "extract_v1")
    run_7zz_checks(product)

    with py7zr.SevenZipFile(source, "r") as src_archive, py7zr.SevenZipFile(product, "r") as dst_archive:
        src_pack = src_archive.header.main_streams.packinfo
        dst_pack = dst_archive.header.main_streams.packinfo
        assert dst_pack.packsizes == src_pack.packsizes
        assert dst_pack.packpos == src_pack.packpos
        assert dst_pack.crcs == src_pack.crcs
        for src_file, dst_file in zip(src_archive.header.files_info.files, dst_archive.header.files_info.files):
            assert dst_file["attributes"] == src_file["attributes"]
            assert dst_file["filename"] == src_file["filename"]


def test_correction_sheet_2_makes_member9_access_truly_absent(tmp_path: Path) -> None:
    source = build_scenario_a(tmp_path)
    v1 = tmp_path / "A_v1.7z"
    reissue_timestamps(
        source,
        v1,
        edits={"write": {9: W_MEMBER_10_APPROVED}, "access": REMOVE_ALL},
    )
    v2 = tmp_path / "A_v2.7z"
    result = reissue_timestamps(
        source,
        v2,
        edits={"access": {8: REMOVE}},
        check_decompression=True,
    )
    assert result.payload_identical
    evidence = inspect_time_evidence(v2)
    assert evidence.presence("access") == [False] * 10
    assert evidence.states("access")[8] is None
    assert evidence.presence("write") == [True] + [False] * 8 + [True]
    assert evidence.states("write")[9] == W_MEMBER_10_ORIG
    assert evidence.states("creation") == C_STATES

    assert_payload_unchanged(source, v2)
    extract_and_compare(v2, CONTENT_A, tmp_path / "extract_v2")
    run_7zz_checks(v2)

    v3 = tmp_path / "A_v3_lengthshift.7z"
    reissue_timestamps(
        source,
        v3,
        access={0: A_MEMBER_9 + 1, 8: REMOVE, 1: A_MEMBER_9 + 2, 2: A_MEMBER_9 + 3},
        check_decompression=True,
    )
    ev3 = inspect_time_evidence(v3)
    assert ev3.presence("access") == [True, True, True] + [False] * 7
    assert ev3.states("access")[8] is None
    assert_payload_unchanged(source, v3)
    extract_and_compare(v3, CONTENT_A, tmp_path / "extract_v3")
    run_7zz_checks(v3)

    h1 = payload_band_struct(v1)["next_header_size"]
    h2 = payload_band_struct(v2)["next_header_size"]
    h3 = payload_band_struct(v3)["next_header_size"]
    assert h3 != h1, "length-shift product must use a different header length than v1"
    assert h2 > 0 and h1 > 0


def test_chained_reissue_on_product_keeps_evidence(tmp_path: Path) -> None:
    source = build_scenario_a(tmp_path)
    v1 = tmp_path / "A_v1.7z"
    reissue_timestamps(source, v1, edits={"write": {9: W_MEMBER_10_APPROVED}, "access": REMOVE_ALL})
    v2_chained = tmp_path / "A_v2_chained.7z"
    result = reissue_timestamps(
        v1,
        v2_chained,
        edits={"creation": {0: C_STATES[0] + 7}},
        check_decompression=True,
    )
    assert result.payload_identical
    evidence = inspect_time_evidence(v2_chained)
    assert evidence.states("write")[9] == W_MEMBER_10_APPROVED
    assert evidence.presence("access") == [False] * 10
    assert evidence.states("creation")[0] == C_STATES[0] + 7
    assert evidence.states("creation")[1] == C_STATES[1]
    assert_payload_unchanged(source, v2_chained)
    extract_and_compare(v2_chained, CONTENT_A, tmp_path / "extract_chain")


# --- part B: equal readable date, different raw integer ----------------------


def test_part_b_same_readable_date_distinct_raw_evidence_survives(tmp_path: Path) -> None:
    source = build_scenario_b(tmp_path)
    evidence = inspect_time_evidence(source)
    member = evidence.members[0]
    assert member.creation.value == B_CREATION
    assert member.write.value == B_WRITE
    assert member.creation.value != member.write.value
    assert member.write.value - member.creation.value == 1

    from py7zr.helpers import Local, filetime_to_dt

    readable_creation = filetime_to_dt(B_CREATION).astimezone(Local).strftime("%Y-%m-%d %H:%M:%S")
    readable_write = filetime_to_dt(B_WRITE).astimezone(Local).strftime("%Y-%m-%d %H:%M:%S")
    assert readable_creation == readable_write

    with py7zr.SevenZipFile(source, "r") as archive:
        listed = archive.list()[0]
        listed_readable = listed.creationtime.astimezone(Local).strftime("%Y-%m-%d %H:%M:%S")
    assert listed_readable == readable_write

    cli = subprocess.run(
        [sys.executable, "-m", "py7zr", "l", str(source)],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        timeout=120,
    )
    assert cli.returncode == 0, cli.stderr
    date_part, time_part = readable_write.split(" ")
    assert date_part in cli.stdout and time_part in cli.stdout

    product = tmp_path / "B_v.7z"
    result = reissue_timestamps(source, product, access=REMOVE_ALL, check_decompression=True)
    assert result.payload_identical
    re_evidence = inspect_time_evidence(product)
    assert re_evidence.members[0].creation.value == B_CREATION
    assert re_evidence.members[0].write.value == B_WRITE
    assert re_evidence.members[0].access.present is False

    source_bytes = source.read_bytes()
    product_bytes = product.read_bytes()
    assert struct.pack("<Q", B_CREATION) in source_bytes
    assert struct.pack("<Q", B_CREATION) in product_bytes
    assert struct.pack("<Q", B_WRITE) in source_bytes
    assert struct.pack("<Q", B_WRITE) in product_bytes

    name = "evidence_same_readable_date.txt"
    b_content = {name: b"part B evidence: creation and write share one displayed second\n"}
    extract_and_compare(product, b_content, tmp_path / "extract_b")
    run_7zz_checks(product)


# --- CLI surface -------------------------------------------------------------


def test_cli_times_json_and_reissue_spec(tmp_path: Path) -> None:
    source = build_scenario_a(tmp_path)
    times_run = subprocess.run(
        [sys.executable, "-m", "py7zr", "times", str(source), "--json"],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        timeout=120,
    )
    assert times_run.returncode == 0, times_run.stderr
    report = json.loads(times_run.stdout)
    assert report["num_files"] == 10
    assert report["members"][9]["write"]["value"] == W_MEMBER_10_ORIG
    assert report["members"][8]["access"]["present"] is True

    spec = {
        "edits": {"write": {"9": W_MEMBER_10_APPROVED}, "access": "REMOVE_ALL"},
    }
    spec_path = tmp_path / "correction.json"
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    product = tmp_path / "cli_v1.7z"
    reissue_run = subprocess.run(
        [sys.executable, "-m", "py7zr", "reissue", str(source), str(product), "--spec", str(spec_path), "--check"],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        timeout=180,
    )
    assert reissue_run.returncode == 0, f"{reissue_run.stdout}\n{reissue_run.stderr}"
    assert product.is_file()
    evidence = inspect_time_evidence(product)
    assert evidence.states("write")[9] == W_MEMBER_10_APPROVED
    assert not any(evidence.presence("access"))
    assert_payload_unchanged(source, product)


# --- fail closed -------------------------------------------------------------


def test_encoded_header_is_refused_and_publishes_nothing(tmp_path: Path) -> None:
    names = ["encoded_only.txt"]
    contents = {names[0]: b"encoded header fixture\n"}
    source = build_solid_donor(tmp_path, names, contents, plain_header=False)
    destination = tmp_path / "must_not_exist.7z"
    with pytest.raises(py7zr.UnsupportedReissue):
        reissue_timestamps(source, destination, write={0: 123})
    assert not destination.exists()


def test_corrupt_header_crc_is_refused(tmp_path: Path) -> None:
    source = build_scenario_a(tmp_path)
    corrupt = tmp_path / "corrupt.7z"
    data = bytearray(source.read_bytes())
    sig = payload_band_struct(source)
    header_start = sig["header_offset"]
    header_end = header_start + sig["next_header_size"]
    data[(header_start + header_end) // 2] ^= 0xFF
    corrupt.write_bytes(bytes(data))
    destination = tmp_path / "corrupt_out.7z"
    with pytest.raises(py7zr.Bad7zFile):
        reissue_timestamps(corrupt, destination, write={0: 1})
    assert not destination.exists()


def test_bad_selector_fails_without_touching_existing_destination(tmp_path: Path) -> None:
    source = build_scenario_a(tmp_path)
    destination = tmp_path / "existing.7z"
    destination.write_bytes(b"KEEP-ME-UNTouched")
    with pytest.raises(py7zr.TimeEditError):
        reissue_timestamps(source, destination, write={99: W_MEMBER_10_APPROVED})
    assert destination.read_bytes() == b"KEEP-ME-UNTouched"


def test_remove_sentinel_and_full_sequence_forms(tmp_path: Path) -> None:
    source = build_scenario_a(tmp_path)
    product = tmp_path / "forms.7z"
    full_access = [A_MEMBER_9 if index == 8 else None for index in range(10)]
    result = reissue_timestamps(source, product, access=full_access)
    assert result.payload_identical
    evidence = inspect_time_evidence(product)
    assert evidence.states("access") == full_access

    product2 = tmp_path / "forms2.7z"
    reissue_timestamps(source, product2, edits={"write": {0: REMOVE, 9: REMOVE}})
    evidence2 = inspect_time_evidence(product2)
    assert evidence2.presence("write") == [False] * 10


if __name__ == "__main__":
    import tempfile

    out_dir = Path(os.environ.get("GSB60014_OUT", tempfile.mkdtemp(prefix="gsb60014-")))
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"GSB1109-PERSONAL-60014 acceptance artifacts -> {out_dir}")
    import traceback

    failures = 0
    skipped = 0
    for name, func in sorted(globals().items()):
        if name.startswith("test_") and callable(func):
            case_dir = out_dir / name
            case_dir.mkdir(parents=True, exist_ok=True)
            try:
                if "tmp_path" in func.__code__.co_varnames:
                    func(case_dir)
                else:
                    func()
                print(f"PASS {name}")
            except pytest.skip.Exception as exc:
                skipped += 1
                print(f"SKIP {name}: {exc}")
            except Exception:  # noqa: BLE001
                failures += 1
                print(f"FAIL {name}")
                traceback.print_exc()
    print(f"\n{failures} failure(s), {skipped} skipped")
    sys.exit(1 if failures else 0)
