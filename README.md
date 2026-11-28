# MBUtil

MBUtil is a utility for importing and exporting the [MBTiles](http://mbtiles.org/) format,
typically created with [Mapbox](http://mapbox.com/) [TileMill](http://mapbox.com/tilemill/).

Before exporting tiles to disk, see if there's a [Mapbox Hosting plan](http://mapbox.com/plans/)
or an open source [MBTiles server implementation](https://github.com/mapbox/mbtiles-spec/wiki/Implementations)
that works for you - tiles on disk are notoriously difficult to manage.

[![Build Status](https://secure.travis-ci.org/mapbox/mbutil.png)](http://travis-ci.org/mapbox/mbutil)

**Note well**: this project is no longer actively developed. Issues and pull requests will be attended to when possible, but delays should be expected.

## Installation

Git checkout (requires git)

    git clone https://github.com/mapbox/mbutil.git
    cd mbutil
    # get usage
    ./mb-util -h

Then to install the mb-util command globally:

    sudo python setup.py install
    # then you can run:
    mb-util

Python installation (requires easy_install)

    easy_install mbutil
    mb-util -h

## Usage

    $ mb-util -h
    Usage: mb-util [options] input output

    Examples:

        Export an mbtiles file to a directory of files:
        $ mb-util world.mbtiles tiles # tiles must not already exist

        Import a directory of tiles into an mbtiles file:
        $ mb-util tiles world.mbtiles # mbtiles file must not already exist

    Options:
      -h, --help            Show this help message and exit
      --scheme=SCHEME       Tiling scheme of the tiles. Default is "xyz" (z/x/y),
                            other options are "tms" which is also z/x/y
                            but uses a flipped y coordinate, and "wms" which replicates
                            the MapServer WMS TileCache directory structure "z/000/000/x/000/000/y.png"''',
                            and "zyx" which is the format vips dzsave --layout google uses.
      --image_format=FORMAT
                            The format of the image tiles, either png, jpg, webp or pbf
      --grid_callback=CALLBACK
                            Option to control JSONP callback for UTFGrid tiles. If
                            grids are not used as JSONP, you can
                            remove callbacks specifying --grid_callback=""
      --do_compression      Do mbtiles compression
      --silent              Dictate whether the operations should run silently


    Export an `mbtiles` file to files on the filesystem:

        mb-util World_Light.mbtiles adirectory


    Import a directory into a `mbtiles` file

        mb-util directory World_Light.mbtiles

## Requirements

* Python `>= 2.6`

## Metadata

MBUtil imports and exports metadata as JSON, in the root of the tile directory, as a file named `metadata.json`.

```javascript
{
    "name": "World Light",
    "description": "A Test Metadata",
    "version": "3"
}
```

## Recovering an interrupted compression

Compression copies each source tile into a content-addressed `map`/`images`
pair. It walks rows by rowid keyset order, so deletion-created rowid holes do
not truncate the archive, and it commits its cursor with every chunk. If a run
stops after writing only one of the two tables, re-run it with `--resume`:

    $ mb-util compress world.mbtiles --resume --chunk 256

`--resume` continues after the last committed row, repairs any map/image
mismatch, and refuses to finalize while any source tile is missing from `map`.
A completed run reports `tiles_scanned`, `unique_images` and `reused_images`.

## Versioned release workflow

`mb-util release` turns an archived tile library into immutable, audit-able
versions. The store is a directory containing `versions/<name>/tiles.mbtiles`,
content-addressed `objects/`, `staging/` and a `manifest.json`.

    $ mb-util release init archive.mbtiles store
    $ mb-util release status store

Each published version is a normal MBTiles file (standard `tiles`, `grids` and
`grid_data` views). Use it from any standard reader:

    $ sqlite3 store/versions/v1/tiles.mbtiles "select * from tiles;"

### Staging a correction

Corrections are staged against a work-order id and become visible only when
published. `image` and `grid` are separate namespaces: an image is addressed
by its bytes, a UTFGrid by its own grid/keys/data payload. Sharing a coordinate
never makes a tile and a grid share an id.

    $ mb-util release stage store --order WO-17 --edit '[
        {"op": "put", "z": 3, "x": 1, "y": 5,
         "image": "corrected.png",
         "grid": {"grid": [[" "]], "keys": ["1"],
                  "data": {"1": {"ISO_A2": "DE"}}}}
      ]'

An edit may omit `image` or `grid` to keep the current object, or pass `null`
to clear it. To move a page's content from one coordinate to another:

    $ mb-util release stage store --order WO-18 --edit '[
        {"op": "move", "from": [3, 1, 5], "to": [3, 9, 9]}
      ]'

A move leaves the old coordinate absent in the new version, while the old
version still resolves it to the image and grid it published with.

### Publishing a boundary

    $ mb-util release publish store --version v2
    $ mb-util release publish store --version v3 --order WO-17

`--order` (comma separated) sets the exact set of corrections that make up the
release; any other staged orders stay pending. Without it, every staged order
is published. Publishing is atomic and idempotent; re-publishing an existing
version never rewrites an earlier one.

### Exporting and auditing

    $ mb-util release export store v2 out-v2.mbtiles
    $ mb-util release audit store v2
    $ mb-util release verify store v2     # exits non-zero when inconsistent
    $ mb-util release resolve store --version v1 --z 3 --x 1 --y 5

`export` writes a standalone standard MBTiles file. `audit` recomputes image
and grid byte savings from the stored objects, checks every object hash, and
reports orphan or missing `map`, `images` and grid rows. The same numbers are
stored in the exported `metadata` (as `mbutil:*` keys) and in `mbutil_audit`,
so a hand-off can be cross-checked without this program.

## Testing

This project uses [nosetests](http://readthedocs.org/docs/nose/en/latest/) for testing. Install nosetests:

    pip install nose
or

    easy_install nose
    
Then run:

    nosetests

The versioning workflow tests use only the standard library and also run
directly:

    python -m unittest test.test_release

## See Also

* [node-mbtiles provides mbpipe](https://github.com/mapbox/node-mbtiles/wiki/Post-processing-MBTiles-with-MBPipe), a useful utility.
* [mbliberator](https://github.com/calvinmetcalf/mbliberator) a similar program but in node.

## License

BSD - see LICENSE.md

## Authors

- Tom MacWright (tmcw)
- Dane Springmeyer (springmeyer)
- Mathieu Leplatre (leplatrem)
