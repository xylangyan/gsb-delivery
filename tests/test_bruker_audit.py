"""Tests for nmrglue.fileio.bruker_audit.audit_pdata_window."""
import os
import random
from fractions import Fraction

import pytest

from nmrglue.fileio import bruker
from nmrglue.fileio.bruker_audit import audit_pdata_window


CELLS = [[100, 101], [101, 102], [102, 103], [103, 104]]


def write_int32(path, values, big=True):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    order = "big" if big else "little"
    with open(path, "wb") as f:
        for v in values:
            f.write(int(v).to_bytes(4, order, signed=True))


@pytest.fixture()
def archive(tmp_path):
    """Binary fixtures and manifests for the two-volume handover."""
    root = str(tmp_path)

    # volume A: zero-phase coarse spectrum, two 2rr samples over
    # [100, 102) and [102, 104) with means 5 and 9
    write_int32(os.path.join(root, "volA", "coarse", "2rr"), [5, 9])
    # volume A: staggered coarse spectrum, one approved 2rr sample over
    # [101, 103) with c=3/5, s=4/5 reading 1
    write_int32(os.path.join(root, "volA", "staggered", "2rr"), [1])
    # volume A: 90 degree phased fine spectrum, SI = 2 x 4, XDIM = 2 x 1,
    # columns stored from high to low shift; row 0 reads -7, -5, -3, -1
    # (row 1 holds unrelated junk)
    write_int32(os.path.join(root, "volA", "fine90", "2rr"),
                [-7, 70, -5, 50, -3, 30, -1, 10])
    # volume A: matching 2ri file; only the [103, 104) sample is approved,
    # raw big-endian int32 5 with NC_proc = 1 (decodes to 10)
    write_int32(os.path.join(root, "volA", "fine90", "2ri"),
                [5, 90, 91, 92, 93, 94, 95, 96])
    # zero-phase re-measurement listed as another acquisition
    write_int32(os.path.join(root, "volA", "repeat", "2rr"), [5])
    # zero-phase narrow spectrum approved as A's original acquisition
    write_int32(os.path.join(root, "volA", "narrow", "2rr"), [5])
    # volume B: reference-phase fine 2rr, cells read 1, 2, 3, 4
    write_int32(os.path.join(root, "volB", "fine", "2rr"), [1, 2, 3, 4])

    manifest_a = {
        "acquisition": "A",
        "dir": root,
        "cells": CELLS,
        "exports": [
            {"id": "a-coarse-2rr", "acquisition": "A", "component": "2rr",
             "file": "volA/coarse/2rr", "SI": [1, 2], "XDIM": [1, 2],
             "BYTORDP": 1, "DTYPP": 0, "NC_proc": 0, "blocks": [0],
             "samples": [
                 {"range": [100, 102], "column": 0, "c": 1, "s": 0},
                 {"range": [102, 104], "column": 1, "c": 1, "s": 0}]},
            {"id": "a-staggered-2rr", "acquisition": "A", "component": "2rr",
             "file": "volA/staggered/2rr", "SI": [1, 1], "XDIM": [1, 1],
             "BYTORDP": 1, "DTYPP": 0, "NC_proc": 0, "blocks": [0],
             "samples": [
                 {"range": [101, 103], "column": 0,
                  "c": "3/5", "s": "4/5"}]},
            {"id": "a-fine90-2rr", "acquisition": "A", "component": "2rr",
             "file": "volA/fine90/2rr", "SI": [2, 4], "XDIM": [2, 1],
             "BYTORDP": 1, "DTYPP": 0, "NC_proc": 0,
             "blocks": [0, 1, 2, 3],
             "samples": [
                 {"range": [103, 104], "column": 0, "c": 0, "s": 1},
                 {"range": [102, 103], "column": 1, "c": 0, "s": 1},
                 {"range": [101, 102], "column": 2, "c": 0, "s": 1},
                 {"range": [100, 101], "column": 3, "c": 0, "s": 1}]},
        ],
    }

    export_2ri = {"id": "a-fine90-2ri", "acquisition": "A",
                  "component": "2ri", "file": "volA/fine90/2ri",
                  "SI": [2, 4], "XDIM": [2, 1], "BYTORDP": 1, "DTYPP": 0,
                  "NC_proc": 1, "blocks": [0, 1, 2, 3],
                  "samples": [
                      {"range": [103, 104], "column": 0, "c": 0, "s": 1}]}
    export_repeat = {"id": "a-repeat-2rr", "acquisition": "A-repeat",
                     "component": "2rr", "file": "volA/repeat/2rr",
                     "SI": [1, 1], "XDIM": [1, 1], "BYTORDP": 1,
                     "DTYPP": 0, "NC_proc": 0, "blocks": [0],
                     "samples": [
                         {"range": [100, 101], "column": 0,
                          "c": 1, "s": 0}]}
    export_narrow = {"id": "a-narrow-2rr", "acquisition": "A",
                     "component": "2rr", "file": "volA/narrow/2rr",
                     "SI": [1, 1], "XDIM": [1, 1], "BYTORDP": 1,
                     "DTYPP": 0, "NC_proc": 0, "blocks": [0],
                     "samples": [
                         {"range": [100, 101], "column": 0,
                          "c": 1, "s": 0}]}

    manifest_b = {
        "acquisition": "B",
        "dir": root,
        "cells": CELLS,
        "exports": [
            {"id": "b-fine-2rr", "acquisition": "B", "component": "2rr",
             "file": "volB/fine/2rr", "SI": [1, 4], "XDIM": [1, 4],
             "BYTORDP": 1, "DTYPP": 0, "NC_proc": 0, "blocks": [0],
             "samples": [
                 {"range": [100, 101], "column": 0, "c": 1, "s": 0},
                 {"range": [101, 102], "column": 1, "c": 1, "s": 0},
                 {"range": [102, 103], "column": 2, "c": 1, "s": 0},
                 {"range": [103, 104], "column": 3, "c": 1, "s": 0}]},
        ],
    }

    return {"A": manifest_a, "B": manifest_b,
            "phase2": [export_2ri, export_repeat],
            "phase3": [export_narrow]}


