"""Wire-parameter helpers for GBIF facet paging.

pygbif serializes per-facet paging kwargs such as ``country_facetOffset`` by
replacing underscores with dots, so the parameter actually sent on the wire is
``country.facetOffset`` (see ``pygbif/occurrences/search.py``).  Page positions
must be read from those real request parameters -- never from the record paging
meta (``offset``/``limit``/``endOfRecords``) of a ``limit=0`` facet-only reply.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Iterable

_DOTTED_OFFSET = re.compile(r"^(?P<facet>.+)\.facetOffset$")
_DOTTED_LIMIT = re.compile(r"^(?P<facet>.+)\.facetLimit$")
_UNDERSCORE_OFFSET = re.compile(r"^(?P<facet>.+)_facetOffset$")
_UNDERSCORE_LIMIT = re.compile(r"^(?P<facet>.+)_facetLimit$")

GLOBAL_FACET_PAGING_KEYS = {"facetOffset", "facetLimit"}

# Parameters that describe the record paging / facet selection / client default
# rather than the facet *constraints* of the query population.
MECHANIC_PARAM_KEYS = {
    "limit",
    "offset",
    "facet",
    "checklistKey",
}

_FIELD_NAME_MAP = {
    "COUNTRY": "country",
    "PUBLISHING_COUNTRY": "publishingCountry",
    "BASIS_OF_RECORD": "basisOfRecord",
    "ESTABLISHMENT_MEANS": "establishmentMeans",
    "OCCURRENCE_STATUS": "occurrenceStatus",
    "CONTINENT": "continent",
    "YEAR": "year",
    "MONTH": "month",
}


def coerce_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def normalize_facet_name(field: str) -> str:
    """Normalize a GBIF facet field name to the camelCase query name."""
    if not isinstance(field, str):
        return str(field)
    if field in _FIELD_NAME_MAP:
        return _FIELD_NAME_MAP[field]
    if field.isupper() and "_" in field:
        parts = field.lower().split("_")
        return parts[0] + "".join(part.title() for part in parts[1:])
    return field


def normalize_facet_param(value: Any) -> list[str]:
    """Normalize the ``facet`` request parameter to a list of facet names."""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(item) for item in value]
    return [str(value)]


def is_facet_paging_key(key: str) -> bool:
    if key in GLOBAL_FACET_PAGING_KEYS:
        return True
    return any(
        pattern.match(key)
        for pattern in (_DOTTED_OFFSET, _DOTTED_LIMIT, _UNDERSCORE_OFFSET, _UNDERSCORE_LIMIT)
    )


def facet_wire_positions(params: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Return ``{facet: {offset, limit, offset_key, limit_key}}`` from real params.

    The offset/limit are taken from the per-facet wire keys
    (``<facet>.facetOffset`` as sent by pygbif, or the underscore kwarg form).
    A requested facet without an explicit offset defaults to page zero.
    """
    positions: dict[str, dict[str, Any]] = {}

    def entry(facet: str) -> dict[str, Any]:
        return positions.setdefault(
            facet,
            {"offset": None, "limit": None, "offset_key": None, "limit_key": None},
        )

    for key, value in (params or {}).items():
        for pattern, kind in (
            (_DOTTED_OFFSET, "offset"),
            (_UNDERSCORE_OFFSET, "offset"),
            (_DOTTED_LIMIT, "limit"),
            (_UNDERSCORE_LIMIT, "limit"),
        ):
            match = pattern.match(key)
            if match:
                facet = normalize_facet_name(match.group("facet"))
                slot = entry(facet)
                slot[kind] = coerce_int(value)
                slot[f"{kind}_key"] = key
                break
        else:
            if key in GLOBAL_FACET_PAGING_KEYS:
                kind = "offset" if key == "facetOffset" else "limit"
                for facet in normalize_facet_param((params or {}).get("facet")):
                    slot = entry(normalize_facet_name(facet))
                    if slot[kind] is None:
                        slot[kind] = coerce_int(value)
                        slot[f"{kind}_key"] = key

    for facet in normalize_facet_param((params or {}).get("facet")):
        slot = entry(normalize_facet_name(facet))
        if slot["offset"] is None:
            slot["offset"] = 0
            slot["offset_key"] = None
    return positions


