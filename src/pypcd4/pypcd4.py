from __future__ import annotations

import random
import re
import string
import struct
from enum import Enum
from io import BufferedReader
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    BinaryIO,
    Dict,
    Iterator,
    List,
    Literal,
    Optional,
    Sequence,
    Tuple,
    Union,
    cast,
)

import lzf
import numpy as np
import numpy.typing as npt
from pydantic import BaseModel, Field, NonNegativeInt, PositiveInt

from .pointcloud2 import (
    NPTYPE_TO_PFTYPE,
    PFTYPE_TO_NPTYPE,
    build_dtype_from_msg,
    sensor_msgs__msg__PointCloud2,
)

if TYPE_CHECKING:
    from sensor_msgs.msg import PointCloud2
    from std_msgs.msg import Header

PathLike = Union[str, Path]

_DEFAULT_BLOCK_SIZE = 64

MetaDataVersion = Literal[".7", "0.7"]
MetaDataViewPoint = Tuple[float, float, float, float, float, float, float]
DEFAULT_VIEWPOINT: MetaDataViewPoint = (0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0)

NUMPY_TYPE_TO_PCD_TYPE: dict[
    npt.DTypeLike,
    Tuple[str, int],
] = {
    np.dtype("uint8"): ("U", 1),
    np.dtype("uint16"): ("U", 2),
    np.dtype("uint32"): ("U", 4),
    np.dtype("uint64"): ("U", 8),
    np.dtype("int8"): ("I", 1),
    np.dtype("int16"): ("I", 2),
    np.dtype("int32"): ("I", 4),
    np.dtype("int64"): ("I", 8),
    np.dtype("float32"): ("F", 4),
    np.dtype("float64"): ("F", 8),
}

PCD_TYPE_TO_NUMPY_TYPE: dict[
    Tuple[str, int],
    npt.DTypeLike,
] = {
    ("F", 4): np.float32,
    ("F", 8): np.float64,
    ("U", 1): np.uint8,
    ("U", 2): np.uint16,
    ("U", 4): np.uint32,
    ("U", 8): np.uint64,
    ("I", 1): np.int8,
    ("I", 2): np.int16,
    ("I", 4): np.int32,
    ("I", 8): np.int64,
}

HEADER_PATTERN = re.compile(r"(\w+)\s+([\w\s\.\-?\d+\.?\d*]+)")


class Encoding(str, Enum):
    ASCII = "ascii"
    BINARY = "binary"
    BINARY_COMPRESSED = "binary_compressed"
    BINARYSCOMPRESSED = "binaryscompressed"


class MetaData(BaseModel):
    fields: Tuple[str, ...]
    size: Tuple[PositiveInt, ...]
    type: Tuple[Literal["F", "U", "I"], ...]
    count: Tuple[PositiveInt, ...]
    points: NonNegativeInt
    width: NonNegativeInt
    height: NonNegativeInt = 1
    version: MetaDataVersion = "0.7"
    viewpoint: MetaDataViewPoint = DEFAULT_VIEWPOINT
    data: Encoding = Encoding.BINARY_COMPRESSED
    # Index of each point in the cloud this one was cropped from. `None`
    # means the point positions weren't tracked (the cloud was built from
    # scratch or concatenated rather than selected out of another one). It's
    # kept out of the serialized header; it exists so a crop can be mapped
    # back onto its source rows.
    origin: Optional[Tuple[NonNegativeInt, ...]] = Field(default=None, exclude=True, repr=False)

    @staticmethod
    def parse_header(lines: List[str]) -> MetaData:
        """
        Parse a header in accordance with the PCD (Point Cloud Data) file format.
        See https://pointclouds.org/documentation/tutorials/pcd_file_format.html.

        Args:
            lines (List[str]): A list of lines of the header

        Raises:
            pydantic.ValidationError: If the header is invalid

        Returns:
            MetaData: Parsed MetaData object
        """

        _header = {}
        for line in lines:
            if line.startswith("#") or len(line) < 2:  # noqa: PLR2004
                continue

            if (match := re.match(HEADER_PATTERN, line)) is None:
                continue

            value = match.group(2).split()
            if (key := match.group(1).lower()) in ["version", "data"]:
                _header[key] = value[0]
            elif key in ["width", "height", "points"]:
                _header[key] = int(value[0])
            elif key in ["fields"]:
                _header[key] = tuple(
                    [
                        "#$%&~~"
                        + "".join(random.choices(string.ascii_letters + string.digits, k=6))
                        if s == "_"
                        else s
                        for s in value
                    ]
                )
            elif key in ["type"]:
                _header[key] = tuple(value)
            elif key in ["size", "count"]:
                _header[key] = tuple(int(v) for v in value)
            elif key in ["viewpoint"]:
                _header[key] = tuple(float(v) for v in value)
            else:
                pass

        return _validate_metadata(_header)

    def compose_header(self, data: Optional[Encoding] = None) -> str:
        header: List[str] = []

        header.append(f"VERSION {self.version}")
        header.append(
            f"FIELDS {' '.join(['_' if s.startswith('#$%&~~') else s for s in self.fields])}"
        )
        header.append(f"SIZE {' '.join([str(v) for v in self.size])}")
        header.append(f"TYPE {' '.join(self.type)}")
        header.append(f"COUNT {' '.join([str(v) for v in self.count])}")
        header.append(f"WIDTH {self.width}")
        header.append(f"HEIGHT {self.height}")
        header.append(f"VIEWPOINT {' '.join([str(v) for v in self.viewpoint])}")
        header.append(f"POINTS {self.points}")
        header.append(f"DATA {(data or self.data).value}")

        return "\n".join(header) + "\n"

    def build_dtype(self) -> np.dtype[np.void]:
        field_names: List[str] = []
        np_types: List[npt.DTypeLike] = []

        for i, field in enumerate(self.fields):
            np_type: npt.DTypeLike = np.dtype(PCD_TYPE_TO_NUMPY_TYPE[(self.type[i], self.size[i])])

            if (count := self.count[i]) == 1:
                field_names.append(field)
                np_types.append(np_type)
            else:
                field_names.extend([f"{field}__{i:04d}" for i in range(count)])
                np_types.extend([np_type] * count)

        return np.dtype([x for x in zip(field_names, np_types)])

    def derive(self, **overrides: object) -> MetaData:
        """Returns a copy of this MetaData with only the given fields overridden

        Every field not named in `overrides` is carried over unchanged from
        this instance, instead of falling back to MetaData's own defaults
        (which is what happens when building a MetaData from scratch, e.g.
        via `_validate_metadata`). Use this when deriving one PointCloud
        from another -- concatenating, filtering, selecting fields -- so
        metadata like `viewpoint` isn't silently lost in the process.
        """

        try:
            return self.model_copy(update=overrides)
        except AttributeError:
            return self.copy(update=overrides)

    def block_count(self, block_size: PositiveInt) -> int:
        """Number of `block_size`-point chunks the cloud is divided into."""

        return (self.points + block_size - 1) // block_size

    def block_range(self, block_index: NonNegativeInt, block_size: PositiveInt) -> Tuple[int, int]:
        """Half-open point range `[start, stop)` covered by `block_index`."""

        start = block_index * block_size
        return start, min(start + block_size, self.points)


