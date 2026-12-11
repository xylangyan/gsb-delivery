# BSD 3-Clause License; see https://github.com/scikit-hep/uproot/blob/main/LICENSE

"""Event register (事件册): join claimed event segments with calibration rows.

The register keeps one immutable positional grid (全册格) for a roll (卷) of
event claims (领件). Every claim hands over an original row count (原条数);
filtered events, missing-tree segments and width-mismatched segments keep their
original grid positions, so later segments never backfill earlier ones.

Calibration rows live in ROOT TTrees ("books"). An approved routing graph
binds accepted grid cells to candidate calibration rows. The assignment
optimiser enforces compatibility, permission, one-physical-row-one-match
uniqueness and an issue cap, and prefers plans that touch the fewest physical
TBaskets (with the approved priority order as the tie-break). The finished
register records the adopted original basket (原篮) and original row (原行)
for every match.

Only TBaskets that contain at least one adopted row are fetched, each at most
once per round; other rows in a fetched compressed block may be read along
with it but are never counted as matches.
"""

from __future__ import annotations

import bisect
import contextlib
import csv
import dataclasses
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

import uproot

__all__ = [
    "Approval",
    "Assignment",
    "BasketReadTrace",
    "CalRow",
    "CalibrationRegistry",
    "CalibrationSeed",
    "CalibrationSourceSpec",
    "CellRecord",
    "ClaimSpec",
    "CompatibilityGraph",
    "EventBook",
    "EventBookResult",
    "EventRegister",
    "RegisterResult",
    "build_event_book",
    "build_event_register",
    "create_event_book",
    "iter_event_batches",
]

CELL_STATUS_ACCEPTED = "accepted"
CELL_STATUS_FILTERED = "filtered"
CELL_STATUS_PLACEHOLDER = "placeholder"
CELL_STATUS_MISSING_TREE = "missing_tree"
CELL_STATUS_WIDTH_MISMATCH = "width_mismatch"

CLAIM_OK = "ok"
CLAIM_MISSING_TREE = "missing_tree"
CLAIM_PLACEHOLDER_ONLY = "placeholder_only"
CLAIM_WIDTH_MISMATCH = "width_mismatch"
CLAIM_ERROR = "error"

MATCHED = "matched"
MISSING_CALIBRATION = "missing_calibration"

_BIG_PRIORITY_RANK = 10**9


def _json_default(value: Any) -> Any:
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, (Path,)):
        return str(value)
    if dataclasses.is_dataclass(value):
        return dataclasses.asdict(value)
    return str(value)


def _to_plain(value: Any) -> Any:
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, Path):
        return str(value)
    if dataclasses.is_dataclass(value):
        return {key: _to_plain(item) for key, item in dataclasses.asdict(value).items()}
    if isinstance(value, Mapping):
        return {str(key): _to_plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_plain(item) for item in value]
    return value


def _decode_scalar(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, np.bytes_):
        return bytes(value).decode("utf-8", errors="replace")
    return str(value)


class Approval:
    """An event-value acceptance rule (批准).

    The default constructor builds a strict ``value > threshold`` rule; use the
    class methods for the other supported forms. Interval rules are inclusive
    at both ends by default ("1.5 到 2.5" includes the endpoints).
    """

    def __init__(
        self,
        kind: str = "gt",
        threshold: float | None = None,
        low: float | None = None,
        high: float | None = None,
        *,
        inclusive: bool = True,
        name: str | None = None,
    ) -> None:
        self.kind = kind
        self.threshold = threshold
        self.low = low
        self.high = high
        self.inclusive = inclusive
        self.name = name or kind

    @classmethod
    def greater_than(cls, threshold: float, *, name: str = "value > {0}") -> Approval:
        return cls("gt", threshold=float(threshold), name=name.format(threshold))

    @classmethod
    def greater_or_equal(cls, threshold: float) -> Approval:
        return cls("ge", threshold=float(threshold), name=f"value >= {threshold}")

    @classmethod
    def less_than(cls, threshold: float) -> Approval:
        return cls("lt", threshold=float(threshold), name=f"value < {threshold}")

    @classmethod
    def between(cls, low: float, high: float, *, inclusive: bool = True) -> Approval:
        return cls(
            "between",
            low=float(low),
            high=float(high),
            inclusive=inclusive,
            name=f"{low} <= value <= {high}"
            if inclusive
            else f"{low} < value < {high}",
        )

    def accepts(self, value: Any) -> bool:
        if value is None:
            return False
        try:
            number = float(value)
        except (TypeError, ValueError):
            return False
        if not np.isfinite(number):
            return False
        if self.kind == "gt":
            return number > float(self.threshold)
        if self.kind == "ge":
            return number >= float(self.threshold)
        if self.kind == "lt":
            return number < float(self.threshold)
        if self.kind == "le":
            return number <= float(self.threshold)
        if self.kind == "between":
            if self.inclusive:
                return float(self.low) <= number <= float(self.high)
            return float(self.low) < number < float(self.high)
        if self.kind == "always":
            return True
        raise ValueError(f"unknown approval kind: {self.kind!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "threshold": self.threshold,
            "low": self.low,
            "high": self.high,
            "inclusive": self.inclusive,
            "name": self.name,
        }


