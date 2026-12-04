"""Tests for composite WMS tile audit and real GetFeatureInfo resolution.

A local in-process double stands in for the WMS server: OWSLib WMS clients
are built from embedded GetCapabilities documents and ``openURL`` is patched
to answer GetMap with a PNG body and GetFeatureInfo with an echo of the query
string. The tests therefore audit the exact wire parameters (X/Y versus I/J
and EPSG:4326 axis ordering) without any network access.
"""

import json
from unittest import mock
from urllib.parse import parse_qs

import pytest

from owslib.wms import WebMapService
from owslib.map import wms111, wms130
from owslib.map.audit import (
    AuditError,
    CompositeMapAudit,
    CropStep,
    DisplayedTile,
    ImageTransform,
    MaskStep,
    PixelBox,
    RotateStep,
    ScaleStep,
    SourceWms,
    TranslateStep,
)

STUB_URL = 'http://audit-stub.example/wms'

# A minimal 1x1 transparent PNG, enough for the ordinary GetMap call path.
PNG_BYTES = bytes.fromhex(
    '89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4'
    '890000000d49444154789c6360000002000100ffff03000006000557bfab4400'
    '00000049454e44ae426082'
)

CAPABILITIES_111 = """<?xml version="1.0" encoding="UTF-8"?>
<WMT_MS_Capabilities version="1.1.1" updateSequence="0">
  <Service>
    <Name>OGC:WMS</Name>
    <Title>Composite audit stub</Title>
  </Service>
  <Capability>
    <Request>
      <GetCapabilities>
        <Format>application/vnd.ogc.wms_xml</Format>
        <DCPType><HTTP><Get>
          <OnlineResource xmlns:xlink="http://www.w3.org/1999/xlink"
            xlink:href="BASE"/>
        </Get></HTTP></DCPType>
      </GetCapabilities>
      <GetMap>
        <Format>image/png</Format>
        <DCPType><HTTP><Get>
          <OnlineResource xmlns:xlink="http://www.w3.org/1999/xlink"
            xlink:href="BASE"/>
        </Get></HTTP></DCPType>
      </GetMap>
      <GetFeatureInfo>
        <Format>application/json</Format>
        <DCPType><HTTP><Get>
          <OnlineResource xmlns:xlink="http://www.w3.org/1999/xlink"
            xlink:href="BASE"/>
        </Get></HTTP></DCPType>
      </GetFeatureInfo>
    </Request>
    <Exception><Format>application/vnd.ogc.se_xml</Format></Exception>
    <Layer>
      <Title>root</Title>
      <SRS>EPSG:4326</SRS>
      <LatLonBoundingBox minx="-180" miny="-90" maxx="180" maxy="90"/>
      <Layer queryable="1">
        <Name>layer-a</Name>
        <Title>Tile A</Title>
        <SRS>EPSG:4326</SRS>
        <LatLonBoundingBox minx="-10" miny="40" maxx="10" maxy="50"/>
      </Layer>
      <Layer queryable="1">
        <Name>layer-b</Name>
        <Title>Tile B</Title>
        <SRS>EPSG:4326</SRS>
        <LatLonBoundingBox minx="0" miny="0" maxx="4" maxy="4"/>
      </Layer>
    </Layer>
  </Capability>
</WMT_MS_Capabilities>
""".replace('BASE', STUB_URL)

