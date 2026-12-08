#!/usr/bin/env python

"""
Copyright 2016 Fedele Mantuano (https://twitter.com/fedelemantuano)

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.

Diagnose which mail-parser access path produced old export columns.

Old archive exports were produced by different readers: some stored the
plain value of an ``X-*`` header, others read repeated headers as an
array and stored JSON.  Two such routes can agree on every simple
message and only diverge on a message carrying folded or repeated
headers, so a column's route cannot be settled by inspection — it must
be replayed against the surviving original messages.

This module replays every candidate *reading* with the real mail-parser
accessors (``X``, ``X_json``, ``X_raw`` and the first raw occurrence)
and keeps only the readings that reproduce every stored cell of a
column.  The same column appearing in several export versions is held
to a single reading: evidence from all versions is intersected.  A
column with no checkable evidence is reported as ``unevidenced`` and
left unresolved — no plausible-looking interpretation is ever picked
for it.

Column statuses:

- ``resolved``: exactly one reading reproduces every stored cell; the
  column can be corrected deterministically.
- ``ambiguous``: several readings survive the available evidence.
- ``conflicted``: no reading reproduces the stored cells.
- ``unevidenced``: no surviving original covers a non-empty cell.

A table is correctable only when every column is ``resolved``.

For columns still blocking a revision, the diagnostic scans candidate
archive messages and selects a minimal set worth retrieving first.  A
candidate covers a column when a stored cell exists for its message id
and the surviving readings disagree on that message's headers, so
retrieving it is guaranteed to eliminate at least one reading whatever
the stored cell turns out to say.  The selection therefore depends only
on evidence available before retrieval, never on post-hoc results.

Reading volume stays bounded: only the RFC 5322 header block of each
message is read (bodies and attachments are never opened), one message
at a time, with a per-message cap.  Peak extra memory stays far below
64 MiB even over thousands of candidates carrying large attachments.
"""

import argparse
import csv
import json
import os
import re
from itertools import combinations

from mailparser.core import MailParser
from mailparser.utils import ported_string

DEFAULT_ID_COLUMN = "message_id"

# Per-message header cap.  One bounded header block plus its parsed
# structures are held at a time, so the default keeps peak extra memory
# around two orders of magnitude below the 64 MiB diagnostic budget.
DEFAULT_HEADER_CAP = 1 << 20
MIN_HEADER_CAP = 4096
MAX_HEADER_CAP = 16 << 20

MAX_COUNTEREXAMPLES = 3

# Exact set-cover enumeration is 2**n in the discriminating candidates;
# beyond this many, fall back to the greedy approximation.
EXACT_COVER_LIMIT = 16

_READ_CHUNK = 65536

_HEADER_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*")


def _reading_value(parser, header):
    """Plain ``X`` access; a repeated header surfaces as a JSON array."""
    value = parser._header_value(header)
    if isinstance(value, list):
        return json.dumps(value, ensure_ascii=False)
    return value


def _reading_value_json(parser, header):
    """``X_json`` access: JSON of the decoded object value."""
    return json.dumps(parser._header_value(header), ensure_ascii=False)


def _raw_values(parser, header):
    return [ported_string(v) for v in parser._header_index.get(header, [])]


def _reading_raw_json(parser, header):
    """``X_raw`` access: JSON array of the raw wire values."""
    return json.dumps(_raw_values(parser, header), ensure_ascii=False)


def _reading_first_raw(parser, header):
    """First raw occurrence only, as stored on the wire."""
    values = _raw_values(parser, header)
    return values[0] if values else ""


#: Candidate readings replayed against every stored cell.  Each maps a
#: ``MailParser`` and a lowercased header name to the exact cell text
#: that access path would have produced.
READINGS = {
    "value": _reading_value,
    "value_json": _reading_value_json,
    "raw_json": _reading_raw_json,
    "first_raw": _reading_first_raw,
}


def read_header_block(path, cap=DEFAULT_HEADER_CAP):
    """Read only the RFC 5322 header block of a message file.

    Reading stops at the first empty line — the header/body separator
    of RFC 5322 section 2.1 — or once ``cap`` bytes are consumed.
    Body and attachment octets are never touched.

    Args:
        path (string): path of the raw message file
        cap (int): maximum number of header bytes to read

    Returns:
        bytes of the header block, at most ``cap`` long
    """
    chunks = []
    total = 0
    with open(path, "rb") as handle:
        while total < cap:
            line = handle.readline(min(_READ_CHUNK, cap - total))
            if not line:
                break
            total += len(line)
            if not line.strip(b"\r\n"):
                break
            chunks.append(line)
    return b"".join(chunks)


