"""Value-level comparison of native read-backs."""

from __future__ import annotations

import math
from typing import Any

import msgspec
import msgspec.inspect as mi

from .model import MISSING, StructSpec


def canonical(value: Any) -> Any:
    return msgspec.to_builtins(value, order="deterministic")


def _tag_equal(a, b) -> bool:
    return type(a) is type(b) and a == b


def first_difference(
    expected: Any, actual: Any, target: Any, path: str = "$"
) -> tuple[str, Any, Any] | None:
    """First real divergence of ``actual`` from ``expected``.

    ``target`` describes the decoded annotation at this position.  For a
    ``StructSpec`` the comparison follows array-like Struct evolution: item
    zero must match exactly, and every position declared by both the source
    read-back and the target must agree.  Positions beyond either side are
    ignored (a skip), never silently accepted as a witness.
    """
    if isinstance(target, StructSpec):
        return _compare_struct(expected, actual, target, path)
    if isinstance(target, mi.Metadata):
        return first_difference(expected, actual, target.type, path)
    if isinstance(target, mi.AnyType):
        return _exact(expected, actual, path)
    if isinstance(target, mi.StructType):
        if target.array_like:
            from .introspect import spec_of

            return _compare_struct(expected, actual, spec_of(target.cls), path)
        return _compare_mapping(expected, actual, target, path)
    if isinstance(target, mi.UnionType):
        return _compare_union(expected, actual, target, path)
    if isinstance(target, (mi.ListType, mi.SetType)):
        return _compare_sequence(expected, actual, target, path)
    if isinstance(target, mi.TupleType):
        if not isinstance(expected, (list, tuple)) or not isinstance(
            actual, (list, tuple)
        ):
            return path, expected, actual
        if len(expected) != len(target.item_types):
            return path, expected, actual
        if len(actual) != len(expected):
            return f"{path}.length", len(expected), len(actual)
        for index, (exp, act, typ) in enumerate(
            zip(expected, actual, target.item_types)
        ):
            diff = first_difference(exp, act, typ, f"{path}[{index}]")
            if diff is not None:
                return diff
        return None
    if isinstance(target, mi.VarTupleType):
        return _compare_sequence(expected, actual, target, path, exact=True)
    if isinstance(target, (mi.DictType, mi.TypedDictType)):
        return _compare_mapping(expected, actual, target, path)
    return None if _scalar_equal(expected, actual) else (path, expected, actual)


def _compare_struct(
    expected: Any, actual: Any, spec: StructSpec, path: str
) -> tuple[str, Any, Any] | None:
    if not isinstance(expected, (list, tuple)) or not isinstance(actual, (list, tuple)):
        return path, expected, actual
    if not expected and not actual:
        return None
    if not expected or not actual:
        return path, expected, actual
    diff = _exact(expected[0], actual[0], f"{path}[0]")
    if diff is not None:
        return diff
    exp_items = expected[1:]
    act_items = actual[1:]
    common = min(len(exp_items), len(act_items), spec.nfields)
    for index in range(common):
        diff = first_difference(
            exp_items[index],
            act_items[index],
            spec.fields[index].annotation,
            f"{path}[{index + 1}]",
        )
        if diff is not None:
            return diff
    return None


def _compare_union(
    expected: Any, actual: Any, target: mi.UnionType, path: str
) -> tuple[str, Any, Any] | None:
    if isinstance(expected, list) and expected and isinstance(expected[0], (str, int)):
        for option in target.types:
            if isinstance(option, mi.StructType) and option.array_like:
                if _tag_equal(option.cls.__struct_config__.tag, expected[0]):
                    return first_difference(expected, actual, option, path)
    for option in target.types:
        if isinstance(option, mi.NoneType) and expected is None and actual is None:
            return None
    return _exact(expected, actual, path)


