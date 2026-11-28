#!/usr/bin/env python

# MBUtil: a tool for MBTiles files
# Supports importing, exporting, and more
#
# (c) Development Seed 2012
# Licensed under BSD

# for additional reference on schema see:
# https://github.com/mapbox/node-mbtiles/blob/master/lib/schema.sql

import sqlite3, sys, logging, time, os, json, zlib, re, hashlib

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Content identity
# ---------------------------------------------------------------------------
# Images and UTFGrids are two independent content namespaces.  An image gets
# an id derived only from its bytes; a grid gets an id derived only from its
# grid/keys/data payload.  Sharing a coordinate therefore never causes an
# image and a grid to share an id, and two versions that use different labels
# at the same coordinate keep distinct grid ids.

def content_hash(data):
    """Return the stable content address used for a tile or grid payload."""
    if isinstance(data, str):
        data = data.encode('utf-8')
    return hashlib.md5(data).hexdigest()


def content_tile_id(data):
    """Image namespace: the physical image row is addressed by its bytes."""
    return content_hash(data)


def canonical_grid_bytes(grid, keys=None, data=None):
    """Canonical UTFGrid payload used to decide whether two grids are equal.

    The serialisation is deterministic so that equality is based on logical
    grid content, not on JSON key order or compression settings.
    """
    payload = {'grid': grid, 'keys': sorted(keys or [])}
    if data is not None:
        payload['data'] = dict(sorted(data.items()))
    return json.dumps(payload, sort_keys=True, separators=(',', ':')).encode('utf-8')


def content_grid_id(grid, keys=None, data=None):
    """Grid namespace: the physical grid row is addressed by grid content."""
    return content_hash(canonical_grid_bytes(grid, keys, data))


def flip_y(zoom, y):
    return (2**zoom-1) - y


# ---------------------------------------------------------------------------
# Plain (uncompressed) MBTiles
# ---------------------------------------------------------------------------

def mbtiles_setup(cur):
    cur.execute("""
        create table tiles (
            zoom_level integer,
            tile_column integer,
            tile_row integer,
            tile_data blob);
            """)
    cur.execute("""create table metadata
        (name text, value text);""")
    cur.execute("""CREATE TABLE grids (zoom_level integer, tile_column integer,
    tile_row integer, grid blob);""")
    cur.execute("""CREATE TABLE grid_data (zoom_level integer, tile_column
    integer, tile_row integer, key_name text, key_json text);""")
    cur.execute("""create unique index name on metadata (name);""")
    cur.execute("""create unique index tile_index on tiles
        (zoom_level, tile_column, tile_row);""")

def mbtiles_connect(mbtiles_file, silent):
    try:
        con = sqlite3.connect(mbtiles_file)
        return con
    except Exception as e:
        if not silent:
            logger.error("Could not connect to database")
            logger.exception(e)
        sys.exit(1)

def optimize_connection(cur):
    cur.execute("""PRAGMA synchronous=0""")
    cur.execute("""PRAGMA locking_mode=EXCLUSIVE""")
    cur.execute("""PRAGMA journal_mode=DELETE""")

def optimize_database(cur, silent):
    if not silent:
        logger.debug('analyzing db')
    cur.execute("""ANALYZE;""")
    if not silent:
        logger.debug('cleaning db')

    # Workaround for python>=3.6.0,python<3.6.2
    # https://bugs.python.org/issue28518
    cur.isolation_level = None
    cur.execute("""VACUUM;""")
    cur.isolation_level = ''  # reset default value of isolation_level


# ---------------------------------------------------------------------------
# Compression (raw tiles -> content-addressed map/images)
# ---------------------------------------------------------------------------

def _object_type(cur, name):
    row = cur.execute(
        "select type from sqlite_master where name = ?", (name,)).fetchone()
    return row[0] if row else None


def _column_names(cur, table):
    return set(r[1] for r in cur.execute('PRAGMA table_info(%s)' % table))