def _normalize_constraint_value(value: Any) -> Any:
    if isinstance(value, (list, tuple, set)):
        return sorted(str(item) for item in value)
    if isinstance(value, bool):
        return "true" if value else "false"
    return value


def constraint_signature(params: dict[str, Any] | None) -> dict[str, Any]:
    """Extract the facet-constraint fingerprint of a request.

    Record paging (``limit``/``offset``), facet selection (``facet``), facet
    paging keys and the pygbif-injected ``checklistKey`` default are mechanics,
    not population constraints.  Everything else (filters such as
    ``datasetKey``/``country``/``basisOfRecord``/``q`` plus
    ``facetMincount``/``facetMultiselect``) defines the facet population.
    """
    signature: dict[str, Any] = {}
    for key, value in (params or {}).items():
        if key in MECHANIC_PARAM_KEYS or is_facet_paging_key(key):
            continue
        if value is None:
            continue
        signature[key] = _normalize_constraint_value(value)
    return signature


def signature_key(signature: dict[str, Any]) -> str:
    canonical = json.dumps(signature, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def signatures_match(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return {k: _normalize_constraint_value(v) for k, v in left.items()} == {
        k: _normalize_constraint_value(v) for k, v in right.items()
    }


def signature_diff(expected: dict[str, Any], actual: dict[str, Any]) -> list[str]:
    """Human-readable constraint differences (used to reject drifted packets)."""
    notes: list[str] = []
    expected_norm = {k: _normalize_constraint_value(v) for k, v in expected.items()}
    actual_norm = {k: _normalize_constraint_value(v) for k, v in actual.items()}
    for key in sorted(set(expected_norm) | set(actual_norm)):
        if key not in expected_norm:
            notes.append(f"新增筛选参数 {key}={actual_norm[key]!r}（原约束没有）")
        elif key not in actual_norm:
            notes.append(f"缺少原筛选参数 {key}={expected_norm[key]!r}")
        elif expected_norm[key] != actual_norm[key]:
            notes.append(
                f"筛选参数 {key} 不一致：原约束 {expected_norm[key]!r}，回包请求 {actual_norm[key]!r}"
            )
    return notes


def compress_intervals(indices: Iterable[int]) -> list[list[int]]:
    """Compress sorted integer positions into inclusive ``[start, end]`` intervals."""
    ordered = sorted({int(index) for index in indices})
    if not ordered:
        return []
    intervals: list[list[int]] = []
    start = previous = ordered[0]
    for index in ordered[1:]:
        if index == previous + 1:
            previous = index
            continue
        intervals.append([start, previous])
        start = previous = index
    intervals.append([start, previous])
    return intervals


def gap_intervals(domain_max: int, covered: Iterable[int], domain_min: int = 0) -> list[dict[str, Any]]:
    """Return uncovered index intervals inside ``[domain_min, domain_max]``."""
    covered_set = {int(index) for index in covered}
    missing = [index for index in range(domain_min, int(domain_max) + 1) if index not in covered_set]
    return [
        {"start": start, "end": end, "size": end - start + 1, "indices": list(range(start, end + 1))}
        for start, end in compress_intervals(missing)
    ]


def dotted_wire_params(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Mirror pygbif's ``re.sub("_", ".", key)`` transformation for extra kwargs.

    Used by the planner to preview the exact query string keys the real
    ``pygbif.occurrences.search`` will put on the wire.
    """
    wire: dict[str, Any] = {}
    for key, value in kwargs.items():
        if key.endswith("_facetOffset") or key.endswith("_facetLimit"):
            wire[key.replace("_", ".")] = value
        else:
            wire[key] = value
    return wire
