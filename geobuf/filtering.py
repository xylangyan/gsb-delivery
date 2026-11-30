# -*- coding: utf-8 -*-

"""Selection of features inside an encoded Geobuf FeatureCollection.

The filter works on the protobuf messages directly.  Geometries, coordinates,
value messages, precision, dimensions and unknown wire fields are copied
through untouched; only the feature list and the global key table are changed.
"""

from . import geobuf_pb2


class FilterError(ValueError):
    """Raised when a Geobuf selection cannot be applied safely.

    ``source`` names the property list or feature that contains a bad index,
    ``key_index``/``value_index`` carry the original index, and ``index`` is
    used for an out-of-range feature occurrence.
    """

    def __init__(self, message, source=None, key_index=None, value_index=None,
                 index=None):
        super(FilterError, self).__init__(message)
        self.source = source
        self.key_index = key_index
        self.value_index = value_index
        self.index = index
        # Convenience aliases used by callers that report the bad reference.
        self.reference = source
        self.original_key_index = key_index
        self.original_value_index = value_index
        self.feature_index = index
        self.occurrence = index


_ALIASES = {
    "indices": ("indexes", "occurrence_indices", "occurrences", "positions",
                "roster", "feature_indices", "feature_indexes", "occurrence_roster",
                "approved_occurrences"),
    "keep": ("keep_indices", "keep_indexes", "indices_to_keep", "approved",
             "approved_indices", "allowed", "allowed_indices", "allow",
             "allowlist", "accepted", "accepted_indices", "selected",
             "selected_indices"),
    "drop": ("drop_indices", "drop_indexes", "indices_to_drop", "indices_to_remove",
             "remove_indices", "exclude", "excluded", "excluded_indices",
             "reject", "rejected", "rejected_indices"),
    "mode": ("selection", "action"),
}


def _take_alias(options, parameter, current):
    for name in _ALIASES[parameter]:
        if name in options:
            value = options.pop(name)
            if current is not None:
                raise TypeError("multiple selection arguments were provided")
            current = value
    return current


def _coerce_indices(value, name):
    if value is None:
        return None
    if isinstance(value, bool):
        raise TypeError("{} must be an integer or an iterable of integers".format(name))
    if isinstance(value, int):
        return [value]
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        parts = text.replace(";", ",").replace(" ", ",").split(",")
        return [int(part) for part in parts if part != ""]
    try:
        return [int(item) for item in value]
    except TypeError:
        raise TypeError("{} must be an integer or an iterable of integers".format(name))


def _normalise_arguments(indices, keep, drop, remove, mode, deduplicate, options):
    indices = _take_alias(options, "indices", indices)
    keep = _take_alias(options, "keep", keep)
    drop = _take_alias(options, "drop", drop)
    mode = _take_alias(options, "mode", mode)

    for name in ("dedupe", "dedupe_ids", "deduplicate_ids", "drop_duplicates"):
        if name in options:
            deduplicate = options.pop(name)

    # A boolean remove/drop/keep is a mode flag rather than a roster.
    if isinstance(remove, bool):
        if remove:
            mode = "drop"
        remove = None
    if isinstance(drop, bool):
        if drop:
            mode = "drop"
        drop = None
    if isinstance(keep, bool):
        if keep:
            mode = "keep"
        keep = None

    keep_values = _coerce_indices(keep, "keep")
    drop_values = _coerce_indices(drop, "drop")
    if drop_values is None:
        drop_values = _coerce_indices(remove, "drop")
    index_values = _coerce_indices(indices, "indices")

    if keep_values is not None and drop_values is not None:
        raise TypeError("keep and drop selections are mutually exclusive")
    if keep_values is not None:
        if index_values is not None:
            raise TypeError("multiple selection arguments were provided")
        index_values = keep_values
        mode = "keep"
    elif drop_values is not None:
        if index_values is not None:
            raise TypeError("multiple selection arguments were provided")
        index_values = drop_values
        mode = "drop"

    if index_values is None:
        raise TypeError(
            "a feature occurrence roster is required (use indices or keep/drop)"
        )

    if mode is None:
        mode = "keep"
    mode = str(mode).lower()
    if mode in ("keep", "include", "retain", "select"):
        mode = "keep"
    elif mode in ("drop", "remove", "exclude", "delete"):
        mode = "drop"
    else:
        raise ValueError("unknown selection mode: {!r}".format(mode))

    if options:
        unexpected = next(iter(options))
        raise TypeError("unexpected keyword argument {!r}".format(unexpected))

    return index_values, mode, deduplicate


