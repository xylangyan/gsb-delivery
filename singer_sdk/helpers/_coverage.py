"""Coverage-aware state handoffs across partitioning configuration changes.

A tap can change how a stream is partitioned without discarding the evidence
collected by the previous layout.  A :class:`CoverageReceipt` records what one
legacy partition actually proved:

* the key range the source query fully scanned,
* which categories were fully or only partially obtained,
* the keys that are known to have landed at a boundary value shared by more
  records, and
* the new partitions the evidence can be handed off to.

:class:`CoverageHandoff` combines receipts into a takeover plan for each new
partition.  The plan has:

* a conservative main cursor value (``replication_key_value``), taken from the
  furthest scan boundary that has complete evidence,
* local residual ranges below that cursor for categories that lag behind, and
* key-level exclusions at a boundary value that was only partially written.

Legacy partition entries are never rewritten or deleted.  New partition entries
and planning data are additive, so switching back to the old grouping still
reads the original progress for each old partition.

Example:
    Legacy partitioning stored progress per country.  ``A`` scanned through
    ``18:00`` but only confirmed half of the contracts at that second; ``B``
    scanned through ``17:00``.  The new ``R1`` partition draws one contract
    category from ``A`` and another from ``B``.  Its plan resumes at ``18:00``
    (not ``17:00``), back-fills ``B``'s category from ``(17:00, 18:00)``, and
    excludes ``A``'s confirmed boundary keys from the ``18:00`` group.  If two
    of those keys later move to ``R2``, a :class:`ConfirmedKeyReceipt` keeps them
    confirmed there while marking the rest of their evidence as still needing a
    read.
"""

from __future__ import annotations

__lazy_modules__ = {
    "json",
    "singer_sdk.helpers._typing",
}

import json
import typing as t
from dataclasses import dataclass, field
from functools import cached_property

from singer_sdk.helpers._typing import to_json_compatible

if t.TYPE_CHECKING:
    from singer_sdk.helpers.types import Context

COVERAGE_STATE_KEY = "coverage"
COVERAGE_RECEIPTS_KEY = "receipts"
COVERAGE_KEY_RECEIPTS_KEY = "key_receipts"
COVERAGE_PARTITIONS_KEY = "partitions"
COVERAGE_PARTITION_STATE_KEY = "coverage"

REPLICATION_KEY = "replication_key"
REPLICATION_KEY_VALUE = "replication_key_value"
PARTITIONS_KEY = "partitions"
CONTEXT_KEY = "context"

SCAN_RANGES_MARKER = "scan_ranges"

_RESIDUAL_RANGES = "residual_ranges"
_CONFIRMED_KEYS = "confirmed_keys"
_BOUNDARY_COMPLETE = "boundary_complete"


def _json_value(value: t.Any) -> t.Any:  # noqa: ANN401
    """Convert a value into a JSON-compatible structure."""
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_value(item) for item in value]
    return to_json_compatible(value)


