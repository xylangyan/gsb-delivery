"""Bounded, read-only access to a content-addressed MBTiles archive plus an
offline view resolver.

The resolver models ordinary slippy-map rendering and hit-testing:

* a requested tile paints from its own image when present, and hit-tests
  against that image's UTFGrid;
* otherwise the nearest painted ancestor image is used and only the exact
  sub-rectangle covering the requested tile is sampled;
* hits come from the UTFGrid attached to the same image that painted the
  tile, so identical-looking child tiles cannot swap hit cells;
* a tile whose image carries no grid is reported as ``grid_present=False``
  ("no grid"), separately from a present grid whose sampled cell is blank.

All image bodies are fetched by primary key through SQLite, so a viewport
probe reads only the map rows and images it actually paints.  The reader
limits SQLite's page cache and decodes one tile at a time.
"""

import gzip
import json
import sqlite3
import zlib

from . import png

TILE_SIZE = 256
GRID_CELLS = 64
CELL_PX = TILE_SIZE // GRID_CELLS


class ResolveError(LookupError):
    pass


def _uri_path(path):
    return path.replace("?", "%3f").replace("#", "%23").replace(" ", "%20")


class TileRef(object):
    """A screen tile plus the source rectangle inside its image."""

    __slots__ = ("zoom", "column", "row", "image_key", "image_zoom",
                 "image_column", "image_row", "src_x", "src_y", "src_size",
                 "scale", "grid_id")

    def __init__(self, zoom, column, row, image_key, image_zoom,
                 image_column, image_row, src_x, src_y, src_size, scale,
                 grid_id):
        self.zoom = zoom
        self.column = column
        self.row = row
        self.image_key = image_key
        self.image_zoom = image_zoom
        self.image_column = image_column
        self.image_row = image_row
        self.src_x = src_x
        self.src_y = src_y
        self.src_size = src_size
        self.scale = scale
        self.grid_id = grid_id

    def describe(self):
        return ("z%d/%d/%d <- image z%d/%d/%d %s rect=(%d,%d)+%d scale=%d"
                % (self.zoom, self.column, self.row, self.image_zoom,
                   self.image_column, self.image_row, self.image_key,
                   self.src_x, self.src_y, self.src_size, self.scale))