def with_exports(manifest, extra):
    """Copy of a manifest with additional exports appended."""
    out = dict(manifest)
    out["exports"] = list(manifest["exports"]) + list(extra)
    return out


def shuffled(manifest, seed):
    """Copy of a manifest with exports and samples in another order."""
    rng = random.Random(seed)
    out = dict(manifest)
    exports = []
    for export in manifest["exports"]:
        export = dict(export)
        export["samples"] = list(export["samples"])
        rng.shuffle(export["samples"])
        exports.append(export)
    rng.shuffle(exports)
    out["exports"] = exports
    return out


def test_phase1_whole_window(archive):
    receipt = audit_pdata_window(archive["A"], archive["B"], 0, (100, 104))
    assert receipt["A"]["status"] == "determined"
    assert receipt["A"]["area"] == 28
    assert receipt["B"]["status"] == "determined"
    assert receipt["B"]["area"] == 10
    assert receipt["difference"] == {
        "status": "determined", "value": 18,
        "evidence": {"A": receipt["A"]["evidence"],
                     "B": receipt["B"]["evidence"]}}
    # the whole-window area of A rests on the two coarse samples alone
    assert {e["export"] for e in receipt["A"]["evidence"]} == {"a-coarse-2rr"}


def test_phase1_staggered_window(archive):
    receipt = audit_pdata_window(archive["A"], archive["B"], 0, (101, 103))
    assert receipt["A"]["status"] == "determined"
    assert receipt["A"]["area"] == 14
    assert receipt["B"]["area"] == 5
    assert receipt["difference"]["status"] == "determined"
    assert receipt["difference"]["value"] == 9
    # supported by the staggered coarse spectrum and the 90 degree fine
    # spectrum (its dispersion samples reach into the window)
    assert {e["export"] for e in receipt["A"]["evidence"]} == \
        {"a-staggered-2rr", "a-fine90-2rr"}


def test_phase1_narrow_window_undetermined(archive):
    receipt = audit_pdata_window(archive["A"], archive["B"], 0, (101, 102))
    assert receipt["A"]["status"] == "undetermined"
    assert "area" not in receipt["A"]
    assert receipt["B"]["status"] == "determined"
    assert receipt["B"]["area"] == 2
    assert receipt["difference"]["status"] == "undetermined"
    assert "value" not in receipt["difference"]


def test_phase2_narrow_window_resolved(archive):
    manifest_a = with_exports(archive["A"], archive["phase2"])
    receipt = audit_pdata_window(manifest_a, archive["B"], 0, (101, 102))
    assert receipt["A"]["status"] == "determined"
    assert receipt["A"]["area"] == 6
    assert receipt["B"]["area"] == 2
    assert receipt["difference"]["status"] == "determined"
    assert receipt["difference"]["value"] == 4
    # the receipt traces the out-of-window 2ri sample and both coarse
    # spectra (the re-measurement of another acquisition is skipped)
    evidence = receipt["A"]["evidence"]
    assert {e["export"] for e in evidence} == \
        {"a-fine90-2ri", "a-coarse-2rr", "a-staggered-2rr", "a-fine90-2rr"}
    sample_2ri = [e for e in evidence if e["export"] == "a-fine90-2ri"][0]
    assert sample_2ri["component"] == "2ri"
    assert sample_2ri["sample_range"] == [103, 104]
    assert sample_2ri["value"] == 10
    assert sample_2ri["block"] == 0
    assert sample_2ri["bytes"] == (0, 4)
    assert {"acquisition_mismatch"} == \
        {s["reason"] for s in receipt["A"]["skipped"]
         if s["export"] == "a-repeat-2rr"}


