# ruff: noqa: ANN001, ANN201

from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pytest

from pypcd4 import PointCloud
from pypcd4.batch import (
    ARCHIVE,
    INSPECTION,
    BatchDelivery,
    LayoutSpec,
)
from pypcd4.pypcd4 import _compose_pc_data, _validate_metadata

FIELDS = ("x", "y", "z", "intensity", "rgb", "stamp", "_", "_")
SIZES = (4, 4, 4, 4, 4, 8, 4, 4)
TYPES = ("F", "F", "F", "F", "F", "U", "F", "F")
COUNTS = (1, 1, 1, 1, 1, 1, 1, 2)

OLD_LAYOUT = LayoutSpec(FIELDS, SIZES, TYPES, COUNTS)
NEW_LAYOUT = LayoutSpec(
    ("x", "y", "z", "intensity", "rgba", "stamp", "_", "_"),
    SIZES,
    ("F", "F", "F", "F", "U", "U", "F", "F"),
    COUNTS,
)


def make_frame(  # noqa: PLR0913
    rgb_words,
    stamps,
    viewpoint=(0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0),
    width=None,
    height=1,
    underscore_one=None,
    underscore_two=None,
):
    n = len(rgb_words)
    rgb = np.array([np.uint32(word).view(np.float32) for word in rgb_words], dtype=np.float32)
    intensity = np.array([np.nan] * n, dtype=np.float32)
    stamp = np.array(stamps, dtype=np.uint64)
    x = np.arange(n, dtype=np.float32)

    if underscore_one is None:
        underscore_one = np.arange(n, dtype=np.float32)
    if underscore_two is None:
        underscore_two = np.arange(n * 2, dtype=np.float32).reshape(n, 2)
    underscore_two = np.asarray(underscore_two, dtype=np.float32).reshape(-1)

    metadata = _validate_metadata(
        {
            "fields": FIELDS,
            "size": SIZES,
            "type": TYPES,
            "count": COUNTS,
            "width": n if width is None else width,
            "height": height,
            "points": n,
            "viewpoint": viewpoint,
        }
    )
    arrays = (
        x,
        x.copy(),
        x.copy(),
        intensity,
        rgb,
        stamp,
        np.asarray(underscore_one, dtype=np.float32),
        underscore_two[0::2],
        underscore_two[1::2],
    )
    return PointCloud(metadata, _compose_pc_data(arrays, metadata))


def first_frame():
    return make_frame(
        [0x3F800000],
        [np.uint64(11)],
        viewpoint=(0.1, 0.2, 0.3, 1.0, 0.0, 0.0, 0.0),
        underscore_one=[1.5],
        underscore_two=[[2.5, 3.5]],
    )


def second_frame():
    return make_frame(
        [0xFFC10203, 0xFFC10204],
        [np.uint64(9007199254740992), np.uint64(9007199254740993)],
        viewpoint=(0.4, 0.5, 0.6, 1.0, 0.0, 0.0, 0.0),
        width=2,
        underscore_one=[4.5, 5.5],
        underscore_two=[[6.5, 7.5], [8.5, 9.5]],
    )


def underscore_columns(pc):
    values = []
    expanded = pc.fields
    cursor = 0
    for name, count in zip(pc.metadata.fields, pc.metadata.count):
        if name == "_" or name.startswith("#$%&~~"):
            for component in range(count):
                values.append(pc.pc_data[expanded[cursor + component]].tolist())
        cursor += count
    return sorted(values)


def open_batch(root):
    return BatchDelivery.open(root)


def test_first_continuation_freezes_old_layout_for_both_consumers():
    with TemporaryDirectory() as tmp:
        batch = BatchDelivery(Path(tmp) / "batch")
        outcome = batch.publish_frame(first_frame(), 1, OLD_LAYOUT)

        assert outcome.state == "published"
        inspection = batch.issue_manifest(INSPECTION)
        archive = batch.issue_manifest(ARCHIVE)

        assert inspection.frame_indices == (1,)
        assert archive.frame_indices == (1,)
        assert inspection.layout.fields[4] == "rgb"

        whole = inspection.read_all()
        assert whole.metadata.data == "ascii"
        assert hex(int(whole.pc_data["rgb"].view(np.uint32)[0])) == "0x3f800000"

        frames = inspection.read_frames()
        assert len(frames) == 1
        assert frames[0].metadata.viewpoint == (0.1, 0.2, 0.3, 1.0, 0.0, 0.0, 0.0)
        assert frames[0].metadata.width == 1
        assert frames[0].metadata.height == 1

        archive_frames = archive.read_frames()
        assert len(archive_frames) == 1
        assert archive_frames[0].metadata.data == "binary"
        assert hex(int(archive_frames[0].pc_data["rgb"].view(np.uint32)[0])) == "0x3f800000"
        assert archive_frames[0].metadata.fields[:6] == (
            "x",
            "y",
            "z",
            "intensity",
            "rgb",
            "stamp",
        )


