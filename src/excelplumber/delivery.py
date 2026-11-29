"""Record delivery: one visible physical Excel row is one record.

Ordinary chunking packs rows independently per column group. A warehouse
that receives a receipt's quantity and its quality note through two
separate jobs needs both groups to cover the same records, needs the
physical Excel row to identify the receipt, and needs enough identifiers
for an out-of-order or restarted consumer to join the parts back together.

The contract implemented here:

* A record is a visible physical row with at least one value actually
  written on it. A row carrying only values filled down from a vertical
  merge is not a record. Physical rows are never renumbered: skipped rows
  leave gaps and are not reported as missing parts.
* Ordinary records are packed into batches that all groups share. A batch
  grows while the next ordinary record still fits every group.
* A record with a text value too long for one chunk is delivered as a
  normal record chunk by its other groups and as text fragments by the
  group that owns the long column.
* A record that cannot fit even the smallest fragment goes to pending
  review; no group sends that record as ordinary data.

Only the open batch and one record being fragmented are held, so a long
table streams in bounded memory.

Record delivery defines its own reversible pipe text, independent of
``ChunkOptions.serializer``: a receiver must be able to split each line
back into fields, which the generic serializers do not guarantee.
"""

from __future__ import annotations

import dataclasses
import hashlib
import re
import unicodedata
from dataclasses import dataclass, field

from .config import ParseOptions, RecordDelivery
from .detectors.boundaries import TableRegion, scan_regions
from .detectors.profile import ColumnProfile, normalize_cell, profile_column
from .errors import ConfigError
from .models import Chunk, Column, RecordChunkMetadata
from .parser import Row, TableStream
from .readers import open_source
from .tokens import TokenCounter


def _is_populated(value) -> bool:
    return value is not None and (not isinstance(value, str) or value.strip())


def _column_letter(index: int) -> str:
    letters = ""
    n = index + 1
    while n:
        n, rem = divmod(n - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def _cell_ref(row_number: int, col_index: int) -> str:
    """A 1-based Excel reference such as ``A4``."""
    return f"{_column_letter(col_index)}{row_number + 1}"


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def escape_field(value: object) -> str:
    """Escape a value so the pipe serialization preserves it verbatim.

    Backslashes are doubled, pipes become ``\\|``, and newlines become the
    two characters ``\\n``. :func:`unescape_field` is the exact inverse.
    """
    return (
        _text(value)
        .replace("\\", "\\\\")
        .replace("|", "\\|")
        .replace("\r", "\\r")
        .replace("\n", "\\n")
    )


def unescape_field(value: str) -> str:
    """Inverse of :func:`escape_field`; restores newlines and pipes."""
    out: list[str] = []
    i = 0
    while i < len(value):
        ch = value[i]
        if ch == "\\" and i + 1 < len(value):
            nxt = value[i + 1]
            if nxt == "n":
                out.append("\n")
                i += 2
                continue
            if nxt == "r":
                out.append("\r")
                i += 2
                continue
            if nxt in ("\\", "|"):
                out.append(nxt)
                i += 2
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def decode_row(text: str) -> list[str]:
    """Decode one serialized row line back into its field values."""
    return [unescape_field(part) for part in text.split(" | ")]


def _stable_id(*parts: object) -> str:
    digest = hashlib.sha1()
    for part in parts:
        digest.update(str(part).encode("utf-8"))
        digest.update(b"\x1f")
    return digest.hexdigest()[:16]


@dataclass
class _Record:
    number: int  # 0-based physical Excel row
    row: Row

    @property
    def record_id(self) -> str:
        return f"r{self.number + 1}"

    @property
    def row_number(self) -> int:
        return self.number + 1

    def value(self, column: str) -> object:
        return self.row.get(column)

    def cell(self, column: str):
        cells = getattr(self.row, "cells", None) or {}
        return cells.get(column)


@dataclass
class _Group:
    spec: str
    columns: list[str]
    index: int
    header_text: str
    batch: list[_Record] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)


@dataclass
class _Fragment:
    column: str
    value: str
    pieces: list[str]
    context: str

    @property
    def count(self) -> int:
        return len(self.pieces)

    @staticmethod
    def part_id(record: _Record, group: str, column: str, index: int, count: int) -> str:
        return f"{record.record_id}:{group}:{column}#{index + 1}/{count}"


