"""Build, patch and inspect compact content-addressed MBTiles archives.

The on-disk layout is the classic normalized MBTiles schema that TileMill,
mbutil and the Mapbox readers use::

    images(tile_data, tile_id)
    map(zoom_level, tile_column, tile_row, tile_id, grid_id)
    grid_utfgrid(grid_id, grid_utfgrid)
    grid_key(grid_id, key_name)
    keymap(key_name, key_json)
    metadata(name, value)

plus the ``tiles``, ``grids`` and ``grid_data`` compatibility views.  It has
no WAL, no strict tables and no newer SQLite features, so a stock ``sqlite3``
shell from an old terminal can open it read-only.

Images are keyed by a digest of their decoded pixel content.  Two tiles
that look the same therefore share one body even if their PNG encodings
differ, and each stored body is the smallest available deterministic
encoding.  Tiles that share pixels can still carry different UTFGrids:
``map`` keeps the image key and the grid id on each row separately.
"""

import hashlib
import json
import os
import shutil
import sqlite3
import struct
import zlib

from . import png

SCHEMA = """
CREATE TABLE images (
    tile_data blob,
    tile_id text
);
CREATE TABLE map (
    zoom_level integer,
    tile_column integer,
    tile_row integer,
    tile_id text,
    grid_id text
);
CREATE TABLE grid_utfgrid (
    grid_id text,
    grid_utfgrid blob
);
CREATE TABLE grid_key (
    grid_id text,
    key_name text
);
CREATE TABLE keymap (
    key_name text,
    key_json text
);
CREATE TABLE metadata (
    name text,
    value text
);
CREATE UNIQUE INDEX map_index ON map (zoom_level, tile_column, tile_row);
CREATE UNIQUE INDEX images_id ON images (tile_id);
CREATE UNIQUE INDEX grid_utfgrid_lookup ON grid_utfgrid (grid_id);
CREATE UNIQUE INDEX grid_key_lookup ON grid_key (grid_id, key_name);
CREATE UNIQUE INDEX keymap_lookup ON keymap (key_name);
CREATE UNIQUE INDEX name ON metadata (name);
CREATE VIEW tiles AS
    SELECT map.zoom_level AS zoom_level,
           map.tile_column AS tile_column,
           map.tile_row AS tile_row,
           images.tile_data AS tile_data
    FROM map JOIN images ON images.tile_id = map.tile_id;
CREATE VIEW grids AS
    SELECT map.zoom_level AS zoom_level,
           map.tile_column AS tile_column,
           map.tile_row AS tile_row,
           grid_utfgrid.grid_utfgrid AS grid
    FROM map JOIN grid_utfgrid ON grid_utfgrid.grid_id = map.grid_id;
CREATE VIEW grid_data AS
    SELECT map.zoom_level AS zoom_level,
           map.tile_column AS tile_column,
           map.tile_row AS tile_row,
           keymap.key_name AS key_name,
           keymap.key_json AS key_json
    FROM map
    JOIN grid_key ON map.grid_id = grid_key.grid_id
    JOIN keymap ON grid_key.key_name = keymap.key_name;
"""

GRID_CELLS = 64
GRID_CHAR_BASE = 32
MAX_GRID_KEYS = 94  # printable ASCII 33..126 minus the blank slot


class BuildError(ValueError):
    pass


def tms_row(zoom, xyz_row):
    return (1 << zoom) - 1 - xyz_row


def md5(data):
    return hashlib.md5(data).hexdigest()


def connect_new(path, page_size=1024):
    if os.path.exists(path):
        raise BuildError("refusing to overwrite %s" % path)
    con = sqlite3.connect(path)
    con.execute("PRAGMA page_size=%d" % page_size)
    con.execute("PRAGMA auto_vacuum=NONE")
    con.execute("PRAGMA journal_mode=DELETE")
    con.execute("PRAGMA synchronous=FULL")
    con.executescript(SCHEMA)
    return con


def open_copy(source, destination):
    """Copy an archive, leaving ``source`` byte-for-byte untouched."""
    if os.path.exists(destination):
        raise BuildError("refusing to overwrite %s" % destination)
    shutil.copyfile(source, destination)
    con = sqlite3.connect(destination)
    con.execute("PRAGMA journal_mode=DELETE")
    return con


def set_metadata(con, values):
    for name in sorted(values):
        con.execute("INSERT OR REPLACE INTO metadata (name, value) VALUES (?, ?)",
                    (name, str(values[name])))


def _content_key(raster):
    digest = hashlib.md5()
    digest.update(struct.pack(">II", raster.width, raster.height))
    digest.update(raster.pixels)
    return digest.hexdigest()