def test_second_continuation_reads_both_frames_under_licensed_layout():
    with TemporaryDirectory() as tmp:
        batch = BatchDelivery(Path(tmp) / "batch")
        batch.publish_frame(first_frame(), 1, OLD_LAYOUT)
        first_archive = batch.issue_manifest(ARCHIVE)
        first_archive_path = Path(tmp) / "batch" / first_archive._record["frame_files"]["1"]
        first_archive_bytes = first_archive_path.read_bytes()
        old_inspection_id = batch.issue_manifest(INSPECTION).manifest_id

        outcome = batch.publish_frame(second_frame(), 2, NEW_LAYOUT)
        assert outcome.state == "published"

        inspection = batch.issue_manifest(INSPECTION)
        archive = batch.issue_manifest(ARCHIVE)
        assert inspection.manifest_id != old_inspection_id
        assert inspection.layout.fields[4] == "rgba"
        assert inspection.frame_indices == (1, 2)

        frame_one, frame_two = inspection.read_frames()

        # First frame keeps its original color word through the U4 layout.
        assert hex(int(frame_one.pc_data["rgba"][0])) == "0x3f800000"

        # Second frame: identical alpha, distinct blue bytes, missing intensity.
        words = frame_two.pc_data["rgba"]
        assert ((words >> 24) & 0xFF).tolist() == [255, 255]
        assert (words & 0xFF).tolist() == [0x03, 0x04]
        assert np.isnan(frame_two.pc_data["intensity"]).all()

        # The two adjacent stamps round-trip with a difference of exactly one.
        stamps = frame_two.pc_data["stamp"]
        assert int(stamps[1]) - int(stamps[0]) == 1

        # Point order, grid shape, viewpoint and the two underscore fields survive.
        assert frame_two.pc_data["x"].tolist() == [0.0, 1.0]
        assert frame_two.metadata.width == 2
        assert frame_two.metadata.height == 1
        assert frame_two.metadata.viewpoint == (0.4, 0.5, 0.6, 1.0, 0.0, 0.0, 0.0)
        assert underscore_columns(frame_two) == underscore_columns(second_frame())

        # The archive keeps referencing the already-registered first binary.
        archive_frames = archive.read_frames()
        assert len(archive_frames) == 2
        assert archive._record["frame_files"]["1"] == first_archive._record["frame_files"]["1"]
        assert first_archive_path.read_bytes() == first_archive_bytes
        assert (
            int(archive_frames[1].pc_data["stamp"][1]) - int(archive_frames[1].pc_data["stamp"][0])
            == 1
        )
        assert archive_frames[1].metadata.viewpoint == (
            0.4,
            0.5,
            0.6,
            1.0,
            0.0,
            0.0,
            0.0,
        )
        # The archive binary keeps every source field, including both
        # underscore fields (the second one with two components).
        source = second_frame()
        assert archive_frames[1].metadata.count == source.metadata.count
        assert archive_frames[1].metadata.size == source.metadata.size
        assert archive_frames[1].metadata.type == source.metadata.type
        assert underscore_columns(archive_frames[1]) == underscore_columns(source)
        assert int(archive_frames[1].pc_data["x"][0]) == 0
        assert int(archive_frames[1].pc_data["x"][1]) == 1


def test_old_manifest_keeps_old_layout_and_first_frame_only():
    with TemporaryDirectory() as tmp:
        batch = BatchDelivery(Path(tmp) / "batch")
        batch.publish_frame(first_frame(), 1, OLD_LAYOUT)
        old_id = batch.issue_manifest(INSPECTION).manifest_id

        batch.publish_frame(second_frame(), 2, NEW_LAYOUT)

        old_manifest = batch.open_manifest(old_id)
        assert old_manifest.frame_indices == (1,)
        assert old_manifest.layout.fields[4] == "rgb"
        frames = old_manifest.read_frames()
        assert len(frames) == 1
        assert hex(int(frames[0].pc_data["rgb"].view(np.uint32)[0])) == "0x3f800000"


def test_reopening_same_manifest_returns_identical_bytes():
    with TemporaryDirectory() as tmp:
        root = Path(tmp) / "batch"
        batch = BatchDelivery(root)
        batch.publish_frame(first_frame(), 1, OLD_LAYOUT)
        batch.publish_frame(second_frame(), 2, NEW_LAYOUT)
        manifest_id = batch.issue_manifest(INSPECTION).manifest_id

        reopened = open_batch(root).open_manifest(manifest_id)
        assert (
            reopened.read_all().pc_data.tobytes()
            == batch.open_manifest(manifest_id).read_all().pc_data.tobytes()
        )
        assert reopened.frame_indices == (1, 2)