def _dtype_names(dtype: np.dtype) -> Tuple[str, ...]:
    # `dtype.names` is None for non-structured dtypes, but every dtype this
    # library builds (via MetaData.build_dtype() / build_dtype_from_msg())
    # is structured, so this always holds.
    assert dtype.names is not None
    return dtype.names


def _merge_viewpoints(viewpoints: Sequence[MetaDataViewPoint]) -> MetaDataViewPoint:
    # A combined point cloud only has one meaningful viewpoint if every
    # source agreed on it in the first place -- there's no way to average
    # or otherwise reconcile acquisition poses that actually differ.
    first, *rest = viewpoints
    if all(viewpoint == first for viewpoint in rest):
        return first

    return DEFAULT_VIEWPOINT


def _validate_metadata(data: dict) -> MetaData:
    try:
        return MetaData.model_validate(data)
    except AttributeError:
        return MetaData.parse_obj(data)


def _parse_pc_data(fp: BufferedReader, metadata: MetaData) -> npt.NDArray:
    dtype = metadata.build_dtype()

    if metadata.points > 0:
        if metadata.data == Encoding.ASCII:
            # `np.loadtxt` returns a 0-D record for a single row; keep the
            # same 1-D structured shape every other path produces.
            pc_data = np.atleast_1d(np.loadtxt(fp, dtype, delimiter=" "))
        elif metadata.data == Encoding.BINARY:
            buffer = fp.read(metadata.points * dtype.itemsize)
            # `np.frombuffer` exposes a read-only view of the bytes. Copy so
            # the resulting cloud is independent of the file buffer and can
            # be modified by the caller.
            pc_data = np.frombuffer(buffer, dtype).copy()
        else:
            compressed_size, uncompressed_size = struct.unpack("II", fp.read(8))

            buffer = lzf.decompress(fp.read(compressed_size), uncompressed_size)
            if (actual_size := len(buffer)) != uncompressed_size:
                raise RuntimeError(
                    f"Failed to decompress data. "
                    f"Expected decompressed file size is {uncompressed_size}, but got {actual_size}"
                )

            # PCL's binary_compressed layout is one block per *declared*
            # field, holding `size * count` values for every point
            # (point-major). Splitting the block per expanded sub-field
            # would regroup multi-count components and swap their values.
            offset = 0
            pc_data = np.zeros(metadata.points, dtype=dtype)
            for i, (field, size, count) in enumerate(
                zip(metadata.fields, metadata.size, metadata.count)
            ):
                base_type = np.dtype(PCD_TYPE_TO_NUMPY_TYPE[(metadata.type[i], size)])
                block_size = base_type.itemsize * count * metadata.points
                values = np.frombuffer(
                    buffer[offset : (offset + block_size)], dtype=base_type
                ).reshape(metadata.points, count)

                if count == 1:
                    pc_data[field] = values[:, 0]
                else:
                    for component in range(count):
                        pc_data[f"{field}__{component:04d}"] = values[:, component]

                offset += block_size

            if offset != uncompressed_size:
                raise RuntimeError(
                    f"Failed to decompress data. Expected a buffer of {offset} bytes, "
                    f"but the header declared {uncompressed_size}"
                )
    else:
        pc_data = np.empty(0, dtype)

    return pc_data


def _compose_pc_data(
    points: Union[npt.NDArray, Sequence[npt.NDArray]], metadata: MetaData
) -> npt.NDArray:
    arrays = tuple(points.T) if isinstance(points, np.ndarray) else points

    return np.rec.fromarrays(arrays, dtype=metadata.build_dtype())


class _LazyStore:
    """Random access to a PCD file's field data without loading all of it.

    Only the header is read up front. Whenever a point range is requested,
    just the bytes for that range -- for the selected fields -- are read
    from the file and decoded, so a query for a few blocks never materializes
    the whole cloud or every column.
    """

    def __init__(self, path: PathLike, metadata: MetaData) -> None:
        if metadata.data not in (Encoding.BINARY, Encoding.BINARY_COMPRESSED):
            raise NotImplementedError(
                "Lazy loading supports only binary and binary_compressed PCD files"
            )

        self.path = Path(path)
        self.metadata = metadata
        self._header_end = self._measure_header()

    def _measure_header(self) -> int:
        # The header is the ASCII block that ends at the line starting with
        # `DATA`; the payload begins right after that newline.
        with open(self.path, mode="rb") as fp:
            for bline in fp:
                if bline.strip().startswith(b"DATA"):
                    return fp.tell()
        raise RuntimeError(f"Malformed PCD header in {self.path}")

    def _field_blocks(self) -> List[Tuple[str, np.dtype, int]]:
        """(base field, numpy type, count) per declared field."""

        blocks = []
        for i, (field, size, count) in enumerate(
            zip(self.metadata.fields, self.metadata.size, self.metadata.count)
        ):
            np_type = np.dtype(PCD_TYPE_TO_NUMPY_TYPE[(self.metadata.type[i], size)])
            blocks.append((field, np_type, count))
        return blocks

    def read(self, fields: Sequence[str], start: int, stop: int) -> npt.NDArray:
        """Returns a dense structured array of `fields` for points [start, stop)."""

        count = stop - start
        result = np.empty(
            count,
            dtype=[(field, self._dtype_for(field)) for field in fields],
        )

        if count == 0:
            return result

        if self.metadata.data == Encoding.BINARY:
            self._read_binary(result, fields, start, stop)
        else:
            self._read_compressed(result, fields, start, stop)

        return result

    def _dtype_for(self, field: str) -> npt.DTypeLike:
        for name, np_type in zip(
            _expanded_field_names(self.metadata), _expanded_field_types(self.metadata)
        ):
            if name == field:
                return np_type

        raise ValueError(f"Invalid field name: {field}")

    def _read_binary(
        self, result: npt.NDArray, fields: Sequence[str], start: int, stop: int
    ) -> None:
        full_dtype = self.metadata.build_dtype()
        point_size = full_dtype.itemsize

        with open(self.path, mode="rb") as fp:
            fp.seek(self._header_end + start * point_size)
            raw = fp.read((stop - start) * point_size)

        block = np.frombuffer(raw, dtype=full_dtype, count=stop - start)
        for field in fields:
            result[field] = block[field]

    def _read_compressed(
        self, result: npt.NDArray, fields: Sequence[str], start: int, stop: int
    ) -> None:
        # PCL stores each declared field as one contiguous, independently
        # addressed block covering every point. The compressed stream has
        # to be decoded as a whole (LZF only supports whole-buffer
        # decompression), but nothing is retained past this call except the
        # columns actually requested.
        with open(self.path, mode="rb") as fp:
            fp.seek(self._header_end)
            compressed_size, uncompressed_size = struct.unpack("II", fp.read(8))
            buffer = lzf.decompress(fp.read(compressed_size), uncompressed_size)

        if len(buffer) != uncompressed_size:
            raise RuntimeError(
                f"Failed to decompress data. Expected {uncompressed_size} bytes, "
                f"but got {len(buffer)}"
            )

        points = self.metadata.points
        offset = 0
        for base_field, np_type, count in self._field_blocks():
            block_bytes = np_type.itemsize * count * points
            values = np.frombuffer(buffer[offset : offset + block_bytes], dtype=np_type).reshape(
                points, count
            )

            for component in range(count):
                name = base_field if count == 1 else f"{base_field}__{component:04d}"
                if name in fields:
                    result[name] = values[start:stop, component]

            offset += block_bytes


