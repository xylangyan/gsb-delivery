#!/usr/bin/env python

# MBUtil release workflow
#
# A local, hand-off-able workflow that turns an archived MBTiles tile library
# into versioned releases:
#
#   source.mbtiles --init--> v1 --stage(order)--> ... --publish--> v2 ...
#
# Design rules that the rest of this module guarantees:
#
# * Images and UTFGrids live in two independent content namespaces.  An image
#   object is addressed by its bytes, a grid object by its grid/keys/data
#   payload.  A shared coordinate never forces a shared id across the two.
# * A published version is immutable.  Old pages keep resolving through the
#   physical object they referenced at publication time, even after a later
#   correction moves or replaces that coordinate.
# * A correction is staged against an order id and only becomes visible at
#   publish time.  Publish is atomic: a half-built version is never visible.
# * Publishing touches only the coordinates named by the correction; it never
#   walks source rowid ranges or flattens deletion holes.
# * Every release is exported as a normal MBTiles file readable through the
#   standard `tiles`, `grids` and `grid_data` views, with an auditable record
#   of the bytes saved by content deduplication.

import hashlib
import json
import os
import re
import shutil
import sqlite3
import time
import zlib

RELEASE_FORMAT = 'mbutil-release/1'
_HEX32 = re.compile(r'^[0-9a-f]{32}$')
_SAFE = re.compile(r'^[A-Za-z0-9._-]+$')


class ReleaseError(Exception):
    pass


# ---------------------------------------------------------------------------
# Small filesystem helpers
# ---------------------------------------------------------------------------

def _utcnow():
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


def _as_bytes(value):
    if isinstance(value, bytes):
        return value
    if isinstance(value, bytearray):
        return bytes(value)
    if isinstance(value, memoryview):
        return value.tobytes()
    if isinstance(value, str):
        return value.encode('utf-8')
    raise ReleaseError('cannot treat %r as bytes' % (type(value),))


def _md5(data):
    return hashlib.md5(_as_bytes(data)).hexdigest()


def _read_bytes(path):
    with open(path, 'rb') as handle:
        return handle.read()


def _atomic_write(path, data):
    directory = os.path.dirname(path) or '.'
    if not os.path.isdir(directory):
        os.makedirs(directory)
    tmp = '%s.tmp-%d' % (path, os.getpid())
    with open(tmp, 'wb') as handle:
        handle.write(_as_bytes(data))
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def _atomic_write_json(path, obj):
    payload = json.dumps(obj, indent=2, sort_keys=True).encode('utf-8')
    _atomic_write(path, payload)


def _load_json(path, default=None):
    if not os.path.isfile(path):
        return default
    with open(path, 'r') as handle:
        return json.load(handle)


def _safe_component(name, kind='name'):
    if not isinstance(name, str) or not name:
        raise ReleaseError('%s must be a non-empty string' % kind)
    if not _SAFE.match(name) or name in ('.', '..'):
        raise ReleaseError(
            '%s %r may only contain letters, digits, dot, dash and underscore'
            % (kind, name))
    return name


def _canonical_json(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':'))


def _parse_grid_text(text):
    """Parse a UTFGrid JSON/JSONP file into {grid, keys, data}."""
    if isinstance(text, bytes):
        text = text.decode('utf-8')
    match = re.match(r'[\w\s=+\-/]+\(({(.|\n)*})\);?\s*$', text)
    if match:
        text = match.group(1)
    payload = json.loads(text)
    if not isinstance(payload, dict) or 'grid' not in payload:
        raise ReleaseError('grid payload is not a UTFGrid object')
    return {
        'grid': payload['grid'],
        'keys': list(payload.get('keys') or []),
        'data': dict(payload.get('data') or {}),
    }


# ---------------------------------------------------------------------------
# Standard MBTiles version schema
# ---------------------------------------------------------------------------

VERSION_SCHEMA = """
CREATE TABLE map (
    zoom_level INTEGER,
    tile_column INTEGER,
    tile_row INTEGER,
    tile_id TEXT,
    grid_id TEXT
);
CREATE TABLE images (
    tile_data BLOB,
    tile_id TEXT
);
CREATE TABLE grid_utfgrid (
    grid_id TEXT,
    grid_utfgrid BLOB
);
CREATE TABLE grid_key (
    grid_id TEXT,
    key_name TEXT
);
CREATE TABLE keymap (
    key_name TEXT,
    key_json TEXT
);
CREATE TABLE metadata (
    name TEXT,
    value TEXT
);
CREATE TABLE mbutil_audit (
    metric TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
CREATE UNIQUE INDEX map_index ON map
    (zoom_level, tile_column, tile_row);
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
    FROM map
    JOIN images ON images.tile_id = map.tile_id;
CREATE VIEW grids AS
    SELECT map.zoom_level AS zoom_level,
           map.tile_column AS tile_column,
           map.tile_row AS tile_row,
           grid_utfgrid.grid_utfgrid AS grid
    FROM map
    JOIN grid_utfgrid ON grid_utfgrid.grid_id = map.grid_id;
CREATE VIEW grid_data AS
    SELECT map.zoom_level AS zoom_level,
           map.tile_column AS tile_column,
           map.tile_row AS tile_row,
           keymap.key_name AS key_name,
           keymap.key_json AS key_json
    FROM map
    JOIN grid_key ON grid_key.grid_id = map.grid_id
    JOIN keymap ON keymap.key_name = grid_key.key_name;
"""


def _connect(path, create=False):
    if not create and not os.path.isfile(path):
        raise ReleaseError('no such MBTiles file: %s' % path)
    con = sqlite3.connect(path)
    con.text_factory = str
    return con


def _create_version_db(path):
    con = _connect(path, create=True)
    con.executescript(VERSION_SCHEMA)
    return con


def _table_exists(con, name, schema='main'):
    row = con.execute(
        "select 1 from %s.sqlite_master where type in ('table','view') "
        "and name = ?" % schema, (name,)).fetchone()
    return bool(row)


def _columns(con, name, schema='main'):
    return [r[1] for r in con.execute(
        'PRAGMA %s.table_info(%s)' % (schema, name))]