def test_staged_continuation_stays_hidden_until_resend():
    with TemporaryDirectory() as tmp:
        root = Path(tmp) / "batch"
        batch = BatchDelivery(root)
        batch.publish_frame(first_frame(), 1, OLD_LAYOUT)

        outcome = batch.stage_frame(second_frame(), 2, NEW_LAYOUT)
        assert outcome.state == "staged"
        assert len(list((root / "staging").iterdir())) == 2

        # Both consumers still draw the old batch while the continuation is staged.
        assert batch.issue_manifest(INSPECTION).frame_indices == (1,)
        assert batch.issue_manifest(ARCHIVE).frame_indices == (1,)

        # Reopen, query first, then re-send the same continuation.
        reopened = open_batch(root)
        assert reopened.query_submission(2).state == "staged"
        staged_manifest_id = outcome.inspection_manifest_id
        resent = reopened.resend(2)
        assert resent.state == "published"
        assert not any((root / "staging").iterdir())

        # The staged manifest id, reopened after the resend, now points at the
        # released inspection file and reads the whole two-frame batch.
        released = reopened.open_manifest(staged_manifest_id)
        assert released.state == "published"
        assert released.frame_indices == (1, 2)
        assert len(released.read_all().pc_data) == 3

        assert reopened.issue_manifest(INSPECTION).frame_indices == (1, 2)
        assert reopened.issue_manifest(ARCHIVE).frame_indices == (1, 2)
        # The second frame exists exactly once.
        assert [frame["frame_index"] for frame in reopened._state["frames"]] == [1, 2]


def test_published_continuation_resend_is_idempotent():
    with TemporaryDirectory() as tmp:
        root = Path(tmp) / "batch"
        batch = BatchDelivery(root)
        batch.publish_frame(first_frame(), 1, OLD_LAYOUT)
        published = batch.publish_frame(second_frame(), 2, NEW_LAYOUT)

        reopened = open_batch(root)
        assert reopened.query_submission(2).state == "published"
        resent = reopened.resend(2)
        assert resent.state == "published"
        assert resent.inspection_manifest_id == published.inspection_manifest_id
        assert resent.archive_manifest_id == published.archive_manifest_id
        assert [frame["frame_index"] for frame in reopened._state["frames"]] == [1, 2]

        # A late receipt for the old manifest id still confirms its original batch.
        old_id = reopened._state["manifests"][INSPECTION][0]["manifest_id"]
        late = reopened.acknowledge(old_id)
        assert late.frame_indices == (1,)
        assert late.layout.fields[4] == "rgb"


def test_continuation_without_layout_license_stays_pending():
    with TemporaryDirectory() as tmp:
        batch = BatchDelivery(Path(tmp) / "batch")
        batch.publish_frame(first_frame(), 1, OLD_LAYOUT)

        outcome = batch.publish_frame(second_frame(), 2, None)
        assert outcome.state == "pending"
        assert batch.issue_manifest(INSPECTION).frame_indices == (1,)
        assert batch.issue_manifest(ARCHIVE).frame_indices == (1,)
        assert len(batch._state["frames"]) == 1

        # The same continuation id can be retried once the license exists.
        fixed = batch.publish_frame(second_frame(), 2, NEW_LAYOUT)
        assert fixed.state == "published"
        assert batch.issue_manifest(INSPECTION).frame_indices == (1, 2)
        assert [frame["frame_index"] for frame in batch._state["frames"]] == [1, 2]


def test_continuation_without_first_archive_binary_stays_pending():
    with TemporaryDirectory() as tmp:
        root = Path(tmp) / "batch"
        batch = BatchDelivery(root)
        batch.publish_frame(first_frame(), 1, OLD_LAYOUT)
        first_archive = root / batch.issue_manifest(ARCHIVE)._record["frame_files"]["1"]
        first_archive.unlink()

        outcome = batch.publish_frame(second_frame(), 2, NEW_LAYOUT)
        assert outcome.state == "pending"
        assert batch.issue_manifest(INSPECTION).frame_indices == (1,)
        assert batch.issue_manifest(ARCHIVE).frame_indices == (1,)
        assert len(batch._state["frames"]) == 1


def test_unexpected_continuation_id_is_rejected():
    with TemporaryDirectory() as tmp:
        batch = BatchDelivery(Path(tmp) / "batch")
        batch.publish_frame(first_frame(), 1, OLD_LAYOUT)
        with pytest.raises(ValueError):
            batch.publish_frame(second_frame(), 3, NEW_LAYOUT)


def test_licensed_layout_only_allows_rgb_to_rgba_replacement():
    with TemporaryDirectory() as tmp:
        batch = BatchDelivery(Path(tmp) / "batch")
        batch.publish_frame(first_frame(), 1, OLD_LAYOUT)

        bad_layout = LayoutSpec(
            ("x", "y", "z", "intensity", "rgba", "stamp", "_", "_"),
            SIZES,
            ("F", "F", "F", "F", "I", "U", "F", "F"),
            COUNTS,
        )
        outcome = batch.publish_frame(second_frame(), 2, bad_layout)
        assert outcome.state == "pending"
        assert batch.issue_manifest(INSPECTION).frame_indices == (1,)


def test_archive_manifest_cannot_be_read_as_single_cloud():
    with TemporaryDirectory() as tmp:
        batch = BatchDelivery(Path(tmp) / "batch")
        batch.publish_frame(first_frame(), 1, OLD_LAYOUT)
        with pytest.raises(ValueError):
            batch.issue_manifest(ARCHIVE).read_all()
