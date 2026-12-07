#! /usr/bin/python3
# -*- coding: utf-8 -*-

"""
Tests for the per-chunk integrity receipt of v1 offline copies.

The volume under test uses 16 KiB pieces and five manifest entries:

- ``A``    12 KiB of real zero bytes, only available as a candidate
           carrying extra trailing bytes beyond the declared length.
- ``B``    8 KiB, unaligned: its first and last 4 KiB reach into the
           two neighboring chunks.  Up to three backup candidates exist.
- ``.pad`` 4 KiB declared padding (attr=p), never present on disk.
- ``C``    12 KiB of regular content on disk.
- ``Z``    4 KiB of real zero bytes on disk.

Resulting chunk layout (16 KiB pieces)::

    chunk 0: A[0:12K]  + B[0:4K]
    chunk 1: B[4K:8K]  + .pad[0:4K] + C[0:8K]
    chunk 2: C[8K:12K] + Z[0:4K]
"""

import os
import sys
import json
from hashlib import sha1

import pyben
import pytest

from torrentfile.cli import main_script as main
from torrentfile.receipt import ReceiptChecker

KIB = 1024
PIECE = 16 * KIB
PADLEN = 4 * KIB

A_DATA = bytes(12 * KIB)
B_DATA = bytes(((i * 31 + 7) % 251) + 1 for i in range(8 * KIB))
C_DATA = bytes(((i * 17 + 3) % 253) + 1 for i in range(12 * KIB))
Z_DATA = bytes(4 * KIB)


def flip(data):
    """
    Return bytes guaranteed to differ from the input.
    """
    return bytes(byte ^ 0xFF for byte in data)


def build_volume(tmp_path, with_z=True):
    """
    Create the signed manifest and the on-disk copy layout.

    Returns
    -------
    dict
        paths and manifest content needed by the tests
    """
    files = [
        {"length": len(A_DATA), "path": ["A"]},
        {"length": len(B_DATA), "path": ["B"]},
        {"length": PADLEN, "path": [".pad", str(PADLEN)], "attr": "p"},
        {"length": len(C_DATA), "path": ["C"]},
        {"length": len(Z_DATA), "path": ["Z"]},
    ]
    stream = A_DATA + B_DATA + bytes(PADLEN) + C_DATA + Z_DATA
    pieces = b"".join(
        sha1(stream[i:i + PIECE]).digest()  # nosec
        for i in range(0, len(stream), PIECE))
    info = {
        "name": "vol",
        "piece length": PIECE,
        "files": files,
        "pieces": pieces,
    }
    meta = {
        "announce": "https://example.com/announce",
        "creation date": 1,
        "info": info,
    }
    metafile = tmp_path / "vol.torrent"
    pyben.dump(meta, str(metafile))

    vol = tmp_path / "vol"
    vol.mkdir()
    (vol / "C").write_bytes(C_DATA)
    if with_z:
        (vol / "Z").write_bytes(Z_DATA)

    backups = tmp_path / "backups"
    backups.mkdir()
    # A is only available as a candidate with extra trailing bytes.
    (backups / "A_long").write_bytes(A_DATA + b"trailing-junk-bytes")
    # B candidate 1: first half correct, second half wrong.
    (backups / "B1").write_bytes(B_DATA[:4 * KIB] + flip(B_DATA[4 * KIB:]))
    # B candidate 2: only the second half correct.
    (backups / "B2").write_bytes(flip(B_DATA[:4 * KIB]) + B_DATA[4 * KIB:])
    # B candidate 3: fully correct.
    (backups / "B3").write_bytes(B_DATA)

    return {
        "metafile": str(metafile),
        "content": str(tmp_path),
        "vol": vol,
        "backups": backups,
    }


def candidates(volume, *names):
    """
    Build a candidates mapping for A and B from backup file names.
    """
    mapping = {"A": [str(volume["backups"] / "A_long")]}
    b_candidates = [str(volume["backups"] / name) for name in names]
    if b_candidates:
        mapping["B"] = b_candidates
    return mapping


def chunk_by_index(receipt, index):
    """
    Fetch one chunk from a receipt.
    """
    return receipt["chunks"][index]


def file_by_path(receipt, path):
    """
    Fetch one file record from a receipt.
    """
    return next(f for f in receipt["files"] if f["path"] == path)


