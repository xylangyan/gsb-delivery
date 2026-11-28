"""Offline regression for the supplier measurement-point handover chain.

The chain under test:

1. The supplier self-checks each measurement-point document against the published
   input JSON schema (taken from ``SupplierPoint`` which uses ``Coordinate``).
2. On import, each document is validated with pydantic; out-of-range documents
   must be rejected and must not produce a handover entry.
3. Accepted points are written to a handover file.
4. The receiving process only sees the handover file: it checks it against the
   published output JSON schema (taken from ``HandoverFile``) and reads it back in.

Every order is tracked by order number across the same batch: original message,
inbound result, the JSON actually written, and the values read back. Values are
always compared against the decimal values in the original message, never against
success counts or mere schema compliance of the final file.
"""

import json
import re
from dataclasses import dataclass
from decimal import Decimal

import pytest
from pydantic import BaseModel, ValidationError

from pydantic_extra_types.coordinate import Coordinate


class SupplierPoint(BaseModel):
    """One measurement-point document as sent by the supplier."""

    order: str
    coordinate: Coordinate


class HandoverEntry(BaseModel):
    """One qualified measurement point as written to the handover file."""

    order: str
    coordinate: Coordinate


class HandoverFile(BaseModel):
    """The handover file consumed by the receiving process."""

    batch: str
    entries: list[HandoverEntry]


INPUT_SCHEMA = SupplierPoint.model_json_schema()
OUTPUT_SCHEMA = HandoverFile.model_json_schema()

EDGE_LONGITUDE = '179.999999999999999999'
OVER_LONGITUDE = '180.000000000000000001'


def build_message(form: str, order: str, latitude_text: str, longitude_text: str) -> str:
    """Build a raw supplier message keeping the exact decimal text in every supported form."""
    if form == 'array_number':
        coordinate = f'[{latitude_text}, {longitude_text}]'
    elif form == 'array_string':
        coordinate = f'["{latitude_text}", "{longitude_text}"]'
    elif form == 'named_number':
        coordinate = f'{{"latitude": {latitude_text}, "longitude": {longitude_text}}}'
    elif form == 'named_string':
        coordinate = f'{{"latitude": "{latitude_text}", "longitude": "{longitude_text}"}}'
    else:
        raise ValueError(f'unknown message form {form!r}')
    return f'{{"order": "{order}", "coordinate": {coordinate}}}'


def as_decimal(value: object) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


def is_json_number(instance: object) -> bool:
    return isinstance(instance, (int, float, Decimal)) and not isinstance(instance, bool)


def type_matches(instance: object, expected: str) -> bool:
    if expected == 'object':
        return isinstance(instance, dict)
    if expected == 'array':
        return isinstance(instance, list)
    if expected == 'string':
        return isinstance(instance, str)
    if expected == 'number':
        return is_json_number(instance)
    if expected == 'integer':
        return isinstance(instance, int) and not isinstance(instance, bool)
    if expected == 'boolean':
        return isinstance(instance, bool)
    if expected == 'null':
        return instance is None
    raise AssertionError(f'unsupported schema type {expected!r}')


def object_errors(instance: dict, schema: dict, root: dict, path: str) -> list[str]:
    errors: list[str] = []
    for key in schema.get('required', []):
        if key not in instance:
            errors.append(f'{path}: missing required property {key!r}')
    for key, subschema in schema.get('properties', {}).items():
        if key in instance:
            errors.extend(schema_errors(instance[key], subschema, root, f'{path}.{key}'))
    return errors


def array_errors(instance: list, schema: dict, root: dict, path: str) -> list[str]:
    errors: list[str] = []
    prefix = schema.get('prefixItems', [])
    for index, subschema in enumerate(prefix):
        if index < len(instance):
            errors.extend(schema_errors(instance[index], subschema, root, f'{path}[{index}]'))
    items = schema.get('items')
    if isinstance(items, dict):
        for index in range(len(prefix), len(instance)):
            errors.extend(schema_errors(instance[index], items, root, f'{path}[{index}]'))
    if len(instance) < schema.get('minItems', 0):
        errors.append(f'{path}: has fewer than {schema["minItems"]} items')
    if 'maxItems' in schema and len(instance) > schema['maxItems']:
        errors.append(f'{path}: has more than {schema["maxItems"]} items')
    return errors


