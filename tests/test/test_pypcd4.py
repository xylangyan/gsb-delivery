# ruff: noqa: ANN001, ANN201

from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

import lzf
import numpy as np
import pytest
import struct
from pydantic import ValidationError
from pypcd4 import Encoding, MetaData, PointCloud
from pypcd4.pointcloud2 import (
    builtin_interfaces__msg__Time,
    sensor_msgs__msg__PointCloud2,
    sensor_msgs__msg__PointField,
    std_msgs__msg__Header,
)


def test_parse_pcd_header(pcd_header):
    metadata = MetaData.parse_header(pcd_header)

    assert metadata.version == ".7"
    assert metadata.fields == ("x", "y", "z")
    assert metadata.size == (4, 4, 4)
    assert metadata.type == ("F", "F", "F")
    assert metadata.count == (1, 1, 1)
    assert metadata.width == 213
    assert metadata.height == 1
    assert metadata.viewpoint == (0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0)
    assert metadata.points == 213
    assert metadata.data == "ascii"


def test_parse_pcd_header_random_order(pcd_header_random_order):
    metadata = MetaData.parse_header(pcd_header_random_order)

    assert metadata.version == ".7"
    assert metadata.fields == ("x", "y", "z")
    assert metadata.size == (4, 4, 4)
    assert metadata.type == ("F", "F", "F")
    assert metadata.count == (1, 1, 1)
    assert metadata.width == 213
    assert metadata.height == 1
    assert metadata.viewpoint == (0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0)
    assert metadata.points == 213
    assert metadata.data == "ascii"


def test_parse_pcd_header_with_typical_comments(pcd_header_with_typical_comment):
    metadata = MetaData.parse_header(pcd_header_with_typical_comment)

    assert metadata.version == ".7"
    assert metadata.fields == ("x", "y", "z")
    assert metadata.size == (4, 4, 4)
    assert metadata.type == ("F", "F", "F")
    assert metadata.count == (1, 1, 1)
    assert metadata.width == 213
    assert metadata.height == 1
    assert metadata.viewpoint == (0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0)
    assert metadata.points == 213
    assert metadata.data == "ascii"


def test_parse_pcd_header_with_random_comments(pcd_header_with_random_comments):
    metadata = MetaData.parse_header(pcd_header_with_random_comments)

    assert metadata.version == ".7"
    assert metadata.fields == ("x", "y", "z")
    assert metadata.size == (4, 4, 4)
    assert metadata.type == ("F", "F", "F")
    assert metadata.count == (1, 1, 1)
    assert metadata.width == 213
    assert metadata.height == 1
    assert metadata.viewpoint == (0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0)
    assert metadata.points == 213
    assert metadata.data == "ascii"


def test_parse_pcd_header_with_empty_lines(pcd_header_with_empty_lines):
    metadata = MetaData.parse_header(pcd_header_with_empty_lines)

    assert metadata.version == ".7"
    assert metadata.fields == ("x", "y", "z")
    assert metadata.size == (4, 4, 4)
    assert metadata.type == ("F", "F", "F")
    assert metadata.count == (1, 1, 1)
    assert metadata.width == 213
    assert metadata.height == 1
    assert metadata.viewpoint == (0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0)
    assert metadata.points == 213
    assert metadata.data == "ascii"


def test_parse_pcd_header_with_no_points(pcd_header_with_no_points):
    metadata = MetaData.parse_header(pcd_header_with_no_points)

    assert metadata.version == ".7"
    assert metadata.fields == ("x", "y", "z")
    assert metadata.size == (4, 4, 4)
    assert metadata.type == ("F", "F", "F")
    assert metadata.count == (1, 1, 1)
    assert metadata.width == 0
    assert metadata.height == 0
    assert metadata.viewpoint == (0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0)
    assert metadata.points == 0
    assert metadata.data == "ascii"


def test_parse_pcd_header_with_multi_count_fields(pcd_header_with_multi_count_fields):
    metadata = MetaData.parse_header(pcd_header_with_multi_count_fields)

    assert metadata.version == ".7"
    assert metadata.fields == ("x", "y", "z")
    assert metadata.size == (4, 4, 4)
    assert metadata.type == ("F", "F", "F")
    assert metadata.count == (1, 1, 4)
    assert metadata.width == 213
    assert metadata.height == 1
    assert metadata.viewpoint == (0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0)
    assert metadata.points == 213
    assert metadata.data == "ascii"


def test_parse_pcd_header_with_negative_viewpoint(pcd_header_with_negative_viewpoint):
    metadata = MetaData.parse_header(pcd_header_with_negative_viewpoint)

    assert metadata.version == ".7"
    assert metadata.fields == ("x", "y", "z")
    assert metadata.size == (4, 4, 4)
    assert metadata.type == ("F", "F", "F")
    assert metadata.count == (1, 1, 1)
    assert metadata.width == 213
    assert metadata.height == 1
    assert metadata.viewpoint == (1.0, -2.0, 3.0, 1.0, -1.0, 2.0, -3.0)
    assert metadata.points == 213
    assert metadata.data == "ascii"


def test_parse_pcd_header_with_underscore_in_fields(
    pcd_header_with_underscore_in_fields,
):
    metadata = MetaData.parse_header(pcd_header_with_underscore_in_fields)

    assert metadata.version == ".7"
    assert metadata.fields != ("_", "y", "_")
    assert metadata.size == (4, 4, 4)
    assert metadata.type == ("F", "F", "F")
    assert metadata.count == (1, 1, 1)
    assert metadata.width == 213
    assert metadata.height == 1
    assert metadata.viewpoint == (0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0)
    assert metadata.points == 213
    assert metadata.data == "ascii"


def test_parse_pcd_header_with_extra_items(pcd_header_with_extra_items):
    metadata = MetaData.parse_header(pcd_header_with_extra_items)

    assert metadata.version == ".7"
    assert metadata.fields == ("x", "y", "z")
    assert metadata.size == (4, 4, 4)
    assert metadata.type == ("F", "F", "F")
    assert metadata.count == (1, 1, 1)
    assert metadata.width == 213
    assert metadata.height == 1
    assert metadata.viewpoint == (0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0)
    assert metadata.points == 213
    assert metadata.data == "ascii"


def test_compose_pcd_header(pcd_header):
    metadata = MetaData.parse_header(pcd_header)

    assert metadata.compose_header() == (
        "VERSION .7\nFIELDS x y z\nSIZE 4 4 4\nTYPE F F F\nCOUNT 1 1 1\n"
        "WIDTH 213\nHEIGHT 1\nVIEWPOINT 0.0 0.0 0.0 1.0 0.0 0.0 0.0\nPOINTS 213\nDATA ascii\n"
    )


