"""Offline tests for reconciling WMS time dimensions across layers.

The fixtures model a map archive that must request a base map and a survey
layer at one shared day, using only values advertised in GetCapabilities.
"""

from datetime import datetime
from unittest import mock
from urllib.parse import parse_qs

import pytest

from tests.utils import resource_file

from owslib.map.timeutil import SharedTimeError, TimeDeclaration, get_shared_time
from owslib.wms import WebMapService


def _wms(version, resource):
    xml = open(resource_file(resource), 'rb').read()
    return WebMapService('url', version=version, xml=xml)


def _fake_image_response():
    response = mock.Mock()
    response.info.return_value = {'Content-Type': 'image/png'}
    return response


@pytest.fixture
def wms130():
    return _wms('1.3.0', 'wms_shared_time_130.xml')


@pytest.fixture
def wms130_interval():
    return _wms('1.3.0', 'wms_shared_time_interval_130.xml')


@pytest.fixture
def wms111():
    return _wms('1.1.1', 'wms_shared_time_111.xml')


def test_shared_day_is_explicitly_requested_for_both_layers(wms130):
    # A allows 1, 3, 5 (nearest value); B allows 2, 3, 4 (default 4).
    # Asking for day 4 must give both layers the common day 3, never A's
    # nearest day 5 nor B's default day 4.
    result = wms130.get_shared_time(['base_map', 'survey'], '2000-01-04')

    assert result.time_value == '2000-01-03'
    assert result.time == datetime(2000, 1, 3)
    assert set(result.declarations) == {'base_map', 'survey'}


def test_declarations_identify_which_layer_claims_each_value(wms130):
    result = wms130.get_shared_time(['base_map', 'survey'], '2000-01-04')

    base = result.declarations['base_map']
    survey = result.declarations['survey']
    assert base.values == ['2000-01-01', '2000-01-03', '2000-01-05']
    assert base.nearest_value is True
    assert base.layer_id == 'base_map'
    assert survey.values == ['2000-01-02', '2000-01-03', '2000-01-04']
    assert survey.default == '2000-01-04'
    assert survey.nearest_value is False
    assert survey.layer_id == 'survey'


def test_default_and_nearest_value_never_replace_the_shared_day(wms130):
    # The only common day of {1, 3, 5} and {2, 3, 4} is day 3.
    # Exact common day 3 and any later target all resolve to day 3:
    # B's default (4) and A's nearest day (5) never replace it.
    assert wms130.get_shared_time(
        ['base_map', 'survey'], '2000-01-03').time_value == '2000-01-03'
    assert wms130.get_shared_time(
        ['base_map', 'survey'], '2000-01-05').time_value == '2000-01-03'

    # A target before the first common day must not be approximated forward:
    # nearest-value matching never substitutes day 3 for a day-2 request.
    with pytest.raises(SharedTimeError):
        wms130.get_shared_time(['base_map', 'survey'], '2000-01-02')


def test_child_override_excluding_shared_day_is_evidence_of_no_match(wms130):
    # survey_child overrides its parent and drops day 3, leaving no common
    # day with base_map (1, 3, 5) on or before day 4.
    with pytest.raises(SharedTimeError) as excinfo:
        wms130.get_shared_time(['base_map', 'survey_child'], '2000-01-04')

    error = excinfo.value
    assert isinstance(error.declarations, dict)
    assert set(error.declarations) == {'base_map', 'survey_child'}
    child = error.declarations['survey_child']
    # The child's own declaration must be used, not the parent's.
    assert child.layer_id == 'survey_child'
    assert child.values == ['2000-01-02', '2000-01-04']
    assert '2000-01-03' not in child.values
    assert 'no common time value' in str(error)


def test_no_silent_split_requests_when_no_common_day(wms130):
    # get_shared_time only computes; it never issues GetMap requests. On
    # failure it raises instead of returning per-layer values, and the
    # error carries each layer's declaration as evidence.
    with pytest.raises(SharedTimeError) as excinfo:
        wms130.get_shared_time(['base_map', 'survey_child'], '2000-01-04')

    assert excinfo.value.target == '2000-01-04'
    for layer_id in ('base_map', 'survey_child'):
        assert layer_id in str(excinfo.value)