@dataclass
class _Plan:
    kind: str  # "ordinary" | "fragmented" | "pending"
    values: dict
    line: str = ""
    fragments: list[_Fragment] = field(default_factory=list)
    pending_column: str | None = None


class RecordDeliveryChunks:
    """The record-delivery generator used by ``iter_chunks``."""

    def __init__(
        self,
        path,
        delivery: RecordDelivery,
        *,
        opts,
        counter: TokenCounter,
        parse_options: ParseOptions | None = None,
    ) -> None:
        self.path = path
        self.delivery = delivery
        self.opts = opts
        self.counter = counter
        self.parse_options = parse_options or ParseOptions()
        if self.parse_options.sheet not in (None, delivery.sheet):
            raise ConfigError(
                f"ParseOptions.sheet {self.parse_options.sheet!r} conflicts with "
                f"delivery sheet {delivery.sheet!r}"
            )
        if self.parse_options.sheet != delivery.sheet:
            self.parse_options = dataclasses.replace(
                self.parse_options, sheet=delivery.sheet
            )

    # -- streaming entry --------------------------------------------------

    def __iter__(self):
        reader = open_source(self.path, self.parse_options)
        source_file = str(self.path)
        matched = False
        try:
            for sheet in reader.sheets():
                if sheet.name != self.delivery.sheet:
                    continue
                matched = True
                for region in scan_regions(
                    reader.rows(sheet), sheet.name, self.parse_options
                ):
                    stream = self._build_stream(region, source_file)
                    if stream is None:
                        continue
                    yield from self._deliver(stream)
                break
        finally:
            reader.close()
        if not matched:
            raise ConfigError(
                f"sheet {self.delivery.sheet!r} not found in {source_file}"
            )

    # -- header and rows --------------------------------------------------

    def _build_stream(
        self, region: TableRegion, source_file: str
    ) -> TableStream | None:
        header_number = self.delivery.header_index
        header_cells = [
            cell
            for cells in region.rows
            if cells and cells[0].row == header_number
            for cell in cells
        ]
        if not header_cells:
            return None
        header_cells.sort(key=lambda c: c.col)
        # Region splitting already dropped fully blank column runs, so the
        # header cells here name every column the caller may reference.
        names: list[str] = []
        col_index: dict[int, int] = {}
        seen: dict[str, int] = {}
        for pos, cell in enumerate(header_cells):
            name = re.sub(r"\s+", " ", _text(cell.value).strip())
            if not name:
                name = f"column_{pos + 1}"
            key = name.lower()
            if key in seen:
                seen[key] += 1
                name = f"{name}_{seen[key]}"
            else:
                seen[key] = 1
            col_index[cell.col] = pos
            names.append(name)

        data_head = [
            cells for cells in region.rows if cells and cells[0].row > header_number
        ]
        names, col_index, profiles = self._profile(
            region.sheet, names, col_index, data_head
        )
        columns = [
            Column(name=p.name, dtype=p.dtype, unit=p.unit)
            for p in profiles.values()
        ]
        stream = TableStream(
            source_file=source_file,
            sheet_name=region.sheet,
            table_index=region.table_index,
            columns=columns,
            rows=iter(()),
            warnings=[],
            table_name=None,
            row_range=(region.first_row, region.last_row),
            dtypes={p.name: p.dtype for p in profiles.values()},
            units={p.name: p.unit for p in profiles.values() if p.unit},
        )
        stream.rows = self._normalized_rows(
            region, names, col_index, profiles, header_number
        )
        # Remember each resolved name's true 0-based source column, so a
        # provenance entry keeps the real Excel column even when a hidden
        # column sits before it.
        stream.source_columns = {
            names[pos]: col for col, pos in col_index.items() if pos < len(names)
        }
        return stream

    def _profile(self, sheet, names, col_index, data_head):
        sample_cells = data_head[: self.parse_options.profile_sample_rows]
        samples: dict[int, list[object]] = {c: [] for c in col_index}
        for cells in sample_cells:
            for cell in cells:
                if cell.col in samples:
                    samples[cell.col].append(cell.value)
        profiles: dict[int, ColumnProfile] = {}
        names = list(names)
        col_index = dict(col_index)
        for col in sorted(col_index):
            pos = col_index[col]
            profiles[col] = profile_column(
                names[pos], samples.get(col, []), self.parse_options, sheet
            )
        return names, col_index, profiles

    def _normalized_rows(self, region, names, col_index, profiles, header_number):
        names = list(names)
        col_index = dict(col_index)
        profiles = dict(profiles)
        for cells in self._iter_region_cells(region):
            if not cells:
                continue
            number = cells[0].row
            if number <= header_number:
                continue
            if all(
                cell.value is None
                or (isinstance(cell.value, str) and not cell.value.strip())
                for cell in cells
            ):
                continue
            values: dict[str, object] = {name: None for name in names}
            cell_map: dict[str, object] = {}
            for cell in cells:
                pos = col_index.get(cell.col)
                if pos is None:
                    pos = len(names)
                    name = f"column_{pos + 1}"
                    names.append(name)
                    col_index[cell.col] = pos
                    profiles[cell.col] = ColumnProfile(name=name, dtype="text")
                name = names[pos]
                profile = profiles[cell.col]
                value, _warning = normalize_cell(
                    cell.value, profile, region.sheet, cell.row
                )
                if isinstance(cell.value, str) and profile.dtype == "text":
                    # Text must round-trip exactly, including embedded
                    # newlines and pipes. The ordinary normalizer trims and
                    # collapses whitespace, which is right for chunk text
                    # but wrong for a field a receiver must reassemble.
                    value = cell.value if cell.value.strip() else None
                if (
                    cell.merged_from is not None
                    and self.parse_options.merge_policy == "blank"
                ):
                    value = None
                values[name] = value
                cell_map[name] = cell
            yield Row(values, number, cell_map)

    @staticmethod
    def _iter_region_cells(region: TableRegion):
        for cells in region.rows:
            yield cells
        yield from region.rest

    # -- delivery ---------------------------------------------------------

    def _deliver(self, stream: TableStream):
        self._source_file = stream.source_file
        self._sheet_name = stream.sheet_name
        self._dtypes = stream.dtypes
        self._units = stream.units
        self._column_index = {c.name: i for i, c in enumerate(stream.columns)}
        # True source column per resolved name. Enumeration order is not the
        # same as physical column order when hidden columns were skipped.
        self._source_columns = dict(getattr(stream, "source_columns", {}) or {})
        self._groups = self._build_groups(stream.columns)
        self._batch_plans: dict[int, list[_Plan]] = {}

        for row in stream.rows:
            record = self._record(row)
            if record is None:
                continue
            yield from self._offer(record)
        yield from self._flush()

    def _build_groups(self, columns: list[Column]) -> list[_Group]:
        available = {c.name for c in columns}
        key = self.delivery.key_column
        if key not in available:
            raise ConfigError(
                f"key column {key!r} not in sheet {self.delivery.sheet!r}; "
                f"columns are {sorted(available)}"
            )
        groups: list[_Group] = []
        seen: set[str] = set()
        for i, (name, cols, _named) in enumerate(self.delivery.group_specs):
            missing = [c for c in cols if c not in available]
            if missing:
                raise ConfigError(
                    f"group {name!r} names column(s) {missing} not present in "
                    f"sheet {self.delivery.sheet!r}"
                )
            if key in cols:
                raise ConfigError(
                    f"group {name!r} repeats the key column {key!r}; it is "
                    "added automatically"
                )
            overlap = seen.intersection(cols)
            if overlap:
                raise ConfigError(
                    f"column(s) {sorted(overlap)} appear in more than one group"
                )
            seen.update(cols)
            full = [key, *cols]
            groups.append(
                _Group(
                    spec=name,
                    columns=full,
                    index=i,
                    header_text=f"Table: {self._sheet_name}\n" + " | ".join(full),
                )
            )
        return groups

    def _source_column(self, name: str) -> int:
        """The 0-based Excel column for a resolved name."""
        col = self._source_columns.get(name)
        if col is not None:
            return col
        return self._column_index.get(name, 0)

    def _record(self, row: Row) -> _Record | None:
        key = self.delivery.key_column
        if not _is_populated(row.get(key)):
            return None
        # A row carrying only a value filled down from a vertical merge has
        # no receipt detail of its own and is not a record.
        if getattr(row, "has_detail", None) is False:
            return None
        number = getattr(row, "number", None)
        return _Record(number=int(number if number is not None else 0), row=row)

    # -- planning ---------------------------------------------------------

    def _plan(self, record: _Record, g: _Group) -> _Plan:
        values = {c: record.value(c) for c in g.columns}
        line = self._line(g, values)
        if self._chunk_fits(g, line):
            return _Plan("ordinary", values, line=line)

        # The whole row does not fit. Remove the longest text values one at
        # a time until the remaining ordinary line fits, then fragment only
        # the removed values. Non-text values cannot be sharded.
        ordinary = dict(values)
        removed: list[str] = []
        candidates = [
            c
            for c in g.columns
            if c != self.delivery.key_column
            and isinstance(values.get(c), str)
            and values.get(c)
        ]
        candidates.sort(key=lambda c: len(values[c]), reverse=True)
        for col in candidates:
            if self._chunk_fits(g, self._line(g, ordinary)):
                break
            ordinary[col] = None
            removed.append(col)
        if not self._chunk_fits(g, self._line(g, ordinary)):
            culprit = self._culprit(g, ordinary, values)
            return _Plan("pending", values, pending_column=culprit)
        if not removed:
            # The key or a non-text value is too large on its own. Neither
            # can be sharded.
            return _Plan("pending", values, pending_column=self.delivery.key_column)

        context = self._line(g, ordinary)
        fragments: list[_Fragment] = []
        for col in removed:
            text = values[col]
            if not self._can_fragment(g, record, col, text, context):
                return _Plan("pending", values, pending_column=col)
            pieces = self._split(g, record, col, text, context)
            if pieces is None:
                return _Plan("pending", values, pending_column=col)
            fragments.append(_Fragment(col, text, pieces, context))
        return _Plan("fragmented", values, line=context, fragments=fragments)

    def _can_fragment(self, g: _Group, record: _Record, col: str, value: str,
                      context: str) -> bool:
        """True when the value fits even the smallest one-character piece."""
        if not value:
            return False
        probe = self._fragment_text(g, record, col, context, 0, 1, value[:1])
        return self.counter(probe) <= self.opts.max_tokens

    def _culprit(self, g: _Group, ordinary: dict, values: dict) -> str:
        """The cell most responsible for the row not fitting."""
        best = None
        best_len = -1
        for col in g.columns:
            length = len(_text(values.get(col)))
            if length > best_len:
                best, best_len = col, length
        return best or g.columns[-1]

    def _chunk_fits(self, g: _Group, line: str) -> bool:
        return self.counter(g.header_text + "\n" + line) <= self.opts.max_tokens

    def _line(self, g: _Group, values: dict) -> str:
        return " | ".join(f"{c}={escape_field(values.get(c))}" for c in g.columns)

    # -- fragments --------------------------------------------------------

    def _split(
        self, g: _Group, record: _Record, col: str, value: str, context: str
    ) -> list[str] | None:
        n = len(value)
        # Greedy once at a generous total. The marker's digit count only
        # shrinks when the real piece count is smaller, so a first pass at
        # ``n`` is a safe upper bound; one retry fixes the rare case where
        # shrinking the marker lets each piece carry more text.
        pieces = self._greedy(g, record, col, context, value, total=n)
        if not pieces:
            return None
        if len(pieces) == n:
            return pieces
        refined = self._greedy(
            g, record, col, context, value, total=len(pieces)
        )
        # Never accept a refinement that needed more pieces than the pass
        # it was measured against.
        if refined and len(refined) <= len(pieces):
            return refined
        return pieces

    def _greedy(
        self,
        g: _Group,
        record: _Record,
        col: str,
        context: str,
        value: str,
        total: int,
    ) -> list[str] | None:
        pieces: list[str] = []
        start = 0
        n = len(value)
        while start < n:
            body = self._longest(
                g, record, col, context, len(pieces), total, value, start
            )
            if body == 0:
                return None
            pieces.append(value[start : start + body])
            start += body
        return pieces

    def _longest(
        self,
        g: _Group,
        record: _Record,
        col: str,
        context: str,
        index: int,
        total: int,
        value: str,
        start: int,
    ) -> int:
        lo, hi = 1, len(value) - start
        fit = 0
        while lo <= hi:
            mid = (lo + hi) // 2
            text = self._fragment_text(
                g, record, col, context, index, total, value[start : start + mid]
            )
            if self.counter(text) <= self.opts.max_tokens:
                fit = mid
                lo = mid + 1
            else:
                hi = mid - 1
        if fit > 0:
            return self._safe_cut(value, start, fit)
        return 0

    @staticmethod
    def _safe_cut(value: str, start: int, length: int) -> int:
        """Shorten a cut so surrogate pairs and combining marks stay whole.

        A Python ``str`` slice can already split a combining sequence or a
        ZWJ emoji into two strings that look fine separately but no longer
        join back into the original grapheme. Never split between a base
        character and a following combining mark.
        """
        end = start + length
        while start < end < len(value) and unicodedata.combining(value[end]):
            end -= 1
        return end - start

    def _fragment_text(
        self,
        g: _Group,
        record: _Record,
        col: str,
        context: str,
        index: int,
        total: int,
        body: str,
    ) -> str:
        marker = (
            f"Fragment {index + 1}/{total} {col} {record.record_id} "
            f"row {record.row_number} chars {len(body)}"
        )
        return "\n".join([g.header_text, context, marker, escape_field(body)])

    # -- emission ---------------------------------------------------------

    def _offer(self, record: _Record):
        plans = [self._plan(record, g) for g in self._groups]
        pending = next((p for p in plans if p.kind == "pending"), None)
        if pending is not None:
            yield from self._flush()
            yield self._pending_chunk(record, pending)
            return

        if any(p.kind == "fragmented" for p in plans):
            # This record cannot share an ordinary batch in every group, so
            # seal the open batch and deliver the record on its own.
            yield from self._flush()
            plans_by_record = {record.number: plans}
            for g, plan in zip(self._groups, plans):
                if plan.kind == "ordinary":
                    yield self._record_chunk(g, record, plan, plans_by_record, plans)
            for g, plan in zip(self._groups, plans):
                if plan.kind == "fragmented":
                    yield from self._fragment_chunks(
                        g, record, plan, plans_by_record, plans
                    )
            return

        if not self._fits_open_batches(plans):
            yield from self._flush()
        for g, plan in zip(self._groups, plans):
            g.batch.append(record)
            g.lines.append(plan.line)
        self._batch_plans[record.number] = plans

    def _fits_open_batches(self, plans: list[_Plan]) -> bool:
        for g, plan in zip(self._groups, plans):
            if not g.batch:
                continue
            text = g.header_text + "\n" + "\n".join([*g.lines, plan.line])
            if self.counter(text) > self.opts.max_tokens:
                return False
        return True

    # -- ordinary batches -------------------------------------------------

    def _flush(self):
        if not self._groups or not any(g.batch for g in self._groups):
            return
        records = list(self._groups[0].batch)
        sealed = {record.number for g in self._groups for record in g.batch}
        if not all(g.batch == records for g in self._groups):
            # Defensive: ordinary batches must stay in lockstep. Seal each
            # group so a chunk never claims coverage it does not have.
            for g in self._groups:
                if g.batch:
                    yield self._group_chunk(g, list(g.batch), list(g.lines))
        else:
            plans_by_record = {
                record.number: self._batch_plans.get(record.number, [])
                for record in records
            }
            for g in self._groups:
                yield self._group_chunk(g, records, list(g.lines), plans_by_record)
        self._batch_plans = {
            number: plans
            for number, plans in self._batch_plans.items()
            if number not in sealed
        }

    def _group_chunk(self, g, records, lines, plans_by_record=None) -> Chunk:
        g.batch = []
        g.lines = []
        records = list(records)
        text = g.header_text + "\n" + "\n".join(lines)
        data = tuple({c: record.value(c) for c in g.columns} for record in records)
        manifest = self._manifest_for(records, plans_by_record or {})
        parts = [self._group_part(record, g) for record in records]
        return self._make_chunk(
            g,
            data=data,
            records=records,
            text=text,
            status="group",
            manifest=manifest,
            parts=parts,
            fragment=None,
        )

    def _record_chunk(self, g, record, plan, plans_by_record, plans) -> Chunk:
        text = g.header_text + "\n" + plan.line
        data = ({c: record.value(c) for c in g.columns},)
        manifest = self._manifest_for([record], plans_by_record)
        return self._make_chunk(
            g,
            data=data,
            records=[record],
            text=text,
            status="record",
            manifest=manifest,
            parts=[self._group_part(record, g)],
            fragment=None,
        )

    def _group_part(self, record: _Record, g: _Group) -> dict:
        return {
            "id": f"{record.record_id}:{g.spec}",
            "row": record.row_number,
            "group": g.spec,
            "kind": "record",
            "columns": list(g.columns),
        }

    # -- fragment emission ------------------------------------------------

    def _fragment_chunks(self, g, record, plan, plans_by_record, plans):
        manifest = self._manifest_for([record], plans_by_record)
        for fragment in plan.fragments:
            for index, piece in enumerate(fragment.pieces):
                text = self._fragment_text(
                    g,
                    record,
                    fragment.column,
                    fragment.context,
                    index,
                    fragment.count,
                    piece,
                )
                # A fragment carries only the slice it is responsible for.
                # The record's other columns are already delivered by
                # their own group.
                data = (
                    {
                        c: (
                            piece
                            if c == fragment.column
                            else record.value(c)
                            if c == self.delivery.key_column
                            else None
                        )
                        for c in g.columns
                    },
                )
                yield self._make_chunk(
                    g,
                    data=data,
                    records=[record],
                    text=text,
                    status="fragment",
                    manifest=manifest,
                    parts=[self._fragment_part(record, g, fragment, index)],
                    fragment={
                        "column": fragment.column,
                        "index": index,
                        "count": fragment.count,
                        "chars": len(piece),
                    },
                )

    def _fragment_part(self, record, g, fragment, index) -> dict:
        return {
            "id": _Fragment.part_id(record, g.spec, fragment.column, index, fragment.count),
            "row": record.row_number,
            "group": g.spec,
            "kind": "fragment",
            "column": fragment.column,
            "fragment": index,
            "fragments": fragment.count,
        }

    # -- manifest ---------------------------------------------------------

    def _manifest_for(self, records: list[_Record], plans_by_record) -> tuple:
        parts: list[dict] = []
        for record in records:
            plans = plans_by_record.get(record.number)
            if plans is None:
                # Coverage unknown: state only what each group will carry.
                for g in self._groups:
                    parts.append(self._group_part(record, g))
                continue
            for g, plan in zip(self._groups, plans):
                if plan.kind == "fragmented":
                    for fragment in plan.fragments:
                        for index in range(fragment.count):
                            parts.append(
                                self._fragment_part(record, g, fragment, index)
                            )
                else:
                    parts.append(self._group_part(record, g))
        return tuple(parts)

    # -- pending ----------------------------------------------------------

    def _pending_chunk(self, record: _Record, plan: _Plan) -> Chunk:
        column = plan.pending_column or self._groups[0].columns[-1]
        cell = record.cell(column)
        cell_ref = (
            _cell_ref(cell.row, cell.col)
            if cell is not None
            else _cell_ref(record.number, self._source_column(column))
        )
        all_columns: list[str] = []
        for g in self._groups:
            for col in g.columns:
                if col not in all_columns:
                    all_columns.append(col)
        header = f"Table: {self._sheet_name}\n" + " | ".join(all_columns)
        text = "\n".join(
            [
                header,
                f"Pending {record.record_id} row {record.row_number} "
                f"column {column} cell {cell_ref}",
            ]
        )
        # Pending review carries no detail values: the receiver must not
        # mistake a record it cannot reassemble for a delivered one.
        data = ({col: None for col in all_columns},)
        return self._make_chunk(
            self._groups[0],
            data=data,
            records=[record],
            text=text,
            status="pending",
            manifest=(),
            parts=(),
            fragment=None,
            pending={
                "column": column,
                "cell": cell_ref,
                "row": record.row_number,
                "reason": "row does not fit the smallest deliverable fragment",
            },
            key_value=record.value(self.delivery.key_column),
            pending_detail={
                "column": column,
                "cell": cell_ref,
            },
        )

    # -- chunk construction ----------------------------------------------

    def _make_chunk(
        self,
        g: _Group,
        *,
        data: tuple[dict, ...],
        records: list[_Record],
        text: str,
        status: str,
        manifest: tuple,
        parts,
        fragment: dict | None,
        pending: dict | None = None,
        key_value=None,
        pending_detail: dict | None = None,
    ) -> Chunk:
        source_rows = tuple(record.row_number for record in records)
        fragment_index = (fragment or {}).get("index")
        fragment_count = (fragment or {}).get("count")
        fragment_column = (fragment or {}).get("column")

        record = records[0] if records else None
        if record is not None and key_value is None:
            key_value = record.value(self.delivery.key_column)
        key_cell, key_origin = self._key_refs(record)

        parts = tuple(parts or ())
        part_ids = {p["id"] for p in parts}
        # The manifest is the complete part list for the covered records.
        # A chunk reports every part it does not itself supply, so a
        # receiver can subtract what it already holds without relying on
        # delivery order.
        missing = tuple(p["id"] for p in manifest if p["id"] not in part_ids)

        provenance = self._provenance(g, records, fragment, pending, pending_detail)
        cid = _stable_id(
            self.delivery.delivery_id,
            self._sheet_name,
            self.delivery.header_row,
            g.spec,
            status,
            source_rows,
            fragment_column or "",
            fragment_index if fragment_index is not None else "",
            fragment_count if fragment_count is not None else "",
            text,
        )
        names = list(g.columns) if pending is None else _unique(
            c for group in self._groups for c in group.columns
        )
        meta = RecordChunkMetadata(
            source_file=self._source_file,
            sheet_name=self._sheet_name,
            table_index=0,
            row_range=(source_rows[0], source_rows[-1]),
            columns=names,
            warnings=[],
            column_group=g.index,
            dtypes={n: self._dtypes[n] for n in names if n in self._dtypes},
            units={n: self._units[n] for n in names if n in self._units},
            delivery_id=self.delivery.delivery_id,
            source_rows=source_rows,
            group_name=g.spec,
            status=status,
            fragment_index=fragment_index,
            fragment_count=fragment_count,
            fragment_column=fragment_column,
            fragment=dict(fragment or {}),
            manifest=tuple(dict(p) for p in manifest),
            parts=tuple(dict(p) for p in parts),
            missing=missing,
            provenance=provenance,
            header_row=self.delivery.header_row,
            key_column=self.delivery.key_column,
            key_value=key_value,
            key_cell=key_cell,
            key_origin_cell=key_origin,
            record_id=record.record_id if record is not None else None,
            pending=dict(pending or {}),
        )
        return Chunk(
            id=cid,
            text=text,
            data=data,
            token_count=self.counter(text),
            metadata=meta,
        )

    def _key_refs(self, record: _Record | None):
        if record is None:
            return None, None
        cell = record.cell(self.delivery.key_column)
        if cell is None:
            return None, None
        cell_ref = _cell_ref(cell.row, cell.col)
        if cell.merged_from is not None:
            return cell_ref, _cell_ref(*cell.merged_from)
        return cell_ref, cell_ref

    def _provenance(self, g, records, fragment, pending, pending_detail=None):
        out: list[dict] = []
        if pending is not None:
            # Only the offending cell is provenanced: the other values are
            # withheld until the record can be delivered whole.
            for record in records:
                column = pending["column"]
                cell = record.cell(column)
                col_index = (
                    cell.col if cell is not None
                    else self._source_column(column)
                )
                out.append(
                    {
                        "column": column,
                        "row": record.row_number,
                        "column_index": col_index,
                        "cell": pending["cell"],
                        "value": record.value(column),
                        "pending": True,
                    }
                )
            return tuple(out)
        columns = g.columns
        fragment_column = (fragment or {}).get("column") or (
            pending or {}
        ).get("column")
        for record in records:
            for col in columns:
                cell = record.cell(col)
                col_index = (
                    cell.col if cell is not None
                    else self._source_column(col)
                )
                entry = {
                    "column": col,
                    "row": record.row_number,
                    "column_index": col_index,
                    "cell": _cell_ref(cell.row, cell.col)
                    if cell is not None
                    else _cell_ref(record.number, col_index),
                    "value": record.value(col),
                }
                if cell is not None and cell.merged_from is not None:
                    entry["merged_from"] = _cell_ref(*cell.merged_from)
                    entry["origin_cell"] = entry["merged_from"]
                else:
                    entry["merged_from"] = None
                if col == self.delivery.key_column:
                    entry["key_cell"] = entry["cell"]
                    entry["key_origin_cell"] = entry.get(
                        "origin_cell", entry["cell"]
                    )
                if fragment is not None and col == fragment_column:
                    entry["fragment"] = dict(fragment)
                out.append(entry)
        return tuple(out)


def _unique(values) -> list:
    out = []
    for value in values:
        if value not in out:
            out.append(value)
    return out

