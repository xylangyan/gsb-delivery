"""Offline rehearsal for keyless CSV comparisons.

An inventory work order describes one or more pairs of morning/evening
tables.  The tables have no explicit key column, so rows are compared by a
selected set of columns.  Original rows are tracked by file number and by
their start/end line in the original file; identical row bodies are still
distinct originals.

The rehearsal selects the cheapest common column set, projects every table
with that set, and hands the projected tables to the existing ``load_csv``
(without a key) and ``compare`` functions.  It also checks the signed
certificates that accompany each pair: "still the same box", "removed from
the morning sheet" and "added to the evening sheet".
"""
from __future__ import annotations

import csv
import hashlib
import io
import itertools
import json
import os
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from . import compare, load_csv


class RehearsalError(Exception):
    """Raised when a work order is malformed or cannot be replayed."""

    def __init__(self, message: str, details: Optional[dict] = None):
        super().__init__(message)
        self.details = details or {}


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value)


def _as_list(value: Any) -> List[Any]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def digest_for(values: Mapping[str, Any], columns: Sequence[str]) -> str:
    """Return the digest that ``load_csv`` uses for a projected row."""
    projected = {column: _text(values.get(column)) for column in columns}
    return hashlib.sha1(
        json.dumps(projected, sort_keys=True).encode("utf8")
    ).hexdigest()


@dataclass
class Row:
    id: str
    values: Dict[str, str]
    file: Optional[str] = None
    start: Optional[int] = None
    end: Optional[int] = None
    station: Optional[str] = None
    seq: int = 0
    source: str = ""
    aliases: Set[str] = field(default_factory=set)

    def provenance(self) -> Dict[str, Any]:
        data = {"id": self.id}
        if self.file is not None:
            data["file"] = self.file
        if self.start is not None:
            data["start"] = self.start
        if self.end is not None:
            data["end"] = self.end
        if self.station is not None:
            data["station"] = self.station
        return data

    def refs(self) -> List[str]:
        refs = [self.id] + sorted(self.aliases)
        if self.file is not None and self.start is not None:
            end = self.end if self.end is not None else self.start
            refs.append("{}:{}-{}".format(self.file, self.start, end))
            refs.append("{}:{}".format(self.file, self.start))
        return refs


def _normalise_values(raw: Mapping[str, Any]) -> Dict[str, str]:
    return {str(key): _text(value) for key, value in raw.items()}