@dataclass
class ClaimSpec:
    """One handover (领件) in registration order.

    Parameters
    ----------
    label:
        The claim label used in the scenario narrative (e.g. ``"A"``, ``"B"``).
    source:
        ROOT file path backing the main-tree segment. ``None`` means no physical
        file was handed over (a pure missing-tree segment).
    tree:
        Name of the main TTree inside ``source``.
    original_count:
        The original row count (原条数) handed over by this claim. When omitted
        and the tree is readable, the tree's entry count is used.
    placeholder_count:
        Cell span reserved by a missing / suspended segment. Defaults to
        ``original_count``.
    expected_width:
        Registered measured-value width per row (1 for a scalar ``value``
        branch, ``n`` for a fixed-width array branch). A readable segment whose
        actual width differs is suspended in place.
    value_branch / key_branch / options_branch:
        Branch names carrying the measured value, an optional exact join key
        and an optional pipe/comma separated candidate list.
    require_tree:
        If True (default), a missing tree is recorded as ``missing_tree``; the
        segment still reserves its span.
    """

    label: str
    source: str | Path | None = None
    tree: str = "events"
    original_count: int | None = None
    placeholder_count: int | None = None
    expected_width: int = 1
    value_branch: str = "value"
    key_branch: str = "cal_key"
    options_branch: str = "cal_options"
    read_mode: str = "arrays"
    note: str | None = None


@dataclass
class CellRecord:
    """One slot of the immutable full-book grid (全册格)."""

    cell: int
    claim_seq: int
    claim_label: str
    local_row: int | None
    original_count: int
    kind: str
    disposition: str
    value: float | None = None
    cal_key: str | None = None
    width: int | None = None
    source: str | None = None
    tree: str | None = None
    claim_status: str = CLAIM_OK
    detail: str | None = None

    @property
    def is_accepted(self) -> bool:
        return self.disposition == CELL_STATUS_ACCEPTED


@dataclass(frozen=True)
class BasketCoordinate:
    """Physical location of a calibration row in a TBasket."""

    book: str
    file: str
    tree: str
    basket: int
    row_in_basket: int
    global_row: int

    @property
    def basket_key(self) -> tuple[str, str, str, int]:
        return (self.book, self.file, self.tree, self.basket)


@dataclass
class CalRow:
    """A physical calibration row with its original basket/row coordinates."""

    row_id: str
    book: str
    file: str
    tree: str
    global_row: int
    basket: int
    row_in_basket: int
    label: str | None = None
    cal_value: Any = None
    key: str | None = None
    permitted: bool = True

    @property
    def basket_key(self) -> tuple[str, str, str, int]:
        return (self.book, str(self.file), self.tree, self.basket)

    def coordinate(self) -> BasketCoordinate:
        return BasketCoordinate(
            book=self.book,
            file=str(self.file),
            tree=self.tree,
            basket=self.basket,
            row_in_basket=self.row_in_basket,
            global_row=self.global_row,
        )


@dataclass
class CalibrationSourceSpec:
    """A calibration ROOT book (左册/右册) and its branch layout."""

    book: str
    path: str | Path
    tree: str = "cal"
    id_branch: str = "cal_id"
    label_branch: str = "label"
    value_branch: str = "cal_value"
    key_branch: str = "key"
    permitted_ids: Sequence[str] | None = None

    def is_permitted(self, row_id: str) -> bool:
        return self.permitted_ids is None or row_id in set(self.permitted_ids)


@dataclass
class CalibrationSeed:
    """Registration-ledger entry tying a calibration row id to a tree entry."""

    row_id: str
    book: str
    global_row: int
    label: str | None = None
    key: str | None = None


class CalibrationRegistry:
    """In-memory registration of calibration row identities and entry positions."""

    def __init__(self, seeds: Sequence[CalibrationSeed] = ()) -> None:
        self._seeds: list[CalibrationSeed] = list(seeds)

    def register(self, seed: CalibrationSeed) -> None:
        self._seeds.append(seed)

    @property
    def seeds(self) -> list[CalibrationSeed]:
        return list(self._seeds)


@dataclass
class CompatibilityGraph:
    """Approved routing: grid cell -> candidate calibration row ids in order.

    ``routing`` keys are full-book cell numbers. When omitted, the builder
    derives candidates from each accepted event's ``cal_options`` / ``cal_key``
    branch. ``priority`` is the approved global row-id preference order used as
    the optimisation tie-break (e.g. ``["L0", "L2", "R0", "R1"]``).
    """

    routing: Mapping[int, Sequence[str]] = field(default_factory=dict)
    priority: Sequence[str] = ()
    max_issues: int | None = None
    basket_preference: str = "min_baskets"


@dataclass
class Assignment:
    """A finished cell-to-calibration match with physical provenance."""

    cell: int
    claim_seq: int
    local_row: int
    value: float | None
    row_id: str
    status: str
    candidates: list[str] = field(default_factory=list)
    cal_label: str | None = None
    cal_value: Any = None
    book: str | None = None
    file: str | None = None
    tree: str | None = None
    basket: int | None = None
    row_in_basket: int | None = None
    global_row: int | None = None
    detail: str | None = None

    @property
    def basket_key(self) -> tuple[str, str, str, int] | None:
        if (
            self.book is None
            or self.file is None
            or self.tree is None
            or self.basket is None
        ):
            return None
        return (self.book, self.file, self.tree, self.basket)


@dataclass
class ClaimReport:
    seq: int
    label: str
    source: str | None
    tree: str
    original_count: int
    span: int
    status: str
    cell_start: int
    cell_stop: int
    actual_width: int | None = None
    declared_width: int | None = None
    source_error: str | None = None