def _palette_candidate(raster):
    """Re-encode a tile as a palette PNG when it has at most 256 colors."""
    pixels = raster.pixels
    seen = {}
    order = []
    for offset in range(0, len(pixels), 4):
        color = bytes(pixels[offset:offset + 4])
        if color not in seen:
            if len(seen) >= 256:
                return None
            seen[color] = len(seen)
            order.append(color)
    entries = []
    has_alpha = False
    for color in order:
        if color[3] == 255:
            entries.append(color[:3])
        else:
            has_alpha = True
            entries.append(color)
    indices = bytearray(len(pixels) // 4)
    for index, offset in enumerate(range(0, len(pixels), 4)):
        indices[index] = seen[bytes(pixels[offset:offset + 4])]
    return png.encode_palette(raster.width, raster.height, indices, entries)


def image_identity(body):
    """Return ``(content_key, smallest_body)`` for one PNG tile.

    Pixel-identical tiles share a key even when their original byte
    encodings differ.  The stored body is the smallest of the original
    bytes and a deterministic palette or RGBA re-encoding, chosen by
    comparing compressed sizes rather than rewriting the image.
    """
    if not body.startswith(png.PNG_SIGNATURE):
        raise BuildError("tile body is not a PNG")
    raster = png.decode(body)
    key = _content_key(raster)
    candidates = [body]
    # Re-encoding an already-palette image as RGBA would normally be larger;
    # include the candidates but keep the original when it is smallest.
    candidates.append(png.encode_rgba(raster.width, raster.height, raster.pixels))
    palette = _palette_candidate(raster)
    if palette is not None:
        candidates.append(palette)
    best = min(candidates, key=len)
    return key, best


def add_image(con, body):
    """Store the smallest body for one image's pixel content.

    Returns the content key.  If the same pixels arrive later with a
    smaller encoding, the stored body is replaced in place; map rows keep
    pointing at the same key.
    """
    key, best = image_identity(body)
    existing = con.execute(
        "SELECT length(tile_data) FROM images WHERE tile_id=?", (key,)).fetchone()
    if existing is None:
        con.execute("INSERT INTO images (tile_id, tile_data) VALUES (?, ?)",
                    (key, sqlite3.Binary(best)))
    elif len(best) < existing[0]:
        con.execute("UPDATE images SET tile_data=? WHERE tile_id=?",
                    (sqlite3.Binary(best), key))
    return key


def add_map(con, zoom, column, row, image_key, grid_id=None):
    """Add one XYZ-addressed map row (stored internally as TMS)."""
    con.execute(
        "INSERT OR REPLACE INTO map (zoom_level, tile_column, tile_row, "
        "tile_id, grid_id) VALUES (?, ?, ?, ?, ?)",
        (zoom, column, tms_row(zoom, row), image_key, grid_id))


def encode_grid(rows, keys):
    """Validate and encode a 64x64 UTFGrid.

    ``rows`` is a list of 64 strings of ASCII characters; ``keys`` is the
    array beginning with the blank key.  Character code - 32 indexes ``keys``
    exactly as the UTFGrid spec and Mapbox readers expect.
    """
    if len(rows) != GRID_CELLS:
        raise BuildError("grid needs %d rows" % GRID_CELLS)
    for row in rows:
        if len(row) != GRID_CELLS:
            raise BuildError("grid row needs %d cells" % GRID_CELLS)
    if not keys or keys[0] != "":
        raise BuildError("UTFGrid keys must start with the empty string")
    if len(keys) > MAX_GRID_KEYS + 1:
        raise BuildError("too many UTFGrid keys")
    return {"grid": rows, "keys": keys}


def grid_char(index):
    code = GRID_CHAR_BASE + index
    if code > 126:
        raise BuildError("grid key index exceeds printable ASCII")
    return chr(code)


def blank_grid():
    rows = [" " * GRID_CELLS for _ in range(GRID_CELLS)]
    return encode_grid(rows, [""])



def store_grid(con, encoded, data):
    """Store a grid and return its deterministic grid id."""
    payload = json.dumps(encoded, sort_keys=True, separators=(",", ":"))
    raw = zlib.compress(payload.encode("utf-8"), 9)
    grid_id = md5(raw + json.dumps(data, sort_keys=True,
                                   separators=(",", ":")).encode("utf-8"))
    if con.execute("SELECT 1 FROM grid_utfgrid WHERE grid_id=?",
                   (grid_id,)).fetchone() is None:
        con.execute("INSERT INTO grid_utfgrid (grid_id, grid_utfgrid) VALUES (?, ?)",
                    (grid_id, sqlite3.Binary(raw)))
    for name in sorted(data):
        con.execute("INSERT OR REPLACE INTO keymap (key_name, key_json) "
                    "VALUES (?, ?)",
                    (name, json.dumps(data[name], sort_keys=True,
                                     separators=(",", ":"))))
        con.execute("INSERT OR IGNORE INTO grid_key (grid_id, key_name) "
                    "VALUES (?, ?)", (grid_id, name))
    return grid_id


def analyze(con):
    con.commit()
    con.execute("ANALYZE")
    con.execute("VACUUM")
    con.commit()


def close(con):
    con.commit()
    con.close()
