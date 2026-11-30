"""Versioned, signable group-peak audit on the numpy backend.

The readings of an inspection round arrive in shards that may overlap, get
reissued and corrected.  Every reading carries the original row number,
unique across the whole batch, plus its storage bin and its original value.
This module keeps the books behind one entry point, :class:`GroupPeakAudit`,
and answers, per bin:

- the peak value of the bin and the distinct original orders (an original
  row plus its material) that reach that peak;
- the earliest original row among the tied peak holders, as the
  representative of the bin;
- an explicit ``empty`` mark where no valid reading is left;
- a ``suspended`` mark with the two pieces of actual evidence where one
  original row is seen with two values and no correction credential backs
  either one.

The books are versioned.  Nothing is final before a signing: shards may
overlap, and the same material of the same original row delivered twice with
the same value is counted once.  A signing freezes a version; old versions
stay reopenable by their original row numbers.  After a signing, small
corrections, bin moves and revocations may be approved per original row.
Every new signing redoes the affected bins only - never a rescan of the
warehouse, never a re-read of every raw reading of a big bin to settle one
order: the materialized state of the rows is kept here, and a recompute
touches the slice of one bin.

Large integers stay integers: the values are kept in the dtype of the input
(uint64 in the canonical case), so values that float64 cannot tell apart keep
their order, and every value reported back is an exact python int.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NamedTuple

import numpy as np
import numpy.typing as npt

if TYPE_CHECKING:
    from collections.abc import Sequence

# the status of one bin of one version
VALID = "valid"
EMPTY = "empty"
SUSPENDED = "suspended"

# the kind of one entry of the append-only log
_KIND_OBSERVATION = 0
_KIND_CORRECTION = 1
_KIND_MOVE = 2
_KIND_REVOKE = 3


@dataclass(frozen=True)
class Observation:
    """One delivered raw reading: the original row, its material, the bin it
    was delivered to, the value as written on it and the shard it came in.

    Shard labels are kept as delivered, so an occurrence list can point at the
    actual shards behind a piece of evidence.
    """

    row: int
    material: int
    bin_id: int
    value: int
    shard: object


@dataclass(frozen=True)
class ConflictEvidence:
    """One side of a conflict: one value claimed for one original row and
    material, with every actual occurrence that claims it."""

    row: int
    material: int
    value: int
    occurrences: tuple[Observation, ...]


@dataclass(frozen=True)
class BinAudit:
    """The verdict of one bin in one version.

    ``peak``, ``distinct_orders`` and ``representative_row`` are ``None``
    unless the status is ``valid``; ``evidence`` carries the conflicting
    sides of a ``suspended`` bin (two per conflicting row) and is ``None``
    otherwise.
    """

    bin_id: int
    status: str
    peak: int | None
    distinct_orders: int | None
    representative_row: int | None
    evidence: tuple[ConflictEvidence, ...] | None


@dataclass(frozen=True)
class VersionReport:
    """A frozen version, reopenable by its original rows.

    ``bins`` carries the verdict of every bin known at that version; ``rows``
    carries the live observations of the version as ``(row, material, bin,
    value)`` tuples, so an old version can be inspected row by row without
    touching the current one.
    """

    version: int
    bins: dict[int, BinAudit]
    rows: tuple[tuple[int, int, int, int], ...]

    def find_row(self, row: int, material: int = 0) -> tuple[int, int, int, int] | None:
        """The live state of one original row in this version, or ``None``
        where the row is unknown or revoked in it."""
        for entry in self.rows:
            if entry[0] == row and entry[1] == material:
                return entry
        return None


class _Record(NamedTuple):
    """One entry of the append-only log, pending or signed."""

    seq: int
    row: int
    material: int
    bin_id: int
    value: int
    kind: int


class _Journal(NamedTuple):
    """One row-level change between two signed versions.

    A ``None`` old side is an addition or a restore, a ``None`` new side a
    revocation; anything else is a correction of the value and/or a move to
    another bin.  Only the rows named here are touched when an old version is
    rebuilt.
    """

    row: int
    material: int
    old_bin: int | None
    old_value: int | None
    new_bin: int | None
    new_value: int | None


class GroupPeakAudit:
    """The books of one inspection round: ingest shards, sign versions, approve
    per-row corrections, and query any signed version again.

    The values are kept in the dtype of the first ingested column; the rest of
    the books (row numbers, materials, bins) runs on int64.
    """

    def __init__(self) -> None:
        self._seq = 0
        self._version = 0
        # the append-only log of every signed entry
        self._log: list[_Record] = []
        # entries waiting for the next signing, at most one per (row, material)
        self._pending: list[_Record] = []
        # every raw delivery per (row, material), duplicates kept as occurrences
        self._observations: dict[tuple[int, int], list[Observation]] = {}
        # the newest pending record and the newest signed record per key
        self._last_pending: dict[tuple[int, int], _Record] = {}
        self._last_signed: dict[tuple[int, int], _Record] = {}
        # open conflicts: bin -> the row keys behind them; the evidence itself
        # is rebuilt from the raw deliveries at recompute time, so a later shard
        # that adds an occurrence shows up in the evidence without replaying it
        self._conflicts: dict[int, set[tuple[int, int]]] = {}
        # the materialized live rows of the current version (one entry per
        # known (row, material); revoked rows are removed)
        self._rows: npt.NDArray[np.int64] = np.empty(0, dtype=np.int64)
        self._materials: npt.NDArray[np.int64] = np.empty(0, dtype=np.int64)
        self._bins: npt.NDArray[np.int64] = np.empty(0, dtype=np.int64)
        self._values: npt.NDArray[np.integer] = np.empty(0, dtype=np.int64)
        self._value_dtype: np.dtype[Any] | None = None
        # the immutable base of version 1 and the row-level journals per later
        # version, so an old version is rebuilt from its affected rows only
        self._base: (
            tuple[
                npt.NDArray[np.int64],
                npt.NDArray[np.int64],
                npt.NDArray[np.int64],
                npt.NDArray[np.integer],
            ]
            | None
        ) = None
        self._journals: dict[int, list[_Journal]] = {}
        # the frozen verdict per version and every bin ever seen
        self._results: dict[int, dict[int, BinAudit]] = {}
        self._known_bins: set[int] = set()

    # ------------------------------------------------------------------
    # ingestion, before or between signings
    # ------------------------------------------------------------------

    def ingest(
        self,
        rows: npt.NDArray[np.integer] | Sequence[int],
        bins: npt.NDArray[np.integer] | Sequence[int],
        values: npt.NDArray[np.integer] | Sequence[int],
        materials: npt.NDArray[np.integer] | Sequence[int] | None = None,
        shards: npt.NDArray[np.generic] | Sequence[object] | object = None,
    ) -> None:
        """Add one shard of raw readings.

        ``rows`` are the original row numbers, unique across the whole batch;
        ``bins`` the storage bins and ``values`` the original values, kept in
        their own dtype.  ``materials`` names the material of a row where one
        row carries more than one and defaults to material zero.  ``shards``
        labels the provenance of every reading, or one label for the whole
        call; it is carried on the occurrences behind a conflict.

        The same material of the same row redelivered with the same value is
        counted once.  A second value for a known row and material, with no
        correction credential, suspends the bins of both sides with their two
        pieces of evidence - even when the new value is not the maximum of its
        shard.  A raw shard can neither correct a signed row nor restore a
        revoked one.
        """
        row_arr = self._as_1d_int("rows", rows)
        bin_arr = self._as_1d_int("bins", bins)
        value_arr = np.asarray(values)
        if value_arr.ndim != 1 or not np.issubdtype(value_arr.dtype, np.integer):
            raise ValueError("values must be a 1-D array of integer readings")
        if not (row_arr.shape == bin_arr.shape == value_arr.shape):
            raise ValueError("rows, bins and values must have the same length")
        material_arr = (
            np.zeros(row_arr.shape, dtype=np.int64) if materials is None else self._as_1d_int("materials", materials)
        )
        if material_arr.shape != row_arr.shape:
            raise ValueError("materials must have the same length as rows")
        if np.any(row_arr < 0) or np.any(bin_arr < 0) or np.any(material_arr < 0):
            raise ValueError("row numbers, bins and materials must be non-negative")
        if self._value_dtype is None:
            self._value_dtype = value_arr.dtype
        elif value_arr.dtype != self._value_dtype:
            raise ValueError(f"all readings must share one value dtype, got {value_arr.dtype} and {self._value_dtype}")
        shard_label = self._shard_labels(shards, row_arr.size)

        for pos in range(row_arr.size):
            self._ingest_one(
                int(row_arr[pos]),
                int(material_arr[pos]),
                int(bin_arr[pos]),
                int(value_arr[pos]),
                shard_label[pos],
            )

    def _ingest_one(self, row: int, material: int, bin_id: int, value: int, shard: object) -> None:
        key = (row, material)
        prior = self._last_pending.get(key)
        if prior is None and self._version and key in self._last_signed:
            signed = self._last_signed[key]
            identical = signed.bin_id == bin_id and signed.value == value
            if identical and self._find_live(key) is not None:
                # an overlapping shard redelivering a signed reading as it was:
                # counted once, and no credential is needed to repeat it
                return
            # a signed row is settled: a raw shard is no credential, and a
            # revoked row must not be brought back by an unapproved patch
            self._reject_signed_row(key)

        observation = Observation(row, material, bin_id, value, shard)
        self._observations.setdefault(key, []).append(observation)
        self._known_bins.add(bin_id)

        if prior is None:
            self._append_pending(row, material, bin_id, value, _KIND_OBSERVATION)
            return
        if prior.bin_id == bin_id and prior.value == value:
            # identical redelivery in an overlapping shard: counted once
            return
        # same row and material, two values or two bins, no credential:
        # the conflict must surface wherever it sits, not only at a peak
        for affected_bin in {prior.bin_id, bin_id}:
            self._conflicts.setdefault(affected_bin, set()).add(key)
            self._known_bins.add(affected_bin)

    def _reject_signed_row(self, key: tuple[int, int]) -> None:
        """Refuse an uncredentialed raw delivery against a signed row."""
        row, material = key
        if self._find_live(key) is None:
            raise ValueError(
                f"row {row} material {material} was revoked in a signed version; "
                "an approved credential is required to restore it"
            )
        raise ValueError(
            f"row {row} material {material} is settled in version {self._version}; "
            "a raw shard cannot correct it, approve a correction by the original row"
        )

    def _build_evidence(self, key: tuple[int, int]) -> tuple[ConflictEvidence, ...]:
        """The conflicting sides of one row key, one per distinct value, each
        with the actual occurrences delivered for it - rebuilt from the raw
        deliveries, so the evidence never goes stale."""
        row, material = key
        sides: dict[int, list[Observation]] = {}
        for observation in self._observations[key]:
            sides.setdefault(observation.value, []).append(observation)
        return tuple(
            ConflictEvidence(row, material, claimed, tuple(occurrences))
            for claimed, occurrences in sorted(sides.items())
        )

    # ------------------------------------------------------------------
    # approved per-row credentials, after a signing
    # ------------------------------------------------------------------

    def correct(
        self,
        row: int,
        value: int | None = None,
        material: int = 0,
        bin_id: int | None = None,
    ) -> None:
        """Approve a correction of the value and/or the bin of one signed row.

        The call itself is the approval credential: it names the original row,
        so no raw shard is needed behind it.  A bin change alone is a move, a
        value change alone a correction, the two together one credential.  On
        a revoked row the credential restores it.  The change is pending until
        the next signing, which redoes the old and the new bin only.
        """
        self._require_signed("correct")
        if value is None and bin_id is None:
            raise ValueError("a correction names a new value, a new bin, or both")
        if value is not None and value < 0:
            raise ValueError("values must be non-negative")
        if bin_id is not None and bin_id < 0:
            raise ValueError("bins must be non-negative")
        key = (row, material)
        if key not in self._last_signed:
            raise ValueError(f"row {row} material {material} is unknown")
        pending = self._last_pending.get(key)
        if pending is not None and pending.kind != _KIND_REVOKE:
            # credentials queued in one signing period compose: a later
            # correction builds on the pending one, not on the frozen state
            current_bin, current_value = pending.bin_id, pending.value
            revoked = False
        else:
            live = self._find_live(key)
            if live is None:
                # a revoked row (signed, or with a revocation already queued):
                # the credential restores it from its last signed state
                signed = self._last_signed[key]
                current_bin, current_value = signed.bin_id, signed.value
                revoked = True
            else:
                _, current_bin, current_value = live
                revoked = False
        new_value = current_value if value is None else value
        new_bin = current_bin if bin_id is None else bin_id
        if not revoked and new_value == current_value and new_bin == current_bin:
            return
        kind = _KIND_MOVE if new_value == current_value else _KIND_CORRECTION
        self._append_pending(row, material, new_bin, new_value, kind)

    def revoke(self, row: int, material: int = 0) -> bool:
        """Approve the revocation of one signed row.

        Returns ``False`` without doing anything where the row is already
        revoked or its revocation is already pending, so replaying a
        revocation against the same version is a no-op rather than a second
        change.
        """
        self._require_signed("revoke")
        key = (row, material)
        if key not in self._last_signed:
            raise ValueError(f"row {row} material {material} is unknown")
        pending = self._last_pending.get(key)
        already_revoked = self._find_live(key) is None
        revocation_pending = pending is not None and pending.kind == _KIND_REVOKE
        if already_revoked or revocation_pending:
            return False
        signed = self._last_signed[key]
        self._append_pending(row, material, signed.bin_id, signed.value, _KIND_REVOKE)
        return True

    # ------------------------------------------------------------------
    # signings
    # ------------------------------------------------------------------

    def sign(self) -> int:
        """Freeze the pending entries and credentials as a new signed version.

        Only the bins the pending entries touch are recomputed; every other
        bin keeps its frozen verdict.  Bins with an unresolved conflict are
        suspended with their evidence.  Returns the number of the new version.
        """
        if not self._pending:
            raise ValueError("nothing pending to sign")
        if self._version == 0:
            return self._sign_first()
        return self._sign_next()

    def _sign_first(self) -> int:
        additions = [record for record in self._pending if record.kind == _KIND_OBSERVATION]
        rows = np.array([record.row for record in additions], dtype=np.int64)
        materials = np.array([record.material for record in additions], dtype=np.int64)
        bins = np.array([record.bin_id for record in additions], dtype=np.int64)
        assert self._value_dtype is not None
        values = np.array([record.value for record in additions], dtype=self._value_dtype)
        self._rows, self._materials, self._bins, self._values = rows, materials, bins, values
        self._base = (rows.copy(), materials.copy(), bins.copy(), values.copy())
        self._promote_pending()
        self._version = 1
        self._results[1] = {bin_id: self._recompute_bin(bin_id) for bin_id in self._known_bins}
        return 1

    def _sign_next(self) -> int:
        # one final credential per key: repeated calls before the signing merge
        final: dict[tuple[int, int], _Record] = {}
        for record in self._pending:
            final[(record.row, record.material)] = record

        affected: set[int] = set()
        journal: list[_Journal] = []
        settled_rows: set[tuple[int, int]] = set()
        for record in final.values():
            key = (record.row, record.material)
            live = self._find_live(key)
            if live is None:
                # a brand-new row from a late shard, or an approved restore of
                # a row an earlier version had revoked
                journal.append(_Journal(record.row, record.material, None, None, record.bin_id, record.value))
                self._insert_live(record)
                affected.add(record.bin_id)
                settled_rows.add(key)
                continue
            idx, old_bin, old_value = live
            if record.kind == _KIND_REVOKE:
                journal.append(_Journal(record.row, record.material, old_bin, old_value, None, None))
                self._delete_live(idx)
                affected.add(old_bin)
            else:
                journal.append(_Journal(record.row, record.material, old_bin, old_value, record.bin_id, record.value))
                self._bins[idx] = record.bin_id
                self._values[idx] = record.value
                affected.update((old_bin, record.bin_id))
                self._known_bins.add(record.bin_id)
            settled_rows.add(key)

        new_version = self._version + 1
        self._journals[new_version] = journal
        self._promote_pending()
        self._resolve_settled_conflicts(settled_rows, affected)
        # every still-open conflict is recomputed against the new live state
        affected.update(self._conflicts)
        previous = dict(self._results[self._version])
        for bin_id in affected:
            previous[bin_id] = self._recompute_bin(bin_id)
        self._version = new_version
        self._results[new_version] = previous
        return new_version

    def _resolve_settled_conflicts(self, settled_rows: set[tuple[int, int]], affected: set[int]) -> None:
        """Drop the conflicts whose row received an approved credential; their
        bins go back through the ordinary recompute."""
        for bin_id in list(self._conflicts):
            remaining = self._conflicts[bin_id] - settled_rows
            if remaining == self._conflicts[bin_id]:
                continue
            affected.add(bin_id)
            if remaining:
                self._conflicts[bin_id] = remaining
            else:
                del self._conflicts[bin_id]

    # ------------------------------------------------------------------
    # queries and reopened versions
    # ------------------------------------------------------------------

    def query(self, bin_id: int | None = None, version: int | None = None) -> BinAudit | dict[int, BinAudit]:
        """The verdict of one bin, or of every bin, of a signed version.

        ``version`` defaults to the newest signing; an older version is read
        from its frozen verdicts and is never recomputed.
        """
        if self._version == 0:
            raise ValueError("no signed version yet")
        if version is None:
            version = self._version
        if version not in self._results:
            raise ValueError(f"version {version} does not exist")
        results = self._results[version]
        if bin_id is None:
            return dict(results)
        if bin_id not in results:
            raise ValueError(f"bin {bin_id} is unknown to version {version}")
        return results[bin_id]

    def report(self, version: int | None = None) -> VersionReport:
        """A signed version as a reopenable report; defaults to the newest."""
        if self._version == 0:
            raise ValueError("no signed version yet")
        if version is None:
            version = self._version
        if version not in self._results:
            raise ValueError(f"version {version} does not exist")
        rows, materials, bins, values = self._materialize(version)
        entries = tuple((int(rows[i]), int(materials[i]), int(bins[i]), int(values[i])) for i in range(rows.size))
        return VersionReport(version, dict(self._results[version]), entries)

    @property
    def version(self) -> int:
        """The number of the newest signed version, zero before the first signing."""
        return self._version

    def _materialize(
        self,
        version: int,
    ) -> tuple[
        npt.NDArray[np.int64],
        npt.NDArray[np.int64],
        npt.NDArray[np.int64],
        npt.NDArray[np.integer],
    ]:
        """Rebuild the live rows of an old version from the base of version 1
        and the row-level journals, touching only rows that changed after it -
        never rescanning the bins of that version."""
        assert self._base is not None
        base_rows, base_materials, base_bins, base_values = self._base
        rows, materials, bins, values = (
            base_rows.copy(),
            base_materials.copy(),
            base_bins.copy(),
            base_values.copy(),
        )
        for signed_version in range(2, version + 1):
            for entry in self._journals.get(signed_version, []):
                rows, materials, bins, values = self._apply_journal(rows, materials, bins, values, entry)
        return rows, materials, bins, values

    def _apply_journal(
        self,
        rows: npt.NDArray[np.int64],
        materials: npt.NDArray[np.int64],
        bins: npt.NDArray[np.int64],
        values: npt.NDArray[np.integer],
        entry: _Journal,
    ) -> tuple[
        npt.NDArray[np.int64],
        npt.NDArray[np.int64],
        npt.NDArray[np.int64],
        npt.NDArray[np.integer],
    ]:
        if entry.old_bin is None:
            # an addition or restore: the journal keeps no old side, a full new one
            assert entry.new_bin is not None and entry.new_value is not None
            rows = np.append(rows, entry.row)
            materials = np.append(materials, entry.material)
            bins = np.append(bins, entry.new_bin)
            values = self._append_value(values, entry.new_value)
            return rows, materials, bins, values
        mask = (rows == entry.row) & (materials == entry.material)
        if entry.new_bin is None:
            # a revocation: the journal keeps the old side and no new one
            keep = ~mask
            return rows[keep], materials[keep], bins[keep], values[keep]
        assert entry.new_value is not None
        bins[mask] = entry.new_bin
        values[mask] = entry.new_value
        return rows, materials, bins, values

    # ------------------------------------------------------------------
    # the per-bin recompute - the only place a peak is calculated
    # ------------------------------------------------------------------

    def _recompute_bin(self, bin_id: int) -> BinAudit:
        conflict_rows = self._conflicts.get(bin_id)
        if conflict_rows:
            evidence = tuple(side for key in conflict_rows for side in self._build_evidence(key))
            return BinAudit(bin_id, SUSPENDED, None, None, None, evidence)
        mask = self._bins == bin_id
        if not np.any(mask):
            # every reading was revoked or moved away: the bin has no valid reading
            return BinAudit(bin_id, EMPTY, None, None, None, None)
        bin_rows = self._rows[mask]
        bin_materials = self._materials[mask]
        bin_values = self._values[mask]
        peak = int(bin_values.max())
        at_peak = bin_values == peak
        peak_rows = bin_rows[at_peak]
        peak_materials = bin_materials[at_peak]
        orders = np.unique(np.column_stack((peak_rows, peak_materials)), axis=0)
        # the earliest original row wins the tie, then the smallest material
        order = np.lexsort((peak_materials, peak_rows))[0]
        return BinAudit(bin_id, VALID, peak, int(orders.shape[0]), int(peak_rows[order]), None)

    # ------------------------------------------------------------------
    # small bookkeeping helpers
    # ------------------------------------------------------------------

    def _append_pending(self, row: int, material: int, bin_id: int, value: int, kind: int) -> None:
        key = (row, material)
        previous = self._last_pending.get(key)
        if previous is not None:
            # a newer credential for the same row replaces the queued one
            self._pending.remove(previous)
        self._seq += 1
        record = _Record(self._seq, row, material, bin_id, value, kind)
        self._pending.append(record)
        self._last_pending[key] = record

    def _promote_pending(self) -> None:
        self._log.extend(self._pending)
        for record in self._pending:
            self._last_signed[(record.row, record.material)] = record
        self._pending.clear()
        self._last_pending.clear()

    def _find_live(self, key: tuple[int, int]) -> tuple[int, int, int] | None:
        row, material = key
        hits = np.flatnonzero((self._rows == row) & (self._materials == material))
        if hits.size == 0:
            return None
        idx = int(hits[0])
        return idx, int(self._bins[idx]), int(self._values[idx])

    def _insert_live(self, record: _Record) -> None:
        self._rows = np.append(self._rows, record.row)
        self._materials = np.append(self._materials, record.material)
        self._bins = np.append(self._bins, record.bin_id)
        self._values = self._append_value(self._values, record.value)

    def _append_value(
        self,
        values: npt.NDArray[np.integer],
        value: int,
    ) -> npt.NDArray[np.integer]:
        """Append one value in the column's own dtype.

        A bare ``np.append`` would put a python int scalar on as int64, and
        concatenating uint64 with int64 promotes the column to float64, which
        rounds the large uint64 readings this audit exists to protect.
        """
        return np.append(values, np.asarray(value, dtype=values.dtype))

    def _delete_live(self, idx: int) -> None:
        keep = np.ones(self._rows.size, dtype=bool)
        keep[idx] = False
        self._rows = self._rows[keep]
        self._materials = self._materials[keep]
        self._bins = self._bins[keep]
        self._values = self._values[keep]

    def _require_signed(self, action: str) -> None:
        if self._version == 0:
            raise ValueError(f"cannot {action} before the first signing")

    @staticmethod
    def _as_1d_int(name: str, values: npt.NDArray[np.integer] | Sequence[int]) -> npt.NDArray[np.int64]:
        array = np.asarray(values, dtype=np.int64)
        if array.ndim != 1:
            raise ValueError(f"{name} must be a 1-D array")
        return array

    @staticmethod
    def _shard_labels(shards: npt.NDArray[np.generic] | Sequence[object] | object, size: int) -> list[object]:
        if shards is None:
            return [None] * size
        if (isinstance(shards, np.ndarray) and shards.ndim == 1) or isinstance(shards, (list, tuple)):
            labels = list(shards)
            if len(labels) != size:
                raise ValueError("shards must have the same length as rows")
            return labels
        return [shards] * size