@dataclass
class BasketFetchRecord:
    book: str
    file: str
    tree: str
    branch: str
    basket: int
    entry_start: int
    entry_stop: int
    requested_ranges: list[tuple[int, int]] = field(default_factory=list)
    fetch_count: int = 0


class BasketReadTrace:
    """Counts raw source chunk requests and logical basket-column fetches."""

    def __init__(self) -> None:
        self.chunk_reads: list[tuple[str, int, int]] = []
        self.fetch_records: dict[tuple[str, str, str, str, int], BasketFetchRecord] = {}
        self._patched_sources: list[Any] = []

    def attach(self, file_handle: Any, book: str) -> None:
        source = file_handle.source
        if getattr(source, "_eventbook_traced", False):
            return
        original_chunk = source.chunk
        original_chunks = source.chunks
        trace = self

        def traced_chunk(start: int, stop: int) -> Any:
            trace.chunk_reads.append((book, int(start), int(stop)))
            return original_chunk(start, stop)

        def traced_chunks(ranges: Any, **kwargs: Any) -> Any:
            for item in ranges:
                trace.chunk_reads.append((book, int(item[0]), int(item[1])))
            return original_chunks(ranges, **kwargs)

        source.chunk = traced_chunk
        source.chunks = traced_chunks
        source._eventbook_traced = True
        self._patched_sources.append(source)

    def record_fetch(
        self,
        *,
        book: str,
        file: str,
        tree: str,
        branch: str,
        basket: int,
        entry_start: int,
        entry_stop: int,
        requested_ranges: Sequence[tuple[int, int]],
    ) -> BasketFetchRecord:
        key = (book, file, tree, branch, basket)
        record = self.fetch_records.get(key)
        if record is None:
            record = BasketFetchRecord(
                book=book,
                file=file,
                tree=tree,
                branch=branch,
                basket=basket,
                entry_start=entry_start,
                entry_stop=entry_stop,
            )
            self.fetch_records[key] = record
        record.fetch_count += 1
        record.requested_ranges.extend(requested_ranges)
        return record

    def basket_byte_ranges(self, branch: Any) -> dict[int, tuple[int, int]]:
        result: dict[int, tuple[int, int]] = {}
        seek = branch.member("fBasketSeek")
        for basket_num in range(branch._num_normal_baskets):
            start = int(seek[basket_num])
            stop = start + int(branch.basket_compressed_bytes(basket_num))
            result[basket_num] = (start, stop)
        return result

    def requested_basket_numbers(self, branch: Any, book: str) -> dict[int, int]:
        """Map raw chunk reads onto this branch's basket ranges; count hits."""
        ranges = self.basket_byte_ranges(branch)
        counts: dict[int, int] = dict.fromkeys(ranges, 0)
        for trace_book, start, stop in self.chunk_reads:
            if trace_book != book:
                continue
            for basket_num, (basket_start, basket_stop) in ranges.items():
                if (start, stop) == (basket_start, basket_stop):
                    counts[basket_num] += 1
                    break
        return {num: count for num, count in counts.items() if count > 0}