def test_each_chunk_passes_but_no_single_b_copy(tmp_path):
    """
    Adjacent chunks match different B candidates, yet B has no usable
    copy: candidate 1 only covers chunk 0, candidate 2 only chunk 1.
    """
    volume = build_volume(tmp_path)
    checker = ReceiptChecker(volume["metafile"], volume["content"],
                             candidates=candidates(volume, "B1", "B2"))
    receipt = checker.results()

    assert [c["status"] for c in receipt["chunks"]] == ["verified"] * 3

    chunk0 = chunk_by_index(receipt, 0)
    assert [s["file"] for s in chunk0["segments"]] == ["A", "B"]
    assert chunk0["segments"][0]["source"].endswith("A_long")
    assert chunk0["segments"][1]["source"].endswith("B1")

    chunk1 = chunk_by_index(receipt, 1)
    assert [s["file"] for s in chunk1["segments"]] == ["B", ".pad/4096", "C"]
    assert chunk1["segments"][0]["source"].endswith("B2")

    b_record = file_by_path(receipt, "B")
    assert b_record["status"] == "unresolvable"
    assert b_record["source"] is None
    assert "no single candidate" in b_record["reason"]
    coverage = {os.path.basename(c["path"]): c["chunks"]
                for c in b_record["candidates"]}
    assert coverage == {"B1": [0], "B2": [1]}

    assert receipt["complete"] is False


def test_third_candidate_makes_volume_complete(tmp_path):
    """
    With a fully correct third candidate the whole volume verifies and
    every segment reports its actual source.
    """
    volume = build_volume(tmp_path)
    checker = ReceiptChecker(
        volume["metafile"], volume["content"],
        candidates=candidates(volume, "B1", "B2", "B3"))
    receipt = checker.results()

    assert receipt["complete"] is True
    assert [c["status"] for c in receipt["chunks"]] == ["verified"] * 3
    for chunk in receipt["chunks"]:
        assert chunk["actual"] == chunk["expected"]

    b_record = file_by_path(receipt, "B")
    assert b_record["status"] == "ok"
    assert b_record["source"].endswith("B3")

    chunk0, chunk1, chunk2 = receipt["chunks"]

    # A resolves to the longer candidate; trailing junk is ignored and
    # downstream chunk boundaries do not shift.
    a_record = file_by_path(receipt, "A")
    assert a_record["status"] == "ok"
    assert a_record["source"].endswith("A_long")
    assert chunk0["segments"][0]["kind"] == "real-bytes"
    assert chunk0["segments"][0]["length"] == 12 * KIB
    assert chunk0["segments"][1]["file_offset"] == 0

    # Both halves of B now come from the same copy.
    assert chunk0["segments"][1]["source"].endswith("B3")
    assert chunk1["segments"][0]["source"].endswith("B3")

    # Declared padding verifies as zeros without any on-disk file.
    pad_segment = chunk1["segments"][1]
    assert pad_segment["kind"] == "declared-padding"
    assert pad_segment["source"] is None
    assert pad_segment["status"] == "verified"
    assert not (volume["vol"] / ".pad").exists()
    pad_record = file_by_path(receipt, ".pad/4096")
    assert pad_record["status"] == "pad"

    # Real zero bytes of a regular file still verify as real bytes.
    z_segment = chunk2["segments"][1]
    assert z_segment["file"] == "Z"
    assert z_segment["kind"] == "real-bytes"
    assert z_segment["source"] == str(volume["vol"] / "Z")
    assert z_segment["status"] == "verified"

    # Actual source of every segment is recorded.
    sources = {
        (c["index"], s["file"]): s["source"]
        for c in receipt["chunks"]
        for s in c["segments"]
    }
    assert sources[(0, "A")].endswith("A_long")
    assert sources[(0, "B")].endswith("B3")
    assert sources[(1, "B")].endswith("B3")
    assert sources[(1, ".pad/4096")] is None
    assert sources[(1, "C")] == str(volume["vol"] / "C")
    assert sources[(2, "C")] == str(volume["vol"] / "C")
    assert sources[(2, "Z")] == str(volume["vol"] / "Z")


