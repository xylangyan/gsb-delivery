"""Common code-table reconciliation for signed land-cover zones.

The land-cover map in question exists as a version that only carries the
original raster codes (原码). The migration signing table (迁码签表) maps most
codes to a single category but leaves a few codes pending between two candidate
categories. Teams extract per-zone original-code histograms with rasterstats'
native zonal intake (the cell-center rule, ``all_touched=False`` by default;
``all_touched=True`` is the opt-in touched-cell caliber). Masked cells and
NoData values are removed exactly as in :func:`rasterstats.zonal_stats` because
the histograms are produced by that same code path.

The goal is one *common* code table (共同码表): a single global mapping from
every original code to exactly one category, reused for every zone and every
map tile. A code may never map to two categories inside one table.

Only the category counts that have already been signed off for a zone
(已签计数) are hard constraints; unsigned ``(zone, category)`` pairs are merely
recomputed under each candidate table. The solver enumerates every complete
code table that reproduces all signed counts simultaneously. When several
tables remain feasible, ``extremes`` reports the minimum and maximum recomputed
count for a queried zone/category together with the *complete feasible tables*
that attain each end. Every witness table is legal in every other signed zone
by construction -- endpoints taken from different candidate tables are never
merged into one receipt (回执).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from itertools import product
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from rasterstats.io import DEFAULT_CHUNK_SIZE
from rasterstats.main import zonal_stats

__all__ = [
    "CodetableError",
    "InfeasibleCodeTableError",
    "CodeTable",
    "ZoneHistogram",
    "CountExtremes",
    "Reconciliation",
    "canon_code",
    "normalize_candidate_table",
    "coerce_histograms",
    "aggregate_category_counts",
    "collect_code_histograms",
    "merge_histograms",
    "reconcile_code_tables",
    "reconcile_zones",
    "validate_receipt",
    "write_receipt",
    "json_safe",
]

RECEIPT_SCHEMA = "rasterstats.codetable.receipt/v1"
DEFAULT_MAX_TABLES = 200_000

_CODE_FIELDS = ("code", "original_code", "original", "原码", "原始码")
_CANDIDATE_FIELDS = (
    "candidates",
    "categories",
    "candidate_categories",
    "map",
    "mapping",
    "候选",
    "候选类别",
    "可映类别",
)


class CodetableError(ValueError):
    """Base class for code-table reconciliation problems."""


class InfeasibleCodeTableError(CodetableError):
    """Raised when an extreme query is requested but no common table exists."""

    def __init__(self, message: str, conflicts: list[dict] | None = None):
        super().__init__(message)
        self.conflicts = conflicts or []


def canon_code(code: Any) -> Any:
    """Normalize original-code keys across rasterstats, signing tables and JSON.

    Integer rasters yield Python ``int`` keys already; floating class rasters
    such as ``1.0`` collapse to ``1``; JSON/CSV signing tables carry string
    keys such as ``"7"`` which are the same raster code as ``7``. Numeric
    labels are therefore canonicalized to ``int`` (integral floats and
    digit-only strings included). Non-numeric codes are returned unchanged.
    """
    if isinstance(code, bool):
        return code
    if isinstance(code, float):
        return int(code) if code.is_integer() else code
    if isinstance(code, str):
        text = code.strip()
        if text.lstrip("+-").isdigit():
            return int(text)
        try:
            as_float = float(text)
        except ValueError:
            return code
        if as_float.is_integer():
            return int(as_float)
    return code


def json_safe(obj: Any) -> Any:
    """Recursively convert reconciliation objects into JSON-safe data."""
    if isinstance(obj, Mapping):
        return {str(key): json_safe(value) for key, value in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [json_safe(value) for value in obj]
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    return str(obj)


class CodeTable:
    """An immutable, complete common code table.

    A code table assigns exactly one category to every original code. The same
    :class:`CodeTable` is shared by all zones and map tiles during a
    reconciliation run.
    """

    __slots__ = ("_mapping", "_signature")

    def __init__(self, mapping: Mapping[Any, Any] | Iterable[tuple[Any, Any]]):
        if isinstance(mapping, Mapping):
            items = mapping.items()
        else:
            items = mapping
        frozen = {canon_code(code): category for code, category in items}
        self._mapping = dict(frozen)
        self._signature = tuple(
            sorted(self._mapping.items(), key=lambda item: str(item[0]))
        )

    def __getitem__(self, code: Any) -> Any:
        return self._mapping[canon_code(code)]

    def get(self, code: Any, default: Any = None) -> Any:
        return self._mapping.get(canon_code(code), default)

    def __contains__(self, code: Any) -> bool:
        return canon_code(code) in self._mapping

    def __iter__(self):
        return iter(self._mapping)

    def __len__(self) -> int:
        return len(self._mapping)

    def keys(self):
        return self._mapping.keys()

    def values(self):
        return self._mapping.values()

    def items(self):
        return self._mapping.items()

    def to_dict(self) -> dict[Any, Any]:
        """Return a plain ``{original code: category}`` copy with typed keys."""
        return dict(self._mapping)

    def to_json_dict(self) -> dict[str, Any]:
        """Return a JSON-object-ready copy (all keys stringified)."""
        return {str(code): category for code, category in self._mapping.items()}

    def signature(self) -> tuple[tuple[Any, Any], ...]:
        """Stable, hashable identity used for dedup and witness comparison."""
        return self._signature

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, CodeTable):
            return self._signature == other._signature
        if isinstance(other, Mapping):
            other_mapping = {canon_code(code): category for code, category in other.items()}
            return self._mapping == other_mapping
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self._signature)

    def __repr__(self) -> str:
        return f"CodeTable({self._mapping!r})"


@dataclass(frozen=True)
class ZoneHistogram:
    """Original-code histogram for one zone, straight from rasterstats."""

    zone_id: Any
    counts: dict[Any, int]
    all_touched: bool = False
    intake: str = "rasterstats.zonal_stats(categorical=True)"


@dataclass(frozen=True)
class CountExtremes:
    """Min/max recomputed count for one zone/category over feasible tables.

    ``min_tables`` and ``max_tables`` are complete, globally feasible code
    tables that actually attain the corresponding endpoint. The two ends may
    be witnessed by different tables; that is why each end carries its own
    witnesses instead of one merged table.
    """

    zone_id: Any
    category: Any
    minimum: int
    maximum: int
    min_tables: tuple[CodeTable, ...]
    max_tables: tuple[CodeTable, ...]

    @property
    def spread(self) -> int:
        return self.maximum - self.minimum


def _is_scalar_label(value: Any) -> bool:
    return not isinstance(value, (list, tuple, set, frozenset, Mapping))


def _row_code(row: Mapping[str, Any]) -> Any:
    for field in _CODE_FIELDS:
        if field in row:
            return canon_code(row[field])
    raise CodetableError(
        f"signing-table row {row!r} has no code field; expected one of {_CODE_FIELDS}"
    )


def _row_candidates(row: Mapping[str, Any]) -> tuple[Any, ...]:
    for field in _CANDIDATE_FIELDS:
        if field in row:
            value = row[field]
            if _is_scalar_label(value):
                return (value,)
            return tuple(value)
    raise CodetableError(
        f"signing-table row {row!r} has no candidate field; expected one of {_CANDIDATE_FIELDS}"
    )


def normalize_candidate_table(
    candidate_table: Mapping[Any, Any] | Iterable[Any] | None,
) -> dict[Any, tuple[Any, ...]]:
    """Normalize the 迁码签表 to ``{original code: (candidate category, ...)}``.

    Accepted forms:

    * ``{7: "草"}`` -- a fixed one-to-one migration;
    * ``{7: ["草", "水"]}`` -- a pending code with two candidate categories;
    * rows such as ``[{"code": 7, "candidates": ["草", "水"]}]`` (Chinese
      field aliases ``原码``/``候选类别`` are accepted too).

    Candidate order is preserved and duplicates removed.
    """
    if candidate_table is None:
        return {}

    normalized: dict[Any, tuple[Any, ...]] = {}

    def add(code: Any, choices: Iterable[Any]) -> None:
        code = canon_code(code)
        choices = tuple(choices)
        if not choices:
            raise CodetableError(f"candidate list for code {code!r} is empty")
        unique: list[Any] = []
        seen: set[Any] = set()
        for choice in choices:
            if choice not in seen:
                seen.add(choice)
                unique.append(choice)
        if code in normalized and normalized[code] != tuple(unique):
            raise CodetableError(f"conflicting candidate definitions for code {code!r}")
        normalized[code] = tuple(unique)

    if isinstance(candidate_table, Mapping):
        for code, value in candidate_table.items():
            if _is_scalar_label(value):
                add(code, (value,))
            else:
                add(code, value)
        return normalized

    if isinstance(candidate_table, Iterable):
        for row in candidate_table:
            if isinstance(row, Mapping):
                add(_row_code(row), _row_candidates(row))
            elif isinstance(row, (tuple, list)) and len(row) == 2:
                code, choices = row
                add(code, (choices,) if _is_scalar_label(choices) else choices)
            else:
                raise CodetableError(
                    "candidate table rows must be mappings or (code, candidates) pairs"
                )
        return normalized

    raise TypeError("candidate_table must be a mapping, iterable of rows, or None")


def coerce_histograms(
    histograms: Sequence[ZoneHistogram] | Mapping[Any, Mapping[Any, int]],
) -> dict[Any, dict[Any, int]]:
    """Normalize zone evidence to ``{zone_id: {original_code: count}}``."""
    result: dict[Any, dict[Any, int]] = {}
    if isinstance(histograms, Mapping):
        for zone_id, counts in histograms.items():
            if isinstance(counts, ZoneHistogram):
                counts = counts.counts
            result[zone_id] = {
                canon_code(code): int(count) for code, count in dict(counts).items()
            }
        return result

    for item in histograms:
        if isinstance(item, ZoneHistogram):
            zone_id = item.zone_id
            counts = item.counts
        elif isinstance(item, Mapping) and "zone_id" in item and "counts" in item:
            zone_id = item["zone_id"]
            counts = item["counts"]
        else:
            raise CodetableError(
                "histograms must be ZoneHistogram objects or {zone_id: {code: count}}"
            )
        result[zone_id] = {canon_code(code): int(count) for code, count in counts.items()}
    return result


def coerce_signed_counts(
    signed_counts: Mapping[Any, Mapping[Any, int]],
) -> dict[Any, dict[Any, int]]:
    """Normalize signed counts to ``{zone_id: {category: signed_count}}``."""
    if signed_counts is None:
        return {}
    result: dict[Any, dict[Any, int]] = {}
    for zone_id, counts in signed_counts.items():
        result[zone_id] = {
            category: int(count) for category, count in dict(counts).items()
        }
    return result


def merge_histograms(
    *histogram_maps: Mapping[Any, Mapping[Any, int] | Sequence[ZoneHistogram]],
) -> dict[Any, dict[Any, int]]:
    """Merge per-zone original-code histograms read from several map tiles.

    A zone may be covered by multiple tiles of the code-only map version;
    each tile's rasterstats histogram is merged into one zone evidence map by
    summing counts for the same ``(zone, original code)``. The resulting map is
    the single evidence object fed to :func:`reconcile_code_tables`, so the
    same common code table is used regardless of how many tiles were read.
    Tile coverage overlaps must be handled at the intake (or the overlapping
    tile reads must be de-duplicated) before merging, exactly as in ordinary
    zonal extraction.
    """
    merged: dict[Any, dict[Any, int]] = {}
    for histogram_map in histogram_maps:
        for zone_id, counts in coerce_histograms(histogram_map).items():
            target = merged.setdefault(zone_id, {})
            for code, count in counts.items():
                target[code] = target.get(code, 0) + count
    return merged


def _table_lookup(table: Any, code: Any) -> Any:
    if isinstance(table, CodeTable):
        return table.get(code, code)
    mapping = dict(table)
    key = canon_code(code)
    if key in mapping:
        return mapping[key]
    if code in mapping:
        return mapping[code]
    return code


def aggregate_category_counts(
    code_counts: Mapping[Any, int], table: CodeTable | Mapping[Any, Any]
) -> dict[Any, int]:
    """Recompute category counts for one zone under one complete code table.

    Codes absent from the table keep their own value as the category label,
    matching :func:`rasterstats.utils.remap_categories` fallback behavior.
    Counts are summed (multiple original codes may map to one category).
    """
    totals: dict[Any, int] = {}
    for code, count in code_counts.items():
        category = _table_lookup(table, code)
        totals[category] = totals.get(category, 0) + int(count)
    return totals


def _resolve_zone_ids(
    vectors: Any, zone_ids: Sequence[Any] | None, n_features: int
) -> list[Any]:
    if zone_ids is not None:
        ids = list(zone_ids)
        if len(ids) != n_features:
            raise CodetableError(
                f"zone_ids has {len(ids)} entries but rasterstats returned {n_features} zones"
            )
        return ids

    try:
        from rasterstats.io import read_features

        features = list(read_features(vectors))
    except Exception:
        features = []

    ids: list[Any] = []
    for index, feature in enumerate(features[:n_features]):
        props = feature.get("properties", {}) if isinstance(feature, Mapping) else {}
        zone_id = None
        for field in ("zone_id", "zone", "id", "name", "区", "区名"):
            if field in props and props[field] is not None:
                zone_id = props[field]
                break
        ids.append(zone_id if zone_id is not None else f"zone-{index}")
    while len(ids) < n_features:
        ids.append(f"zone-{len(ids)}")
    return ids


def collect_code_histograms(
    vectors: Any,
    raster: Any,
    *,
    zone_ids: Sequence[Any] | None = None,
    all_touched: bool = False,
    layer: int | str = 0,
    band: int = 1,
    nodata: float | None = None,
    affine: Any = None,
    engine: str | None = None,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> list[ZoneHistogram]:
    """Read per-zone original-code histograms through rasterstats itself.

    This is the evidence-collection step: it calls
    ``zonal_stats(..., categorical=True)`` with the team's native intake
    caliber and returns one :class:`ZoneHistogram` per feature. Masked cells
    and NoData are excluded inside rasterstats exactly as for ordinary
    categorical usage. The returned histograms are the reusable evidence for
    every later reconciliation stage -- the raster does not need to be
    re-read for each candidate-table experiment.
    """
    stats = zonal_stats(
        vectors,
        raster,
        layer=layer,
        band=band,
        nodata=nodata,
        affine=affine,
        categorical=True,
        all_touched=all_touched,
        engine=engine,
        chunk_size=chunk_size,
    )
    ids = _resolve_zone_ids(vectors, zone_ids, len(stats))
    return [
        ZoneHistogram(
            zone_id=zone_id,
            counts={canon_code(code): int(count) for code, count in stat.items()},
            all_touched=all_touched,
        )
        for zone_id, stat in zip(ids, stats)
    ]


def _signed_constraints_hold(
    counts_by_zone: Mapping[Any, Mapping[Any, int]],
    signed_counts: Mapping[Any, Mapping[Any, int]],
) -> bool:
    for zone_id, constraints in signed_counts.items():
        if zone_id not in counts_by_zone:
            raise CodetableError(
                f"signed zone {zone_id!r} has no original-code histogram evidence"
            )
        actual = counts_by_zone[zone_id]
        for category, expected in constraints.items():
            if actual.get(category, 0) != int(expected):
                return False
    return True


def diagnose_conflicts(
    histograms: Mapping[Any, Mapping[Any, int]],
    candidate_table: Mapping[Any, tuple[Any, ...]],
    signed_counts: Mapping[Any, Mapping[Any, int]],
    ordered_codes: Sequence[Any],
    choices: Sequence[tuple[Any, ...]],
) -> list[dict[str, Any]]:
    """Explain an infeasible common table zone by zone.

    For each signed zone, enumerate the tables that satisfy *that zone alone*
    and record which mapping each ambiguous code is forced to. Cross-zone
    contradictions (the same code forced to different categories by different
    zones) reproduce the "each zone is explainable on its own, but no common
    table works" situation.
    """
    diagnosis: list[dict[str, Any]] = []
    forced_by_zone: dict[Any, dict[Any, Any]] = {}

    for zone_id, constraints in signed_counts.items():
        zone_tables: list[CodeTable] = []
        for assignment in product(*choices):
            table = CodeTable(dict(zip(ordered_codes, assignment)))
            counts = aggregate_category_counts(histograms[zone_id], table)
            if all(
                counts.get(category, 0) == int(expected)
                for category, expected in constraints.items()
            ):
                zone_tables.append(table)

        forced: dict[Any, Any] = {}
        possible: dict[Any, list[Any]] = {}
        for code in ordered_codes:
            values = {table[code] for table in zone_tables}
            possible[code] = list(values)
            if len(values) == 1:
                forced[code] = next(iter(values))

        forced_by_zone[zone_id] = forced
        diagnosis.append(
            {
                "type": "zone_diagnosis",
                "zone": zone_id,
                "satisfiable_alone": bool(zone_tables),
                "n_tables_for_zone_alone": len(zone_tables),
                "forced_mappings": json_safe(forced),
                "possible_mappings": json_safe(possible),
            }
        )

    for code in ordered_codes:
        forcing = {
            zone_id: mappings[code]
            for zone_id, mappings in forced_by_zone.items()
            if code in mappings
        }
        if len(set(forcing.values())) > 1:
            diagnosis.append(
                {
                    "type": "mapping_conflict",
                    "code": code,
                    "mappings_by_zone": json_safe(forcing),
                    "detail": (
                        f"original code {code!r} is forced to different categories "
                        f"by different signed zones; no single common code table exists"
                    ),
                }
            )

    return diagnosis


@dataclass
class Reconciliation:
    """Result of enumerating common code tables against signed zones."""

    histograms: dict[Any, dict[Any, int]]
    candidate_table: dict[Any, tuple[Any, ...]]
    signed_counts: dict[Any, dict[Any, int]]
    tables: list[CodeTable]
    table_counts: list[dict[Any, dict[Any, int]]]
    status: str
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    caliber: dict[str, Any] = field(default_factory=dict)

    @property
    def unique_table(self) -> CodeTable | None:
        """The single feasible table when ``status == "unique"``."""
        return self.tables[0] if self.status == "unique" and self.tables else None

    def recomputed_counts(self, table: CodeTable, zone_id: Any) -> dict[Any, int]:
        if zone_id not in self.histograms:
            raise KeyError(f"unknown zone {zone_id!r}")
        return aggregate_category_counts(self.histograms[zone_id], table)

    def _values_for(self, zone_id: Any, category: Any) -> list[tuple[int, CodeTable]]:
        if zone_id not in self.histograms:
            raise KeyError(f"unknown zone {zone_id!r}")
        return [
            (counts_by_zone.get(zone_id, {}).get(category, 0), table)
            for table, counts_by_zone in zip(self.tables, self.table_counts)
        ]

    def extremes(self, zone_id: Any, category: Any) -> CountExtremes:
        """Min/max recomputed count for a zone/category over feasible tables."""
        if self.status == "infeasible" or not self.tables:
            raise InfeasibleCodeTableError(
                "no feasible common code table; inspect conflicts before querying extremes",
                self.conflicts,
            )
        values = self._values_for(zone_id, category)
        minimum = min(value for value, _ in values)
        maximum = max(value for value, _ in values)
        return CountExtremes(
            zone_id=zone_id,
            category=category,
            minimum=minimum,
            maximum=maximum,
            min_tables=tuple(table for value, table in values if value == minimum),
            max_tables=tuple(table for value, table in values if value == maximum),
        )

    def majority_by_table(self, zone_id: Any) -> list[dict[str, Any]]:
        """Majority category of a zone under each feasible table.

        Ties are reported explicitly; the winner uses deterministic
        (category-label) ordering only when counts tie.
        """
        if zone_id not in self.histograms:
            raise KeyError(f"unknown zone {zone_id!r}")
        rows: list[dict[str, Any]] = []
        for table, counts_by_zone in zip(self.tables, self.table_counts):
            counts = dict(counts_by_zone.get(zone_id, {}))
            if counts:
                top = max(counts.values())
                tied = sorted(
                    (category for category, count in counts.items() if count == top),
                    key=str,
                )
                majority = tied[0]
            else:
                tied = []
                majority = None
            rows.append(
                {
                    "table": table,
                    "counts": counts,
                    "majority": majority,
                    "tied_majorities": tied,
                }
            )
        return rows

    def majority_options(self, zone_id: Any) -> dict[Any, tuple[CodeTable, ...]]:
        """Map each possible majority category to the feasible tables producing it."""
        options: dict[Any, list[CodeTable]] = {}
        for row in self.majority_by_table(zone_id):
            options.setdefault(row["majority"], []).append(row["table"])
        return {category: tuple(tables) for category, tables in options.items()}

    def unresolved_codes(self) -> dict[Any, tuple[Any, ...]]:
        """Codes whose single global mapping still varies across feasible tables."""
        unresolved: dict[Any, set[Any]] = {}
        for table in self.tables:
            for code in self.candidate_table:
                unresolved.setdefault(code, set()).add(table[code])
        return {
            code: tuple(sorted(values, key=str))
            for code, values in unresolved.items()
            if len(values) > 1
        }

    def to_receipt(
        self,
        extreme_queries: Sequence[tuple[Any, Any]] | None = None,
        majority_zones: Sequence[Any] | None = None,
        *,
        title: str = "common code-table reconciliation receipt",
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build the JSON-safe 回执.

        ``extreme_queries`` is a list of ``(zone_id, category)`` pairs whose
        min/max endpoints and witness tables are embedded. Every endpoint is
        tied to complete feasible witness tables; the receipt never mixes
        endpoints from different tables.
        """
        receipt: dict[str, Any] = {
            "schema": RECEIPT_SCHEMA,
            "title": title,
            "status": self.status,
            "caliber": self.caliber or {
                "intake": "rasterstats.zonal_stats(categorical=True)",
                "all_touched": False,
            },
            "original_code_histograms": [
                {"zone": json_safe(zone_id), "counts": {str(code): int(count)
                                                          for code, count in hist.items()}}
                for zone_id, hist in self.histograms.items()
            ],
            "candidate_table": {
                str(code): [str(category) for category in choices]
                for code, choices in self.candidate_table.items()
            },
            "signed_counts": {
                str(zone_id): {str(category): int(count)
                               for category, count in constraints.items()}
                for zone_id, constraints in self.signed_counts.items()
            },
            "n_feasible_tables": len(self.tables),
            "feasible_tables": [table.to_json_dict() for table in self.tables],
            "unresolved_codes": {
                str(code): [str(category) for category in choices]
                for code, choices in self.unresolved_codes().items()
            },
            "extremes": [],
            "majority": [],
            "conflicts": json_safe(self.conflicts),
        }

        for zone_id, category in extreme_queries or []:
            extremes = self.extremes(zone_id, category)
            receipt["extremes"].append(
                {
                    "zone": str(zone_id),
                    "category": str(category),
                    "min": extremes.minimum,
                    "max": extremes.maximum,
                    "min_witness_tables": [
                        table.to_json_dict() for table in extremes.min_tables
                    ],
                    "max_witness_tables": [
                        table.to_json_dict() for table in extremes.max_tables
                    ],
                }
            )

        for zone_id in majority_zones or []:
            options = self.majority_options(zone_id)
            receipt["majority"].append(
                {
                    "zone": str(zone_id),
                    "options": [
                        {
                            "majority": str(category),
                            "tables": [table.to_json_dict() for table in tables],
                        }
                        for category, tables in sorted(
                            options.items(), key=lambda item: str(item[0])
                        )
                    ],
                }
            )

        if extra:
            receipt.update(json_safe(extra))

        receipt["self_check"] = {
            "valid": False,
            "errors": validate_receipt(receipt),
        }
        receipt["self_check"]["valid"] = not receipt["self_check"]["errors"]
        return receipt


