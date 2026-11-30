import json
import struct

import pytest

import geobuf
from geobuf import Decoder, Encoder
from geobuf import geobuf_pb2
from geobuf.filtering import FilterError, filter_features, remove_features


def _varint(value):
    out = bytearray()
    while value > 0x7F:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _zigzag(value):
    return (value << 1) ^ (value >> 63)


def _key(field, wire):
    return _varint((field << 3) | wire)


def _length_delimited(field, payload):
    return _key(field, 2) + _varint(len(payload)) + payload


def _unknown(field, value):
    return _key(field, 0) + _varint(value)


def _value(message):
    """Serialize one Data.Value message."""
    name = message.WhichOneof("value_type")
    if name == "string_value":
        return _length_delimited(1, message.string_value.encode())
    if name == "double_value":
        return _key(2, 1) + struct.pack("<d", message.double_value)
    if name == "pos_int_value":
        return _key(3, 0) + _varint(message.pos_int_value)
    if name == "neg_int_value":
        return _key(4, 0) + _varint(message.neg_int_value)
    if name == "bool_value":
        return _key(5, 0) + _varint(1 if message.bool_value else 0)
    raise AssertionError(name)


def _feature_message(feature, unknown=None):
    payload = bytearray()
    payload += _length_delimited(1, _geometry_message(feature.geometry))
    if feature.WhichOneof("id_type") == "id":
        payload += _length_delimited(11, feature.id.encode())
    elif feature.WhichOneof("id_type") == "int_id":
        payload += _key(12, 0) + _varint(_zigzag(feature.int_id))
    for value in feature.values:
        payload += _length_delimited(13, _value(value))
    payload += b"".join(_key(14, 0) + _varint(item) for item in feature.properties)
    payload += b"".join(_key(15, 0) + _varint(item) for item in feature.custom_properties)
    if unknown is not None:
        payload += unknown
    return bytes(payload)


def _geometry_message(geometry, unknown=None):
    payload = bytearray()
    payload += _key(1, 0) + _varint(geometry.type)
    payload += b"".join(_key(2, 0) + _varint(item) for item in geometry.lengths)
    payload += b"".join(_key(3, 0) + _varint(_zigzag(item)) for item in geometry.coords)
    for child in geometry.geometries:
        payload += _length_delimited(4, _geometry_message(child))
    for value in geometry.values:
        payload += _length_delimited(13, _value(value))
    payload += b"".join(_key(15, 0) + _varint(item) for item in geometry.custom_properties)
    if unknown is not None:
        payload += unknown
    return bytes(payload)


def build_collection():
    """Three features; occurrence 0 and 1 share an id and occurrence 1 wins."""
    data = geobuf_pb2.Data()
    data.dimensions = 2
    data.precision = 7
    data.keys.extend(["gone", "flag", "geom_only", "feature_two", "unused"])

    collection = data.feature_collection
    collection.custom_properties.extend([1, 0])
    collection_value = collection.values.add()
    collection_value.pos_int_value = 0

    first = collection.features.add()
    first.id = "dup"
    first.values.add().string_value = "first-only"
    first.properties.extend([0, 0])
    first.geometry.type = geobuf_pb2.Data.Geometry.TYPE_EMPTY
    first.geometry.coords.extend([1234567, -7654321])

    second = collection.features.add()
    second.id = "dup"
    second.custom_properties.extend([1, 0])
    second.values.add().bool_value = False
    second.geometry.type = geobuf_pb2.Data.Geometry.TYPE_EMPTY
    second.geometry.coords.extend([-1000000, 2500000])
    second.geometry.custom_properties.extend([2, 0])
    second.geometry.values.add().string_value = "from-geometry"

    third = collection.features.add()
    third.id = "other"
    third.properties.extend([3, 0])
    third.values.add().string_value = "third-value"
    third.geometry.type = geobuf_pb2.Data.Geometry.TYPE_MULTIPOINT
    third.geometry.coords.extend([0, 0, 1000000, 500000])

    return data


def serialize_with_unknowns(data):
    payload = bytearray()
    payload += b"".join(_length_delimited(1, key.encode()) for key in data.keys)
    payload += _key(2, 0) + _varint(data.dimensions)
    payload += _key(3, 0) + _varint(data.precision)

    collection = data.feature_collection
    collection_payload = bytearray()
    for index, feature in enumerate(collection.features):
        unknown = _unknown(99, 11 + index) if index == 1 else None
        collection_payload += _length_delimited(1, _feature_message(feature, unknown))
    for value in collection.values:
        collection_payload += _length_delimited(13, _value(value))
    collection_payload += b"".join(
        _key(15, 0) + _varint(item) for item in collection.custom_properties
    )
    collection_payload += _unknown(99, 21)
    payload += _length_delimited(4, bytes(collection_payload))
    payload += _unknown(99, 31)
    return bytes(payload)