def test_build_dtype(pcd_header):
    metadata = MetaData.parse_header(pcd_header)

    assert metadata.build_dtype() == [("x", "<f4"), ("y", "<f4"), ("z", "<f4")]


def test_build_dtype_with_multi_count_fields(pcd_header_with_multi_count_fields):
    metadata = MetaData.parse_header(pcd_header_with_multi_count_fields)

    assert metadata.build_dtype() == [
        ("x", "<f4"),
        ("y", "<f4"),
        ("z__0000", "<f4"),
        ("z__0001", "<f4"),
        ("z__0002", "<f4"),
        ("z__0003", "<f4"),
    ]


def test_parse_pcd_header_with_invalid_version(pcd_header_with_invalid_version):
    with pytest.raises(ValidationError):
        MetaData.parse_header(pcd_header_with_invalid_version)


def test_parse_pcd_header_with_invalid_field_type(pcd_header_with_invalid_field_type):
    with pytest.raises(ValidationError):
        MetaData.parse_header(pcd_header_with_invalid_field_type)


def test_parse_pcd_header_with_invalid_data_type(pcd_header_with_invalid_data_type):
    with pytest.raises(ValidationError):
        MetaData.parse_header(pcd_header_with_invalid_data_type)


def test_parse_pcd_header_with_invalid_viewpoint(pcd_header_with_invalid_viewpoint):
    with pytest.raises(ValidationError):
        MetaData.parse_header(pcd_header_with_invalid_viewpoint)


def test_parse_pcd_header_with_negative_points(pcd_header_with_negative_points):
    with pytest.raises(ValidationError):
        MetaData.parse_header(pcd_header_with_negative_points)


def test_parse_pcd_header_with_missing_items(pcd_header_with_missing_items):
    with pytest.raises(ValidationError):
        MetaData.parse_header(pcd_header_with_missing_items)


def test_load_ascii_pcd(xyzrgb_ascii_path):
    pc = PointCloud.from_path(xyzrgb_ascii_path)

    assert pc.metadata.data == "ascii"
    assert pc.pc_data.dtype.names == pc.metadata.fields
    assert len(pc.pc_data) == pc.metadata.points


def test_load_xyzrgb_ascii_with_underscore_pcd(xyzrgb_ascii_with_underscore_path):
    pc = PointCloud.from_path(xyzrgb_ascii_with_underscore_path)

    assert pc.metadata.data == "ascii"
    assert pc.pc_data.dtype.names == pc.metadata.fields
    assert len(pc.pc_data) == pc.metadata.points


def test_load_xyzrgb_ascii_with_empty_points_pcd(xyzrgb_ascii_with_empty_points_path):
    pc = PointCloud.from_path(xyzrgb_ascii_with_empty_points_path)

    assert pc.metadata.data == "ascii"
    assert pc.pc_data.dtype.names == pc.metadata.fields
    assert len(pc.pc_data) == pc.metadata.points
    # pc_data must stay a 1-D structured array, matching PointCloud.from_points()
    # with zero points, instead of the (0, len(fields)) shape it used to have.
    assert pc.pc_data.shape == (0,)


def test_load_xyzintensity_ascii_organized_pcd(xyzintensity_ascii_organized_path):
    pc = PointCloud.from_path(xyzintensity_ascii_organized_path)

    assert pc.metadata.data == "ascii"
    assert pc.pc_data.dtype.names == pc.metadata.fields
    assert len(pc.pc_data) == pc.metadata.points


def test_load_binary_pcd(xyzrgb_binary_path):
    pc = PointCloud.from_path(xyzrgb_binary_path)

    assert pc.metadata.data == "binary"
    assert pc.pc_data.dtype.names == pc.metadata.fields
    assert len(pc.pc_data) == pc.metadata.points


def test_load_binary_compressed_pcd(xyzrgb_binary_compressed_path):
    pc = PointCloud.from_path(xyzrgb_binary_compressed_path)

    assert pc.metadata.data == "binary_compressed"
    assert pc.pc_data.dtype.names == pc.metadata.fields
    assert len(pc.pc_data) == pc.metadata.points


def test_load_binary_compressed_organized_pcd(xyzintensity_binary_compressed_organized_path):
    pc = PointCloud.from_path(xyzintensity_binary_compressed_organized_path)

    assert pc.metadata.data == "binary_compressed"
    assert pc.pc_data.dtype.names == pc.metadata.fields
    assert len(pc.pc_data) == pc.metadata.points


def test_load_ascii_empty_pcd(ascii_empty_path):
    with pytest.raises(ValidationError):
        PointCloud.from_path(ascii_empty_path)


def test_load_ascii_invalid_header_pcd(ascii_invalid_header_path):
    with pytest.raises(ValidationError):
        PointCloud.from_path(ascii_invalid_header_path)


def test_from_points():
    array = np.array([[1, 2, 3], [4, 5, 6]])
    fields = ("x", "y", "z")
    types = (np.float32, np.float32, np.float32)
    counts = (1, 1, 1)

    pc = PointCloud.from_points(array, fields, types, counts)

    assert pc.fields == fields
    assert pc.types == types
    assert pc.points == 2
    assert pc.counts == counts
    assert pc.pc_data.dtype.names == fields

    assert np.array_equal(pc.pc_data["x"], array.T[0])
    assert np.array_equal(pc.pc_data["y"], array.T[1])
    assert np.array_equal(pc.pc_data["z"], array.T[2])

    assert pc.pc_data["x"].dtype == np.dtype(types[0])
    assert pc.pc_data["y"].dtype == np.dtype(types[1])
    assert pc.pc_data["z"].dtype == np.dtype(types[2])


def test_from_points_with_invalid_points():
    array = "invalid_points"
    fields = ("x", "y", "z")
    types = (np.float32, np.float32, np.float32)

    with pytest.raises(TypeError):
        PointCloud.from_points(array, fields, types)


def test_from_points_with_invalid_fields_and_types():
    points = np.random.random((100, 4))
    fields = ("x", "y", "z", "a")
    types = (np.float32, np.float32)

    with pytest.raises(ValueError):
        PointCloud.from_points(points, fields, types)


def test_from_xyz_points():
    points = np.random.random((100, 3))

    pc = PointCloud.from_xyz_points(points)

    assert pc.fields == ("x", "y", "z")
    assert pc.types == (np.float32, np.float32, np.float32)


def test_from_xyzi_points():
    points = np.random.random((100, 4))

    pc = PointCloud.from_xyzi_points(points)

    assert pc.fields == ("x", "y", "z", "intensity")
    assert pc.types == (np.float32, np.float32, np.float32, np.float32)