def load_table(path, id_column=DEFAULT_ID_COLUMN):
    """Load one old export table (CSV, or JSON list of row objects).

    Args:
        path (string): path of the export table
        id_column (string): name of the message id column

    Returns:
        dict with ``name``, ``columns`` and ``rows`` (a list of dicts
        mapping column names to strings)

    Raises:
        ValueError: if the table lacks the id column or is malformed
    """
    name = os.path.splitext(os.path.basename(path))[0]
    if path.lower().endswith(".json"):
        with open(path, encoding="utf-8") as handle:
            rows = json.load(handle)
        valid = isinstance(rows, list)
        valid = valid and all(isinstance(row, dict) for row in rows)
        if not valid:
            raise ValueError(f"table {path!r} is not a list of row objects")
        columns = []
        for row in rows:
            for key in row:
                if key not in columns:
                    columns.append(key)
        rows = [_string_cells(row, columns) for row in rows]
    else:
        with open(path, newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle)
            columns = list(reader.fieldnames or [])
            rows = [_string_cells(row, columns) for row in reader]
    if id_column not in columns:
        raise ValueError(f"table {path!r} lacks id column {id_column!r}")
    return {"name": name, "path": path, "columns": columns, "rows": rows}


def _normalize_header(column):
    """Map an export column name to a header name, or None if unusable."""
    header = column.strip().lower().replace("_", "-")
    return header if _HEADER_NAME_RE.fullmatch(header) else None


def _string_cells(row, columns):
    """Coerce every cell of a table row to a string."""
    cleaned = {}
    for key in columns:
        value = row.get(key)
        cleaned[key] = "" if value is None else str(value)
    return cleaned


def _iter_paths(inputs):
    for item in inputs:
        if os.path.isdir(item):
            for name in sorted(os.listdir(item)):
                full = os.path.join(item, name)
                if os.path.isfile(full):
                    yield full
        else:
            yield item


def _message_id(parser):
    value = parser._header_value("message-id")
    if isinstance(value, list):
        value = value[0] if value else ""
    return str(value).strip()


def _discriminators(coverage, header):
    """Sorted paths of candidates whose readings disagree on a column."""
    return sorted(p for p, covers in coverage.items() if header in covers)


def _reading_values(parser, header):
    """Compute every candidate reading of one header on one message."""
    values = {}
    for reading, func in READINGS.items():
        values[reading] = func(parser, header)
    return values


def _minimum_cover(coverage):
    """Smallest set of paths whose columns union to the full universe.

    Exact enumeration (smallest size first) up to EXACT_COVER_LIMIT
    discriminating candidates; a deterministic greedy approximation
    beyond that.
    """
    universe = set()
    for columns in coverage.values():
        universe |= columns
    if not universe:
        return []
    paths = sorted(coverage)
    if len(paths) <= EXACT_COVER_LIMIT:
        for size in range(1, len(paths) + 1):
            for combo in combinations(paths, size):
                covered = set()
                for path in combo:
                    covered |= coverage[path]
                if covered == universe:
                    return list(combo)
        return []
    remaining = set(universe)
    chosen = []
    while remaining:
        best = max(paths, key=lambda p: len(coverage[p] & remaining))
        gain = coverage[best] & remaining
        if not gain:
            break
        chosen.append(best)
        remaining -= gain
    return chosen