def test_filter_keeps_later_duplicate_and_compacts_keys():
    raw = serialize_with_unknowns(build_collection())
    filtered = filter_features(raw, [0, 1, 2])
    assert isinstance(filtered, bytes)

    result = geobuf_pb2.Data()
    result.ParseFromString(filtered)

    assert list(result.keys) == ["flag", "geom_only", "feature_two"]
    assert result.precision == 7
    assert result.dimensions == 2
    assert len(result.feature_collection.features) == 2
    assert [feature.id for feature in result.feature_collection.features] == ["dup", "other"]

    kept = result.feature_collection.features[0]
    assert list(kept.custom_properties) == [0, 0]
    assert kept.values[0].WhichOneof("value_type") == "bool_value"
    assert kept.values[0].bool_value is False
    assert list(kept.geometry.custom_properties) == [1, 0]
    assert kept.geometry.values[0].string_value == "from-geometry"

    collection = result.feature_collection
    assert list(collection.custom_properties) == [0, 0]
    assert collection.values[0].WhichOneof("value_type") == "pos_int_value"
    assert collection.values[0].pos_int_value == 0

    other = result.feature_collection.features[1]
    assert list(other.properties) == [2, 0]
    assert list(other.geometry.coords) == [0, 0, 1000000, 500000]


def test_old_decoder_sees_real_values_and_precision():
    raw = serialize_with_unknowns(build_collection())
    decoded = Decoder().decode(filter_features(raw, [0, 1, 2]))

    assert decoded["type"] == "FeatureCollection"
    assert len(decoded["features"]) == 2
    assert decoded["flag"] == 0
    assert type(decoded["flag"]) is int

    kept = decoded["features"][0]
    assert kept["id"] == "dup"
    assert kept["flag"] is False
    assert type(kept["flag"]) is bool
    assert kept["geometry"]["geom_only"] == "from-geometry"
    assert kept["geometry"]["coordinates"] == [-0.1, 0.25]

    other = decoded["features"][1]
    assert other["properties"]["feature_two"] == "third-value"
    assert other["geometry"]["coordinates"] == [[0.0, 0.0], [0.1, 0.05]]


def test_filter_does_not_replace_one_objects_value_dictionary():
    raw = serialize_with_unknowns(build_collection())
    result = geobuf_pb2.Data()
    result.ParseFromString(filter_features(raw, [1, 2]))

    feature = result.feature_collection.features[0]
    collection = result.feature_collection
    assert feature.values[0].WhichOneof("value_type") == "bool_value"
    assert collection.values[0].WhichOneof("value_type") == "pos_int_value"
    assert len(feature.values) == 1
    assert len(collection.values) == 1


def test_geometry_only_keys_are_retained():
    data = build_collection()
    # Keep only the feature whose geometry owns "geom_only".
    filtered = filter_features(data.SerializeToString(), [1])
    result = geobuf_pb2.Data()
    result.ParseFromString(filtered)
    assert list(result.keys) == ["flag", "geom_only"]


def test_unknown_wire_fields_survive():
    raw = serialize_with_unknowns(build_collection())
    filtered = filter_features(raw, [0, 1, 2])
    assert bytes(_unknown(99, 31)) in filtered
    assert bytes(_unknown(99, 21)) in filtered
    assert bytes(_unknown(99, 12)) in filtered
    assert bytes(_unknown(99, 11)) not in filtered


def test_out_of_range_key_is_atomic_and_reports_source():
    data = build_collection()
    # Point the retained third feature at a key that does not exist.
    data.feature_collection.features[2].properties[0] = 99
    original = data.SerializeToString()

    with pytest.raises(FilterError) as error:
        filter_features(data, [1, 2])

    assert "features[2].properties" in str(error.value)
    assert "99" in str(error.value)
    assert error.value.source == "features[2].properties"
    assert error.value.key_index == 99
    # The caller's message is untouched.
    assert data.SerializeToString() == original

    message = geobuf_pb2.Data()
    message.ParseFromString(original)
    with pytest.raises(FilterError):
        filter_features(message, [1, 2])
    assert message.SerializeToString() == original


def test_out_of_range_value_reports_source_and_key():
    data = build_collection()
    data.feature_collection.features[1].custom_properties[1] = 7
    with pytest.raises(FilterError) as error:
        filter_features(data, [1])
    assert error.value.source == "features[1].custom_properties"
    assert error.value.key_index == 1
    assert error.value.value_index == 7


def test_out_of_range_occurrence_is_rejected():
    raw = build_collection().SerializeToString()
    with pytest.raises(FilterError) as error:
        filter_features(raw, [0, 3])
    assert error.value.index == 3


