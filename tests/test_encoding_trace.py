# -*- coding: utf-8 -*-
"""Declared encodings, cross-block quotes, byte-defect traceability and CLI."""

import json
import os

import pytest

from note_swap import process_batch, locate_defect, verify_archive
from note_swap.ports import compare_block_sizes


UTF8_DEFECT_SOURCE = (
    "id,note,place,note\n".encode("utf-8")
    + "u1,设备备注A,车间,人工备注一\n".encode("utf-8")
    + b"u2,dev2,hall2,\xe4\xbd\xa0\xe5\xa5\xbd\n"
    + b"u3,dev3,hall3,bad\xffbyte\n"
    + b'u4,dev4,hall4,"lineA\nlineB"\n'
)

LATIN1_SOURCE = (
    b"id,note,place,note\n"
    b"l1,equip-note,Atelier,note-manuel caf\xe9\n"
    b"l2,dev2,Salle2, ?\n"
)


def test_utf8_volume_with_invalid_byte_defect_is_locatable_both_sides(tmp_path):
    source = tmp_path / "utf8.csv"
    source.write_bytes(UTF8_DEFECT_SOURCE)
    archive = str(tmp_path / "arch")
    report = process_batch(
        str(source), archive, encoding="utf-8", marker="?", block_size=4
    )
    assert report.status == "ready", report.blockers
    assert report.defect_total == 1

    defects = [json.loads(line) for line in open(os.path.join(archive, "defects.jsonl"), "rb")]
    assert defects[0]["kind"] == "invalid_declared_encoding_byte"
    assert defects[0]["bytes"] == "ff"
    assert defects[0]["role"] == "manual"
    assert defects[0]["mapped_output_offset"] is not None

    located = locate_defect(archive, "D000001")
    assert located["same_bytes_in_product"] is True
    assert located["source_reopen"]["exact_hex"] == "ff"
    assert located["product_reopen"]["exact_hex"] == "ff"

    product = open(os.path.join(archive, "swapped.csv"), "rb").read()
    assert b"bad\xffbyte" in product
    assert "设备备注A".encode("utf-8") in product
    assert b'lineA\nlineB' in product


def test_latin1_volume_preserves_bytes_and_space_marker(tmp_path):
    source = tmp_path / "latin1.csv"
    source.write_bytes(LATIN1_SOURCE)
    archive = str(tmp_path / "arch")
    report = process_batch(
        str(source), archive, encoding="latin-1", marker=" ?", block_size=6
    )
    assert report.status == "ready", report.blockers
    product = open(os.path.join(archive, "swapped.csv"), "rb").read()
    assert b"note-manuel caf\xe9" in product
    assert product.endswith(b"l2, ?,Salle2,dev2\n")
    manifest = json.load(open(os.path.join(archive, "manifest.json"), encoding="utf-8"))
    assert manifest["source"]["encoding"] == "latin-1"
    assert manifest["readback"]["ok"] is True


def test_block_size_consistency_on_encoding_fixtures(tmp_path):
    for name, data in (("utf8.csv", UTF8_DEFECT_SOURCE), ("latin1.csv", LATIN1_SOURCE)):
        path = tmp_path / name
        path.write_bytes(data)
        result = compare_block_sizes(str(path), block_sizes=(1, 2, 3, 7, 64, 4096))
        assert result["consistent"] is True, (name, result["mismatching_block_sizes"])


def test_verify_archive_command_reruns_reopen(tmp_path):
    source = tmp_path / "enc.csv"
    source.write_bytes(LATIN1_SOURCE)
    archive = str(tmp_path / "arch")
    process_batch(str(source), archive, encoding="latin-1", marker=" ?")
    readback = verify_archive(archive)
    assert readback["ok"] is True
    assert json.load(open(os.path.join(archive, "readback.json"), encoding="utf-8"))["ok"] is True


def test_parallel_ports_match_serial_on_encoding_fixture(tmp_path):
    source = tmp_path / "enc.csv"
    source.write_bytes(UTF8_DEFECT_SOURCE)
    serial = str(tmp_path / "s")
    parallel = str(tmp_path / "p")
    r1 = process_batch(str(source), serial, encoding="utf-8", marker="?", block_size=5)
    r2 = process_batch(str(source), parallel, encoding="utf-8", marker="?", block_size=5, parallel_ports=True)
    assert r1.status == r2.status == "ready"
    assert open(os.path.join(serial, "swapped.csv"), "rb").read() == open(
        os.path.join(parallel, "swapped.csv"), "rb").read()