def _compare_sequence(
    expected: Any, actual: Any, target: Any, path: str
) -> tuple[str, Any, Any] | None:
    if not isinstance(expected, (list, tuple)) or not isinstance(actual, (list, tuple)):
        return path, expected, actual
    if isinstance(target, mi.SetType):
        if len(expected) != len(actual):
            return path, expected, actual
        left = sorted(repr(canonical(v)) for v in expected)
        right = sorted(repr(canonical(v)) for v in actual)
        return None if left == right else (path, expected, actual)
    if len(expected) != len(actual):
        return f"{path}.length", len(expected), len(actual)
    item = getattr(target, "item_type", None)
    if isinstance(target, mi.TupleType):
        if len(expected) != len(target.item_types):
            return path, expected, actual
        pairs = list(zip(expected, actual, target.item_types))
    else:
        pairs = [(exp, act, item) for exp, act in zip(expected, actual)]
    for index, (exp, act, typ) in enumerate(pairs):
        diff = first_difference(exp, act, typ, f"{path}[{index}]")
        if diff is not None:
            return diff
    return None


def _compare_mapping(
    expected: Any, actual: Any, target: Any, path: str
) -> tuple[str, Any, Any] | None:
    if not isinstance(expected, dict) or not isinstance(actual, dict):
        return path, expected, actual
    if isinstance(target, mi.StructType):
        if set(expected) != set(actual):
            return path, expected, actual
        for field in target.fields:
            key = field.encode_name
            if key not in expected or key not in actual:
                        return f"{path}.{key}", MISSING, MISSING
            diff = first_difference(
                expected[key], actual[key], field.type, f"{path}.{key}"
            )
            if diff is not None:
                return diff
        return None
    if isinstance(target, mi.TypedDictType):
        if set(expected) != set(actual):
            return path, expected, actual
        for field in target.fields:
            key = field.encode_name if hasattr(field, "encode_name") else field.name
            if key not in expected or key not in actual:
                        return f"{path}.{key}", MISSING, MISSING
            diff = first_difference(
                expected[key], actual[key], field.type, f"{path}.{key}"
            )
            if diff is not None:
                return diff
        return None
    if set(expected) != set(actual):
        return path, expected, actual
    item = getattr(target, "value_type", None)
    for key in expected:
        diff = (
            first_difference(expected[key], actual[key], item, f"{path}.{key}")
            if item is not None
            else _exact(expected[key], actual[key], f"{path}.{key}")
        )
        if diff is not None:
            return diff
    return None


def _scalar_equal(a: Any, b: Any) -> bool:
    if (
        isinstance(a, float)
        and isinstance(b, float)
        and math.isnan(a)
        and math.isnan(b)
    ):
        return True
    if type(a) is not type(b):
        return False
    try:
        return bool(a == b)
    except Exception:
        return False


def _exact(expected: Any, actual: Any, path: str) -> tuple[str, Any, Any] | None:
    if isinstance(expected, (list, tuple)):
        if not isinstance(actual, (list, tuple)) or len(expected) != len(actual):
            return path, expected, actual
        for index, (exp, act) in enumerate(zip(expected, actual)):
            diff = _exact(exp, act, f"{path}[{index}]")
            if diff is not None:
                return diff
        return None
    if isinstance(expected, dict):
        if not isinstance(actual, dict) or set(expected) != set(actual):
            return path, expected, actual
        for key in expected:
            diff = _exact(expected[key], actual[key], f"{path}.{key}")
            if diff is not None:
                return diff
        return None
    return None if _scalar_equal(expected, actual) else (path, expected, actual)


def describe(expected: Any, actual: Any, target: Any, path: str = "$") -> str:
    diff = first_difference(expected, actual, target, path)
    if diff is None:
        return "no difference"
    where, exp, act = diff
    exp_text = "position absent" if exp is MISSING else repr(exp)
    act_text = "position absent" if act is MISSING else repr(act)
    return f"{where}: expected {exp_text}, got {act_text}"