def test_drop_mode_removes_occurrences():
    raw = build_collection().SerializeToString()
    filtered = remove_features(raw, [0])
    result = geobuf_pb2.Data()
    result.ParseFromString(filtered)
    assert [feature.id for feature in result.feature_collection.features] == ["dup", "other"]
    assert list(result.keys) == ["flag", "geom_only", "feature_two"]


def test_input_bytes_and_message_forms_match():
    data = build_collection()
    from_bytes = filter_features(data.SerializeToString(), [0, 2])
    from_message = filter_features(data, [0, 2])
    assert from_bytes == from_message.SerializeToString()
    result = geobuf_pb2.Data()
    result.ParseFromString(from_bytes)
    assert [feature.id for feature in result.feature_collection.features] == ["dup", "other"]


def test_encoder_output_roundtrip_matches_scenario():
    collection = {
        "type": "FeatureCollection",
        "flag": 0,
        "features": [
            {"type": "Feature", "id": "dup",
             "properties": {"gone": "first-only"},
             "geometry": {"type": "Point", "coordinates": [1.234567, -7.654321]}},
            {"type": "Feature", "id": "dup", "flag": False,
             "geometry": {"type": "Point", "coordinates": [-1.0, 2.5],
                          "geom_only": "from-geometry"}},
            {"type": "Feature", "id": "other",
             "properties": {"feature_two": "third-value"},
             "geometry": {"type": "LineString",
                          "coordinates": [[0, 0], [1, 0.5]]}},
        ],
    }
    raw = Encoder().encode(collection, precision=7)
    decoded = Decoder().decode(geobuf.filter(raw, [0, 1, 2]))

    assert decoded["flag"] == 0
    assert type(decoded["flag"]) is int
    assert len(decoded["features"]) == 2
    kept, other = decoded["features"]
    assert kept["id"] == "dup"
    assert kept["flag"] is False
    assert type(kept["flag"]) is bool
    assert kept["geometry"]["geom_only"] == "from-geometry"
    assert kept["geometry"]["coordinates"] == [-1.0, 2.5]
    assert other["properties"]["feature_two"] == "third-value"

    message = geobuf_pb2.Data()
    message.ParseFromString(geobuf.filter(raw, [0, 1, 2]))
    assert list(message.keys) == ["flag", "geom_only", "feature_two"]
    assert message.precision == 7
    assert message.feature_collection.features[0].values[0].WhichOneof(
        "value_type") == "bool_value"
    assert message.feature_collection.values[0].WhichOneof(
        "value_type") == "pos_int_value"


def test_geometry_collection_children_keep_their_keys():
    data = geobuf_pb2.Data()
    data.precision = 6
    data.keys.extend(["outer_only", "inner_only", "left_behind"])
    feature = data.feature_collection.features.add()
    feature.id = "gc"
    feature.properties.extend([0, 0])
    feature.values.add().string_value = "outer"
    geometry = feature.geometry
    geometry.type = geobuf_pb2.Data.Geometry.TYPE_GEOMETRYCOLLECTION
    child = geometry.geometries.add()
    child.type = geobuf_pb2.Data.Geometry.TYPE_POINT
    child.custom_properties.extend([1, 0])
    child.values.add().string_value = "inner"
    child.coords.extend([0, 0])

    filtered = geobuf_pb2.Data()
    filtered.ParseFromString(filter_features(data.SerializeToString(), [0]))
    assert list(filtered.keys) == ["outer_only", "inner_only"]
    assert list(filtered.feature_collection.features[0].properties) == [0, 0]
    child = filtered.feature_collection.features[0].geometry.geometries[0]
    assert list(child.custom_properties) == [1, 0]
    assert filtered.keys[child.custom_properties[0]] == "inner_only"


def test_cli_filter_roundtrip():
    from click.testing import CliRunner
    from geobuf.scripts.cli import cli

    raw = serialize_with_unknowns(build_collection())
    runner = CliRunner()
    result = runner.invoke(cli, ["filter", "0,2"], input=raw)
    assert result.exit_code == 0
    assert isinstance(result.stdout_bytes, bytes)
    decoded = Decoder().decode(result.stdout_bytes)
    assert [feature["id"] for feature in decoded["features"]] == ["dup", "other"]


def test_cli_filter_reports_bad_reference_without_output():
    from click.testing import CliRunner
    from geobuf.scripts.cli import cli

    data = build_collection()
    data.feature_collection.features[2].properties[0] = 99
    runner = CliRunner()
    result = runner.invoke(cli, ["filter", "1,2"], input=data.SerializeToString())
    assert result.exit_code == 1
    assert result.stdout_bytes == b""
    message = result.stderr if result.stderr_bytes else result.output
    assert "features[2].properties" in message
    assert "99" in message