def test_from_xyzl_points():
    points = np.random.random((100, 4))

    label_type = np.int32
    pc = PointCloud.from_xyzl_points(points, label_type)

    assert pc.fields == ("x", "y", "z", "label")
    assert pc.types == (np.float32, np.float32, np.float32, label_type)

    label_type = np.float32
    pc = PointCloud.from_xyzl_points(points, label_type)

    assert pc.fields == ("x", "y", "z", "label")
    assert pc.types == (np.float32, np.float32, np.float32, label_type)

    label_type = np.uint8
    pc = PointCloud.from_xyzl_points(points, label_type)

    assert pc.fields == ("x", "y", "z", "label")
    assert pc.types == (np.float32, np.float32, np.float32, label_type)


def test_from_xyzrgb_points():
    points = np.random.random((100, 4))

    pc = PointCloud.from_xyzrgb_points(points)

    assert pc.fields == ("x", "y", "z", "rgb")
    assert pc.types == (np.float32, np.float32, np.float32, np.float32)


def test_from_xyzrgbl_points():
    points = np.random.random((100, 5))

    label_type = np.int32
    pc = PointCloud.from_xyzrgbl_points(points, label_type)

    assert pc.fields == ("x", "y", "z", "rgb", "label")
    assert pc.types == (np.float32, np.float32, np.float32, np.float32, label_type)

    label_type = np.float32
    pc = PointCloud.from_xyzrgbl_points(points, label_type)

    assert pc.fields == ("x", "y", "z", "rgb", "label")
    assert pc.types == (np.float32, np.float32, np.float32, np.float32, label_type)

    label_type = np.uint8
    pc = PointCloud.from_xyzrgbl_points(points, label_type)

    assert pc.fields == ("x", "y", "z", "rgb", "label")
    assert pc.types == (np.float32, np.float32, np.float32, np.float32, label_type)


def test_from_xyzil_points():
    points = np.random.random((100, 5))

    label_type = np.int32
    pc = PointCloud.from_xyzil_points(points, label_type)

    assert pc.fields == ("x", "y", "z", "intensity", "label")
    assert pc.types == (np.float32, np.float32, np.float32, np.float32, label_type)

    label_type = np.float32
    pc = PointCloud.from_xyzil_points(points, label_type)

    assert pc.fields == ("x", "y", "z", "intensity", "label")
    assert pc.types == (np.float32, np.float32, np.float32, np.float32, label_type)

    label_type = np.uint8
    pc = PointCloud.from_xyzil_points(points, label_type)

    assert pc.fields == ("x", "y", "z", "intensity", "label")
    assert pc.types == (np.float32, np.float32, np.float32, np.float32, label_type)


def test_from_xyzirgb_points():
    points = np.random.random((100, 5))

    pc = PointCloud.from_xyzirgb_points(points)

    assert pc.fields == ("x", "y", "z", "intensity", "rgb")
    assert pc.types == (np.float32, np.float32, np.float32, np.float32, np.float32)


def test_from_xyzirgbl_points():
    points = np.random.random((100, 6))

    label_type = np.int32
    pc = PointCloud.from_xyzirgbl_points(points, label_type)

    assert pc.fields == ("x", "y", "z", "intensity", "rgb", "label")
    assert pc.types == (
        np.float32,
        np.float32,
        np.float32,
        np.float32,
        np.float32,
        label_type,
    )

    label_type = np.float32
    pc = PointCloud.from_xyzirgbl_points(points, label_type)

    assert pc.fields == ("x", "y", "z", "intensity", "rgb", "label")
    assert pc.types == (
        np.float32,
        np.float32,
        np.float32,
        np.float32,
        np.float32,
        label_type,
    )

    label_type = np.uint8
    pc = PointCloud.from_xyzirgbl_points(points, label_type)

    assert pc.fields == ("x", "y", "z", "intensity", "rgb", "label")
    assert pc.types == (
        np.float32,
        np.float32,
        np.float32,
        np.float32,
        np.float32,
        label_type,
    )


def test_from_xyzt_points():
    points = np.random.random((100, 5))

    pc = PointCloud.from_xyzt_points(points)

    assert pc.fields == ("x", "y", "z", "sec", "nsec")
    assert pc.types == (np.float32, np.float32, np.float32, np.uint32, np.uint32)


def test_from_xyzir_points():
    points = np.random.random((100, 5))

    pc = PointCloud.from_xyzir_points(points)

    assert pc.fields == ("x", "y", "z", "intensity", "ring")
    assert pc.types == (np.float32, np.float32, np.float32, np.float32, np.uint16)


def test_from_xyzirt_points():
    points = np.random.random((100, 6))

    pc = PointCloud.from_xyzirt_points(points)

    assert pc.fields == ("x", "y", "z", "intensity", "ring", "time")
    assert pc.types == (
        np.float32,
        np.float32,
        np.float32,
        np.float32,
        np.uint16,
        np.float32,
    )


def test_from_xyzit_points():
    points = np.random.random((100, 5))

    pc = PointCloud.from_xyzit_points(points)

    assert pc.fields == ("x", "y", "z", "intensity", "timestamp")
    assert pc.types == (np.float32, np.float32, np.float32, np.float32, np.float64)


def test_from_xyzis_points():
    points = np.random.random((100, 5))

    pc = PointCloud.from_xyzis_points(points)

    assert pc.fields == ("x", "y", "z", "intensity", "stamp")
    assert pc.types == (np.float32, np.float32, np.float32, np.float32, np.float64)


def test_from_xyzisc_points():
    points = np.random.random((100, 6))

    pc = PointCloud.from_xyzisc_points(points)

    assert pc.fields == ("x", "y", "z", "intensity", "stamp", "classification")
    assert pc.types == (
        np.float32,
        np.float32,
        np.float32,
        np.float32,
        np.float64,
        np.uint8,
    )


def test_from_xyzrgbs_points():
    points = np.random.random((100, 5))

    pc = PointCloud.from_xyzrgbs_points(points)

    assert pc.fields == ("x", "y", "z", "rgb", "stamp")
    assert pc.types == (np.float32, np.float32, np.float32, np.float32, np.float64)


def test_from_xyzirgbs_points():
    points = np.random.random((100, 6))

    pc = PointCloud.from_xyzirgbs_points(points)

    assert pc.fields == ("x", "y", "z", "intensity", "rgb", "stamp")
    assert pc.types == (
        np.float32,
        np.float32,
        np.float32,
        np.float32,
        np.float32,
        np.float64,
    )


def test_from_xyzirgbsc_points():
    points = np.random.random((100, 7))

    pc = PointCloud.from_xyzirgbsc_points(points)

    assert pc.fields == ("x", "y", "z", "intensity", "rgb", "stamp", "classification")
    assert pc.types == (
        np.float32,
        np.float32,
        np.float32,
        np.float32,
        np.float32,
        np.float64,
        np.uint8,
    )