@dataclass
class Source:
    """An original CSV table plus its provenance and reading order."""

    name: str
    rows: List[Row]
    columns: List[str] = field(default_factory=list)
    fixed_order: Optional[List[str]] = None
    precedence: List[Tuple[str, str]] = field(default_factory=list)
    partial: bool = False
    free: bool = False
    stations: Dict[str, List[str]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.row_map = {row.id: row for row in self.rows}
        if len(self.row_map) != len(self.rows):
            raise RehearsalError(
                "duplicate original row id",
                {"source": self.name, "rows": [row.id for row in self.rows]},
            )
        self._alias_map: Dict[str, Row] = {}
        for row in self.rows:
            if self.name:
                row.source = self.name
            for ref in row.refs():
                if ref in self._alias_map and self._alias_map[ref].id != row.id:
                    raise RehearsalError(
                        "ambiguous original row reference",
                        {"source": self.name, "reference": ref},
                    )
                self._alias_map[ref] = row
        if self.columns:
            self.columns = list(dict.fromkeys(self.columns))
        else:
            self.columns = sorted(
                {column for row in self.rows for column in row.values},
            )
        if self.fixed_order is not None:
            self.fixed_order = self._check_order(self.fixed_order)

    def _check_order(self, order: Sequence[str]) -> List[str]:
        ids = [self.resolve(ref).id for ref in order]
        if len(set(ids)) != len(ids):
            raise RehearsalError(
                "duplicate row in table order", {"source": self.name, "order": ids}
            )
        if set(ids) != set(self.row_map):
            missing = sorted(set(self.row_map) - set(ids))
            extra = sorted(set(ids) - set(self.row_map))
            raise RehearsalError(
                "table order does not cover every original row",
                {"source": self.name, "missing": missing, "unknown": extra},
            )
        return ids

    def resolve(self, ref: Any) -> Row:
        if isinstance(ref, Row):
            return ref
        key = _text(ref)
        if key in self._alias_map:
            return self._alias_map[key]
        raise RehearsalError(
            "unknown original row", {"source": self.name, "reference": key}
        )

    def resolve_many(self, refs: Iterable[Any]) -> List[Row]:
        return [self.resolve(ref) for ref in refs]

    def availability(self) -> Set[str]:
        columns: Set[str] = set(self.columns)
        for row in self.rows:
            columns.update(row.values.keys())
        return columns

    def ordered(self, order: Optional[Sequence[str]] = None) -> List[Row]:
        if order is None:
            order = self.fixed_order
        if order is None:
            return list(self.rows)
        return [self.resolve(ref) for ref in order]

    def sequence(self) -> List[Row]:
        """The sequence used when this table is read into a dictionary."""
        return self.ordered()


@dataclass
class Certificate:
    kind: str
    previous: Optional[str] = None
    current: Optional[str] = None
    allowed: List[str] = field(default_factory=list)
    raw: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Column:
    name: str
    cost: int = 1
    index: int = 0


@dataclass
class Report:
    name: str
    previous: Source
    received: Optional[List[str]] = None
    checkpoints: List[Dict[str, Any]] = field(default_factory=list)
    certificates: List[Certificate] = field(default_factory=list)
    raw: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Volume:
    name: str
    previous: Source
    current: Source
    certificates: List[Certificate] = field(default_factory=list)
    reports: List[Report] = field(default_factory=list)
    raw: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Order:
    columns: List[Column]
    volumes: List[Volume]
    sources: Dict[str, Source] = field(default_factory=dict)
    raw: Dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Work-order parsing helpers
# ---------------------------------------------------------------------------

_KIND_ALIASES = {
    "same": "same",
    "still": "same",
    "unchanged": "same",
    "continue": "same",
    "continuation": "same",
    "continues": "same",
    "same_box": "same",
    "samebox": "same",
    "箱": "same",
    "同一箱": "same",
    "仍是同一箱": "same",
    "continuous": "same",
    "added": "added",
    "add": "added",
    "new": "added",
    "新增": "added",
    "added_box": "added",
    "removed": "removed",
    "remove": "removed",
    "removal": "removed",
    "old": "removed",
    "撤下": "removed",
    "removed_box": "removed",
}


def _first(mapping: Mapping[str, Any], names: Sequence[str], default: Any = None) -> Any:
    for name in names:
        if name in mapping:
            return mapping[name]
    return default


def _normalise_certificate(raw: Any) -> Certificate:
    if isinstance(raw, (list, tuple)):
        if len(raw) == 2:
            return Certificate(
                kind="same", previous=_text(raw[0]), current=_text(raw[1]),
                raw={"pair": list(raw)},
            )
        raise RehearsalError("cannot interpret certificate", {"certificate": raw})
    if not isinstance(raw, Mapping):
        raise RehearsalError("certificate must be a mapping", {"certificate": raw})

    kind_raw = _first(raw, ["kind", "type", "op", "action", "relation"], None)
    if kind_raw is None:
        if any(k in raw for k in ("added", "add", "new")):
            kind_raw = "added"
        elif any(k in raw for k in ("removed", "remove", "old")):
            kind_raw = "removed"
        elif any(k in raw for k in ("current", "to", "evening", "晚班", "new_row")):
            kind_raw = "same"
        else:
            raise RehearsalError("certificate has no kind", {"certificate": raw})
    kind = _KIND_ALIASES.get(str(kind_raw).lower(), None)
    if kind is None:
        raise RehearsalError(
            "unknown certificate kind", {"certificate": raw, "kind": kind_raw}
        )

    previous = _first(
        raw, ["previous", "prev", "old", "from", "morning", "早班", "left"]
    )
    current = _first(
        raw, ["current", "curr", "new", "to", "evening", "晚班", "right", "row"]
    )
    allowed = _first(raw, ["allowed", "permits", "permitted", "candidates", "continuations", "续件", "获准"])
    if kind == "added":
        if current is None:
            current = _first(raw, ["added", "add", "new", "row", "id"])
        previous = None
    if kind == "removed":
        if previous is None:
            previous = _first(raw, ["removed", "remove", "old", "row", "id"])
        current = None
    if current is None and kind == "same":
        current = _first(raw, ["id", "row"])

    return Certificate(
        kind=kind,
        previous=None if previous is None else _text(previous),
        current=None if current is None else _text(current),
        allowed=[_text(item) for item in _as_list(allowed)],
        raw=dict(raw),
    )


def _parse_row_spec(raw: Any, index: int, source_name: str, default_file: Optional[str]) -> Row:
    if not isinstance(raw, Mapping):
        raise RehearsalError("row must be a mapping", {"row": raw})
    values_raw = _first(raw, ["values", "data", "row", "record", "fields"], None)
    if values_raw is not None:
        if not isinstance(values_raw, Mapping):
            raise RehearsalError("row values must be a mapping", {"row": raw})
        values = dict(values_raw)
        id_ref = _first(raw, ["id", "record_id", "original_id", "orig", "key", "原条"], None)
        if id_ref is None:
            id_ref = _first(values_raw, ["id", "record_id", "original_id"], None)
        if id_ref is None:
            id_ref = "{}#{}".format(source_name, index + 1)
        provenance_keys = ("file", "start", "end", "station", "seq", "aliases", "id", "record_id", "original_id")
    else:
        values = {
            str(key): value
            for key, value in raw.items()
            if key not in ("file", "start", "end", "station", "seq", "aliases", "id", "record_id", "original_id")
        }
        id_ref = _first(raw, ["id", "record_id", "original_id", "orig", "key", "原条"], None)
        if id_ref is None:
            id_ref = "{}#{}".format(source_name, index + 1)
    file_value = _first(raw, ["file", "file_no", "文件号", "file_number", "source_file"], default_file)
    start = _first(raw, ["start", "start_line", "from_line", "begin", "起"], None)
    end = _first(raw, ["end", "end_line", "to_line", "finish", "止"], None)
    if start is None and end is None:
        lines = _first(raw, ["lines", "line_range", "range"], None)
        if isinstance(lines, (list, tuple)) and len(lines) == 2:
            start, end = lines
    station = _first(raw, ["station", "progress_station", "进度站"], None)
    seq = _first(raw, ["seq", "sequence", "position", "order"], None)
    aliases = set(_text(item) for item in _as_list(_first(raw, ["aliases", "alias", "refs"], [])))

    def _int_or_none(value):
        if value is None or value == "":
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return value

    return Row(
        id=_text(id_ref),
        values=_normalise_values(values),
        file=None if file_value is None else _text(file_value),
        start=_int_or_none(start),
        end=_int_or_none(end),
        station=None if station is None else _text(station),
        seq=index if seq is None else _int_or_none(seq) or index,
        aliases=aliases,
    )


def _sniff_dialect(text: str):
    try:
        return csv.Sniffer().sniff(text[:1024**2], delimiters=",\t;")
    except csv.Error:
        return None


def _parse_csv_text(
    text: str,
    source_name: str,
    default_file: Optional[str] = None,
    id_column: Optional[str] = None,
    provenance: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Tuple[List[Row], List[str]]:
    reader = csv.reader(io.StringIO(text), dialect=(_sniff_dialect(text) or "excel"))
    try:
        headings = next(reader)
    except StopIteration:
        raise RehearsalError("CSV table has no header", {"source": source_name})
    headings = [str(heading) for heading in headings]
    rows: List[Row] = []
    for position, line in enumerate(reader):
        if not line:
            continue
        start_line = reader.line_num
        values = dict(zip(headings, line))
        prov = provenance[position] if provenance is not None and position < len(provenance) else {}
        if prov and _first(prov, ["id", "record_id", "original_id"]) is not None:
            row_id = _first(prov, ["id", "record_id", "original_id"])
        elif id_column and id_column in values:
            row_id = values[id_column]
        else:
            row_id = "{}#{}".format(source_name, position + 1)
        file_value = _first(prov, ["file", "file_no", "文件号"], default_file)
        rec_start = _first(prov, ["start", "start_line", "line"], start_line)
        rec_end = _first(prov, ["end", "end_line"], start_line)
        aliases = set(_text(item) for item in _as_list(_first(prov, ["aliases", "alias"], [])))
        rows.append(
            Row(
                id=_text(row_id),
                values=_normalise_values(values),
                file=None if file_value is None else _text(file_value),
                start=rec_start,
                end=rec_end,
                station=_first(prov, ["station", "progress_station"], None),
                seq=position,
                aliases=aliases,
            )
        )
    return rows, headings


def _source_from_spec(
    name: str,
    spec: Mapping[str, Any],
    rows: List[Row],
    columns: Sequence[str],
) -> Source:
    return Source(
        name=name,
        rows=rows,
        columns=list(columns),
        fixed_order=_first(spec, ["fixed_order", "order", "assembly"], None),
        precedence=[
            (tuple(pair)[0], tuple(pair)[1])
            for pair in _as_list(_first(spec, ["precedence", "before", "orders"], []))
        ],
        partial=bool(spec.get("partial", False)),
        stations={
            str(station): list(ids)
            for station, ids in (
                spec.get("stations") or spec.get("progress_stations") or {}
            ).items()
        },
    )


def _load_source(
    name: str,
    spec: Any,
    base_dir: Optional[str],
    registry: Mapping[str, Source],
) -> Source:
    if isinstance(spec, Source):
        return spec
    if isinstance(spec, str):
        path = spec if base_dir is None else os.path.join(base_dir, spec)
        with open(path, newline="", encoding="utf-8-sig") as fp:
            text = fp.read()
        rows, columns = _parse_csv_text(text, name, default_file=spec)
        return Source(name=name, rows=rows, columns=columns)
    if isinstance(spec, (list, tuple)):
        rows = [
            _parse_row_spec(raw, index, name, None)
            for index, raw in enumerate(spec)
        ]
        return Source(name=name, rows=rows)
    if not isinstance(spec, Mapping):
        raise RehearsalError("cannot interpret table", {"source": name, "table": spec})

    if spec.get("source") and isinstance(spec["source"], str):
        base = registry.get(spec["source"])
        if base is not None and len(spec) == 1:
            return base
    rows_spec = _first(
        spec, ["rows", "records", "original_rows", "originals", "原条"], None
    )
    text = _first(spec, ["text", "csv", "content", "body"], None)
    file_spec = _first(spec, ["file", "path", "filename", "文件"], None)
    if rows_spec is not None:
        rows = [
            _parse_row_spec(raw, index, name, file_spec)
            for index, raw in enumerate(rows_spec)
        ]
        columns = [str(c) for c in _as_list(spec.get("columns"))] or sorted(
            {column for row in rows for column in row.values}
        )
        return _source_from_spec(name, spec, rows, columns)
    if text is not None:
        columns = [str(c) for c in _as_list(spec.get("columns"))] or []
        rows, parsed_columns = _parse_csv_text(
            str(text),
            name,
            default_file=file_spec or name,
            id_column=_first(spec, ["id_column", "id_col", "row_id_column"], None),
            provenance=_first(spec, ["provenance", "origins", "line_numbers"], None),
        )
        return _source_from_spec(name, spec, rows, columns or parsed_columns)
    if file_spec is not None:
        path = file_spec
        if base_dir is not None and not os.path.isabs(path):
            path = os.path.join(base_dir, path)
        with open(path, newline="", encoding="utf-8-sig") as fp:
            text = fp.read()
        rows, parsed_columns = _parse_csv_text(
            text,
            name,
            default_file=file_spec,
            id_column=_first(spec, ["id_column", "id_col", "row_id_column"], None),
            provenance=_first(spec, ["provenance", "origins", "line_numbers"], None),
        )
        columns = [str(c) for c in _as_list(spec.get("columns"))] or parsed_columns
        return _source_from_spec(name, spec, rows, columns)
    raise RehearsalError("table has no rows, text or file", {"source": name})


def _parse_columns(spec: Any, costs: Any, available: Set[str]) -> List[Column]:
    parsed: List[Tuple[str, Any]] = []
    if spec is None:
        names = sorted(available)
        parsed = [(name, 1) for name in names]
    elif isinstance(spec, Mapping):
        for name, value in spec.items():
            if isinstance(value, Mapping):
                cost = _first(value, ["cost", "price", "代价"], 1)
            else:
                cost = value
            parsed.append((str(name), cost))
    else:
        for item in _as_list(spec):
            if isinstance(item, str):
                parsed.append((item, 1))
            elif isinstance(item, Mapping):
                if "name" in item or "column" in item or "列" in item:
                    name = _first(item, ["name", "column", "field", "列"])
                    cost = _first(item, ["cost", "price", "代价", "weight"], 1)
                    parsed.append((str(name), cost))
                else:
                    for name, value in item.items():
                        if isinstance(value, Mapping):
                            cost = _first(value, ["cost", "price", "代价"], 1)
                        else:
                            cost = value if value is not None else 1
                        parsed.append((str(name), cost))
            else:
                raise RehearsalError("cannot interpret column", {"column": item})
    overrides = costs if isinstance(costs, Mapping) else {}
    ordered: List[Column] = []
    seen = set()
    for name, cost in parsed:
        if name in seen:
            continue
        if available and name not in available:
            continue
        seen.add(name)
        raw_cost = overrides.get(name, cost)
        try:
            value = int(raw_cost)
        except (TypeError, ValueError):
            raise RehearsalError(
                "column cost must be an integer",
                {"column": name, "cost": raw_cost},
            )
        ordered.append(Column(name=name, cost=value, index=len(ordered)))
    return ordered


def parse_order(raw: Any, base_dir: Optional[str] = None) -> Order:
    if not isinstance(raw, Mapping):
        raise RehearsalError("work order must be a mapping")
    if (
        _first(raw, ["previous", "current", "old", "new", "morning", "evening", "早班", "晚班"], None)
        is not None
        and _first(raw, ["volumes", "books", "pairs", "tables", "册"], None) is None
    ):
        raw = {"volumes": [raw], "columns": raw.get("columns"), "costs": raw.get("costs")}

    registry: Dict[str, Source] = {}

    def add_source(source: Source) -> Source:
        registry.setdefault(source.name, source)
        return source

    volumes_raw = _first(raw, ["volumes", "books", "pairs", "tables", "册"], None)
    if volumes_raw is None:
        raise RehearsalError("work order has no table pairs")
    if isinstance(volumes_raw, Mapping):
        volumes_raw = [
            dict(value, name=key) if isinstance(value, Mapping) else {"name": key, "rows": value}
            for key, value in volumes_raw.items()
        ]
    volumes: List[Volume] = []
    for index, volume_raw in enumerate(volumes_raw):
        if not isinstance(volume_raw, Mapping):
            raise RehearsalError("volume must be a mapping", {"volume": volume_raw})
        name = _text(_first(volume_raw, ["name", "id", "book", "册", "label"], "volume{}".format(index + 1)))
        previous_spec = _first(
            volume_raw, ["previous", "prev", "old", "morning", "早班", "left", "before"], None
        )
        current_spec = _first(
            volume_raw, ["current", "curr", "new", "evening", "晚班", "right", "after"], None
        )
        if previous_spec is None or current_spec is None:
            raise RehearsalError("volume needs both tables", {"volume": name})
        previous = add_source(
            _load_source("{}:previous".format(name), previous_spec, base_dir, registry)
        )
        current = add_source(
            _load_source("{}:current".format(name), current_spec, base_dir, registry)
        )
        current.free = True
        certs_raw = _as_list(_first(volume_raw, ["certificates", "certs", "signatures", "signs", "签单", "凭据"], []))
        certificates = [_normalise_certificate(cert) for cert in certs_raw]
        allowances = _first(volume_raw, ["continuations", "allowances", "allowed", "续件"], None)
        if isinstance(allowances, Mapping):
            for previous_id, allowed in allowances.items():
                certificates.append(
                    Certificate(
                        kind="same",
                        previous=_text(previous_id),
                        allowed=[_text(item) for item in _as_list(allowed)],
                        raw={"continuations": previous_id},
                    )
                )
        elif allowances:
            for item in _as_list(allowances):
                if isinstance(item, Mapping):
                    certificates.append(_normalise_certificate(item))

        reports_raw = _as_list(_first(volume_raw, ["reports", "sheets", "pages", "报表", "checkpoints"], []))
        reports: List[Report] = []
        for report_index, report_raw in enumerate(reports_raw):
            if isinstance(report_raw, Source):
                raise RehearsalError("report needs a table description", {"report": report_raw})
            if not isinstance(report_raw, Mapping):
                raise RehearsalError("report must be a mapping", {"report": report_raw})
            report_name = _text(
                _first(report_raw, ["name", "id", "sheet", "报表"], "{}:report{}".format(name, report_index + 1))
            )
            report_previous_spec = _first(
                report_raw, ["previous", "prev", "old", "morning", "早班", "left", "before"], None
            )
            if report_previous_spec is None:
                report_previous = previous
            elif isinstance(report_previous_spec, str) and report_previous_spec in registry:
                report_previous = registry[report_previous_spec]
            else:
                report_previous = add_source(
                    _load_source("{}:report:{}".format(name, report_name), report_previous_spec, base_dir, registry)
                )
            received = _first(report_raw, ["received", "received_rows", "received_ids", "已收"], None)
            if isinstance(received, Mapping):
                received = _first(received, ["ids", "rows", "received"], None)
            if isinstance(received, str) or isinstance(received, int):
                received = None
            if received is not None:
                received = [_text(item) for item in _as_list(received)]
            checkpoints_raw = _as_list(
                _first(report_raw, ["checkpoints", "checkpoint", "at", "检查点"], [])
            )
            checkpoints = []
            for checkpoint in checkpoints_raw:
                if isinstance(checkpoint, str):
                    checkpoints.append({"id": checkpoint})
                elif isinstance(checkpoint, Mapping):
                    checkpoints.append(dict(checkpoint))
                else:
                    raise RehearsalError("cannot interpret checkpoint", {"checkpoint": checkpoint})
            report_certs_raw = _as_list(
                _first(report_raw, ["certificates", "certs", "signatures", "signs", "签单", "凭据"], [])
            )
            report_certs = [_normalise_certificate(cert) for cert in report_certs_raw]
            report_allowances = _first(report_raw, ["continuations", "allowances", "allowed", "续件"], None)
            if isinstance(report_allowances, Mapping):
                for previous_id, allowed in report_allowances.items():
                    report_certs.append(
                        Certificate(
                            kind="same",
                            previous=_text(previous_id),
                            allowed=[_text(item) for item in _as_list(allowed)],
                            raw={"continuations": previous_id},
                        )
                    )
            reports.append(
                Report(
                    name=report_name,
                    previous=report_previous,
                    received=received,
                    checkpoints=checkpoints,
                    certificates=report_certs,
                    raw=dict(report_raw),
                )
            )
        volumes.append(
            Volume(
                name=name,
                previous=previous,
                current=current,
                certificates=certificates,
                reports=reports,
                raw=dict(volume_raw),
            )
        )

    available: Optional[Set[str]] = None
    for volume in volumes:
        tables = [volume.previous, volume.current] + [report.previous for report in volume.reports]
        for table in tables:
            columns = table.availability()
            available = columns if available is None else (available & columns)
    available = available or set()
    columns = _parse_columns(
        _first(raw, ["columns", "fields", "列", "column_set", "common_columns"], None),
        _first(raw, ["costs", "cost", "prices", "代价"], None),
        available,
    )
    if not columns:
        raise RehearsalError("work order has no common columns", {"available": sorted(available)})
    return Order(columns=columns, volumes=volumes, sources=registry, raw=dict(raw))


# ---------------------------------------------------------------------------
# Projection and provenance
# ---------------------------------------------------------------------------


def _project(row: Row, columns: Sequence[str]) -> Dict[str, str]:
    return {column: _text(row.values.get(column)) for column in columns}


def _digest_groups(rows: Sequence[Row], columns: Sequence[str]):
    """Map digest -> rows (in the given sequence) and row id -> digest."""
    groups: Dict[str, List[Row]] = {}
    by_row: Dict[str, str] = {}
    for row in rows:
        digest = digest_for(row.values, columns)
        groups.setdefault(digest, []).append(row)
        by_row[row.id] = digest
    return groups, by_row


def _write_projection(rows: Sequence[Row], columns: Sequence[str]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(list(columns))
    for row in rows:
        writer.writerow([_text(row.values.get(column)) for column in columns])
    return buffer.getvalue()


def _load_projection(rows: Sequence[Row], columns: Sequence[str]):
    text = _write_projection(rows, columns)
    return load_csv(io.StringIO(text), key=None, dialect="excel")


def _table_view(rows: Sequence[Row], columns: Sequence[str]) -> Dict[str, Any]:
    groups, by_row = _digest_groups(rows, columns)
    loaded = _load_projection(rows, columns)
    digests = {}
    for digest, group in groups.items():
        digests[digest] = {
            "values": _project(group[0], columns),
            "originals": [row.id for row in group],
            "provenance": [row.provenance() for row in group],
            "representative": group[-1].id,
            "representative_provenance": group[-1].provenance(),
        }
    return {
        "order": [row.id for row in rows],
        "digests": digests,
        "loaded": loaded,
        "groups": groups,
        "by_row": by_row,
    }


# ---------------------------------------------------------------------------
# Assembly orders and representative analysis
# ---------------------------------------------------------------------------


@dataclass
class TableOrder:
    source: Source
    fixed: Optional[List[str]] = None
    edges: Dict[str, Set[str]] = field(default_factory=dict)

    def nodes(self) -> List[str]:
        return [row.id for row in self.source.rows]

    def is_fixed(self) -> bool:
        return self.fixed is not None

    def canonical(self) -> List[Row]:
        if self.fixed is not None:
            return self.source.resolve_many(self.fixed)
        return self.source.resolve_many(self._topological())

    def _topological(self, extra_before: Optional[Tuple[str, Set[str]]] = None) -> List[str]:
        nodes = self.nodes()
        incoming = {node: set() for node in nodes}
        outgoing = {node: set() for node in nodes}
        for node, successors in self.edges.items():
            for successor in successors:
                if successor in incoming and node in outgoing:
                    outgoing[node].add(successor)
                    incoming[successor].add(node)
        if extra_before:
            target, predecessors = extra_before
            for predecessor in predecessors:
                if predecessor != target and predecessor in incoming and target in incoming:
                    if predecessor not in incoming[target]:
                        incoming[target].add(predecessor)
                        outgoing[predecessor].add(target)
        ready = [node for node in nodes if not incoming[node]]
        order: List[str] = []
        while ready:
            node = ready.pop(0)
            order.append(node)
            for successor in sorted(outgoing[node], key=nodes.index):
                incoming[successor].discard(node)
                if not incoming[successor]:
                    ready.append(successor)
            ready.sort(key=nodes.index)
        if len(order) != len(nodes):
            raise RehearsalError(
                "precedence constraints contain a cycle",
                {"source": self.source.name, "ordered": order, "nodes": nodes},
            )
        return order

    def possible_representatives(self, group: Sequence[Row]) -> Set[str]:
        """Rows that can be the last of ``group`` in some legal order."""
        if self.fixed is not None:
            if not group:
                return set()
            order = {row_id: index for index, row_id in enumerate(self.fixed)}
            return {max(group, key=lambda row: order[row.id]).id}
        reach = self._reach()
        return {
            row.id
            for row in group
            if not any(
                other.id != row.id and other.id in reach.get(row.id, set())
                for other in group
            )
        }

    def forced_representative(self, group: Sequence[Row]) -> Optional[str]:
        if self.fixed is not None:
            if not group:
                return None
            order = {row_id: index for index, row_id in enumerate(self.fixed)}
            return max(group, key=lambda row: order[row.id]).id
        possible = self.possible_representatives(group)
        return next(iter(possible)) if len(possible) == 1 else None

    def _reach(self) -> Dict[str, Set[str]]:
        cached = getattr(self, "_reach_cache", None)
        if cached is not None:
            return cached
        nodes = self.nodes()
        successors = {node: set() for node in nodes}
        for node, targets in self.edges.items():
            for target in targets:
                if node in successors and target in successors:
                    successors[node].add(target)
        reach: Dict[str, Set[str]] = {}
        for node in nodes:
            stack = list(successors[node])
            seen = set()
            while stack:
                item = stack.pop()
                if item in seen:
                    continue
                seen.add(item)
                stack.extend(successors[item] - seen)
            reach[node] = seen
        self._reach_cache = reach
        return reach

    def order_placing_last(self, group: Sequence[Row], representative: Row) -> List[Row]:
        """Build a legal order in which ``representative`` is last in ``group``."""
        predecessors = {row.id for row in group if row.id != representative.id}
        order = self._topological((representative.id, predecessors))
        return self.source.resolve_many(order)


def build_table_order(source: Source) -> TableOrder:
    if source.fixed_order is not None:
        return TableOrder(source=source, fixed=list(source.fixed_order))
    if not source.free:
        return TableOrder(
            source=source, fixed=[row.id for row in source.rows]
        )
    edges: Dict[str, Set[str]] = {}
    for left, right in source.precedence:
        try:
            left_row = source.resolve(left)
            right_row = source.resolve(right)
        except RehearsalError:
            continue
        edges.setdefault(left_row.id, set()).add(right_row.id)
    for station, chain in source.stations.items():
        for left, right in zip(chain, chain[1:]):
            left_row = source.resolve(left)
            right_row = source.resolve(right)
            edges.setdefault(left_row.id, set()).add(right_row.id)
    return TableOrder(source=source, edges=edges)


@dataclass
class Constraint:
    """For every member of ``group`` except ``winner``, place ``winner`` after it."""

    group: Set[str]
    winner: str
    label: Dict[str, Any] = field(default_factory=dict)


def _has_cycle(nodes: Sequence[str], edges: Mapping[str, Set[str]]) -> bool:
    incoming = {node: 0 for node in nodes}
    outgoing = {node: set() for node in nodes}
    for node, targets in edges.items():
        for target in targets:
            if node in incoming and target in incoming:
                outgoing[node].add(target)
                incoming[target] += 1
    ready = [node for node in nodes if not incoming[node]]
    seen = 0
    while ready:
        node = ready.pop()
        seen += 1
        for target in outgoing[node]:
            incoming[target] -= 1
            if not incoming[target]:
                ready.append(target)
    return seen != len(nodes)


def _solve_constraints(
    source: Source,
    base_edges: Mapping[str, Set[str]],
    constraints: Sequence[Constraint],
) -> Optional[List[str]]:
    """Find one legal order satisfying every constraint, or None."""
    nodes = [row.id for row in source.rows]
    edges = {
        node: set(targets)
        for node, targets in base_edges.items()
        if node in nodes
    }
    for constraint in constraints:
        for member in constraint.group:
            if member != constraint.winner:
                edges.setdefault(member, set()).add(constraint.winner)
    if _has_cycle(nodes, edges):
        return None
    incoming = {node: 0 for node in nodes}
    outgoing = {node: set() for node in nodes}
    for node, targets in edges.items():
        for target in targets:
            outgoing[node].add(target)
            incoming[target] += 1
    ready = [node for node in nodes if not incoming[node]]
    order: List[str] = []
    while ready:
        node = ready.pop(0)
        order.append(node)
        for target in sorted(outgoing[node], key=nodes.index):
            incoming[target] -= 1
            if not incoming[target]:
                ready.append(target)
        ready.sort(key=nodes.index)
    return order



# ---------------------------------------------------------------------------
# Certificate checking
# ---------------------------------------------------------------------------


def _failure(reason: str, **details) -> Dict[str, Any]:
    entry = {"reason": reason}
    entry.update(details)
    return entry


def _contested_columns(rows: Sequence[Row], columns: Sequence[str]) -> List[str]:
    differing = []
    for column in columns:
        values = {_text(row.values.get(column)) for row in rows}
        if len(values) > 1:
            differing.append(column)
    return differing


def _resolve_allowed(source: Source, allowed: Sequence[str]) -> List[Row]:
    return [source.resolve(item) for item in allowed]


def check_certificate(
    certificate: Certificate,
    previous_source: Source,
    previous_order: TableOrder,
    current_source: Source,
    current_order: TableOrder,
    columns: Sequence[str],
    diff: Mapping[str, Any],
) -> Optional[Dict[str, Any]]:
    prev_groups, prev_by_row = _digest_groups(previous_source.rows, columns)
    curr_groups, curr_by_row = _digest_groups(
        current_order.canonical(), columns
    )

    if certificate.kind == "same":
        if certificate.previous is None:
            return _failure(
                "continuation certificate has no signed previous row",
                certificate=certificate.raw,
            )
        try:
            previous_row = previous_source.resolve(certificate.previous)
        except RehearsalError as error:
            return _failure(str(error), **error.details, certificate=certificate.raw)
        allowed_refs = list(certificate.allowed)
        if certificate.current is not None:
            allowed_refs.append(certificate.current)
        if not allowed_refs:
            return _failure(
                "continuation certificate has no approved current row",
                certificate=certificate.raw,
            )
        try:
            allowed_rows = _resolve_allowed(current_source, allowed_refs)
        except RehearsalError as error:
            return _failure(str(error), **error.details, certificate=certificate.raw)

        previous_digest = prev_by_row.get(previous_row.id)
        if previous_digest is None:
            return _failure(
                "signed previous row is not in the previous table",
                certificate=certificate.raw,
                originals=[previous_row.id],
            )
        previous_group = prev_groups[previous_digest]
        if previous_order.fixed is not None:
            previous_ok = previous_group[-1].id == previous_row.id
        else:
            previous_ok = (
                previous_row.id
                in previous_order.possible_representatives(previous_group)
            )
        if not previous_ok:
            representative = (
                previous_group[-1].id if previous_order.fixed is not None
                else previous_order.forced_representative(previous_group)
            )
            possible = None if previous_order.fixed is not None else sorted(previous_order.possible_representatives(previous_group))
            return _failure(
                "signed previous row is not the last representative of its digest",
                certificate=certificate.raw,
                originals=[previous_row.id, representative] if representative else [previous_row.id],
                contested_columns=_contested_columns(previous_group, columns),
                digest=previous_digest,
                possible_representatives=possible,
            )

        matching = [row for row in allowed_rows if curr_by_row.get(row.id) == previous_digest]
        if not matching:
            current_values = {
                row.id: _project(row, columns) for row in allowed_rows
            }
            return _failure(
                "approved current rows do not share the signed digest",
                certificate=certificate.raw,
                originals=[previous_row.id] + [row.id for row in allowed_rows],
                contested_columns=list(columns),
                digest=previous_digest,
                allowed_current_values=current_values,
                previous_values=_project(previous_row, columns),
            )
        current_group = curr_groups[previous_digest]
        allowed_ids = {row.id for row in matching}
        if current_order.fixed is not None:
            current_representative = current_group[-1]
            current_ok = current_representative.id in allowed_ids
            possible = {current_representative.id}
        else:
            possible = current_order.possible_representatives(current_group)
            current_ok = bool(possible) and possible <= allowed_ids
        if not current_ok:
            failing = sorted(possible - allowed_ids) if possible else sorted(
                row.id for row in current_group
            )
            witnesses = []
            if current_order.fixed is None:
                for row_id in failing:
                    witnesses.append(
                        {
                            "representative": row_id,
                            "order": [
                                item.id
                                for item in current_order.order_placing_last(
                                    current_group, current_source.resolve(row_id)
                                )
                            ],
                        }
                    )
            return _failure(
                "the last representative of the signed digest is not an approved current row",
                certificate=certificate.raw,
                originals=[previous_row.id] + failing,
                contested_columns=_contested_columns(current_group, columns),
                digest=previous_digest,
                approved=[row.id for row in matching],
                possible_representatives=sorted(possible),
                witness_orders=witnesses,
                witness_group=[row.id for row in current_group],
            )
        return None

    if certificate.kind == "added":
        if certificate.current is None:
            return _failure(
                "added certificate has no signed current row",
                certificate=certificate.raw,
            )
        try:
            row = current_source.resolve(certificate.current)
        except RehearsalError as error:
            return _failure(str(error), **error.details, certificate=certificate.raw)
        digest = curr_by_row.get(row.id)
        if digest is None:
            return _failure(
                "signed added row is not in the current table",
                certificate=certificate.raw,
                originals=[row.id],
            )
        group = curr_groups[digest]
        if current_order.fixed is not None:
            representative_ok = group[-1].id == row.id
        else:
            representative_ok = row.id in current_order.possible_representatives(group)
        if not representative_ok:
            return _failure(
                "signed added row cannot be the last representative of its digest",
                certificate=certificate.raw,
                originals=[row.id],
                contested_columns=_contested_columns(group, columns),
                digest=digest,
            )
        added_digests = {
            digest_for(item, columns) for item in diff.get("added", [])
        }
        if digest not in added_digests:
            return _failure(
                "signed added row is not part of the added records",
                certificate=certificate.raw,
                originals=[row.id],
                contested_columns=list(columns),
                digest=digest,
                diff_side="added" if digest in curr_by_row.values() else None,
            )
        return None

    if certificate.kind == "removed":
        if certificate.previous is None:
            return _failure(
                "removed certificate has no signed previous row",
                certificate=certificate.raw,
            )
        try:
            row = previous_source.resolve(certificate.previous)
        except RehearsalError as error:
            return _failure(str(error), **error.details, certificate=certificate.raw)
        digest = prev_by_row.get(row.id)
        if digest is None:
            return _failure(
                "signed removed row is not in the previous table",
                certificate=certificate.raw,
                originals=[row.id],
            )
        group = prev_groups[digest]
        if previous_order.fixed is not None:
            representative_ok = group[-1].id == row.id
        else:
            representative_ok = row.id in previous_order.possible_representatives(group)
        if not representative_ok:
            return _failure(
                "signed removed row cannot be the last representative of its digest",
                certificate=certificate.raw,
                originals=[row.id],
                contested_columns=_contested_columns(group, columns),
                digest=digest,
            )
        removed_digests = {
            digest_for(item, columns) for item in diff.get("removed", [])
        }
        if digest not in removed_digests:
            return _failure(
                "signed removed row is not part of the removed records",
                certificate=certificate.raw,
                originals=[row.id],
                contested_columns=list(columns),
                digest=digest,
            )
        return None

    return _failure(
        "unknown certificate kind", certificate=certificate.raw, kind=certificate.kind
    )


# ---------------------------------------------------------------------------
# Solving one common column set
# ---------------------------------------------------------------------------


def _digest_summary(view: Mapping[str, Any], columns: Sequence[str]) -> Dict[str, Any]:
    return {
        "columns": list(columns),
        "order": view["order"],
        "digests": {
            digest: {
                "values": info["values"],
                "originals": info["originals"],
                "provenance": info["provenance"],
                "representative": info["representative"],
                "representative_provenance": info["representative_provenance"],
            }
            for digest, info in view["digests"].items()
        },
    }


def _scope_for_checkpoint(
    report: Report,
    checkpoint: Optional[Mapping[str, Any]],
    order: Sequence[str],
    current_source: Source,
) -> List[str]:
    """Rows actually received by a report at the given checkpoint."""
    if checkpoint:
        explicit = _first(
            checkpoint,
            ["received", "received_ids", "ids", "已收", "rows"],
            None,
        )
        if explicit is not None and not isinstance(explicit, (str, Mapping)):
            ids = {current_source.resolve(ref).id for ref in _as_list(explicit)}
            return [row_id for row_id in order if row_id in ids]
        through = _first(
            checkpoint,
            ["through", "through_row", "last", "at", "至", "checkpoint"],
            None,
        )
        if through is not None and not isinstance(through, (int,)):
            target = current_source.resolve(through).id
            if target not in order:
                raise RehearsalError(
                    "checkpoint row is not in the shared transfer order",
                    {
                        "report": report.name,
                        "checkpoint": dict(checkpoint),
                        "row": target,
                    },
                )
            return list(order[: order.index(target) + 1])
        position = _first(
            checkpoint,
            ["index", "position", "count", "prefix", "序号"],
            None,
        )
        if position is not None:
            try:
                position = int(position)
            except (TypeError, ValueError):
                raise RehearsalError(
                    "checkpoint position must be an integer",
                    {"report": report.name, "checkpoint": dict(checkpoint)},
                )
            return list(order[: max(0, position)])
    if report.received is not None:
        ids = {current_source.resolve(ref).id for ref in report.received}
        return [row_id for row_id in order if row_id in ids]
    return list(order)


def _report_requirements(
    report: Report,
    scope_ids: Sequence[str],
    previous_rows: Sequence[Row],
    columns: Sequence[str],
    current_source: Source,
    proposed: Sequence[str],
) -> Tuple[List[Constraint], List[Dict[str, Any]]]:
    """Requirements for one report at one checkpoint.

    ``scope_ids`` are the rows that have actually arrived.  Within the arrived
    rows of the signed digest, the one that is last in the proposed transfer
    order must be an approved continuation of the signed morning row.
    """
    previous_groups, previous_by_row = _digest_groups(previous_rows, columns)
    scope_set = set(scope_ids)
    constraints: List[Constraint] = []
    failures: List[Dict[str, Any]] = []
    for certificate in report.certificates:
        if certificate.kind != "same":
            failures.append(
                _failure(
                    "report-level certificate must be a continuation",
                    report=report.name,
                    certificate=certificate.raw,
                )
            )
            continue
        if certificate.previous is None:
            failures.append(
                _failure(
                    "report certificate has no previous row",
                    report=report.name,
                    certificate=certificate.raw,
                )
            )
            continue
        try:
            previous_row = report.previous.resolve(certificate.previous)
        except RehearsalError as error:
            failures.append(
                _failure(
                    str(error),
                    report=report.name,
                    certificate=certificate.raw,
                    **error.details,
                )
            )
            continue
        digest = previous_by_row.get(previous_row.id)
        if digest is None:
            failures.append(
                _failure(
                    "signed previous row is not in the report's previous table",
                    report=report.name,
                    certificate=certificate.raw,
                    originals=[previous_row.id],
                )
            )
            continue
        previous_group = previous_groups[digest]
        if previous_group[-1].id != previous_row.id:
            failures.append(
                _failure(
                    "signed previous row is not the last representative of its report digest",
                    report=report.name,
                    certificate=certificate.raw,
                    originals=[previous_row.id, previous_group[-1].id],
                    contested_columns=_contested_columns(previous_group, columns),
                    digest=digest,
                )
            )
            continue
        allowed_refs = list(certificate.allowed)
        if certificate.current is not None:
            allowed_refs.append(certificate.current)
        if not allowed_refs:
            failures.append(
                _failure(
                    "report certificate has no approved current row",
                    report=report.name,
                    certificate=certificate.raw,
                )
            )
            continue
        try:
            allowed_rows = [current_source.resolve(ref) for ref in allowed_refs]
        except RehearsalError as error:
            failures.append(
                _failure(
                    str(error),
                    report=report.name,
                    certificate=certificate.raw,
                    **error.details,
                )
            )
            continue
        approved = [
            row.id
            for row in allowed_rows
            if digest_for(row.values, columns) == digest
        ]
        if not approved:
            failures.append(
                _failure(
                    "approved current rows do not share the signed digest",
                    report=report.name,
                    certificate=certificate.raw,
                    originals=[previous_row.id] + [row.id for row in allowed_rows],
                    contested_columns=list(columns),
                    digest=digest,
                )
            )
            continue
        source_groups, _ = _digest_groups(
            [current_source.resolve(row.id) for row in current_source.rows], columns
        )
        group_ids = [row.id for row in source_groups.get(digest, [])]
        arrived_group = [row_id for row_id in group_ids if row_id in scope_set]
        if not arrived_group:
            continue
        if not any(row_id in set(approved) for row_id in arrived_group):
            pending = [
                row_id
                for row_id in approved
                if row_id not in scope_set and row_id in group_ids
            ]
            if pending:
                continue
            failures.append(
                _failure(
                    "the arrived rows of the signed digest are not an approved continuation",
                    report=report.name,
                    certificate=certificate.raw,
                    originals=[previous_row.id] + arrived_group,
                    contested_columns=_contested_columns(
                        [current_source.resolve(row_id) for row_id in arrived_group],
                        columns,
                    ),
                    digest=digest,
                    approved=approved,
                    arrived=arrived_group,
                )
            )
            continue
        last = _last_in_order(proposed, arrived_group)
        if last is None or last not in set(approved):
            failures.append(
                _failure(
                    "the actual last arrived row of the report digest is not approved",
                    report=report.name,
                    certificate=certificate.raw,
                    originals=[previous_row.id] + [
                        row_id for row_id in arrived_group if row_id not in set(approved)
                    ],
                    contested_columns=_contested_columns(
                        [current_source.resolve(row_id) for row_id in arrived_group],
                        columns,
                    ),
                    digest=digest,
                    approved=approved,
                    arrived=arrived_group,
                    witness_order=list(proposed),
                )
            )
            continue
        constraints.append(
            Constraint(
                group=set(arrived_group),
                winner=last,
                label={
                    "report": report.name,
                    "certificate": dict(certificate.raw),
                    "approved": approved,
                    "arrived": arrived_group,
                    "digest": digest,
                },
            )
        )
    return constraints, failures


def _last_in_order(order_ids: Sequence[str], group: Sequence[str]) -> Optional[str]:
    candidates = [row_id for row_id in group if row_id in order_ids]
    if not candidates:
        return None
    order = {row_id: index for index, row_id in enumerate(order_ids)}
    return max(candidates, key=lambda row_id: order[row_id])


def _report_results(
    volume: Volume,
    current_source: Source,
    order_ids: Sequence[str],
    columns: Sequence[str],
    checkpoint_pairs,
) -> List[Dict[str, Any]]:
    results = []
    for report, checkpoint in checkpoint_pairs:
        scope_ids = _scope_for_checkpoint(report, checkpoint, order_ids, current_source)
        previous_order = build_table_order(report.previous)
        previous_rows = previous_order.canonical()
        previous_view = _table_view(previous_rows, columns)
        scope_rows = [current_source.resolve(ref) for ref in scope_ids]
        current_view = _table_view(scope_rows, columns)
        diff = compare(previous_view["loaded"], current_view["loaded"])
        _, failures = _report_requirements(
            report, scope_ids, previous_rows, columns, current_source, order_ids
        )
        results.append(
            {
                "report": report.name,
                "checkpoint": dict(checkpoint) if checkpoint else None,
                "received": scope_ids,
                "diff": diff,
                "current_summary": _digest_summary(current_view, columns),
                "previous_summary": _digest_summary(previous_view, columns),
                "errors": failures,
                "ok": not failures,
            }
        )
    return results


def _check_reports(
    volume: Volume,
    current_source: Source,
    current_order: TableOrder,
    columns: Sequence[str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Optional[List[str]]]:
    """Validate every report against one shared, replayable transfer order."""
    checkpoint_pairs = [
        (report, checkpoint)
        for report in volume.reports
        for checkpoint in (report.checkpoints or [None])
    ]
    if not checkpoint_pairs:
        return [], [], None

    if current_order.fixed is not None:
        base_edges: Dict[str, Set[str]] = {}
        for left, right in zip(current_order.fixed, current_order.fixed[1:]):
            base_edges.setdefault(left, set()).add(right)
        proposed = list(current_order.fixed)
    else:
        base_edges = {
            node: set(targets)
            for node, targets in current_order.edges.items()
            if node in current_order.source.row_map
        }
        proposed = [row.id for row in current_order.canonical()]

    failures: List[Dict[str, Any]] = []
    for _ in range(0, 16):
        constraints: List[Constraint] = []
        failures = []
        for report, checkpoint in checkpoint_pairs:
            scope_ids = _scope_for_checkpoint(
                report, checkpoint, proposed, current_source
            )
            previous_rows = build_table_order(report.previous).canonical()
            report_constraints, report_failures = _report_requirements(
                report, scope_ids, previous_rows, columns, current_source, proposed
            )
            failures.extend(report_failures)
            constraints.extend(report_constraints)
        if failures:
            return [], failures, None
        solved = _solve_constraints(current_order.source, base_edges, constraints)
        if solved is None:
            return (
                [],
                [
                    _conflict_failure(
                        volume, current_order, checkpoint_pairs, constraints
                    )
                ],
                None,
            )
        if solved == proposed:
            return (
                _report_results(
                    volume, current_source, solved, columns, checkpoint_pairs
                ),
                [],
                solved,
            )
        proposed = solved
    return [], failures, None


def _conflict_failure(volume, current_order, checkpoint_pairs, constraints):
    demands = []
    for constraint in constraints:
        label = constraint.label or {}
        demands.append(
            {
                "report": label.get("report"),
                "certificate": label.get("certificate"),
                "digest": label.get("digest"),
                "approved": label.get("approved"),
                "arrived": label.get("arrived"),
                "representative": constraint.winner,
                "group": sorted(constraint.group),
            }
        )
    witnesses = []
    for constraint in constraints:
        witnesses.append(
            {
                "report": constraint.label.get("report"),
                "representative": constraint.winner,
                "after": sorted(constraint.group - {constraint.winner}),
            }
        )
    return _failure(
        "reports cannot share one replayable transfer order",
        volume=volume.name,
        reports=[report.name for report, _ in checkpoint_pairs],
        constraints=demands,
        witness_orders=witnesses,
    )


def solve_columns(order: Order, columns: Sequence[Column]) -> Dict[str, Any]:
    names = [column.name for column in columns]
    cost = sum(column.cost for column in columns)
    result: Dict[str, Any] = {
        "columns": list(names),
        "cost": cost,
        "ok": True,
        "volumes": [],
        "reports": [],
        "failures": [],
        "representatives": [],
    }
    for volume in order.volumes:
        previous_order = build_table_order(volume.previous)
        current_order = build_table_order(volume.current)
        report_results = []
        report_failures = []
        report_order = None
        if volume.reports:
            report_results, report_failures, report_order = _check_reports(
                volume, volume.current, current_order, names
            )
        if report_order is not None:
            effective_order = TableOrder(source=volume.current, fixed=list(report_order))
        else:
            effective_order = current_order
        previous_view = _table_view(previous_order.canonical(), names)
        current_view = _table_view(effective_order.canonical(), names)
        diff = compare(previous_view["loaded"], current_view["loaded"])
        volume_result: Dict[str, Any] = {
            "volume": volume.name,
            "previous": volume.previous.name,
            "current": volume.current.name,
            "diff": diff,
            "previous_summary": _digest_summary(previous_view, names),
            "current_summary": _digest_summary(current_view, names),
            "order": [row.id for row in effective_order.canonical()],
            "certificates": [],
            "failures": [],
            "ok": True,
        }
        for certificate in volume.certificates:
            error = check_certificate(
                certificate,
                volume.previous,
                previous_order,
                volume.current,
                effective_order,
                names,
                diff,
            )
            entry = {"certificate": dict(certificate.raw), "ok": error is None}
            if error:
                entry.update(error)
                volume_result["failures"].append(entry)
                result["failures"].append(dict(entry, volume=volume.name))
                volume_result["ok"] = False
                result["ok"] = False
            volume_result["certificates"].append(entry)
        if report_failures:
            volume_result["ok"] = False
            result["ok"] = False
            for error in report_failures:
                result["failures"].append(dict(error, volume=volume.name))
        for report_result in report_results:
            report_result["volume"] = volume.name
            if report_result["errors"]:
                result["ok"] = False
                for error in report_result["errors"]:
                    result["failures"].append(
                        dict(error, volume=volume.name, report=report_result["report"])
                    )
            result["reports"].append(report_result)
        result["volumes"].append(volume_result)
        result["representatives"].append(
            _representatives_for_volume(volume, previous_view, current_view, names)
        )
    return result


def _representatives_for_volume(volume, previous_view, current_view, columns):
    return {
        "volume": volume.name,
        "columns": list(columns),
        "previous": {
            digest: {
                "originals": info["originals"],
                "representative": info["representative"],
                "values": info["values"],
            }
            for digest, info in previous_view["digests"].items()
        },
        "current": {
            digest: {
                "originals": info["originals"],
                "representative": info["representative"],
                "values": info["values"],
            }
            for digest, info in current_view["digests"].items()
        },
    }


def _iter_column_sets(columns: Sequence[Column]) -> Iterable[List[Column]]:
    ordered = sorted(columns, key=lambda column: column.index)
    candidates = []
    for size in range(1, len(ordered) + 1):
        for combination in itertools.combinations(ordered, size):
            candidates.append(
                (
                    sum(column.cost for column in combination),
                    tuple(column.index for column in combination),
                    combination,
                )
            )
    candidates.sort(key=lambda item: (item[0], item[1]))
    for _, _, combination in candidates:
        yield list(combination)


def rehearse(raw_order: Any, base_dir: Optional[str] = None) -> Dict[str, Any]:
    """Select the cheapest valid common column set and produce native diffs."""
    order = raw_order if isinstance(raw_order, Order) else parse_order(raw_order, base_dir)
    attempts = []
    for columns in _iter_column_sets(order.columns):
        attempt = solve_columns(order, columns)
        attempts.append(attempt)
        if attempt["ok"]:
            return _finalise(order, attempt, attempts, feasible=True)
    return _finalise(order, attempts[-1] if attempts else None, attempts, feasible=False)


def _finalise(order: Order, attempt, attempts, feasible: bool) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "ok": feasible,
        "columns": attempt["columns"] if attempt else [],
        "cost": attempt["cost"] if attempt else None,
        "column_order": [column.name for column in order.columns],
        "volumes": [],
        "reports": [],
        "representatives": [],
        "attempts": [
            {"columns": item["columns"], "cost": item["cost"], "ok": item["ok"]}
            for item in attempts
        ],
    }
    if attempt is not None:
        result["volumes"] = attempt["volumes"]
        result["reports"] = attempt["reports"]
        result["representatives"] = attempt["representatives"]
    result["failures"] = []
    if not feasible:
        result["columns"] = None
        result["cost"] = None
        result["failures"] = _dedupe_failures(
            [failure for item in attempts for failure in item.get("failures", [])]
        )
    return result


def _dedupe_failures(failures: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    seen = set()
    unique = []
    for failure in failures:
        marker = json.dumps(failure, sort_keys=True, default=str)
        if marker in seen:
            continue
        seen.add(marker)
        unique.append(dict(failure))
    return unique