@dataclass
class RegisterResult:
    roll_id: str
    approval: dict[str, Any]
    claims: list[ClaimReport]
    cells: list[CellRecord]
    assignments: list[Assignment]
    trace: BasketReadTrace | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def accepted_cells(self) -> list[int]:
        return [cell.cell for cell in self.cells if cell.is_accepted]

    @property
    def matched(self) -> list[Assignment]:
        return [item for item in self.assignments if item.status == MATCHED]

    @property
    def missing(self) -> list[Assignment]:
        return [item for item in self.assignments if item.status == MISSING_CALIBRATION]

    @property
    def used_basket_keys(self) -> list[tuple[str, str, str, int]]:
        seen: set[tuple[str, str, str, int]] = set()
        ordered: list[tuple[str, str, str, int]] = []
        for item in self.matched:
            key = item.basket_key
            if key is not None and key not in seen:
                seen.add(key)
                ordered.append(key)
        return ordered

    def to_dict(self, *, include_trace: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {
            "roll_id": self.roll_id,
            "approval": self.approval,
            "accepted_cells": self.accepted_cells,
            "claims": [_to_plain(claim) for claim in self.claims],
            "cells": [_to_plain(cell) for cell in self.cells],
            "assignments": [_to_plain(item) for item in self.assignments],
            "summary": {
                "total_grid_cells": len(self.cells),
                "accepted_events": len(self.accepted_cells),
                "matched_calibrations": len(self.matched),
                "missing_calibrations": len(self.missing),
                "issues": len(self.matched),
                "used_baskets": len(self.used_basket_keys),
                "used_basket_keys": [list(key) for key in self.used_basket_keys],
            },
            "notes": list(self.notes),
        }
        if include_trace and self.trace is not None:
            data["read_trace"] = {
                "chunk_reads": [list(item) for item in self.trace.chunk_reads],
                "basket_fetches": [
                    _to_plain(record) for record in self.trace.fetch_records.values()
                ],
            }
        return data

    def write_json(self, path: str | Path, *, include_trace: bool = True) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                self.to_dict(include_trace=include_trace), ensure_ascii=False, indent=2
            )
            + "\n",
            encoding="utf-8",
        )
        return path

    def write_csv(self, path: str | Path) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        columns = [
            "cell",
            "claim_seq",
            "claim_label",
            "local_row",
            "value",
            "status",
            "row_id",
            "cal_label",
            "book",
            "cal_file",
            "cal_tree",
            "basket",
            "row_in_basket",
            "global_row",
            "cal_value",
            "detail",
        ]
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=columns)
            writer.writeheader()
            for item in self.assignments:
                writer.writerow(
                    {
                        "cell": item.cell,
                        "claim_seq": item.claim_seq,
                        "claim_label": next(
                            (
                                cell.claim_label
                                for cell in self.cells
                                if cell.cell == item.cell
                            ),
                            "",
                        ),
                        "local_row": item.local_row,
                        "value": item.value,
                        "status": item.status,
                        "row_id": item.row_id,
                        "cal_label": item.cal_label,
                        "book": item.book,
                        "cal_file": item.file,
                        "cal_tree": item.tree,
                        "basket": item.basket,
                        "row_in_basket": item.row_in_basket,
                        "global_row": item.global_row,
                        "cal_value": ""
                        if item.cal_value is None
                        else _json_default(item.cal_value),
                        "detail": item.detail or "",
                    }
                )
        return path

    def report_text(self) -> str:
        lines = [
            f"事件册 {self.roll_id}",
            f"批准: {self.approval.get('name', self.approval.get('kind'))}",
        ]
        lines.append("领件次序:")
        for claim in self.claims:
            lines.append(
                f"  #{claim.seq} {claim.label} 原条数={claim.original_count} "
                f"格位=[{claim.cell_start},{claim.cell_stop}) 状态={claim.status}"
            )
        lines.append(f"全册格号(收): {self.accepted_cells}")
        lines.append("配准结果:")
        for item in self.assignments:
            if item.status == MATCHED:
                lines.append(
                    f"  格 {item.cell}: 领件#{item.claim_seq} 本地行 {item.local_row} "
                    f"测值={item.value} -> {item.cal_label or item.row_id}({item.row_id}) "
                    f"原册={item.book} 原篮={item.basket} 原行={item.global_row}"
                    f"(篮内行 {item.row_in_basket}) {Path(item.file).name if item.file else ''}"
                )
            else:
                lines.append(f"  格 {item.cell}: 缺校准 ({item.row_id})")
        lines.append(
            f"合计: 收 {len(self.accepted_cells)} 格, 配 {len(self.matched)} 件, "
            f"缺 {len(self.missing)} 格, 实际读取篮 {len(self.used_basket_keys)} 个"
        )
        return "\n".join(lines) + "\n"


def iter_event_batches(
    tree: Any,
    *,
    value_branch: str = "value",
    key_branch: str | None = "cal_key",
    options_branch: str | None = "cal_options",
    step_size: int = 1024,
    library: str = "np",
) -> Iterable[dict[str, np.ndarray | list[str | None]]]:
    """Ordinary Uproot ``tree.iterate`` over the event columns (legacy path).

    Yields batches with local (batch-relative) arrays plus ``_entry_start``.
    This keeps the classic iteration/report workflow available alongside the
    positional register builder.
    """

    expressions = [value_branch]
    if key_branch and key_branch in tree.keys():
        expressions.append(key_branch)
    if options_branch and options_branch in tree.keys():
        expressions.append(options_branch)
    entry_offset = 0
    for batch in tree.iterate(
        expressions=expressions,
        library=library,
        step_size=step_size,
    ):
        result: dict[str, Any] = {"_entry_start": entry_offset}
        result[value_branch] = np.asarray(batch[value_branch])
        if key_branch in expressions:
            result[key_branch] = [
                _decode_scalar(item)
                for item in np.asarray(batch[key_branch], dtype=object)
            ]
        if options_branch in expressions:
            result[options_branch] = [
                _decode_scalar(item)
                for item in np.asarray(batch[options_branch], dtype=object)
            ]
        entry_offset += len(result[value_branch])
        yield result


def _event_width(values: np.ndarray) -> int:
    array = np.asarray(values)
    if array.ndim >= 2:
        return int(array.shape[1])
    return 1


def _parse_options(raw: Any) -> list[str]:
    if raw is None:
        return []
    text = _decode_scalar(raw) or ""
    return [part.strip() for part in text.replace("|", ",").split(",") if part.strip()]