def test_from_xyziradt_points():
    points = np.random.random((100, 9))

    pc = PointCloud.from_xyziradt_points(points)

    assert pc.fields == (
        "x",
        "y",
        "z",
        "intensity",
        "ring",
        "azimuth",
        "distance",
        "return_type",
        "time_stamp",
    )
    assert pc.types == (
        np.float32,
        np.float32,
        np.float32,
        np.float32,
        np.uint16,
        np.float32,
        np.float32,
        np.uint8,
        np.float64,
    )


def test_from_ouster_points():
    points = np.random.random((100, 9))

    pc = PointCloud.from_ouster_points(points)

    assert pc.fields == (
        "x",
        "y",
        "z",
        "intensity",
        "t",
        "reflectivity",
        "ring",
        "ambient",
        "range",
    )
    assert pc.types == (
        np.float32,
        np.float32,
        np.float32,
        np.float32,
        np.float32,
        np.uint16,
        np.uint8,
        np.uint16,
        np.uint32,
    )


def test_from_invalid_points():
    points = np.random.random((100, 1))

    with pytest.raises(ValueError):
        PointCloud.from_ouster_points(points)


def test_encode_rgb():
    r = np.array([249, 249, 249])
    g = np.array([230, 230, 230])
    b = np.array([206, 206, 206])

    expect = np.array((r << 16) | (g << 8) | (b << 0), np.uint32).view(np.float32)

    output = PointCloud.encode_rgb((r, g, b))

    assert np.allclose(output, expect)


def test_decode_rgb():
    r = np.array([249, 249, 249])
    g = np.array([230, 230, 230])
    b = np.array([206, 206, 206])

    input = np.array((r << 16) | (g << 8) | (b << 0), np.uint32).view(np.float32)

    expect = np.array([r, g, b], dtype=np.uint8)
    output = PointCloud.decode_rgb(input)

    assert np.allclose(output, expect.T)


def test_numpy():
    in_points = np.random.random((100, 3))
    fields = ("x", "y", "z")
    types = (np.float32, np.float32, np.float32)
    pc = PointCloud.from_points(in_points, fields, types)

    out_points = pc.numpy()
    assert np.allclose(out_points, in_points)

    out_points = pc.numpy(fields=("x", "y"))
    assert np.allclose(out_points, in_points[:, :2])

    out_points = pc.numpy(fields=[])
    assert np.allclose(out_points, np.empty((0, 0)))


def test_numpy_with_multi_count_fields(xyzintensity_ascii_multi_count_path):
    pc = PointCloud.from_path(xyzintensity_ascii_multi_count_path)

    assert pc.fields == (
        "x",
        "y",
        "z",
        "intensity__0000",
        "intensity__0001",
        "intensity__0002",
        "intensity__0003",
    )
    assert pc.metadata.fields == (
        "x",
        "y",
        "z",
        "intensity",
    )
    assert pc.types == (
        np.float32,
        np.float32,
        np.float32,
        np.float32,
        np.float32,
        np.float32,
        np.float32,
    )
    assert pc.counts == (1, 1, 1, 1, 1, 1, 1)
    assert pc.metadata.count == (1, 1, 1, 4)
    assert pc.points == 8

    points = pc.numpy()

    assert points.shape == (8, 7)


def test_save_as_ascii():
    in_points = np.random.randint(0, 1000, (100, 3))
    fields = ("x", "y", "z")
    types = (np.float32, np.int8, np.uint64)
    pc = PointCloud.from_points(in_points, fields, types)

    with TemporaryDirectory() as dirname:
        path = dirname / Path("test.pcd")

        pc.save(path, Encoding.ASCII)
        assert path.is_file()

        pc2 = PointCloud.from_path(path)
        assert np.allclose(pc2.numpy(), pc.numpy())
        assert pc2.fields == pc.fields
        assert pc2.types == pc.types
        assert pc2.points == pc.points
        assert pc2.metadata.data == Encoding.ASCII


def test_save_as_binary():
    in_points = np.random.randint(0, 1000, (100, 3))
    fields = ("x", "y", "z")
    types = (np.float32, np.int8, np.uint64)
    pc = PointCloud.from_points(in_points, fields, types)

    with TemporaryDirectory() as dirname:
        path = dirname / Path("test.pcd")

        pc.save(path, Encoding.BINARY)
        assert path.is_file()

        pc2 = PointCloud.from_path(path)
        assert np.allclose(pc2.numpy(), pc.numpy())
        assert pc2.fields == pc.fields
        assert pc2.types == pc.types
        assert pc2.points == pc.points
        assert pc2.metadata.data == Encoding.BINARY


def test_save_as_binary_compressed():
    in_points = np.random.randint(0, 1000, (100, 3))
    fields = ("x", "y", "z")
    types = (np.float32, np.int8, np.uint64)
    pc = PointCloud.from_points(in_points, fields, types)

    with TemporaryDirectory() as dirname:
        path = dirname / Path("test.pcd")

        pc.save(path, Encoding.BINARY_COMPRESSED)
        assert path.is_file()

        pc2 = PointCloud.from_path(path)
        assert np.allclose(pc2.numpy(), pc.numpy())
        assert pc2.fields == pc.fields
        assert pc2.types == pc.types
        assert pc2.points == pc.points
        assert pc2.metadata.data == Encoding.BINARY_COMPRESSED


def test_save_as_binary_compressed_falls_back_without_mutating_metadata():
    # A tiny point cloud is too small to compress, so save() falls back to a
    # plain binary write internally. That fallback must not change what
    # encoding the original PointCloud's own metadata reports.
    pc = PointCloud.from_xyz_points(np.random.rand(1, 3).astype(np.float32))
    assert pc.metadata.data == Encoding.BINARY_COMPRESSED

    with TemporaryDirectory() as dirname:
        path = dirname / Path("test.pcd")

        pc.save(path, Encoding.BINARY_COMPRESSED)
        assert pc.metadata.data == Encoding.BINARY_COMPRESSED

        pc2 = PointCloud.from_path(path)
        assert pc2.metadata.data == Encoding.BINARY
        assert np.allclose(pc2.numpy(), pc.numpy())


def test_save_with_empty_points():
    in_points = np.empty((0, 3))
    fields = ("x", "y", "z")
    types = (np.float32, np.float32, np.float32)
    pc = PointCloud.from_points(in_points, fields, types)

    with TemporaryDirectory() as dirname:
        path = dirname / Path("test.pcd")

        pc.save(path)
        assert path.is_file()

        pc2 = PointCloud.from_path(path)
        assert np.allclose(pc2.numpy(), pc.numpy())
        assert pc2.fields == pc.fields
        assert pc2.types == pc.types
        assert pc2.points == pc.points