def diagnose(
    tables,
    originals,
    candidates=(),
    *,
    id_column=DEFAULT_ID_COLUMN,
    header_cap=DEFAULT_HEADER_CAP,
    max_counterexamples=MAX_COUNTEREXAMPLES,
):
    """Replay export tables against surviving originals and report.

    Args:
        tables (list): paths of old export tables (CSV or JSON)
        originals (list): paths of surviving original messages
        candidates (list): paths of archive messages that could be
            retrieved to settle unresolved columns
        id_column (string): name of the message id column
        header_cap (int): per-message header read cap in bytes
        max_counterexamples (int): stored mismatches kept per reading

    Returns:
        JSON-serializable dict with per-column statuses and viable
        readings, per-table correctability, the minimal retrieval
        selection, and the I/O budget actually consumed

    Raises:
        ValueError: if ``header_cap`` is outside the supported range
    """
    if not MIN_HEADER_CAP <= header_cap <= MAX_HEADER_CAP:
        raise ValueError(f"header_cap out of range: {header_cap}")

    io_stats = {
        "mails_read": 0,
        "bytes_read": 0,
        "bytes_total": 0,
        "truncated": [],
    }

    def parse_headers(path):
        block = read_header_block(path, header_cap)
        io_stats["mails_read"] += 1
        io_stats["bytes_read"] += len(block)
        io_stats["bytes_total"] += os.path.getsize(path)
        complete = block.endswith((b"\r\n\r\n", b"\n\n"))
        if len(block) >= header_cap and not complete:
            io_stats["truncated"].append(path)
        return MailParser.from_bytes(block)

    table_paths = list(_iter_paths(tables))
    loaded_tables = [load_table(path, id_column) for path in table_paths]
    headers = set()
    for table in loaded_tables:
        for column in table["columns"]:
            if column == id_column:
                continue
            header = _normalize_header(column)
            if header is not None:
                headers.add(header)

    # One parser at a time: only the small reading values are kept, so
    # thousands of originals cannot accumulate parsed structures.
    available = {}
    for path in _iter_paths(originals):
        parser = parse_headers(path)
        message_id = _message_id(parser)
        if message_id and message_id not in available:
            readings_by_header = {}
            for header in sorted(headers):
                readings_by_header[header] = _reading_values(parser, header)
            available[message_id] = readings_by_header
        del parser

    columns = {}
    stored_cells = {}
    for table in loaded_tables:
        for column in table["columns"]:
            if column == id_column:
                continue
            header = _normalize_header(column)
            if header is None:
                continue
            entry = columns.setdefault(
                header,
                {
                    "viable": set(READINGS),
                    "eliminated": {},
                    "evidence_rows": 0,
                },
            )
            for row in table["rows"]:
                message_id = row.get(id_column, "").strip()
                cell = row.get(column, "")
                if not message_id or not cell:
                    # An empty cell may mean "not exported" rather than
                    # "header absent"; it is never used as evidence.
                    continue
                stored_cells.setdefault(header, set()).add(message_id)
                values = available.get(message_id, {}).get(header)
                if values is None:
                    continue
                entry["evidence_rows"] += 1
                for reading, computed in values.items():
                    if reading not in entry["viable"]:
                        continue
                    if computed != cell:
                        entry["viable"].discard(reading)
                        kept = entry["eliminated"].setdefault(reading, [])
                        if len(kept) < max_counterexamples:
                            kept.append(
                                {
                                    "table": table["name"],
                                    "message_id": message_id,
                                    "stored": cell,
                                    "computed": computed,
                                }
                            )

    column_reports = {}
    for header in sorted(columns):
        entry = columns[header]
        viable = len(entry["viable"])
        if entry["evidence_rows"] == 0:
            status = "unevidenced"
        elif viable == 0:
            status = "conflicted"
        elif viable == 1:
            status = "resolved"
        else:
            status = "ambiguous"
        column_reports[header] = {
            "status": status,
            "viable": sorted(entry["viable"]),
            "evidence_rows": entry["evidence_rows"],
            "eliminated": entry["eliminated"],
        }

    table_reports = {}
    for table in loaded_tables:
        status_by_column = {}
        correctable = True
        for column in table["columns"]:
            if column == id_column:
                continue
            header = _normalize_header(column)
            if header is None:
                status = "unmapped"
            else:
                status = column_reports[header]["status"]
            status_by_column[column] = status
            if status != "resolved":
                correctable = False
        table_reports[table["name"]] = {
            "columns": status_by_column,
            "correctable": correctable,
        }

    needs = {
        header
        for header, report in column_reports.items()
        if report["status"] in ("ambiguous", "unevidenced")
    }
    coverage = {}
    message_ids = {}
    candidates_scanned = 0
    for path in _iter_paths(candidates):
        candidates_scanned += 1
        parser = parse_headers(path)
        message_id = _message_id(parser)
        if not message_id:
            continue
        message_ids[path] = message_id
        covers = {}
        for header in sorted(needs):
            if message_id not in stored_cells.get(header, ()):
                continue
            values = {
                reading: READINGS[reading](parser, header)
                for reading in column_reports[header]["viable"]
            }
            if len(set(values.values())) > 1:
                covers[header] = values
        if covers:
            coverage[path] = covers

    cover_sets = {path: set(covers) for path, covers in coverage.items()}
    selected = _minimum_cover(cover_sets)
    selected.sort(key=lambda p: (-len(coverage[p]), p))
    covered = set()
    for path in selected:
        covered |= set(coverage[path])

    discriminators = {
        header: _discriminators(coverage, header) for header in sorted(needs)
    }
    return {
        "id_column": id_column,
        "header_cap": header_cap,
        "readings": sorted(READINGS),
        "columns": column_reports,
        "tables": table_reports,
        "retrieval": {
            "needed": sorted(needs),
            "selected": [
                {
                    "path": path,
                    "message_id": message_ids[path],
                    "covers": coverage[path],
                }
                for path in selected
            ],
            "most_valuable": selected[0] if selected else None,
            "uncovered": sorted(needs - covered),
            "candidates_scanned": candidates_scanned,
            "discriminators": discriminators,
        },
        "io": io_stats,
    }


def main(argv=None):
    """Command-line entry point: print the diagnostic report as JSON."""
    parser = argparse.ArgumentParser(
        description=(
            "Diagnose which mail-parser access path produced each "
            "column of old export tables, and select the minimal set "
            "of archive messages worth retrieving to settle the rest."
        )
    )
    parser.add_argument(
        "--table",
        dest="tables",
        action="append",
        required=True,
        metavar="PATH",
        help="old export table (CSV or JSON); repeatable",
    )
    parser.add_argument(
        "--original",
        dest="originals",
        action="append",
        required=True,
        metavar="PATH",
        help="surviving original message or directory",
    )
    parser.add_argument(
        "--candidate",
        dest="candidates",
        action="append",
        default=[],
        metavar="PATH",
        help="retrievable archive message or directory",
    )
    parser.add_argument(
        "--id-column",
        default=DEFAULT_ID_COLUMN,
        help="name of the message id column",
    )
    parser.add_argument(
        "--header-cap",
        type=int,
        default=DEFAULT_HEADER_CAP,
        help="per-message header read cap in bytes",
    )
    args = parser.parse_args(argv)
    report = diagnose(
        args.tables,
        args.originals,
        args.candidates,
        id_column=args.id_column,
        header_cap=args.header_cap,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