CAPABILITIES_130 = """<?xml version="1.0" encoding="UTF-8"?>
<WMS_Capabilities version="1.3.0"
  xmlns="http://www.opengis.net/wms"
  xmlns:xlink="http://www.w3.org/1999/xlink">
  <Service>
    <Name>WMS</Name>
    <Title>Composite audit stub</Title>
  </Service>
  <Capability>
    <Request>
      <GetCapabilities>
        <Format>text/xml</Format>
        <DCPType><HTTP><Get><OnlineResource xlink:type="simple" xlink:href="BASE"/></Get></HTTP></DCPType>
      </GetCapabilities>
      <GetMap>
        <Format>image/png</Format>
        <DCPType><HTTP><Get><OnlineResource xlink:type="simple" xlink:href="BASE"/></Get></HTTP></DCPType>
      </GetMap>
      <GetFeatureInfo>
        <Format>application/json</Format>
        <DCPType><HTTP><Get><OnlineResource xlink:type="simple" xlink:href="BASE"/></Get></HTTP></DCPType>
      </GetFeatureInfo>
    </Request>
    <Exception><Format>XML</Format></Exception>
    <Layer>
      <Title>root</Title>
      <CRS>EPSG:4326</CRS>
      <EX_GeographicBoundingBox>
        <westBoundLongitude>-180</westBoundLongitude>
        <southBoundLatitude>-90</southBoundLatitude>
        <eastBoundLongitude>180</eastBoundLongitude>
        <northBoundLatitude>90</northBoundLatitude>
      </EX_GeographicBoundingBox>
      <BoundingBox CRS="EPSG:4326" minx="-90" miny="-180" maxx="90" maxy="180"/>
      <Layer queryable="1">
        <Name>layer-a</Name>
        <Title>Tile A</Title>
        <CRS>EPSG:4326</CRS>
        <EX_GeographicBoundingBox>
          <westBoundLongitude>-10</westBoundLongitude>
          <southBoundLatitude>40</southBoundLatitude>
          <eastBoundLongitude>10</eastBoundLongitude>
          <northBoundLatitude>50</northBoundLatitude>
        </EX_GeographicBoundingBox>
        <BoundingBox CRS="EPSG:4326" minx="40" miny="-10" maxx="50" maxy="10"/>
      </Layer>
      <Layer queryable="1">
        <Name>layer-b</Name>
        <Title>Tile B</Title>
        <CRS>EPSG:4326</CRS>
        <EX_GeographicBoundingBox>
          <westBoundLongitude>0</westBoundLongitude>
          <southBoundLatitude>0</southBoundLatitude>
          <eastBoundLongitude>4</eastBoundLongitude>
          <northBoundLatitude>4</northBoundLatitude>
        </EX_GeographicBoundingBox>
        <BoundingBox CRS="EPSG:4326" minx="0" miny="0" maxx="4" maxy="4"/>
      </Layer>
    </Layer>
  </Capability>
</WMS_Capabilities>
""".replace('BASE', STUB_URL)


class _FakeResponse(object):
    def __init__(self, body, content_type):
        self._body = body
        self._headers = {'Content-Type': content_type}

    def info(self):
        return self._headers

    def read(self):
        return self._body


def _stub_open_url(url_base, data=None, method='Get', **kwargs):
    query = {key: values[-1] for key, values in parse_qs(data).items()}
    request_name = query.get('request')
    if request_name == 'GetMap':
        return _FakeResponse(PNG_BYTES, 'image/png')
    if request_name == 'GetFeatureInfo':
        return _FakeResponse(json.dumps({'echo': query}).encode('utf-8'),
                             'application/json')
    return _FakeResponse(b'', 'application/xml')


@pytest.fixture
def wms_clients():
    with mock.patch.object(wms111, 'openURL', side_effect=_stub_open_url), \
            mock.patch.object(wms130, 'openURL', side_effect=_stub_open_url):
        yield {
            '1.1.1': WebMapService(STUB_URL, version='1.1.1',
                                   xml=CAPABILITIES_111.encode('utf-8')),
            '1.3.0': WebMapService(STUB_URL, version='1.3.0',
                                   xml=CAPABILITIES_130.encode('utf-8')),
        }


class _GeometryOnlyWms(object):
    # Geometry-only tests never issue HTTP requests; a stand-in with the
    # expected version attribute keeps SourceWms construction honest.
    version = '1.1.1'


def make_source(wms=None, layer='layer-a', bbox=(-10, 40, 10, 50)):
    return SourceWms(
        wms=wms or _GeometryOnlyWms(),
        layers=[layer],
        bbox=bbox,
        srs='EPSG:4326',
        image_format='image/png',
        info_format='application/json',
    )


def test_pixel_box_half_open_intersection():
    box = PixelBox(0, 0, 4, 4)
    assert box.clipped_to(PixelBox(4, 0, 8, 4)) is None
    assert box.clipped_to(PixelBox(2, 2, 6, 6)) == PixelBox(2, 2, 4, 4)
    with pytest.raises(AuditError):
        PixelBox(0, 0, 0, 4)


def test_crop_scale_example_points_back_to_source():
    # Source A is 8x6; crop four columns from x=2 and three rows from y=1,
    # then zoom each axis by two.
    transform = ImageTransform('A', 8, 6, [
        CropStep(x=2, y=1, width=4, height=3),
        ScaleStep(factor_x=2, factor_y=2),
    ])
    audit = CompositeMapAudit([
        DisplayedTile('A', make_source(), transform),
    ])

    first = audit.resolve(3, 2)
    assert first.resolution == 'resolved'
    assert first.selected.source_pixel == (3, 2)

    second = audit.resolve(7, 5)
    assert second.selected.source_pixel == (5, 3)

    chain = second.selected.as_dict()['chain']
    stages = [frame['stage'] for frame in chain]
    assert stages[0] == 'display'
    assert stages[-1] == 'source'
    assert any(frame.get('op') == 'crop' for frame in chain)
    assert any(frame.get('op') == 'scale' for frame in chain)


