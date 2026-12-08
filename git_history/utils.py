import json
import re

RESERVED = (
    "_id",
    "_item_full_hash",
    "_item",
    "_item_id",
    "_version",
    "_commit",
    "_item_id",
    "_commit_at",
    "_commit_hash",
    "_changed_columns",
    "rowid",
)
reserved_with_suffix_re = re.compile("^({})_*$".format("|".join(RESERVED)))
RESERVED_SET = set(RESERVED)

# Field-level markers stored in the {namespace}_version_field table.
# They make explicit-empty, absence and original types independently
# inspectable from SQLite, without re-opening Git. Whether a field actually
# changed along the selected parent edge is stored separately as a flag, so
# "unchanged" never has to be encoded as a missing value.
KIND_NULL = "null"
KIND_ABSENT = "absent"
KIND_BOOLEAN = "boolean"
KIND_INTEGER = "integer"
KIND_FLOAT = "float"
KIND_TEXT = "text"
KIND_JSON = "json"

KINDS_WITHOUT_VALUE = frozenset((KIND_NULL, KIND_ABSENT))


def fix_reserved_columns(item):
    if not any(reserved_with_suffix_re.match(key) for key in item):
        return item

    return {_fix_key(key): item[key] for key in item}


def _fix_key(key):
    # Add a trailing _ if it's reserved or reserved with _ suffix
    if reserved_with_suffix_re.match(key):
        return key + "_"
    else:
        return key


def jsonify_if_needed(value):
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, default=repr, ensure_ascii=False, sort_keys=True)
    else:
        return value


def value_kind(value):
    """Return the original-type marker for a parsed JSON value.

    bool is checked before int because True/False are ints in Python.
    """
    if value is None:
        return KIND_NULL
    if isinstance(value, bool):
        return KIND_BOOLEAN
    if isinstance(value, int):
        return KIND_INTEGER
    if isinstance(value, float):
        return KIND_FLOAT
    if isinstance(value, str):
        return KIND_TEXT
    if isinstance(value, (dict, list, tuple)):
        return KIND_JSON
    raise TypeError("Unsupported value type: {}".format(type(value).__name__))


def encode_field_value(value):
    """Encode a real (non-null/absent/unchanged) value as JSON text.

    The encoding is reversible via decode_field_value(): text "1",
    integer 1, boolean true and a JSON array string "[1]" all produce
    different (kind, value) pairs.
    """
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=repr)


def decode_field_value(kind, value):
    """Reverse encode_field_value(), or return None for marker kinds."""
    if kind in KINDS_WITHOUT_VALUE:
        return None
    if kind == KIND_BOOLEAN:
        return value == "true"
    if kind == KIND_INTEGER:
        return int(value)
    if kind == KIND_FLOAT:
        return float(value)
    return json.loads(value)


def values_differ(old_value, new_value):
    """Strict, type-aware comparison of two parsed JSON values."""
    if type(old_value) is not type(new_value):
        return True
    return old_value != new_value