def test_inherited_dimension_is_traced_to_declaring_parent(wms130):
    # survey_inherit has no Dimension of its own; its parent survey does.
    result = wms130.get_shared_time(['base_map', 'survey_inherit'], '2000-01-04')

    assert result.time_value == '2000-01-03'
    inherited = result.declarations['survey_inherit']
    assert inherited.layer_id == 'survey'
    assert inherited.values == ['2000-01-02', '2000-01-03', '2000-01-04']
    assert wms130['survey_inherit'].time_declaration is None
    assert wms130['survey_inherit'].effective_time_declaration() is inherited


def test_interval_form_is_equivalent_to_explicit_value_list(wms130_interval):
    # A's "1, 3, 5" rewritten as 2000-01-01/2000-01-05/P2D must behave
    # exactly like the explicit list fixture.
    result = wms130_interval.get_shared_time(['base_map', 'survey'], '2000-01-04')
    assert result.time_value == '2000-01-03'

    base = result.declarations['base_map']
    moments = [moment for moment, _ in base.iter_datetimes()]
    assert moments == [datetime(2000, 1, 1), datetime(2000, 1, 3), datetime(2000, 1, 5)]


def test_single_layer_without_time_keeps_server_default_handling(wms130):
    # Single-layer callers that ignore time entirely keep the old behavior:
    # no time parameter is built and the server applies its own default.
    with mock.patch('owslib.map.wms130.openURL') as open_url:
        open_url.return_value = _fake_image_response()
        wms130.getmap(
            layers=['survey'], styles=['default'], srs='EPSG:4326',
            bbox=(-1, -1, 1, 1), format='image/png', size=(10, 10))

    request = open_url.call_args[0][1]
    assert 'time' not in request


def test_shared_time_feeds_identical_explicit_time_to_each_getmap(wms130):
    result = wms130.get_shared_time(['base_map', 'survey'], '2000-01-04')

    with mock.patch('owslib.map.wms130.openURL') as open_url:
        open_url.return_value = _fake_image_response()
        for layer_id in ('base_map', 'survey'):
            wms130.getmap(
                layers=[layer_id], styles=['default'], srs='EPSG:4326',
                bbox=(-1, -1, 1, 1), format='image/png', size=(10, 10),
                time=result.time_value)

    times = [parse_qs(call[0][1])['time'][0]
             for call in open_url.call_args_list]
    assert times == ['2000-01-03', '2000-01-03']


def test_layer_without_time_dimension_raises(wms130):
    # The named root layer organizes the tree but has no time dimension.
    with pytest.raises(SharedTimeError) as excinfo:
        wms130.get_shared_time(['base_map', 'archive_root'], '2000-01-04')
    assert 'declares no time dimension' in str(excinfo.value)


def test_target_before_any_common_day_raises(wms130):
    with pytest.raises(SharedTimeError) as excinfo:
        wms130.get_shared_time(['base_map', 'survey'], '1999-12-31')
    message = str(excinfo.value)
    assert 'after the target' in message
    assert '2000-01-03' in message


def test_datetime_target_is_accepted(wms130):
    result = wms130.get_shared_time(
        ['base_map', 'survey'], datetime(2000, 1, 4))
    assert result.time_value == '2000-01-03'


def test_layer_objects_accepted_in_addition_to_ids(wms130):
    result = wms130.get_shared_time(
        [wms130['base_map'], wms130['survey']], '2000-01-04')
    assert result.time_value == '2000-01-03'


def test_wms111_shared_day_and_override_evidence(wms111):
    result = wms111.get_shared_time(['base_map', 'survey'], '2000-01-04')
    assert result.time_value == '2000-01-03'
    assert result.declarations['base_map'].nearest_value is True

    with pytest.raises(SharedTimeError) as excinfo:
        wms111.get_shared_time(['base_map', 'survey_child'], '2000-01-04')
    child = excinfo.value.declarations['survey_child']
    assert child.layer_id == 'survey_child'
    assert child.values == ['2000-01-02', '2000-01-04']