def scalar_errors(instance: object, schema: dict, path: str) -> list[str]:
    errors: list[str] = []
    if isinstance(instance, str) and 'pattern' in schema and re.search(schema['pattern'], instance) is None:
        errors.append(f'{path}: does not match pattern {schema["pattern"]!r}')
    if is_json_number(instance):
        if 'minimum' in schema and instance < schema['minimum']:
            errors.append(f'{path}: is below minimum {schema["minimum"]}')
        if 'maximum' in schema and instance > schema['maximum']:
            errors.append(f'{path}: is above maximum {schema["maximum"]}')
    return errors


def schema_errors(instance: object, schema: dict, root: dict | None = None, path: str = '$') -> list[str]:
    """Check an instance against the subset of JSON Schema the published schemas use.

    Numbers are compared as exact decimals, so instances must come from
    ``json.loads(..., parse_float=Decimal)``.
    """
    if root is None:
        root = schema
    ref = schema.get('$ref')
    if ref is not None:
        target = root
        for part in ref.removeprefix('#/').split('/'):
            target = target[part]
        return schema_errors(instance, target, root, path)
    if 'anyOf' in schema:
        if all(schema_errors(instance, subschema, root, path) for subschema in schema['anyOf']):
            return [f'{path}: does not match any schema in anyOf']
        return []
    expected = schema.get('type')
    if expected is not None and not type_matches(instance, expected):
        return [f'{path}: expected {expected}']
    if isinstance(instance, dict):
        return object_errors(instance, schema, root, path)
    if isinstance(instance, list):
        return array_errors(instance, schema, root, path)
    return scalar_errors(instance, schema, path)


def original_coordinate(document: dict) -> tuple[Decimal, Decimal]:
    coordinate = document['coordinate']
    if isinstance(coordinate, dict):
        return as_decimal(coordinate['latitude']), as_decimal(coordinate['longitude'])
    return as_decimal(coordinate[0]), as_decimal(coordinate[1])


@dataclass
class OrderTrack:
    """Everything recorded for one order while it travels down the chain."""

    order: str
    raw: str
    original_latitude: Decimal
    original_longitude: Decimal
    input_schema_errors: list[str]
    inbound: SupplierPoint | None = None
    inbound_error: ValidationError | None = None
    handover_entry: dict | None = None
    readback: HandoverEntry | None = None


@dataclass
class BatchResult:
    batch: str
    tracks: dict[str, OrderTrack]
    handover_json: str
    output_schema_errors: list[str]


def run_batch(batch: str, messages: dict[str, str]) -> BatchResult:
    """Run the whole chain for one batch, recording every stage per order."""
    tracks: dict[str, OrderTrack] = {}
    entries: list[HandoverEntry] = []
    for order, raw in messages.items():
        document = json.loads(raw, parse_float=Decimal)
        latitude, longitude = original_coordinate(document)
        track = OrderTrack(
            order=order,
            raw=raw,
            original_latitude=latitude,
            original_longitude=longitude,
            input_schema_errors=schema_errors(document, INPUT_SCHEMA),
        )
        try:
            track.inbound = SupplierPoint.model_validate_json(raw)
        except ValidationError as exc:
            track.inbound_error = exc
        else:
            entries.append(HandoverEntry(order=order, coordinate=track.inbound.coordinate))
        tracks[order] = track
    handover_json = HandoverFile(batch=batch, entries=entries).model_dump_json()
    handover_document = json.loads(handover_json, parse_float=Decimal)
    output_schema_errors = schema_errors(handover_document, OUTPUT_SCHEMA)
    received = HandoverFile.model_validate_json(handover_json)
    handover_by_order = {entry['order']: entry for entry in handover_document['entries']}
    readback_by_order = {entry.order: entry for entry in received.entries}
    for order, track in tracks.items():
        track.handover_entry = handover_by_order.get(order)
        track.readback = readback_by_order.get(order)
    return BatchResult(
        batch=batch, tracks=tracks, handover_json=handover_json, output_schema_errors=output_schema_errors
    )


