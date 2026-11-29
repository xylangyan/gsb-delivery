"""Ticket-aware partitioned zonal statistics.

This module provides a small ledger for rasters that are assembled from
multiple tiles and versions while quality-control (QC) tickets are still
arriving.  It is deliberately separate from :func:`rasterstats.zonal_stats`:
the classic single-raster sampling rules (pixel centre or ``all_touched``)
are unchanged.

Concepts
--------
tile
    A raster registered under a ``(tile_id, version)`` key.  Raw row and
    column numbers are zero based.

field
    A geometry together with a new tile, an old tile and the source coverage
    windows for both.  A valid new pixel wins.  Where the new tile has no
    value (nodata, masked or not covered by its source window) the old tile
    may fill the gap.

ticket
    A QC no-fill instruction.  Its geometry only applies inside the named
    new-tile pixel.  While a ticket is active it removes the covered part
    from both new and old sources.  A revoke ticket names the original
    ticket and follows it in business-sequence order.

Reports can be requested *as of* a business sequence.  Event replay is
ordered by sequence, not by arrival, so late tickets, revokes that arrive
before their original and re-sent records are all handled deterministically.
"""

from __future__ import annotations

import math
from collections import OrderedDict
from collections.abc import Hashable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from affine import Affine
from shapely import wkt
from shapely.geometry import GeometryCollection, MultiPolygon, Polygon, box, shape
from shapely.ops import unary_union

from rasterstats.utils import rasterize_geom  # noqa: F401  (public re-export)

EPS = 1e-12


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------
def _is_revoke(action: Any) -> bool:
    if action is None:
        return False
    return str(action).strip().lower() in {
        "revoke",
        "revoked",
        "cancel",
        "cancelled",
        "canceled",
        "void",
        "withdraw",
        "withdrawn",
        "undo",
    }