def test_wms111_single_layer_default_unchanged(wms111):
    with mock.patch('owslib.map.wms111.openURL') as open_url:
        open_url.return_value = _fake_image_response()
        wms111.getmap(
            layers=['survey'], styles=['default'], srs='EPSG:4326',
            bbox=(-1, -1, 1, 1), format='image/png', size=(10, 10))

    assert 'time' not in open_url.call_args[0][1]


class _StubLayer:
    """Minimal layer metadata for timeutil-only unit tests."""

    def __init__(self, layer_id, declaration):
        self.id = layer_id
        self._declaration = declaration

    def effective_time_declaration(self):
        return self._declaration


def _contents(*layers):
    return {layer.id: layer for layer in layers}


def test_empty_layer_list_raises():
    with pytest.raises(ValueError):
        get_shared_time({}, [], '2000-01-04')


def test_time_declaration_repr_and_whitespace_handling():
    declaration = TimeDeclaration([' 2000-01-01 ', '', '2000-01-03'],
                                  nearest_value='1', layer_id='A',
                                  layer_index='1.1')
    assert declaration.values == ['2000-01-01', '2000-01-03']
    rendered = repr(declaration)
    assert 'layer=A' in rendered and 'index=1.1' in rendered


def test_r_repetition_and_bare_interval_tokens():
    repeated = TimeDeclaration(['R2/2000-01-01/2000-01-05/P2D'])
    assert [token for _, token in repeated.iter_datetimes()] == [
        '2000-01-01', '2000-01-03', '2000-01-05']

    bare_interval = TimeDeclaration(['2000-01-01/2000-01-05'])
    assert [token for _, token in bare_interval.iter_datetimes()] == [
        '2000-01-01', '2000-01-05']


def test_invalid_period_raises():
    with pytest.raises(ValueError):
        TimeDeclaration(['2000-01-01/2000-01-05/not-a-period']).iter_datetimes()


def test_non_iso_target_uses_lenient_parser():
    layer_a = _StubLayer('A', TimeDeclaration(['2000-01-03']))
    result = get_shared_time(_contents(layer_a), ['A'], '3 Jan 2000')
    assert result.time_value == '2000-01-03'


def test_time_value_fallback_when_all_declarations_are_intervals():
    layer_a = _StubLayer('A', TimeDeclaration(['2000-01-01/2000-01-05/P2D']))
    layer_b = _StubLayer('B', TimeDeclaration(['2000-01-03/2000-01-04/P1D']))
    result = get_shared_time(_contents(layer_a, layer_b),
                             ['A', 'B'], '2000-01-04')
    assert result.time_value == '2000-01-03'
    assert '2000-01-03' in repr(result)


def test_timezone_aware_values_normalize_to_naive_utc():
    layer_a = _StubLayer(
        'A', TimeDeclaration(['2000-01-03T12:00:00Z/2000-01-05T12:00:00Z/P2D']))
    layer_b = _StubLayer(
        'B', TimeDeclaration(['2000-01-03T12:00:00Z']))
    result = get_shared_time(_contents(layer_a, layer_b),
                             ['A', 'B'], datetime(2000, 1, 4))
    assert result.time_value == '2000-01-03T12:00:00+00:00'
    assert result.time.tzinfo is None


def test_time_value_keeps_declared_spelling_for_bare_intervals():
    # Bare start/end intervals expose their endpoints as request tokens,
    # so the shared endpoint is returned in its declared spelling.
    layer_a = _StubLayer('A', TimeDeclaration(['2000-01-01/2000-01-05']))
    layer_b = _StubLayer('B', TimeDeclaration(['2000-01-03/2000-01-05']))
    result = get_shared_time(_contents(layer_a, layer_b),
                             ['A', 'B'], '2000-01-05')
    assert result.time_value == '2000-01-05'

    layer_c = _StubLayer(
        'C', TimeDeclaration(['2000-01-03T12:00:00Z/2000-01-05T12:00:00Z']))
    result = get_shared_time(_contents(layer_c, layer_c),
                             ['C', 'C'], '2000-01-04')
    assert result.time_value == '2000-01-03T12:00:00Z'