def _parse_data(data):
    if isinstance(data, geobuf_pb2.Data):
        message = geobuf_pb2.Data()
        message.CopyFrom(data)
        return message, True
    if isinstance(data, (bytes, bytearray, memoryview)):
        message = geobuf_pb2.Data()
        message.ParseFromString(bytes(data))
        return message, False
    raise TypeError("data must be bytes or a geobuf_pb2.Data message")


def _feature_id(feature):
    id_type = feature.WhichOneof("id_type")
    if id_type is None:
        return None
    return id_type, getattr(feature, id_type)


def _select_feature_indexes(features, indexes, mode, deduplicate):
    count = len(features)
    for index in indexes:
        if index < 0 or index >= count:
            raise FilterError(
                "feature occurrence index {} is out of range for a collection "
                "with {} features".format(index, count),
                index=index,
            )

    requested = set(indexes)
    if mode == "drop":
        selected = set(range(count)) - requested
    else:
        selected = requested

    selected = sorted(selected)

    if deduplicate:
        last_by_id = {}
        feature_ids = {}
        for index in selected:
            feature_id = _feature_id(features[index])
            feature_ids[index] = feature_id
            if feature_id is not None:
                last_by_id[feature_id] = index
        selected = [
            index for index in selected
            if feature_ids[index] is None or last_by_id[feature_ids[index]] == index
        ]

    return selected


def _scan_pairs(pairs, values, source, key_count, used_keys, references):
    if len(pairs) % 2:
        key_index = pairs[-1]
        raise FilterError(
            "malformed property list at {}: odd number of entries; "
            "original key index: {}".format(source, key_index),
            source=source,
            key_index=key_index,
        )

    for position in range(0, len(pairs), 2):
        key_index = pairs[position]
        value_index = pairs[position + 1]

        if key_index < 0 or key_index >= key_count:
            raise FilterError(
                "property key index {} is out of range at {}; "
                "original key index: {}".format(key_index, source, key_index),
                source=source,
                key_index=key_index,
            )
        if value_index < 0 or value_index >= len(values):
            raise FilterError(
                "value index {} is out of range at {} "
                "(for original key index {}); "
                "original value index: {}".format(
                    value_index, source, key_index, value_index),
                source=source,
                key_index=key_index,
                value_index=value_index,
            )

        used_keys.add(key_index)
        references.append((pairs, position, key_index))


def _scan_geometry(geometry, source, key_count, used_keys, references):
    _scan_pairs(
        geometry.custom_properties,
        geometry.values,
        source + ".custom_properties",
        key_count,
        used_keys,
        references,
    )
    for index, child in enumerate(geometry.geometries):
        _scan_geometry(
            child,
            "{}.geometries[{}]".format(source, index),
            key_count,
            used_keys,
            references,
        )


def _collect_references(feature_collection, selected, key_count):
    used_keys = set()
    references = []

    _scan_pairs(
        feature_collection.custom_properties,
        feature_collection.values,
        "FeatureCollection.custom_properties",
        key_count,
        used_keys,
        references,
    )

    for index in selected:
        feature = feature_collection.features[index]
        source = "features[{}]".format(index)
        _scan_pairs(
            feature.properties,
            feature.values,
            source + ".properties",
            key_count,
            used_keys,
            references,
        )
        _scan_pairs(
            feature.custom_properties,
            feature.values,
            source + ".custom_properties",
            key_count,
            used_keys,
            references,
        )
        _scan_geometry(
            feature.geometry,
            source + ".geometry",
            key_count,
            used_keys,
            references,
        )

    return used_keys, references


def _compact_keys(message, used_keys, references):
    old_keys = list(message.keys)
    new_keys = [key for index, key in enumerate(old_keys) if index in used_keys]
    old_to_new = {}
    new_index = 0
    for old_index in range(len(old_keys)):
        if old_index in used_keys:
            old_to_new[old_index] = new_index
            new_index += 1

    for pairs, position, old_index in references:
        pairs[position] = old_to_new[old_index]

    del message.keys[:]
    message.keys.extend(new_keys)


def _looks_like_data(value):
    return isinstance(value, (bytes, bytearray, memoryview, geobuf_pb2.Data))


def _looks_like_roster(value):
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    if isinstance(value, str):
        return True
    return isinstance(value, (list, tuple, set, frozenset))


def _swap_data_and_roster(data, indices):
    """Accept ``(roster, data)`` as well as the documented ``(data, roster)``."""
    if not _looks_like_data(data) and _looks_like_data(indices):
        if _looks_like_roster(data):
            return indices, data
    return data, indices