def test_crop_right_edge_is_excluded_even_if_canvas_holds_point():
    # A translate widens the display footprint, but display x=9 inverts to
    # crop-local x=4, which is the excluded right edge of the [0, 4) window.
    transform = ImageTransform('A', 8, 6, [
        CropStep(x=2, y=1, width=4, height=3),
        ScaleStep(2, 2),
        TranslateStep(delta_x=1, delta_y=0),
    ])
    audit = CompositeMapAudit([
        DisplayedTile('A', make_source(), transform),
    ])
    result = audit.resolve(9, 3)
    assert result.resolution == 'empty'
    trace = result.trace_for('A')
    assert not trace.valid
    assert trace.reason == 'excluded_by_crop'

    bottom_edge = audit.resolve(4, 7)
    assert not bottom_edge.trace_for('A').valid
    assert bottom_edge.trace_for('A').reason == 'excluded_by_crop'


def test_quarter_turn_inverse_mapping():
    # Source 4x3 rotated 90 degrees clockwise becomes 3x4 on display.
    transform = ImageTransform('R', 4, 3, [
        RotateStep(quarter_turns=1, input_width=4, input_height=3),
    ])
    audit = CompositeMapAudit([
        DisplayedTile('R', make_source(), transform),
    ])
    # forward mapping: (x, y) -> (h - 1 - y, x)
    assert audit.resolve(2, 0).selected.source_pixel == (0, 0)
    assert audit.resolve(0, 3).selected.source_pixel == (3, 2)
    assert audit.resolve(3, 0).resolution == 'empty'


def test_full_chain_crop_scale_rotate_translate():
    transform = ImageTransform('A', 8, 6, [
        CropStep(x=2, y=1, width=4, height=3),
        ScaleStep(2, 2),
        RotateStep(quarter_turns=1, input_width=8, input_height=6),
        TranslateStep(delta_x=10, delta_y=0),
    ])
    audit = CompositeMapAudit([
        DisplayedTile('A', make_source(), transform),
    ])
    # source (3, 2) -> scaled (2, 2) -> rotated (3, 2) -> display (13, 2)
    assert audit.resolve(13, 2).selected.source_pixel == (3, 2)


def test_transparency_mask_blocks_request():
    transform = ImageTransform('M', 4, 4, [
        TranslateStep(delta_x=1, delta_y=1),
        MaskStep(x0=1, y0=1, x1=3, y1=3),
    ])
    audit = CompositeMapAudit([
        DisplayedTile('M', make_source(), transform),
    ])
    result = audit.resolve(2, 2)
    assert result.resolution == 'empty'
    trace = result.trace_for('M')
    assert not trace.valid
    assert trace.reason == 'excluded_by_mask'
    with pytest.raises(AuditError):
        audit.request_feature_info(trace)


def test_overlap_uses_displayed_pixel_source_and_falls_through_mask():
    # Tile A covers display [0, 8) x [0, 6); tile B sits on top covering
    # [2, 6) x [2, 6). Point (2, 2) is exactly on B's included top-left.
    transform_a = ImageTransform('A', 8, 6, [TranslateStep(0, 0)])
    transform_b = ImageTransform('B', 4, 4, [TranslateStep(2, 2)])
    audit = CompositeMapAudit([
        DisplayedTile('A', make_source(), transform_a, z_index=1),
        DisplayedTile('B', make_source(), transform_b, z_index=2),
    ])

    covered = audit.resolve(2, 2)
    assert covered.selected.tile_name == 'B'
    assert covered.selected.source_pixel == (0, 0)

    # Point (6, 2) sits on B's excluded right edge: B's spatial bbox must not
    # be treated as coverage, so A owns the point.
    edge = audit.resolve(6, 2)
    assert edge.selected.tile_name == 'A'
    assert not edge.trace_for('B').valid

    # Once B's real source pixel is confirmed transparent, the same point
    # falls through to A's own legitimate cell.
    fallthrough = audit.resolve(2, 2, exclude=['B'])
    assert fallthrough.resolution == 'resolved'
    assert fallthrough.selected.tile_name == 'A'
    assert fallthrough.selected.source_pixel == (2, 2)
    assert fallthrough.trace_for('B').reason == 'excluded_transparent_source'


def test_overlap_without_explicit_priority_is_pending():
    transform_a = ImageTransform('A', 8, 6, [TranslateStep(0, 0)])
    transform_b = ImageTransform('B', 4, 4, [TranslateStep(2, 2)])
    audit = CompositeMapAudit([
        DisplayedTile('A', make_source(), transform_a, z_index=5),
        DisplayedTile('B', make_source(), transform_b, z_index=5),
    ])
    result = audit.resolve(3, 3)
    assert result.resolution == 'ambiguous'
    assert result.is_pending
    assert result.selected is None
    assert sorted(trace.tile_name for trace in result.pending) == ['A', 'B']