EDGE_MESSAGES = {
    'ORD-EDGE-QUOTED': build_message('array_string', 'ORD-EDGE-QUOTED', '45', EDGE_LONGITUDE),
    'ORD-OVER-NUMBER': build_message('array_number', 'ORD-OVER-NUMBER', '45', OVER_LONGITUDE),
    'ORD-EXACT-180': build_message('array_number', 'ORD-EXACT-180', '45', '180'),
}

EDGE_FORM_ORDERS = {
    'array_number': 'ORD-EDGE-ARR-NUM',
    'named_number': 'ORD-EDGE-NAMED-NUM',
    'named_string': 'ORD-EDGE-NAMED-STR',
}
OVER_FORM_ORDERS = {
    'array_string': 'ORD-OVER-ARR-STR',
    'named_number': 'ORD-OVER-NAMED-NUM',
    'named_string': 'ORD-OVER-NAMED-STR',
}
FORM_MESSAGES = {
    **{order: build_message(form, order, '45', EDGE_LONGITUDE) for form, order in EDGE_FORM_ORDERS.items()},
    **{order: build_message(form, order, '45', OVER_LONGITUDE) for form, order in OVER_FORM_ORDERS.items()},
}


@pytest.fixture(scope='module')
def edge_batch() -> BatchResult:
    return run_batch('BATCH-20261129-EDGE', EDGE_MESSAGES)


@pytest.fixture(scope='module')
def forms_batch() -> BatchResult:
    return run_batch('BATCH-20261129-FORMS', FORM_MESSAGES)


# Stage 1: inbound validation of the latitude-45 batch.


def test_inbound_preserves_quoted_edge_order(edge_batch: BatchResult) -> None:
    track = edge_batch.tracks['ORD-EDGE-QUOTED']
    assert track.inbound_error is None
    assert as_decimal(track.inbound.coordinate.latitude) == Decimal('45')
    assert as_decimal(track.inbound.coordinate.longitude) == Decimal(EDGE_LONGITUDE)


@pytest.mark.xfail(
    reason='inbound accepts the out-of-range JSON number 180.000000000000000001 rounded to 180.0',
    strict=True,
)
def test_inbound_rejects_over_range_number(edge_batch: BatchResult) -> None:
    assert edge_batch.tracks['ORD-OVER-NUMBER'].inbound_error is not None


def test_inbound_registers_exact_boundary_order(edge_batch: BatchResult) -> None:
    track = edge_batch.tracks['ORD-EXACT-180']
    assert track.inbound_error is None
    assert as_decimal(track.inbound.coordinate.longitude) == Decimal('180')


# Stage 2: the handover file actually written.


@pytest.mark.xfail(reason='the over-range order is let through and written to the handover file', strict=True)
def test_handover_excludes_over_range_order(edge_batch: BatchResult) -> None:
    assert edge_batch.tracks['ORD-OVER-NUMBER'].handover_entry is None


def test_handover_preserves_edge_order_original_value(edge_batch: BatchResult) -> None:
    entry = edge_batch.tracks['ORD-EDGE-QUOTED'].handover_entry
    assert entry is not None
    assert as_decimal(entry['coordinate']['latitude']) == Decimal('45')
    assert as_decimal(entry['coordinate']['longitude']) == Decimal(EDGE_LONGITUDE)


def test_handover_files_match_published_output_schema(edge_batch: BatchResult, forms_batch: BatchResult) -> None:
    assert edge_batch.output_schema_errors == []
    assert forms_batch.output_schema_errors == []


# Stage 3: the receiving process reads the handover file back.


@pytest.mark.xfail(
    reason='the receiver records the in-range edge order as the boundary value 180 instead of its original value',
    strict=True,
)
def test_readback_preserves_edge_order_original_value(edge_batch: BatchResult) -> None:
    track = edge_batch.tracks['ORD-EDGE-QUOTED']
    assert track.readback is not None
    assert as_decimal(track.readback.coordinate.longitude) == track.original_longitude