class Archive(object):
    """Read-only MBTiles reader with bounded image reads."""

    def __init__(self, path):
        self.path = path
        self.connection = sqlite3.connect(
            "file:%s?mode=ro" % _uri_path(path), uri=True)
        self.connection.execute("PRAGMA query_only=ON")
        self.connection.execute("PRAGMA cache_size=-1024")  # 1 MiB
        self.page_size = self.connection.execute("PRAGMA page_size").fetchone()[0]
        self.stats = {"image_reads": 0, "image_bytes": 0,
                      "grid_reads": 0, "grid_bytes": 0}
        self._image_reads = []

    def close(self):
        self.connection.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def table_kinds(self):
        return {name: kind for name, kind in self.connection.execute(
            "SELECT name, type FROM sqlite_master WHERE type IN "
            "('table','view')")}

    def metadata(self):
        if "metadata" not in self.table_kinds():
            return {}
        return {name: value for name, value in self.connection.execute(
            "SELECT name, value FROM metadata")}

    def map_row(self, zoom, column, row):
        """Return (image_key, grid_id) for an XYZ-addressed tile."""
        tms_row = (1 << zoom) - 1 - row
        return self.connection.execute(
            "SELECT tile_id, grid_id FROM map WHERE zoom_level=? AND "
            "tile_column=? AND tile_row=?", (zoom, column, tms_row)).fetchone()

    def native_row(self, zoom, column, row):
        """Return the raw (tms_row, image_key, grid_id) for one tile."""
        tms_row = (1 << zoom) - 1 - row
        return self.connection.execute(
            "SELECT tile_row, tile_id, grid_id FROM map WHERE zoom_level=? "
            "AND tile_column=? AND tile_row=?",
            (zoom, column, tms_row)).fetchone()

    def map_rows_in(self, zoom, x0, x1, y0, y1):
        """Return map rows intersecting an XYZ rectangle, via one query."""
        return self.connection.execute(
            "SELECT tile_column, tile_row, tile_id, grid_id FROM map "
            "WHERE zoom_level=? AND tile_column BETWEEN ? AND ? "
            "AND tile_row BETWEEN ? AND ?",
            (zoom, x0, x1, (1 << zoom) - 1 - y1, (1 << zoom) - 1 - y0)).fetchall()

    def image_exists(self, image_key):
        row = self.connection.execute(
            "SELECT 1 FROM images WHERE tile_id=?", (image_key,)).fetchone()
        return row is not None

    def image_body(self, image_key):
        row = self.connection.execute(
            "SELECT tile_data FROM images WHERE tile_id=?",
            (image_key,)).fetchone()
        if row is None or row[0] is None:
            raise ResolveError("image %r is missing" % image_key)
        body = row[0]
        self.stats["image_reads"] += 1
        self.stats["image_bytes"] += len(body)
        self._image_reads.append(image_key)
        return body

    def images_read(self):
        return list(self._image_reads)

    def grid_blob(self, grid_id):
        row = self.connection.execute(
            "SELECT grid_utfgrid FROM grid_utfgrid WHERE grid_id=?",
            (grid_id,)).fetchone()
        if row is None or row[0] is None:
            return None
        self.stats["grid_reads"] += 1
        self.stats["grid_bytes"] += len(row[0])
        return row[0]

    def grid_keys(self, grid_id):
        rows = self.connection.execute(
            "SELECT key_name FROM grid_key WHERE grid_id=?",
            (grid_id,)).fetchall()
        return set(r[0] for r in rows)

    def grid_values(self, grid_id):
        rows = self.connection.execute(
            "SELECT key_name, key_json FROM keymap WHERE key_name IN "
            "(SELECT key_name FROM grid_key WHERE grid_id=?)",
            (grid_id,)).fetchall()
        values = {}
        for name, payload in rows:
            try:
                values[name] = json.loads(payload)
            except ValueError:
                values[name] = payload
        return values


