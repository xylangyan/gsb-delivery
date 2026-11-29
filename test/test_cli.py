import json
import os.path

from click.testing import CliRunner
import pytest

import geobuf
from geobuf.scripts.cli import cli


@pytest.fixture
def props_json():
    return open(
        os.path.join(os.path.dirname(__file__), "fixtures/props.json")).read()


def test_cli_version():
    runner = CliRunner()
    result = runner.invoke(cli, ['--version'])
    assert result.output.strip() == geobuf.__version__


def test_cli_encode_err():
    runner = CliRunner()
    result = runner.invoke(cli, ['encode'], "0")
    assert result.exit_code == 1


def test_cli_decode_err():
    runner = CliRunner()
    result = runner.invoke(cli, ['decode'], "0")
    assert result.exit_code == 1


def test_cli_roundtrip(props_json):
    """ tests the roundtrip of encoding and decoding geobuf using the cli, essentially:
        $ geobuf encode < props.json | geobuf decode
    """
    runner = CliRunner()
    result = runner.invoke(cli, ['encode'], input=props_json)
    assert result.exit_code == 0
    pbf = result.stdout_bytes
    result = runner.invoke(cli, ['decode'], input=pbf)
    assert result.exit_code == 0
    assert "@context" in result.output
    assert result.output.count("Feature") == 6


EXACT_X = "92.233720368547758095"
EXACT_SCENE = """{
 "type": "FeatureCollection",
 "features": [
  {"type": "Feature", "id": 7,
   "geometry": {"type": "LineString",
    "coordinates": [[90, 0],
                    [92.233720368547758075, 1],
                    [92.2337203685477580850000000000000000001, 2],
                    [%(x)s, 3]]},
   "properties": {"kind": "track", "count": 4}},
  {"type": "Feature", "id": "plot-1",
   "geometry": {"type": "Polygon", "coordinates": [
     [[90, 10], [93, 10], [93, 14], [%(x)s, 14], [90, 14], [90, 10]],
     [[91, 11], [%(x)s, 11], [%(x)s, 13], [91, 13], [91, 11]]]},
   "properties": {"kind": "plot"}}
 ]
}""" % {"x": EXACT_X}


def test_cli_exact_roundtrip():
    runner = CliRunner()
    encoded = runner.invoke(cli, ['encode', '--precision', '17', '--exact'],
                            input=EXACT_SCENE)
    assert encoded.exit_code == 0

    decoded = runner.invoke(cli, ['decode', '--exact'], input=encoded.stdout_bytes)
    assert decoded.exit_code == 0
    assert '"id": 7' in decoded.output
    assert '"id": "plot-1"' in decoded.output
    assert '"kind": "track"' in decoded.output
    assert '"count": 4' in decoded.output

    data = json.loads(decoded.output)
    track = data['features'][0]['geometry']['coordinates']
    assert [p[0] for p in track] == [
        90, 92.23372036854775808, 92.23372036854775809, 92.23372036854775810]
    assert [p[1] for p in track] == [0, 1, 2, 3]

    outer, inner = data['features'][1]['geometry']['coordinates']
    assert outer == [[90, 10], [93, 10], [93, 14],
                     [92.23372036854775810, 14], [90, 14], [90, 10]]
    assert inner == [[91, 11], [92.23372036854775810, 11],
                     [92.23372036854775810, 13], [91, 13], [91, 11]]


def test_cli_exact_output_keeps_grid_digits():
    runner = CliRunner()
    encoded = runner.invoke(cli, ['encode', '--precision', '17', '-e'], input=EXACT_SCENE)
    assert encoded.exit_code == 0
    decoded = runner.invoke(cli, ['decode', '-e'], input=encoded.stdout_bytes)
    assert decoded.exit_code == 0
    assert '92.23372036854775810' in decoded.output
    assert '92.2337203685477581,' not in decoded.output

    # Re-encoding the decoded GeoJSON at the same precision is stable.
    reencoded = runner.invoke(cli, ['encode', '--precision', '17', '-e'],
                              input=decoded.output)
    assert reencoded.exit_code == 0
    assert reencoded.stdout_bytes == encoded.stdout_bytes


def test_cli_exact_rejects_point_outside_grid():
    scene = EXACT_SCENE.replace(
        '"properties": {"kind": "plot"}}',
        '"properties": {"kind": "plot"}},\n'
        '  {"type": "Feature", "id": "lone",\n'
        '   "geometry": {"type": "Point",\n'
        '    "coordinates": [92.2337203685477580850000000000000000001, 5]},\n'
        '   "properties": {"kind": "point"}}')
    runner = CliRunner()
    result = runner.invoke(cli, ['encode', '--precision', '17', '--exact'],
                           input=scene)
    assert result.exit_code == 1
    assert result.stdout_bytes == b''
    assert 'feature 2, Point, position 0, x axis' in result.stderr


def test_cli_exact_rejects_wire_delta():
    scene = {
        'type': 'FeatureCollection',
        'features': [{
            'type': 'Feature',
            'id': 'jumpy',
            'geometry': {
                'type': 'LineString',
                'coordinates': [[-90, 0], [90, 1], [90, 2]],
            },
            'properties': {'kind': 'track'},
        }],
    }
    runner = CliRunner()
    result = runner.invoke(cli, ['encode', '--precision', '17', '--exact'],
                           input=json.dumps(scene))
    assert result.exit_code == 1
    assert result.stdout_bytes == b''
    assert 'feature 0, LineString, position 1, x axis' in result.stderr