def reconcile_code_tables(
    histograms: Sequence[ZoneHistogram] | Mapping[Any, Mapping[Any, int]],
    candidate_table: Mapping[Any, Any] | Iterable[Any] | None,
    signed_counts: Mapping[Any, Mapping[Any, int]] | None,
    *,
    max_tables: int = DEFAULT_MAX_TABLES,
    caliber: Mapping[str, Any] | None = None,
) -> Reconciliation:
    """Enumerate all common code tables reproducing every signed zone.

    Parameters
    ----------
    histograms:
        Per-zone original-code counts, as produced by
        :func:`collect_code_histograms` or plain ``{zone: {code: count}}``.
    candidate_table:
        The 迁码签表: ``{code: category}`` or ``{code: [candidates]}``.
    signed_counts:
        Already-signed category counts ``{zone: {category: count}}``. Only
        these pairs are hard constraints.
    max_tables:
        Safety cap on the Cartesian product of candidate choices. The task
        domain has only a few pending codes, each with two candidates.
    """
    hists = coerce_histograms(histograms)
    candidates = normalize_candidate_table(candidate_table)
    signed = coerce_signed_counts(signed_counts or {})

    missing_zones = [zone for zone in signed if zone not in hists]
    if missing_zones:
        raise CodetableError(
            f"signed zones without histogram evidence: {missing_zones!r}"
        )

    code_universe: set[Any] = set(candidates)
    for code_counts in hists.values():
        code_universe.update(code_counts)
    ordered_codes = sorted(code_universe, key=lambda code: (type(code).__name__, str(code)))
    choices = [tuple(candidates.get(code, (code,))) for code in ordered_codes]

    total_combinations = 1
    for choice in choices:
        total_combinations *= len(choice)
    if total_combinations > max_tables:
        raise CodetableError(
            f"candidate table expands to {total_combinations} code tables "
            f"(cap {max_tables}); reduce the pending codes or raise max_tables"
        )

    feasible_tables: list[CodeTable] = []
    table_counts: list[dict[Any, dict[Any, int]]] = []

    for assignment in product(*choices):
        table = CodeTable(dict(zip(ordered_codes, assignment)))
        counts_by_zone = {
            zone_id: aggregate_category_counts(code_counts, table)
            for zone_id, code_counts in hists.items()
        }
        if _signed_constraints_hold(counts_by_zone, signed):
            feasible_tables.append(table)
            table_counts.append(counts_by_zone)

    if feasible_tables:
        status = "unique" if len(feasible_tables) == 1 else "ambiguous"
        conflicts: list[dict[str, Any]] = []
    else:
        status = "infeasible"
        conflicts = diagnose_conflicts(hists, candidates, signed, ordered_codes, choices)

    return Reconciliation(
        histograms=hists,
        candidate_table=candidates,
        signed_counts=signed,
        tables=feasible_tables,
        table_counts=table_counts,
        status=status,
        conflicts=conflicts,
        caliber=dict(caliber) if caliber else {},
    )