def _value_key(value: t.Any) -> str:  # noqa: ANN401
    """Return a deterministic, idempotent string key for a bookmark value."""
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (json.JSONDecodeError, TypeError):
            parsed = None
        if parsed is not None:
            canonical = json.dumps(
                parsed,
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            )
            if canonical == value:
                # Already a canonical key read back from state.
                return value
    return json.dumps(
        _json_value(value),
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def context_key(context: t.Mapping[str, t.Any]) -> str:
    """Return a deterministic, JSON-safe identity for a partition context."""
    return _value_key(dict(context))


def compare_values(left: t.Any, right: t.Any) -> int:  # noqa: ANN401
    """Compare two bookmark values, tolerating mixed JSON scalar types."""
    if left == right:
        return 0
    try:
        return -1 if left < right else 1
    except TypeError:
        left_text = str(to_json_compatible(left))
        right_text = str(to_json_compatible(right))
        return -1 if left_text < right_text else 1


def _maximum(values: t.Iterable[t.Any]) -> t.Any:  # noqa: ANN401
    result: t.Any | None = None
    for value in values:
        if value is None:
            continue
        result = value if result is None else (
            value if compare_values(value, result) > 0 else result
        )
    return result


def _minimum(values: t.Iterable[t.Any]) -> t.Any:  # noqa: ANN401
    result: t.Any | None = None
    for value in values:
        if value is None:
            continue
        result = value if result is None else (
            value if compare_values(value, result) < 0 else result
        )
    return result


def _scoped(
    scope: t.Mapping[str, t.Sequence[t.Any]],
    candidate: t.Mapping[str, t.Any] | None,
) -> bool:
    """Return True when a context/record satisfies every scope condition."""
    if not scope:
        return True
    if candidate is None:
        return False
    for key, allowed in scope.items():
        if key not in candidate or candidate[key] not in allowed:
            return False
    return True


@dataclass(frozen=True)
class ScanRange:
    """A range of replication-key values that was fully scanned.

    The lower bound is inclusive by default.  The upper bound is exclusive by
    default, matching the half-open ranges commonly returned by source queries.
    A missing bound is unbounded in that direction.
    """

    start: t.Any = None
    end: t.Any = None
    include_start: bool = True
    include_end: bool = False

    def contains(self, value: t.Any) -> bool:  # noqa: ANN401
        """Return True when ``value`` falls in this range."""
        if self.start is not None:
            comparison = compare_values(value, self.start)
            if comparison < 0 or (comparison == 0 and not self.include_start):
                return False
        if self.end is not None:
            comparison = compare_values(value, self.end)
            if comparison > 0 or (comparison == 0 and not self.include_end):
                return False
        return True

    def to_dict(self) -> dict[str, t.Any]:
        """Return a JSON-compatible representation."""
        return {
            "start": _json_value(self.start),
            "end": _json_value(self.end),
            "include_start": self.include_start,
            "include_end": self.include_end,
        }

    @classmethod
    def from_dict(cls, data: t.Mapping[str, t.Any]) -> ScanRange:
        """Build a range from its JSON representation."""
        return cls(
            start=data.get("start"),
            end=data.get("end"),
            include_start=bool(data.get("include_start", True)),
            include_end=bool(data.get("include_end", False)),
        )


@dataclass(frozen=True)
class CoverageReceipt:
    """Evidence produced by scanning one legacy partition.

    Attributes:
        source_context: The legacy partition context that produced the evidence.
        targets: New partition contexts this evidence can be handed off to.
        replication_key: The replication key compared by every range and value.
        watermark: The furthest observed replication key value.
        fully_scanned: Ranges the source query fully scanned.
        confirmed_keys: Original primary key values proven to have landed, keyed
            by their shared replication-key value.  These remain confirmed even if
            the record later moves to another new partition.
        boundary_complete: Whether every record at the furthest scanned boundary
            is known to have landed.  When false, ``confirmed_keys`` is the only
            safe subset and the rest of the boundary still needs a read.
        categories: Category names fully obtained by this scan.
        partial_categories: Category names only partially obtained.  They produce
            an explicit residual range from the scan boundary onward.
        scope: Optional mapping from context/record field names to the values this
            receipt covers, for example ``{"contract_type": ("annual",)}``.  The
            handoff preserves the scope on residual ranges so a SQL stream can
            push it down as a predicate.
    """

    source_context: Context = field(default_factory=dict)
    targets: tuple[Context, ...] = ()
    replication_key: str = ""
    watermark: t.Any = None
    fully_scanned: tuple[ScanRange, ...] = ()
    confirmed_keys: t.Mapping[t.Any, tuple[t.Any, ...]] = field(default_factory=dict)
    boundary_complete: bool = True
    categories: tuple[str, ...] = ()
    partial_categories: tuple[str, ...] = ()
    scope: t.Mapping[str, tuple[t.Any, ...]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Normalize mutable inputs into immutable, serializable values."""
        object.__setattr__(self, "source_context", dict(self.source_context))
        object.__setattr__(self, "targets", tuple(dict(t) for t in self.targets))
        object.__setattr__(
            self,
            "confirmed_keys",
            {
                _value_key(value): tuple(_json_value(key) for key in keys)
                for value, keys in self.confirmed_keys.items()
            },
        )
        object.__setattr__(self, "categories", tuple(self.categories))
        object.__setattr__(
            self,
            "partial_categories",
            tuple(self.partial_categories),
        )
        object.__setattr__(
            self,
            "scope",
            {
                str(key): tuple(_json_value(item) for item in values)
                for key, values in self.scope.items()
            },
        )

    @property
    def safe_end(self) -> t.Any:  # noqa: ANN401
        """Return the furthest value backed by a fully scanned range."""
        return _maximum(rng.end for rng in self.fully_scanned)

    @property
    def safe_end_inclusive(self) -> bool:
        """Return whether ``safe_end`` itself was fully scanned."""
        ends = [
            rng
            for rng in self.fully_scanned
            if rng.end is not None and rng.end == self.safe_end
        ]
        return bool(ends) and all(rng.include_end for rng in ends)

    @property
    def safe_start(self) -> t.Any:  # noqa: ANN401
        """Return the earliest lower bound of the fully scanned ranges."""
        return _minimum(rng.start for rng in self.fully_scanned)

    def covers_target(self, target: Context) -> bool:
        """Return True when this receipt applies to ``target``."""
        return any(dict(t) == dict(target) for t in self.targets)

    def confirmed_keys_at(self, value: t.Any) -> tuple[t.Any, ...]:  # noqa: ANN401
        """Return the original keys confirmed at a replication-key value."""
        return tuple(self.confirmed_keys.get(_value_key(value), ()))

    def residual_ranges(self) -> list[ResidualScanRange]:
        """Return the local scan work implied by this receipt on its own."""
        safe_end = self.safe_end
        scope = {key: list(values) for key, values in self.scope.items()}
        if safe_end is None:
            return [
                ResidualScanRange(
                    scope=scope,
                    categories=self.partial_categories or self.categories,
                    reason="no-complete-evidence",
                    source_context=self.source_context,
                ),
            ]

        if self.partial_categories:
            return [
                ResidualScanRange(
                    start=safe_end,
                    include_start=True,
                    scope=scope,
                    categories=self.partial_categories,
                    reason="partial-categories",
                    source_context=self.source_context,
                ),
            ]

        if self.safe_end_inclusive and self.boundary_complete:
            return [
                ResidualScanRange(
                    start=safe_end,
                    include_start=False,
                    scope=scope,
                    categories=self.categories,
                    reason="after-complete-boundary",
                    source_context=self.source_context,
                ),
            ]

        # The boundary value itself was only partially written.
        return [
            ResidualScanRange(
                start=safe_end,
                include_start=True,
                confirmed_keys=self.confirmed_keys_at(safe_end),
                scope=scope,
                categories=self.categories,
                reason="partial-boundary",
                source_context=self.source_context,
            ),
        ]

    def to_dict(self) -> dict[str, t.Any]:
        """Return a JSON-compatible representation."""
        return {
            "source_context": _json_value(dict(self.source_context)),
            "targets": [dict(target) for target in self.targets],
            "replication_key": self.replication_key,
            "watermark": _json_value(self.watermark),
            "fully_scanned": [rng.to_dict() for rng in self.fully_scanned],
            "confirmed_keys": _json_value(dict(self.confirmed_keys)),
            "boundary_complete": self.boundary_complete,
            "categories": list(self.categories),
            "partial_categories": list(self.partial_categories),
            "scope": _json_value(dict(self.scope)),
        }

    @classmethod
    def from_dict(cls, data: t.Mapping[str, t.Any]) -> CoverageReceipt:
        """Build a receipt from its JSON representation."""
        return cls(
            source_context=data.get("source_context") or {},
            targets=tuple(data.get("targets") or ()),
            replication_key=data.get("replication_key", ""),
            watermark=data.get("watermark"),
            fully_scanned=tuple(
                ScanRange.from_dict(rng) for rng in data.get("fully_scanned", [])
            ),
            confirmed_keys={
                value: tuple(keys)
                for value, keys in (data.get("confirmed_keys") or {}).items()
            },
            boundary_complete=bool(data.get("boundary_complete", True)),
            categories=tuple(data.get("categories") or ()),
            partial_categories=tuple(data.get("partial_categories") or ()),
            scope={
                key: tuple(values)
                for key, values in (data.get("scope") or {}).items()
            },
        )


@dataclass(frozen=True)
class ConfirmedKeyReceipt:
    """A key-level receipt that survives moving a record to another partition.

    The receipt points at the old source whose evidence proved the key landed.  Its
    replication-key value is the boundary that still needs a local scan for the new
    partition: the old evidence proves this key, but not every other record that
    shares the value.
    """

    key: t.Any
    replication_key_value: t.Any
    targets: tuple[Context, ...] = ()
    replication_key: str = ""
    source_context: Context = field(default_factory=dict)
    evidence: t.Mapping[str, t.Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Normalize mutable inputs into immutable, serializable values."""
        object.__setattr__(self, "key", _json_value(self.key))
        object.__setattr__(
            self,
            "replication_key_value",
            _json_value(self.replication_key_value),
        )
        object.__setattr__(self, "targets", tuple(dict(t) for t in self.targets))
        object.__setattr__(self, "source_context", dict(self.source_context))
        object.__setattr__(self, "evidence", _json_value(dict(self.evidence)))

    def covers_target(self, target: Context) -> bool:
        """Return True when this receipt applies to ``target``."""
        return any(dict(t) == dict(target) for t in self.targets)

    def to_dict(self) -> dict[str, t.Any]:
        """Return a JSON-compatible representation."""
        return {
            "key": _json_value(self.key),
            "replication_key_value": _json_value(self.replication_key_value),
            "targets": [dict(target) for target in self.targets],
            "replication_key": self.replication_key,
            "source_context": _json_value(dict(self.source_context)),
            "evidence": _json_value(dict(self.evidence)),
        }

    @classmethod
    def from_dict(cls, data: t.Mapping[str, t.Any]) -> ConfirmedKeyReceipt:
        """Build a key receipt from its JSON representation."""
        return cls(
            key=data.get("key"),
            replication_key_value=data.get("replication_key_value"),
            targets=tuple(data.get("targets") or ()),
            replication_key=data.get("replication_key", ""),
            source_context=data.get("source_context") or {},
            evidence=data.get("evidence") or {},
        )


@dataclass(frozen=True)
class ResidualScanRange:
    """A local range that still has to be scanned for one new partition."""

    start: t.Any = None
    end: t.Any = None
    include_start: bool = True
    include_end: bool = False
    scope: t.Mapping[str, t.Sequence[t.Any]] = field(default_factory=dict)
    confirmed_keys: tuple[t.Any, ...] = ()
    categories: tuple[str, ...] = ()
    reason: str = ""
    source_context: Context = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Normalize mutable inputs into immutable, serializable values."""
        object.__setattr__(
            self,
            "scope",
            {
                str(key): tuple(_json_value(item) for item in values)
                for key, values in self.scope.items()
            },
        )
        object.__setattr__(
            self,
            "confirmed_keys",
            tuple(_json_value(key) for key in self.confirmed_keys),
        )
        object.__setattr__(self, "categories", tuple(self.categories))
        object.__setattr__(self, "source_context", dict(self.source_context))

    def contains(self, value: t.Any) -> bool:  # noqa: ANN401
        """Return True when ``value`` falls in this range."""
        if self.start is not None:
            comparison = compare_values(value, self.start)
            if comparison < 0 or (comparison == 0 and not self.include_start):
                return False
        if self.end is not None:
            comparison = compare_values(value, self.end)
            if comparison > 0 or (comparison == 0 and not self.include_end):
                return False
        return True

    def matches(
        self,
        record: t.Mapping[str, t.Any],
        replication_key: str,
        primary_keys: t.Sequence[str] = (),
    ) -> bool:
        """Return True when a record still belongs in this residual range."""
        if not _scoped(self.scope, record):
            return False
        value = record.get(replication_key)
        if not self.contains(value):
            return False
        if value == self.start and self.include_start and self.confirmed_keys:
            return record_key(record, primary_keys) not in self.confirmed_keys
        return True

    def to_dict(self) -> dict[str, t.Any]:
        """Return a JSON-compatible representation."""
        return {
            "start": _json_value(self.start),
            "end": _json_value(self.end),
            "include_start": self.include_start,
            "include_end": self.include_end,
            "scope": _json_value(dict(self.scope)),
            "confirmed_keys": [_json_value(key) for key in self.confirmed_keys],
            "categories": list(self.categories),
            "reason": self.reason,
            "source_context": _json_value(dict(self.source_context)),
        }

    @classmethod
    def from_dict(cls, data: t.Mapping[str, t.Any]) -> ResidualScanRange:
        """Build a residual range from its JSON representation."""
        return cls(
            start=data.get("start"),
            end=data.get("end"),
            include_start=bool(data.get("include_start", True)),
            include_end=bool(data.get("include_end", False)),
            scope=data.get("scope") or {},
            confirmed_keys=tuple(data.get("confirmed_keys") or ()),
            categories=tuple(data.get("categories") or ()),
            reason=data.get("reason", ""),
            source_context=data.get("source_context") or {},
        )


@dataclass(frozen=True)
class PartitionCoverage:
    """The takeover state and remaining local scan work for one partition."""

    context: Context
    replication_key: str
    replication_key_value: t.Any = None
    boundary_complete: bool = True
    residual_ranges: tuple[ResidualScanRange, ...] = ()
    confirmed_keys: t.Mapping[t.Any, tuple[t.Any, ...]] = field(default_factory=dict)
    receipts: tuple[CoverageReceipt, ...] = ()
    key_receipts: tuple[ConfirmedKeyReceipt, ...] = ()

    def __post_init__(self) -> None:
        """Normalize mutable inputs into immutable, serializable values."""
        object.__setattr__(self, "context", dict(self.context))
        object.__setattr__(
            self,
            "confirmed_keys",
            {
                _value_key(value): tuple(_json_value(key) for key in keys)
                for value, keys in self.confirmed_keys.items()
            },
        )

    @property
    def is_complete(self) -> bool:
        """Return True when the handoff proves there is nothing left to scan."""
        return not self.residual_ranges

    def confirmed_keys_at(self, value: t.Any) -> tuple[t.Any, ...]:  # noqa: ANN401
        """Return the original key values confirmed at a boundary value."""
        return tuple(self.confirmed_keys.get(_value_key(value), ()))

    def residual_ranges_at(self, value: t.Any) -> list[ResidualScanRange]:  # noqa: ANN401
        """Return residual ranges that include a boundary value."""
        return [rng for rng in self.residual_ranges if rng.contains(value)]

    def contains(
        self,
        record: t.Mapping[str, t.Any],
        primary_keys: t.Sequence[str] = (),
    ) -> bool:
        """Return True when the record is within the partition's scan plan.

        A partition's plan is intentionally a union: the main cursor covers values
        at or above the furthest safe boundary (minus the proven keys at that exact
        boundary), and residual ranges separately cover lagging slices below it.
        """
        value = record.get(self.replication_key)
        if any(
            rng.matches(record, self.replication_key, primary_keys)
            for rng in self.residual_ranges
        ):
            return True
        if self.replication_key_value is None:
            return False
        if compare_values(value, self.replication_key_value) < 0:
            return False
        if (
            value == self.replication_key_value
            and not self.boundary_complete
            and record_key(record, primary_keys)
            in self.confirmed_keys_at(self.replication_key_value)
        ):
            return False
        return True

    def to_state(self) -> dict[str, t.Any]:
        """Return the partition entry stored in the stream state."""
        return {
            CONTEXT_KEY: dict(self.context),
            REPLICATION_KEY: self.replication_key,
            REPLICATION_KEY_VALUE: _json_value(self.replication_key_value),
            COVERAGE_PARTITION_STATE_KEY: {
                _BOUNDARY_COMPLETE: self.boundary_complete,
                _RESIDUAL_RANGES: [rng.to_dict() for rng in self.residual_ranges],
                _CONFIRMED_KEYS: _json_value(dict(self.confirmed_keys)),
            },
        }

    def to_dict(self) -> dict[str, t.Any]:
        """Return a JSON-compatible description of the plan."""
        return {
            "context": dict(self.context),
            "replication_key": self.replication_key,
            "replication_key_value": _json_value(self.replication_key_value),
            "boundary_complete": self.boundary_complete,
            "residual_ranges": [rng.to_dict() for rng in self.residual_ranges],
            "confirmed_keys": _json_value(dict(self.confirmed_keys)),
            "is_complete": self.is_complete,
        }


def record_key(
    record: t.Mapping[str, t.Any],
    primary_keys: t.Sequence[str],
) -> t.Any:  # noqa: ANN401
    """Return a record's key value, or a tuple for a composite key."""
    if not primary_keys:
        return None
    values = tuple(_json_value(record.get(key)) for key in primary_keys)
    return values[0] if len(values) == 1 else values


def _aggregate_confirmed_keys(
    receipts: t.Iterable[CoverageReceipt],
    key_receipts: t.Iterable[ConfirmedKeyReceipt],
) -> dict[str, tuple[t.Any, ...]]:
    result: dict[str, tuple[t.Any, ...]] = {}
    for receipt in receipts:
        for value, keys in receipt.confirmed_keys.items():
            existing = result.setdefault(value, ())
            result[value] = (*existing, *(k for k in keys if k not in existing))
    for key_receipt in key_receipts:
        value = _value_key(key_receipt.replication_key_value)
        existing = result.setdefault(value, ())
        if key_receipt.key not in existing:
            result[value] = (*existing, key_receipt.key)
    return result


def _backfill_range(
    receipt: CoverageReceipt,
    main_value: t.Any,  # noqa: ANN401
) -> ResidualScanRange | None:
    """Return the local range between a receipt's safe end and the main cursor."""
    if receipt.safe_end is None or main_value is None:
        return None
    if compare_values(receipt.safe_end, main_value) >= 0:
        return None

    is_partial_boundary = not receipt.safe_end_inclusive or (
        not receipt.boundary_complete
    )
    return ResidualScanRange(
        start=receipt.safe_end,
        end=main_value,
        include_start=is_partial_boundary,
        include_end=False,
        scope=dict(receipt.scope),
        confirmed_keys=(
            receipt.confirmed_keys_at(receipt.safe_end)
            if is_partial_boundary
            else ()
        ),
        categories=receipt.categories,
        reason="backfill",
        source_context=receipt.source_context,
    )


def _merge_ranges(
    ranges: t.Iterable[ResidualScanRange],
) -> list[ResidualScanRange]:
    """Drop duplicate ranges while preserving their scopes and exclusions."""
    merged: list[ResidualScanRange] = []
    for rng in ranges:
        duplicate = next(
            (
                existing
                for existing in merged
                if existing.start == rng.start
                and existing.end == rng.end
                and existing.include_start == rng.include_start
                and existing.include_end == rng.include_end
                and dict(existing.scope) == dict(rng.scope)
            ),
            None,
        )
        if duplicate is None:
            merged.append(rng)
            continue
        if rng.confirmed_keys:
            merged[merged.index(duplicate)] = ResidualScanRange(
                start=duplicate.start,
                end=duplicate.end,
                include_start=duplicate.include_start,
                include_end=duplicate.include_end,
                scope=duplicate.scope,
                confirmed_keys=(
                    *duplicate.confirmed_keys,
                    *(
                        key
                        for key in rng.confirmed_keys
                        if key not in duplicate.confirmed_keys
                    ),
                ),
                categories=tuple(
                    *duplicate.categories,
                    *(c for c in rng.categories if c not in duplicate.categories),
                ),
                reason=duplicate.reason,
                source_context=duplicate.source_context,
            )
    return merged


def _range_with_keys(
    rng: ResidualScanRange,
    confirmed_keys: t.Mapping[str, tuple[t.Any, ...]],
) -> ResidualScanRange:
    """Return a boundary range extended with every newly proven key."""
    if rng.start is None or not rng.include_start:
        return rng
    extra = confirmed_keys.get(_value_key(rng.start), ())
    if not extra or all(key in rng.confirmed_keys for key in extra):
        return rng
    return ResidualScanRange(
        start=rng.start,
        end=rng.end,
        include_start=rng.include_start,
        include_end=rng.include_end,
        scope=rng.scope,
        confirmed_keys=(
            *rng.confirmed_keys,
            *(key for key in extra if key not in rng.confirmed_keys),
        ),
        categories=rng.categories,
        reason=rng.reason,
        source_context=rng.source_context,
    )


def build_partition_coverage(
    target_context: Context,
    receipts: t.Iterable[CoverageReceipt],
    key_receipts: t.Iterable[ConfirmedKeyReceipt] = (),
) -> PartitionCoverage | None:
    """Build a takeover state for one new partition from matching evidence.

    Args:
        target_context: The new partition context.
        receipts: All available legacy receipts.
        key_receipts: All available key-level receipts.

    Returns:
        A :class:`PartitionCoverage`, or ``None`` when no evidence targets the
        partition.

    Raises:
        ValueError: If matching receipts use different replication keys.
    """
    target = dict(target_context)
    all_receipts = tuple(receipts)
    matched_receipts = tuple(r for r in all_receipts if r.covers_target(target))
    matched_keys = tuple(r for r in key_receipts if r.covers_target(target))
    if not matched_receipts and not matched_keys:
        return None

    # A moved key points back at the source that proved it landed.  That source's
    # evidence also bounds the local work for the key's new partition: values it
    # fully scanned below the boundary are done, and the remaining records at the
    # boundary still need a read.  Use that evidence as a basis even when the receipt
    # was originally declared for an older target layout.
    basis_receipts = list(matched_receipts)
    for key_receipt in matched_keys:
        for receipt in all_receipts:
            if receipt in basis_receipts:
                continue
            if dict(receipt.source_context) != dict(key_receipt.source_context):
                continue
            if receipt.safe_end is None:
                continue
            if (
                key_receipt.replication_key_value is not None
                and compare_values(
                    receipt.safe_end,
                    key_receipt.replication_key_value,
                )
                < 0
            ):
                continue
            if _scoped(receipt.scope, target):
                basis_receipts.append(receipt)

    replication_keys = {r.replication_key for r in basis_receipts} - {""}
    replication_keys.update(
        r.replication_key for r in matched_keys if r.replication_key
    )
    if len(replication_keys) > 1:
        msg = (
            "Coverage receipts for partition "
            f"{target!r} use multiple replication keys: {sorted(replication_keys)}."
        )
        raise ValueError(msg)
    replication_key = next(iter(replication_keys), "")

    main_value = _maximum(r.safe_end for r in basis_receipts)
    boundary_complete = True
    for receipt in basis_receipts:
        if receipt.safe_end is None:
            boundary_complete = False
            break
        if (
            main_value is not None
            and compare_values(receipt.safe_end, main_value) == 0
            and not receipt.boundary_complete
        ):
            boundary_complete = False

    ranges: list[ResidualScanRange] = []
    for receipt in basis_receipts:
        if receipt.safe_end is None:
            ranges.append(
                ResidualScanRange(
                    scope=dict(receipt.scope),
                    categories=receipt.partial_categories or receipt.categories,
                    reason="no-complete-evidence",
                    source_context=receipt.source_context,
                ),
            )
            continue
        if backfill := _backfill_range(receipt, main_value):
            ranges.append(backfill)
        for rng in receipt.residual_ranges():
            if rng.reason == "partial-categories":
                ranges.append(rng)
            elif rng.reason == "partial-boundary" and not backfill:
                ranges.append(rng)

    # Key receipts keep a moved key confirmed.  The shared value itself still
    # needs a local scan for the new partition because the old evidence proves only
    # these keys, not every record that shares the second.  When a basis receipt
    # already contributes a boundary range, its exclusions are extended with the
    # moved keys instead of emitting a second overlapping range.
    for key_receipt in matched_keys:
        value = key_receipt.replication_key_value
        if value is None:
            continue
        if main_value is None or compare_values(value, main_value) < 0:
            main_value = value
        group_already_ranged = any(
            rng.start == value and rng.include_start for rng in ranges
        )
        if not group_already_ranged:
            ranges.append(
                ResidualScanRange(
                    start=value,
                    include_start=True,
                    confirmed_keys=(key_receipt.key,),
                    reason="moved-key-boundary",
                    source_context=key_receipt.source_context,
                ),
            )

    confirmed_keys = _aggregate_confirmed_keys(basis_receipts, matched_keys)
    # Extend every boundary range at a moved key's value so the proven key is not
    # fetched again.
    ranges = [
        _range_with_keys(rng, confirmed_keys) for rng in ranges
    ]

    confirmed_keys = _aggregate_confirmed_keys(basis_receipts, matched_keys)

    if matched_keys and not matched_receipts:
        boundary_complete = False

    return PartitionCoverage(
        context=target,
        replication_key=replication_key,
        replication_key_value=main_value,
        boundary_complete=boundary_complete,
        residual_ranges=tuple(_merge_ranges(ranges)),
        confirmed_keys=confirmed_keys,
        receipts=tuple(basis_receipts),
        key_receipts=matched_keys,
    )


class CoverageHandoff:
    """A set of receipts and the new partition takeover states derived from them.

    :meth:`apply` writes the plans additively.  It never deletes or rewrites legacy
    partition entries.
    """

    def __init__(
        self,
        *,
        stream_name: str = "",
        receipts: t.Iterable[CoverageReceipt] = (),
        key_receipts: t.Iterable[ConfirmedKeyReceipt] = (),
        targets: t.Iterable[Context] | None = None,
    ) -> None:
        """Initialize the handoff.

        Args:
            stream_name: The stream whose state this handoff describes.
            receipts: Legacy coverage receipts.
            key_receipts: Key-level receipts, including moved-key evidence.
            targets: New partition contexts to plan.  When omitted, every target
                declared on a receipt or key receipt is planned.
        """
        self.stream_name = stream_name
        self.receipts: tuple[CoverageReceipt, ...] = tuple(receipts)
        self.key_receipts: tuple[ConfirmedKeyReceipt, ...] = tuple(key_receipts)
        if targets is None:
            collected: dict[str, Context] = {
                context_key(target): dict(target)
                for receipt in self.receipts
                for target in receipt.targets
            }
            collected.update(
                {
                    context_key(target): dict(target)
                    for receipt in self.key_receipts
                    for target in receipt.targets
                },
            )
            self.targets: tuple[Context, ...] = tuple(collected.values())
        else:
            self.targets = tuple(dict(target) for target in targets)

    @cached_property
    def partitions(self) -> dict[str, PartitionCoverage]:
        """Return takeover states keyed by canonical context identity."""
        result: dict[str, PartitionCoverage] = {}
        for target in self.targets:
            coverage = build_partition_coverage(
                target,
                self.receipts,
                self.key_receipts,
            )
            if coverage is not None:
                result[context_key(target)] = coverage
        return result

    def partition(self, context: Context) -> PartitionCoverage | None:
        """Return the takeover state for a target context, if present."""
        return self.partitions.get(context_key(context))

    def to_dict(self) -> dict[str, t.Any]:
        """Return a JSON-compatible representation of the whole handoff."""
        return {
            "stream_name": self.stream_name,
            "receipts": [receipt.to_dict() for receipt in self.receipts],
            "key_receipts": [receipt.to_dict() for receipt in self.key_receipts],
            "partitions": {
                key: coverage.to_dict()
                for key, coverage in self.partitions.items()
            },
        }

    def to_state(self) -> dict[str, t.Any]:
        """Return the coverage section to store on the stream state."""
        return {
            "replication_key": next(
                (
                    coverage.replication_key
                    for coverage in self.partitions.values()
                    if coverage.replication_key
                ),
                "",
            ),
            COVERAGE_RECEIPTS_KEY: [r.to_dict() for r in self.receipts],
            COVERAGE_KEY_RECEIPTS_KEY: [r.to_dict() for r in self.key_receipts],
            COVERAGE_PARTITIONS_KEY: {
                key: coverage.to_state()
                for key, coverage in self.partitions.items()
            },
        }

    def apply(
        self,
        stream_state: dict[str, t.Any],
        *,
        stream_name: str | None = None,
    ) -> CoverageHandoff:
        """Write takeover plans into a stream state dictionary.

        New partition entries are appended.  Existing entries (including the legacy
        partitions) are left byte-for-byte untouched so switching back to the old
        grouping still reads its original progress.

        Args:
            stream_state: The writable stream state dictionary (``bookmarks[name]``).
            stream_name: Optional stream name override.

        Returns:
            ``self``, so calls can be chained.

        Raises:
            ValueError: If a planned partition declares no replication key.
        """
        name = stream_name or self.stream_name
        partitions: list[dict[str, t.Any]] = stream_state.setdefault(
            PARTITIONS_KEY,
            [],
        )
        for coverage in self.partitions.values():
            if not coverage.replication_key:
                msg = (
                    f"Coverage handoff for stream {name!r} has a target partition "
                    f"without a replication key: {coverage.context!r}"
                )
                raise ValueError(msg)
            if _find_partition(partitions, coverage.context) is None:
                partitions.append(coverage.to_state())

        section = stream_state.setdefault(COVERAGE_STATE_KEY, {})
        section.update(self.to_state())
        return self

    @classmethod
    def from_state(
        cls,
        stream_state: t.Mapping[str, t.Any],
        *,
        stream_name: str = "",
    ) -> CoverageHandoff:
        """Rebuild a handoff from a stream's ``coverage`` state section."""
        section = stream_state.get(COVERAGE_STATE_KEY) or {}
        return cls(
            stream_name=stream_name,
            receipts=(
                CoverageReceipt.from_dict(receipt)
                for receipt in section.get(COVERAGE_RECEIPTS_KEY, [])
            ),
            key_receipts=(
                ConfirmedKeyReceipt.from_dict(receipt)
                for receipt in section.get(COVERAGE_KEY_RECEIPTS_KEY, [])
            ),
            targets=tuple(
                entry.get(CONTEXT_KEY, {})
                for entry in (section.get(COVERAGE_PARTITIONS_KEY) or {}).values()
                if isinstance(entry, dict) and CONTEXT_KEY in entry
            ),
        )

    def add_receipt(self, receipt: CoverageReceipt) -> CoverageHandoff:
        """Return a copy with an additional legacy receipt."""
        return CoverageHandoff(
            stream_name=self.stream_name,
            receipts=(*self.receipts, receipt),
            key_receipts=self.key_receipts,
            targets=self.targets or None,
        )

    def add_confirmed_keys(
        self,
        *,
        target: Context,
        replication_key_value: t.Any,  # noqa: ANN401
        keys: t.Iterable[t.Any],
        source_context: Context | None = None,
        evidence: t.Mapping[str, t.Any] | None = None,
    ) -> CoverageHandoff:
        """Return a copy with extra key-level evidence for a target partition."""
        new_receipts = tuple(
            ConfirmedKeyReceipt(
                key=key,
                replication_key_value=replication_key_value,
                targets=(dict(target),),
                source_context=dict(source_context or {}),
                evidence=dict(evidence or {}),
            )
            for key in keys
        )
        return CoverageHandoff(
            stream_name=self.stream_name,
            receipts=self.receipts,
            key_receipts=(*self.key_receipts, *new_receipts),
            targets=self.targets or None,
        )

    def record_same_second_progress(
        self,
        *,
        target: Context,
        replication_key_value: t.Any,  # noqa: ANN401
        keys: t.Iterable[t.Any],
        boundary_complete: bool = False,
        source_context: Context | None = None,
    ) -> CoverageHandoff:
        """Record progress inside a shared boundary value for a target.

        This updates evidence only.  It never writes an extra bookmark value for
        every record in the interval.  When ``boundary_complete`` is true the
        boundary moves into the complete range for the target.

        Args:
            target: The new partition context.
            replication_key_value: The shared boundary value.
            keys: Original key values proven to have landed.
            boundary_complete: Whether every record at the boundary is now known.
            source_context: The legacy source that produced the evidence.

        Returns:
            A copy of the handoff with the new evidence.
        """
        updated = self
        for key in keys:
            updated = updated.add_confirmed_keys(
                target=target,
                replication_key_value=replication_key_value,
                keys=[key],
                source_context=source_context,
            )
        if boundary_complete:
            existing = [
                receipt
                for receipt in updated.receipts
                if receipt.covers_target(target)
            ]
            scope = dict(existing[0].scope) if existing else {}
            categories = tuple(existing[0].categories) if existing else ()
            replication_key = existing[0].replication_key if existing else ""
            receipt = CoverageReceipt(
                source_context=dict(source_context or {}),
                targets=(dict(target),),
                replication_key=replication_key,
                watermark=replication_key_value,
                fully_scanned=(
                    ScanRange(
                        start=_minimum(
                            r.safe_start for r in existing if r.safe_end is not None
                        ),
                        end=replication_key_value,
                        include_end=True,
                    ),
                ),
                confirmed_keys={replication_key_value: tuple(keys)},
                boundary_complete=True,
                categories=categories,
                scope=scope,
            )
            updated = updated.add_receipt(receipt)
        return updated

    def as_partition_state(
        self,
        context: Context,
    ) -> dict[str, t.Any] | None:
        """Return the takeover state for one partition, if it has evidence."""
        coverage = self.partition(context)
        return None if coverage is None else coverage.to_state()


def _find_partition(
    partitions: t.Sequence[dict[str, t.Any]],
    context: Context,
) -> dict[str, t.Any] | None:
    for entry in partitions:
        if dict(entry.get(CONTEXT_KEY, {})) == dict(context):
            return entry
    return None


def _partition_from_entry(entry: dict[str, t.Any]) -> PartitionCoverage:
    section = entry.get(COVERAGE_PARTITION_STATE_KEY) or {}
    return PartitionCoverage(
        context=dict(entry.get(CONTEXT_KEY, {})),
        replication_key=entry.get(REPLICATION_KEY, ""),
        replication_key_value=entry.get(REPLICATION_KEY_VALUE),
        boundary_complete=bool(section.get(_BOUNDARY_COMPLETE, True)),
        residual_ranges=tuple(
            ResidualScanRange.from_dict(rng)
            for rng in section.get(_RESIDUAL_RANGES, [])
        ),
        confirmed_keys={
            value: tuple(keys)
            for value, keys in (section.get(_CONFIRMED_KEYS) or {}).items()
        },
    )


def read_partition_coverage(
    stream_state: t.Mapping[str, t.Any],
    context: Context,
) -> PartitionCoverage | None:
    """Read a partition's coverage plan from stored stream state.

    New-layout partitions keep their plan in the stream-level ``coverage`` section.
    If a new partition entry exists in ``partitions``, its plan is read from there.
    When a config change introduces a partition whose plan was never materialized,
    the plan is derived on demand from the stored receipts.  Legacy partitions
    without a plan return ``None``.
    """
    section = stream_state.get(COVERAGE_STATE_KEY) or {}
    entry = (section.get(COVERAGE_PARTITIONS_KEY) or {}).get(context_key(context))
    if entry is not None:
        return _partition_from_entry(entry)

    legacy = _find_partition(stream_state.get(PARTITIONS_KEY, []) or [], context)
    if legacy is not None and COVERAGE_PARTITION_STATE_KEY in legacy:
        return _partition_from_entry(legacy)

    if section.get(COVERAGE_RECEIPTS_KEY) or section.get(COVERAGE_KEY_RECEIPTS_KEY):
        receipts = (
            CoverageReceipt.from_dict(item)
            for item in section.get(COVERAGE_RECEIPTS_KEY, [])
        )
        key_receipts = (
            ConfirmedKeyReceipt.from_dict(item)
            for item in section.get(COVERAGE_KEY_RECEIPTS_KEY, [])
        )
        return build_partition_coverage(context, receipts, key_receipts)
    return None


def read_legacy_receipts(
    stream_state: t.Mapping[str, t.Any],
    source_context: Context,
) -> tuple[CoverageReceipt, ...]:
    """Read legacy receipts that originated from a particular partition."""
    section = stream_state.get(COVERAGE_STATE_KEY) or {}
    return tuple(
        receipt
        for receipt in (
            CoverageReceipt.from_dict(item)
            for item in section.get(COVERAGE_RECEIPTS_KEY, [])
        )
        if dict(receipt.source_context) == dict(source_context)
    )


def write_partition_coverage(
    stream_state: dict[str, t.Any],
    coverage: PartitionCoverage,
) -> dict[str, t.Any]:
    """Store a single partition coverage plan in a writable stream state."""
    section = stream_state.setdefault(COVERAGE_STATE_KEY, {})
    partitions = section.setdefault(COVERAGE_PARTITIONS_KEY, {})
    entry = coverage.to_state()
    partitions[context_key(coverage.context)] = entry
    return entry


def update_partition_coverage(
    stream_state: dict[str, t.Any],
    context: Context,
    *,
    replication_key_value: t.Any = None,  # noqa: ANN401
    boundary_complete: bool | None = None,
    confirmed_keys: t.Mapping[t.Any, t.Iterable[t.Any]] | None = None,
    residual_ranges: t.Iterable[ResidualScanRange] | None = None,
) -> PartitionCoverage | None:
    """Update a stored plan with additive runtime progress.

    Args:
        stream_state: The writable stream state dictionary.
        context: The partition context.
        replication_key_value: A new main cursor value, if known.
        boundary_complete: Whether the current boundary is fully confirmed.
        confirmed_keys: Additional proven key values, keyed by their boundary.
        residual_ranges: Replacement residual ranges, when consumed.

    Returns:
        The updated plan, or ``None`` when the partition has no plan.
    """
    coverage = read_partition_coverage(stream_state, context)
    if coverage is None:
        return None

    merged_keys = dict(coverage.confirmed_keys)
    for value, keys in (confirmed_keys or {}).items():
        value_key = _value_key(value)
        existing = merged_keys.setdefault(value_key, ())
        merged_keys[value_key] = (
            *existing,
            *(k for k in _json_value(list(keys)) if k not in existing),
        )

    updated = PartitionCoverage(
        context=coverage.context,
        replication_key=coverage.replication_key,
        replication_key_value=(
            coverage.replication_key_value
            if replication_key_value is None
            else replication_key_value
        ),
        boundary_complete=(
            coverage.boundary_complete
            if boundary_complete is None
            else boundary_complete
        ),
        residual_ranges=(
            coverage.residual_ranges
            if residual_ranges is None
            else tuple(residual_ranges)
        ),
        confirmed_keys=merged_keys,
        receipts=coverage.receipts,
        key_receipts=coverage.key_receipts,
    )
    write_partition_coverage(stream_state, updated)

    # Mirror into a new-layout partition entry, if one was materialized.
    legacy = _find_partition(stream_state.get(PARTITIONS_KEY, []) or [], context)
    if legacy is not None:
        merged_section = dict(legacy.get(COVERAGE_PARTITION_STATE_KEY) or {})
        merged_section[_BOUNDARY_COMPLETE] = updated.boundary_complete
        merged_section[_CONFIRMED_KEYS] = _json_value(dict(updated.confirmed_keys))
        merged_section[_RESIDUAL_RANGES] = [
            rng.to_dict() for rng in updated.residual_ranges
        ]
        legacy[COVERAGE_PARTITION_STATE_KEY] = merged_section
        if updated.replication_key_value is not None:
            legacy[REPLICATION_KEY_VALUE] = _json_value(
                updated.replication_key_value,
            )
    return updated


def record_runtime_key(
    stream_state: dict[str, t.Any],
    context: Context,
    *,
    replication_key_value: t.Any,  # noqa: ANN401
    key: t.Any,  # noqa: ANN401
) -> bool:
    """Record a proven key at a boundary value without creating a new bookmark.

    Args:
        stream_state: The writable stream state dictionary.
        context: The partition context.
        replication_key_value: The boundary value the key shares.
        key: The original primary key value that landed.

    Returns:
        True when a coverage plan was present and updated.
    """
    return (
        update_partition_coverage(
            stream_state,
            context,
            confirmed_keys={replication_key_value: (key,)},
        )
        is not None
    )


def read_scan_ranges(
    stream_state: t.Mapping[str, t.Any],
    context: Context,
) -> tuple[ResidualScanRange, ...]:
    """Read the local residual ranges for a context from stored state."""
    coverage = read_partition_coverage(stream_state, context)
    return () if coverage is None else coverage.residual_ranges


def build_handoff_from_logs(
    *,
    receipts: t.Iterable[t.Mapping[str, t.Any]] = (),
    key_receipts: t.Iterable[t.Mapping[str, t.Any]] = (),
    targets: t.Iterable[Context] | None = None,
) -> CoverageHandoff:
    """Build a handoff from receipt dictionaries extracted from legacy logs.

    This is a convenience wrapper for taps that recorded full-scan ranges, partial
    category coverage, and old-to-new region mappings in their logs.  Callers parse
    those logs into receipt dictionaries (the same shape produced by
    :meth:`CoverageReceipt.to_dict`) and receive a handoff ready to apply.

    Args:
        receipts: Legacy coverage receipt dictionaries.
        key_receipts: Key-level receipt dictionaries for moved keys.
        targets: New partition contexts to plan.  When omitted, targets declared
            on the receipts are used.

    Returns:
        A handoff that can be applied to a stream state.

    Raises:
        ValueError: If a receipt lacks a replication key.
    """
    handoff = CoverageHandoff(
        receipts=(CoverageReceipt.from_dict(entry) for entry in receipts),
        key_receipts=(
            ConfirmedKeyReceipt.from_dict(entry) for entry in key_receipts
        ),
        targets=targets,
    )
    for coverage in handoff.partitions.values():
        if not coverage.replication_key:
            msg = (
                "Coverage receipts must declare a replication key before a "
                f"handoff can be built for {coverage.context!r}."
            )
            raise ValueError(msg)
    return handoff


__all__ = [
    "COVERAGE_KEY_RECEIPTS_KEY",
    "COVERAGE_PARTITIONS_KEY",
    "COVERAGE_RECEIPTS_KEY",
    "COVERAGE_STATE_KEY",
    "ConfirmedKeyReceipt",
    "CoverageHandoff",
    "CoverageReceipt",
    "PartitionCoverage",
    "ResidualScanRange",
    "SCAN_RANGES_MARKER",
    "ScanRange",
    "build_handoff_from_logs",
    "build_partition_coverage",
    "compare_values",
    "context_key",
    "read_legacy_receipts",
    "read_partition_coverage",
    "read_scan_ranges",
    "record_key",
    "record_runtime_key",
    "update_partition_coverage",
    "write_partition_coverage",
]