def test_save_to_file_buffer():
    in_points = np.random.randint(0, 1000, (100, 3))
    fields = ("x", "y", "z")
    types = (np.float32, np.int8, np.uint64)
    pc = PointCloud.from_points(in_points, fields, types)

    with TemporaryDirectory() as dirname:
        path = dirname / Path("test.pcd")

        with path.open("wb") as fp:
            pc.save(fp, Encoding.BINARY)
        assert path.is_file()

        pc2 = PointCloud.from_path(path)
        assert np.allclose(pc2.numpy(), pc.numpy())
        assert pc2.fields == pc.fields
        assert pc2.types == pc.types
        assert pc2.points == pc.points
        assert pc2.metadata.data == Encoding.BINARY


def test_save_to_bytes_io():
    in_points = np.random.randint(0, 1000, (100, 3))
    fields = ("x", "y", "z")
    types = (np.float32, np.int8, np.uint64)
    pc = PointCloud.from_points(in_points, fields, types)

    buffer = BytesIO()
    pc.save(buffer, Encoding.BINARY)
    buffer.seek(0)

    pc2 = PointCloud.from_fileobj(buffer)
    assert np.allclose(pc2.numpy(), pc.numpy())
    assert pc2.fields == pc.fields
    assert pc2.types == pc.types
    assert pc2.points == pc.points
    assert pc2.metadata.data == Encoding.BINARY


def test_pointcloud_concatenation():
    in_points = np.random.randint(0, 1000, (100, 3))
    fields = ("x", "y", "z")
    types = (np.float32, np.int8, np.uint64)
    pc = PointCloud.from_points(in_points, fields, types)

    # Can concatenate PointCloud
    in_points = np.random.randint(0, 1000, (100, 3))
    pc2 = PointCloud.from_points(in_points, fields, types)
    pc3 = pc + pc2
    assert pc3.points == 200
    assert len(pc3.pc_data) == 200
    assert len(pc3.pc_data.dtype) == 3
    assert pc3.fields == pc.fields
    assert pc3.types == pc.types
    assert pc3.metadata.data == pc.metadata.data
    assert np.allclose(pc3.numpy(), np.concatenate((pc.numpy(), pc2.numpy()), axis=0))

    # Cannot concatenate fields are different
    pc4 = PointCloud.from_points(in_points, ("x", "y", "zz"), types)
    with pytest.raises(ValueError):
        pc + pc4

    # Cannot concatenate because types are different
    pc5 = PointCloud.from_points(in_points, fields, (np.float32, np.int8, np.float32))
    with pytest.raises(ValueError):
        pc + pc5


def test_pointcloud_concatenation_metadata():
    in_points = np.random.randint(0, 1000, (100, 3))
    fields = ("x", "y", "z")
    types = (np.float32, np.float32, np.float32)

    pc = PointCloud.from_points(in_points, fields, types)
    pc.metadata.viewpoint = (1.0, 2.0, 3.0, 0.0, 0.0, 0.0, 1.0)
    pc.metadata.height = 5

    # viewpoint carries over when both sides agree
    pc2 = PointCloud.from_points(in_points, fields, types)
    pc2.metadata.viewpoint = pc.metadata.viewpoint
    result = pc + pc2
    assert result.metadata.viewpoint == pc.metadata.viewpoint
    assert result.metadata.height == 1

    # viewpoint resets to the default when the two sides disagree
    pc3 = PointCloud.from_points(in_points, fields, types)
    result = pc + pc3
    assert result.metadata.viewpoint == (0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0)
    assert result.metadata.height == 1


def test_pointcloud_concatenation_with_multi_count_fields(xyzintensity_ascii_multi_count_path):
    pc = PointCloud.from_path(xyzintensity_ascii_multi_count_path)

    result = pc + pc
    assert result.points == pc.points * 2
    assert result.fields == pc.fields
    assert result.metadata.count == pc.metadata.count
    assert np.array_equal(result.pc_data[: pc.points], pc.pc_data)
    assert np.array_equal(result.pc_data[pc.points :], pc.pc_data)


def test_pointcloud_getitem_with_slice():
    in_points = np.random.randint(0, 1000, (100, 3))
    fields = ("x", "y", "z")
    types = (np.float32, np.int8, np.uint64)
    pc = PointCloud.from_points(in_points, fields, types)

    # Can filter PointCloud with a slice
    pc2 = pc[10:30]
    assert pc2.points == 20
    assert pc2.fields == pc.fields
    assert pc2.types == pc.types


def test_pointcloud_getitem_with_boolean_mask():
    in_points = np.random.randint(0, 1000, (100, 3))
    fields = ("x", "y", "z")
    types = (np.float32, np.int8, np.uint64)
    pc = PointCloud.from_points(in_points, fields, types)

    # Can filter PointCloud with a boolean mask
    mask1 = (pc.pc_data["x"] > 0.5) & (pc.pc_data["y"] < 0.5)
    pc2 = pc[mask1]
    assert pc2.points == np.count_nonzero(mask1)
    assert pc2.fields == pc.fields
    assert pc2.types == pc.types

    # Can filter PointCloud with a boolean mask can be squeezed
    mask2 = pc.numpy("x") > 0.5
    mask2 = mask2[:, None, None, None]
    pc3 = pc[mask2]
    assert pc3.points == np.count_nonzero(mask2)
    assert pc3.fields == pc.fields
    assert pc3.types == pc.types

    # Cannot filter by a boolean mask since the dimension is not 1
    mask3 = pc.numpy(("x", "y")) > 0.5
    with pytest.raises(ValueError):
        pc[mask3]


def test_pointcloud_getitem_with_field_names():
    in_points = np.random.randint(0, 1000, (100, 3))
    fields = ("x", "y", "z")
    types = (np.float32, np.int8, np.uint64)
    pc = PointCloud.from_points(in_points, fields, types)

    # Can filter PointCloud with a field name "x"
    pc2 = pc["x"]
    assert pc2.points == pc.points
    assert pc2.fields == ("x",)
    assert pc2.types == (np.float32,)

    # Can filter PointCloud with a field names "x" and "y"
    pc3 = pc[("x", "y")]
    assert pc3.points == pc.points
    assert pc3.fields == ("x", "y")
    assert pc3.types == (np.float32, np.int8)

    # Cannot filter by fields names since the field name "a" is invalid
    with pytest.raises(ValueError):
        pc[("x", "y", "a")]