def _parse_geometry(value: Any) -> Polygon | MultiPolygon | GeometryCollection:
    """Turn a bbox, GeoJSON mapping, WKT string or shapely geometry into one."""
    if value is None:
        return None
    if hasattr(value, "geom_type"):
        return value
    if isinstance(value, Mapping):
        # A common shorthand: {"xmin": ..., "ymin": ..., "xmax": ..., "ymax": ...}
        keys = set(value)
        if {"xmin", "ymin", "xmax", "ymax"} <= keys:
            return box(value["xmin"], value["ymin"], value["xmax"], value["ymax"])
        if {"left", "bottom", "right", "top"} <= keys:
            return box(value["left"], value["bottom"], value["right"], value["top"])
        return shape(value)
    if isinstance(value, str):
        return wkt.loads(value)
    if isinstance(value, (tuple, list)):
        if len(value) == 4 and all(isinstance(v, (int, float)) for v in value):
            return box(*value)
        if len(value) == 2 and all(
            isinstance(v, (tuple, list)) and len(v) in (2, 4) for v in value
        ):
            # ((xmin, ymin), (xmax, ymax)) or ((xmin, xmax), (ymin, ymax))
            (x0, y0), (x1, y1) = value
            return box(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
    raise ValueError(f"Can't interpret {value!r} as a ticket geometry")


def _geometry_area(geom: Any) -> float:
    if geom is None or geom.is_empty:
        return 0.0
    try:
        return float(geom.area)
    except (AttributeError, ValueError):
        return 0.0


def _safe_intersection(a: Any, b: Any):
    if a is None or b is None or a.is_empty or b.is_empty:
        return Polygon()
    try:
        return a.intersection(b)
    except Exception:
        if a.is_valid and b.is_valid:
            return a.buffer(0).intersection(b.buffer(0))
        return Polygon()


def _safe_difference(a: Any, b: Any):
    if a is None or a.is_empty:
        return Polygon()
    if b is None or b.is_empty:
        return a
    try:
        return a.difference(b)
    except Exception:
        if a.is_valid and b.is_valid:
            return a.buffer(0).difference(b.buffer(0))
        return a


def _union(geoms: Iterable[Any]):
    geoms = [g for g in geoms if g is not None and not g.is_empty]
    if not geoms:
        return Polygon()
    if len(geoms) == 1:
        return geoms[0]
    return unary_union(geoms)


def _as_window(window: Any, shape_: tuple[int, int] | None = None):
    """Normalise a rasterio-style window to ((r0, r1), (c0, c1))."""
    if window is None:
        return None
    if hasattr(window, "row_off") and hasattr(window, "col_off"):
        r0 = round(window.row_off)
        c0 = round(window.col_off)
        r1 = r0 + round(window.height)
        c1 = c0 + round(window.width)
        window = ((r0, r1), (c0, c1))
    (r0, r1), (c0, c1) = window
    r0, r1, c0, c1 = int(r0), int(r1), int(c0), int(c1)
    if r1 < r0:
        r0, r1 = r1, r0
    if c1 < c0:
        c0, c1 = c1, c0
    if shape_ is not None:
        rows, cols = shape_
        r0 = max(0, min(r0, rows))
        r1 = max(0, min(r1, rows))
        c0 = max(0, min(c0, cols))
        c1 = max(0, min(c1, cols))
    return ((r0, r1), (c0, c1))


def _window_intersects(a, b) -> bool:
    if a is None or b is None:
        return False
    return not (
        a[0][1] <= b[0][0]
        or b[0][1] <= a[0][0]
        or a[1][1] <= b[1][0]
        or b[1][1] <= a[1][0]
    )


def _merge_windows(a, b):
    """Smallest window containing both windows."""
    if a is None:
        return b
    if b is None:
        return a
    return (
        (min(a[0][0], b[0][0]), max(a[0][1], b[0][1])),
        (min(a[1][0], b[1][0]), max(a[1][1], b[1][1])),
    )


def _geometry_window(geom: Any, affine: Affine, shape_: tuple[int, int]):
    """A zero-based pixel window covering a geometry.

    The geometry corners are pushed through the inverse transform.  This also
    works for sheared or rotated tiles where using the CRS bounds directly
    would be wrong.
    """
    rows, cols = shape_
    minx, miny, maxx, maxy = geom.bounds
    corners = [
        (minx, miny),
        (minx, maxy),
        (maxx, miny),
        (maxx, maxy),
    ]
    inv = ~affine
    cvals = []
    rvals = []
    for x, y in corners:
        c, r = inv * (x, y)
        cvals.append(c)
        rvals.append(r)
    r0 = max(0, math.floor(min(rvals)) - 1)
    r1 = min(rows, math.ceil(max(rvals)) + 1)
    c0 = max(0, math.floor(min(cvals)) - 1)
    c1 = min(cols, math.ceil(max(cvals)) + 1)
    return ((r0, r1), (c0, c1))


def _pixel_polygon(affine: Affine, row: int, col: int):
    """Polygon of a zero-based pixel under an affine transform."""
    return Polygon(
        [
            affine * (col, row),
            affine * (col + 1, row),
            affine * (col + 1, row + 1),
            affine * (col, row + 1),
        ]
    )


def _normalise_block_size(block_size, shape_):
    """Normalise a block size to ``(rows, cols)``.

    Accepts an int (square blocks), a ``(rows, cols)`` pair, or a rasterio
    windows.Window.
    """
    if block_size is None:
        return tuple(shape_)
    if isinstance(block_size, (int, np.integer)):
        return (int(block_size), int(block_size))
    if hasattr(block_size, "height") and hasattr(block_size, "width"):
        return (int(block_size.height), int(block_size.width))
    block_size = tuple(block_size)
    if len(block_size) == 1:
        return (int(block_size[0]), int(block_size[0]))
    return (int(block_size[0]), int(block_size[1]))


def _tile_key(tile_id: Hashable, version: Any = 1) -> tuple[Hashable, Any]:
    return (tile_id, version)


@dataclass(frozen=True)
class TileKey:
    """Public ``(tile_id, version)`` key."""

    tile_id: Hashable
    version: Any = 1

    def __iter__(self):
        yield self.tile_id
        yield self.version

    def __repr__(self):  # pragma: no cover - cosmetic
        return f"TileKey({self.tile_id!r}, {self.version!r})"


# ---------------------------------------------------------------------------
# tiles and block access
# ---------------------------------------------------------------------------
class _Tile:
    def __init__(
        self,
        key,
        *,
        array=None,
        raster=None,
        affine=None,
        nodata=None,
        band=1,
        block_size=None,
        ledger=None,
    ):
        self.key = key
        self.band = int(band)
        self.ledger = ledger
        self.blocks: dict[tuple[int, int], Any] = {}
        self.read_count = 0
        self._src = None
        self._owns_src = True

        source = raster if raster is not None else array
        if source is None:
            raise ValueError("A tile needs `raster`/`array` data")

        if isinstance(source, np.ndarray):
            arr = source
            if arr.ndim == 3:
                arr = arr[self.band - 1]
            if arr.ndim != 2:
                raise ValueError("Tile arrays must be 2D or (band, row, col)")
            self.array = arr
            self.shape = tuple(arr.shape)
            if affine is None:
                # North-up unit pixels with the origin at zero.  Callers with a
                # georeferenced array should always pass the affine explicitly.
                affine = Affine(1, 0, 0, 0, -1, self.shape[0])
            elif isinstance(affine, (tuple, list)) and len(affine) == 6:
                affine = Affine.from_gdal(*affine)
            self.affine = affine
            self.nodata = nodata
            # In-memory tiles have no native block layout; treat the whole
            # array as one block unless the caller asks for finer caching.
            self._block_shape = _normalise_block_size(block_size, self.shape)
        else:
            import rasterio

            if hasattr(source, "read") and hasattr(source, "height"):
                # An already-open rasterio dataset (or compatible reader).
                self._src = source
                self._owns_src = False
            else:
                self._src = rasterio.open(source, "r")
                self._owns_src = True
            self.shape = (self._src.height, self._src.width)
            self.affine = self._src.transform
            self.nodata = self._src.nodata if nodata is None else nodata
            self.array = None
            if block_size is not None:
                self._block_shape = _normalise_block_size(block_size, self.shape)
            else:
                try:
                    self._block_shape = tuple(self._src.block_shapes[self.band - 1])
                except (AttributeError, IndexError, TypeError):
                    self._block_shape = self.shape
        br, bc = int(self._block_shape[0]), int(self._block_shape[1])
        if br <= 0 or bc <= 0:
            raise ValueError("block_size entries must be positive")
        self._block_shape = (br, bc)

    @property
    def block_shape(self):
        return self._block_shape

    @property
    def n_blocks(self):
        rows, cols = self.shape
        br, bc = self._block_shape
        return (math.ceil(rows / br), math.ceil(cols / bc))

    def block_window(self, block_row: int, block_col: int):
        br, bc = self._block_shape
        rows, cols = self.shape
        r0 = block_row * br
        c0 = block_col * bc
        r1 = min(rows, r0 + br)
        c1 = min(cols, c0 + bc)
        return ((r0, r1), (c0, c1))

    def blocks_for_window(self, window) -> list[tuple[int, int]]:
        window = _as_window(window, self.shape)
        if window is None:
            return []
        (r0, r1), (c0, c1) = window
        if r1 <= r0 or c1 <= c0:
            return []
        br, bc = self._block_shape
        br0 = r0 // br
        br1 = (r1 - 1) // br
        bc0 = c0 // bc
        bc1 = (c1 - 1) // bc
        return [
            (br_i, bc_j) for br_i in range(br0, br1 + 1) for bc_j in range(bc0, bc1 + 1)
        ]

    def window_for_blocks(self, blocks: Iterable[tuple[int, int]]):
        blocks = list(blocks)
        if not blocks:
            return ((0, 0), (0, 0))
        brs = [b[0] for b in blocks]
        bcs = [b[1] for b in blocks]
        br0, br1 = min(brs), max(brs)
        bc0, bc1 = min(bcs), max(bcs)
        start = self.block_window(br0, bc0)
        end = self.block_window(br1, bc1)
        return ((start[0][0], end[0][1]), (start[1][0], end[1][1]))

    def window_for_source(self, window):
        """Block-aligned read window covering a source window."""
        return self.window_for_blocks(self.blocks_for_window(window))

    def load_block(self, block_row: int, block_col: int):
        key = (block_row, block_col)
        if key in self.blocks:
            return self.blocks[key]

        window = self.block_window(block_row, block_col)
        (r0, r1), (c0, c1) = window
        if r1 <= r0 or c1 <= c0:
            arr = np.empty((0, 0), dtype=float)
        elif self._src is not None:
            try:
                arr = self._src.read(self.band, window=window, masked=True)
            except Exception:
                arr = self._src.read(self.band, window=window)
        else:
            arr = self.array[r0:r1, c0:c1]

        self.blocks[key] = arr
        self.read_count += 1
        if self.ledger is not None:
            self.ledger._record_read(self.key, key, window)
        return arr

    def ensure_window(self, window):
        for block in self.blocks_for_window(window):
            self.load_block(*block)

    def invalidate_blocks(self, blocks: Iterable[tuple[int, int]]):
        for block in blocks:
            self.blocks.pop(tuple(block), None)

    def value(self, row: int, col: int):
        rows, cols = self.shape
        if row < 0 or col < 0 or row >= rows or col >= cols:
            return None
        br, bc = self._block_shape
        block = self.load_block(row // br, col // bc)
        lr = row % br
        lc = col % bc
        if lr >= block.shape[0] or lc >= block.shape[1]:
            return None
        value = block[lr, lc]
        if np.ma.isMaskedArray(block) and bool(np.ma.getmaskarray(block)[lr, lc]):
            return None
        if isinstance(value, np.ma.core.MaskedConstant):
            return None
        if np.isscalar(value):
            try:
                if np.isnan(value):
                    return None
            except TypeError:
                pass
        if self.nodata is not None:
            try:
                if value == self.nodata:
                    return None
            except (TypeError, ValueError):
                pass
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return value

    def close(self):
        if self._src is not None:
            if getattr(self, "_owns_src", True):
                self._src.close()
            self._src = None


# ---------------------------------------------------------------------------
# records
# ---------------------------------------------------------------------------
@dataclass
class FieldSpec:
    field_id: Hashable
    geometry: Any
    new_tile: tuple[Hashable, Any]
    old_tile: tuple[Hashable, Any] | None = None
    new_window: Any = None
    old_window: Any = None
    properties: dict = field(default_factory=dict)


@dataclass
class BlockTicket:
    ticket_id: Hashable
    sequence: Any
    tile: tuple[Hashable, Any]
    row: int
    col: int
    geometry: Any = None
    stream: Hashable = "default"
    properties: dict = field(default_factory=dict)
    action: str = "block"
    x_range: tuple[float, float] | None = None

    @property
    def kind(self):
        return "block"

    @property
    def xrange(self):
        return self.x_range


@dataclass
class RevokeTicket:
    ticket_id: Hashable
    sequence: Any
    target: Hashable
    stream: Hashable = "default"
    properties: dict = field(default_factory=dict)
    action: str = "revoke"

    @property
    def kind(self):
        return "revoke"


def _signature(obj: Any):
    if isinstance(obj, BlockTicket):
        geom = obj.geometry
        geom_key = geom.wkb if geom is not None and hasattr(geom, "wkb") else geom
        return (
            "block",
            obj.ticket_id,
            obj.sequence,
            obj.tile,
            obj.row,
            obj.col,
            geom_key,
            obj.stream,
        )
    if isinstance(obj, RevokeTicket):
        return ("revoke", obj.ticket_id, obj.sequence, obj.target, obj.stream)
    return repr(obj)


# ---------------------------------------------------------------------------
# ledger
# ---------------------------------------------------------------------------
class PartitionLedger:
    """A registry of tiles, fields and QC tickets.

    Parameters
    ----------
    block_size : (rows, cols), optional
        Block size used for array-backed tiles.  File-backed tiles default to
        their native rasterio block shape.  Blocks are the unit of physical
        body reads during incremental updates.
    """

    def __init__(self, block_size=None):
        self.default_block_size = block_size
        self._tiles: OrderedDict[tuple[Hashable, Any], _Tile] = OrderedDict()
        self._fields: OrderedDict[Hashable, FieldSpec] = OrderedDict()
        self._events: OrderedDict[tuple[Hashable, Any], Any] = OrderedDict()
        self._revision = 0
        self._started = False
        self._report_cache = {}
        self._read_log: list[dict] = []
        self._active_read_log: list[dict] | None = None
        self._dirty_blocks: dict[tuple, set[tuple[int, int]]] = {}
        self._report_reads: list[dict] = []
        self.last_reads: list[dict] = []
        self.read_count = 0

    # -- tile registration -------------------------------------------------
    def register_tile(
        self,
        tile_id,
        version=1,
        raster=None,
        array=None,
        affine=None,
        nodata=None,
        band=1,
        block_size=None,
        path=None,
        transform=None,
        src=None,
        **kwargs,
    ):
        """Register a raster under ``(tile_id, version)``.

        ``raster`` may be a path or a numpy array.  ``path``/``src`` are
        accepted as aliases.  Arrays need an ``affine`` (``transform`` is an
        alias); a north-up unit-pixel transform is used when it is omitted.
        """
        if raster is None:
            raster = array
        if raster is None:
            raster = path
        if raster is None:
            raster = src
        if raster is None:
            raster = kwargs.pop("dataset", None)
        if raster is None:
            raise ValueError("register_tile requires a raster path or array")
        if affine is None:
            affine = transform
        if (
            version is None
            and isinstance(tile_id, tuple)
            and len(tile_id) == 2
            and _tile_key(tile_id[0], tile_id[1]) not in self._tiles
            and tile_id not in self._tiles
        ):
            tile_id, version = tile_id
        if version is None:
            version = 1
        if isinstance(tile_id, tuple) and len(tile_id) == 2:
            existing = _tile_key(tile_id[0], tile_id[1])
            if existing in self._tiles or version == tile_id[1]:
                key = existing
            else:
                key = _tile_key(tile_id, version)
        else:
            key = _tile_key(tile_id, version)
        if block_size is None:
            block_size = self.default_block_size
        tile = _Tile(
            key,
            raster=raster,
            affine=affine,
            nodata=nodata,
            band=band,
            block_size=block_size,
            ledger=self,
        )
        old = self._tiles.get(key)
        if old is not None:
            old.close()
        self._tiles[key] = tile
        self._revision += 1
        self._report_cache.clear()
        return key

    add_tile = register_tile
    register_raster = register_tile
    add_raster = register_tile
    register_file = register_tile
    add_file = register_tile

    def tile(self, tile_id, version=None):
        key = self._resolve_tile(tile_id, version)
        return self._tiles[key]

    def _resolve_tile(self, tile_id, version=None):
        if isinstance(tile_id, TileKey):
            return _tile_key(tile_id.tile_id, tile_id.version)
        if isinstance(tile_id, _Tile):
            return tile_id.key
        if isinstance(tile_id, tuple) and len(tile_id) == 2:
            direct = _tile_key(tile_id[0], tile_id[1])
            if direct in self._tiles:
                return direct
            if version is None or version == tile_id[1]:
                return direct
        if version is not None:
            return _tile_key(tile_id, version)
        matches = [k for k in self._tiles if k[0] == tile_id]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise KeyError(f"No tile registered for {tile_id!r}")
        # newest version wins when the caller did not specify one
        try:
            matches.sort(key=lambda k: k[1])
        except TypeError:
            matches.sort(key=lambda k: repr(k[1]))
        return matches[-1]

    # -- field registration ------------------------------------------------
    def register_field(
        self,
        field_id,
        geometry,
        new_tile=None,
        old_tile=None,
        new_window=None,
        old_window=None,
        new_version=None,
        old_version=None,
        properties=None,
        max_window=False,
        **kwargs,
    ):
        """Register a field geometry and its new/old tile bindings.

        Source windows are used exactly as supplied.  Set ``max_window=True``
        to expand a partially supplied window to cover the whole field; this
        is useful when only the tile id versions are known and the caller
        wants the full field footprint.
        """
        if new_tile is None:
            new_tile = kwargs.pop("new", None)
        if old_tile is None:
            old_tile = kwargs.pop("old", None)
        if isinstance(new_tile, Mapping):
            new_window = new_window or new_tile.get("window")
            new_version = new_version or new_tile.get("version")
            new_tile = new_tile.get("tile_id", new_tile.get("tile", new_tile.get("id")))
        if isinstance(old_tile, Mapping):
            old_window = old_window or old_tile.get("window")
            old_version = old_version or old_tile.get("version")
            old_tile = old_tile.get("tile_id", old_tile.get("tile", old_tile.get("id")))
        if new_tile is None:
            raise ValueError("A field needs a new_tile")
        geom = _parse_geometry(geometry)
        nkey = self._resolve_tile(new_tile, new_version)
        okey = None if old_tile is None else self._resolve_tile(old_tile, old_version)
        if new_window is not None:
            new_window = _as_window(new_window, self._tiles[nkey].shape)
        else:
            new_window = _geometry_window(
                geom, self._tiles[nkey].affine, self._tiles[nkey].shape
            )
        if okey is not None:
            if old_window is not None:
                old_window = _as_window(old_window, self._tiles[okey].shape)
            else:
                old_window = _geometry_window(
                    geom, self._tiles[okey].affine, self._tiles[okey].shape
                )
        if max_window:
            full_new = _geometry_window(
                geom, self._tiles[nkey].affine, self._tiles[nkey].shape
            )
            new_window = _merge_windows(new_window, full_new)
            if okey is not None:
                full_old = _geometry_window(
                    geom, self._tiles[okey].affine, self._tiles[okey].shape
                )
                old_window = _merge_windows(old_window, full_old)
        spec = FieldSpec(
            field_id=field_id,
            geometry=geom,
            new_tile=nkey,
            old_tile=okey,
            new_window=new_window,
            old_window=old_window,
            properties=dict(properties or {}),
        )
        self._fields[field_id] = spec
        self._revision += 1
        self._report_cache.clear()
        return spec

    add_field = register_field
    register_plot = register_field
    add_plot = register_field

    # -- tickets -----------------------------------------------------------
    def submit_ticket(
        self,
        sequence=None,
        ticket_id=None,
        tile_id=None,
        version=None,
        row=None,
        col=None,
        geometry=None,
        action="block",
        revokes=None,
        target=None,
        stream="default",
        properties=None,
        **kwargs,
    ):
        """Submit one QC record.

        Records may arrive in any order and may be re-sent.  ``sequence`` is
        the business sequence inside ``stream``; ``ticket_id`` is the
        independent ticket number.  For a revoke record, pass ``revokes`` (or
        ``target``) with the original ticket number.
        """
        sequence = _first(
            sequence,
            kwargs.pop("seq", None),
            kwargs.pop("sequence_no", None),
            kwargs.pop("ticket_seq", None),
            kwargs.pop("ticket_sequence", None),
            kwargs.pop("business_seq", None),
            kwargs.pop("business_no", None),
            kwargs.pop("business_sequence", None),
            kwargs.pop("order", None),
        )
        if sequence is None:
            raise ValueError("A ticket needs a business sequence")
        ticket_id = _first(
            ticket_id,
            kwargs.pop("id", None),
            kwargs.pop("ticket", None),
            kwargs.pop("ticket_no", None),
            kwargs.pop("ticket_number", None),
            kwargs.pop("ticket_key", None),
            kwargs.pop("number", None),
        )
        if ticket_id is None:
            ticket_id = sequence
        action = _first(kwargs.pop("type", None), kwargs.pop("kind", None), action)
        revokes = _first(
            revokes,
            target,
            kwargs.pop("original", None),
            kwargs.pop("original_ticket", None),
            kwargs.pop("original_id", None),
            kwargs.pop("original_sequence", None),
            kwargs.pop("revokes_ticket", None),
            kwargs.pop("revoked_ticket", None),
            kwargs.pop("revoke", None),
            kwargs.pop("target_ticket", None),
            kwargs.pop("ticket_ref", None),
        )
        if revokes is not None or _is_revoke(action):
            if revokes is None:
                raise ValueError("A revoke ticket needs the original ticket id")
            event = RevokeTicket(
                ticket_id=ticket_id,
                sequence=sequence,
                target=revokes,
                stream=stream,
                properties=dict(properties or {}),
                action="revoke",
            )
        else:
            if tile_id is None:
                tile_id = kwargs.pop("tile", None)
            if tile_id is None:
                tile_id = kwargs.pop("tile_key", None)
            if tile_id is None:
                raise ValueError("A block ticket needs a tile_id")
            if row is None or col is None:
                cell = kwargs.pop("cell", None) or kwargs.pop("pixel", None)
                if cell is None:
                    cell = kwargs.pop("rowcol", None)
                if cell is not None:
                    if isinstance(cell, Mapping):
                        row = cell.get("row", cell.get("r"))
                        col = cell.get("col", cell.get("column", cell.get("c")))
                    else:
                        row, col = cell
            if row is None or col is None:
                row = kwargs.pop("row_no", row)
                col = kwargs.pop("col_no", kwargs.pop("column", col))
            if row is None or col is None:
                raise ValueError("A block ticket needs its new-tile row and column")
            x_range = _first(
                kwargs.pop("x_range", None),
                kwargs.pop("xrange", None),
                kwargs.pop("x_span", None),
            )
            if isinstance(x_range, str) and x_range.strip().startswith(("[", "(")):
                parts = [
                    float(v) for v in x_range.strip("[]() ").replace(",", " ").split()
                ]
                x_range = (min(parts), max(parts))
            if x_range is not None and not isinstance(x_range, Mapping):
                x0, x1 = x_range
                x_range = (min(float(x0), float(x1)), max(float(x0), float(x1)))
            geometry = _first(
                geometry,
                kwargs.pop("geom", None),
                kwargs.pop("region", None),
                kwargs.pop("bounds", None),
                kwargs.pop("extent", None),
            )
            geom = _parse_geometry(geometry)
            if geom is None and x_range is not None:
                # An x-range on a named pixel: build the pixel-clipped strip.
                key = self._resolve_tile(tile_id, version)
                pixel = _pixel_polygon(self._tiles[key].affine, int(row), int(col))
                miny, maxy = pixel.bounds[1], pixel.bounds[3]
                geom = box(x_range[0], miny, x_range[1], maxy)
            key = self._resolve_tile(tile_id, version)
            event = BlockTicket(
                ticket_id=ticket_id,
                sequence=sequence,
                tile=key,
                row=int(row),
                col=int(col),
                geometry=geom,
                stream=stream,
                properties=dict(properties or {}),
                action="block",
                x_range=x_range if not isinstance(x_range, Mapping) else None,
            )
        self._ingest(event)
        return event

    add_ticket = submit_ticket
    submit = submit_ticket
    add = submit_ticket

    def revoke_ticket(
        self,
        sequence=None,
        ticket_id=None,
        revokes=None,
        target=None,
        stream="default",
        **kwargs,
    ):
        return self.submit_ticket(
            sequence=sequence,
            ticket_id=ticket_id,
            revokes=_first(revokes, target, kwargs.pop("original", None)),
            action="revoke",
            stream=stream,
            **kwargs,
        )

    revoke = revoke_ticket
    cancel_ticket = revoke_ticket

    def add_event(self, record: Mapping):
        """Submit a ticket from a mapping (convenient for JSON payloads)."""
        rec = dict(record)
        return self.submit_ticket(**rec)

    submit_event = add_event
    ingest = add_event

    def _ingest(self, event):
        key = (event.stream, event.sequence)
        existing = self._events.get(key)
        if existing is not None:
            if _signature(existing) == _signature(event):
                return False
            raise ValueError(
                f"sequence {event.sequence!r} already has a different ticket"
            )

        before = self._current_regions(event.stream)
        self._events[key] = event
        self._revision += 1
        self._report_cache.clear()
        after = self._current_regions(event.stream)
        self._apply_incremental_reads(before, after)
        return True

    # -- event replay ------------------------------------------------------
    def _sequence(self, stream="default"):
        seqs = [seq for (s, seq) in self._events if s == stream]
        if not seqs:
            return 0
        try:
            return max(seqs)
        except TypeError:
            return max(seqs, key=_sort_key)

    def _events_as_of(self, stream, sequence):
        events = [
            ev
            for (s, seq), ev in self._events.items()
            if s == stream and _sort_key(seq) <= _sort_key(sequence)
        ]
        events.sort(key=lambda ev: _sort_key(ev.sequence))
        return events

    def _active_tickets(self, stream="default", sequence=None):
        """Replay events in business order and return active block tickets."""
        if sequence is None:
            sequence = self._sequence(stream)
        active: OrderedDict[Hashable, BlockTicket] = OrderedDict()
        for event in self._events_as_of(stream, sequence):
            if isinstance(event, BlockTicket):
                active[event.ticket_id] = event
            else:
                target = event.target
                if target not in active:
                    # A revoke may name the original ticket by its business
                    # sequence rather than by its independent ticket number.
                    for ticket in active.values():
                        if ticket.sequence == target:
                            target = ticket.ticket_id
                            break
                active.pop(target, None)
        return list(active.values())

    def _ticket_region(self, ticket: BlockTicket):
        tile = self._tiles.get(ticket.tile)
        if tile is None:
            raise KeyError(f"Ticket {ticket.ticket_id!r} references unknown tile")
        if ticket.row < 0 or ticket.col < 0:
            return Polygon()
        pixel = _pixel_polygon(tile.affine, ticket.row, ticket.col)
        if ticket.geometry is None:
            return pixel
        return _safe_intersection(pixel, ticket.geometry)

    def _current_regions(self, stream):
        """Map tile key -> union of currently blocked ticket regions."""
        regions: dict[tuple, list] = {}
        for ticket in self._active_tickets(stream):
            try:
                region = self._ticket_region(ticket)
            except KeyError:
                continue
            if _geometry_area(region) > EPS:
                regions.setdefault(ticket.tile, []).append(region)
        return {key: _union(geoms) for key, geoms in regions.items()}

    def _apply_incremental_reads(self, before, after):
        """Invalidate only blocks touched by a real change in block state.

        Body reads are deferred until the revised report is actually requested,
        so re-sending an unchanged record performs no reads at all.  The old
        tile is immutable, so ticket changes never invalidate old-tile blocks.
        """
        if not self._started:
            return
        keys = set(before) | set(after)
        changed = {}
        for key in keys:
            b = before.get(key, Polygon())
            a = after.get(key, Polygon())
            diff = _union([_safe_difference(a, b), _safe_difference(b, a)])
            if _geometry_area(diff) > EPS:
                changed[key] = diff
        if not changed:
            return

        self.last_reads = []
        seen = set()
        for spec in self._fields.values():
            if spec.new_tile not in changed:
                continue
            region = _safe_intersection(changed[spec.new_tile], spec.geometry)
            if _geometry_area(region) <= EPS:
                continue
            tile = self._tiles[spec.new_tile]
            window = spec.new_window
            if window is None:
                window = _geometry_window(spec.geometry, tile.affine, tile.shape)
            blocks = set(tile.blocks_for_window(window))
            changed_blocks = _blocks_for_geometry(tile, region, candidates=blocks)
            for block in sorted(changed_blocks):
                if (spec.new_tile, block) in seen:
                    continue
                seen.add((spec.new_tile, block))
                tile.invalidate_blocks([block])
                self._dirty_blocks.setdefault(spec.new_tile, set()).add(block)

    # -- reports -----------------------------------------------------------
    def report(
        self,
        sequence=None,
        stream="default",
        fields=None,
        field_ids=None,
        as_of=None,
        work_order=None,
        **kwargs,
    ):
        """Return the field reports as of a business sequence.

        ``sequence=None`` means the current report.  ``as_of`` and
        ``work_order`` are accepted as aliases for the sequence.
        """
        sequence = _first(sequence, as_of, work_order, kwargs.pop("revision", None))
        if sequence is None:
            sequence = self._sequence(stream)
        if field_ids is None:
            field_ids = fields
        if field_ids is None:
            selected = list(self._fields)
        elif isinstance(field_ids, (str, bytes)) or not isinstance(field_ids, Iterable):
            selected = [field_ids]
        else:
            selected = list(field_ids)
        cache_key = (stream, sequence, self._revision, tuple(selected))
        if cache_key in self._report_cache:
            cached = self._report_cache[cache_key]
            return PartitionReport(
                [dict(item) for item in cached],
                sequence=sequence,
                read_count=0,
                reads=[],
            )

        before_reads = self.read_count
        self._report_reads = []
        self.last_reads = self._report_reads
        self._active_read_log = self._report_reads
        try:
            if not self._started:
                self._prime_fields(selected)
            else:
                self._read_dirty_blocks()
            active = self._active_tickets(stream, sequence)
            result = [
                self._compute_field(self._fields[fid], active, sequence)
                for fid in selected
            ]
            self._attach_read_windows(result, selected)
        finally:
            self._active_read_log = None
        self._started = True

        read_count = self.read_count - before_reads
        reads = list(self._report_reads)
        self._report_cache[cache_key] = result
        return PartitionReport(
            result, sequence=sequence, read_count=read_count, reads=reads
        )

    report_as_of = report
    get_report = report
    current_report = report
    snapshot = report
    stats = report
    partitioned_stats = report

    def _attach_read_windows(self, result, field_ids):
        """Report the windows physically read for this revision.

        The source coverage windows stay as registered; the read windows are
        derived from the blocks actually loaded for this report.  A cached or
        duplicate report therefore reports an empty read.
        """
        per_field_tiles: dict[Hashable, dict[tuple, set]] = {
            fid: {"new": set(), "old": set()} for fid in field_ids
        }
        for read in self._report_reads:
            read_tile = _tile_key(read["tile_id"], read["version"])
            block = tuple(read["block"])
            for fid in field_ids:
                field = self._fields[fid]
                for source, field_tile in (
                    ("new", field.new_tile),
                    ("old", field.old_tile),
                ):
                    if field_tile != read_tile:
                        continue
                    source_window = (
                        field.new_window if source == "new" else field.old_window
                    )
                    if source_window is None or _window_intersects(
                        read["window"], source_window
                    ):
                        per_field_tiles[fid][source].add(block)

        for item, fid in zip(result, field_ids):
            field = self._fields[fid]
            windows = {}
            for source in ("new", "old"):
                tile_key = field.new_tile if source == "new" else field.old_tile
                blocks = per_field_tiles[fid][source]
                windows[source] = (
                    self._tiles[tile_key].window_for_blocks(blocks)
                    if tile_key is not None and blocks
                    else None
                )
            item["new_read_window"] = windows["new"]
            item["old_read_window"] = windows["old"]
            item["read_window"] = dict(windows)
            item["read_windows"] = dict(windows)

    def _read_dirty_blocks(self):
        """Perform deferred body reads for blocks invalidated by a ticket."""
        if not self._dirty_blocks:
            return
        try:
            for tile_key, blocks in self._dirty_blocks.items():
                tile = self._tiles.get(tile_key)
                if tile is None:
                    continue
                for block in sorted(blocks):
                    tile.load_block(*block)
        finally:
            self._dirty_blocks.clear()

    def _prime_fields(self, field_ids):
        for fid in field_ids:
            field = self._fields[fid]
            for tile_key, window in (
                (field.new_tile, field.new_window),
                (field.old_tile, field.old_window),
            ):
                if tile_key is None:
                    continue
                tile = self._tiles[tile_key]
                if window is None:
                    window = _geometry_window(field.geometry, tile.affine, tile.shape)
                tile.ensure_window(window)

    def _compute_field(self, field: FieldSpec, active, sequence):
        new_tile = self._tiles[field.new_tile]
        old_tile = self._tiles[field.old_tile] if field.old_tile else None
        new_window = field.new_window
        if new_window is None:
            new_window = _geometry_window(
                field.geometry, new_tile.affine, new_tile.shape
            )
        old_window = field.old_window
        if old_tile is not None and old_window is None:
            old_window = _geometry_window(
                field.geometry, old_tile.affine, old_tile.shape
            )

        # Make sure the source windows are in memory.  On the first report
        # this is the full requested window; later ticket updates refresh only
        # the invalidated blocks (see ``_read_dirty_blocks``).
        new_tile.ensure_window(new_window)
        if old_tile is not None and old_window is not None:
            old_tile.ensure_window(old_window)

        parts: list[dict] = []
        new_footprints = []
        new_pixels = []

        (nr0, nr1), (nc0, nc1) = new_window
        for row in range(nr0, nr1):
            for col in range(nc0, nc1):
                pixel = _pixel_polygon(new_tile.affine, row, col)
                new_footprints.append(pixel)
                inter = _safe_intersection(field.geometry, pixel)
                if _geometry_area(inter) <= EPS:
                    continue
                new_pixels.append((row, col, pixel, inter))
                value = new_tile.value(row, col)
                if value is not None:
                    parts.append(
                        _part(
                            inter,
                            value,
                            new_tile.key,
                            "new",
                            row,
                            col,
                        )
                    )

        # Areas not supplied by a valid new pixel can be filled from the old
        # tile.  This includes nodata/masked new pixels and any part of the
        # field outside the new coverage window.
        fallback_regions = []
        for row, col, _pixel, inter in new_pixels:
            if new_tile.value(row, col) is None:
                fallback_regions.append(inter)
        if new_footprints:
            covered = _union(
                [_safe_intersection(field.geometry, p) for p in new_footprints]
            )
            outside = _safe_difference(field.geometry, covered)
            if _geometry_area(outside) > EPS:
                fallback_regions.append(outside)
        else:
            fallback_regions.append(field.geometry)

        fallback = _union(fallback_regions)
        if (
            old_tile is not None
            and old_window is not None
            and _geometry_area(fallback) > EPS
        ):
            (or0, or1), (oc0, oc1) = old_window
            for row in range(or0, or1):
                for col in range(oc0, oc1):
                    pixel = _pixel_polygon(old_tile.affine, row, col)
                    inter = _safe_intersection(fallback, pixel)
                    if _geometry_area(inter) <= EPS:
                        continue
                    value = old_tile.value(row, col)
                    if value is not None:
                        parts.append(
                            _part(
                                inter,
                                value,
                                old_tile.key,
                                "old",
                                row,
                                col,
                            )
                        )

        # Active ticket regions are removed from both new and old parts.
        blocked_records = []
        blocked_geoms = []
        for ticket in active:
            if ticket.tile != field.new_tile:
                continue
            region = _safe_intersection(self._ticket_region(ticket), field.geometry)
            if _geometry_area(region) <= EPS:
                continue
            blocked_geoms.append(region)
            blocked_records.append(
                {
                    "ticket_id": ticket.ticket_id,
                    "sequence": ticket.sequence,
                    "area": _geometry_area(region),
                }
            )
        blocked = _union(blocked_geoms)
        blocked_area = _geometry_area(blocked)
        blocking_tickets = [t for t in active if t.tile == field.new_tile]

        effective_parts = []
        for part in parts:
            remaining = _safe_difference(part["geometry"], blocked)
            if _geometry_area(remaining) <= EPS:
                continue
            item = dict(part)
            item["geometry"] = remaining
            item["area"] = _geometry_area(remaining)
            blockers = []
            for ticket, region in zip(blocking_tickets, blocked_geoms):
                if _geometry_area(_safe_intersection(remaining, region)) > EPS:
                    blockers.append(ticket.ticket_id)
            item["blocked_by"] = blockers
            effective_parts.append(item)

        area = float(sum(p["area"] for p in effective_parts))
        total = float(sum(p["area"] * p["value"] for p in effective_parts))
        mean = total / area if area > EPS else None

        provenance = [
            {
                "tile_id": p["tile"][0],
                "version": p["tile"][1],
                "tile": p["tile"],
                "source": p["source"],
                "row": p["row"],
                "col": p["col"],
                "column": p["col"],
                "value": p["value"],
                "area": p["area"],
                "blocked_by": p["blocked_by"],
                "active_tickets": p["blocked_by"],
            }
            for p in effective_parts
        ]
        # stable ordering makes historical reports easy to compare
        provenance.sort(key=lambda p: (p["source"], p["row"], p["col"], -p["area"]))

        sources = []
        for p in provenance:
            sources.append(
                {
                    "tile": (p["tile_id"], p["version"]),
                    "tile_id": p["tile_id"],
                    "version": p["version"],
                    "source": p["source"],
                    "row": p["row"],
                    "col": p["col"],
                    "value": p["value"],
                    "area": p["area"],
                }
            )

        # A complete per-source-pixel ledger, including pixels that the
        # tickets removed entirely.  This is what makes an old revision
        # inspectable even when its effective parts all belong to the other
        # source.
        pixel_state = []
        for part in parts:
            state = {
                "tile_id": part["tile"][0],
                "version": part["tile"][1],
                "tile": part["tile"],
                "source": part["source"],
                "row": part["row"],
                "col": part["col"],
                "value": part["value"],
                "area": part["area"],
                "blocked_by": [],
            }
            blocked_part = _safe_intersection(part["geometry"], blocked)
            blocked_amount = _geometry_area(blocked_part)
            if blocked_amount > EPS:
                state["blocked_area"] = blocked_amount
                state["effective_area"] = max(0.0, part["area"] - blocked_amount)
                for ticket, region in zip(blocking_tickets, blocked_geoms):
                    if (
                        _geometry_area(_safe_intersection(part["geometry"], region))
                        > EPS
                    ):
                        state["blocked_by"].append(ticket.ticket_id)
            else:
                state["blocked_area"] = 0.0
                state["effective_area"] = part["area"]
            state["used"] = any(
                p["tile"] == part["tile"]
                and p["row"] == part["row"]
                and p["col"] == part["col"]
                for p in effective_parts
            )
            pixel_state.append(state)
        pixel_state.sort(key=lambda p: (p["source"], p["row"], p["col"], -p["area"]))

        ticket_ids = [r["ticket_id"] for r in blocked_records]

        return FieldReport(
            {
                "field_id": field.field_id,
                "id": field.field_id,
                "plot_id": field.field_id,
                "sequence": sequence,
                # area aliases
                "valid_area": area,
                "effective_area": area,
                "area": area,
                "value_area": area,
                # area-weighted mean aliases
                "mean": mean,
                "area_weighted_mean": mean,
                "weighted_mean": mean,
                "mean_by_area": mean,
                "sum": total if area > EPS else None,
                "count": _count_parts(effective_parts),
                "valid_pixels": len(effective_parts),
                # windows
                "new_source_window": new_window,
                "old_source_window": old_window,
                "source_window": {"new": new_window, "old": old_window},
                "source_windows": {"new": new_window, "old": old_window},
                "new_window": new_window,
                "old_window": old_window,
                "new_read_window": new_tile.window_for_source(new_window),
                "old_read_window": (
                    old_tile.window_for_source(old_window)
                    if old_tile is not None and old_window is not None
                    else None
                ),
                "read_window": {
                    "new": new_tile.window_for_source(new_window),
                    "old": (
                        old_tile.window_for_source(old_window)
                        if old_tile is not None and old_window is not None
                        else None
                    ),
                },
                "read_windows": {
                    "new": new_tile.window_for_source(new_window),
                    "old": (
                        old_tile.window_for_source(old_window)
                        if old_tile is not None and old_window is not None
                        else None
                    ),
                },
                # provenance and blocking
                "provenance": provenance,
                "sources": sources,
                "pixel_sources": sources,
                "pixels": pixel_state,
                "pixel_state": pixel_state,
                "blocked": blocked_records,
                "blocked_by": ticket_ids,
                "blocked_by_tickets": ticket_ids,
                "no_fill_tickets": ticket_ids,
                "blocked_area": blocked_area,
            }
        )

    def history(self, stream="default", field_ids=None):
        """Return reports for every business sequence in ``stream``."""
        seqs = sorted((seq for (s, seq) in self._events if s == stream), key=_sort_key)
        return [self.report(seq, stream=stream, field_ids=field_ids) for seq in seqs]

    revisions = history

    def close(self):
        for tile in self._tiles.values():
            tile.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    # -- read accounting ---------------------------------------------------
    def _record_read(self, tile_key, block, window):
        self.read_count += 1
        entry = {
            "tile_id": tile_key[0],
            "version": tile_key[1],
            "block": tuple(block),
            "window": window,
        }
        self._read_log.append(entry)
        if self._active_read_log is not None:
            self._active_read_log.append(entry)


# ---------------------------------------------------------------------------
# result container and functional entry point
# ---------------------------------------------------------------------------
class PartitionReport(list):
    """List of field reports with report-level metadata.

    Items can still be accessed by position.  A field id also works:
    ``report["A"]`` returns the report for that field.
    """

    def __init__(self, items=(), sequence=None, read_count=0, reads=None):
        super().__init__(items)
        self.sequence = sequence
        self.read_count = read_count
        self.reads = list(reads or [])

    def __getitem__(self, key):
        if isinstance(key, (int, slice)):
            return super().__getitem__(key)
        for item in self:
            if item.get("field_id") == key or item.get("id") == key:
                return item
        raise KeyError(key)

    def get(self, key, default=None):
        try:
            return self[key]
        except KeyError:
            return default

    def by_id(self):
        return {item.get("field_id", item.get("id")): item for item in self}

    @property
    def fields(self):
        return list(self)


class FieldReport(dict):
    """A field report that also supports attribute access."""

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


def _part(geometry, value, tile, source, row, col):
    return {
        "geometry": geometry,
        "value": value,
        "tile": tile,
        "source": source,
        "row": row,
        "col": col,
        "area": _geometry_area(geometry),
        "blocked_by": [],
    }


def _count_parts(parts):
    # Distinct source pixels that supplied any effective area.
    return len({(p["tile"], p["row"], p["col"]) for p in parts})


def _blocks_for_geometry(tile: _Tile, geom, candidates=None):
    """Blocks under a geometry (optionally restricted to candidates).

    The geometry's corner coordinates are mapped back to zero-based pixel
    coordinates, which keeps the test correct for sheared and rotated tiles.
    """
    if geom is None or geom.is_empty:
        return set()
    if candidates is None:
        candidates = set(
            tile.blocks_for_window(((0, tile.shape[0]), (0, tile.shape[1])))
        )
    result = set()
    minx, miny, maxx, maxy = geom.bounds
    inv = ~tile.affine
    corners = [(minx, miny), (minx, maxy), (maxx, miny), (maxx, maxy)]
    rc = [inv * (x, y) for x, y in corners]
    cvals = [p[0] for p in rc]
    rvals = [p[1] for p in rc]
    r0 = max(0, math.floor(min(rvals)))
    r1 = min(tile.shape[0], math.ceil(max(rvals)) + 1)
    c0 = max(0, math.floor(min(cvals)))
    c1 = min(tile.shape[1], math.ceil(max(cvals)) + 1)
    if r1 <= r0 or c1 <= c0:
        return result
    br, bc = tile.block_shape
    for br_i in range(r0 // br, (r1 - 1) // br + 1):
        for bc_j in range(c0 // bc, (c1 - 1) // bc + 1):
            block = (br_i, bc_j)
            if block not in candidates:
                continue
            (b_r0, b_r1), (b_c0, b_c1) = tile.block_window(*block)
            if r1 <= b_r0 or b_r1 <= r0 or c1 <= b_c0 or b_c1 <= c0:
                continue
            block_poly = Polygon(
                [
                    tile.affine * (b_c0, b_r0),
                    tile.affine * (b_c1, b_r0),
                    tile.affine * (b_c1, b_r1),
                    tile.affine * (b_c0, b_r1),
                ]
            )
            if _geometry_area(_safe_intersection(geom, block_poly)) > EPS:
                result.add(block)
    return result


def _first(*values):
    for value in values:
        if value is not None:
            return value
    return None


def _sort_key(value):
    """Order sequences numerically when possible, otherwise by repr."""
    try:
        return (0, float(value), "")
    except (TypeError, ValueError):
        return (1, 0.0, str(value))


def _load_tile_mapping(ledger, tiles):
    if tiles is None:
        return
    if isinstance(tiles, Mapping):
        iterator = tiles.items()
    else:
        iterator = enumerate(tiles)
    for key, spec in iterator:
        if isinstance(spec, Mapping) and (
            "raster" in spec or "array" in spec or "path" in spec
        ):
            cfg = dict(spec)
            tile_id = cfg.pop("tile_id", cfg.pop("tile", key))
            version = cfg.pop("version", 1)
            ledger.register_tile(tile_id, version=version, **cfg)
        elif isinstance(spec, (tuple, list)) and len(spec) == 2:
            arr, aff = spec
            ledger.register_tile(key, version=1, raster=arr, affine=aff)
        else:
            ledger.register_tile(key, version=1, raster=spec)


def _load_field_mapping(ledger, fields):
    if isinstance(fields, Mapping):
        iterator = fields.items()
    else:
        iterator = ((f.get("field_id", f.get("id")), f) for f in fields)
    for key, spec in iterator:
        if isinstance(spec, Mapping):
            cfg = dict(spec)
            field_id = cfg.pop("field_id", cfg.pop("id", key))
            geometry = cfg.pop("geometry", cfg.pop("geom", None))
            new_tile = cfg.pop("new_tile", cfg.pop("new", None))
            old_tile = cfg.pop("old_tile", cfg.pop("old", None))
            if new_tile is None:
                new_tile = cfg.pop("new_tiles", None)
                if isinstance(new_tile, (list, tuple)) and len(new_tile) == 1:
                    new_tile = new_tile[0]
            if old_tile is None:
                old_tile = cfg.pop("old_tiles", None)
                if isinstance(old_tile, (list, tuple)) and len(old_tile) == 1:
                    old_tile = old_tile[0]
            ledger.register_field(
                field_id, geometry, new_tile=new_tile, old_tile=old_tile, **cfg
            )
        else:
            # (geometry, new_tile, old_tile) shorthand
            geometry, new_tile, old_tile = spec
            ledger.register_field(key, geometry, new_tile, old_tile)


def partitioned_zonal_stats(
    fields=None,
    tiles=None,
    tickets=None,
    sequence=None,
    stream="default",
    block_size=None,
    ledger=None,
    field_ids=None,
    **kwargs,
):
    """Convenience entry point for ticket-aware partitioned statistics.

    ``fields`` may be a mapping/list of field records, ``tiles`` a mapping/list
    of tile records, and ``tickets`` an iterable of event records.  For a
    stateful workflow, pass a pre-built :class:`PartitionLedger` as ``ledger``
    instead.
    """
    if ledger is None:
        if isinstance(fields, PartitionLedger):
            ledger = fields
            fields = None
        else:
            ledger = PartitionLedger(block_size=block_size)
    _load_tile_mapping(ledger, tiles)
    if fields is not None:
        _load_field_mapping(ledger, fields)
    if tickets:
        for record in tickets:
            if isinstance(record, (BlockTicket, RevokeTicket)):
                ledger._ingest(record)
            else:
                ledger.add_event(record)
    return ledger.report(sequence=sequence, stream=stream, field_ids=field_ids)


# Compatibility aliases: the ledger is the stateful entry point, and these
# names make the feature discoverable from either vocabulary.
PartitionedZonalStats = PartitionLedger
PartitionStats = PartitionLedger
ZonalPartition = PartitionLedger
QualityTicketLedger = PartitionLedger
QCPartitionStats = PartitionLedger
partition_stats = partitioned_zonal_stats
partition_zonal_stats = partitioned_zonal_stats
zonal_stats_partitioned = partitioned_zonal_stats
zonal_stats_with_tickets = partitioned_zonal_stats
ticket_zonal_stats = partitioned_zonal_stats

__all__ = [
    "BlockTicket",
    "FieldReport",
    "PartitionLedger",
    "PartitionReport",
    "PartitionStats",
    "PartitionedZonalStats",
    "QCPartitionStats",
    "QualityTicketLedger",
    "RevokeTicket",
    "TileKey",
    "ZonalPartition",
    "partition_stats",
    "partition_zonal_stats",
    "partitioned_zonal_stats",
    "ticket_zonal_stats",
    "zonal_stats_partitioned",
    "zonal_stats_with_tickets",
]
