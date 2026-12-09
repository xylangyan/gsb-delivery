"""Bounded-memory stress archive and isolated viewport audit.

Builds a multi-hundred-megabyte MBTiles archive whose image bodies are
random, incompressible RGBA PNG payloads, then opens it read-only in a
fresh process and samples only a small viewport.  The audit records exactly
which image bodies and how many bytes were read and the process peak RSS.
"""

import hashlib
import json
import os
import random
import sqlite3
import subprocess
import sys

from . import offline
from . import offline_build as mbt
from . import png

TILE = 256


def _noisy_tile(size=TILE):
    """A 256x256 RGBA tile filled with random bytes (hard to compress).

    Random bodies are intentional: a viewport audit must show it reads
    only the painted bodies, not that the bodies are compressible.
    """
    return png.encode_rgba(size, size, os.urandom(size * size * 4),
                           compress_level=1)


def _insert_raw(con, body):
    key = hashlib.md5(body).hexdigest()
    con.execute("INSERT OR IGNORE INTO images (tile_id, tile_data) VALUES (?, ?)",
                (key, sqlite3.Binary(body)))
    return key



def build_stress(path, zoom_levels=3, grid_size=4, seed=1234,
                 target_bytes=300 * 1024 * 1024):
    """Create a large archive with a small painted anchor window."""
    if os.path.exists(path):
        os.remove(path)
    con = mbt.connect_new(path, page_size=4096)
    con.execute("PRAGMA synchronous=OFF")
    rng = random.Random(seed)
    painted = {}
    stored = 0
    target_tiles = max(1, target_bytes // 262000)
    positions = []
    # Anchor window used by the viewport probe: two columns and two rows
    # at each zoom, so neighbor fallback is exercised without a dense map.
    for zoom in range(zoom_levels):
        for tx in range(2):
            for ty in range(2):
                positions.append((zoom, tx, ty))
    last_zoom = zoom_levels - 1
    grid = max(grid_size << last_zoom, 1 << (last_zoom + 4))
    while len(positions) < target_tiles:
        tx = rng.randrange(2, grid)
        ty = rng.randrange(2, grid)
        if (last_zoom, tx, ty) in painted:
            continue
        painted[(last_zoom, tx, ty)] = None
        positions.append((last_zoom, tx, ty))
    batch = []
    for zoom, tx, ty in positions:
        body = _noisy_tile()
        key = hashlib.md5(body).hexdigest()
        batch.append((key, sqlite3.Binary(body)))
        painted[(zoom, tx, ty)] = key
        stored += 1
        if len(batch) >= 32:
            con.executemany("INSERT OR IGNORE INTO images (tile_id, tile_data) "
                            "VALUES (?, ?)", batch)
            batch = []
            con.commit()
    if batch:
        con.executemany("INSERT OR IGNORE INTO images (tile_id, tile_data) "
                        "VALUES (?, ?)", batch)
        con.commit()
    for (zoom, tx, ty), key in sorted(painted.items()):
        mbt.add_map(con, zoom, tx, ty, key)
    mbt.set_metadata(con, {
        "name": "offline-stress",
        "format": "png",
        "minzoom": "0",
        "maxzoom": str(zoom_levels - 1),
        "bounds": "-180,-85.0511,180,85.0511",
        "type": "baselayer",
        "version": "1.0",
    })
    mbt.close(con)
    return {
        "path": path,
        "bytes": os.path.getsize(path),
        "map_rows": len(painted),
        "image_bodies": con_count(path, "images"),
        "image_body_bytes": con_count(path, "images", "sum(length(tile_data))"),
    }


def con_count(path, table, expr="count(*)"):
    con = sqlite3.connect("file:%s?mode=ro" % path.replace("?", "%3f"), uri=True)
    try:
        return con.execute("SELECT %s FROM %s" % (expr, table)).fetchone()[0]
    finally:
        con.close()


# The probe deliberately straddles the anchor tiles and two holes so it
# exercises neighbor fallback without scanning the rest of the archive.
PROBE_VIEWPORT = {
    "zoom": 2,
    "columns": [0, 1, 2, 3],
    "rows": [0, 1, 2, 3],
    "points": [[0, 0], [255, 255], [256, 0], [600, 300], [1000, 1000]],
}


def probe_stress(path):
    """Sample a small viewport, reporting only its read set."""
    with offline.Archive(path) as archive:
        resolver = offline.Resolver(archive, image_cache_bytes=4 * 1024 * 1024)
        viewport = resolver.viewport(PROBE_VIEWPORT["zoom"],
                                     PROBE_VIEWPORT["columns"],
                                     PROBE_VIEWPORT["rows"])
        samples = []
        for x, y in PROBE_VIEWPORT["points"]:
            rgba, probe = viewport.sample(x, y)
            samples.append({
                "screen": [x, y],
                "rgba": list(rgba[:3]),
                "status": probe["grid_status"],
                "key": probe["grid_key"],
                "image": probe["image_key"],
                "image_zoom": probe["image_zoom"],
            })
        read_keys = sorted(set(archive.images_read()))
        # Related images are the ones painted by this viewport plus the
        # ancestors those tiles legitimately fall back to.
        related = set()
        for zoom in range(PROBE_VIEWPORT["zoom"], -1, -1):
            for column in PROBE_VIEWPORT["columns"]:
                for row in PROBE_VIEWPORT["rows"]:
                    try:
                        ref = resolver.resolve_tile(zoom, column, row)
                    except offline.ResolveError:
                        continue
                    related.add(ref.image_key)
        index_rows = archive.map_rows_in(
            PROBE_VIEWPORT["zoom"], min(PROBE_VIEWPORT["columns"]),
            max(PROBE_VIEWPORT["columns"]), min(PROBE_VIEWPORT["rows"]),
            max(PROBE_VIEWPORT["rows"]))
        return {
            "samples": samples,
            "viewport_rows": [{"tile": [c, (1 << PROBE_VIEWPORT["zoom"]) - 1 - r],
                               "image": i, "grid": g}
                              for c, r, i, g in index_rows],
            "images_read": read_keys,
            "image_read_count": len(read_keys),
            "unrelated_image_bodies_read": sorted(
                key for key in read_keys if key not in related),
            "stats": dict(archive.stats),
            "peak_rss_bytes": _rss(),
            "limit_bytes": 80 * 1024 * 1024,
            "within_limit": _rss() <= 80 * 1024 * 1024,
        }


def _rss():
    import resource
    value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform.startswith("linux"):
        value *= 1024
    return value


def isolated_probe(path):
    """Run the stress probe in a fresh process and parse its JSON."""
    code = (
        "import json,sys;"
        "from mbutil.offline_stress import probe_stress;"
        "print(json.dumps(probe_stress(sys.argv[1])))"
    )
    proc = subprocess.run([sys.executable, "-c", code, path],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr)
    return json.loads(proc.stdout)