# ---------------------------------------------------------------------------
# Release store
# ---------------------------------------------------------------------------

class ReleaseStore(object):
    """A directory holding an object store and immutable release versions."""

    def __init__(self, root):
        self.root = os.path.abspath(root)
        self.objects_dir = os.path.join(self.root, 'objects')
        self.images_dir = os.path.join(self.objects_dir, 'images')
        self.grids_dir = os.path.join(self.objects_dir, 'grids')
        self.versions_dir = os.path.join(self.root, 'versions')
        self.staging_dir = os.path.join(self.root, 'staging')
        self.manifest_path = os.path.join(self.root, 'manifest.json')

    # -- layout and manifest -------------------------------------------------

    def _ensure_layout(self):
        for directory in (self.images_dir, self.grids_dir,
                          self.versions_dir, self.staging_dir):
            if not os.path.isdir(directory):
                os.makedirs(directory)

    def _empty_manifest(self):
        return {
            'format': RELEASE_FORMAT,
            'created': _utcnow(),
            'updated': _utcnow(),
            'versions': {},
            'latest': None,
            'next_sequence': 1,
            'staging': {},
            'store_audit': {},
        }

    def manifest(self):
        data = _load_json(self.manifest_path)
        if data is None:
            return self._empty_manifest()
        if data.get('format') != RELEASE_FORMAT:
            raise ReleaseError('unsupported release format in %s'
                               % self.manifest_path)
        return data

    def _save_manifest(self, manifest):
        manifest['updated'] = _utcnow()
        self._ensure_layout()
        _atomic_write_json(self.manifest_path, manifest)

    def _version_dir(self, version):
        return os.path.join(self.versions_dir, _safe_component(version, 'version'))

    def _version_db(self, version):
        return os.path.join(self._version_dir(version), 'tiles.mbtiles')

    def _version_info_path(self, version):
        return os.path.join(self._version_dir(version), 'release.json')

    # -- object store --------------------------------------------------------

    def _image_path(self, tile_id):
        return os.path.join(self.images_dir, tile_id + '.bin')

    def _grid_path(self, grid_id):
        return os.path.join(self.grids_dir, grid_id + '.json')

    def _put_image(self, data):
        data = _as_bytes(data)
        tile_id = _md5(data)
        path = self._image_path(tile_id)
        if os.path.isfile(path):
            with open(path, 'rb') as handle:
                if handle.read() != data:
                    raise ReleaseError(
                        'image content collision for id %s' % tile_id)
        else:
            _atomic_write(path, data)
        return tile_id

    def _put_grid(self, grid, keys=None, data=None):
        from mbutil.util import content_grid_id
        obj = {
            'grid': grid,
            'keys': list(keys or []),
            'data': dict(data or {}),
        }
        grid_id = content_grid_id(grid, obj['keys'], obj['data'])
        path = self._grid_path(grid_id)
        payload = _canonical_json(obj).encode('utf-8')
        if os.path.isfile(path):
            with open(path, 'rb') as handle:
                if handle.read() != payload:
                    raise ReleaseError(
                        'grid content collision for id %s' % grid_id)
        else:
            _atomic_write(path, payload)
        return grid_id, obj

    def read_image(self, tile_id):
        path = self._image_path(tile_id)
        if not os.path.isfile(path):
            raise ReleaseError('missing image object %s' % tile_id)
        with open(path, 'rb') as handle:
            return handle.read()

    def read_grid(self, grid_id):
        path = self._grid_path(grid_id)
        if not os.path.isfile(path):
            raise ReleaseError('missing grid object %s' % grid_id)
        return _load_json(path)

    # -- source import -------------------------------------------------------

    def init_from_mbtiles(self, source, version='v1', metadata=None,
                          force=False):
        """Create the first immutable release from a raw or compressed file.

        Source rows are read by a plain ``select``, so deletion-created rowid
        holes do not truncate the archive.  Identical image bytes are stored
        once even when they appear at several coordinates.
        """
        version = _safe_component(version, 'version')
        manifest = self.manifest()
        if manifest['versions'] and not force:
            raise ReleaseError('release store already initialised')
        if force and os.path.isdir(self.root):
            if os.path.isdir(self.versions_dir):
                shutil.rmtree(self.versions_dir)
            if os.path.isdir(self.staging_dir):
                shutil.rmtree(self.staging_dir)
            if os.path.isdir(self.objects_dir):
                shutil.rmtree(self.objects_dir)
            if os.path.isfile(self.manifest_path):
                os.remove(self.manifest_path)
            manifest = self._empty_manifest()
        self._ensure_layout()

        temp_dir = os.path.join(self.versions_dir, '.tmp-' + version)
        if os.path.isdir(temp_dir):
            shutil.rmtree(temp_dir)
        os.makedirs(temp_dir)
        db_path = os.path.join(temp_dir, 'tiles.mbtiles')
        con = _create_version_db(db_path)
        try:
            source_metadata = self._import_source(con, source)
            if metadata:
                source_metadata.update(
                    {str(k): str(v) for k, v in metadata.items()})
            for name, value in source_metadata.items():
                con.execute(
                    'insert or replace into metadata (name, value) values (?, ?)',
                    (name, value))

            stats = self._stats(con)
            info = {
                'format': RELEASE_FORMAT,
                'version': version,
                'parent': None,
                'orders': [],
                'boundary': {
                    'orders': [],
                    'count': 0,
                    'parent': None,
                    'sequence': 1,
                    'published_at': _utcnow(),
                },
                'created': _utcnow(),
                'source': os.path.abspath(source),
                'stats': stats,
                'changes': [],
            }
            self._write_release_metadata(con, info)
            con.commit()
        finally:
            con.close()

        _atomic_write_json(os.path.join(temp_dir, 'release.json'), info)
        os.replace(temp_dir, self._version_dir(version))

        manifest['versions'][version] = info
        manifest['latest'] = version
        manifest['next_sequence'] = 2
        manifest['staging'] = {}
        self._refresh_store_audit(manifest)
        self._save_manifest(manifest)
        return info

    def _read_source(self, source):
        """Open the source and return metadata, a streaming tile cursor and
        grids.  Callers must close the returned connection."""
        con = _connect(source)
        metadata = {}
        if _table_exists(con, 'metadata'):
            metadata = dict(con.execute(
                'select name, value from metadata').fetchall())

        tiles = None
        if _table_exists(con, 'tiles'):
            tiles = con.execute(
                'select zoom_level, tile_column, tile_row, tile_data '
                'from tiles')

        grid_data = {}
        if _table_exists(con, 'grid_data'):
            for z, x, y, key, value in con.execute(
                    'select zoom_level, tile_column, tile_row, key_name, '
                    'key_json from grid_data'):
                coord = (int(z), int(x), int(y))
                grid_data.setdefault(coord, {})[key] = json.loads(value)

        grids = {}
        if _table_exists(con, 'grids'):
            for z, x, y, blob in con.execute(
                    'select zoom_level, tile_column, tile_row, grid '
                    'from grids'):
                coord = (int(z), int(x), int(y))
                raw = _as_bytes(blob)
                try:
                    raw = zlib.decompress(raw)
                except zlib.error:
                    pass
                payload = json.loads(raw.decode('utf-8'))
                keys = list(payload.get('keys') or [])
                data = payload.get('data')
                if data is None:
                    data = grid_data.get(coord, {})
                grids[coord] = {
                    'grid': payload['grid'],
                    'keys': keys,
                    'data': data,
                }
        return con, metadata, tiles, grids

    def _import_source(self, con, source):
        """Stream source tiles and grids into the new version DB."""
        source_con, metadata, tile_cursor, grids = self._read_source(source)
        try:
            seen_images = {}
            seen_grids = set()
            if tile_cursor is not None:
                for z, x, y, data in tile_cursor:
                    coord = (int(z), int(x), int(y))
                    data = _as_bytes(data)
                    digest = _md5(data)
                    tile_id = seen_images.get(digest)
                    if tile_id is None:
                        tile_id = self._put_image(data)
                        seen_images[digest] = tile_id
                    self._ensure_image_row(con, tile_id)
                    con.execute(
                        'insert into map '
                        '(zoom_level, tile_column, tile_row, tile_id) '
                        'values (?, ?, ?, ?) '
                        'on conflict(zoom_level, tile_column, tile_row) '
                        'do update set tile_id = excluded.tile_id',
                        (coord[0], coord[1], coord[2], tile_id))
            for coord, grid in grids.items():
                grid_id, obj = self._put_grid(
                    grid['grid'], grid['keys'], grid['data'])
                if grid_id not in seen_grids:
                    seen_grids.add(grid_id)
                    self._ensure_grid_rows(con, grid_id, obj)
                z, x, y = coord
                con.execute(
                    'insert into map '
                    '(zoom_level, tile_column, tile_row, grid_id) '
                    'values (?, ?, ?, ?) '
                    'on conflict(zoom_level, tile_column, tile_row) do '
                    'update set grid_id = excluded.grid_id',
                    (z, x, y, grid_id))
        finally:
            source_con.close()
        return metadata

    # -- writing content into a version DB -----------------------------------

    def _ensure_image_row(self, con, tile_id):
        exists = con.execute(
            'select 1 from images where tile_id = ?', (tile_id,)).fetchone()
        if exists:
            return
        data = self.read_image(tile_id)
        con.execute('insert into images (tile_data, tile_id) values (?, ?)',
                    (sqlite3.Binary(data), tile_id))

    def _ensure_grid_rows(self, con, grid_id, obj=None):
        """Materialise one grid, rewriting key ids so the standard, global
        ``keymap(key_name, key_json)`` table stays unambiguous.

        The standard schema keys ``keymap`` by ``key_name`` alone.  Two grids
        in one version may legitimately use the same key id with different
        labels (for example an old page and a corrected page at the same
        coordinate), so a conflicting key id is renumbered inside this grid's
        ``grid`` matrix and keys list.  The grid object itself, and therefore
        its content id, is unchanged.
        """
        exists = con.execute(
            'select 1 from grid_utfgrid where grid_id = ?',
            (grid_id,)).fetchone()
        if exists:
            return
        if obj is None:
            obj = self.read_grid(grid_id)
        grid = obj['grid']
        keys = list(obj.get('keys') or [])
        data = obj.get('data') or {}

        remap = {}
        used = set(r[0] for r in con.execute(
            'select key_name from keymap'))
        for index, key in enumerate(keys):
            if key == '':
                continue
            key_json = json.dumps(data[key], sort_keys=True) if key in data \
                else None
            previous = con.execute(
                'select key_json from keymap where key_name = ?',
                (key,)).fetchone()
            if previous is None or previous[0] == key_json:
                continue
            candidate = 1
            while str(candidate) in used:
                candidate += 1
            new_key = str(candidate)
            used.add(new_key)
            remap[key] = new_key
            keys[index] = new_key

        if remap:
            def translate(cell):
                try:
                    return remap.get(cell, cell)
                except TypeError:
                    return cell
            grid = [[translate(cell) for cell in row] for row in grid]

        compact = {'grid': grid, 'keys': keys}
        blob = zlib.compress(_canonical_json(compact).encode('utf-8'))
        con.execute(
            'insert into grid_utfgrid (grid_id, grid_utfgrid) values (?, ?)',
            (grid_id, sqlite3.Binary(blob)))
        for index, key in enumerate(keys):
            if key == '':
                continue
            con.execute(
                'insert or ignore into grid_key (grid_id, key_name) '
                'values (?, ?)', (grid_id, key))
            source_key = obj['keys'][index] if index < len(obj['keys']) \
                else key
            if source_key in data:
                key_json = json.dumps(data[source_key], sort_keys=True)
                con.execute(
                    'insert or replace into keymap (key_name, key_json) '
                    'values (?, ?)', (key, key_json))

    # -- staging -------------------------------------------------------------

    def stage_correction(self, order, edits, note=None):
        """Stage a work-order correction for the next publish.

        ``edits`` is a list of dicts.  Supported operations:

          {"op": "put", "z": Z, "x": X, "y": Y, "image": ..., "grid": ...}
          {"op": "delete", "z": Z, "x": X, "y": Y}
          {"op": "move", "from": [Z,X,Y], "to": [Z,X,Y],
           "image": ..., "grid": ...}

        ``image`` may be bytes, a path, an object id, ``"keep"`` or ``None``.
        ``grid`` may be a full UTFGrid dict, a path, an object id, ``"keep"``
        or ``None``.  Omitting a field keeps the current object; passing
        ``None`` clears it.
        """
        _safe_component(order, 'order')
        manifest = self.manifest()
        if not manifest['versions']:
            raise ReleaseError('initialise a release before staging corrections')
        if order in manifest['versions']:
            raise ReleaseError(
                'order %s names an already published version' % order)

        if os.path.isdir(os.path.join(self.staging_dir, order)):
            # A crash may have left the directory before the manifest entry
            # was written.  Recover it and compare fingerprints.
            existing = _load_json(os.path.join(
                self.staging_dir, order, 'correction.json'))
            fingerprint = _edits_fingerprint(edits)
            if existing and existing.get('fingerprint') == fingerprint:
                manifest['staging'][order] = {
                    'order': order,
                    'note': existing.get('note'),
                    'staged_at': existing.get('staged_at'),
                    'edits': len(existing.get('edits') or []),
                }
                self._save_manifest(manifest)
                return existing
        if order in manifest['staging']:
            raise ReleaseError('order %s is already staged' % order)
        if os.path.isdir(os.path.join(self.staging_dir, order)) and \
                order not in manifest['versions']:
            raise ReleaseError('order %s is already staged' % order)

        self._ensure_layout()
        temp_dir = os.path.join(self.staging_dir, '.tmp-' + order)
        if os.path.isdir(temp_dir):
            shutil.rmtree(temp_dir)
        os.makedirs(temp_dir)
        payload_dir = os.path.join(temp_dir, 'payload')
        os.makedirs(payload_dir)

        normalised = self._normalise_edits(edits, payload_dir)
        correction = {
            'order': order,
            'note': note,
            'staged_at': _utcnow(),
            'fingerprint': _edits_fingerprint(edits),
            'edits': normalised,
        }
        _atomic_write_json(os.path.join(temp_dir, 'correction.json'), correction)
        final_dir = os.path.join(self.staging_dir, order)
        if os.path.isdir(final_dir):
            shutil.rmtree(final_dir)
        os.replace(temp_dir, final_dir)

        manifest['staging'][order] = {
            'order': order,
            'note': note,
            'staged_at': correction['staged_at'],
            'edits': len(normalised),
        }
        self._save_manifest(manifest)
        return correction

    def _normalise_edits(self, edits, payload_dir=None):
        if not isinstance(edits, list) or not edits:
            raise ReleaseError('a correction must contain at least one edit')
        result = []
        for index, edit in enumerate(edits):
            if not isinstance(edit, dict):
                raise ReleaseError('edit %d is not an object' % index)
            item = dict(edit)
            op = item.get('op') or item.get('action') or 'put'
            item['op'] = op
            if op not in ('put', 'move', 'delete'):
                raise ReleaseError('unknown edit operation %r' % op)
            if op == 'move':
                item['from'] = list(_edit_coord(item, 'from'))
                item['to'] = list(_edit_coord(item, 'to'))
            else:
                item['coord'] = list(_edit_coord(item))
            if payload_dir is not None:
                if 'image' in item:
                    item['image'] = self._stage_image(
                        item['image'], payload_dir, index)
                if 'grid' in item:
                    item['grid'] = self._stage_grid(
                        item['grid'], payload_dir, index)
            result.append(item)
        return result

    def _stage_image(self, value, payload_dir, index):
        if value is None or value == 'keep':
            return value
        if isinstance(value, dict):
            if value.get('keep'):
                return 'keep'
            if 'object' in value or 'tile_id' in value:
                tile_id = value.get('object') or value.get('tile_id')
                if not _HEX32.match(str(tile_id)):
                    raise ReleaseError('invalid image object id %r' % tile_id)
                return {'object': tile_id}
            if 'path' in value:
                value = value['path']
            elif 'data' in value:
                value = value['data']
            else:
                raise ReleaseError('unsupported image reference %r' % value)
        if isinstance(value, (bytes, bytearray, memoryview)):
            data = _as_bytes(value)
            tile_id = _md5(data)
            name = '%d_image_%s.bin' % (index, tile_id)
            _atomic_write(os.path.join(payload_dir, name), data)
            return {'payload': 'payload/' + name}
        if isinstance(value, str):
            if value == 'keep':
                return 'keep'
            if os.path.isfile(value):
                with open(value, 'rb') as handle:
                    data = handle.read()
                tile_id = _md5(data)
                name = '%d_image_%s.bin' % (index, tile_id)
                _atomic_write(os.path.join(payload_dir, name), data)
                return {'payload': 'payload/' + name}
            if _HEX32.match(value):
                return {'object': value}
        raise ReleaseError('unsupported image reference %r' % (value,))

    def _stage_grid(self, value, payload_dir, index):
        if value is None or value == 'keep':
            return value
        if isinstance(value, dict):
            if value.get('keep'):
                return 'keep'
            if 'object' in value or 'grid_id' in value:
                grid_id = str(value.get('object') or value.get('grid_id') or '')
                if not grid_id:
                    raise ReleaseError('invalid grid object id %r' % grid_id)
                return {'object': grid_id}
            if 'grid' in value:
                payload = {
                    'grid': value['grid'],
                    'keys': list(value.get('keys') or []),
                    'data': dict(value.get('data') or {}),
                }
                name = '%d_grid_%s.json' % (index, _md5(
                    _canonical_json(payload).encode('utf-8')))
                _atomic_write(os.path.join(payload_dir, name),
                              _canonical_json(payload).encode('utf-8'))
                return {'payload': 'payload/' + name}
            if 'path' in value:
                value = value['path']
            elif 'data' in value:
                value = value['data']
            else:
                raise ReleaseError('unsupported grid reference %r' % value)
        if isinstance(value, str):
            if value == 'keep':
                return 'keep'
            if os.path.isfile(value):
                payload = _parse_grid_text(_read_bytes(value))
                name = '%d_grid_%s.json' % (index, _md5(
                    _canonical_json(payload).encode('utf-8')))
                _atomic_write(os.path.join(payload_dir, name),
                              _canonical_json(payload).encode('utf-8'))
                return {'payload': 'payload/' + name}
            if _HEX32.match(value):
                return {'object': value}
        raise ReleaseError('unsupported grid reference %r' % (value,))

    # -- publishing ----------------------------------------------------------

    def publish(self, version=None, orders=None):
        """Atomically create a new immutable version from staged corrections.

        All staged orders are included by default.  Passing ``orders`` sets
        the actual release boundary explicitly and leaves every other staged
        order for a later release.  Re-publishing an existing version is
        idempotent and leaves all earlier versions untouched.
        """
        manifest = self.manifest()
        if not manifest['versions']:
            raise ReleaseError('initialise a release before publishing')
        staging = manifest['staging']

        if version is not None:
            version = _safe_component(version, 'version')
            if version in manifest['versions']:
                return self._recover_published(manifest, version)
            if os.path.isdir(self._version_dir(version)):
                # Crash after the atomic swap but before the manifest update.
                return self._recover_published(manifest, version)

        if not staging:
            raise ReleaseError('no staged corrections to publish')

        if orders is None:
            selected = list(staging.keys())
        else:
            selected = list(orders)
            missing = [o for o in selected if o not in staging]
            if missing:
                raise ReleaseError('not staged: %s' % ', '.join(missing))

        if version is None:
            version = 'v%d' % manifest['next_sequence']

        parent = manifest['latest']
        parent_db = self._version_db(parent)
        if not os.path.isfile(parent_db):
            raise ReleaseError('parent version %s is missing' % parent)

        temp_dir = os.path.join(self.versions_dir, '.tmp-' + version)
        if os.path.isdir(temp_dir):
            shutil.rmtree(temp_dir)
        os.makedirs(temp_dir)
        db_path = os.path.join(temp_dir, 'tiles.mbtiles')
        con = _create_version_db(db_path)
        changes = {}
        try:
            self._copy_parent(con, parent_db)
            for order in selected:
                correction = _load_json(os.path.join(
                    self.staging_dir, order, 'correction.json'))
                if correction is None:
                    raise ReleaseError(
                        'staged order %s has no correction file' % order)
                order_dir = os.path.join(self.staging_dir, order)
                for edit in correction['edits']:
                    self._apply_edit(con, order_dir, edit, changes)

            self._prune_orphans(con)
            stats = self._stats(con)
            stats['changed_coordinates'] = len(changes)
            sequence = manifest['next_sequence']
            boundary = {
                'orders': selected,
                'count': len(selected),
                'parent': parent,
                'sequence': sequence,
                'published_at': _utcnow(),
            }
            info = {
                'format': RELEASE_FORMAT,
                'version': version,
                'parent': parent,
                'orders': selected,
                'boundary': boundary,
                'created': _utcnow(),
                'stats': stats,
                'changes': self._change_list(con, changes),
            }
            self._write_release_metadata(con, info)
            con.commit()
            # A crash between the version swap and the manifest write leaves a
            # complete version directory; record it before the swap so a
            # retry can recover deterministically.
            journal = os.path.join(temp_dir, 'release.json')
            _atomic_write_json(journal, info)
        finally:
            con.close()

        os.replace(temp_dir, self._version_dir(version))

        manifest['versions'][version] = info
        manifest['latest'] = version
        manifest['next_sequence'] = sequence + 1
        for order in selected:
            manifest['staging'].pop(order, None)
        self._refresh_store_audit(manifest)
        self._save_manifest(manifest)
        return info

    def _recover_published(self, manifest, version):
        info = _load_json(self._version_info_path(version))
        if info is None:
            raise ReleaseError('version %s exists but has no release record'
                               % version)
        manifest['versions'][version] = info
        for order in info.get('orders') or []:
            manifest['staging'].pop(order, None)
            staged = os.path.join(self.staging_dir, order)
            if os.path.isdir(staged):
                shutil.rmtree(staged)
        if manifest.get('latest') in (None, info.get('parent')):
            manifest['latest'] = version
        self._refresh_store_audit(manifest)
        self._save_manifest(manifest)
        return info

    def _copy_parent(self, con, parent_db):
        con.execute('ATTACH DATABASE ? AS parent', (parent_db,))
        try:
            con.execute(
                'insert into map (zoom_level, tile_column, tile_row, '
                'tile_id, grid_id) select zoom_level, tile_column, tile_row, '
                'tile_id, grid_id from parent.map')
            con.execute(
                'insert into images (tile_data, tile_id) '
                'select tile_data, tile_id from parent.images')
            con.execute(
                'insert into grid_utfgrid (grid_id, grid_utfgrid) '
                'select grid_id, grid_utfgrid from parent.grid_utfgrid')
            con.execute(
                'insert into grid_key (grid_id, key_name) '
                'select grid_id, key_name from parent.grid_key')
            con.execute(
                'insert into keymap (key_name, key_json) '
                'select key_name, key_json from parent.keymap')
            for name, value in con.execute(
                    'select name, value from parent.metadata').fetchall():
                con.execute(
                    'insert or replace into metadata (name, value) '
                    'values (?, ?)', (name, value))
        finally:
            con.commit()
            con.execute('DETACH DATABASE parent')

    def _apply_edit(self, con, order_dir, edit, changes):
        op = edit['op']
        if op == 'delete':
            coord = tuple(edit['coord'])
            con.execute(
                'delete from map where zoom_level = ? and tile_column = ? '
                'and tile_row = ?', coord)
            changes[coord] = {'op': 'delete'}
            return

        if op == 'move':
            source = tuple(edit['from'])
            target = tuple(edit['to'])
            row = con.execute(
                'select tile_id, grid_id from map where zoom_level = ? and '
                'tile_column = ? and tile_row = ?', source).fetchone()
            if row is None and not edit.get('allow_missing_from'):
                raise ReleaseError(
                    'move source %s is not present in the base version'
                    % (source,))
            base_tile, base_grid = row or (None, None)
            tile_id = self._resolve_image(
                con, order_dir, edit, base_tile)
            grid_id = self._resolve_grid(
                con, order_dir, edit, base_grid)
            con.execute(
                'delete from map where zoom_level = ? and tile_column = ? '
                'and tile_row = ?', source)
            self._write_map_row(con, target, tile_id, grid_id)
            changes[source] = {'op': 'move-from', 'to': list(target)}
            changes[target] = {'op': 'move-to', 'from': list(source)}
            return

        coord = tuple(edit['coord'])
        row = con.execute(
            'select tile_id, grid_id from map where zoom_level = ? and '
            'tile_column = ? and tile_row = ?', coord).fetchone()
        base_tile, base_grid = row or (None, None)
        tile_id = self._resolve_image(con, order_dir, edit, base_tile)
        grid_id = self._resolve_grid(con, order_dir, edit, base_grid)
        self._write_map_row(con, coord, tile_id, grid_id)
        changes[coord] = {'op': 'put', 'tile_id': tile_id,
                          'grid_id': grid_id}

    def _write_map_row(self, con, coord, tile_id, grid_id):
        z, x, y = coord
        if tile_id is None and grid_id is None:
            con.execute(
                'delete from map where zoom_level = ? and tile_column = ? '
                'and tile_row = ?', coord)
            return
        if tile_id is not None:
            self._ensure_image_row(con, tile_id)
        if grid_id is not None:
            self._ensure_grid_rows(con, grid_id)
        con.execute(
            'insert into map (zoom_level, tile_column, tile_row, tile_id, '
            'grid_id) values (?, ?, ?, ?, ?) '
            'on conflict(zoom_level, tile_column, tile_row) do update set '
            'tile_id = excluded.tile_id, grid_id = excluded.grid_id',
            (z, x, y, tile_id, grid_id))

    def _resolve_image(self, con, order_dir, edit, default):
        if 'image' not in edit:
            return default
        value = edit['image']
        if value is None:
            return None
        if value == 'keep':
            return default
        if isinstance(value, dict):
            if value.get('payload'):
                path = os.path.join(order_dir, value['payload'])
                with open(path, 'rb') as handle:
                    return self._put_image(handle.read())
            if value.get('object'):
                tile_id = value['object']
                self.read_image(tile_id)
                return tile_id
        raise ReleaseError('unsupported staged image reference %r' % (value,))

    def _resolve_grid(self, con, order_dir, edit, default):
        if 'grid' not in edit:
            return default
        value = edit['grid']
        if value is None:
            return None
        if value == 'keep':
            return default
        if isinstance(value, dict):
            if value.get('payload'):
                path = os.path.join(order_dir, value['payload'])
                payload = _parse_grid_text(_read_bytes(path))
                grid_id, _obj = self._put_grid(
                    payload['grid'], payload['keys'], payload['data'])
                return grid_id
            if value.get('object'):
                grid_id = value['object']
                self.read_grid(grid_id)
                return grid_id
        raise ReleaseError('unsupported staged grid reference %r' % (value,))

    def _prune_orphans(self, con):
        con.execute(
            'delete from map where tile_id is null and grid_id is null')
        con.execute(
            'delete from images where tile_id not in '
            '(select tile_id from map where tile_id is not null)')
        con.execute(
            'delete from grid_utfgrid where grid_id not in '
            '(select grid_id from map where grid_id is not null)')
        con.execute(
            'delete from grid_key where grid_id not in '
            '(select grid_id from map where grid_id is not null)')
        con.execute(
            'delete from keymap where key_name not in '
            '(select key_name from grid_key)')

    def _change_list(self, con, changes):
        result = []
        for coord, change in sorted(changes.items()):
            z, x, y = coord
            row = con.execute(
                'select tile_id, grid_id from map where zoom_level = ? and '
                'tile_column = ? and tile_row = ?', coord).fetchone()
            item = {
                'zoom_level': z,
                'tile_column': x,
                'tile_row': y,
                'op': change['op'],
            }
            item.update(change)
            if row is not None:
                item['tile_id'], item['grid_id'] = row
            result.append(item)
        return result

    # -- statistics and audit ------------------------------------------------

    def _stats(self, con):
        image_refs = con.execute(
            'select count(1) from map where tile_id is not null').fetchone()[0]
        distinct_images = con.execute(
            'select count(1) from images').fetchone()[0]
        image_logical = con.execute(
            'select coalesce(sum(length(images.tile_data)), 0) from map '
            'join images on images.tile_id = map.tile_id').fetchone()[0]
        image_stored = con.execute(
            'select coalesce(sum(length(tile_data)), 0) from images'
        ).fetchone()[0]

        grid_refs = con.execute(
            'select count(1) from map where grid_id is not null').fetchone()[0]
        distinct_grids = con.execute(
            'select count(1) from grid_utfgrid').fetchone()[0]
        grid_logical = con.execute(
            'select coalesce(sum(length(grid_utfgrid.grid_utfgrid)), 0) '
            'from map join grid_utfgrid '
            'on grid_utfgrid.grid_id = map.grid_id').fetchone()[0]
        grid_stored = con.execute(
            'select coalesce(sum(length(grid_utfgrid)), 0) from grid_utfgrid'
        ).fetchone()[0]

        row = con.execute(
            'select count(1), count(distinct tile_id) from map').fetchone()
        return {
            'map_rows': row[0],
            'tile_refs': row[0],
            'image_refs': image_refs,
            'distinct_images': distinct_images,
            'image_logical_bytes': image_logical,
            'image_stored_bytes': image_stored,
            'image_saved_bytes': image_logical - image_stored,
            'grid_refs': grid_refs,
            'distinct_grids': distinct_grids,
            'grid_logical_bytes': grid_logical,
            'grid_stored_bytes': grid_stored,
            'grid_saved_bytes': grid_logical - grid_stored,
            'total_saved_bytes': (image_logical - image_stored) +
                                 (grid_logical - grid_stored),
        }

    def _orphan_report(self, con):
        queries = {
            'orphan_images':
                'select count(1) from images where tile_id not in '
                '(select tile_id from map where tile_id is not null)',
            'missing_images':
                'select count(1) from map where tile_id is not null and '
                'tile_id not in (select tile_id from images)',
            'orphan_grids':
                'select count(1) from grid_utfgrid where grid_id not in '
                '(select grid_id from map where grid_id is not null)',
            'missing_grids':
                'select count(1) from map where grid_id is not null and '
                'grid_id not in (select grid_id from grid_utfgrid)',
            'orphan_grid_keys':
                'select count(1) from grid_key where grid_id not in '
                '(select grid_id from grid_utfgrid)',
            'orphan_keymap':
                'select count(1) from keymap where key_name not in '
                '(select key_name from grid_key)',
        }
        return {name: con.execute(sql).fetchone()[0]
                for name, sql in queries.items()}

    def _write_release_metadata(self, con, info):
        stats = info['stats']
        metrics = {
            'mbutil:release_version': info['version'],
            'mbutil:release_parent': info.get('parent') or '',
            'mbutil:release_orders': json.dumps(info.get('orders') or []),
            'mbutil:release_boundary': json.dumps(info.get('boundary') or {}),
            'mbutil:map_rows': stats['map_rows'],
            'mbutil:image_refs': stats['image_refs'],
            'mbutil:distinct_images': stats['distinct_images'],
            'mbutil:image_logical_bytes': stats['image_logical_bytes'],
            'mbutil:image_stored_bytes': stats['image_stored_bytes'],
            'mbutil:image_saved_bytes': stats['image_saved_bytes'],
            'mbutil:grid_refs': stats['grid_refs'],
            'mbutil:distinct_grids': stats['distinct_grids'],
            'mbutil:grid_logical_bytes': stats['grid_logical_bytes'],
            'mbutil:grid_stored_bytes': stats['grid_stored_bytes'],
            'mbutil:grid_saved_bytes': stats['grid_saved_bytes'],
            'mbutil:total_saved_bytes': stats['total_saved_bytes'],
        }
        for name, value in metrics.items():
            con.execute(
                'insert or replace into metadata (name, value) values (?, ?)',
                (name, str(value)))
        audit = {
            'map_rows': stats['map_rows'],
            'image_refs': stats['image_refs'],
            'distinct_images': stats['distinct_images'],
            'image_logical_bytes': stats['image_logical_bytes'],
            'image_stored_bytes': stats['image_stored_bytes'],
            'image_saved_bytes': stats['image_saved_bytes'],
            'grid_refs': stats['grid_refs'],
            'distinct_grids': stats['distinct_grids'],
            'grid_logical_bytes': stats['grid_logical_bytes'],
            'grid_stored_bytes': stats['grid_stored_bytes'],
            'grid_saved_bytes': stats['grid_saved_bytes'],
            'total_saved_bytes': stats['total_saved_bytes'],
        }
        for name, value in audit.items():
            con.execute(
                'insert or replace into mbutil_audit (metric, value) '
                'values (?, ?)', (name, int(value)))

    def _refresh_store_audit(self, manifest):
        image_bytes = self._dir_bytes(self.images_dir)
        grid_bytes = self._dir_bytes(self.grids_dir)
        logical_images = sum(
            v.get('stats', {}).get('image_logical_bytes', 0)
            for v in manifest['versions'].values())
        logical_grids = sum(
            v.get('stats', {}).get('grid_logical_bytes', 0)
            for v in manifest['versions'].values())
        manifest['store_audit'] = {
            'unique_image_objects': len(self._dir_files(self.images_dir)),
            'unique_grid_objects': len(self._dir_files(self.grids_dir)),
            'unique_image_bytes': image_bytes,
            'unique_grid_bytes': grid_bytes,
            'all_version_image_logical_bytes': logical_images,
            'all_version_grid_logical_bytes': logical_grids,
            'cross_version_saved_bytes':
                (logical_images - image_bytes) + (logical_grids - grid_bytes),
        }
        return manifest['store_audit']

    @staticmethod
    def _dir_files(directory):
        if not os.path.isdir(directory):
            return []
        return [os.path.join(directory, name) for name in os.listdir(directory)
                if os.path.isfile(os.path.join(directory, name))]

    def _dir_bytes(self, directory):
        return sum(os.path.getsize(path) for path in self._dir_files(directory))

    # -- reading and exporting -----------------------------------------------

    def resolve(self, version, z, x, y):
        """Resolve one logical page exactly as the standard views would."""
        db_path = self._version_db(version)
        con = _connect(db_path)
        try:
            row = con.execute(
                'select tile_id, grid_id from map where zoom_level = ? and '
                'tile_column = ? and tile_row = ?', (z, x, y)).fetchone()
            if row is None:
                return None
            tile_id, grid_id = row
            result = {
                'zoom_level': z,
                'tile_column': x,
                'tile_row': y,
                'tile_id': tile_id,
                'grid_id': grid_id,
                'image': None,
                'grid': None,
                'keys': None,
                'data': None,
            }
            if tile_id is not None:
                data = con.execute(
                    'select tile_data from images where tile_id = ?',
                    (tile_id,)).fetchone()
                result['image'] = bytes(data[0]) if data else None
            if grid_id is not None:
                obj = self.read_grid(grid_id)
                result['grid'] = obj.get('grid')
                result['keys'] = obj.get('keys') or []
                result['data'] = obj.get('data') or {}
            return result
        finally:
            con.close()

    def export(self, version, out_path, overwrite=False):
        """Write a version as a standalone standard MBTiles file."""
        db_path = self._version_db(version)
        if not os.path.isfile(db_path):
            raise ReleaseError('unknown version %s' % version)
        if os.path.exists(out_path) and not overwrite:
            raise ReleaseError('output already exists: %s' % out_path)
        directory = os.path.dirname(os.path.abspath(out_path))
        if not os.path.isdir(directory):
            os.makedirs(directory)
        tmp = '%s.tmp-%d' % (out_path, os.getpid())
        if os.path.exists(tmp):
            os.remove(tmp)
        source = _connect(db_path)
        target = sqlite3.connect(tmp)
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
        if os.path.exists(out_path):
            os.remove(out_path)
        os.replace(tmp, out_path)
        return self.audit(version)

    def audit(self, version=None):
        """Recompute a version's content and byte-savings audit.

        The result is derived from the exported standard view, not from
        cached numbers, so it can be used to cross-check a hand-off.
        """
        manifest = self.manifest()
        if version is None:
            version = manifest.get('latest')
        if not version or version not in manifest['versions']:
            raise ReleaseError('unknown version %r' % (version,))
        db_path = self._version_db(version)
        con = _connect(db_path)
        try:
            stats = self._stats(con)
            orphans = self._orphan_report(con)
            stored = dict(con.execute(
                'select metric, value from mbutil_audit').fetchall())
            metadata = dict(con.execute(
                'select name, value from metadata').fetchall())
            image_ids = [r[0] for r in con.execute(
                'select tile_id from images')]
            grid_ids = [r[0] for r in con.execute(
                'select grid_id from grid_utfgrid')]
        finally:
            con.close()

        hash_errors = []
        for tile_id in image_ids:
            try:
                if _md5(self.read_image(tile_id)) != tile_id:
                    hash_errors.append(tile_id)
            except ReleaseError:
                hash_errors.append(tile_id)
        from mbutil.util import content_grid_id
        for grid_id in grid_ids:
            try:
                obj = self.read_grid(grid_id)
                expected = content_grid_id(
                    obj['grid'], obj.get('keys'), obj.get('data'))
                if expected != grid_id:
                    hash_errors.append(grid_id)
            except ReleaseError:
                hash_errors.append(grid_id)

        metric_keys = [k for k in stats
                       if k not in ('map_rows', 'tile_refs')]
        stored_mismatch = {
            key: {'audited': stats[key], 'recorded': stored.get(key)}
            for key in metric_keys
            if stored.get(key) != stats[key]
        }
        metadata_mismatch = {}
        for key in metric_keys:
            meta_key = 'mbutil:' + key
            if meta_key in metadata and metadata[meta_key] != str(stats[key]):
                metadata_mismatch[meta_key] = {
                    'audited': stats[key], 'recorded': metadata[meta_key]}

        return {
            'version': version,
            'stats': stats,
            'orphans': orphans,
            'hash_errors': hash_errors,
            'stored_mismatch': stored_mismatch,
            'metadata_mismatch': metadata_mismatch,
            'consistent': (
                not any(orphans.values()) and
                not hash_errors and
                not stored_mismatch and
                not metadata_mismatch),
        }

    def verify(self, version=None):
        report = self.audit(version)
        report['ok'] = report['consistent']
        return report

    def status(self):
        manifest = self.manifest()
        return {
            'root': self.root,
            'latest': manifest.get('latest'),
            'versions': [
                {
                    'version': name,
                    'parent': info.get('parent'),
                    'orders': info.get('orders') or [],
                    'stats': info.get('stats') or {},
                }
                for name, info in manifest['versions'].items()
            ],
            'staging': list(manifest.get('staging', {}).values()),
            'store_audit': manifest.get('store_audit') or {},
        }

    def changes(self, version=None):
        manifest = self.manifest()
        if version is None:
            version = manifest.get('latest')
        info = manifest['versions'].get(version)
        if info is None:
            raise ReleaseError('unknown version %r' % (version,))
        return info.get('changes') or []


