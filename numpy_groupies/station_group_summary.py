"""Mergeable station-group product summaries with correction support.

The two inspection reports are fixed-width signed integer products (``int8``
and ``int16``).  A plain product is not a safe summary for later revocation:
an overflowed product and a product containing a zero both look like zero,
and a singleton ``-1`` has the same rendered value as an empty group that uses
``-1`` as its fill value.

The state kept for every group is therefore the commutative decomposition of a
power-of-two modular product:

* the number of occurrences;
* the number of exact zero factors;
* the total number of factors of two;
* the product of the odd parts modulo the accumulator width.

This state merges associatively, supports removing a known old value, and
keeps presence independent from the rendered report value.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Any, Mapping, Sequence, cast

import numpy as np
import numpy.typing as npt

from numpy_groupies.dtypes import resolve_output_dtype

FORMAT_VERSION = "numpy-groupies.station-summary/v1"
RECORD_FORMAT_VERSION = "numpy-groupies.station-group-record/v1"
DEFAULT_TABLE_SPECS: Mapping[str, tuple[int, int, int]] = {
    "int8": (8, 8, 8),
    "int16": (16, 16, 16),
}

GroupKey = int | str
CorrectionValue = int | Mapping[str, int]


class StationSummaryError(ValueError):
    """Base class for station summary and archive errors."""


class CorrectionError(StationSummaryError):
    """A correction cannot be applied to the current summary."""


class DuplicateCorrectionError(CorrectionError):
    """A correction key has already been applied."""


class VersionNotFoundError(StationSummaryError):
    """A requested issued version or group record does not exist."""


class GroupPresence(str, Enum):
    """Whether a group currently has at least one occurrence."""

    EMPTY = "empty"
    PRESENT = "present"


def signed_integer(value: int, bits: int) -> int:
    """Return ``value`` wrapped into the signed ``bits``-bit range."""

    if bits <= 0 or bits > 64:
        raise ValueError("integer width must be between 1 and 64 bits")
    modulus = 1 << bits
    residue = int(value) & (modulus - 1)
    sign_bit = 1 << (bits - 1)
    return residue - modulus if residue >= sign_bit else residue


def canonical_json(value: Any) -> str:
    """Encode a JSON-compatible value with stable key ordering."""

    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def group_sort_key(group: GroupKey) -> tuple[int, str]:
    return (0, str(group)) if isinstance(group, int) and not isinstance(group, bool) else (1, str(group))


@dataclass
class ProductState:
    """Compact reversible state for a power-of-two integer product.

    ``value_bits`` is the width of the source multipliers.  ``accumulator_bits``
    is the width at which multiplication wraps.  The ordinary inspection
    reports use equal widths; the NumPy-groupies default for narrow integer
    inputs uses a 64-bit signed accumulator.
    """

    value_bits: int = 16
    count: int = 0
    zero_count: int = 0
    two_power_sum: int = 0
    odd_product: int = 1
    accumulator_bits: int | None = None

    def __post_init__(self) -> None:
        if self.value_bits <= 0 or self.value_bits > 64:
            raise ValueError("value_bits must be between 1 and 64")
        if self.accumulator_bits is None:
            self.accumulator_bits = self.value_bits
        if self.accumulator_bits <= 0 or self.accumulator_bits > 64:
            raise ValueError("accumulator_bits must be between 1 and 64")
        self.odd_product %= self.modulus
        if self.count == 0:
            self.zero_count = 0
            self.two_power_sum = 0
            self.odd_product = 1

    @property
    def accumulator_width(self) -> int:
        assert self.accumulator_bits is not None
        return self.accumulator_bits

    @property
    def modulus(self) -> int:
        return 1 << self.accumulator_width

    @property
    def presence(self) -> GroupPresence:
        return GroupPresence.PRESENT if self.count > 0 else GroupPresence.EMPTY

    @property
    def is_empty(self) -> bool:
        return self.count == 0

    def clone(self) -> ProductState:
        return replace(self)

    def _factor_parts(self, value: int) -> tuple[bool, int, int]:
        signed_value = signed_integer(int(value), self.value_bits)
        residue = signed_value & (self.modulus - 1)
        if residue == 0:
            return True, 0, 1
        lowest_set_bit = residue & -residue
        shift = lowest_set_bit.bit_length() - 1
        odd_part = residue >> shift
        return False, shift, odd_part % self.modulus

    def add_value(self, value: int) -> None:
        """Fold one multiplier into this group state."""

        if self.count == 0:
            self.zero_count = 0
            self.two_power_sum = 0
            self.odd_product = 1
        is_zero, shift, odd_part = self._factor_parts(value)
        self.count += 1
        if is_zero:
            self.zero_count += 1
            return
        self.two_power_sum += shift
        self.odd_product = (self.odd_product * odd_part) % self.modulus

    def remove_value(self, value: int) -> None:
        """Remove one known multiplier using the correction ticket's old value."""

        if self.count <= 0:
            raise CorrectionError("cannot remove a value from an empty group state")
        is_zero, shift, odd_part = self._factor_parts(value)
        self.count -= 1
        if is_zero:
            if self.zero_count <= 0:
                raise CorrectionError("zero-factor count is inconsistent with the correction")
            self.zero_count -= 1
        else:
            if self.two_power_sum < shift:
                raise CorrectionError("two-power count is inconsistent with the correction")
            self.two_power_sum -= shift
            inverse_odd = pow(odd_part, -1, self.modulus)
            self.odd_product = (self.odd_product * inverse_odd) % self.modulus
        if self.count == 0:
            self.zero_count = 0
            self.two_power_sum = 0
            self.odd_product = 1

    def merge(self, other: ProductState) -> ProductState:
        """Return the state of two disjoint volumes or chunks."""

        if (self.value_bits, self.accumulator_bits) != (
            other.value_bits,
            other.accumulator_bits,
        ):
            raise StationSummaryError("cannot merge product states with different integer widths")
        if self.count == 0:
            return other.clone()
        if other.count == 0:
            return self.clone()
        return ProductState(
            value_bits=self.value_bits,
            accumulator_bits=self.accumulator_bits,
            count=self.count + other.count,
            zero_count=self.zero_count + other.zero_count,
            two_power_sum=self.two_power_sum + other.two_power_sum,
            odd_product=(self.odd_product * other.odd_product) % self.modulus,
        )

    def product_residue(self) -> int:
        """Return the modular product in ``[0, modulus)``."""

        if self.count == 0 or self.zero_count > 0:
            return 0
        width = self.accumulator_width
        capped_shift = min(self.two_power_sum, width)
        if capped_shift >= width:
            return 0
        return (self.odd_product << capped_shift) % self.modulus

    def signed_product(self) -> int:
        """Return the product as a signed accumulator-width integer."""

        return signed_integer(self.product_residue(), self.accumulator_width)

    def render_value(self, fill_value: int = 1) -> int:
        """Return the report cell, using ``fill_value`` only for an empty group."""

        if self.count == 0:
            return int(fill_value)
        return self.signed_product()

    def to_dict(self) -> dict[str, int]:
        return {
            "value_bits": self.value_bits,
            "accumulator_bits": self.accumulator_width,
            "count": self.count,
            "zero_count": self.zero_count,
            "two_power_sum": self.two_power_sum,
            "odd_product": self.odd_product,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ProductState:
        return cls(
            value_bits=int(data["value_bits"]),
            accumulator_bits=int(data.get("accumulator_bits", data["value_bits"])),
            count=int(data.get("count", 0)),
            zero_count=int(data.get("zero_count", 0)),
            two_power_sum=int(data.get("two_power_sum", 0)),
            odd_product=int(data.get("odd_product", 1)),
        )


def build_product_states(
    group_idx: npt.NDArray[np.integer] | Sequence[int],
    values: npt.NDArray[np.number] | Sequence[int] | int,
    *,
    value_bits: int,
    accumulator_bits: int | None = None,
    size: int | None = None,
) -> dict[GroupKey, ProductState]:
    """Build all group states with vectorized NumPy folding.

    The returned mapping has one entry for every label in ``range(size)``.
    The state size depends on the number of groups, not on ``len(values)``.
    """

    groups = np.asarray(group_idx)
    group_length = len(groups)
    if groups.ndim != 1 or not np.issubdtype(groups.dtype, np.integer):
        raise TypeError("group_idx must be a one-dimensional integer array")
    if isinstance(values, (int, np.integer)):
        value_array = np.full(groups.shape, int(values), dtype=np.int64)
    else:
        value_array = np.asarray(values)
        if value_array.ndim != 1 or len(value_array) != group_length:
            raise ValueError("values and group_idx must be one-dimensional and have equal length")

    accumulator_width = value_bits if accumulator_bits is None else accumulator_bits
    if not 1 <= value_bits <= 64 or not 1 <= accumulator_width <= 64:
        raise ValueError("integer widths must be between 1 and 64 bits")

    if size is None:
        if groups.size == 0:
            size = 0
        else:
            size = int(groups.max()) + 1
    size = int(size)
    if size < 0:
        raise ValueError("size must be non-negative")
    if groups.size and int(groups.min()) < 0:
        raise ValueError("group labels must be non-negative")
    if groups.size and size and int(groups.max()) >= size:
        raise ValueError("group labels must be smaller than size")

    source_dtype = np.dtype(f"int{value_bits}")
    source_values = value_array.astype(source_dtype, copy=False).astype(np.int64, copy=False)
    residue_mask = np.uint64((1 << accumulator_width) - 1)
    residue = source_values.astype(np.uint64) & residue_mask
    zero_mask = residue == 0

    trailing = np.full(residue.shape, accumulator_width, dtype=np.int64)
    unresolved = trailing == accumulator_width
    for shift in range(accumulator_width):
        bit_is_set = ((residue >> np.uint64(shift)) & np.uint64(1)) == 1
        first_set = unresolved & bit_is_set
        trailing[first_set] = shift
        unresolved = trailing == accumulator_width

    odd_parts = residue >> trailing.astype(np.uint64)
    odd_parts[zero_mask] = np.uint64(1)
    trailing[zero_mask] = 0
    accumulator_dtype = np.dtype(f"uint{accumulator_width}")
    odd_values = odd_parts.astype(accumulator_dtype, copy=False)
    odd_products: npt.NDArray[np.unsignedinteger] = np.ones(size, dtype=accumulator_dtype)
    group_labels = groups.astype(np.intp, copy=False)
    if group_labels.size:
        np.multiply.at(odd_products, group_labels, odd_values)

    counts = np.bincount(group_labels, minlength=size) if group_labels.size else np.zeros(size, dtype=np.int64)
    if zero_mask.any():
        zero_counts = np.bincount(group_labels[zero_mask], minlength=size)
    else:
        zero_counts = np.zeros(size, dtype=np.int64)
    two_power_sums: npt.NDArray[np.int64] = np.zeros(size, dtype=np.int64)
    if group_labels.size:
        np.add.at(two_power_sums, group_labels, trailing)

    states: dict[GroupKey, ProductState] = {}
    for group in range(size):
        states[group] = ProductState(
            value_bits=value_bits,
            accumulator_bits=accumulator_width,
            count=int(counts[group]),
            zero_count=int(zero_counts[group]),
            two_power_sum=int(two_power_sums[group]),
            odd_product=int(odd_products[group]),
        )
    return states


@dataclass
class ProductTableSummary:
    """One report width: a mapping from station group to product state."""

    name: str
    value_bits: int = 16
    groups: dict[GroupKey, ProductState] = field(default_factory=dict)
    accumulator_bits: int | None = None
    output_bits: int | None = None

    def __post_init__(self) -> None:
        if self.accumulator_bits is None:
            self.accumulator_bits = self.value_bits
        if self.output_bits is None:
            self.output_bits = self.accumulator_bits

    @property
    def accumulator_width(self) -> int:
        assert self.accumulator_bits is not None
        return self.accumulator_bits

    @property
    def output_width(self) -> int:
        assert self.output_bits is not None
        return self.output_bits

    def clone(self) -> ProductTableSummary:
        return ProductTableSummary(
            name=self.name,
            value_bits=self.value_bits,
            groups={key: state.clone() for key, state in self.groups.items()},
            accumulator_bits=self.accumulator_bits,
            output_bits=self.output_bits,
        )

    def state_for(self, group: GroupKey, *, create: bool = False) -> ProductState | None:
        state = self.groups.get(group)
        if state is None and create:
            state = ProductState(
                value_bits=self.value_bits,
                accumulator_bits=self.accumulator_bits,
            )
            self.groups[group] = state
        return state

    def merge(self, other: ProductTableSummary) -> ProductTableSummary:
        if (
            self.value_bits != other.value_bits
            or self.accumulator_bits != other.accumulator_bits
            or self.output_bits != other.output_bits
        ):
            raise StationSummaryError(f"cannot merge table {self.name!r} with a different dtype spec")
        for group, state in other.groups.items():
            current = self.groups.get(group)
            if current is None:
                self.groups[group] = state.clone()
            else:
                self.groups[group] = current.merge(state)
        return self

    def presence(self, group: GroupKey) -> GroupPresence:
        state = self.groups.get(group)
        return state.presence if state is not None else GroupPresence.EMPTY

    def render(
        self,
        *,
        fill_value: int = -1,
        group_ids: Sequence[GroupKey] | None = None,
        size: int | None = None,
        dtype: npt.DTypeLike | None = None,
    ) -> npt.NDArray[np.number] | dict[GroupKey, int]:
        if group_ids is None:
            if size is not None:
                keys: Sequence[GroupKey] = list(range(size))
            else:
                keys = sorted(self.groups, key=group_sort_key)
        else:
            keys = list(group_ids)

        values = [
            self.groups[group].render_value(fill_value) if group in self.groups else int(fill_value) for group in keys
        ]
        if all(isinstance(group, int) and not isinstance(group, bool) for group in keys):
            output_dtype = np.dtype(dtype) if dtype is not None else np.dtype(f"int{self.output_width}")
            return np.asarray(values, dtype=output_dtype)
        return dict(zip(keys, values, strict=True))

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "value_bits": self.value_bits,
            "accumulator_bits": self.accumulator_width,
            "output_bits": self.output_width,
            "groups": [{"group": group, "state": state.to_dict()} for group, state in self.groups.items()],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ProductTableSummary:
        table = cls(
            name=str(data["name"]),
            value_bits=int(data["value_bits"]),
            accumulator_bits=int(data.get("accumulator_bits", data["value_bits"])),
            output_bits=int(data.get("output_bits", data.get("accumulator_bits", data["value_bits"]))),
        )
        for entry in data.get("groups", []):
            table.groups[entry["group"]] = ProductState.from_dict(entry["state"])
        return table


@dataclass(frozen=True)
class Correction:
    """An approved revocation, replacement, or cross-group correction."""

    occurrence_id: str | int
    old_group: GroupKey
    old_value: CorrectionValue
    new_group: GroupKey | None = None
    new_value: CorrectionValue | None = None
    correction_id: str | int | None = None
    approval_id: str | int | None = None
    kind: str | None = None
    approved: bool = True
    metadata: Mapping[str, Any] | None = None

    @classmethod
    def revoke(
        cls,
        *,
        occurrence_id: str | int,
        old_group: GroupKey,
        old_value: CorrectionValue,
        correction_id: str | int | None = None,
        approval_id: str | int | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> Correction:
        return cls(
            occurrence_id=occurrence_id,
            old_group=old_group,
            old_value=old_value,
            correction_id=correction_id,
            approval_id=approval_id,
            kind="revoke",
            metadata=metadata,
        )

    @classmethod
    def replace(
        cls,
        *,
        occurrence_id: str | int,
        group: GroupKey,
        old_value: CorrectionValue,
        new_value: CorrectionValue,
        correction_id: str | int | None = None,
        approval_id: str | int | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> Correction:
        return cls(
            occurrence_id=occurrence_id,
            old_group=group,
            old_value=old_value,
            new_group=group,
            new_value=new_value,
            correction_id=correction_id,
            approval_id=approval_id,
            kind="replace",
            metadata=metadata,
        )

    @classmethod
    def move(
        cls,
        *,
        occurrence_id: str | int,
        old_group: GroupKey,
        new_group: GroupKey,
        old_value: CorrectionValue,
        new_value: CorrectionValue | None = None,
        correction_id: str | int | None = None,
        approval_id: str | int | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> Correction:
        return cls(
            occurrence_id=occurrence_id,
            old_group=old_group,
            old_value=old_value,
            new_group=new_group,
            new_value=new_value,
            correction_id=correction_id,
            approval_id=approval_id,
            kind="move",
            metadata=metadata,
        )

    @property
    def dedup_key(self) -> str:
        explicit = self.correction_id if self.correction_id is not None else self.approval_id
        if explicit is not None:
            return f"correction:{explicit}"
        fingerprint = canonical_json(
            {
                "occurrence_id": self.occurrence_id,
                "old_group": self.old_group,
                "old_value": self.old_value,
                "new_group": self.new_group,
                "new_value": self.new_value,
                "kind": self.operation_kind,
            }
        )
        return f"fingerprint:{sha256_text(fingerprint)}"

    @property
    def operation_kind(self) -> str:
        if self.kind is not None:
            return self.kind
        if self.new_group is None and self.new_value is None:
            return "revoke"
        if self.new_group is None:
            return "replace"
        return "move" if self.new_value is None else "cross_group_replace"

    @property
    def affected_groups(self) -> tuple[GroupKey, ...]:
        groups = [self.old_group]
        if self.new_group is not None and self.new_group != self.old_group:
            groups.append(self.new_group)
        return tuple(groups)

    def value_for_table(self, table_name: str, role: str) -> int:
        if role == "old":
            value = self.old_value
        elif self.new_value is not None:
            value = self.new_value
        else:
            value = self.old_value
        if isinstance(value, Mapping):
            if table_name not in value:
                raise CorrectionError(f"correction has no {role} value for table {table_name!r}")
            return int(value[table_name])
        return int(value)

    def to_dict(self) -> dict[str, Any]:
        return {
            "occurrence_id": self.occurrence_id,
            "old_group": self.old_group,
            "old_value": self.old_value,
            "new_group": self.new_group,
            "new_value": self.new_value,
            "correction_id": self.correction_id,
            "approval_id": self.approval_id,
            "kind": self.operation_kind,
            "approved": self.approved,
            "metadata": dict(self.metadata) if self.metadata is not None else None,
            "dedup_key": self.dedup_key,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Correction:
        return cls(
            occurrence_id=data["occurrence_id"],
            old_group=data["old_group"],
            old_value=data["old_value"],
            new_group=data.get("new_group"),
            new_value=data.get("new_value"),
            correction_id=data.get("correction_id"),
            approval_id=data.get("approval_id"),
            kind=data.get("kind"),
            approved=bool(data.get("approved", True)),
            metadata=data.get("metadata"),
        )


@dataclass(frozen=True)
class CorrectionResult:
    applied: bool
    dedup_key: str
    correction: Correction
    affected_groups: tuple[GroupKey, ...]
    reason: str | None = None


@dataclass
class StationReport:
    tables: dict[str, Any]
    presence: dict[str, dict[GroupKey, GroupPresence]]
    counts: dict[str, dict[GroupKey, int]]
    fill_value: int
    version_id: str | None = None


@dataclass
class StationSummary:
    """A version-independent mergeable summary containing both report widths."""

    tables: dict[str, ProductTableSummary] = field(default_factory=dict)
    correction_keys: set[str] = field(default_factory=set)
    corrections: dict[str, Correction] = field(default_factory=dict)
    volume_id: GroupKey | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def standard(cls, specs: Mapping[str, tuple[int, int, int]] | None = None) -> StationSummary:
        resolved_specs = dict(DEFAULT_TABLE_SPECS if specs is None else specs)
        tables = {
            name: ProductTableSummary(
                name=name,
                value_bits=value_bits,
                accumulator_bits=accumulator_bits,
                output_bits=output_bits,
            )
            for name, (value_bits, accumulator_bits, output_bits) in resolved_specs.items()
        }
        return cls(tables=tables)

    @classmethod
    def from_standard_columns(
        cls,
        group_idx: npt.NDArray[np.integer] | Sequence[int],
        values: npt.NDArray[np.number] | Sequence[int] | int,
        *,
        size: int | None = None,
    ) -> StationSummary:
        summary = cls.standard()
        for table_name, (value_bits, _accumulator_bits, _output_bits) in DEFAULT_TABLE_SPECS.items():
            summary.tables[table_name].groups = build_product_states(
                group_idx,
                values,
                value_bits=value_bits,
                accumulator_bits=value_bits,
                size=size,
            )
        return summary

    @classmethod
    def from_npg_product_columns(
        cls,
        group_idx: npt.NDArray[np.integer] | Sequence[int],
        values: npt.NDArray[np.number] | Sequence[int],
        *,
        size: int | None = None,
        dtype: npt.DTypeLike | None = None,
    ) -> StationSummary:
        """Build a state matching ``numpy_groupies.aggregate(..., func='prod')``.

        With ``dtype=None`` the package's normal product dtype resolution is
        used (narrow signed inputs accumulate in signed 64-bit).
        """

        value_array = np.asarray(values)
        if dtype is None:
            output_dtype = resolve_output_dtype(None, "prod", value_array.dtype, value_array.shape[0])
        else:
            output_dtype = np.dtype(dtype)
        if output_dtype.kind not in "iu":
            raise TypeError("product summary requires an integer output dtype")
        output_bits = output_dtype.itemsize * 8
        source_bits = value_array.dtype.itemsize * 8 if value_array.dtype.kind in "iu" else output_bits
        states = build_product_states(
            group_idx,
            value_array,
            value_bits=source_bits,
            accumulator_bits=output_bits,
            size=size,
        )
        table = ProductTableSummary(
            name="prod",
            value_bits=source_bits,
            accumulator_bits=output_bits,
            output_bits=output_bits,
            groups=states,
        )
        return cls(tables={"prod": table})

    def clone(self) -> StationSummary:
        return StationSummary(
            tables={name: table.clone() for name, table in self.tables.items()},
            correction_keys=set(self.correction_keys),
            corrections={key: replace(correction) for key, correction in self.corrections.items()},
            volume_id=self.volume_id,
            metadata=dict(self.metadata),
        )

    def merge(self, other: StationSummary) -> StationSummary:
        """Merge disjoint archived volumes in any arrival order."""

        for table_name, other_table in other.tables.items():
            current_table = self.tables.get(table_name)
            if current_table is None:
                self.tables[table_name] = other_table.clone()
            else:
                current_table.merge(other_table)
        for key, correction in other.corrections.items():
            existing = self.corrections.get(key)
            if existing is not None and existing != correction:
                raise StationSummaryError(f"conflicting correction payload for {key!r}")
            self.corrections[key] = correction
            self.correction_keys.add(key)
        self.correction_keys.update(other.correction_keys)
        if self.volume_id is None and other.volume_id is not None:
            self.volume_id = other.volume_id
        self.metadata.update({f"volume:{key}": value for key, value in other.metadata.items()})
        return self

    def merged_with(self, other: StationSummary) -> StationSummary:
        return self.clone().merge(other)

    def apply_correction(self, correction: Correction) -> CorrectionResult:
        key = correction.dedup_key
        if key in self.correction_keys:
            return CorrectionResult(
                applied=False,
                dedup_key=key,
                correction=correction,
                affected_groups=correction.affected_groups,
                reason="duplicate correction",
            )
        if not correction.approved:
            raise CorrectionError(f"correction {key!r} is not approved")

        commits: list[tuple[ProductTableSummary, GroupKey, ProductState]] = []
        for table in self.tables.values():
            staged: dict[GroupKey, ProductState] = {}

            old_value = correction.value_for_table(table.name, "old")
            old_state = table.groups.get(correction.old_group)
            if old_state is None or old_state.count == 0:
                raise CorrectionError(
                    f"correction {key!r} references empty old group {correction.old_group!r} in {table.name}"
                )
            old_clone = old_state.clone()
            old_clone.remove_value(old_value)
            staged[correction.old_group] = old_clone

            has_new_target = correction.new_group is not None or correction.new_value is not None
            if has_new_target:
                new_group = correction.new_group if correction.new_group is not None else correction.old_group
                new_value = correction.value_for_table(table.name, "new")
                target_clone = staged.get(new_group)
                if target_clone is None:
                    target_state = table.groups.get(new_group)
                    target_clone = (
                        target_state.clone()
                        if target_state is not None
                        else ProductState(value_bits=table.value_bits, accumulator_bits=table.accumulator_bits)
                    )
                target_clone.add_value(new_value)
                staged[new_group] = target_clone

            for group, state in staged.items():
                commits.append((table, group, state))

        for table, group, state in commits:
            table.groups[group] = state
        self.correction_keys.add(key)
        self.corrections[key] = correction
        return CorrectionResult(
            applied=True,
            dedup_key=key,
            correction=correction,
            affected_groups=correction.affected_groups,
        )

    def apply_corrections(self, corrections: Sequence[Correction]) -> list[CorrectionResult]:
        return [self.apply_correction(correction) for correction in corrections]

    def render_report(
        self,
        *,
        fill_value: int = -1,
        group_ids: Sequence[GroupKey] | None = None,
        size: int | None = None,
        version_id: str | None = None,
    ) -> StationReport:
        tables: dict[str, Any] = {}
        presence: dict[str, dict[GroupKey, GroupPresence]] = {}
        counts: dict[str, dict[GroupKey, int]] = {}
        for table_name, table in self.tables.items():
            tables[table_name] = table.render(fill_value=fill_value, group_ids=group_ids, size=size)
            if group_ids is None and size is not None:
                keys: Sequence[GroupKey] = list(range(size))
            elif group_ids is not None:
                keys = list(group_ids)
            else:
                keys = list(table.groups)
            presence[table_name] = {group: table.presence(group) for group in keys}
            counts[table_name] = {group: table.groups[group].count if group in table.groups else 0 for group in keys}
        return StationReport(
            tables=tables,
            presence=presence,
            counts=counts,
            fill_value=fill_value,
            version_id=version_id,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": FORMAT_VERSION,
            "volume_id": self.volume_id,
            "metadata": self.metadata,
            "tables": {name: table.to_dict() for name, table in self.tables.items()},
            "corrections": [correction.to_dict() for correction in self.corrections.values()],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> StationSummary:
        tables = {
            name: ProductTableSummary.from_dict(table_data) for name, table_data in data.get("tables", {}).items()
        }
        summary = cls(tables=tables)
        for correction_data in data.get("corrections", []):
            correction = Correction.from_dict(correction_data)
            key = correction.dedup_key
            summary.corrections[key] = correction
            summary.correction_keys.add(key)
        summary.volume_id = data.get("volume_id")
        metadata = data.get("metadata", {})
        summary.metadata = dict(metadata) if isinstance(metadata, Mapping) else {}
        return summary

    def to_json(self, *, indent: int | None = None) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    @classmethod
    def from_json(cls, text: str) -> StationSummary:
        return cls.from_dict(json.loads(text))

    def write_json(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.to_json(indent=2), encoding="utf-8")
        return target

    @classmethod
    def read_json(cls, path: str | Path) -> StationSummary:
        return cls.from_json(Path(path).read_text(encoding="utf-8"))

    def digest(self) -> str:
        return sha256_text(canonical_json(self.to_dict()))

    def serialized_size(self) -> int:
        return len(self.to_json().encode("utf-8"))


def merge_station_summaries(summaries: Sequence[StationSummary]) -> StationSummary:
    """Merge volume summaries independently of their arrival order."""

    if not summaries:
        return StationSummary.standard()
    merged = summaries[0].clone()
    for summary in summaries[1:]:
        merged.merge(summary)
    return merged


class StationSummaryBatch:
    """Collect archived volume summaries with optional volume-id deduplication."""

    def __init__(self, specs: Mapping[str, tuple[int, int, int]] | None = None) -> None:
        self.volumes: dict[GroupKey, StationSummary] = {}
        self.merged = StationSummary.standard(specs)

    def add_volume(
        self,
        summary: StationSummary,
        volume_id: GroupKey | None = None,
    ) -> bool:
        """Add one sealed volume; repeated identical ``volume_id`` is a no-op."""

        resolved_id = summary.volume_id if volume_id is None else volume_id
        if resolved_id is not None and resolved_id in self.volumes:
            if self.volumes[resolved_id].digest() == summary.digest():
                return False
            raise StationSummaryError(f"conflicting repeated archived volume {resolved_id!r}")
        if resolved_id is not None:
            self.volumes[resolved_id] = summary
        self.merged.merge(summary)
        return True

    def apply_correction(self, correction: Correction) -> CorrectionResult:
        return self.merged.apply_correction(correction)

    def apply_corrections(self, corrections: Sequence[Correction]) -> list[CorrectionResult]:
        return self.merged.apply_corrections(corrections)

    def render_report(self, **kwargs: Any) -> StationReport:
        return self.merged.render_report(**kwargs)


SummaryBatch = StationSummaryBatch


@dataclass(frozen=True)
class StoredGroupRecord:
    group: GroupKey
    tables: dict[str, ProductState]
    source_version: str


class JsonStationArchive:
    """Versioned directory archive with deterministic per-group records.

    A correction that touches a few groups reads only those group files.  New
    correction versions are delta directories pointing at their parent; an
    initial snapshot contains every group record.
    """

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.versions_dir = self.root / "versions"
        self.corrections_path = self.root / "corrections.json"
        self.current_path = self.root / "current.json"
        self.bytes_read = 0

    def reset_read_counter(self) -> None:
        self.bytes_read = 0

    @staticmethod
    def safe_version_id(version_id: str | int) -> str:
        text = str(version_id)
        return "".join(char if char.isalnum() or char in "._-" else "_" for char in text)

    def version_dir(self, version_id: str | int) -> Path:
        return self.versions_dir / self.safe_version_id(version_id)

    def group_path(self, version_id: str | int, group: GroupKey) -> Path:
        if isinstance(group, int) and not isinstance(group, bool):
            filename = f"int-{group}.json"
        else:
            digest = sha256_text(repr(group))[:32]
            filename = f"key-{digest}.json"
        return self.version_dir(version_id) / "groups" / filename

    def _read_bytes(self, path: Path) -> bytes:
        data = path.read_bytes()
        self.bytes_read += len(data)
        return data

    def _read_json(self, path: Path) -> Any:
        return json.loads(self._read_bytes(path).decode("utf-8"))

    def _write_json_atomic(self, path: Path, payload: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f"{path.name}.tmp-{os.getpid()}")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, path)

    def _manifest_path(self, version_id: str | int) -> Path:
        return self.version_dir(version_id) / "manifest.json"

    def read_manifest(self, version_id: str | int) -> dict[str, Any]:
        return cast(dict[str, Any], self._read_json(self._manifest_path(version_id)))

    def publish_snapshot(self, version_id: str | int, summary: StationSummary) -> Path:
        version_dir = self.version_dir(version_id)
        groups_dir = version_dir / "groups"
        groups_dir.mkdir(parents=True, exist_ok=True)
        group_keys = sorted(
            {group for table in summary.tables.values() for group in table.groups},
            key=group_sort_key,
        )
        for group in group_keys:
            record = {
                "format": RECORD_FORMAT_VERSION,
                "group": group,
                "tables": {
                    table_name: table.groups[group].to_dict()
                    for table_name, table in summary.tables.items()
                    if group in table.groups
                },
            }
            self._write_json_atomic(self.group_path(version_id, group), record)
        manifest = {
            "format": FORMAT_VERSION,
            "version_id": str(version_id),
            "parent": None,
            "created_at": time.time(),
            "kind": "snapshot",
            "digest": summary.digest(),
            "table_specs": {
                name: {
                    "value_bits": table.value_bits,
                    "accumulator_bits": table.accumulator_width,
                    "output_bits": table.output_width,
                }
                for name, table in summary.tables.items()
            },
            "group_keys": group_keys,
        }
        self._write_json_atomic(self._manifest_path(version_id), manifest)
        self._write_json_atomic(self.current_path, {"version_id": str(version_id), "updated_at": time.time()})
        return version_dir

    def _load_correction_ledger(self) -> dict[str, Correction]:
        if not self.corrections_path.exists():
            return {}
        data = self._read_json(self.corrections_path)
        return {key: Correction.from_dict(value) for key, value in data.items()}

    def _save_correction_ledger(self, corrections: Mapping[str, Correction]) -> None:
        payload = {key: correction.to_dict() for key, correction in corrections.items()}
        self._write_json_atomic(self.corrections_path, payload)

    def read_group_record(self, version_id: str | int, group: GroupKey) -> StoredGroupRecord:
        current_version = str(version_id)
        seen: set[str] = set()
        while current_version not in seen:
            seen.add(current_version)
            path = self.group_path(current_version, group)
            if path.is_file():
                data = self._read_json(path)
                tables = {
                    table_name: ProductState.from_dict(state_data) for table_name, state_data in data["tables"].items()
                }
                return StoredGroupRecord(group=data["group"], tables=tables, source_version=current_version)
            manifest = self.read_manifest(current_version)
            parent = manifest.get("parent")
            if not parent:
                break
            current_version = str(parent)
        raise VersionNotFoundError(f"group {group!r} is not present in version {version_id!r}")

    def read_groups(
        self,
        version_id: str | int,
        groups: Sequence[GroupKey],
    ) -> StationSummary:
        """Read only the requested group records without reading the version manifest."""

        summary = StationSummary()
        for group in groups:
            record = self.read_group_record(version_id, group)
            for table_name, state in record.tables.items():
                table = summary.tables.get(table_name)
                if table is None:
                    table = ProductTableSummary(
                        name=table_name,
                        value_bits=state.value_bits,
                        accumulator_bits=state.accumulator_bits,
                        output_bits=state.accumulator_bits,
                    )
                    summary.tables[table_name] = table
                table.groups[group] = state
        summary.metadata["version_id"] = str(version_id)
        return summary

    def read_version(
        self,
        version_id: str | int,
        groups: Sequence[GroupKey] | None = None,
    ) -> StationSummary:
        if groups is not None:
            return self.read_groups(version_id, groups)

        manifest = self.read_manifest(version_id)
        table_specs = manifest.get("table_specs", {})
        root_manifest = manifest
        current_version = str(version_id)
        seen: set[str] = set()
        while True:
            parent = root_manifest.get("parent")
            if not parent:
                break
            if current_version in seen:
                raise VersionNotFoundError(f"version chain cycle at {current_version!r}")
            seen.add(current_version)
            current_version = str(parent)
            root_manifest = self.read_manifest(current_version)
        requested_groups = list(root_manifest.get("group_keys", []))

        summary = StationSummary()
        for table_name, spec in table_specs.items():
            summary.tables[table_name] = ProductTableSummary(
                name=table_name,
                value_bits=int(spec["value_bits"]),
                accumulator_bits=int(spec.get("accumulator_bits", spec["value_bits"])),
                output_bits=int(spec.get("output_bits", spec.get("accumulator_bits", spec["value_bits"]))),
            )
        for group in requested_groups:
            record = self.read_group_record(version_id, group)
            for table_name, state in record.tables.items():
                table = summary.tables.get(table_name)
                if table is None:
                    table = ProductTableSummary(
                        name=table_name,
                        value_bits=state.value_bits,
                        accumulator_bits=state.accumulator_bits,
                        output_bits=state.accumulator_bits,
                    )
                    summary.tables[table_name] = table
                table.groups[group] = state
        summary.metadata["version_id"] = str(version_id)
        return summary

    def total_group_bytes(self, version_id: str | int) -> int:
        manifest = self.read_manifest(version_id)
        total = 0
        for group in manifest.get("group_keys", []):
            path = self.group_path(version_id, group)
            if path.exists():
                total += path.stat().st_size
        return total

    def commit_corrections(
        self,
        version_id: str | int,
        corrections: Sequence[Correction],
        new_version_id: str | int,
    ) -> dict[str, Any]:
        """Apply a batch of corrections while reading only their affected groups."""

        self.reset_read_counter()
        ledger = self._load_correction_ledger()
        accepted: list[Correction] = []
        duplicate_keys: list[str] = []
        seen_keys: set[str] = set()
        for correction in corrections:
            key = correction.dedup_key
            if key in ledger or key in seen_keys:
                duplicate_keys.append(key)
                continue
            seen_keys.add(key)
            accepted.append(correction)

        if not accepted:
            return {
                "applied": False,
                "new_version_id": str(version_id),
                "read_bytes": self.bytes_read,
                "duplicate_keys": duplicate_keys,
                "reason": "all corrections are duplicates",
            }

        affected = sorted(
            {group for correction in accepted for group in correction.affected_groups},
            key=group_sort_key,
        )
        partial = self.read_groups(version_id, affected)
        results = partial.apply_corrections(accepted)
        failed = next((result for result in results if not result.applied), None)
        if failed is not None:
            return {
                "applied": False,
                "new_version_id": str(version_id),
                "read_bytes": self.bytes_read,
                "results": results,
                "reason": failed.reason,
            }

        read_bytes = self.bytes_read
        new_dir = self.version_dir(new_version_id)
        groups_dir = new_dir / "groups"
        groups_dir.mkdir(parents=True, exist_ok=True)
        for group in affected:
            record = {
                "format": RECORD_FORMAT_VERSION,
                "group": group,
                "tables": {
                    table_name: table.groups[group].to_dict()
                    for table_name, table in partial.tables.items()
                    if group in table.groups
                },
            }
            self._write_json_atomic(self.group_path(new_version_id, group), record)

        parent_manifest = self.read_manifest(version_id)
        correction_keys = [correction.dedup_key for correction in accepted]
        manifest = {
            "format": FORMAT_VERSION,
            "version_id": str(new_version_id),
            "parent": str(version_id),
            "created_at": time.time(),
            "kind": "correction-delta",
            "correction_key": correction_keys[0] if len(correction_keys) == 1 else None,
            "correction_keys": correction_keys,
            "digest": partial.digest(),
            "table_specs": parent_manifest.get("table_specs", {}),
            "group_keys": affected,
        }
        self._write_json_atomic(self._manifest_path(new_version_id), manifest)
        self._write_json_atomic(self.current_path, {"version_id": str(new_version_id), "updated_at": time.time()})
        for correction in accepted:
            ledger[correction.dedup_key] = correction
        self._save_correction_ledger(ledger)
        return {
            "applied": True,
            "new_version_id": str(new_version_id),
            "read_bytes": read_bytes,
            "affected_groups": tuple(affected),
            "results": results,
            "duplicate_keys": duplicate_keys,
        }

    def commit_correction(
        self,
        version_id: str | int,
        correction: Correction,
        new_version_id: str | int,
    ) -> dict[str, Any]:
        result = self.commit_corrections(version_id, [correction], new_version_id)
        key = correction.dedup_key
        if result["applied"]:
            return {
                "applied": True,
                "dedup_key": key,
                "new_version_id": result["new_version_id"],
                "read_bytes": result["read_bytes"],
                "affected_groups": correction.affected_groups,
            }
        return {
            "applied": False,
            "dedup_key": key,
            "new_version_id": result["new_version_id"],
            "read_bytes": result["read_bytes"],
            "reason": result.get("reason"),
        }

    def read_current(self) -> StationSummary:
        pointer = self._read_json(self.current_path)
        return self.read_version(pointer["version_id"])


StationGroupSummary = StationSummary
StationGroupProductState = ProductState
StationGroupCorrection = Correction
StationGroupArchive = JsonStationArchive

__all__ = [
    "Correction",
    "CorrectionError",
    "CorrectionResult",
    "DuplicateCorrectionError",
    "GroupPresence",
    "JsonStationArchive",
    "ProductState",
    "ProductTableSummary",
    "StationGroupArchive",
    "StationGroupCorrection",
    "StationGroupProductState",
    "StationGroupSummary",
    "StationReport",
    "StationSummary",
    "StationSummaryBatch",
    "StationSummaryError",
    "SummaryBatch",
    "VersionNotFoundError",
    "build_product_states",
    "merge_station_summaries",
    "signed_integer",
]