def test_getfeatureinfo_wms_111_wire_parameters(wms_clients):
    wms = wms_clients['1.1.1']
    source = make_source(wms)
    transform = ImageTransform('A', 8, 6, [
        CropStep(x=2, y=1, width=4, height=3),
        ScaleStep(2, 2),
    ])
    audit = CompositeMapAudit([DisplayedTile('A', source, transform)])
    result = audit.resolve(3, 2)
    receipt = audit.request_feature_info(result.selected)

    assert receipt.version == '1.1.1'
    assert receipt.source_pixel == (3, 2)
    params = receipt.params
    assert params['request'] == 'GetFeatureInfo'
    assert params['version'] == '1.1.1'
    assert params['x'] == '3'
    assert params['y'] == '2'
    assert 'i' not in params and 'j' not in params
    assert params['width'] == '8'
    assert params['height'] == '6'
    assert params['srs'] == 'EPSG:4326'
    # 1.1.1 keeps the supplied longitude-latitude bbox order on the wire.
    assert params['bbox'] == '-10,40,10,50'
    assert params['query_layers'] == 'layer-a'
    assert params['info_format'] == 'application/json'
    assert receipt.pixel_parameter == ('x', 'y', 3, 2)

    echoed = json.loads(receipt.read().decode('utf-8'))
    assert echoed['echo']['x'] == '3'
    assert receipt.content_type == 'application/json'


def test_getfeatureinfo_wms_130_wire_parameters(wms_clients):
    wms = wms_clients['1.3.0']
    source = make_source(wms)
    transform = ImageTransform('A', 8, 6, [
        CropStep(x=2, y=1, width=4, height=3),
        ScaleStep(2, 2),
    ])
    audit = CompositeMapAudit([DisplayedTile('A', source, transform)])
    result = audit.resolve(7, 5)
    receipt = audit.request_feature_info(result.selected)

    assert receipt.version == '1.3.0'
    assert receipt.source_pixel == (5, 3)
    params = receipt.params
    assert params['i'] == '5'
    assert params['j'] == '3'
    assert 'x' not in params and 'y' not in params
    assert params['crs'] == 'EPSG:4326'
    # EPSG:4326 is latitude-longitude on the 1.3.0 wire: bbox is swapped.
    assert params['bbox'] == '40,-10,50,10'
    assert receipt.pixel_parameter == ('i', 'j', 5, 3)

    echoed = json.loads(receipt.read().decode('utf-8'))
    assert echoed['echo']['i'] == '5'
    assert echoed['echo']['j'] == '3'


def test_fallthrough_uses_a_own_bbox_not_b_footprint(wms_clients):
    wms = wms_clients['1.1.1']
    source_a = make_source(wms, layer='layer-a', bbox=(-10, 40, 10, 50))
    source_b = make_source(wms, layer='layer-b', bbox=(0, 0, 4, 4))
    audit = CompositeMapAudit([
        DisplayedTile('A', source_a,
                      ImageTransform('A', 8, 6, [TranslateStep(0, 0)]),
                      z_index=1),
        DisplayedTile('B', source_b,
                      ImageTransform('B', 4, 4, [TranslateStep(2, 2)]),
                      z_index=2),
    ])
    result = audit.resolve(2, 2, exclude=['B'])
    receipt = audit.request_feature_info(result.selected)
    assert receipt.tile_name == 'A'
    assert receipt.params['bbox'] == '-10,40,10,50'
    assert receipt.params['width'] == '8'
    assert receipt.params['height'] == '6'
    assert receipt.params['x'] == '2'
    assert receipt.params['y'] == '2'


def test_ordinary_wms_calls_remain_available(wms_clients):
    wms = wms_clients['1.1.1']
    image = wms.getmap(
        layers=['layer-a'], styles=[''], srs='EPSG:4326',
        bbox=(-10, 40, 10, 50), size=(8, 6), format='image/png',
        transparent=True)
    assert image.read() == PNG_BYTES

    info = wms.getfeatureinfo(
        layers=['layer-a'], styles=[''], srs='EPSG:4326',
        bbox=(-10, 40, 10, 50), format='image/png', size=(8, 6),
        query_layers=['layer-a'], xy=(1, 1), info_format='application/json')
    payload = json.loads(info.read().decode('utf-8'))
    assert payload['echo']['x'] == '1'
    assert payload['echo']['y'] == '1'