def test_full_length_bytes_with_wrong_digest(tmp_path):
    """
    With only candidate 1 (second half wrong) chunk 1 has complete
    bytes but a different digest.
    """
    volume = build_volume(tmp_path)
    checker = ReceiptChecker(volume["metafile"], volume["content"],
                             candidates=candidates(volume, "B1"))
    receipt = checker.results()

    statuses = [c["status"] for c in receipt["chunks"]]
    assert statuses == ["verified", "digest-mismatch", "verified"]

    chunk1 = chunk_by_index(receipt, 1)
    assert chunk1["actual"] is not None
    assert chunk1["actual"] != chunk1["expected"]
    assert all(s["status"] == "present-unverified" or
               s["kind"] == "declared-padding"
               for s in chunk1["segments"])

    assert file_by_path(receipt, "B")["status"] == "unresolvable"
    assert receipt["complete"] is False


def test_missing_regular_file_is_not_zero_filled(tmp_path):
    """
    A missing regular file is reported as missing even though its
    declared content is all zeros and zero-padding would match.
    """
    volume = build_volume(tmp_path, with_z=False)
    checker = ReceiptChecker(volume["metafile"], volume["content"],
                             candidates=candidates(volume, "B3"))
    receipt = checker.results()

    chunk2 = chunk_by_index(receipt, 2)
    assert chunk2["status"] == "missing"
    assert chunk2["actual"] is None
    z_segment = chunk2["segments"][1]
    assert z_segment["file"] == "Z"
    assert z_segment["kind"] == "real-bytes"
    assert z_segment["source"] is None
    assert z_segment["status"] == "missing"

    assert file_by_path(receipt, "Z")["status"] == "missing"
    assert receipt["complete"] is False


def test_short_candidate_cannot_stand_in(tmp_path):
    """
    A candidate shorter than the declared length never qualifies.
    """
    volume = build_volume(tmp_path)
    short = volume["backups"] / "B_short"
    short.write_bytes(B_DATA[:4 * KIB])
    checker = ReceiptChecker(
        volume["metafile"], volume["content"],
        candidates={
            "A": [str(volume["backups"] / "A_long")],
            "B": [str(short), str(volume["backups"] / "B3")],
        })
    receipt = checker.results()
    b_record = file_by_path(receipt, "B")
    assert b_record["status"] == "ok"
    assert b_record["source"].endswith("B3")
    assert receipt["complete"] is True


def test_receipt_cli(tmp_path):
    """
    The receipt sub-command emits re-checkable JSON evidence.
    """
    volume = build_volume(tmp_path)
    candfile = tmp_path / "candidates.json"
    candfile.write_text(
        json.dumps({
            "A": ["backups/A_long"],
            "B": ["backups/B1", "backups/B2", "backups/B3"],
        }),
        encoding="utf-8",
    )
    outfile = tmp_path / "receipt.json"
    sys.argv = [
        "torrentfile", "receipt", volume["metafile"], volume["content"],
        "--candidates", str(candfile), "-o", str(outfile)
    ]
    result = main()
    assert result["complete"] is True

    evidence = json.loads(outfile.read_text(encoding="utf-8"))
    assert evidence["complete"] is True
    assert len(evidence["chunks"]) == 3
    b_record = next(f for f in evidence["files"] if f["path"] == "B")
    assert b_record["source"].endswith("B3")


def test_receipt_cli_incomplete_volume(tmp_path):
    """
    The CLI reports the missing single B copy for the whole volume.
    """
    volume = build_volume(tmp_path)
    candfile = tmp_path / "candidates.json"
    candfile.write_text(
        json.dumps({
            "A": ["backups/A_long"],
            "B": ["backups/B1", "backups/B2"],
        }),
        encoding="utf-8",
    )
    sys.argv = [
        "torrentfile", "receipt", volume["metafile"], volume["content"],
        "--candidates", str(candfile)
    ]
    result = main()
    assert result["complete"] is False
    b_record = next(f for f in result["files"] if f["path"] == "B")
    assert b_record["status"] == "unresolvable"
    assert [c["status"] for c in result["chunks"]] == ["verified"] * 3


def test_receipt_rejects_non_v1(tmp_path):
    """
    Only v1 manifests are accepted for receipts.
    """
    volume = build_volume(tmp_path)
    meta = pyben.load(volume["metafile"])
    meta["info"]["meta version"] = 2
    hybrid = tmp_path / "hybrid.torrent"
    pyben.dump(meta, str(hybrid))
    with pytest.raises(Exception):
        ReceiptChecker(str(hybrid), volume["content"])