class EventBook:
    """Build one event register from ordered claims and calibration sources."""

    def __init__(
        self,
        roll_id: str,
        claims: Sequence[ClaimSpec],
        approval: Approval,
        *,
        calibration_sources: Sequence[CalibrationSourceSpec] = (),
        registry: CalibrationRegistry | None = None,
        graph: CompatibilityGraph | None = None,
        trace_reads: bool = True,
    ) -> None:
        self.roll_id = roll_id
        self.claims = list(claims)
        self.approval = approval
        self.calibration_sources = list(calibration_sources)
        self.registry = registry or CalibrationRegistry()
        self.graph = graph or CompatibilityGraph()
        self.trace = BasketReadTrace() if trace_reads else None
        self._cal_handles: dict[str, tuple[Any, Any]] = {}
        self._basket_column_cache: dict[tuple[str, str, str, int, str], np.ndarray] = {}
        self.notes: list[str] = []

    # ------------------------------------------------------------------ events

    def _read_claim_events(
        self, spec: ClaimSpec, seq: int
    ) -> tuple[
        ClaimReport,
        list[CellRecord],
        np.ndarray,
        list[str | None],
        list[list[str]],
    ]:
        cell_start = int(getattr(self, "_grid_cursor", 0))
        report = ClaimReport(
            seq=seq,
            label=spec.label,
            source=str(spec.source) if spec.source is not None else None,
            tree=spec.tree,
            original_count=spec.original_count or 0,
            span=spec.original_count or spec.placeholder_count or 0,
            status=CLAIM_OK,
            cell_start=cell_start,
            cell_stop=cell_start,
            declared_width=spec.expected_width,
        )
        cells: list[CellRecord] = []

        if spec.source is None:
            span = int(spec.placeholder_count or spec.original_count or 0)
            report.status = CLAIM_MISSING_TREE
            report.span = span
            report.original_count = int(spec.original_count or span)
            report.source_error = "no physical source handed over"
            cells = self._placeholder_cells(
                spec,
                seq,
                cell_start,
                span,
                CELL_STATUS_MISSING_TREE,
                report.source_error,
            )
            report.cell_stop = cell_start + span
            return report, cells, np.asarray([]), [], []

        try:
            root = uproot.open(spec.source)
        except Exception as exc:
            span = int(spec.placeholder_count or spec.original_count or 0)
            report.status = CLAIM_MISSING_TREE
            report.span = span
            report.original_count = int(spec.original_count or span)
            report.source_error = f"{type(exc).__name__}: {exc}"
            cells = self._placeholder_cells(
                spec,
                seq,
                cell_start,
                span,
                CELL_STATUS_MISSING_TREE,
                report.source_error,
            )
            report.cell_stop = cell_start + span
            return report, cells, np.asarray([]), [], []

        try:
            try:
                tree = root[spec.tree]
            except Exception as exc:
                span = int(spec.placeholder_count or spec.original_count or 0)
                report.status = CLAIM_MISSING_TREE
                report.span = span
                report.original_count = int(spec.original_count or span)
                report.source_error = (
                    f"tree {spec.tree!r} absent: {type(exc).__name__}: {exc}"
                )
                cells = self._placeholder_cells(
                    spec,
                    seq,
                    cell_start,
                    span,
                    CELL_STATUS_MISSING_TREE,
                    report.source_error,
                )
                report.cell_stop = cell_start + span
                return report, cells, np.asarray([]), [], []

            try:
                values, keys, options = self._read_event_columns(tree, spec)
            except Exception as exc:
                span = int(
                    spec.placeholder_count
                    or spec.original_count
                    or int(tree.num_entries)
                )
                report.status = CLAIM_ERROR
                report.span = span
                report.original_count = int(spec.original_count or span)
                report.source_error = f"{type(exc).__name__}: {exc}"
                cells = self._placeholder_cells(
                    spec,
                    seq,
                    cell_start,
                    span,
                    CELL_STATUS_PLACEHOLDER,
                    report.source_error,
                )
                report.cell_stop = cell_start + span
                return report, cells, np.asarray([]), [], []

            actual_width = _event_width(values)
            report.actual_width = actual_width
            row_count = len(values)
            if (
                spec.original_count is not None
                and int(spec.original_count) != row_count
            ):
                self.notes.append(
                    f"claim #{seq} {spec.label}: handed original_count={spec.original_count} "
                    f"but tree has {row_count} rows; using read rows for grid span"
                )
            report.original_count = row_count
            report.span = row_count

            if actual_width != spec.expected_width:
                report.status = CLAIM_WIDTH_MISMATCH
                detail = f"width {actual_width} != registered {spec.expected_width}; segment suspended in place"
                report.source_error = detail
                cells = self._placeholder_cells(
                    spec,
                    seq,
                    cell_start,
                    row_count,
                    CELL_STATUS_WIDTH_MISMATCH,
                    detail,
                    width=actual_width,
                )
                report.cell_stop = cell_start + row_count
                return report, cells, np.asarray([]), [], []

            for local_row, raw_value in enumerate(values):
                value = self._scalar_float(raw_value)
                key = keys[local_row] if local_row < len(keys) else None
                accepted = self.approval.accepts(value)
                cells.append(
                    CellRecord(
                        cell=cell_start + local_row,
                        claim_seq=seq,
                        claim_label=spec.label,
                        local_row=local_row,
                        original_count=row_count,
                        kind="event",
                        disposition=CELL_STATUS_ACCEPTED
                        if accepted
                        else CELL_STATUS_FILTERED,
                        value=value,
                        cal_key=key,
                        width=actual_width,
                        source=str(spec.source),
                        tree=spec.tree,
                        claim_status=CLAIM_OK,
                    )
                )
            report.cell_stop = cell_start + row_count
            return report, cells, values, keys, options
        finally:
            with contextlib.suppress(Exception):
                root.close()

    def _read_event_columns(
        self, tree: Any, spec: ClaimSpec
    ) -> tuple[np.ndarray, list[str | None], list[list[str]]]:
        available = set(tree.keys())
        value_name = spec.value_branch if spec.value_branch in available else None
        if value_name is None:
            numeric = [
                name
                for name in tree.keys()
                if not name.startswith("_")
                and np.issubdtype(
                    tree[name].interpretation.to_dtype()
                    if hasattr(tree[name].interpretation, "to_dtype")
                    else np.float64,
                    np.number,
                )
            ]
            if not numeric:
                raise ValueError(f"no numeric value branch in tree {spec.tree!r}")
            value_name = numeric[0]

        if spec.read_mode == "iterate":
            batches = list(
                iter_event_batches(
                    tree,
                    value_branch=value_name,
                    key_branch=spec.key_branch
                    if spec.key_branch in available
                    else None,
                    options_branch=spec.options_branch
                    if spec.options_branch in available
                    else None,
                )
            )
            values = (
                np.concatenate([batch[value_name] for batch in batches])
                if batches
                else np.asarray([])
            )
            keys: list[str | None] = []
            options: list[list[str]] = []
            if spec.key_branch in available:
                keys = [
                    key for batch in batches for key in batch.get(spec.key_branch, [])
                ]
            if spec.options_branch in available:
                options = [
                    _parse_options(raw)
                    for batch in batches
                    for raw in batch.get(spec.options_branch, [])
                ]
            return values, keys, options

        value_array = tree[value_name].array(library="np", array_cache=None)
        values = np.asarray(value_array)
        if values.ndim == 0:
            values = values.reshape(1)
        keys = []
        if spec.key_branch in available:
            key_array = tree[spec.key_branch].array(library="np", array_cache=None)
            keys = [
                _decode_scalar(item)
                for item in np.asarray(key_array, dtype=object).tolist()
            ]
        options: list[list[str]] = []
        if spec.options_branch in available:
            option_array = tree[spec.options_branch].array(
                library="np", array_cache=None
            )
            options = [
                _parse_options(item)
                for item in np.asarray(option_array, dtype=object).tolist()
            ]
        return values, keys, options

    @staticmethod
    def _scalar_float(raw: Any) -> float | None:
        if raw is None:
            return None
        if isinstance(raw, np.ndarray):
            if raw.size == 0:
                return None
            raw = raw.reshape(-1)[0]
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    def _placeholder_cells(
        self,
        spec: ClaimSpec,
        seq: int,
        cell_start: int,
        span: int,
        disposition: str,
        detail: str,
        *,
        width: int | None = None,
    ) -> list[CellRecord]:
        return [
            CellRecord(
                cell=cell_start + offset,
                claim_seq=seq,
                claim_label=spec.label,
                local_row=None,
                original_count=int(spec.original_count or span),
                kind="placeholder",
                disposition=disposition,
                width=width,
                source=str(spec.source) if spec.source is not None else None,
                tree=spec.tree,
                claim_status=disposition,
                detail=detail,
            )
            for offset in range(max(span, 0))
        ]

    # ------------------------------------------------------------- calibration

    def _open_calibration_books(self) -> dict[str, CalibrationSourceSpec]:
        handles: dict[str, tuple[Any, Any]] = {}
        for source_spec in self.calibration_sources:
            try:
                root = uproot.open(source_spec.path)
                tree = root[source_spec.tree]
            except Exception as exc:
                self.notes.append(
                    f"calibration book {source_spec.book!r} ({source_spec.path}:{source_spec.tree}) "
                    f"unavailable: {type(exc).__name__}: {exc}"
                )
                continue
            handles[source_spec.book] = (root, tree)
            self._cal_handles[source_spec.book] = (root, tree)
            if self.trace is not None:
                self.trace.attach(tree._file, source_spec.book)
        return handles

    def _resolve_cal_rows(self) -> dict[str, CalRow]:
        rows: dict[str, CalRow] = {}
        source_by_book = {spec.book: spec for spec in self.calibration_sources}
        for seed in self.registry.seeds:
            source_spec = source_by_book.get(seed.book)
            if source_spec is None:
                self.notes.append(
                    f"calibration seed {seed.row_id} references unknown book {seed.book!r}"
                )
                continue
            if seed.book not in self._cal_handles:
                continue
            try:
                _root, tree = self._cal_handles[seed.book]
                id_branch = tree[source_spec.id_branch]
                starts = [
                    int(id_branch.basket_entry_start_stop(num)[0])
                    for num in range(id_branch.num_baskets)
                ]
                stops = [
                    int(id_branch.basket_entry_start_stop(num)[1])
                    for num in range(id_branch.num_baskets)
                ]
                basket = bisect.bisect_right(starts, int(seed.global_row)) - 1
                if basket < 0 or int(seed.global_row) >= stops[basket]:
                    raise ValueError(
                        f"entry {seed.global_row} outside tree {source_spec.path}:{source_spec.tree} "
                        f"({tree.num_entries} entries)"
                    )
                row_in_basket = int(seed.global_row) - starts[basket]
                permitted = source_spec.is_permitted(seed.row_id)
                rows[seed.row_id] = CalRow(
                    row_id=seed.row_id,
                    book=seed.book,
                    file=str(source_spec.path),
                    tree=source_spec.tree,
                    global_row=int(seed.global_row),
                    basket=int(basket),
                    row_in_basket=row_in_basket,
                    label=seed.label,
                    key=seed.key,
                    permitted=permitted,
                )
            except Exception as exc:
                self.notes.append(
                    f"calibration row {seed.row_id} in book {seed.book!r} could not be located: "
                    f"{type(exc).__name__}: {exc}"
                )
        return rows

    def catalog_from_iterate(self) -> list[CalRow]:
        """Build the calibration catalog with the ordinary full-tree iteration.

        This legacy path reads every calibration basket; it is provided so the
        classic workflow and reports keep working and so callers can cross-check
        the targeted basket reader. The main build uses registered coordinates
        and fetches only adopted baskets.
        """

        catalog: list[CalRow] = []
        for source_spec in self.calibration_sources:
            with uproot.open(source_spec.path) as root:
                tree = root[source_spec.tree]
                table = tree.arrays(library="np", array_cache=None)
                ids = [
                    _decode_scalar(item)
                    for item in np.asarray(
                        table[source_spec.id_branch], dtype=object
                    ).tolist()
                ]
                labels = (
                    [
                        _decode_scalar(item)
                        for item in np.asarray(
                            table[source_spec.label_branch], dtype=object
                        ).tolist()
                    ]
                    if source_spec.label_branch in table
                    else [None] * len(ids)
                )
                values = (
                    np.asarray(table[source_spec.value_branch]).tolist()
                    if source_spec.value_branch in table
                    else [None] * len(ids)
                )
                id_branch = tree[source_spec.id_branch]
                starts = [
                    int(id_branch.basket_entry_start_stop(num)[0])
                    for num in range(id_branch.num_baskets)
                ]
                for global_row, row_id in enumerate(ids):
                    basket = bisect.bisect_right(starts, global_row) - 1
                    row_in_basket = global_row - starts[basket]
                    catalog.append(
                        CalRow(
                            row_id=row_id or f"{source_spec.book}:{global_row}",
                            book=source_spec.book,
                            file=str(source_spec.path),
                            tree=source_spec.tree,
                            global_row=global_row,
                            basket=int(basket),
                            row_in_basket=row_in_basket,
                            label=labels[global_row],
                            cal_value=values[global_row],
                            permitted=source_spec.is_permitted(row_id or ""),
                        )
                    )
        return catalog

    def _derive_routing(self, accepted_cells: list[CellRecord]) -> dict[int, list[str]]:
        if self.graph.routing:
            return {
                int(cell): list(candidates)
                for cell, candidates in self.graph.routing.items()
            }
        routing: dict[int, list[str]] = {}
        for cell in accepted_cells:
            candidates: list[str] = []
            if cell.cal_key:
                candidates.append(cell.cal_key)
            options = getattr(cell, "_cal_options", None)
            if options:
                for option in options:
                    if option not in candidates:
                        candidates.append(option)
            routing[cell.cell] = candidates
        return routing

    def _optimize(
        self,
        accepted_cells: list[CellRecord],
        routing: Mapping[int, Sequence[str]],
        rows: Mapping[str, CalRow],
    ) -> dict[int, str]:
        priority = list(self.graph.priority)
        rank = {row_id: index for index, row_id in enumerate(priority)}
        cap = self.graph.max_issues
        if cap is None:
            cap = len(accepted_cells)

        cell_order = [cell.cell for cell in accepted_cells]
        candidates_by_cell: dict[int, list[str]] = {}
        for cell_number in cell_order:
            candidates_by_cell[cell_number] = [
                row_id
                for row_id in routing.get(cell_number, [])
                if row_id in rows and rows[row_id].permitted
            ]

        best: dict[int, str] | None = None
        best_key: tuple[Any, ...] | None = None
        assignment: dict[int, str] = {}
        used_rows: set[str] = set()

        def score(
            mapping: Mapping[int, str],
        ) -> tuple[int, int, tuple[int, ...], tuple[tuple[int, str], ...]]:
            adopted = list(mapping.values())
            basket_count = len({rows[row_id].basket_key for row_id in adopted})
            priority_tuple = tuple(
                sorted(rank.get(row_id, _BIG_PRIORITY_RANK) for row_id in adopted)
            )
            deterministic = tuple(
                sorted((cell, row_id) for cell, row_id in mapping.items())
            )
            return (-len(mapping), basket_count, priority_tuple, deterministic)

        def dfs(index: int, issued: int) -> None:
            nonlocal best, best_key
            if issued > cap:
                return
            if index == len(cell_order):
                if assignment:
                    key = score(assignment)
                    if best_key is None or key < best_key:
                        best_key = key
                        best = dict(assignment)
                return
            cell_number = cell_order[index]
            dfs(index + 1, issued)
            for row_id in candidates_by_cell[cell_number]:
                if row_id in used_rows:
                    continue
                used_rows.add(row_id)
                assignment[cell_number] = row_id
                dfs(index + 1, issued + 1)
                del assignment[cell_number]
                used_rows.remove(row_id)

        dfs(0, 0)
        return best or {}

    def _fetch_adopted_fields(
        self, plan: Mapping[int, str], rows: Mapping[str, CalRow]
    ) -> None:
        for cell_number, row_id in plan.items():
            try:
                row = rows[row_id]
                _root, tree = self._cal_handles[row.book]
                source_spec = next(
                    spec for spec in self.calibration_sources if spec.book == row.book
                )
                fields: dict[str, Any] = {}
                for branch_name, attribute in (
                    (source_spec.id_branch, "id"),
                    (source_spec.label_branch, "label"),
                    (source_spec.value_branch, "value"),
                    (source_spec.key_branch, "key"),
                ):
                    try:
                        array = self._read_basket_column(row, tree, branch_name)
                    except Exception as exc:
                        self.notes.append(
                            f"cell {cell_number}: cannot read {branch_name} basket {row.basket}: "
                            f"{type(exc).__name__}: {exc}"
                        )
                        continue
                    if row.row_in_basket < len(array):
                        fields[attribute] = array[row.row_in_basket]
                fetched_id = _decode_scalar(fields.get("id"))
                if fetched_id is not None and fetched_id != row.row_id:
                    self.notes.append(
                        f"cell {cell_number}: registry id {row.row_id!r} does not match basket row id "
                        f"{fetched_id!r} at {row.file}:{row.tree} basket {row.basket} "
                        f"row {row.row_in_basket}"
                    )
                if "label" in fields and fields["label"] is not None:
                    row.label = _decode_scalar(fields["label"])
                if "value" in fields and fields["value"] is not None:
                    row.cal_value = _to_plain(fields["value"])
                if "key" in fields and fields["key"] is not None:
                    row.key = _decode_scalar(fields["key"])
            except Exception as exc:
                self.notes.append(
                    f"cell {cell_number}: calibration row {row_id!r} enrichment failed: "
                    f"{type(exc).__name__}: {exc}"
                )

    def _read_basket_column(
        self, row: CalRow, tree: Any, branch_name: str
    ) -> np.ndarray:
        cache_key = (row.book, row.file, row.tree, row.basket, branch_name)
        cached = self._basket_column_cache.get(cache_key)
        if cached is not None:
            return cached
        branch = tree[branch_name]
        entry_start, entry_stop = branch.basket_entry_start_stop(row.basket)
        entry_start, entry_stop = int(entry_start), int(entry_stop)
        array = np.asarray(
            branch.array(
                library="np",
                entry_start=entry_start,
                entry_stop=entry_stop,
                array_cache=None,
            )
        )
        requested: list[tuple[int, int]] = []
        if self.trace is not None:
            ranges = self.trace.basket_byte_ranges(branch)
            if row.basket in ranges:
                requested.append(ranges[row.basket])
            self.trace.record_fetch(
                book=row.book,
                file=row.file,
                tree=row.tree,
                branch=branch_name,
                basket=row.basket,
                entry_start=entry_start,
                entry_stop=entry_stop,
                requested_ranges=requested,
            )
        self._basket_column_cache[cache_key] = array
        return array

    # ------------------------------------------------------------------ build

    def build(self) -> RegisterResult:
        grid_cells: list[CellRecord] = []
        claims: list[ClaimReport] = []
        cursor = 0
        for seq, spec in enumerate(self.claims, start=1):
            self._grid_cursor = cursor
            report, cells, _values, _keys, options = self._read_claim_events(spec, seq)
            claims.append(report)
            grid_cells.extend(cells)
            for cell in cells:
                if cell.local_row is not None and cell.local_row < len(options):
                    cell._cal_options = options[cell.local_row]
            cursor = report.cell_stop

        accepted = [cell for cell in grid_cells if cell.is_accepted]
        routing = self._derive_routing(accepted)

        assignments: list[Assignment] = []
        rows: dict[str, CalRow] = {}
        plan: dict[int, str] = {}
        if self.calibration_sources:
            self._open_calibration_books()
            try:
                rows = self._resolve_cal_rows()
                plan = self._optimize(accepted, routing, rows)
                self._fetch_adopted_fields(plan, rows)
            finally:
                for root, _tree in self._cal_handles.values():
                    with contextlib.suppress(Exception):
                        root.close()
                self._cal_handles.clear()

        accepted_by_cell = {cell.cell: cell for cell in accepted}
        routed_cells = set(routing) | set(accepted_by_cell)
        for cell_number in sorted(routed_cells):
            cell = accepted_by_cell.get(cell_number)
            if cell is None:
                continue
            candidates = routing.get(cell_number, [])
            chosen = plan.get(cell_number)
            if chosen is None or chosen not in rows:
                missing_id = (
                    candidates[0] if candidates else "(no approved calibration)"
                )
                assignments.append(
                    Assignment(
                        cell=cell_number,
                        claim_seq=cell.claim_seq,
                        local_row=int(cell.local_row or 0),
                        value=cell.value,
                        row_id=missing_id,
                        status=MISSING_CALIBRATION,
                        candidates=list(candidates),
                        detail="no permitted physical calibration row could be assigned",
                    )
                )
                continue
            cal = rows[chosen]
            assignments.append(
                Assignment(
                    cell=cell_number,
                    claim_seq=cell.claim_seq,
                    local_row=int(cell.local_row or 0),
                    value=cell.value,
                    row_id=cal.row_id,
                    status=MATCHED,
                    candidates=list(candidates),
                    cal_label=cal.label,
                    cal_value=cal.cal_value,
                    book=cal.book,
                    file=cal.file,
                    tree=cal.tree,
                    basket=cal.basket,
                    row_in_basket=cal.row_in_basket,
                    global_row=cal.global_row,
                )
            )

        assignments.sort(key=lambda item: item.cell)
        return RegisterResult(
            roll_id=self.roll_id,
            approval=self.approval.to_dict(),
            claims=claims,
            cells=grid_cells,
            assignments=assignments,
            trace=self.trace,
            notes=self.notes,
        )


def build_event_book(
    roll_id: str,
    claims: Sequence[ClaimSpec],
    approval: Approval,
    *,
    calibration_sources: Sequence[CalibrationSourceSpec] = (),
    registry: CalibrationRegistry | None = None,
    graph: CompatibilityGraph | None = None,
    trace_reads: bool = True,
) -> RegisterResult:
    """Convenience entry point: construct and build an :class:`EventBook`."""

    return EventBook(
        roll_id,
        claims,
        approval,
        calibration_sources=calibration_sources,
        registry=registry,
        graph=graph,
        trace_reads=trace_reads,
    ).build()


EventRegister = EventBook
EventBookResult = RegisterResult
build_event_register = build_event_book
create_event_book = build_event_book