def _expanded_field_names(metadata: MetaData) -> List[str]:
    names = []
    for field, count in zip(metadata.fields, metadata.count):
        if count == 1:
            names.append(field)
        else:
            names.extend(f"{field}__{i:04d}" for i in range(count))
    return names


def _expanded_field_types(metadata: MetaData) -> List[npt.DTypeLike]:
    types = []
    for i, count in enumerate(metadata.count):
        np_type = PCD_TYPE_TO_NUMPY_TYPE[(metadata.type[i], metadata.size[i])]
        types.extend([np_type] * count)
    return types


class PointCloud:
    def __init__(
        self,
        metadata: MetaData,
        pc_data: Optional[npt.NDArray],
        *,
        lazy_store: Optional[_LazyStore] = None,
        loaded_blocks: Optional[Dict[int, npt.NDArray]] = None,
        block_size: int = _DEFAULT_BLOCK_SIZE,
    ) -> None:
        self.metadata = metadata
        self._pc_data = pc_data
        self._lazy_store = lazy_store
        self._block_size = block_size
        # Materialized blocks for a lazily-read cloud. Blocks that haven't
        # been requested stay absent, so they occupy no memory; once filled,
        # they're reused by later queries instead of being decoded again.
        self._loaded_blocks: Dict[int, npt.NDArray] = (
            loaded_blocks if loaded_blocks is not None else {}
        )

    @property
    def pc_data(self) -> npt.NDArray:
        """Structured array of every point, materializing the cloud if needed.

        For a cloud opened with `lazy=True` this reads the remaining blocks
        on demand, so accessing `pc_data` eagerly does load everything -- use
        `blocks()` or `crop()` to work with only part of a large file.
        """

        if self._pc_data is None:
            self._load_all()

        assert self._pc_data is not None
        return self._pc_data

    @pc_data.setter
    def pc_data(self, value: npt.NDArray) -> None:
        self._pc_data = value

    @staticmethod
    def from_fileobj(fp: BufferedReader) -> PointCloud:
        lines: List[str] = []
        for bline in fp:
            if (line := bline.decode(encoding="utf-8").strip()).startswith("#") or not line:
                continue

            lines.append(line)

            if line.startswith("DATA") or len(lines) >= 10:
                break

        metadata = MetaData.parse_header(lines)
        pc_data = _parse_pc_data(fp, metadata)

        fp.seek(0)

        return PointCloud(metadata, pc_data)

    @staticmethod
    def _read_header(path: Path) -> MetaData:
        with open(path, mode="rb") as fp:
            lines: List[str] = []
            for bline in fp:
                if (line := bline.decode(encoding="utf-8").strip()).startswith("#") or not line:
                    continue

                lines.append(line)

                if line.startswith("DATA") or len(lines) >= 10:
                    break

        return MetaData.parse_header(lines)

    @staticmethod
    def from_path(path: PathLike, lazy: bool = False) -> PointCloud:
        """Create PointCloud from file path

        Args:
            path (PathLike): File path
            lazy (bool, optional): If True, read only the header now and
                load field data on demand from the file. Supported for
                binary and binary_compressed PCD files. Enables `blocks()`
                and `crop()` to fetch only the requested point ranges.
                Defaults to False.

        Raises:
            FileNotFoundError: Raise if `path` does not exist.

        Returns:
            PointCloud: PointCloud object

        >>> PointCloud.from_path("test.pcd")
        PointCloud(
            fields=('x', 'y', 'z') size=(4, 4, 4) type=('F', 'F', 'F') count=(1, 1, 1) points=10000
            width=10000 height=1 version='0.7' viewpoint=(0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0)
            data=<Encoding.BINARY_COMPRESSED: 'binary_compressed'>
        )
        """

        if lazy:
            resolved = Path(path)
            metadata = PointCloud._read_header(resolved)
            store = _LazyStore(resolved, metadata)
            return PointCloud(metadata, None, lazy_store=store)

        with open(path, mode="rb") as fp:
            return PointCloud.from_fileobj(fp)

    @staticmethod
    def from_points(
        points: Union[npt.NDArray, List[npt.NDArray], Tuple[npt.NDArray, ...]],
        fields: Sequence[str],
        types: Sequence[npt.DTypeLike],
        count: Optional[Sequence[int]] = None,
    ) -> PointCloud:
        """Create PointCloud from 2D numpy array or sequence of 1D numpy arrays of each field

        Args:
            points (Union[npt.NDArray, List[npt.NDArray], Tuple[npt.NDArray, ...]]): Numpy array
            fields (Sequence[str]): Field names for each numpy array or sequence of numpy arrays
            types (Sequence[npt.DTypeLike]): Numpy type for each numpy array or
                sequence of numpy arrays
            count (Optional[Sequence[int]], optional): Number of values for each numpy array or
                sequence of numpy arrays. If None, set to 1 for all fields. Defaults to None.

        Raises:
            TypeError: Raise if `points` type is neither `npt.NDArray` nor `Sequence[npt.NDArray]`.

        Returns:
            PointCloud: PointCloud object

        >>> PointCloud.from_points(
                np.array([[1, 2, 3], [4, 5, 6]]),
                ("x", "y", "z"),
                (np.float32, np.float32, np.float32)
            )
        PointCloud(
            fields=('x', 'y', 'z') size=(4, 4, 4) type=('F', 'F', 'F') count=(1, 1, 1) points=2
            width=2 height=1 version='0.7' viewpoint=(0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0)
            data=<Encoding.BINARY_COMPRESSED: 'binary_compressed'>
        )

        >>> PointCloud.from_points(
                [
                    np.array([1, 2, 3]),
                    np.array([4, 5, 6])
                ],
                ("x", "y", "z"),
                (np.float32, np.float32, np.float32)
            )
        PointCloud(
            fields=('x', 'y', 'z') size=(4, 4, 4) type=('F', 'F', 'F') count=(1, 1, 1) points=2
            width=2 height=1 version='0.7' viewpoint=(0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0)
            data=<Encoding.BINARY_COMPRESSED: 'binary_compressed'>
        )
        """

        if not isinstance(points, (np.ndarray, list, tuple)):
            raise TypeError(
                "`points` must be a `np.ndarray`, `List[np.ndarray]` or `Tuple[np.ndarray]` type, "
                f"but got `{type(points).__name__}` type"
            )

        if len(fields) != len(types):
            raise ValueError(
                f"`fields` and `types` must have the same length, "
                f"but got {len(fields)} fields and {len(types)} types"
            )

        if count is None:
            count = [1] * len(tuple(fields))
        if len(count) != len(fields):
            raise ValueError(
                f"`count` must have the same length as `fields`, "
                f"but got {len(count)} counts and {len(fields)} fields"
            )

        # With multi-count fields the header keeps one entry per field, but
        # the accepted input has one column per expanded component. Match
        # the expanded names produced by `PointCloud.fields` so callers can
        # feed a cloud straight back in.
        expanded_fields = []
        for field, field_count in zip(fields, count):
            if field_count == 1:
                expanded_fields.append(field)
            else:
                expanded_fields.extend(f"{field}__{i:04d}" for i in range(field_count))

        num_fields = points.shape[1] if isinstance(points, np.ndarray) else len(points)
        if num_fields not in (len(fields), len(expanded_fields)):
            expected = len(fields) if len(fields) == len(expanded_fields) else len(expanded_fields)
            raise ValueError(
                f"`points` must have {expected} fields {tuple(expanded_fields)}, "
                f"but got {num_fields} fields"
            )

        pcd_types, sizes = [], []
        for type_ in types:
            t, s = NUMPY_TYPE_TO_PCD_TYPE[np.dtype(type_)]
            pcd_types.append(t)
            sizes.append(s)

        num_points = len(points) if isinstance(points, np.ndarray) else len(points[0])

        metadata = _validate_metadata(
            {
                "fields": fields,
                "size": sizes,
                "type": pcd_types,
                "count": count,
                "width": num_points,
                "points": num_points,
            }
        )

        if len(fields) == len(expanded_fields):
            pc_data = _compose_pc_data(points, metadata)
        elif isinstance(points, np.ndarray):
            pc_data = np.empty(num_points, dtype=metadata.build_dtype())
            for column, name in enumerate(expanded_fields):
                pc_data[name] = points[:, column]
        else:
            pc_data = np.empty(num_points, dtype=metadata.build_dtype())
            for column, name in enumerate(expanded_fields):
                pc_data[name] = points[column]

        return PointCloud(metadata, pc_data)

    @staticmethod
    def from_xyz_points(points: npt.NDArray) -> PointCloud:
        fields = ("x", "y", "z")
        types = (np.float32, np.float32, np.float32)

        return PointCloud.from_points(points, fields, types)

    @staticmethod
    def from_xyzi_points(points: npt.NDArray) -> PointCloud:
        fields = ("x", "y", "z", "intensity")
        types = (np.float32, np.float32, np.float32, np.float32)

        return PointCloud.from_points(points, fields, types)

    @staticmethod
    def from_xyzl_points(points: npt.NDArray, label_type: npt.DTypeLike = np.float32) -> PointCloud:
        fields = ("x", "y", "z", "label")
        types = (np.float32, np.float32, np.float32, label_type)

        return PointCloud.from_points(points, fields, types)

    @staticmethod
    def from_xyzrgb_points(points: npt.NDArray) -> PointCloud:
        fields = ("x", "y", "z", "rgb")
        types = (np.float32, np.float32, np.float32, np.float32)

        return PointCloud.from_points(points, fields, types)

    @staticmethod
    def from_xyzrgbl_points(
        points: npt.NDArray, label_type: npt.DTypeLike = np.float32
    ) -> PointCloud:
        fields = ("x", "y", "z", "rgb", "label")
        types = (np.float32, np.float32, np.float32, np.float32, label_type)

        return PointCloud.from_points(points, fields, types)

    @staticmethod
    def from_xyzil_points(
        points: npt.NDArray, label_type: npt.DTypeLike = np.float32
    ) -> PointCloud:
        fields = ("x", "y", "z", "intensity", "label")
        types = (np.float32, np.float32, np.float32, np.float32, label_type)

        return PointCloud.from_points(points, fields, types)

    @staticmethod
    def from_xyzirgb_points(points: npt.NDArray) -> PointCloud:
        fields = ("x", "y", "z", "intensity", "rgb")
        types = (np.float32, np.float32, np.float32, np.float32, np.float32)

        return PointCloud.from_points(points, fields, types)

    @staticmethod
    def from_xyzirgbl_points(
        points: npt.NDArray, label_type: npt.DTypeLike = np.float32
    ) -> PointCloud:
        fields = ("x", "y", "z", "intensity", "rgb", "label")
        types = (np.float32, np.float32, np.float32, np.float32, np.float32, label_type)

        return PointCloud.from_points(points, fields, types)

    @staticmethod
    def from_xyzt_points(points: npt.NDArray) -> PointCloud:
        fields = ("x", "y", "z", "sec", "nsec")
        types = (np.float32, np.float32, np.float32, np.uint32, np.uint32)

        return PointCloud.from_points(points, fields, types)

    @staticmethod
    def from_xyzir_points(points: npt.NDArray) -> PointCloud:
        fields = ("x", "y", "z", "intensity", "ring")
        types = (np.float32, np.float32, np.float32, np.float32, np.uint16)

        return PointCloud.from_points(points, fields, types)

    @staticmethod
    def from_xyzirt_points(points: npt.NDArray) -> PointCloud:
        fields = ("x", "y", "z", "intensity", "ring", "time")
        types = (np.float32, np.float32, np.float32, np.float32, np.uint16, np.float32)

        return PointCloud.from_points(points, fields, types)

    @staticmethod
    def from_xyzit_points(points: npt.NDArray) -> PointCloud:
        fields = ("x", "y", "z", "intensity", "timestamp")
        types = (np.float32, np.float32, np.float32, np.float32, np.float64)

        return PointCloud.from_points(points, fields, types)

    @staticmethod
    def from_xyzis_points(points: npt.NDArray) -> PointCloud:
        fields = ("x", "y", "z", "intensity", "stamp")
        types = (np.float32, np.float32, np.float32, np.float32, np.float64)

        return PointCloud.from_points(points, fields, types)

    @staticmethod
    def from_xyzisc_points(points: npt.NDArray) -> PointCloud:
        fields = ("x", "y", "z", "intensity", "stamp", "classification")
        types = (np.float32, np.float32, np.float32, np.float32, np.float64, np.uint8)

        return PointCloud.from_points(points, fields, types)

    @staticmethod
    def from_xyzrgbs_points(points: npt.NDArray) -> PointCloud:
        fields = ("x", "y", "z", "rgb", "stamp")
        types = (np.float32, np.float32, np.float32, np.float32, np.float64)

        return PointCloud.from_points(points, fields, types)

    @staticmethod
    def from_xyzirgbs_points(points: npt.NDArray) -> PointCloud:
        fields = ("x", "y", "z", "intensity", "rgb", "stamp")
        types = (
            np.float32,
            np.float32,
            np.float32,
            np.float32,
            np.float32,
            np.float64,
        )

        return PointCloud.from_points(points, fields, types)

    @staticmethod
    def from_xyzirgbsc_points(points: npt.NDArray) -> PointCloud:
        fields = ("x", "y", "z", "intensity", "rgb", "stamp", "classification")
        types = (
            np.float32,
            np.float32,
            np.float32,
            np.float32,
            np.float32,
            np.float64,
            np.uint8,
        )

        return PointCloud.from_points(points, fields, types)

    @staticmethod
    def from_xyziradt_points(points: npt.NDArray) -> PointCloud:
        fields = (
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
        types = (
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

        return PointCloud.from_points(points, fields, types)

    @staticmethod
    def from_ouster_points(points: npt.NDArray) -> PointCloud:
        fields = (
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
        types = (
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

        return PointCloud.from_points(points, fields, types)

    @staticmethod
    def from_list(pcs: List[PointCloud]) -> PointCloud:
        """Concatenates a list of point clouds together

        The result is always unorganized (height=1), since concatenation
        doesn't in general preserve a valid 2D grid structure. `viewpoint`
        carries over if every point cloud in `pcs` agrees on it, and resets
        to the default otherwise -- there's no way to combine different
        acquisition poses into one.

        Args:
            pcs (List[PointCloud]): Point clouds to concatenate

        Returns:
            PointCloud: Concatenated point cloud
        """

        if not all(pc.fields == pcs[0].fields and pc.types == pcs[0].types for pc in pcs):
            raise ValueError("from_list: All PointClouds must have the same fields and types")

        points = sum(pc.points for pc in pcs)
        metadata = pcs[0].metadata.derive(
            points=points,
            width=points,
            height=1,
            viewpoint=_merge_viewpoints([pc.metadata.viewpoint for pc in pcs]),
            data=Encoding.BINARY_COMPRESSED,
            origin=None,
        )

        return PointCloud(metadata, np.concatenate([pc.pc_data for pc in pcs]))

    @staticmethod
    def from_msg(msg: sensor_msgs__msg__PointCloud2) -> PointCloud:
        """Create a PointCloud from a ROS/ROS 2 sensor_msgs.msg.PointCloud2 message

        Args:
            msg: The ROS/ROS 2 sensor_msgs/PointCloud2 message

        Returns:
            The PointCloud
        """

        msg_dtype = build_dtype_from_msg(msg)
        msg_data = np.frombuffer(msg.data, msg_dtype)

        # `build_dtype_from_msg` fills alignment gaps with synthetic
        # `__<offset>` byte fields. Those aren't real fields, so the cloud is
        # re-packed without them, grouped per the message's declared fields
        # (including any multi-count fields) rather than one column per
        # expanded component.
        declared: List[Tuple[str, npt.DTypeLike, int]] = []
        for field in msg.fields:
            np_type = np.dtype(PFTYPE_TO_NPTYPE[field.datatype])
            declared.append((field.name, np_type, field.count))

        fields = tuple(name for name, _, _ in declared)
        sizes = tuple(np.dtype(np_type).itemsize for _, np_type, _ in declared)
        types = tuple(NUMPY_TYPE_TO_PCD_TYPE[np_type][0] for _, np_type, _ in declared)
        counts = tuple(count for _, _, count in declared)

        metadata = _validate_metadata(
            {
                "fields": fields,
                "size": sizes,
                "type": types,
                "count": counts,
                "points": len(msg_data),
                "width": msg.width,
                "height": msg.height,
                "version": "0.7",
                "viewpoint": (0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0),
                "data": Encoding.BINARY,
            }
        )

        pc_data = np.empty(len(msg_data), dtype=metadata.build_dtype())
        for name in _dtype_names(pc_data.dtype):
            pc_data[name] = msg_data[name]

        return PointCloud(metadata, pc_data)

    def to_msg(self, header: Optional["Header"] = None) -> "PointCloud2":
        """Create a ROS/ROS 2 sensor_msgs.msg.PointCloud2 message from the PointCloud

        Args:
            header: The header to use for the message.
                    If None, a default header will be used. Default: None.

        Returns:
            The ROS/ROS 2 sensor_msgs/PointCloud2 message
        """
        ROS_MSG_AVAILABLE = False
        try:
            from sensor_msgs.msg import PointCloud2, PointField
            from std_msgs.msg import Header

            ROS_MSG_AVAILABLE = True
            try:
                from builtin_interfaces.msg import Time  # ROS2  # type: ignore
            except ImportError:
                from std_msgs.msg import Time  # ROS1  # type: ignore
        except ImportError:
            pass

        if not ROS_MSG_AVAILABLE:
            try:
                # Fallback to rosbags
                from rosbags.typesys.stores.latest import (
                    builtin_interfaces__msg__Time as Time,
                )
                from rosbags.typesys.stores.latest import (
                    sensor_msgs__msg__PointCloud2 as PointCloud2,
                )
                from rosbags.typesys.stores.latest import (
                    sensor_msgs__msg__PointField as PointField,
                )
                from rosbags.typesys.stores.latest import (
                    std_msgs__msg__Header as Header,
                )

                ROS_MSG_AVAILABLE = True
            except ImportError:
                pass

        if not ROS_MSG_AVAILABLE:
            raise ImportError(
                "The PointCloud.to_msg() method requires ROS `sensor_msgs` or the `rosbags` pkg.\n"
                "Please install either:\n"
                "  - ROS/ROS2 (check official documentation), or\n"
                "  - rosbags via `pip install rosbags`."
            )
        fields = []
        itemsize = 0
        for base_field, type_, size, count in zip(
            self.metadata.fields, self.metadata.type, self.metadata.size, self.metadata.count
        ):
            np_type = np.dtype(PCD_TYPE_TO_NUMPY_TYPE[(type_, size)])

            fields.append(
                PointField(
                    name=base_field,
                    offset=itemsize,
                    datatype=NPTYPE_TO_PFTYPE[np_type],
                    count=count,
                )
            )
            itemsize += np_type.itemsize * count

        data = self.pc_data.reshape(-1).view(np.uint8)

        if header is None:
            try:
                header = Header(stamp=Time(sec=0, nanosec=0), frame_id="")
            except (TypeError, AttributeError):
                header = Header(stamp=Time(0), frame_id="", seq=0)

        msg = PointCloud2(
            header=header,
            height=self.metadata.height,
            width=self.metadata.width,
            is_dense=False,
            is_bigendian=False,
            fields=fields,
            point_step=itemsize,
            row_step=itemsize * self.points,
            data=data,
        )

        return msg

    @staticmethod
    def encode_rgb(rgb: npt.NDArray | list[npt.NDArray]) -> npt.NDArray:
        """
        Encode Nx3 uint8 array with RGB values to
        Nx1 float32 array with bit-packed RGB
        """

        if isinstance(rgb, np.ndarray):
            if rgb.ndim == 1:
                rgb = rgb[:, None]
        else:
            rgb = np.hstack([v[:, None] if v.ndim == 1 else v for v in rgb])

        rgb_u32 = rgb.astype(np.uint32)
        rgb_u32 = np.array(
            (rgb_u32[:, 0] << 16) | (rgb_u32[:, 1] << 8) | (rgb_u32[:, 2] << 0),
            dtype=np.uint32,
        )
        return rgb_u32.view(np.float32)

    @staticmethod
    def decode_rgb(rgb: npt.NDArray) -> npt.NDArray:
        """
        Decode Nx1 float32 array with bit-packed RGB to
        Nx3 uint8 array with RGB values
        """

        rgb = rgb.view(np.uint32)

        r = np.asarray((rgb >> 16) & 255, dtype=np.uint8).reshape(-1, 1)
        g = np.asarray((rgb >> 8) & 255, dtype=np.uint8).reshape(-1, 1)
        b = np.asarray(rgb & 255, dtype=np.uint8).reshape(-1, 1)

        return np.hstack((r, g, b)).reshape(-1, 3)

    @property
    def fields(self) -> Tuple[str, ...]:
        """
        Returns fields of the point cloud

        Returns:
            Tuple[str, ...]: Tuple of field names for each field

        Note:
            If the field count is not 1, the field names will be suffixed with __0000, __0001, etc.
            If you don't want this behavior, use the `pc.metadata.fields` instead.

        >>> pc1.metadata.count
        (1, 1, 1)

        >>> pc1.fields
        ("x", "y", "z")

        >>> pc2.metadata.count
        (1, 1, 2)

        >>> pc2.fields
        ("x", "y", "z__0000", "z__0001")

        >>> pc2.metadata.fields
        ("x", "y", "z")
        """

        fields = []
        for field, count in zip(self.metadata.fields, self.metadata.count):
            if count == 1:
                fields.append(field)
            else:
                fields.extend(f"{field}__{c:04d}" for c in range(count))

        return tuple(fields)

    @property
    def types(self) -> Tuple[npt.DTypeLike, ...]:
        """Returns types of the point cloud

        Returns:
            Tuple[npt.DTypeLike, ...]: Tuple of numpy types for each field

        Note:
            If the field count is not 1, the type will be repeated for the number of fields

        >>> pc1.metadata.count
        (1, 1, 1)

        >>> pc1.types
        (np.float32, np.int32, np.float32)

        >>> pc2.metadata.count
        (1, 2, 1)

        >>> pc2.types
        (np.float32, np.int32, np.int32, np.float32)
        """

        types = []
        for ts, count in zip(zip(self.metadata.type, self.metadata.size), self.metadata.count):
            if count == 1:
                types.append(PCD_TYPE_TO_NUMPY_TYPE[ts])
            else:
                types.extend(PCD_TYPE_TO_NUMPY_TYPE[ts] for _ in range(count))

        return tuple(types)

    @property
    def counts(self) -> Tuple[PositiveInt, ...]:
        """Returns number of elements in each field

        Returns:
            Tuple[PositiveInt, ...]: Tuple of number of elements in each field

        Note:
            If the field count is not 1, the count will be repeated for the number of its counts
            If you don't want this behavior, use the `pc.metadata.count` instead.

        >>> pc1.metadata.count
        (1, 1, 1)

        >>> pc2.metadata.count
        (1, 2, 1)

        >>> pc2.counts
        (1, 1, 1, 1)
        """

        return (1,) * sum(self.metadata.count)

    @property
    def points(self) -> int:
        """Returns number of points in the point cloud

        Returns:
            int: The number of points

        >>> pc.points
        1000
        """

        return self.metadata.points

    def numpy(self, fields: Optional[Sequence[str]] = None) -> npt.NDArray:
        """Returns numpy array of the point cloud

        Args:
            fields (Optional[Sequence[str]], optional): Fields to return.
                If None, all fields are returned. Defaults to None.

        Returns:
            npt.NDArray: Numpy array of the point cloud

        >>> pc.fields
        ("x", "y", "z")

        >>> pc.numpy()
        array([[0.0, 0.1, 0.2],
               [0.3, 0.4, 0.5],
               ...,
               [0.9, 1.0, 1.1]])

        >>> pc.numpy(("x", "y"))
        array([[0.0, 0.1],
               [0.3, 0.4],
               ...,
               [0.9, 1.0]])

        >>> pc.numpy(("x", "y", "z"))
        array([[0.0, 0.1, 0.2],
               [0.3, 0.4, 0.5],
               ...,
               [0.9, 1.0, 1.1]])
        """

        if fields is None:
            fields = self.fields

        if len(fields) == 0:
            return np.empty((0, 0))

        if self.metadata.points == 0:
            return np.empty((0, len(fields)))

        if self._lazy_store is not None:
            # Pull only the requested columns, a block at a time, without
            # retaining the blocks: a full-array query needs every point but
            # should still not hold every field in memory.
            columns: Dict[str, List[npt.NDArray]] = {field: [] for field in fields}
            for block_index in range(self.metadata.block_count(self._block_size)):
                block = self._read_block(block_index, cache=False, fields=tuple(fields))
                for field in fields:
                    columns[field].append(block[field])

            return np.vstack(
                [np.concatenate(parts) if parts else np.empty(0) for parts in columns.values()]
            ).T

        _stack = tuple(self.pc_data[field] for field in fields)

        return np.vstack(_stack).T

    def blocks(
        self, block_size: Optional[int] = None, fields: Optional[Sequence[str]] = None
    ) -> Iterator[Dict[str, npt.NDArray]]:
        """Iterate over the cloud one block at a time.

        Each item is a dict of field name -> 1-D array for a run of at most
        `block_size` points. For a lazily-read cloud only the block being
        yielded occupies memory; nothing else is decoded, and passing
        `fields` reads just those columns.

        Args:
            block_size (Optional[int], optional): Points per block.
                Defaults to the size the cloud was opened with.
            fields (Optional[Sequence[str]], optional): Fields to include.
                If None, every field is included. Defaults to None.

        Yields:
            Dict[str, npt.NDArray]: One block's worth of each field.
        """

        size = block_size if block_size is not None else self._block_size
        if size <= 0:
            raise ValueError(f"`block_size` must be positive, but got {size}")

        requested = tuple(self.fields if fields is None else fields)
        invalid = [field for field in requested if field not in self.fields]
        if invalid:
            raise ValueError(f"Invalid field name(s): {tuple(invalid)}")

        for block_index in range(self.metadata.block_count(size)):
            block = self._read_block(block_index, size, cache=False, fields=requested)
            yield {field: block[field] for field in requested}

    def crop(self, indices: Union[Sequence[int], npt.NDArray[np.int_]]) -> PointCloud:
        """Extract selected points, reading only the blocks they fall in.

        Args:
            indices (Union[Sequence[int], npt.NDArray[np.int_]]): Point
                indices to keep, in order.

        Returns:
            PointCloud: New cloud containing just those points.
        """

        positions = np.asarray(indices, dtype=np.intp).reshape(-1)

        if self._lazy_store is None:
            return self._copy_rows(positions)

        wanted = sorted({int(index) for index in positions})
        if wanted and (min(wanted) < 0 or max(wanted) >= self.points):
            raise IndexError(f"Point index out of range for cloud of {self.points} points")

        fetched: Dict[int, Dict[str, npt.NDArray]] = {}
        for index in wanted:
            block_index = index // self._block_size
            if block_index not in fetched:
                block = self._read_block(block_index, fields=tuple(self.fields), cache=False)
                fetched[block_index] = {name: block[name] for name in _dtype_names(block.dtype)}

        return self._select(positions, fetched)

    def _copy_rows(self, indices: npt.NDArray[np.int_]) -> PointCloud:
        """Copies the selected rows into a new, independent cloud."""

        if len(indices) and (indices.min() < 0 or indices.max() >= self.points):
            raise IndexError(f"Point index out of range for cloud of {self.points} points")

        pc_data = self.pc_data[indices].copy()
        metadata = self._crop_metadata(indices, len(pc_data))
        return PointCloud(metadata, pc_data)

    def _select(
        self,
        indices: npt.NDArray[np.int_],
        fetched: Dict[int, Dict[str, npt.NDArray]],
    ) -> PointCloud:
        """Assemble a cloud from scattered point indices already fetched."""

        dtype = self.metadata.build_dtype()
        pc_data = np.empty(len(indices), dtype=dtype)
        for field in _dtype_names(dtype):
            pc_data[field] = [
                fetched[int(index) // self._block_size][field][int(index) % self._block_size]
                for index in indices
            ]

        metadata = self._crop_metadata(np.asarray(indices, dtype=np.intp), len(indices))
        return PointCloud(metadata, pc_data)

    def _read_block(
        self,
        block_index: int,
        block_size: Optional[int] = None,
        cache: bool = True,
        fields: Optional[Sequence[str]] = None,
    ) -> npt.NDArray:
        """Returns the structured data for one block, loading it if needed."""

        size = block_size if block_size is not None else self._block_size
        if block_index in self._loaded_blocks:
            return self._loaded_blocks[block_index]

        start, stop = self.metadata.block_range(block_index, size)
        if self._lazy_store is None:
            block = self.pc_data[start:stop]
        else:
            block = self._lazy_store.read(
                tuple(self.fields if fields is None else fields), start, stop
            )

        if cache:
            self._loaded_blocks[block_index] = block
        return block

    def _load_all(self) -> None:
        if self._lazy_store is None:
            return

        dtype = self.metadata.build_dtype()
        blocks = [
            self._loaded_blocks[index]
            if index in self._loaded_blocks
            and _dtype_names(self._loaded_blocks[index].dtype) == _dtype_names(dtype)
            else self._lazy_store.read(
                _dtype_names(dtype), *self.metadata.block_range(index, self._block_size)
            )
            for index in range(self.metadata.block_count(self._block_size))
        ]
        data = np.empty(self.points, dtype=dtype)
        if blocks:
            np.concatenate(blocks, out=data)
        self._pc_data = data
        self._loaded_blocks.clear()

    def _save_as_ascii(self, fp: BinaryIO) -> None:
        """Saves point cloud to a file as a ascii

        Args:
            fp (BinaryIO): io buffer.
        """

        # Match PCL's per-field formatting. Integer fields are written as
        # exact decimal integers. Floating-point fields use enough digits to
        # round-trip every stored bit pattern exactly, which matters for
        # packed `rgb`/`rgba` fields whose tiny-denormal float values decode
        # back to specific color bits -- a fixed `%.10f` would flatten them
        # to 0.0 and lose the color entirely.
        format = []
        for type, size, count in zip(self.metadata.type, self.metadata.size, self.metadata.count):
            if type == "F":
                # 9 significant digits round-trip every float32 bit pattern;
                # 17 do the same for float64.
                format.extend(["%.9g" if size <= 4 else "%.17g"] * count)
            elif type == "I":
                format.extend(["%d"] * count)
            else:
                format.extend(["%u"] * count)

        np.savetxt(fp, self.pc_data, format)

    def _save_as_binary(self, fp: BinaryIO) -> None:
        """Saves point cloud to a file as a binary

        Args:
            path (PathLike): Path to the file
        """

        fp.write(self.pc_data.tobytes())

    def _binary_compressed_payload(self) -> Optional[bytes]:
        """Builds the LZF payload for `binary_compressed`, or None if incompressible.

        Mirror `_parse_pc_data`: PCL stores one point-major block per
        declared field, so multi-count components stay together and in
        their declared order instead of being interleaved across fields.
        """

        blocks = []
        for i, (field, size, count) in enumerate(
            zip(self.metadata.fields, self.metadata.size, self.metadata.count)
        ):
            base_type = np.dtype(PCD_TYPE_TO_NUMPY_TYPE[(self.metadata.type[i], size)])
            if count == 1:
                block = np.ascontiguousarray(self.pc_data[field]).reshape(-1, count)
            else:
                block = np.empty((self.metadata.points, count), dtype=base_type)
                for component in range(count):
                    block[:, component] = self.pc_data[f"{field}__{component:04d}"]

            blocks.append(block.tobytes())

        uncompressed = b"".join(blocks)
        compressed = lzf.compress(uncompressed)
        if compressed is None:
            return None

        return struct.pack("II", len(compressed), len(uncompressed)) + compressed

    def _save_as_binary_compressed(self, fp: BinaryIO, payload: bytes) -> None:
        """Saves point cloud to a file as a binary compressed

        Args:
            fp (BinaryIO): io buffer.
            payload (bytes): Pre-built compressed payload from
                `_binary_compressed_payload`.
        """

        fp.write(payload)

    def save(self, fp: Union[PathLike, BinaryIO], encoding: Encoding = Encoding.BINARY) -> None:
        """Saves point cloud to a file

        Args:
            fp (Union[PathLike, BinaryIO]): Path to the file or io buffer.
            encoding (Encoding, optional): Encoding to use. Defaults to Encoding.BINARY_COMPRESSED.
        """

        is_open = False
        if isinstance(fp, Path):
            fp = fp.open(mode="wb")
            is_open = True
        elif isinstance(fp, str):
            fp = open(fp, mode="wb")
            is_open = True

        try:
            # Decide the encoding before writing the header, so a too-small
            # payload that LZF declines to compress is recorded honestly as
            # plain binary instead of leaving a compressed header followed
            # by binary data.
            payload = None
            if encoding == Encoding.BINARY_COMPRESSED and self.metadata.points > 0:
                if (payload := self._binary_compressed_payload()) is None:
                    encoding = Encoding.BINARY

            header = self.metadata.compose_header(data=encoding).encode()
            fp.write(header)

            if self.metadata.points < 1:
                return

            if encoding == Encoding.ASCII:
                self._save_as_ascii(fp)
            elif encoding == Encoding.BINARY:
                self._save_as_binary(fp)
            else:
                assert payload is not None
                self._save_as_binary_compressed(fp, payload)
        finally:
            if is_open:
                fp.close()

    def __add__(self, other: PointCloud) -> PointCloud:
        """Concatenates two point clouds together

        The result is always unorganized (height=1), since concatenation
        doesn't in general preserve a valid 2D grid structure. `viewpoint`
        carries over if both point clouds agree on it, and resets to the
        default otherwise -- there's no way to combine two different
        acquisition poses into one.

        Args:
            other (PointCloud): Point cloud to concatenate with

        Returns:
            PointCloud: Concatenated point cloud

        >>> pc1 = PointCloud.from_xyz_points(np.random.rand(10000, 3))
        >>> pc2 = PointCloud.from_xyz_points(np.random.rand(10000, 3))

        >>> pc1 + pc2
        PointCloud(
            fields=('x', 'y', 'z') size=(4, 4, 4) type=('F', 'F', 'F') count=(1, 1, 1) points=20000
            width=20000 height=1 version='0.7' viewpoint=(0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0)
            data=<Encoding.BINARY_COMPRESSED: 'binary_compressed'>
        )
        """

        if self.fields != other.fields:
            raise ValueError(
                "add: Can't concatenate point clouds with different fields. "
                f"({self.fields} vs. {other.fields})"
            )
        if self.types != other.types:
            raise ValueError(
                "add: Can't concatenate point clouds with different types. "
                f"({self.types} vs. {other.types})"
            )

        points = self.points + other.points
        metadata = self.metadata.derive(
            points=points,
            width=points,
            height=1,
            viewpoint=_merge_viewpoints([self.metadata.viewpoint, other.metadata.viewpoint]),
            data=Encoding.BINARY_COMPRESSED,
            origin=None,
        )

        return PointCloud(metadata, np.concatenate([self.pc_data, other.pc_data]))

    def __getitem__(
        self, subscript: Union[slice, str, list[str], tuple[str, ...], npt.NDArray[np.bool_]]
    ) -> PointCloud:
        """Returns a point cloud with only the points that match the subscript

        A slice or boolean mask selects a subset of points from the same
        scan, so `viewpoint` and the encoding always carry over unchanged;
        `height` resets to 1 since an arbitrary subset of points isn't
        guaranteed to form a valid 2D grid. Selecting by field name doesn't
        touch which points exist, so every metadata field other than
        `fields`/`size`/`type`/`count` carries over unchanged, `height`
        included.

        Args:
            subscript (Union[slice, npt.NDArray[np.bool_]]): Subscript to match.

        Returns:
            PointCloud: Point cloud with only the points that match the subscript.

        >>> pc = PointCloud.from_xyz_points(np.random.rand(10000, 3))

        >>> pc[3:8]
        PointCloud(
            fields=('x', 'y', 'z') size=(4, 4, 4) type=('F', 'F', 'F') count=(1, 1, 1) points=5
            width=5 height=1 version='0.7' viewpoint=(0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0)
            data=<Encoding.BINARY_COMPRESSED: 'binary_compressed'>
        )

        >>> mask = (pc.pc_data["x"] > 0.5) & (pc.pc_data["y"] < 0.5)
        >>> pc[mask]
        PointCloud(
            fields=('x', 'y', 'z') size=(4, 4, 4) type=('F', 'F', 'F') count=(1, 1, 1) points=2593
            width=2593 height=1 version='0.7' viewpoint=(0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0)
            data=<Encoding.BINARY_COMPRESSED: 'binary_compressed'>
        )

        >>> pc[("x", "y")]
        PointCloud(
            fields=('x', 'y') size=(4, 4) type=('F', 'F') count=(1, 1) points=10000
            width=10000 height=1 version='0.7' viewpoint=(0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0)
            data=<Encoding.BINARY_COMPRESSED: 'binary_compressed'>
        )
        """

        if isinstance(subscript, slice):
            selected = np.arange(self.points)[subscript]
            if self._lazy_store is not None:
                return self.crop(selected)

            # Copy rather than leave a view: a crop is its own object, so
            # writing into it must not spill back into the source cloud.
            pc_data = self.pc_data[subscript].copy()
            metadata = self._crop_metadata(selected, len(pc_data))
        elif isinstance(subscript, np.ndarray):
            index = subscript.squeeze()
            if index.ndim != 1:
                raise ValueError(f"Mask array must be 1-dimensional but got {index.ndim}")

            if index.dtype == np.bool_:
                # A boolean mask over the old rows; either a selected or an
                # unselected point stays absent. A NaN-valued point that the
                # mask keeps is data, not an absence.
                return self.crop(np.flatnonzero(index))

            if not np.issubdtype(index.dtype, np.integer):
                raise ValueError(f"Mask array must be boolean or integer, got {index.dtype}")

            return self.crop(index.astype(np.intp))
        elif isinstance(subscript, str) or all(isinstance(s, str) for s in cast(tuple, subscript)):
            if isinstance(subscript, str):
                subscript = (subscript,)

            subscript = cast(tuple, subscript)

            if not np.isin(subscript, self.fields).all():
                raise ValueError(f"Invalid field name(s): {subscript}")

            selected_types = [self.pc_data[field].dtype for field in subscript]
            pcd_types_and_sizes = [NUMPY_TYPE_TO_PCD_TYPE[dt] for dt in selected_types]
            metadata = self.metadata.derive(
                fields=subscript,
                size=tuple(size for _, size in pcd_types_and_sizes),
                type=tuple(pcd_type for pcd_type, _ in pcd_types_and_sizes),
                count=(1,) * len(subscript),
            )
            pc_data = _compose_pc_data(tuple(self.pc_data[field] for field in subscript), metadata)
        else:
            raise ValueError(f"Invalid subscript type: {type(subscript).__name__}")

        return PointCloud(metadata, pc_data)

    def _crop_metadata(self, selected: npt.NDArray[np.int_], points: int) -> MetaData:
        """Builds metadata for a crop that selected `selected` source rows.

        Keeps a whole-row window organized (so a narrow crop still reports
        how many rows and columns it covers), records each surviving point's
        position in the original cloud, and never reindexes shared
        coordinates: two points are distinct physical cells regardless of
        whether they project to the same display pixel.
        """

        root_origin = (
            self.metadata.origin if self.metadata.origin is not None else tuple(range(self.points))
        )
        origin = tuple(root_origin[index] for index in selected)

        if self._is_whole_row_window(selected):
            width = self.metadata.width
            height = points // width if width > 0 else 1
        else:
            width = points
            height = 1

        return self.metadata.derive(points=points, width=width, height=height, origin=origin)

    def _is_whole_row_window(self, selected: npt.NDArray[np.int_]) -> bool:
        """True if `selected` is a run of complete rows of the source grid."""

        width = self.metadata.width
        if self.metadata.height <= 1 or width <= 0 or len(selected) == 0:
            return False

        if selected[0] % width != 0 or len(selected) % width != 0:
            return False

        return bool(np.all(np.diff(selected) == 1))

    @property
    def origin(self) -> Optional[Tuple[int, ...]]:
        """Positions of this cloud's points in the cloud it was cropped from.

        Returns `None` when point provenance wasn't tracked (the cloud was
        built from scratch or concatenated rather than selected out of
        another one). For a crop, each entry is the row index of the
        corresponding point in the original cloud, so the crop can be mapped
        back onto the source.
        """

        return self.metadata.origin

    def __str__(self) -> str:
        return f"PointCloud({self.metadata})"

    def __len__(self) -> int:
        return self.points