def test_phase2_whole_window_unchanged(archive):
    manifest_a = with_exports(archive["A"], archive["phase2"])
    receipt = audit_pdata_window(manifest_a, archive["B"], 0, (100, 104))
    assert receipt["A"]["area"] == 28
    assert receipt["B"]["area"] == 10
    assert receipt["difference"]["status"] == "determined"
    assert receipt["difference"]["value"] == 18


def test_phase3_narrow_window_conflict(archive):
    manifest_a = with_exports(archive["A"], archive["phase2"])
    manifest_a = with_exports(manifest_a, archive["phase3"])
    receipt = audit_pdata_window(manifest_a, archive["B"], 0, (101, 102))
    assert receipt["A"]["status"] == "conflict"
    assert set(receipt["A"]["values"]) == {Fraction(5), Fraction(6)}
    assert "area" not in receipt["A"]
    # the conflicting sources are identified: the newly approved narrow
    # spectrum appears on exactly one side of the contradiction
    sides = [{e["export"] for e in side}
             for side in receipt["A"]["conflicting"]]
    assert ("a-narrow-2rr" in sides[0]) != ("a-narrow-2rr" in sides[1])
    assert receipt["B"]["status"] == "determined"
    assert receipt["B"]["area"] == 2
    # the difference is withheld, not replaced by zero or an approximation
    assert receipt["difference"]["status"] == "conflict"
    assert "value" not in receipt["difference"]


def test_phase3_whole_window_conflict(archive):
    # with the contradictory narrow spectrum approved, the whole-window
    # total of A is derivable as both 28 and 29 and must be flagged
    manifest_a = with_exports(archive["A"], archive["phase2"])
    manifest_a = with_exports(manifest_a, archive["phase3"])
    receipt = audit_pdata_window(manifest_a, archive["B"], 0, (100, 104))
    assert receipt["A"]["status"] == "conflict"
    assert set(receipt["A"]["values"]) == {Fraction(28), Fraction(29)}
    assert receipt["B"]["area"] == 10
    assert receipt["difference"]["status"] == "conflict"


def test_manifest_order_irrelevant(archive):
    manifest_a = with_exports(archive["A"], archive["phase2"])
    manifest_a = with_exports(manifest_a, archive["phase3"])
    windows = [(100, 104), (101, 103), (101, 102)]
    for seed in range(5):
        ma = shuffled(manifest_a, seed)
        mb = shuffled(archive["B"], seed + 100)
        for window in windows:
            ref = audit_pdata_window(manifest_a, archive["B"], 0, window)
            got = audit_pdata_window(ma, mb, 0, window)
            for vol in ("A", "B"):
                assert got[vol]["status"] == ref[vol]["status"]
                if ref[vol]["status"] == "determined":
                    assert got[vol]["area"] == ref[vol]["area"]
                if ref[vol]["status"] == "conflict":
                    assert set(got[vol]["values"]) == set(ref[vol]["values"])
            assert got["difference"]["status"] == \
                ref["difference"]["status"]
            if ref["difference"]["status"] == "determined":
                assert got["difference"]["value"] == \
                    ref["difference"]["value"]


def test_narrow_window_matches_row_accounting(archive):
    # querying a narrow window directly agrees with the conclusions the
    # same manifest supports for the wider row windows
    manifest_a = with_exports(archive["A"], archive["phase2"])
    narrow = audit_pdata_window(manifest_a, archive["B"], 0, (101, 102))
    wide = audit_pdata_window(manifest_a, archive["B"], 0, (100, 104))
    assert narrow["A"]["status"] == wide["A"]["status"] == "determined"
    assert wide["A"]["area"] - narrow["A"]["area"] == 22
    assert wide["difference"]["value"] - narrow["difference"]["value"] == 14


def test_unreadable_block_gives_no_observation(archive):
    # point the 2ri export at a missing file: the narrow window falls
    # back to undetermined rather than borrowing the re-measurement
    manifest_a = with_exports(archive["A"], archive["phase2"])
    for export in manifest_a["exports"]:
        if export["id"] == "a-fine90-2ri":
            export["file"] = "volA/fine90/missing"
    receipt = audit_pdata_window(manifest_a, archive["B"], 0, (101, 102))
    assert receipt["A"]["status"] == "undetermined"
    assert receipt["difference"]["status"] == "undetermined"
    assert any(s["export"] == "a-fine90-2ri" and s["reason"] == "unreadable"
               for s in receipt["A"]["skipped"])


def test_window_must_align_with_cells(archive):
    with pytest.raises(ValueError):
        audit_pdata_window(archive["A"], archive["B"], 0, (100, 103.5))


def test_read_pdata_unchanged(tmp_path):
    # the regular reader keeps working as before
    write_int32(str(tmp_path / "1r"), [1, 2, 3, 4])
    dic, data = bruker.read_pdata(str(tmp_path), read_procs=False,
                                  read_acqus=False, scale_data=False,
                                  shape=(4,), submatrix_shape=(4,),
                                  big=True)
    assert list(data) == [1, 2, 3, 4]