def _ensure_tracking_tables(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS _mbutil_audit (
            metric text PRIMARY KEY,
            value integer NOT NULL);
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS _mbutil_compress_progress (
            progress_key text PRIMARY KEY,
            last_rowid integer NOT NULL,
            total integer NOT NULL,
            phase text);
    """)


def _record_compression_audit(cur, tiles_scanned):
    """Record dedupe audit from the committed objects themselves.

    Deriving the numbers from images/map instead of per-chunk counters makes
    the result correct after a resume that replays rows between holes.
    """
    mapped = cur.execute('select count(1) from map').fetchone()[0]
    unique = cur.execute('select count(1) from images').fetchone()[0]
    refs = cur.execute(
        'select count(1) from map where tile_id is not null').fetchone()[0]
    values = {
        'tiles_scanned': tiles_scanned,
        'map_rows': mapped,
        'unique_images': unique,
        'reused_images': max(0, refs - unique),
    }
    for metric, value in values.items():
        cur.execute("""
            INSERT INTO _mbutil_audit (metric, value) VALUES (?, ?)
            ON CONFLICT(metric) DO UPDATE SET value = excluded.value
            """, (metric, int(value)))
    return {'unique_images': unique, 'reused_images': values['reused_images']}


def compression_prepare(cur, silent):
    if not silent:
        logger.debug('Prepare database compression.')
    cur.execute("""
      CREATE TABLE if not exists images (
        tile_data blob,
        tile_id text);
    """)
    cur.execute("""
      CREATE TABLE if not exists map (
        zoom_level integer,
        tile_column integer,
        tile_row integer,
        tile_id text);
    """)
    # A map created by an older mbutil has no grid column.  Keep grid ids so
    # that a compressed file can still serve the standard `grids` view.
    if 'grid_id' not in _column_names(cur, 'map'):
        cur.execute("ALTER TABLE map ADD COLUMN grid_id text")
    cur.execute("""CREATE UNIQUE INDEX IF NOT EXISTS map_index on map
        (zoom_level, tile_column, tile_row);""")
    cur.execute("""CREATE UNIQUE INDEX IF NOT EXISTS images_id on images
        (tile_id);""")
    _ensure_tracking_tables(cur)


def compression_do(cur, con, chunk, silent, resume=False):
    """Copy tiles into the content-addressed map/images pair.

    Rows are walked with rowid keyset pagination, never with a numeric range
    computed from a row count.  Deleted tiles leave rowid holes, so a range
    such as ``rowid > i*chunk and rowid <= (i+1)*chunk`` silently drops every
    tile after the last hole.  Keyset pagination visits exactly the rows that
    exist.  The last visited rowid is committed with each chunk, so an
    interrupted run (even one stopped after only one of the two tables was
    written) resumes after that row rather than replaying source rows between
    holes.
    """
    if not silent:
        logger.debug('Making database compression.')
    if _object_type(cur, 'tiles') != 'table':
        # Already finalised: the tiles name is a view.
        return {'tiles_scanned': 0, 'unique_images': 0, 'reused_images': 0,
                'resumed_from': None}

    overlapping = 0
    unique = 0
    copied = 0
    cur.execute("select count(1) from tiles")
    total_tiles = cur.fetchone()[0]
    if not silent:
        logger.debug("%d total tiles to fetch" % total_tiles)

    last_rowid = 0
    resumed_from = None
    progress = cur.execute("""
        select last_rowid, phase from _mbutil_compress_progress
        where progress_key = 'tiles'""").fetchone()
    if resume and progress:
        last_rowid = progress[0]
        resumed_from = last_rowid
        total_tiles = cur.execute('select count(1) from tiles').fetchone()[0]
        map_rows = cur.execute('select count(1) from map').fetchone()[0]
        if progress[1] == 'copied' and map_rows >= total_tiles:
            if not silent:
                logger.debug("Compression already complete; finalising.")
            _record_compression_audit(cur, cur.execute(
                'select count(1) from tiles').fetchone()[0])
            con.commit()
            return {'tiles_scanned': cur.execute(
                        'select count(1) from tiles').fetchone()[0],
                    'unique_images': cur.execute(
                        'select count(1) from images').fetchone()[0],
                    'reused_images': 0, 'resumed_from': last_rowid}
        # If either table lags the other, some committed source rows are not
        # fully represented.  Repair by re-walking the real rows (keyset, so
        # holes are never expanded) instead of trusting the cursor position.
        traversed = cur.execute(
            'select count(1) from tiles where rowid <= ?',
            (last_rowid,)).fetchone()[0]
        mapped = cur.execute('select count(1) from map').fetchone()[0]
        dangling = cur.execute("""
            select count(1) from map where tile_id is not null and
            tile_id not in (select tile_id from images)""").fetchone()[0]
        if mapped < traversed or dangling:
            if not silent:
                logger.debug("map/images disagree; rewinding compression cursor")
            last_rowid = 0

    # Rebuild the content index from rows an earlier pass may have written so
    # dedupe survives a resume without re-reading their payloads.
    seen = {}
    for tile_id, tile_data in cur.execute(
            "select tile_id, tile_data from images"):
        if tile_data is None:
            continue
        seen.setdefault(content_tile_id(tile_data), tile_id)

    while True:
        rows = cur.execute("""
            select rowid, zoom_level, tile_column, tile_row, tile_data
            from tiles where rowid > ? order by rowid limit ?""",
            (last_rowid, chunk)).fetchall()
        if not rows:
            break
        for rowid, z, x, y, tile_data in rows:
            digest = content_tile_id(tile_data)
            tile_id = seen.get(digest)
            if tile_id is None:
                tile_id = digest
                seen[digest] = tile_id
                unique += 1
                cur.execute("""
                    insert or ignore into images (tile_id, tile_data)
                    values (?, ?)""", (tile_id, sqlite3.Binary(tile_data)))
            else:
                overlapping += 1
            # Preserve a grid_id that was attached by a grid import.
            cur.execute("""
                insert into map
                    (zoom_level, tile_column, tile_row, tile_id)
                values (?, ?, ?, ?)
                on conflict(zoom_level, tile_column, tile_row)
                do update set tile_id = excluded.tile_id""",
                (z, x, y, tile_id))
            copied += 1
            last_rowid = rowid
        cur.execute("""
            INSERT INTO _mbutil_compress_progress
                (progress_key, last_rowid, total, phase)
            VALUES ('tiles', ?, ?, 'copy')
            ON CONFLICT(progress_key) DO UPDATE SET
                last_rowid = excluded.last_rowid,
                total = excluded.total,
                phase = excluded.phase
            """, (last_rowid, total_tiles))
        con.commit()

    stats = _record_compression_audit(cur, copied)
    cur.execute("""
        INSERT INTO _mbutil_compress_progress
            (progress_key, last_rowid, total, phase)
        VALUES ('tiles', ?, ?, 'copied')
        ON CONFLICT(progress_key) DO UPDATE SET
            last_rowid = excluded.last_rowid,
            total = excluded.total,
            phase = excluded.phase
        """, (last_rowid, total_tiles))
    con.commit()
    if not silent:
        logger.debug("%d tiles copied (%d unique, %d reused)"
            % (copied, stats['unique_images'], stats['reused_images']))
    return {'tiles_scanned': copied,
            'unique_images': stats['unique_images'],
            'reused_images': stats['reused_images'],
            'resumed_from': resumed_from}


def compression_finalize(cur, con, silent):
    if not silent:
        logger.debug('Finalizing database compression.')
    if _object_type(cur, 'tiles') == 'table':
        source_rows = cur.execute('select count(1) from tiles').fetchone()[0]
        map_rows = cur.execute('select count(1) from map').fetchone()[0]
        if map_rows < source_rows:
            raise RuntimeError(
                'refusing to finalize: %d source tiles but only %d map rows; '
                're-run compression with --resume' % (source_rows, map_rows))
        cur.execute("""drop table tiles;""")
    if _object_type(cur, 'tiles') is None:
        cur.execute("""create view tiles as
            select map.zoom_level as zoom_level,
            map.tile_column as tile_column,
            map.tile_row as tile_row,
            images.tile_data as tile_data FROM
            map JOIN images on images.tile_id = map.tile_id;""")
    cur.execute("""
          CREATE UNIQUE INDEX IF NOT EXISTS map_index on map
            (zoom_level, tile_column, tile_row);""")
    cur.execute("""
          CREATE UNIQUE INDEX IF NOT EXISTS images_id on images
            (tile_id);""")

    # Workaround for python>=3.6.0,python<3.6.2
    # https://bugs.python.org/issue28518
    con.isolation_level = None
    cur.execute("""vacuum;""")
    con.isolation_level = ''  # reset default value of isolation_level

    cur.execute("""analyze;""")


def compression_status(mbtiles_file):
    """Return resumable compression progress for a file."""
    con = sqlite3.connect(mbtiles_file)
    try:
        row = con.execute("""
            select last_rowid, total, phase from _mbutil_compress_progress
            where progress_key = 'tiles'""").fetchone()
    except sqlite3.OperationalError:
        row = None
    finally:
        con.close()
    if not row:
        return {'started': False, 'last_rowid': 0, 'total': 0,
                'phase': None}
    return {'started': True, 'last_rowid': row[0], 'total': row[1],
            'phase': row[2]}


def compress_mbtiles(mbtiles_file, chunk=256, resume=True, silent=False,
                     finalize=True):
    """Compress a raw MBTiles file in place, resuming an earlier run.

    This is the recoverable entry point: after an interruption it continues
    from the committed keyset position and then validates that every source
    tile reached the map table.
    """
    con = mbtiles_connect(mbtiles_file, silent)
    try:
        cur = con.cursor()
        optimize_connection(cur)
        if _object_type(cur, 'tiles') is None:
            raise ValueError("no tiles table or view in %s" % mbtiles_file)
        compression_prepare(cur, silent)
        stats = compression_do(cur, con, chunk, silent, resume=resume)
        if finalize and _object_type(cur, 'tiles') == 'table':
            compression_finalize(cur, con, silent)
        stats['status'] = _compression_status_cur(cur)
        return stats
    finally:
        con.close()


def _compression_status_cur(cur):
    try:
        row = cur.execute("""
            select last_rowid, total, phase from _mbutil_compress_progress
            where progress_key = 'tiles'""").fetchone()
    except sqlite3.OperationalError:
        row = None
    if not row:
        return {'started': False, 'last_rowid': 0, 'total': 0, 'phase': None}
    return {'started': True, 'last_rowid': row[0], 'total': row[1],
            'phase': row[2]}


# ---------------------------------------------------------------------------
# Import / export
# ---------------------------------------------------------------------------

def get_dirs(path):
    return [name for name in os.listdir(path)
        if os.path.isdir(os.path.join(path, name))]

def disk_to_mbtiles(directory_path, mbtiles_file, **kwargs):

    silent = kwargs.get('silent')

    if not silent:
        logger.info("Importing disk to MBTiles")
        logger.debug("%s --> %s" % (directory_path, mbtiles_file))

    con = mbtiles_connect(mbtiles_file, silent)
    try:
        cur = con.cursor()
        optimize_connection(cur)
        mbtiles_setup(cur)
        #~ image_format = 'png'
        image_format = kwargs.get('format', 'png')

        try:
            with open(os.path.join(directory_path, 'metadata.json'), 'r') as handle:
                metadata = json.load(handle)
            image_format = kwargs.get('format')
            for name, value in metadata.items():
                cur.execute('insert into metadata (name, value) values (?, ?)',
                    (name, value))
            if not silent:
                logger.info('metadata from metadata.json restored')
        except IOError:
            if not silent:
                logger.warning('metadata.json not found')

        count = 0
        start_time = time.time()

        for zoom_dir in get_dirs(directory_path):
            if kwargs.get("scheme") == 'ags':
                if not "L" in zoom_dir:
                    if not silent:
                        logger.warning("You appear to be using an ags scheme on an non-arcgis Server cache.")
                z = int(zoom_dir.replace("L", ""))
            elif kwargs.get("scheme") == 'gwc':
                z=int(zoom_dir[-2:])
            else:
                if "L" in zoom_dir:
                    if not silent:
                        logger.warning("You appear to be using a %s scheme on an arcgis Server cache. Try using --scheme=ags instead" % kwargs.get("scheme"))
                z = int(zoom_dir)
            for row_dir in get_dirs(os.path.join(directory_path, zoom_dir)):
                if kwargs.get("scheme") == 'ags':
                    y = flip_y(z, int(row_dir.replace("R", ""), 16))
                elif kwargs.get("scheme") == 'gwc':
                    pass
                elif kwargs.get("scheme") == 'zyx':
                    y = flip_y(int(z), int(row_dir))
                else:
                    x = int(row_dir)
                for current_file in os.listdir(os.path.join(directory_path, zoom_dir, row_dir)):
                    if current_file == ".DS_Store" and not silent:
                        logger.warning("Your OS is MacOS,and the .DS_Store file will be ignored.")
                    else:
                        file_name, ext = current_file.split('.',1)
                        f = open(os.path.join(directory_path, zoom_dir, row_dir, current_file), 'rb')
                        file_content = f.read()
                        f.close()
                        if kwargs.get('scheme') == 'xyz':
                            y = flip_y(int(z), int(file_name))
                        elif kwargs.get("scheme") == 'ags':
                            x = int(file_name.replace("C", ""), 16)
                        elif kwargs.get("scheme") == 'gwc':
                            x, y = file_name.split('_')
                            x = int(x)
                            y = int(y)
                        elif kwargs.get("scheme") == 'zyx':
                            x = int(file_name)
                        else:
                            y = int(file_name)

                        if (ext == image_format):
                            if not silent:
                                logger.debug(' Read tile from Zoom (z): %i\tCol (x): %i\tRow (y): %i' % (z, x, y))
                            cur.execute("""insert into tiles (zoom_level,
                                tile_column, tile_row, tile_data) values
                                (?, ?, ?, ?);""",
                                (z, x, y, sqlite3.Binary(file_content)))
                            count = count + 1
                            if (count % 100) == 0 and not silent:
                                logger.info(" %s tiles inserted (%d tiles/sec)" % (count, count / (time.time() - start_time)))
                        elif (ext == 'grid.json'):
                            if not silent:
                                logger.debug(' Read grid from Zoom (z): %i\tCol (x): %i\tRow (y): %i' % (z, x, y))
                            # Remove potential callback with regex
                            file_content = file_content.decode('utf-8')
                            has_callback = re.match(r'[\w\s=+-/]+\(({(.|\n)*})\);?', file_content)
                            if has_callback:
                                file_content = has_callback.group(1)
                            utfgrid = json.loads(file_content)

                            data = utfgrid.pop('data')
                            compressed = zlib.compress(json.dumps(utfgrid).encode())
                            cur.execute("""insert into grids (zoom_level, tile_column, tile_row, grid) values (?, ?, ?, ?) """, (z, x, y, sqlite3.Binary(compressed)))
                            grid_keys = [k for k in utfgrid['keys'] if k != ""]
                            for key_name in grid_keys:
                                key_json = data[key_name]
                                cur.execute("""insert into grid_data (zoom_level, tile_column, tile_row, key_name, key_json) values (?, ?, ?, ?, ?);""", (z, x, y, key_name, json.dumps(key_json)))

        if not silent:
            logger.debug('tiles (and grids) inserted.')

        if kwargs.get('compression', False):
            compression_prepare(cur, silent)
            compression_do(cur, con, 256, silent,
                           resume=kwargs.get('resume', True))
            compression_finalize(cur, con, silent)

        optimize_database(con, silent)
        con.commit()
    finally:
        con.close()

def mbtiles_metadata_to_disk(mbtiles_file, **kwargs):
    silent = kwargs.get('silent')
    if not silent:
        logger.debug("Exporting MBTiles metatdata from %s" % mbtiles_file)
    con = mbtiles_connect(mbtiles_file, silent)
    metadata = dict(con.execute('select name, value from metadata;').fetchall())
    if not silent:
        logger.debug(json.dumps(metadata, indent=2))

def mbtiles_to_disk(mbtiles_file, directory_path, **kwargs):
    silent = kwargs.get('silent')
    if not silent:
        logger.debug("Exporting MBTiles to disk")
        logger.debug("%s --> %s" % (mbtiles_file, directory_path))
    con = mbtiles_connect(mbtiles_file, silent)
    os.mkdir("%s" % directory_path)
    metadata = dict(con.execute('select name, value from metadata;').fetchall())
    with open(os.path.join(directory_path, 'metadata.json'), 'w') as handle:
        json.dump(metadata, handle, indent=4)
    count = con.execute('select count(zoom_level) from tiles;').fetchone()[0]
    done = 0
    base_path = directory_path
    if not os.path.isdir(base_path):
        os.makedirs(base_path)

    # if interactivity
    formatter = metadata.get('formatter')
    if formatter:
        layer_json = os.path.join(base_path, 'layer.json')
        formatter_json = {"formatter":formatter}
        open(layer_json, 'w').write(json.dumps(formatter_json))

    tiles = con.execute('select zoom_level, tile_column, tile_row, tile_data from tiles;')
    t = tiles.fetchone()
    while t:
        z = t[0]
        x = t[1]
        y = t[2]
        if kwargs.get('scheme') == 'xyz':
            y = flip_y(z,y)
            if not silent:
                logger.debug('flipping')
            tile_dir = os.path.join(base_path, str(z), str(x))
        elif kwargs.get('scheme') == 'wms':
            tile_dir = os.path.join(base_path,
                "%02d" % (z),
                "%03d" % (int(x) / 1000000),
                "%03d" % ((int(x) / 1000) % 1000),
                "%03d" % (int(x) % 1000),
                "%03d" % (int(y) / 1000000),
                "%03d" % ((int(y) / 1000) % 1000))
        else:
            tile_dir = os.path.join(base_path, str(z), str(x))
        if not os.path.isdir(tile_dir):
            os.makedirs(tile_dir)
        if kwargs.get('scheme') == 'wms':
            tile = os.path.join(tile_dir,'%03d.%s' % (int(y) % 1000, kwargs.get('format', 'png')))
        else:
            tile = os.path.join(tile_dir,'%s.%s' % (y, kwargs.get('format', 'png')))
        f = open(tile, 'wb')
        f.write(t[3])
        f.close()
        done = done + 1
        if not silent:
            logger.info('%s / %s tiles exported' % (done, count))
        t = tiles.fetchone()

    # grids
    callback = kwargs.get('callback')
    done = 0
    try:
        count = con.execute('select count(zoom_level) from grids;').fetchone()[0]
        grids = con.execute('select zoom_level, tile_column, tile_row, grid from grids;')
        g = grids.fetchone()
    except sqlite3.OperationalError:
        g = None # no grids table
    while g:
        zoom_level = g[0] # z
        tile_column = g[1] # x
        y = g[2] # y
        grid_data_cursor = con.execute('''select key_name, key_json FROM
            grid_data WHERE
            zoom_level = %(zoom_level)d and
            tile_column = %(tile_column)d and
            tile_row = %(y)d;''' % locals() )
        if kwargs.get('scheme') == 'xyz':
            y = flip_y(zoom_level,y)
        grid_dir = os.path.join(base_path, str(zoom_level), str(tile_column))
        if not os.path.isdir(grid_dir):
            os.makedirs(grid_dir)
        grid = os.path.join(grid_dir,'%s.grid.json' % (y))
        f = open(grid, 'w')
        grid_json = json.loads(zlib.decompress(g[3]).decode('utf-8'))
        # join up with the grid 'data' which is in pieces when stored in mbtiles file
        grid_data = grid_data_cursor.fetchone()
        data = {}
        while grid_data:
            data[grid_data[0]] = json.loads(grid_data[1])
            grid_data = grid_data_cursor.fetchone()
        grid_json['data'] = data
        if callback in (None, "", "false", "null"):
            f.write(json.dumps(grid_json))
        else:
            f.write('%s(%s);' % (callback, json.dumps(grid_json)))
        f.close()
        done = done + 1
        if not silent:
            logger.info('%s / %s grids exported' % (done, count))
        g = grids.fetchone()
