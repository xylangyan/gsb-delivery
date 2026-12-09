"""JSON-type aware condition matching.

PysonDB's historical query comparison ``record[field] == query[field]``
follows Python semantics, where ``False == 0`` and ``True == 1``.  A
work order that lists originals matching the JSON boolean ``false``
therefore also admitted records holding the number ``0`` (or ``1`` for
``true``).  This module classifies values by their *actual JSON type*
(``boolean`` is distinct from ``number``) and compares recursively, so
that a ``false`` condition matches only stored JSON booleans that are
``false``; numbers, ``null`` and missing fields never match.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple


class _MissingField:
    """Sentinel for a field that was absent when a ticket was frozen."""

    _instance: Optional["_MissingField"] = None

    def __new__(cls) -> "_MissingField":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "<MISSING_FIELD>"

    def __bool__(self) -> bool:
        return False


MISSING_FIELD = _MissingField()

MISSING_FIELD_MARKER = {"__pysondb_missing_field__": True}


def json_type_name(value: Any) -> str:
    """Return the canonical JSON type name of a parsed JSON value.

    ``bool`` is reported as ``"boolean"`` even though ``bool`` is a
    subclass of ``int`` in Python; ``int``/``float`` share ``"number"``.
    """
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def json_deep_equal(expected: Any, actual: Any) -> bool:
    """Type-strict deep equality for JSON values.

    Values of different canonical JSON types never compare equal
    (so ``False`` is not equal to ``0``).  Numbers of different Python
    representations (``0`` and ``0.0``) are both JSON numbers and compare
    by value.  Containers are compared recursively.
    """
    if isinstance(expected, _MissingField) or isinstance(actual, _MissingField):
        return isinstance(expected, _MissingField) and isinstance(actual, _MissingField)

    expected_type = json_type_name(expected)
    actual_type = json_type_name(actual)
    if expected_type != actual_type:
        return False

    if expected_type == "array":
        if len(expected) != len(actual):
            return False
        return all(json_deep_equal(a, b) for a, b in zip(expected, actual))

    if expected_type == "object":
        if expected.keys() != actual.keys():
            return False
        return all(json_deep_equal(expected[key], actual[key]) for key in expected)

    return bool(expected == actual)


def record_matches_query(record: Mapping[str, Any], query: Mapping[str, Any]) -> bool:
    """Return whether ``record`` satisfies every typed clause of ``query``.

    A clause requires the field to be present in the record and the
    stored value to be type-strictly equal to the queried value.
    """
    for field_name, expected in query.items():
        if field_name not in record:
            return False
        if not json_deep_equal(expected, record[field_name]):
            return False
    return True


def snapshot_value(value: Any) -> Any:
    """Convert an in-memory snapshot value into a JSON-serializable form."""
    if isinstance(value, _MissingField):
        return dict(MISSING_FIELD_MARKER)
    return value


def restore_snapshot_value(value: Any) -> Any:
    """Inverse of :func:`snapshot_value` for persisted ticket state."""
    if isinstance(value, dict) and value == MISSING_FIELD_MARKER:
        return MISSING_FIELD
    return value


@dataclass(frozen=True)
class TypedClause:
    """One field condition carrying its declared/actual JSON type."""

    field: str
    value: Any
    type_name: str = ""

    def __post_init__(self) -> None:
        if not self.type_name:
            object.__setattr__(self, "type_name", json_type_name(self.value))

    @classmethod
    def from_pair(cls, field_name: str, value: Any) -> "TypedClause":
        return cls(field=field_name, value=value, type_name=json_type_name(value))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "TypedClause":
        return cls(
            field=str(data["field"]),
            value=data.get("value"),
            type_name=str(data.get("type") or json_type_name(data.get("value"))),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {"field": self.field, "value": self.value, "type": self.type_name}

    def matches(self, record: Mapping[str, Any]) -> bool:
        if self.field not in record:
            return False
        return json_deep_equal(self.value, record[self.field])


@dataclass
class TypeCondition:
    """An AND-combination of type-checked field clauses.

    A condition is the "actual JSON type condition" carried by an
    approval ticket: it remembers the JSON type of every queried value so
    that later re-evaluation uses the same strict semantics as the
    freeze-time listing.
    """

    clauses: List[TypedClause] = field(default_factory=list)

    @classmethod
    def from_query(cls, query: Mapping[str, Any]) -> "TypeCondition":
        if not isinstance(query, Mapping) or len(query) == 0:
            raise ValueError("A type condition requires at least one field clause")
        return cls(
            [TypedClause.from_pair(str(key), value) for key, value in query.items()]
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "TypeCondition":
        if "clauses" in data:
            clauses = [TypedClause.from_dict(item) for item in data["clauses"]]
        elif "field" in data:
            clauses = [TypedClause.from_dict(data)]
        else:
            clauses = [
                TypedClause.from_pair(str(key), value)
                for key, value in data.items()
                if key not in ("kind",)
            ]
        if not clauses:
            raise ValueError("A type condition requires at least one field clause")
        return cls(clauses)

    @classmethod
    def normalize(
        cls, condition: Any = None, query: Optional[Mapping[str, Any]] = None
    ) -> "TypeCondition":
        """Build a condition from any supported representation.

        Accepted inputs: a :class:`TypeCondition`, a serialized condition
        dict (``{"clauses": [...]}`` or ``{"field", "value", "type"}``),
        or a plain ``{field: value}`` query mapping supplied via
        ``query`` (or passed directly as ``condition``).
        """
        if isinstance(condition, TypeCondition):
            return condition
        if condition is not None:
            if isinstance(condition, Mapping) and (
                "clauses" in condition or "field" in condition
            ):
                return cls.from_dict(condition)
            if isinstance(condition, Mapping):
                return cls.from_query(condition)
            raise TypeError(
                "Unsupported condition representation: {0!r}".format(type(condition))
            )
        if query is not None:
            return cls.from_query(query)
        raise ValueError("A condition or query is required")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "kind": "pysondb-json-type-condition/v1",
            "clauses": [clause.to_dict() for clause in self.clauses],
        }

    @property
    def query(self) -> Dict[str, Any]:
        """Plain query mapping with the original expected values."""
        return {clause.field: clause.value for clause in self.clauses}

    @property
    def fields(self) -> Tuple[str, ...]:
        return tuple(clause.field for clause in self.clauses)

    def matches(self, record: Mapping[str, Any]) -> bool:
        return all(clause.matches(record) for clause in self.clauses)

    def explain(self) -> str:
        parts = [
            "{0!r} (json:{1})".format(clause.field, clause.type_name)
            for clause in self.clauses
        ]
        return " AND ".join(parts)