class Resolver(object):
    """Resolve tiles, pixels and UTFGrid hits with bounded reads."""

    def __init__(self, archive, image_cache_bytes=4 * 1024 * 1024):
        self.archive = archive
        self._images = {}
        self._image_order = []
        self._image_used = 0
        self._image_cache_bytes = image_cache_bytes
        self._grids = {}
        self._grid_values = {}
        self._grid_keys = {}

    # -- nearest ancestor image ------------------------------------------
    def nearest_image(self, zoom, column, row):
        for ancestor_zoom in range(zoom, -1, -1):
            delta = zoom - ancestor_zoom
            ax = column >> delta
            ay = row >> delta
            hit = self.archive.map_row(ancestor_zoom, ax, ay)
            if hit is not None and hit[0] is not None and \
                    self.archive.image_exists(hit[0]):
                return ancestor_zoom, ax, ay, hit[0], hit[1]
        return None

    def resolve_tile(self, zoom, column, row):
        found = self.nearest_image(zoom, column, row)
        if found is None:
            raise ResolveError("no image for z%d/%d/%d" % (zoom, column, row))
        image_zoom, ax, ay, image_key, grid_id = found
        delta = zoom - image_zoom
        size = TILE_SIZE >> delta
        return TileRef(
            zoom, column, row, image_key, image_zoom, ax, ay,
            (column - (ax << delta)) * size,
            (row - (ay << delta)) * size,
            size, 1 << delta, grid_id)

    # -- image cache ------------------------------------------------------
    def image(self, image_key):
        raster = self._images.get(image_key)
        if raster is not None:
            return raster
        raster = png.decode(self.archive.image_body(image_key))
        while (self._image_used + raster.nbytes > self._image_cache_bytes
               and self._image_order):
            victim = self._image_order.pop(0)
            old = self._images.pop(victim, None)
            if old is not None:
                self._image_used -= old.nbytes
        self._images[image_key] = raster
        self._image_order.append(image_key)
        self._image_used += raster.nbytes
        return raster

    # -- grid cache -------------------------------------------------------
    def grid(self, grid_id):
        if grid_id in self._grids:
            return self._grids[grid_id]
        blob = self.archive.grid_blob(grid_id)
        if blob is None:
            raise ResolveError("grid %r is missing" % grid_id)
        if blob[:2] == b"\x1f\x8b":
            raw = gzip.GzipFile(fileobj=_BytesReader(blob)).read()
        else:
            raw = zlib.decompress(blob)
        value = json.loads(raw.decode("utf-8"))
        self._grids[grid_id] = value
        self._grid_keys[grid_id] = self.archive.grid_keys(grid_id)
        self._grid_values[grid_id] = self.archive.grid_values(grid_id)
        return value

    # -- probing ----------------------------------------------------------
    def probe(self, zoom, column, row, px, py):
        """Sample one pixel and its hit for a 256x256 screen tile."""
        ref = self.resolve_tile(zoom, column, row)
        if not (0 <= px < TILE_SIZE and 0 <= py < TILE_SIZE):
            raise ResolveError("tile pixel out of range: %d,%d" % (px, py))
        raster = self.image(ref.image_key)
        if raster.width != TILE_SIZE or raster.height != TILE_SIZE:
            raise ResolveError("image %r is not 256x256" % ref.image_key)
        # Screen pixel -> source-image pixel.  A child that samples a 128px
        # ancestor quadrant maps its 256 screen pixels onto 128 source pixels.
        sx = ref.src_x + min(ref.src_size - 1, px * ref.src_size // TILE_SIZE)
        sy = ref.src_y + min(ref.src_size - 1, py * ref.src_size // TILE_SIZE)
        rgba = raster.pixel(sx, sy)
        grid_cell = None
        grid_key = None
        grid_value = None
        grid_present = ref.grid_id is not None
        status = "missing" if not grid_present else "blank"
        if grid_present:
            grid = self.grid(ref.grid_id)
            gx = min(GRID_CELLS - 1, sx * GRID_CELLS // TILE_SIZE)
            gy = min(GRID_CELLS - 1, sy * GRID_CELLS // TILE_SIZE)
            try:
                char = grid["grid"][gy][gx]
            except (KeyError, IndexError, TypeError):
                raise ResolveError("grid %r is malformed" % ref.grid_id)
            keys = grid.get("keys") or []
            index = ord(char) - 32
            if index < 0 or index >= len(keys):
                raise ResolveError("grid key index out of range")
            key_name = keys[index]
            if key_name == "":
                status = "blank"
            else:
                status = "hit"
                grid_key = key_name
                grid_value = self._grid_values[ref.grid_id].get(key_name)
                if key_name not in self._grid_keys[ref.grid_id]:
                    raise ResolveError("grid key %r has no data" % key_name)
            grid_cell = (gx, gy, char)
        return {
            "zoom": zoom,
            "column": column,
            "row": row,
            "px": px,
            "py": py,
            "screen": (px, py),
            "image_key": ref.image_key,
            "image_zoom": ref.image_zoom,
            "image_column": ref.image_column,
            "image_row": ref.image_row,
            "src_x": sx,
            "src_y": sy,
            "src_rect": [ref.src_x, ref.src_y, ref.src_size, ref.src_size],
            "scale": ref.scale,
            "rgba": rgba,
            "rgb": rgba[:3],
            "grid_present": grid_present,
            "grid_status": status,
            "grid_cell": grid_cell,
            "grid_key": grid_key,
            "grid_value": grid_value,
        }

    def sample_grid(self, zoom, column, row, px, py):
        probe = self.probe(zoom, column, row, px, py)
        return (probe["grid_status"], probe["grid_key"],
                probe["grid_value"], probe)

    # -- local rendering -------------------------------------------------
    def render_tile(self, zoom, column, row):
        """Render one 256x256 screen tile, scaling an ancestor crop if needed."""
        ref = self.resolve_tile(zoom, column, row)
        raster = self.image(ref.image_key)
        source = raster.pixels
        width = raster.width
        size = ref.src_size
        x_offsets = [ref.src_x + min(size - 1, px * size // TILE_SIZE)
                     for px in range(TILE_SIZE)]
        rows_parts = []
        if size == TILE_SIZE:
            for py in range(TILE_SIZE):
                sy = ref.src_y + py
                start = (sy * width + ref.src_x) * 4
                rows_parts.append(source[start:start + TILE_SIZE * 4])
        else:
            for py in range(TILE_SIZE):
                sy = ref.src_y + min(size - 1, py * size // TILE_SIZE)
                row_start = sy * width
                line = bytearray(TILE_SIZE * 4)
                for px in range(TILE_SIZE):
                    offset = (row_start + x_offsets[px]) * 4
                    line[px * 4:px * 4 + 4] = source[offset:offset + 4]
                rows_parts.append(bytes(line))
        return b"".join(rows_parts)

    def render_viewport(self, zoom, columns, rows):
        """Render a rectangular block of tiles into one RGBA buffer."""
        width = TILE_SIZE * len(columns)
        height = TILE_SIZE * len(rows)
        canvas = bytearray(width * height * 4)
        for row_index, row in enumerate(rows):
            for column_index, column in enumerate(columns):
                tile = self.render_tile(zoom, column, row)
                for py in range(TILE_SIZE):
                    target = ((row_index * TILE_SIZE + py) * width
                              + column_index * TILE_SIZE) * 4
                    source = py * TILE_SIZE * 4
                    canvas[target:target + TILE_SIZE * 4] = \
                        tile[source:source + TILE_SIZE * 4]
        return width, height, canvas

    def viewport(self, zoom, columns, rows):
        """Return a lazily rendered viewport that answers repeated probes."""
        return Viewport(self, zoom, columns, rows)


class _BytesReader(object):
    def __init__(self, data):
        self._data = data
        self._pos = 0

    def read(self, size=-1):
        if size is None or size < 0:
            size = len(self._data) - self._pos
        chunk = self._data[self._pos:self._pos + size]
        self._pos += len(chunk)
        return chunk


class Viewport(object):
    """A lazily rendered block of screen tiles.

    Each tile is rendered once on first use; later pixel probes read the
    cached canvas, so a viewport of many clicks does not re-render tiles.
    """

    def __init__(self, resolver, zoom, columns, rows):
        self.resolver = resolver
        self.zoom = zoom
        self.columns = list(columns)
        self.rows = list(rows)
        self.width = TILE_SIZE * len(self.columns)
        self.height = TILE_SIZE * len(self.rows)
        self.canvas = bytearray(self.width * self.height * 4)
        self._rendered = set()

    def _render(self, tile_x, tile_y):
        key = (tile_x, tile_y)
        if key in self._rendered:
            return
        tile = self.resolver.render_tile(
            self.zoom, self.columns[tile_x], self.rows[tile_y])
        width = self.width
        for py in range(TILE_SIZE):
            target = ((tile_y * TILE_SIZE + py) * width
                      + tile_x * TILE_SIZE) * 4
            source = py * TILE_SIZE * 4
            self.canvas[target:target + TILE_SIZE * 4] = \
                tile[source:source + TILE_SIZE * 4]
        self._rendered.add(key)

    def sample(self, screen_x, screen_y):
        if not (0 <= screen_x < self.width and 0 <= screen_y < self.height):
            raise ResolveError("viewport pixel out of range")
        tile_x = screen_x // TILE_SIZE
        tile_y = screen_y // TILE_SIZE
        self._render(tile_x, tile_y)
        offset = (screen_y * self.width + screen_x) * 4
        pixel = self.resolver.probe(
            self.zoom, self.columns[tile_x], self.rows[tile_y],
            screen_x - tile_x * TILE_SIZE, screen_y - tile_y * TILE_SIZE)
        return bytes(self.canvas[offset:offset + 4]), pixel
