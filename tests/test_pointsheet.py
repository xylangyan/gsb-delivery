# test_pointsheet.py

"""Unittests for point annotation volume publishing.

:Version: 2026.11.6

"""

import os
import zipfile

import numpy
import pytest

from roifile import (
    ROI_OPTIONS,
    ROI_TYPE,
    ImagejRoi,
    PublishError,
    PublishOrder,
    publish_pointsheet,
    verify_pointsheet,
)


def _point_roi(
    points: list[list[float]],
    name: str,
    *,
    options: ROI_OPTIONS | None = None,
    counters: list[tuple[int, int]] | None = None,
    position: int = 0,
    group: int = 0,
) -> ImagejRoi:
    """Return a POINT ROI with subpixel coordinates."""
    roi = ImagejRoi.frompoints(points, name=name, position=position)
    roi.roitype = ROI_TYPE.POINT
    roi.version = 229
    roi.group = group
    if options is not None:
        roi.options |= options
    if counters is not None:
        roi.counters = numpy.array([value for value, _ in counters], dtype=numpy.uint8)
        roi.counter_positions = numpy.array(
            [index for _, index in counters], dtype=numpy.uint32
        )
    return roi


def test_publish_combines_compatible_points(tmp_path: os.PathLike[str]) -> None:
    """Two compatible points publish as a single member."""
    filename = os.fspath(tmp_path / "volume.zip")
    order = PublishOrder(filename=filename, max_members=1, member_names=("A",))
    roi = _point_roi(
        [[10.25, 20.75], [30.5, 40.5]],
        "p1",
        counters=[(1, 10), (2, 11)],
    )
    report = publish_pointsheet([roi], order, position=3, group=7)

    assert report.members == ["A.roi"]
    assert report.created
    assert len(report.points) == 2

    restored = verify_pointsheet(filename)
    assert [(v.x, v.y) for v in restored] == [
        (10.25, 20.75),
        (30.5, 40.5),
    ]
    assert [v.integer for v in restored] == [(10, 21), (31, 41)]
    assert all(v.position == 3 for v in restored)
    assert all(v.group == 7 for v in restored)

    with zipfile.ZipFile(filename) as zf:
        roi2 = ImagejRoi.frombytes(zf.read("A.roi"))
    assert roi2.counters is not None
    assert roi2.counter_positions is not None
    assert roi2.counters.tolist() == [1, 2]
    assert roi2.counter_positions.tolist() == [10, 11]
    assert roi2.position == 3


def test_publish_requires_authorized_split(tmp_path: os.PathLike[str]) -> None:
    """Differing settings need an authorized split."""
    filename = os.fspath(tmp_path / "volume.zip")
    first = _point_roi([[1.2, 2.2], [3.4, 4.4]], "a")
    second = _point_roi([[5.6, 6.6], [7.8, 8.8]], "b", options=ROI_OPTIONS.SHOW_LABELS)
    order = PublishOrder(filename=filename, max_members=2, member_names=("A", "B"))

    with pytest.raises(PublishError, match="unauthorized split") as excinfo:
        publish_pointsheet([first, second], order, position=2)
    assert [point.key for point in excinfo.value.points] == ["a:1", "b:0"]
    assert not os.path.exists(filename)

    allowed = PublishOrder(
        filename=filename,
        max_members=2,
        member_names=("A", "B"),
        allowed_splits=(("a:1", "b:0"),),
    )
    report = publish_pointsheet([first, second], allowed, position=2)
    assert report.members == ["A.roi", "B.roi"]
    assert len(verify_pointsheet(filename)) == 4


def test_publish_rejects_out_of_range_points(
    tmp_path: os.PathLike[str],
) -> None:
    """Points outside the older viewer range are reported, not written."""
    filename = os.fspath(tmp_path / "volume.zip")
    order = PublishOrder(
        filename=filename, max_int_coord=100, max_members=1, member_names=("A",)
    )
    roi = _point_roi([[500.5, 500.5], [20.25, 20.25]], "far")

    with pytest.raises(PublishError, match="coordinate range") as excinfo:
        publish_pointsheet([roi], order, position=2)

    affected = excinfo.value.points
    assert [point.key for point in affected] == ["far:0"]
    assert affected[0].integer == (501, 501)
    assert "x=500.5" in affected[0].signature
    assert not os.path.exists(filename)