def reconcile_zones(
    vectors: Any,
    raster: Any,
    candidate_table: Mapping[Any, Any] | Iterable[Any] | None,
    signed_counts: Mapping[Any, Mapping[Any, int]] | None,
    *,
    zone_ids: Sequence[Any] | None = None,
    all_touched: bool = False,
    **reconcile_kwargs: Any,
) -> Reconciliation:
    """Read histograms with rasterstats (native intake) then reconcile.

    Convenience one-call entry point; for staged experiments collect the
    histograms once with :func:`collect_code_histograms` and reuse them with
    :func:`reconcile_code_tables`.
    """
    histograms = collect_code_histograms(
        vectors, raster, zone_ids=zone_ids, all_touched=all_touched
    )
    caliber = {
        "intake": "rasterstats.zonal_stats(categorical=True)",
        "all_touched": bool(all_touched),
    }
    return reconcile_code_tables(
        histograms,
        candidate_table,
        signed_counts,
        caliber=caliber,
        **reconcile_kwargs,
    )


def validate_receipt(receipt: Mapping[str, Any]) -> list[str]:
    """Self-check a receipt for global legality and non-mixed extremes.

    Recomputes every feasible table from the embedded original-code
    histograms, verifies all signed constraints, and independently checks
    that every reported extreme and its witness tables agree with the full
    feasible set. Returns a list of error strings (empty means valid).
    """
    errors: list[str] = []

    histograms: dict[str, dict[str, int]] = {}
    for index, hist in enumerate(receipt.get("original_code_histograms", [])):
        zone = str(hist.get("zone", f"zone-{index}"))
        histograms[zone] = {str(code): int(count) for code, count in hist.get("counts", {}).items()}

    signed = {
        str(zone): {str(category): int(count) for category, count in constraints.items()}
        for zone, constraints in receipt.get("signed_counts", {}).items()
    }

    feasible = [dict(table) for table in receipt.get("feasible_tables", [])]
    status = receipt.get("status")
    if status in ("unique", "ambiguous") and not feasible:
        errors.append(f"status {status!r} but receipt lists no feasible tables")
    if status == "infeasible" and feasible:
        errors.append("status 'infeasible' but receipt lists feasible tables")

    for table_index, table in enumerate(feasible):
        table_id = f"feasible_tables[{table_index}]"
        for zone, code_counts in histograms.items():
            missing = [code for code in code_counts if code not in table]
            if missing:
                errors.append(f"{table_id} for zone {zone!r} lacks codes {missing}")
            recomputed: dict[str, int] = {}
            for code, count in code_counts.items():
                category = str(table.get(code, code))
                recomputed[category] = recomputed.get(category, 0) + count
            for category, expected in signed.get(zone, {}).items():
                actual = recomputed.get(category, 0)
                if actual != expected:
                    errors.append(
                        f"{table_id} fails signed constraint {zone}/{category}: "
                        f"recomputed {actual} != signed {expected}"
                    )

    for query_index, extreme in enumerate(receipt.get("extremes", [])):
        zone = str(extreme.get("zone"))
        category = str(extreme.get("category"))
        if zone not in histograms:
            errors.append(f"extremes[{query_index}] references unknown zone {zone!r}")
            continue

        def value_of(table: Mapping[str, Any]) -> int:
            total = 0
            for code, count in histograms[zone].items():
                if str(table.get(code, code)) == category:
                    total += count
            return total

        values = [value_of(table) for table in feasible]
        if values:
            if int(extreme.get("min", -1)) != min(values):
                errors.append(
                    f"extremes[{query_index}] {zone}/{category} min "
                    f"{extreme.get('min')} != global min {min(values)}"
                )
            if int(extreme.get("max", -1)) != max(values):
                errors.append(
                    f"extremes[{query_index}] {zone}/{category} max "
                    f"{extreme.get('max')} != global max {max(values)}"
                )

        for end_field, endpoint in (
            ("min_witness_tables", extreme.get("min")),
            ("max_witness_tables", extreme.get("max")),
        ):
            witnesses = extreme.get(end_field) or []
            expected_value = extreme.get(
                "min" if end_field == "min_witness_tables" else "max"
            )
            if not witnesses:
                errors.append(f"extremes[{query_index}] has no {end_field}")
            for witness_index, witness in enumerate(witnesses):
                if dict(witness) not in feasible:
                    errors.append(
                        f"extremes[{query_index}] {end_field}[{witness_index}] "
                        "is not one of the receipt's globally feasible tables"
                    )
                if expected_value is not None and value_of(witness) != int(expected_value):
                    errors.append(
                        f"extremes[{query_index}] {end_field}[{witness_index}] "
                        f"recomputes {value_of(witness)} for {zone}/{category}, "
                        f"not endpoint {expected_value}"
                    )

    return errors


def write_receipt(receipt: Mapping[str, Any], path: str | Path) -> Path:
    """Write a receipt as UTF-8 JSON (Chinese category labels stay readable)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return path