def test_readback_registers_exact_boundary_order(edge_batch: BatchResult) -> None:
    track = edge_batch.tracks['ORD-EXACT-180']
    assert track.readback is not None
    assert as_decimal(track.readback.coordinate.longitude) == Decimal('180')


@pytest.mark.xfail(
    reason='orders that never were exactly 180 are registered as exactly 180 by the receiver',
    strict=True,
)
def test_readback_registers_180_only_for_true_boundary_order(edge_batch: BatchResult) -> None:
    registered = {
        order
        for order, track in edge_batch.tracks.items()
        if track.readback is not None and as_decimal(track.readback.coordinate.longitude) == Decimal('180')
    }
    assert registered == {'ORD-EXACT-180'}


# The same two decimal values reported in the other message forms.


@pytest.mark.parametrize('form', ['array_number', 'named_number', 'named_string'])
@pytest.mark.xfail(
    reason='inbound rounds the in-range value 179.999999999999999999 to the boundary 180.0',
    strict=True,
)
def test_inbound_preserves_edge_value_in_every_form(forms_batch: BatchResult, form: str) -> None:
    track = forms_batch.tracks[EDGE_FORM_ORDERS[form]]
    assert track.inbound_error is None
    assert as_decimal(track.inbound.coordinate.longitude) == track.original_longitude


@pytest.mark.parametrize('form', ['array_string', 'named_string'])
def test_inbound_rejects_over_range_string_forms(forms_batch: BatchResult, form: str) -> None:
    assert forms_batch.tracks[OVER_FORM_ORDERS[form]].inbound_error is not None


@pytest.mark.xfail(
    reason='inbound accepts the out-of-range named JSON number 180.000000000000000001 rounded to 180.0',
    strict=True,
)
def test_inbound_rejects_over_range_named_number(forms_batch: BatchResult) -> None:
    assert forms_batch.tracks['ORD-OVER-NAMED-NUM'].inbound_error is not None


@pytest.mark.parametrize('form', ['array_string', 'named_string'])
def test_handover_excludes_over_range_string_forms(forms_batch: BatchResult, form: str) -> None:
    assert forms_batch.tracks[OVER_FORM_ORDERS[form]].handover_entry is None


@pytest.mark.xfail(reason='the over-range named number is let through and written to the handover file', strict=True)
def test_handover_excludes_over_range_named_number(forms_batch: BatchResult) -> None:
    assert forms_batch.tracks['ORD-OVER-NAMED-NUM'].handover_entry is None


@pytest.mark.parametrize('form', ['array_number', 'named_number', 'named_string'])
@pytest.mark.xfail(
    reason='the handover file holds the rounded boundary value 180 instead of 179.999999999999999999',
    strict=True,
)
def test_handover_preserves_edge_value_in_every_form(forms_batch: BatchResult, form: str) -> None:
    track = forms_batch.tracks[EDGE_FORM_ORDERS[form]]
    assert track.handover_entry is not None
    assert as_decimal(track.handover_entry['coordinate']['longitude']) == track.original_longitude


@pytest.mark.parametrize('form', ['array_number', 'named_number', 'named_string'])
@pytest.mark.xfail(
    reason='the receiver reads back the boundary value 180 instead of 179.999999999999999999',
    strict=True,
)
def test_readback_preserves_edge_value_in_every_form(forms_batch: BatchResult, form: str) -> None:
    track = forms_batch.tracks[EDGE_FORM_ORDERS[form]]
    assert track.readback is not None
    assert as_decimal(track.readback.coordinate.longitude) == track.original_longitude


# What the published input schema alone can and cannot catch.


def test_over_range_array_number_passes_published_input_schema(edge_batch: BatchResult) -> None:
    assert edge_batch.tracks['ORD-OVER-NUMBER'].input_schema_errors == []


def test_over_range_named_number_fails_published_input_schema(forms_batch: BatchResult) -> None:
    assert forms_batch.tracks['ORD-OVER-NAMED-NUM'].input_schema_errors != []