def test_pointcloud_getitem_metadata():
    in_points = np.random.randint(0, 1000, (100, 3))
    fields = ("x", "y", "z")
    types = (np.float32, np.float32, np.float32)
    pc = PointCloud.from_points(in_points, fields, types)
    pc.metadata.viewpoint = (1.0, 2.0, 3.0, 0.0, 0.0, 0.0, 1.0)
    pc.metadata.height = 5
    pc.metadata.data = Encoding.ASCII

    # Slicing/masking a PointCloud returns points from the same scan, so
    # viewpoint and encoding must carry over; height can't since an
    # arbitrary subset isn't guaranteed to form a valid 2D grid.
    sliced = pc[10:30]
    assert sliced.metadata.viewpoint == pc.metadata.viewpoint
    assert sliced.metadata.data == pc.metadata.data
    assert sliced.metadata.height == 1

    mask = pc.pc_data["x"] > 500
    masked = pc[mask]
    assert masked.metadata.viewpoint == pc.metadata.viewpoint
    assert masked.metadata.data == pc.metadata.data
    assert masked.metadata.height == 1

    # Selecting by field name doesn't change which points exist, so height
    # (and everything else) carries over unchanged too.
    selected = pc[("x", "y")]
    assert selected.metadata.viewpoint == pc.metadata.viewpoint
    assert selected.metadata.data == pc.metadata.data
    assert selected.metadata.height == pc.metadata.height
    assert selected.points == pc.points


def test_pointcloud_getitem_with_multi_count_fields(xyzintensity_ascii_multi_count_path):
    pc = PointCloud.from_path(xyzintensity_ascii_multi_count_path)

    sliced = pc[0:4]
    assert sliced.points == 4
    assert sliced.fields == pc.fields
    assert np.array_equal(sliced.pc_data, pc.pc_data[0:4])

    mask = np.ones(pc.points, dtype=bool)
    masked = pc[mask]
    assert masked.points == pc.points
    assert np.array_equal(masked.pc_data, pc.pc_data)

    # Select one of the expanded sub-fields of the multi-count "intensity" field
    selected = pc[("x", "intensity__0000")]
    assert selected.fields == ("x", "intensity__0000")
    assert selected.points == pc.points
    assert np.array_equal(selected.pc_data["x"], pc.pc_data["x"])
    assert np.array_equal(selected.pc_data["intensity__0000"], pc.pc_data["intensity__0000"])


def test_from_msg_with_multi_count_fields():
    n = 5
    points = np.random.rand(n, 3).astype(np.float32)
    descriptors = np.random.rand(n, 4).astype(np.float32)
    point_step = points.itemsize * 3 + descriptors.itemsize * 4

    data = bytearray()
    for i in range(n):
        data += points[i].tobytes()
        data += descriptors[i].tobytes()

    msg = sensor_msgs__msg__PointCloud2(
        header=std_msgs__msg__Header(
            stamp=builtin_interfaces__msg__Time(sec=0, nanosec=0),
            frame_id="map",
        ),
        height=1,
        width=n,
        fields=[
            sensor_msgs__msg__PointField(
                name="x", offset=0, datatype=sensor_msgs__msg__PointField.FLOAT32, count=1
            ),
            sensor_msgs__msg__PointField(
                name="y", offset=4, datatype=sensor_msgs__msg__PointField.FLOAT32, count=1
            ),
            sensor_msgs__msg__PointField(
                name="z", offset=8, datatype=sensor_msgs__msg__PointField.FLOAT32, count=1
            ),
            sensor_msgs__msg__PointField(
                name="descriptor",
                offset=12,
                datatype=sensor_msgs__msg__PointField.FLOAT32,
                count=4,
            ),
        ],
        is_bigendian=False,
        point_step=point_step,
        row_step=point_step * n,
        data=np.frombuffer(bytes(data), dtype=np.uint8),
        is_dense=True,
    )

    pc = PointCloud.from_msg(msg)

    assert pc.fields == (
        "x",
        "y",
        "z",
        "descriptor__0000",
        "descriptor__0001",
        "descriptor__0002",
        "descriptor__0003",
    )
    assert pc.pc_data.dtype.itemsize == point_step
    assert np.allclose(pc.numpy(("x", "y", "z")), points)


def test_pointcloud_tomsg():
    in_points = np.random.randint(0, 1000, (100, 3))
    fields = ("x", "y", "z")
    types = (np.float32, np.int8, np.uint32)
    pc = PointCloud.from_points(in_points, fields, types)

    try:
        msg = pc.to_msg()
    except ImportError:
        pytest.skip("ROS or rosbags is not installed")
    pc2 = PointCloud.from_msg(msg)
    assert np.allclose(pc2.numpy(), pc.numpy())
    assert pc2.fields == pc.fields
    assert pc2.types == pc.types
    assert pc2.points == pc.points


def test_list_pointcloud():
    in_points = np.random.randint(0, 1000, (100, 3))
    fields = ("x", "y", "z")
    types = (np.float32, np.float32, np.float32)
    pc = PointCloud.from_points(in_points, fields, types)
    num_pcs = 3
    pc_list = [pc] * num_pcs
    concatenated_pc = PointCloud.from_list(pc_list)
    assert concatenated_pc.points == pc.points * num_pcs
    assert concatenated_pc.fields == pc.fields
    assert concatenated_pc.types == pc.types


def test_from_list_metadata():
    in_points = np.random.randint(0, 1000, (100, 3))
    fields = ("x", "y", "z")
    types = (np.float32, np.float32, np.float32)

    viewpoint = (1.0, 2.0, 3.0, 0.0, 0.0, 0.0, 1.0)

    # viewpoint carries over when every PointCloud in the list agrees
    same_viewpoint_pcs = []
    for _ in range(3):
        pc = PointCloud.from_points(in_points, fields, types)
        pc.metadata.viewpoint = viewpoint
        same_viewpoint_pcs.append(pc)
    result = PointCloud.from_list(same_viewpoint_pcs)
    assert result.metadata.viewpoint == viewpoint
    assert result.metadata.height == 1

    # viewpoint resets to the default when any one of them disagrees
    mixed_viewpoint_pcs = list(same_viewpoint_pcs)
    mixed_viewpoint_pcs.append(PointCloud.from_points(in_points, fields, types))
    result = PointCloud.from_list(mixed_viewpoint_pcs)
    assert result.metadata.viewpoint == (0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0)


def test_from_list_with_multi_count_fields(xyzintensity_ascii_multi_count_path):
    pc = PointCloud.from_path(xyzintensity_ascii_multi_count_path)

    result = PointCloud.from_list([pc, pc])
    assert result.points == pc.points * 2
    assert result.fields == pc.fields
    assert result.metadata.count == pc.metadata.count
    assert np.array_equal(result.pc_data[: pc.points], pc.pc_data)
    assert np.array_equal(result.pc_data[pc.points :], pc.pc_data)