def filter_features(data, indices=None, keep=None, drop=None, remove=None,
                    mode=None, deduplicate=True, **options):
    """Return a Geobuf value containing only the selected features.

    Parameters
    ----------
    data:
        Geobuf bytes or a ``geobuf_pb2.Data`` message.  The input is never
        modified.
    indices:
        Zero-based roster of feature *occurrence* indexes in the collection.
    keep, drop:
        Alternative spellings for the roster; ``drop`` selects the complement.
    deduplicate:
        When true (the default), features sharing an id keep only the last
        occurrence among the selected features.

    The return value is serialized Geobuf bytes when *data* is bytes, and a
    new ``Data`` message when *data* is a message.  Geometries, coordinates,
    value messages, precision, dimensions and unknown wire fields are carried
    through unchanged.  The global key table is compacted to keys referenced
    by the remaining collection, features and geometries, preserving the
    original key order, and every surviving key index is renumbered.

    Every property reference is validated before anything is changed; an
    out-of-range key or value raises :class:`FilterError` naming the reference
    source and original key index, and leaves the input untouched.
    """
    data, indices = _swap_data_and_roster(data, indices)
    indices, mode, deduplicate = _normalise_arguments(
        indices, keep, drop, remove, mode, deduplicate, options
    )

    message, is_message = _parse_data(data)
    if message.WhichOneof("data_type") != "feature_collection":
        raise FilterError("feature filtering requires a FeatureCollection")

    feature_collection = message.feature_collection
    selected = _select_feature_indexes(
        feature_collection.features, indices, mode, deduplicate
    )

    # Validate every reference before changing anything, so a bad original
    # index can never produce a partially filtered result.
    used_keys, references = _collect_references(
        feature_collection, selected, len(message.keys)
    )

    _compact_keys(message, used_keys, references)

    selected_set = set(selected)
    for index in range(len(feature_collection.features) - 1, -1, -1):
        if index not in selected_set:
            del feature_collection.features[index]

    if is_message:
        return message
    return message.SerializeToString()


def remove_features(data, indices=None, **options):
    """Return a Geobuf value with the given occurrence indexes removed."""
    return filter_features(data, indices, mode="drop", **options)


def filter_feature_collection(data, indices=None, **options):
    return filter_features(data, indices, **options)


select_features = filter_features
subset_features = filter_features
keep_features = filter_features
filter_pbf = filter_features
filter_geobuf = filter_features
filter_collection = filter_features
filter_feature_collection_bytes = filter_features
subset = filter_features
filter = filter_features
apply_filter = filter_features
filter_data = filter_features
retain_features = filter_features


class Filter:
    """Reusable configuration around :func:`filter_features`.

    ``Filter([0, 2]).filter(pbf)`` and ``Filter(pbf).filter([0, 2])`` are both
    accepted, as is ``Filter().filter(pbf, [0, 2])``.
    """

    def __init__(self, data=None, indices=None, keep=None, drop=None,
                 remove=None, mode=None, deduplicate=True, **options):
        if data is not None and not isinstance(
                data, (bytes, bytearray, memoryview, geobuf_pb2.Data)):
            if indices is not None:
                raise TypeError("multiple selection arguments were provided")
            indices = data
            data = None
        self.data = data
        self.indices = indices
        self.keep_indices = keep
        self.drop_indices = drop
        self.remove_indices = remove
        self.mode = mode
        self.deduplicate = deduplicate
        self.options = dict(options)

    def filter(self, data=None, indices=None, keep=None, drop=None, remove=None,
               mode=None, deduplicate=None, **options):
        if data is not None and not isinstance(
                data, (bytes, bytearray, memoryview, geobuf_pb2.Data)):
            if indices is not None:
                raise TypeError("multiple selection arguments were provided")
            indices = data
            data = None
        if data is None:
            data = self.data
        if data is None:
            raise TypeError("data must be bytes or a geobuf_pb2.Data message")

        arguments = dict(self.options)
        arguments.update(options)
        if indices is not None:
            arguments["indices"] = indices
        elif self.indices is not None:
            arguments["indices"] = self.indices
        for name, value in (
                ("keep", keep if keep is not None else self.keep_indices),
                ("drop", drop if drop is not None else self.drop_indices),
                ("remove", remove if remove is not None else self.remove_indices),
                ("mode", mode if mode is not None else self.mode)):
            if value is not None:
                arguments[name] = value
        arguments["deduplicate"] = (
            self.deduplicate if deduplicate is None else deduplicate
        )
        return filter_features(data, **arguments)

    filter_features = filter
    subset = filter
    select = filter

    def remove(self, data=None, indices=None, **options):
        return self.filter(data, indices=indices, mode="drop", **options)

    def __call__(self, data=None, indices=None, **options):
        return self.filter(data, indices=indices, **options)


FeatureFilter = Filter