# Boundary coverage on both axes: exactly on the line, clearly inside, clearly
# outside, and ordinary points far from the boundary, all float-representable.

BOUNDARY_CASES = [
    ('90', '180', True),
    ('-90', '-180', True),
    ('90.5', '0', False),
    ('-90.5', '0', False),
    ('0', '180.5', False),
    ('0', '-180.5', False),
    ('89.5', '179.5', True),
    ('-89.5', '-179.5', True),
    ('45.678', '-123.456', True),
    ('0', '0', True),
]


@pytest.mark.parametrize('form', ['array_number', 'named_number'])
@pytest.mark.parametrize('latitude_text,longitude_text,accepted', BOUNDARY_CASES)
def test_boundary_decisions_and_roundtrip(form: str, latitude_text: str, longitude_text: str, accepted: bool) -> None:
    result = run_batch(
        'BATCH-BOUNDARY', {'ORD-BOUNDARY': build_message(form, 'ORD-BOUNDARY', latitude_text, longitude_text)}
    )
    track = result.tracks['ORD-BOUNDARY']
    if not accepted:
        assert track.inbound_error is not None
        assert track.handover_entry is None
        return
    assert track.inbound_error is None
    assert track.handover_entry is not None
    assert track.readback is not None
    assert as_decimal(track.readback.coordinate.latitude) == track.original_latitude
    assert as_decimal(track.readback.coordinate.longitude) == track.original_longitude


# High-precision values a hair inside or outside the line on both axes and both
# signs, in every message form. Decisions and values are checked against the
# original decimal text, so a value rounded onto the line is a deviation.

OVER_NUMBER_XFAIL = pytest.mark.xfail(
    reason='inbound accepts the out-of-range JSON number rounded to the boundary',
    strict=True,
)
ROUNDING_XFAIL = pytest.mark.xfail(
    reason='inbound rounds the in-range value onto the boundary instead of preserving it',
    strict=True,
)


def precision_cases() -> list:
    cases = []
    over_texts = [
        ('90.000000000000000001', '0'),
        ('-90.000000000000000001', '0'),
        ('0', '180.000000000000000001'),
        ('0', '-180.000000000000000001'),
    ]
    inside_texts = [
        ('89.999999999999999999', '0'),
        ('-89.999999999999999999', '0'),
        ('0', '179.999999999999999999'),
        ('0', '-179.999999999999999999'),
    ]
    forms = ['array_number', 'array_string', 'named_number', 'named_string']
    for latitude_text, longitude_text in over_texts:
        axis, text = ('lat', latitude_text) if longitude_text == '0' else ('lng', longitude_text)
        sign = 'neg' if text.startswith('-') else 'pos'
        for form in forms:
            marks = [OVER_NUMBER_XFAIL] if form in ('array_number', 'named_number') else []
            cases.append(
                pytest.param(form, latitude_text, longitude_text, False, marks=marks, id=f'over-{axis}-{sign}-{form}')
            )
    for latitude_text, longitude_text in inside_texts:
        axis, text = ('lat', latitude_text) if longitude_text == '0' else ('lng', longitude_text)
        sign = 'neg' if text.startswith('-') else 'pos'
        for form in forms:
            marks = [] if form == 'array_string' else [ROUNDING_XFAIL]
            cases.append(
                pytest.param(form, latitude_text, longitude_text, True, marks=marks, id=f'inside-{axis}-{sign}-{form}')
            )
    return cases


@pytest.mark.parametrize('form,latitude_text,longitude_text,accepted', precision_cases())
def test_high_precision_decisions(form: str, latitude_text: str, longitude_text: str, accepted: bool) -> None:
    result = run_batch(
        'BATCH-PRECISION', {'ORD-PRECISION': build_message(form, 'ORD-PRECISION', latitude_text, longitude_text)}
    )
    track = result.tracks['ORD-PRECISION']
    if not accepted:
        assert track.inbound_error is not None
        assert track.handover_entry is None
        return
    assert track.inbound_error is None
    assert as_decimal(track.inbound.coordinate.latitude) == track.original_latitude
    assert as_decimal(track.inbound.coordinate.longitude) == track.original_longitude
