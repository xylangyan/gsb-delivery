"""Versioned sign-off contracts: many source tables, one delivery target.

Receiving docks write several source tables (e.g. quarterly drops with
different header layouts) into one target. A :class:`Contract` is one
approved sign-off version: it binds stable source-column identities to
target fields and records the names originally published for each source.

Key properties:

- Identity is by :class:`SourceColumnId` (logical table + absolute column
  key), never by name, so a genuinely new column that happens to share an
  old column's title is never merged into the old field.
- A source not explicitly bound may still resolve *provisionally* through
  the contract's published names — that is how a new quarter is first read
  per the old sign-off. Provisional resolution loses to identity bindings,
  so a later approved correction re-points pending batches.
- Batches keep their original cell values keyed by source identity, so
  shipped batches stay interpretable under their own version, unshipped
  batches can be retargeted, and late-arriving cells can be replayed under
  any approved contract independently.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .stable import CellOrigin, ColumnBinding, StableRow


def _norm(name: str) -> str:
    return name.strip().casefold()


@dataclass(frozen=True)
class SourceColumnId:
    """Stable identity of one physical source column, independent of names."""

    table: str  # logical source label, e.g. "receipts-2026Q1"
    column: str  # absolute column key, e.g. Excel letters "C"


@dataclass(frozen=True)
class Delivery:
    """One original cell kept for delivery, audit, and replay."""

    source: SourceColumnId
    name: str  # stable name published at read time
    value: Any
    origin: CellOrigin | None = None


@dataclass(frozen=True)
class Contract:
    """One approved sign-off version.

    bindings: confirmed source-column -> target field mapping.
    published: source column -> original published stable name, kept so the
    name contract downstream consumers saw stays auditable on its own and so
    a new table can be read provisionally per this contract by name.
    """

    version: str
    bindings: Mapping[SourceColumnId, str]
    published: Mapping[SourceColumnId, str] = field(default_factory=dict)

    def field_for(self, source: SourceColumnId, name: str) -> tuple[str | None, bool]:
        """Resolve one source column to (target field, confirmed).

        Identity bindings win. Otherwise the published-name view of this
        contract provides a provisional match; a source whose name matches
        only an unbound name resolves to nothing.
        """
        if source in self.bindings:
            return self.bindings[source], True
        key = _norm(name)
        for src, published_name in self.published.items():
            if _norm(published_name) == key and src in self.bindings:
                return self.bindings[src], False
        return None, False


def _publish(
    contract: Contract, rows: Iterable[Mapping[SourceColumnId, Delivery]]
) -> list[dict[str, Delivery]]:
    out = []
    for row in rows:
        published_row: dict[str, Delivery] = {}
        for src, delivery in row.items():
            target, _ = contract.field_for(src, delivery.name)
            if target is not None:
                published_row[target] = delivery
        out.append(published_row)
    return out


def _unbound(
    contract: Contract, rows: Iterable[Mapping[SourceColumnId, Delivery]]
) -> list[dict[SourceColumnId, Delivery]]:
    out = []
    for row in rows:
        out.append(
            {
                src: d
                for src, d in row.items()
                if contract.field_for(src, d.name)[0] is None
            }
        )
    return out


class Batch:
    """One sealed batch: original deliveries plus the contract in force.

    Unshipped batches may be retargeted to a newer approved contract; once
    shipped, the batch (and the name contract downstream saw) is frozen.
    """

    def __init__(
        self,
        contract: Contract,
        rows: Iterable[Mapping[SourceColumnId, Delivery]],
    ) -> None:
        self._contract = contract
        self._rows = tuple(dict(row) for row in rows)
        self.shipped = False

    @property
    def version(self) -> str:
        return self._contract.version

    @property
    def rows(self) -> tuple[dict[SourceColumnId, Delivery], ...]:
        """Original deliveries keyed by stable source identity."""
        return self._rows

    def published_rows(self) -> list[dict[str, Delivery]]:
        """Target-field view under the contract currently in force."""
        return _publish(self._contract, self._rows)

    def unbound_rows(self) -> list[dict[SourceColumnId, Delivery]]:
        """Sources with no target field under the current contract."""
        return _unbound(self._contract, self._rows)

    def ship(self) -> None:
        self.shipped = True

    def _retarget(self, contract: Contract) -> None:
        if self.shipped:
            raise RuntimeError(
                f"batch already shipped under {self._contract.version!r}; "
                "shipped records stay interpretable under their original version"
            )
        self._contract = contract


class DeliveryRegistry:
    """Approved contracts plus every batch sealed against them."""

    def __init__(self) -> None:
        self._contracts: dict[str, Contract] = {}
        self._batches: list[Batch] = []

    def approve(self, contract: Contract) -> None:
        """Register an approved sign-off version. Old versions stay queryable."""
        self._contracts[contract.version] = contract

    def contract(self, version: str) -> Contract:
        return self._contracts[version]

    @property
    def versions(self) -> tuple[str, ...]:
        return tuple(self._contracts)

    @property
    def batches(self) -> tuple[Batch, ...]:
        return tuple(self._batches)

    def seal_batch(
        self,
        version: str,
        rows: Iterable[Mapping[SourceColumnId, Delivery]],
    ) -> Batch:
        """Seal records under an explicit contract version.

        Late-arriving records from an older quarter are sealed under that
        quarter's version, so they replay with the correct original names
        no matter which version is current.
        """
        batch = Batch(self.contract(version), rows)
        self._batches.append(batch)
        return batch

    def retarget_pending(self, version: str) -> list[Batch]:
        """Switch every unshipped batch to a newer approved contract.

        Returns the batches that moved. Shipped batches are never touched.
        """
        contract = self.contract(version)
        moved = []
        for batch in self._batches:
            if not batch.shipped and batch.version != version:
                batch._retarget(contract)
                moved.append(batch)
        return moved

    def replay(self, batch: Batch, version: str) -> list[dict[str, Delivery]]:
        """Render a batch's original cells under any approved contract,
        without changing the batch itself."""
        return _publish(self.contract(version), batch.rows)


def deliveries_from_row(
    table: str,
    bindings: Iterable[ColumnBinding],
    row: Mapping[str, Any],
) -> dict[SourceColumnId, Delivery]:
    """Build deliveries for one parsed row from a table's column bindings.

    Columns the row does not provide (e.g. a column that only appeared in
    later rows) produce no delivery, so already-sealed content is never
    rewritten by late discoveries.
    """
    out: dict[SourceColumnId, Delivery] = {}
    for binding in bindings:
        if binding.name not in row:
            continue
        origin = row.origin(binding.name) if isinstance(row, StableRow) else None
        source = SourceColumnId(table, binding.letter)
        out[source] = Delivery(
            source=source, name=binding.name, value=row[binding.name], origin=origin
        )
    return out