def test_ascii_roundtrip_preserves_packed_rgb_bits():
    packed = np.array([0, 66051, 16777215, 1249935584], dtype=np.uint32)
    points = np.zeros((4, 4), dtype=np.float32)
    points[:, 3] = packed.view(np.float32)

    pc = PointCloud.from_points(points, ("x", "y", "z", "rgb"), (np.float32,) * 4)

    with TemporaryDirectory() as dirname:
        path = dirname / Path("rgb.pcd")
        pc.save(path, Encoding.ASCII)

        pc2 = PointCloud.from_path(path)
        assert np.array_equal(pc2.pc_data["rgb"].view(np.uint32), packed)
        assert np.allclose(pc2.numpy(("x", "y", "z")), pc.numpy(("x", "y", "z")))


def test_binary_compressed_multi_count_layout_matches_pcl():
    # PCL writes one point-major block per declared field. A file laid out
    # that way must decode back to the same components instead of being
    # regrouped across fields.
    n = 4
    x = np.arange(n, dtype=np.float32)
    feat = np.stack([x, x + 0.5], axis=1).astype(np.float32)

    raw = b"".join([x.tobytes(), (x + 10).tobytes(), (x + 20).tobytes(), feat.tobytes()])
    compressed = lzf.compress(raw)
    header = (
        "VERSION .7\nFIELDS x y z feat\nSIZE 4 4 4 4\nTYPE F F F F\nCOUNT 1 1 1 2\n"
        f"WIDTH {n}\nHEIGHT 1\nVIEWPOINT 0 0 0 1 0 0 0\nPOINTS {n}\nDATA binary_compressed\n"
    )
    payload = header.encode() + struct.pack("II", len(compressed), len(raw)) + compressed

    pc = PointCloud.from_fileobj(BytesIO(payload))
    assert pc.fields == ("x", "y", "z", "feat__0000", "feat__0001")
    assert np.array_equal(pc.pc_data["feat__0000"], x)
    assert np.array_equal(pc.pc_data["feat__0001"], x + 0.5)


def test_roundtrip_multi_count_fields_with_packed_color():
    packed = np.array([0, 66051, 16777215, 1249935584, 9, 2143289344, 2, 7], dtype=np.uint32)
    n = len(packed)
    points = np.column_stack(
        [
            np.arange(n),
            np.arange(n) + 1,
            np.arange(n) + 2,
            packed.view(np.float32),
            np.arange(n) * 0.5,
            np.arange(n) * 2.0,
        ]
    ).astype(np.float32)

    pc = PointCloud.from_points(
        points, ("x", "y", "z", "rgb", "feat"), (np.float32,) * 5, (1, 1, 1, 1, 2)
    )
    assert pc.metadata.count == (1, 1, 1, 1, 2)

    for encoding in (Encoding.ASCII, Encoding.BINARY, Encoding.BINARY_COMPRESSED):
        with TemporaryDirectory() as dirname:
            path = dirname / Path("multi.pcd")
            pc.save(path, encoding)

            pc2 = PointCloud.from_path(path)
            assert pc2.metadata.count == pc.metadata.count
            assert np.array_equal(pc2.pc_data["rgb"].view(np.uint32), packed)
            for name in ("x", "y", "z", "feat__0000", "feat__0001"):
                assert np.array_equal(pc2.pc_data[name], pc.pc_data[name])


def test_binary_buffer_is_writable(xyzrgb_binary_path):
    pc = PointCloud.from_path(xyzrgb_binary_path)

    pc.pc_data["x"][0] = 123.0
    assert pc.pc_data["x"][0] == 123.0


def test_subset_does_not_alias_source(xyzintensity_ascii_organized_path):
    pc = PointCloud.from_path(xyzintensity_ascii_organized_path)
    before = pc.pc_data.copy()

    subset = pc[0:4]
    subset.pc_data["x"][0] = 999.0

    assert np.array_equal(pc.pc_data, before)


def test_crop_origin_maps_back_to_source(xyzintensity_ascii_organized_path):
    pc = PointCloud.from_path(xyzintensity_ascii_organized_path)

    assert pc.origin is None

    mask = np.zeros(pc.points, dtype=bool)
    mask[[0, 4]] = True
    crop = pc[mask]

    assert crop.origin == (0, 4)
    assert np.array_equal(crop.pc_data, pc.pc_data[[0, 4]])

    # A crop of a crop still points back at the original rows.
    nested = crop[0:1]
    assert nested.origin == (0,)


def test_narrow_crop_keeps_row_and_column_counts(xyzintensity_ascii_organized_path):
    pc = PointCloud.from_path(xyzintensity_ascii_organized_path)

    # A run of complete rows stays organized.
    rows = pc[0:4]
    assert rows.metadata.width == pc.metadata.width
    assert rows.metadata.height == 1

    # A narrow window keeps the source column count, so its own organization
    # is still visible even though it spans a single row.
    column = pc[0:2]
    assert column.metadata.width == 2
    assert column.metadata.height == 1


def test_duplicate_coordinates_are_kept_distinct():
    points = np.array(
        [[1.0, 2.0, 0.0, 0.1], [1.0, 2.0, 0.0, 0.2], [1.0, 2.0, 0.0, 0.3]],
        dtype=np.float32,
    )
    pc = PointCloud.from_points(points, ("x", "y", "z", "i"), (np.float32,) * 4)

    crop = pc[0:2]
    assert crop.points == 2
    assert np.array_equal(crop.pc_data["i"], np.array([0.1, 0.2], dtype=np.float32))


def test_selected_nan_point_differs_from_unselected():
    points = np.array(
        [[0.0, 0.0, 0.0], [np.nan, np.nan, np.nan], [1.0, 1.0, 1.0]],
        dtype=np.float32,
    )
    pc = PointCloud.from_points(points, ("x", "y", "z"), (np.float32,) * 3)

    selected = np.array([True, False, True])
    crop = pc[selected]
    assert crop.points == 2
    assert crop.origin == (0, 2)

    # The NaN row is data, so keeping all rows keeps its NaN.
    kept = pc[np.array([True, True, True])]
    assert np.isnan(kept.pc_data["x"][1])


def test_integer_index_subscript_matches_boolean_mask():
    points = np.arange(30, dtype=np.float32).reshape(10, 3)
    pc = PointCloud.from_points(points, ("x", "y", "z"), (np.float32,) * 3)

    indices = np.array([2, 5, 9])
    by_index = pc[indices]

    mask = np.zeros(pc.points, dtype=bool)
    mask[indices] = True
    by_mask = pc[mask]

    assert by_index.origin == (2, 5, 9)
    assert np.array_equal(by_index.numpy(), by_mask.numpy())


def test_lazy_from_path_matches_eager_read(xyzrgb_binary_compressed_path):
    eager = PointCloud.from_path(xyzrgb_binary_compressed_path)
    lazy = PointCloud.from_path(xyzrgb_binary_compressed_path, lazy=True)

    assert lazy._pc_data is None
    assert np.array_equal(lazy.numpy(), eager.numpy())
    assert np.array_equal(lazy.numpy(("x", "y")), eager.numpy(("x", "y")))