def test_publish_rejects_out_of_range_position(
    tmp_path: os.PathLike[str],
) -> None:
    """Illegal stack positions leave the volume untouched."""
    filename = os.fspath(tmp_path / "volume.zip")
    order = PublishOrder(
        filename=filename, max_position=4, max_members=1, member_names=("A",)
    )
    roi = _point_roi([[1.2, 2.2]], "p")

    with pytest.raises(PublishError, match="stack position"):
        publish_pointsheet([roi], order, position=5)
    assert not os.path.exists(filename)


def test_publish_preserves_existing_volume(tmp_path: os.PathLike[str]) -> None:
    """Unrelated entries survive byte for byte and names stay unique."""
    filename = os.fspath(tmp_path / "volume.zip")
    keep = _point_roi([[3.3, 4.4]], "keep")
    with zipfile.ZipFile(filename, "w") as zf:
        zf.writestr("keep.roi", keep.tobytes())
        zf.writestr("notes.txt", b"do not touch")

    order = PublishOrder(
        filename=filename,
        max_members=1,
        member_names=("keep", "A"),
        reserved_names=frozenset({"keep"}),
    )
    report = publish_pointsheet([_point_roi([[9.9, 10.1]], "new")], order, position=6)

    assert report.members == ["A.roi"]
    assert report.preserved == ["keep.roi", "notes.txt"]
    with zipfile.ZipFile(filename) as zf:
        assert zf.read("notes.txt") == b"do not touch"
        assert zf.read("keep.roi") == keep.tobytes()
    xs = [v.x for v in verify_pointsheet(filename)]
    assert xs == pytest.approx([3.3, 9.9])


def test_publish_member_limit(tmp_path: os.PathLike[str]) -> None:
    """More required members than allowed is a failure."""
    filename = os.fspath(tmp_path / "volume.zip")
    order = PublishOrder(
        filename=filename,
        max_members=1,
        member_names=("A",),
        allowed_splits=(("a:1", "b:0"),),
    )
    rois = [
        _point_roi([[1.2, 2.2], [3.4, 4.4]], "a"),
        _point_roi([[5.6, 6.6], [7.8, 8.8]], "b", options=ROI_OPTIONS.SHOW_LABELS),
    ]
    with pytest.raises(PublishError, match="requires 2 members"):
        publish_pointsheet(rois, order, position=2)


def test_publish_integer_references(tmp_path: os.PathLike[str]) -> None:
    """Integer references drive the pixel grid; subpixel stays exact."""
    filename = os.fspath(tmp_path / "volume.zip")
    order = PublishOrder(filename=filename, max_members=1, member_names=("A",))
    roi = _point_roi([[1.6, 2.4]], "p")

    report = publish_pointsheet([roi], order, position=2, references={"p": (1, 2)})
    assert report.points[0].integer == (1, 2)
    restored = verify_pointsheet(filename)
    assert restored[0].integer == (1, 2)
    assert (restored[0].x, restored[0].y) == pytest.approx((1.6, 2.4))

    outside = PublishOrder(
        filename=os.fspath(tmp_path / "other.zip"),
        max_int_coord=100,
        max_members=1,
        member_names=("A",),
    )
    with pytest.raises(PublishError, match="coordinate range") as excinfo:
        publish_pointsheet([roi], outside, position=2, references={"p": (500, 2)})
    assert excinfo.value.points[0].integer == (500, 2)
    assert "x=1.6" in excinfo.value.points[0].signature


def test_counter_encoding_rejects_overflow() -> None:
    """Counter values too large for the format raise instead of truncating."""
    roi = _point_roi([[1.1, 2.2], [3.3, 4.4]], "p")
    roi.counters = numpy.array([256, 2], dtype=numpy.uint16)
    with pytest.raises(ValueError, match="counters must be in range"):
        roi.tobytes()

    roi.counters = numpy.array([1, 2], dtype=numpy.uint8)
    roi.counter_positions = numpy.array([1 << 24, 3], dtype=numpy.uint32)
    with pytest.raises(ValueError, match="counter_positions must be in range"):
        roi.tobytes()


def test_roiwrite_rejects_duplicate_names(tmp_path: os.PathLike[str]) -> None:
    """roiwrite refuses to silently overwrite existing ZIP members."""
    from roifile import roiwrite

    filename = os.fspath(tmp_path / "volume.zip")
    first = _point_roi([[1, 2]], "same")
    second = _point_roi([[3, 4]], "same")

    with pytest.raises(ValueError, match="conflict"):
        roiwrite(filename, [first, second])
    assert not os.path.exists(filename)

    roiwrite(filename, [first])
    with pytest.raises(ValueError, match="conflict"):
        first.tofile(filename, mode="a")


if __name__ == "__main__":
    import sys

    sys.exit(pytest.main([__file__]))
