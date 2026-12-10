import json
import os
import shutil

import numpy as np
import pytest

import segyio
from segyio import diagnostics

from . import testdata


@pytest.fixture
def prestack(tmpdir):
    path = tmpdir / "small-ps.sgy"
    shutil.copy(str(testdata / "small-ps.sgy"), str(path))
    return str(path)


@pytest.fixture
def broken_offsets(tmpdir):
    """Two traces share (iline, xline, offset): geometry cannot be inferred."""
    path = tmpdir / "duplicate-offset.sgy"
    shutil.copy(str(testdata / "small-ps.sgy"), str(path))
    with segyio.open(str(path), "r+") as f:
        f.header[1] = {segyio.TraceField.offset: 1}
    return str(path)


def test_snapshot_is_json_roundtrippable(prestack, tmpdir):
    report = diagnostics.snapshot(prestack)
    text = json.dumps(report)
    assert json.loads(text)["format"] == diagnostics.FORMAT

    target = str(tmpdir / "snapshot.json")
    diagnostics.write_json(report, target)
    assert diagnostics.read_json(target) == report


def test_snapshot_does_not_modify_source(prestack):
    before = os.stat(prestack)
    digest_before = diagnostics.snapshot(prestack, samples=False)["source"]["sha256"]
    report = diagnostics.snapshot(prestack)
    after = os.stat(prestack)

    assert before.st_size == after.st_size
    assert before.st_mtime_ns == after.st_mtime_ns
    assert digest_before == report["source"]["sha256"]


def test_reinterpretation_is_runtime_only(prestack):
    inferred = diagnostics.snapshot(prestack)
    relabelled = diagnostics.snapshot(
        prestack,
        interpretation={
            "ilines": [4, 3, 2, 1],
            "xlines": [1, 2, 3],
            "offsets": [1, 2],
            "sorting": 2,
        },
    )
    assert relabelled["interpretation_applied"] == {"ok": True}

    diff = diagnostics.compare(inferred, relabelled)
    assert diff["summary"]["file_identical"]
    assert not diff["summary"]["file_changed"]
    assert diff["summary"]["runtime_only_changes"]
    assert 0 == diff["summary"]["sample_changes"]
    assert 0 == diff["summary"]["header_changes"]

    moved = diff["runtime_changes"]["geometry"]["moved_labels"]
    by_label = {x["label"]: x for x in moved}
    assert by_label["1, 1, 1"] == {"label": "1, 1, 1", "left": 0, "right": 18}


def test_header_edit_is_a_file_change(prestack):
    before = diagnostics.snapshot(prestack)
    with segyio.open(prestack, "r+") as f:
        # only one physical trace's header word changes
        f.header[4] = {segyio.TraceField.INLINE_3D: 77}

    after = diagnostics.snapshot(prestack)
    diff = diagnostics.compare(before, after)

    assert diff["summary"]["file_changed"]
    assert not diff["summary"]["file_identical"]
    assert 0 == diff["summary"]["sample_changes"]
    changed = diff["file_changes"]["headers"]
    assert [x for x in changed
            if x["trace"] == 4 and x["field"] == "INLINE_3D"] == [{
                "trace": 4,
                "field": "INLINE_3D",
                "left": 1,
                "right": 77,
            }]


def test_sample_write_is_a_file_change(prestack):
    before = diagnostics.snapshot(prestack)
    with segyio.open(prestack, "r+") as f:
        trace = np.array(f.trace[7])
        trace[0] += 1000
        f.trace[7] = trace

    after = diagnostics.snapshot(prestack)
    diff = diagnostics.compare(before, after)
    assert diff["summary"]["sample_changes"] == 1
    assert diff["file_changes"]["samples"][0]["trace"] == 7


def test_unusable_geometry_keeps_raw_evidence(broken_offsets):
    report = diagnostics.snapshot(broken_offsets)
    geometry = report["geometry"]

    assert not geometry["available"]
    assert geometry["reason"]
    assert report["tracecount"] == 24
    assert report["readable"]["traces"] == 24

    # the physical traces are still individually readable
    assert report["traces"][1]["offset"] == 1
    assert report["traces"][1]["samples_sha256"]

    # an explicit interpretation is rejected, and recorded as such
    with segyio.open(broken_offsets, strict=False) as f:
        f.interpret([1, 2, 3, 4], [1, 2, 3], [1, 2], sorting=2)
        report = diagnostics.snapshot(f)
    assert report["geometry"]["mismatch_traces"] == [1]