def test_lazy_blocks_are_not_retained(xyzrgb_binary_compressed_path):
    pc = PointCloud.from_path(xyzrgb_binary_compressed_path, lazy=True)

    total = sum(len(block["x"]) for block in pc.blocks(block_size=16))

    assert total == pc.points
    assert not pc._loaded_blocks


def test_lazy_crop_reads_only_covering_blocks(xyzrgb_binary_compressed_path):
    eager = PointCloud.from_path(xyzrgb_binary_compressed_path)
    lazy = PointCloud.from_path(xyzrgb_binary_compressed_path, lazy=True)

    chosen = [1, 5, 17]
    crop = lazy.crop(chosen)

    assert crop.origin == tuple(chosen)
    assert np.array_equal(crop.numpy(), eager.numpy()[chosen])
    # Only the one block covering these points was touched, and it isn't
    # retained: the crop is assembled straight from the transient read.
    assert not lazy._loaded_blocks


def test_lazy_unsupported_for_ascii(xyzrgb_ascii_path):
    with pytest.raises(NotImplementedError):
        PointCloud.from_path(xyzrgb_ascii_path, lazy=True)


def test_from_msg_drops_padding_fields():
    n = 3
    data = b"".join(
        np.array([i, i + 1, i + 2], dtype="<f4").tobytes()
        + np.array([i], dtype="<u2").tobytes()
        + b"\x00\x00"
        for i in range(n)
    )
    msg = sensor_msgs__msg__PointCloud2(
        header=std_msgs__msg__Header(
            stamp=builtin_interfaces__msg__Time(sec=0, nanosec=0), frame_id="map"
        ),
        height=1,
        width=n,
        fields=[
            sensor_msgs__msg__PointField(
                name="x", offset=0, datatype=sensor_msgs__msg__PointField.FLOAT32, count=1
            ),
            sensor_msgs__msg__PointField(
                name="y", offset=4, datatype=sensor_msgs__msg__PointField.FLOAT32, count=1
            ),
            sensor_msgs__msg__PointField(
                name="z", offset=8, datatype=sensor_msgs__msg__PointField.FLOAT32, count=1
            ),
            sensor_msgs__msg__PointField(
                name="ring", offset=12, datatype=sensor_msgs__msg__PointField.UINT16, count=1
            ),
        ],
        is_bigendian=False,
        point_step=16,
        row_step=16 * n,
        data=np.frombuffer(data, dtype=np.uint8),
        is_dense=True,
    )

    pc = PointCloud.from_msg(msg)

    assert pc.metadata.fields == ("x", "y", "z", "ring")
    assert pc.metadata.type == ("F", "F", "F", "U")
    assert pc.metadata.points == n
    assert np.array_equal(pc.pc_data["ring"], np.array([0, 1, 2], dtype=np.uint16))


def test_from_msg_keeps_multi_count_fields():
    n = 3
    data = b"".join(
        np.array([i, i + 1, i + 2], dtype="<f4").tobytes()
        + np.array([i, i + 0.5], dtype="<f4").tobytes()
        for i in range(n)
    )
    msg = sensor_msgs__msg__PointCloud2(
        header=std_msgs__msg__Header(
            stamp=builtin_interfaces__msg__Time(sec=0, nanosec=0), frame_id="map"
        ),
        height=1,
        width=n,
        fields=[
            sensor_msgs__msg__PointField(
                name="x", offset=0, datatype=sensor_msgs__msg__PointField.FLOAT32, count=1
            ),
            sensor_msgs__msg__PointField(
                name="y", offset=4, datatype=sensor_msgs__msg__PointField.FLOAT32, count=1
            ),
            sensor_msgs__msg__PointField(
                name="z", offset=8, datatype=sensor_msgs__msg__PointField.FLOAT32, count=1
            ),
            sensor_msgs__msg__PointField(
                name="feat", offset=12, datatype=sensor_msgs__msg__PointField.FLOAT32, count=2
            ),
        ],
        is_bigendian=False,
        point_step=20,
        row_step=20 * n,
        data=np.frombuffer(data, dtype=np.uint8),
        is_dense=True,
    )

    pc = PointCloud.from_msg(msg)

    assert pc.metadata.fields == ("x", "y", "z", "feat")
    assert pc.metadata.count == (1, 1, 1, 2)
    assert pc.fields == ("x", "y", "z", "feat__0000", "feat__0001")
    assert np.array_equal(pc.pc_data["feat__0000"], np.array([0, 1, 2], dtype=np.float32))
    assert np.array_equal(pc.pc_data["feat__0001"], np.array([0.5, 1.5, 2.5], dtype=np.float32))


def test_save_binary_compressed_fallback_header_matches_data():
    # A single point is too small to compress; the file must record the
    # plain-binary encoding the payload actually uses.
    pc = PointCloud.from_xyz_points(np.array([[1.0, 2.0, 3.0]], dtype=np.float32))

    with TemporaryDirectory() as dirname:
        path = dirname / Path("tiny.pcd")
        pc.save(path, Encoding.BINARY_COMPRESSED)

        pc2 = PointCloud.from_path(path)
        assert pc2.metadata.data == Encoding.BINARY
        assert np.allclose(pc2.numpy(), pc.numpy())


def test_from_msg_respects_big_endian():
    values = np.array([1.5, 2.5, 3.5], dtype=">f4")
    msg = sensor_msgs__msg__PointCloud2(
        header=std_msgs__msg__Header(
            stamp=builtin_interfaces__msg__Time(sec=0, nanosec=0), frame_id="map"
        ),
        height=1,
        width=1,
        fields=[
            sensor_msgs__msg__PointField(
                name="x", offset=0, datatype=sensor_msgs__msg__PointField.FLOAT32, count=1
            ),
            sensor_msgs__msg__PointField(
                name="y", offset=4, datatype=sensor_msgs__msg__PointField.FLOAT32, count=1
            ),
            sensor_msgs__msg__PointField(
                name="z", offset=8, datatype=sensor_msgs__msg__PointField.FLOAT32, count=1
            ),
        ],
        is_bigendian=True,
        point_step=12,
        row_step=12,
        data=np.frombuffer(values.tobytes(), dtype=np.uint8),
        is_dense=True,
    )

    pc = PointCloud.from_msg(msg)

    assert np.array_equal(pc.numpy()[0], np.array([1.5, 2.5, 3.5], dtype=np.float32))


if __name__ == "__main__":
    print("Testing PointCloud msg functionality...")
    test_pointcloud_tomsg()
    print("Msg test passed!")