def _fingerprint_value(value):
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {'bytes': _md5(_as_bytes(value))}
    if isinstance(value, dict):
        return {str(k): _fingerprint_value(v) for k, v in sorted(value.items())}
    if isinstance(value, (list, tuple)):
        return [_fingerprint_value(v) for v in value]
    return value


def _edits_fingerprint(edits):
    if not isinstance(edits, list):
        return None
    try:
        canonical = _canonical_json(_fingerprint_value(edits))
    except Exception:
        return None
    return _md5(canonical.encode('utf-8'))


def _edit_coord(edit, field=None):
    if field is not None:
        value = edit.get(field)
        if value is None:
            raise ReleaseError('edit is missing %r' % field)
        if isinstance(value, dict):
            value = (value.get('z'), value.get('x'), value.get('y'))
        if len(value) != 3:
            raise ReleaseError('%s must be [z, x, y]' % field)
        return tuple(int(part) for part in value)
    if 'coord' in edit:
        value = edit['coord']
        if isinstance(value, dict):
            value = (value.get('z'), value.get('x'), value.get('y'))
        if len(value) != 3:
            raise ReleaseError('coord must be [z, x, y]')
        return tuple(int(part) for part in value)
    if 'z' in edit:
        return (int(edit['z']), int(edit.get('x')), int(edit.get('y')))
    raise ReleaseError('edit is missing z/x/y coordinates')


# ---------------------------------------------------------------------------
# Convenience module-level API
# ---------------------------------------------------------------------------

def init_release(root, source, version='v1', metadata=None, force=False):
    return ReleaseStore(root).init_from_mbtiles(
        source, version=version, metadata=metadata, force=force)


def stage_correction(root, order, edits, note=None):
    return ReleaseStore(root).stage_correction(order, edits, note=note)


def publish(root, version=None, orders=None):
    return ReleaseStore(root).publish(version=version, orders=orders)


def export_version(root, version, out_path, overwrite=False):
    return ReleaseStore(root).export(version, out_path,
                                     overwrite=overwrite)


def resolve_tile(root, version, z, x, y):
    return ReleaseStore(root).resolve(version, z, x, y)


def audit_release(root, version=None):
    return ReleaseStore(root).audit(version)


def verify_release(root, version=None):
    return ReleaseStore(root).verify(version)


def release_status(root):
    return ReleaseStore(root).status()