def test_geometry_mismatch_reports_wrong_projection(prestack):
    # Interpret xlines in reverse order while leaving headers untouched, so
    # every label now points at a trace carrying a different real xline.
    report = diagnostics.snapshot(
        prestack,
        interpretation={
            "ilines": [1, 2, 3, 4],
            "xlines": [3, 2, 1],
            "offsets": [1, 2],
            "sorting": 2,
        },
    )
    geometry = report["geometry"]
    assert geometry["available"]
    # the projection still covers every trace, but does not match headers
    assert geometry["mismatch_count"] > 0


def test_two_handles_see_different_projections(prestack):
    # One handle holds the old view; the other applies a new interpretation.
    left = segyio.open(prestack, "r")
    right = segyio.open(prestack, "r")
    try:
        left_line = segyio.tools.collect(left.iline[1])
        right.interpret([4, 3, 2, 1], [1, 2, 3], [1, 2], sorting=2)
        right_line = segyio.tools.collect(right.iline[1])

        # the stale handle still addresses trace 0 for label 1
        assert left_line[0, 0] == 101.009995
        # the reinterpreted handle addresses the physical trace carrying il=1
        assert right_line[0, 0] == 104.009995

        diff = diagnostics.compare(
            diagnostics.snapshot(left),
            diagnostics.snapshot(right),
        )
    finally:
        left.close()
        right.close()

    assert diff["summary"]["file_identical"]
    assert not diff["summary"]["file_changed"]
    assert diff["summary"]["runtime_only_changes"]
    assert 24 == len(diff["runtime_changes"]["geometry"]["moved_labels"])


def test_geometry_disappearing_is_a_runtime_difference(broken_offsets):
    with segyio.open(broken_offsets, strict=False) as f:
        f.interpret([1, 2, 3, 4], [1, 2, 3], [1, 2], sorting=2)
        mismatch = diagnostics.snapshot(f)

    # A handle without a usable label table must not compare as "zero
    # mismatches" against a handle that has a confirmed mismatch.
    fresh = diagnostics.snapshot(broken_offsets)
    diff = diagnostics.compare(mismatch, fresh)

    assert diff["runtime_changes"]["geometry"]["available"] == {
        "left": True,
        "right": False,
    }
    assert diff["runtime_changes"]["geometry"]["mismatch_traces"]["right"] is None


def test_copy_is_same_content_but_different_path(prestack, tmpdir):
    copy = str(tmpdir / "copy.sgy")
    shutil.copy(prestack, copy)

    diff = diagnostics.compare(
        diagnostics.snapshot(prestack),
        diagnostics.snapshot(copy),
    )
    assert diff["summary"]["file_identical"]
    assert not diff["summary"]["file_changed"]
    assert not diff["summary"]["same_path"]
    assert diff["file_changes"]["source_move"]["left"].endswith("small-ps.sgy")


def test_baseline_without_samples_is_not_a_sample_change(prestack):
    full = diagnostics.snapshot(prestack, samples=True)
    headers_only = diagnostics.snapshot(prestack, samples=False)
    diff = diagnostics.compare(headers_only, full)

    assert 0 == diff["summary"]["sample_changes"]
    assert not diff["summary"]["file_changed"]


def test_recheck_reads_file_again(prestack):
    baseline = diagnostics.snapshot(prestack)
    path = os.path.join(os.path.dirname(prestack), "baseline.json")
    diagnostics.write_json(baseline, path)

    diff = diagnostics.recheck(prestack, baseline)
    assert diff["summary"]["file_identical"]
    assert not diff["summary"]["runtime_only_changes"]


def test_cli_writes_diff(prestack, tmpdir, capsys):
    baseline = str(tmpdir / "baseline.json")
    diff = str(tmpdir / "diff.json")

    assert 0 == diagnostics.main([prestack, "--json", baseline, "--quiet"])
    assert 0 == diagnostics.main([
        prestack,
        "--ilines", "4,3,2,1",
        "--xlines", "1,2,3",
        "--offsets", "1,2",
        "--sorting", "iline",
        "--baseline", baseline,
        "--json", diff,
        "--quiet",
    ])

    written = diagnostics.read_json(diff)
    assert written["format"] == diagnostics.DIFF_FORMAT
    assert written["summary"]["runtime_only_changes"]
    assert not written["summary"]["file_changed"]
