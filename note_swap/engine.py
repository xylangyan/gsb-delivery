# -*- coding: utf-8 -*-
"""Core orchestration: classify the three source states, cross-check the two
read ports, perform the ``note`` occurrence swap and verify the product by
reopening it from disk.

The pipeline is streaming: only the current CSV record and bounded port
queues are resident.  Every decision carries absolute byte spans so that an
original-byte defect can be reopened and located in both the archived
original column and the finished CSV.
"""

from __future__ import annotations

import json
import os
import uuid
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, BinaryIO, Dict, Iterator, List, Optional, Tuple

from .archive import (
    BatchArchive,
    JsonlSink,
    atomic_write_json,
    copy_byte_exact,
    default_archive_path,
    sha256_file,
    utc_now_iso,
)
from .policy import (
    CODE_HEADER_NOTE_COUNT,
    CODE_MARKER_AMBIGUITY,
    CODE_MARKER_REQUIRED,
    CODE_PORT_FIELD_COUNT,
    CODE_PORT_RECORD_COUNT,
    LEGACY_MARKERS,
    OUT_FORM_BARE_EMPTY,
    OUT_FORM_BARE_TEXT,
    OUT_FORM_LOCKED_VERBATIM,
    OUT_FORM_MARKER,
    OUT_FORM_QUOTED_EMPTY_CLEAR,
    OUT_FORM_QUOTED_TEXT,
    ROLE_DEVICE,
    ROLE_MANUAL,
    STATE_BLANK_UNTRANSCRIBED,
    STATE_CONTENT,
    STATE_EXPLICIT_CLEARED,
    STATE_LEGACY_MARKER,
    STATE_LITERAL_QUOTED,
    STATE_LOCKED_LITERAL,
    STATE_PHYSICAL_MISSING,
    STATUS_READY,
    STATUS_REVIEW,
    LockSet,
    make_blocker,
    normalize_role,
    skip_initial_spaces,
    validate_marker,
)
from .scanner import RawRecord, Token, decode_field, iter_raw_records
from .ports import LenientRow, align_pairs, iter_parallel_pairs, lenient_rows, strict_records


class NoteSwapError(RuntimeError):
    """Base class for note-swap failures."""


class BatchUnderReview(NoteSwapError):
    """Raised by the direct swap API when the batch is held for review."""

    def __init__(self, report: "BatchReport"):
        self.report = report
        super().__init__(
            f"batch held for review: {report.blocker_total} blocking cell(s); "
            f"see {report.review_path or report.archive}"
        )


@dataclass
class BatchReport:
    status: str
    source: str
    encoding: str
    marker: Optional[str]
    block_size: int
    parallel_ports: bool
    archive: Optional[str] = None
    swapped: Optional[str] = None
    review_path: Optional[str] = None
    readback_path: Optional[str] = None
    manifest_path: Optional[str] = None
    header: Dict[str, Any] = field(default_factory=dict)
    counts: Dict[str, int] = field(default_factory=dict)
    blocker_total: int = 0
    blockers: List[Dict[str, Any]] = field(default_factory=list)
    defect_total: int = 0
    defects: List[Dict[str, Any]] = field(default_factory=list)
    port_checks: Dict[str, Any] = field(default_factory=dict)
    readback: Dict[str, Any] = field(default_factory=dict)
    source_info: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "source": self.source,
            "archive": self.archive,
            "swapped": self.swapped,
            "review_path": self.review_path,
            "readback_path": self.readback_path,
            "manifest_path": self.manifest_path,
            "encoding": self.encoding,
            "marker": self.marker,
            "legacy_markers": list(LEGACY_MARKERS),
            "block_size": self.block_size,
            "parallel_ports": self.parallel_ports,
            "header": self.header,
            "counts": self.counts,
            "blocker_total": self.blocker_total,
            "blockers": self.blockers,
            "defect_total": self.defect_total,
            "defects": self.defects,
            "port_checks": self.port_checks,
            "readback": self.readback,
            "source_info": self.source_info,
            "generated_at": utc_now_iso(),
        }


@dataclass
class _TransformResult:
    header: Dict[str, Any]
    counts: Counter
    blockers: List[Dict[str, Any]]
    blocker_total: int
    defects: List[Dict[str, Any]]
    defect_total: int
    port_checks: Dict[str, Any]
    data_rows: int
    records_seen: int
    output_bytes: int


SAMPLE_LIMIT = 500


def _decode_token(token: Token, record: RawRecord, encoding: str) -> str:
    return decode_field(token, record, encoding, errors="replace")


def _strict_encoding_defect(token: Token, record: RawRecord, encoding: str) -> Optional[Dict[str, Any]]:
    raw = record.token_bytes(token)
    try:
        raw.decode(encoding, errors="strict")
        return None
    except UnicodeDecodeError as exc:
        return {
            "kind": "invalid_declared_encoding_byte",
            "offset": token.start + exc.start,
            "length": max(1, exc.end - exc.start),
            "bytes": raw[exc.start:exc.end].hex(),
            "encoding": encoding,
        }


def _classify_note_cell(
    *,
    record: RawRecord,
    pos: int,
    occurrence: int,
    role: str,
    data_row: int,
    lenient_row: Optional[LenientRow],
    encoding: str,
    marker: Optional[str],
    locks: LockSet,
) -> Dict[str, Any]:
    """Classify one of the two same-named note slots in a source row."""
    decision: Dict[str, Any] = {
        "role": role,
        "note_occurrence": occurrence,
        "column_index": pos,
        "data_row": data_row,
        "present": pos < len(record.tokens),
        "state": None,
        "quoted": None,
        "raw_start": None,
        "raw_end": None,
        "raw_hex": None,
        "exact_value": None,
        "strict_parsed": None,
        "lenient_parsed": None,
        "strict_marker": False,
        "lenient_marker": False,
        "lock": None,
        "out_form": None,
        "out_token_hex": None,
        "defects": [],
        "blocker": None,
    }

    if pos >= len(record.tokens):
        decision["state"] = STATE_PHYSICAL_MISSING
        decision["out_form"] = OUT_FORM_MARKER if marker is not None else None
        decision["out_token_hex"] = marker.encode(encoding).hex() if marker is not None else None
        return decision

    token = record.tokens[pos]
    raw = record.token_bytes(token)
    strict_value = _decode_token(token, record, encoding)
    lenient_value: Optional[str]
    if lenient_row is not None and pos < len(lenient_row.values):
        lenient_value = lenient_row.values[pos]
    else:
        lenient_value = None

    lexical_value = raw.decode(encoding, errors="replace")
    lock_rule = locks.matching(
        data_row=data_row,
        role_key=role,
        note_occurrence=occurrence,
        token_start=token.start,
        exact_value=lexical_value,
    )

    decision.update(
        quoted=token.quoted,
        raw_start=token.start,
        raw_end=token.end,
        raw_hex=raw.hex(),
        exact_value=lexical_value,
        strict_parsed=strict_value,
        lenient_parsed=lenient_value,
        lock=lock_rule.to_dict() if lock_rule else None,
    )

    encoding_defect = _strict_encoding_defect(token, record, encoding)
    if encoding_defect:
        decision["defects"].append(encoding_defect)
    for record_defect in record.defects:
        if token.start <= record_defect["offset"] < token.end:
            decision["defects"].append(dict(record_defect))

    strict_marker = marker is not None and (not token.quoted) and strict_value == marker
    lenient_marker = (
        marker is not None
        and lenient_row is not None
        and (not token.quoted)
        and lenient_value == marker
    )
    decision["strict_marker"] = bool(strict_marker)
    decision["lenient_marker"] = bool(lenient_marker)

    if raw == b'""':
        decision["state"] = STATE_EXPLICIT_CLEARED
        decision["out_form"] = OUT_FORM_QUOTED_EMPTY_CLEAR
        decision["out_token_hex"] = raw.hex()
        return decision

    if len(raw) == 0:
        decision["state"] = STATE_BLANK_UNTRANSCRIBED
        decision["out_form"] = OUT_FORM_BARE_EMPTY
        decision["out_token_hex"] = b"".hex()
        return decision

    if lock_rule is not None:
        decision["state"] = STATE_LOCKED_LITERAL
        decision["out_form"] = OUT_FORM_LOCKED_VERBATIM
        decision["out_token_hex"] = raw.hex()
        return decision

    if marker is not None and (not token.quoted) and lexical_value == marker:
        decision["state"] = STATE_LEGACY_MARKER
        decision["out_form"] = OUT_FORM_MARKER
        decision["out_token_hex"] = raw.hex()
        return decision

    if token.quoted and strict_value == marker:
        decision["state"] = STATE_LITERAL_QUOTED
        decision["out_form"] = OUT_FORM_QUOTED_TEXT
        decision["out_token_hex"] = raw.hex()
        return decision

    if marker is not None and (strict_marker or lenient_marker):
        blocker = make_blocker(
            CODE_MARKER_AMBIGUITY,
            "a marker-looking original cell cannot be reconciled with the chosen "
            "marker using the actual raw value; refusing to emit it as missing",
            data_row=data_row,
            record_ordinal=record.ordinal,
            role=role,
            note_occurrence=occurrence,
            column_index=pos,
            offset_start=token.start,
            offset_end=token.end,
            raw_hex=raw.hex(),
            raw_repr=repr(lexical_value),
            strict_value=strict_value,
            lenient_value=lenient_value,
            selected_marker=marker,
            legacy_markers=list(LEGACY_MARKERS),
            skip_initial_space_observed=(
                lenient_value == skip_initial_spaces(strict_value)
                if lenient_value is not None
                else None
            ),
        )
        decision["state"] = STATE_CONTENT
        decision["out_form"] = OUT_FORM_BARE_TEXT if not token.quoted else OUT_FORM_QUOTED_TEXT
        decision["out_token_hex"] = raw.hex()
        decision["blocker"] = blocker
        return decision

    decision["state"] = STATE_CONTENT
    decision["out_form"] = OUT_FORM_QUOTED_TEXT if token.quoted else OUT_FORM_BARE_TEXT
    decision["out_token_hex"] = raw.hex()
    return decision


def transform_stream(
    source: str,
    output: BinaryIO,
    *,
    encoding: str = "utf-8",
    marker: Optional[str] = None,
    block_size: int = 65536,
    locks: Optional[LockSet] = None,
    parallel_ports: bool = False,
    records_sink: Optional[JsonlSink] = None,
    blockers_sink: Optional[JsonlSink] = None,
    defects_sink: Optional[JsonlSink] = None,
    role_order: Tuple[str, str] = (ROLE_DEVICE, ROLE_MANUAL),
) -> _TransformResult:
    """Run the full classify + swap streaming pipeline to ``output``."""
    marker = validate_marker(marker)
    locks = locks or LockSet()
    block_size = max(1, int(block_size))

    blockers: List[Dict[str, Any]] = []
    blocker_count = 0
    defects: List[Dict[str, Any]] = []
    defect_count = 0
    defect_counter = 0
    counts: Counter = Counter()
    port_checks: Dict[str, Any] = {
        "strict_port": {
            "engine": "note_swap.scanner.ByteRecordScanner",
            "skipinitialspace": False,
            "block_size": block_size,
        },
        "lenient_port": {"engine": "unicodecsv.reader(csv)", "skipinitialspace": True},
        "parallel": parallel_ports,
        "space_normalization_confirmed": True,
        "space_normalization_cells": 0,
        "space_normalization_violations": [],
    }

    def add_blocker(blocker: Dict[str, Any]) -> None:
        nonlocal blocker_count
        blocker_count += 1
        if len(blockers) < SAMPLE_LIMIT:
            blockers.append(blocker)
        if blockers_sink is not None:
            blockers_sink.write(blocker)

    if marker is None:
        add_blocker(
            make_blocker(
                CODE_MARKER_REQUIRED,
                "the customer must choose exactly one legacy marker ('?' or ' ?') "
                "for the truly missing column before the batch can be delivered",
                selected_markers=list(LEGACY_MARKERS),
            )
        )

    if parallel_ports:
        pair_iterator: Iterator[Tuple[RawRecord, Optional[LenientRow]]] = iter_parallel_pairs(
            lambda: strict_records(source, block_size),
            lambda: lenient_rows(source, encoding=encoding),
        )
        pair_mode = "parallel_threads"
        lenient_iterator: Optional[Iterator[LenientRow]] = None
    else:
        strict_iterator = strict_records(source, block_size)
        lenient_iterator = iter(lenient_rows(source, encoding=encoding))
        pair_iterator = align_pairs(strict_iterator, lenient_iterator)
        pair_mode = "lockstep"

    try:
        try:
            header_record, header_row = next(pair_iterator)
        except StopIteration:
            raise NoteSwapError(f"source has no CSV records: {source}")

        header_values = [_decode_token(token, header_record, encoding) for token in header_record.tokens]
        note_positions = [index for index, value in enumerate(header_values) if value == "note"]
        header_info: Dict[str, Any] = {
            "ordinal": header_record.ordinal,
            "abs_start": header_record.abs_start,
            "columns": [
                {
                    "index": index,
                    "name": value,
                    "start": token.start,
                    "end": token.end,
                    "quoted": token.quoted,
                }
                for index, (token, value) in enumerate(zip(header_record.tokens, header_values))
            ],
            "note_positions": note_positions,
            "note_occurrences": [
                {
                    "occurrence": occurrence,
                    "column_index": position,
                    "role": role_order[occurrence] if occurrence < len(role_order) else f"note_{occurrence}",
                    "start": header_record.tokens[position].start,
                    "end": header_record.tokens[position].end,
                    "raw_hex": header_record.token_bytes(header_record.tokens[position]).hex(),
                }
                for occurrence, position in enumerate(note_positions)
            ],
            "lenient_header": header_row.values if header_row is not None else None,
        }

        if len(note_positions) != 2:
            add_blocker(
                make_blocker(
                    CODE_HEADER_NOTE_COUNT,
                    f"expected exactly two same-named 'note' columns, found {len(note_positions)}; "
                    "the blocking header cells are named below and the whole batch is held for review",
                    record_ordinal=header_record.ordinal,
                    header_note_positions=note_positions,
                    header_values=header_values,
                )
            )
            output.write(header_record.raw)
            if records_sink is not None:
                records_sink.write(
                    {
                        "record_ordinal": header_record.ordinal,
                        "kind": "header",
                        "abs_start": header_record.abs_start,
                        "terminator": header_record.terminator.hex(),
                        "fields": header_info["columns"],
                        "note_positions": note_positions,
                    }
                )
            return _TransformResult(
                header_info, counts, blockers, blocker_count, defects, defect_count,
                port_checks, 0, 1, len(header_record.raw),
            )

        first_pos, second_pos = note_positions[0], note_positions[1]
        role_position = {
            role_order[0]: first_pos,
            role_order[1]: second_pos,
        }
        destination_position = {
            role_order[0]: second_pos,
            role_order[1]: first_pos,
        }
        header_info["swap"] = {
            "first_note_column": first_pos,
            "second_note_column": second_pos,
            "role_order": list(role_order),
            "mapping": {
                str(first_pos): {
                    "output_role_slot": "first_note_position",
                    "from_role": role_order[1],
                    "source_column": second_pos,
                },
                str(second_pos): {
                    "output_role_slot": "second_note_position",
                    "from_role": role_order[0],
                    "source_column": first_pos,
                },
            },
        }

        header_out_tokens = [header_record.token_bytes(token) for token in header_record.tokens]
        header_out_tokens[first_pos], header_out_tokens[second_pos] = (
            header_out_tokens[second_pos],
            header_out_tokens[first_pos],
        )
        header_line = b",".join(header_out_tokens) + header_record.terminator
        output.write(header_line)
        output_bytes = len(header_line)
        if records_sink is not None:
            records_sink.write(
                {
                    "record_ordinal": header_record.ordinal,
                    "kind": "header",
                    "abs_start": header_record.abs_start,
                    "terminator": header_record.terminator.hex(),
                    "fields": header_info["columns"],
                    "note_positions": note_positions,
                    "output_span": [0, output_bytes],
                    "swap": header_info["swap"],
                }
            )

        data_rows = 0
        records_seen = 1
        strict_real_count = 0
        lenient_real_count = 0
        first_missing_lenient_ordinal: Optional[int] = None
        extra_lenient_row: Optional[LenientRow] = None

        for record, lenient_row in pair_iterator:
            records_seen += 1
            if record.blank:
                output.write(record.raw)
                output_bytes += len(record.raw)
                if records_sink is not None:
                    records_sink.write(
                        {
                            "record_ordinal": record.ordinal,
                            "kind": "blank_line",
                            "abs_start": record.abs_start,
                            "output_span": [output_bytes - len(record.raw), output_bytes],
                        }
                    )
                continue

            strict_real_count += 1
            if lenient_row is not None:
                lenient_real_count += 1
            elif first_missing_lenient_ordinal is None:
                first_missing_lenient_ordinal = record.ordinal

            data_rows += 1
            data_row = data_rows

            if lenient_row is not None and len(lenient_row.values) != len(record.tokens):
                add_blocker(
                    make_blocker(
                        CODE_PORT_FIELD_COUNT,
                        "the two read ports disagree on the field count of this record",
                        data_row=data_row,
                        record_ordinal=record.ordinal,
                        strict_field_count=len(record.tokens),
                        lenient_field_count=len(lenient_row.values),
                    )
                )

            decisions: Dict[str, Dict[str, Any]] = {}
            for occurrence, role in (
                (0, role_order[0]),
                (1, role_order[1]),
            ):
                pos = role_position[role]
                decision = _classify_note_cell(
                    record=record,
                    pos=pos,
                    occurrence=occurrence,
                    role=role,
                    data_row=data_row,
                    lenient_row=lenient_row,
                    encoding=encoding,
                    marker=marker,
                    locks=locks,
                )
                decisions[role] = decision
                counts[decision["state"] or "unknown"] += 1
                if decision["blocker"] is not None:
                    add_blocker(decision["blocker"])

            for token_index, token in enumerate(record.tokens):
                if token.quoted or lenient_row is None or token_index >= len(lenient_row.values):
                    continue
                strict_text = decode_field(token, record, encoding)
                lenient_text = lenient_row.values[token_index]
                port_checks["space_normalization_cells"] += 1
                if lenient_text != skip_initial_spaces(strict_text):
                    port_checks["space_normalization_confirmed"] = False
                    if len(port_checks["space_normalization_violations"]) < 20:
                        port_checks["space_normalization_violations"].append(
                            {
                                "data_row": data_row,
                                "column_index": token_index,
                                "strict": strict_text,
                                "lenient": lenient_text,
                            }
                        )

            width = max(len(record.tokens), max(note_positions) + 1)
            if lenient_row is not None:
                width = max(width, len(lenient_row.values))

            out_parts: List[bytes] = []
            output_spans: Dict[int, List[int]] = {}
            cursor = output_bytes
            for column_index in range(width):
                if column_index == first_pos:
                    source_role = role_order[1]
                    token_hex = decisions[source_role]["out_token_hex"]
                    token_bytes = bytes.fromhex(token_hex) if token_hex else b""
                elif column_index == second_pos:
                    source_role = role_order[0]
                    token_hex = decisions[source_role]["out_token_hex"]
                    token_bytes = bytes.fromhex(token_hex) if token_hex else b""
                elif column_index < len(record.tokens):
                    token_bytes = record.token_bytes(record.tokens[column_index])
                else:
                    token_bytes = b""
                output_spans[column_index] = [cursor, cursor + len(token_bytes)]
                cursor += len(token_bytes)
                if column_index < width - 1:
                    cursor += 1
                out_parts.append(token_bytes)

            line = b",".join(out_parts) + record.terminator
            output.write(line)
            line_start = output_bytes
            output_bytes += len(line)

            record_defect_entries: List[Dict[str, Any]] = []
            note_record: Dict[str, Any] = {}
            for role, decision in decisions.items():
                dest_column = destination_position[role]
                dest_span = output_spans[dest_column]
                note_record[role] = {
                    **decision,
                    "output": {
                        "output_column_index": dest_column,
                        "output_start": dest_span[0],
                        "output_end": dest_span[1],
                        "out_form": decision["out_form"],
                        "out_token_hex": decision["out_token_hex"],
                    },
                }
                for defect in decision["defects"]:
                    enriched = dict(defect)
                    enriched.setdefault("data_row", data_row)
                    enriched.setdefault("record_ordinal", record.ordinal)
                    enriched.setdefault("role", role)
                    enriched.setdefault("note_occurrence", role_order.index(role))
                    if decision["raw_start"] is not None and enriched.get("offset") is not None:
                        delta = dest_span[0] - decision["raw_start"]
                        enriched["mapped_output_offset"] = int(enriched["offset"]) + delta
                        enriched["mapped_output_end"] = int(enriched["offset"]) + int(
                            enriched.get("length", 1)
                        ) + delta
                    record_defect_entries.append(enriched)

            for defect in record_defect_entries:
                defect_counter += 1
                defect["id"] = f"D{defect_counter:06d}"
                defect_count += 1
                if len(defects) < SAMPLE_LIMIT:
                    defects.append(defect)
                if defects_sink is not None:
                    defects_sink.write(defect)

            record_object = {
                "record_ordinal": record.ordinal,
                "kind": "data",
                "data_row": data_row,
                "abs_start": record.abs_start,
                "terminator": record.terminator.hex(),
                "source_field_count": len(record.tokens),
                "lenient_field_count": len(lenient_row.values) if lenient_row is not None else None,
                "output_span": [line_start, output_bytes],
                "fields": [
                    {
                        "index": index,
                        "start": token.start,
                        "end": token.end,
                        "quoted": token.quoted,
                        "value": _decode_token(token, record, encoding),
                    }
                    for index, token in enumerate(record.tokens)
                ],
                "notes": note_record,
                "record_defects": list(record.defects),
            }
            if records_sink is not None:
                records_sink.write(record_object)

        if not parallel_ports and lenient_iterator is not None:
            for row in lenient_iterator:
                if row.values:
                    extra_lenient_row = row
                    break
            if extra_lenient_row is not None or first_missing_lenient_ordinal is not None:
                add_blocker(
                    make_blocker(
                        CODE_PORT_RECORD_COUNT,
                        "the two read ports produced different numbers of records; "
                        "the batch is held for review and the divergence point is named",
                        strict_real_records=strict_real_count,
                        lenient_real_records=lenient_real_count,
                        first_missing_lenient_record_ordinal=first_missing_lenient_ordinal,
                        extra_lenient_record=extra_lenient_row.values if extra_lenient_row else None,
                    )
                )
        else:
            port_checks["parallel_pairing"] = "threads+bounded-queues"

        port_checks["strict_real_records"] = strict_real_count
        port_checks["lenient_real_records"] = lenient_real_count
        port_checks["pair_mode"] = pair_mode
        port_checks["data_rows"] = data_rows

        return _TransformResult(
            header=header_info,
            counts=counts,
            blockers=blockers,
            blocker_total=blocker_count,
            defects=defects,
            defect_total=defect_count,
            port_checks=port_checks,
            data_rows=data_rows,
            records_seen=records_seen,
            output_bytes=output_bytes,
        )
    finally:
        close_iterator = getattr(pair_iterator, "close", None)
        if callable(close_iterator):
            close_iterator()


def classify_output_form(
    token: Token,
    record: RawRecord,
    marker: Optional[str],
    locks: Optional[LockSet] = None,
    data_row: Optional[int] = None,
    role: Optional[str] = None,
    occurrence: Optional[int] = None,
    encoding: str = "utf-8",
    lock_offset: Optional[int] = None,
) -> str:
    raw = record.token_bytes(token)
    if raw == b'""':
        return OUT_FORM_QUOTED_EMPTY_CLEAR
    if len(raw) == 0:
        return OUT_FORM_BARE_EMPTY
    if locks is not None and data_row is not None and role is not None:
        lexical = raw.decode(encoding, errors="replace")
        if locks.matching(data_row, role, occurrence or 0, lock_offset if lock_offset is not None else token.start, lexical):
            return OUT_FORM_LOCKED_VERBATIM
    if marker is not None and not token.quoted and raw.decode(encoding, errors="replace") == marker:
        return OUT_FORM_MARKER
    if token.quoted:
        return OUT_FORM_QUOTED_TEXT
    return OUT_FORM_BARE_TEXT


def readback_product(
    source_path: str,
    product_path: str,
    *,
    encoding: str = "utf-8",
    marker: Optional[str] = None,
    locks: Optional[LockSet] = None,
    block_size: int = 65536,
) -> Dict[str, Any]:
    """Reopen source and product from disk and verify the swapped mapping."""
    locks = locks or LockSet()

    with open(source_path, "rb") as source_handle, open(product_path, "rb") as product_handle:
        source_iter = iter_raw_records(source_handle, block_size=block_size)
        product_iter = iter_raw_records(product_handle, block_size=block_size)
        try:
            source_header = next(source_iter)
            product_header = next(product_iter)
        except StopIteration:
            return {"ok": False, "mismatches": [{"code": "empty_record_set"}], "form_counts": {}}

        source_names = [decode_field(t, source_header, encoding) for t in source_header.tokens]
        product_names = [decode_field(t, product_header, encoding) for t in product_header.tokens]
        source_notes = [i for i, name in enumerate(source_names) if name == "note"]
        product_notes = [i for i, name in enumerate(product_names) if name == "note"]

        mismatches: List[Dict[str, Any]] = []
        form_counts: Counter = Counter()
        note_cells_checked = 0
        locked_total = 0
        quoted_text_total = 0
        locked_samples: List[Dict[str, Any]] = []
        quoted_samples: List[Dict[str, Any]] = []
        source_data_count = 0
        product_data_count = 0

        if source_notes != product_notes or len(source_notes) != 2:
            mismatches.append(
                {
                    "code": "header_note_positions_changed",
                    "source_note_positions": source_notes,
                    "product_note_positions": product_notes,
                }
            )

        marker_bytes = marker.encode(encoding) if marker is not None else None
        for source_record, product_record in zip(source_iter, product_iter):
            if source_record.blank:
                continue
            source_data_count += 1
            if product_record.blank:
                mismatches.append({"code": "product_blank_record_alignment", "source_ordinal": source_record.ordinal})
                continue
            product_data_count += 1
            data_row = source_data_count
            expected_width = max(len(source_record.tokens), max(source_notes) + 1 if source_notes else 0)
            if len(product_record.tokens) != expected_width:
                mismatches.append(
                    {
                        "code": "product_field_width",
                        "data_row": data_row,
                        "source_fields": len(source_record.tokens),
                        "product_fields": len(product_record.tokens),
                    }
                )
            if len(source_notes) != 2:
                continue
            first_pos, second_pos = source_notes
            mapping = (
                (first_pos, ROLE_MANUAL, 1, second_pos),
                (second_pos, ROLE_DEVICE, 0, first_pos),
            )
            for product_column, origin_role, origin_occurrence, source_pos in mapping:
                if product_column >= len(product_record.tokens):
                    mismatches.append(
                        {"code": "missing_product_note_slot", "data_row": data_row, "column": product_column}
                    )
                    continue
                product_token = product_record.tokens[product_column]
                product_raw = product_record.token_bytes(product_token)
                source_token: Optional[Token] = None
                if source_pos < len(source_record.tokens):
                    source_token = source_record.tokens[source_pos]
                    expected_raw = source_record.token_bytes(source_token)
                    origin_present = True
                else:
                    expected_raw = marker_bytes or b""
                    origin_present = False
                if product_raw != expected_raw:
                    mismatches.append(
                        {
                            "code": "swapped_token_mismatch",
                            "data_row": data_row,
                            "product_column": product_column,
                            "origin_role": origin_role,
                            "expected_hex": expected_raw.hex(),
                            "actual_hex": product_raw.hex(),
                        }
                    )
                form = classify_output_form(
                    product_token,
                    product_record,
                    marker,
                    locks=locks,
                    data_row=data_row,
                    role=origin_role,
                    occurrence=origin_occurrence,
                    encoding=encoding,
                    lock_offset=source_token.start if source_token is not None else product_token.start,
                )
                if not origin_present:
                    form = OUT_FORM_MARKER if marker_bytes is not None else form
                form_counts[form] += 1
                note_cells_checked += 1
                cell_summary = {
                    "data_row": data_row,
                    "product_column": product_column,
                    "origin_role": origin_role,
                    "form": form,
                    "raw_hex": product_raw.hex(),
                    "parsed": (
                        product_raw.decode(encoding, errors="replace")
                        if not product_token.quoted
                        else decode_field(product_token, product_record, encoding)
                    ),
                }
                if form == OUT_FORM_LOCKED_VERBATIM:
                    locked_total += 1
                    if len(locked_samples) < 100:
                        locked_samples.append(cell_summary)
                if form == OUT_FORM_QUOTED_TEXT:
                    quoted_text_total += 1
                    if len(quoted_samples) < 100:
                        quoted_samples.append(cell_summary)

        if source_data_count != product_data_count:
            mismatches.append(
                {
                    "code": "data_record_count_changed",
                    "source": source_data_count,
                    "product": product_data_count,
                }
            )

    return {
        "ok": not mismatches,
        "data_rows_checked": source_data_count,
        "source_data_records": source_data_count,
        "product_data_records": product_data_count,
        "note_cells_checked": note_cells_checked,
        "form_counts": dict(form_counts),
        "locked_verbatim_total": locked_total,
        "quoted_text_total": quoted_text_total,
        "locked_verbatim_cells": locked_samples,
        "quoted_text_cells": quoted_samples,
        "mismatches": mismatches[:200],
        "mismatch_total": len(mismatches),
        "reopened_from_disk": True,
        "readback_block_size": block_size,
    }


def _manifest_from_report(report: BatchReport, archive: BatchArchive, manifest_status: str) -> Dict[str, Any]:
    manifest: Dict[str, Any] = {
        "tool": "note_swap",
        "schema_version": 1,
        "generated_at": utc_now_iso(),
        "status": manifest_status,
        "source": {
            "path": "source.csv",
            "original_path": report.source,
            "encoding": report.encoding,
            "declared_encoding": report.encoding,
            "block_size": report.block_size,
            "parallel_ports": report.parallel_ports,
            **report.source_info,
        },
        "policy": {
            "selected_marker": report.marker,
            "legacy_markers": list(LEGACY_MARKERS),
            "locks": [],
        },
        "header": report.header,
        "counts": report.counts,
        "port_checks": report.port_checks,
        "artifacts": {
            "records": "records.jsonl",
            "defects": "defects.jsonl",
            "blockers": "blockers.jsonl",
            "swapped": os.path.basename(report.swapped) if report.swapped else None,
            "readback": "readback.json" if report.readback else None,
            "review": "review.json" if manifest_status == STATUS_REVIEW else None,
            "manifest": "manifest.json",
        },
        "blocker_total": report.blocker_total,
        "defect_total": report.defect_total,
        "readback": report.readback,
    }
    return manifest


def process_batch(
    source: str,
    archive_dir: Optional[str] = None,
    *,
    encoding: str = "utf-8",
    marker: Optional[str] = None,
    block_size: int = 65536,
    locks: Optional[LockSet] = None,
    lock_file: Optional[str] = None,
    parallel_ports: bool = False,
    force: bool = False,
    out_root: Optional[str] = None,
) -> BatchReport:
    """Process one received batch into a provenance archive and swapped CSV."""
    marker = validate_marker(marker)
    if lock_file is not None:
        locks = LockSet.from_file(lock_file)
    elif locks is None:
        sidecar = source + ".locks.json"
        if os.path.isfile(sidecar):
            locks = LockSet.from_file(sidecar)
    locks = locks or LockSet()

    if not os.path.isfile(source):
        raise FileNotFoundError(source)

    if archive_dir is None:
        root = out_root or os.path.join(
            os.path.dirname(os.path.abspath(source)) or ".", "note_archives"
        )
        archive_dir = default_archive_path(root, source)

    archive = BatchArchive(archive_dir)
    archive.prepare(force=force)

    source_info = copy_byte_exact(source, archive.source)
    archive.write_source_hash(source_info["sha256"])

    records_sink = JsonlSink(archive.records)
    defects_sink = JsonlSink(archive.defects)
    blockers_sink = JsonlSink(archive.blockers)
    candidate = archive.candidate_product()

    try:
        with open(candidate, "wb") as output:
            result = transform_stream(
                source,
                output,
                encoding=encoding,
                marker=marker,
                block_size=block_size,
                locks=locks,
                parallel_ports=parallel_ports,
                records_sink=records_sink,
                blockers_sink=blockers_sink,
                defects_sink=defects_sink,
            )
        records_sink.close()
        defects_sink.close()
        blockers_sink.close()

        report = BatchReport(
            status=STATUS_READY,
            source=os.path.abspath(source),
            archive=archive.path,
            encoding=encoding,
            marker=marker,
            block_size=block_size,
            parallel_ports=parallel_ports,
            header=result.header,
            counts=dict(result.counts),
            blocker_total=result.blocker_total,
            blockers=result.blockers,
            defect_total=result.defect_total,
            defects=result.defects,
            port_checks=result.port_checks,
            source_info=source_info,
        )
        report.manifest_path = archive.manifest

        if result.blocker_total:
            report.status = STATUS_REVIEW
            report.review_path = archive.review
            archive.discard_candidate(candidate)
            review_payload = {
                "status": STATUS_REVIEW,
                "generated_at": utc_now_iso(),
                "source": report.source,
                "encoding": encoding,
                "selected_marker": marker,
                "legacy_markers": list(LEGACY_MARKERS),
                "blocker_total": result.blocker_total,
                "blockers_file": "blockers.jsonl",
                "blockers": result.blockers,
                "counts": dict(result.counts),
                "port_checks": result.port_checks,
                "next_action": (
                    "Resolve the named original cells (blockers.jsonl), choose the single "
                    "authorized marker and re-run; no swapped.csv was published."
                ),
            }
            atomic_write_json(archive.review, review_payload)
            report.blockers = result.blockers
            manifest = _manifest_from_report(report, archive, STATUS_REVIEW)
            manifest["policy"]["locks"] = locks.to_list()
            archive.write_manifest(manifest)
            return report

        readback = readback_product(
            source,
            candidate,
            encoding=encoding,
            marker=marker,
            locks=locks,
            block_size=min(block_size, 65536) if block_size > 65536 else block_size,
        )
        report.readback = readback
        if not readback["ok"]:
            report.status = STATUS_REVIEW
            report.review_path = archive.review
            archive.discard_candidate(candidate)
            blockers = list(result.blockers)
            for mismatch in readback["mismatches"]:
                blockers.append(make_blocker("readback_mismatch", "reopened product failed verification", mismatch=mismatch))
            report.blocker_total = len(blockers)
            report.blockers = blockers[:500]
            atomic_write_json(
                archive.review,
                {
                    "status": STATUS_REVIEW,
                    "generated_at": utc_now_iso(),
                    "blocker_total": report.blocker_total,
                    "readback": readback,
                    "blockers": blockers[:500],
                },
            )
            manifest = _manifest_from_report(report, archive, STATUS_REVIEW)
            manifest["policy"]["locks"] = locks.to_list()
            archive.write_manifest(manifest)
            return report

        archive.publish_product(candidate)
        archive.write_readback(readback)
        swapped_info = {"bytes": os.path.getsize(archive.swapped), "sha256": sha256_file(archive.swapped)}
        report.swapped = archive.swapped
        report.readback_path = archive.readback
        manifest = _manifest_from_report(report, archive, STATUS_READY)
        manifest["policy"]["locks"] = locks.to_list()
        manifest["artifacts"]["swapped_sha256"] = swapped_info["sha256"]
        manifest["artifacts"]["swapped_bytes"] = swapped_info["bytes"]
        archive.write_manifest(manifest)
        return report
    except BaseException:
        archive.discard_candidate(candidate)
        for sink in (records_sink, defects_sink, blockers_sink):
            try:
                sink.close()
            except Exception:
                pass
        raise


def swap_file(
    source: str,
    destination: str,
    *,
    encoding: str = "utf-8",
    marker: Optional[str] = None,
    block_size: int = 65536,
    locks: Optional[LockSet] = None,
    lock_file: Optional[str] = None,
    parallel_ports: bool = False,
) -> BatchReport:
    """Streaming swap to a destination path with atomic publication.

    On the review gate the temporary product is removed and any previously
    existing complete ``destination`` is left untouched;
    :class:`BatchUnderReview` carries the named blocking cells.
    """
    marker = validate_marker(marker)
    if lock_file is not None:
        locks = LockSet.from_file(lock_file)
    elif locks is None:
        sidecar = source + ".locks.json"
        if os.path.isfile(sidecar):
            locks = LockSet.from_file(sidecar)
    locks = locks or LockSet()

    destination = os.path.abspath(destination)
    directory = os.path.dirname(destination) or "."
    os.makedirs(directory, exist_ok=True)
    candidate = os.path.join(directory, f".swap-tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}.csv")

    try:
        with open(candidate, "wb") as output:
            result = transform_stream(
                source,
                output,
                encoding=encoding,
                marker=marker,
                block_size=block_size,
                locks=locks,
                parallel_ports=parallel_ports,
            )
        report = BatchReport(
            status=STATUS_READY,
            source=os.path.abspath(source),
            swapped=destination,
            encoding=encoding,
            marker=marker,
            block_size=block_size,
            parallel_ports=parallel_ports,
            header=result.header,
            counts=dict(result.counts),
            blocker_total=result.blocker_total,
            blockers=result.blockers,
            defect_total=result.defect_total,
            defects=result.defects,
            port_checks=result.port_checks,
        )
        if result.blocker_total:
            os.unlink(candidate)
            report.status = STATUS_REVIEW
            raise BatchUnderReview(report)

        readback = readback_product(
            source,
            candidate,
            encoding=encoding,
            marker=marker,
            locks=locks,
            block_size=block_size,
        )
        report.readback = readback
        if not readback["ok"]:
            os.unlink(candidate)
            report.status = STATUS_REVIEW
            report.blocker_total = len(readback["mismatches"])
            raise BatchUnderReview(report)

        os.replace(candidate, destination)
        return report
    except BatchUnderReview:
        raise
    except BaseException:
        if os.path.exists(candidate):
            try:
                os.unlink(candidate)
            except OSError:
                pass
        raise


def _read_byte_window(path: str, start: int, end: int, context: int = 24) -> Dict[str, Any]:
    file_size = os.path.getsize(path)
    window_start = max(0, start - context)
    window_end = min(file_size, end + context)
    with open(path, "rb") as handle:
        handle.seek(window_start)
        window = handle.read(window_end - window_start)
        handle.seek(start)
        exact = handle.read(max(0, end - start))
    return {
        "path": path,
        "file_size": file_size,
        "requested_span": [start, end],
        "context_window_span": [window_start, window_end],
        "exact_hex": exact.hex(),
        "exact_repr": repr(exact),
        "window_hex": window.hex(),
        "window_repr": repr(window),
    }


def _iter_jsonl(path: str) -> Iterator[Dict[str, Any]]:
    with open(path, "rb") as handle:
        for line in handle:
            line = line.strip()
            if line:
                yield json.loads(line.decode("utf-8"))


def locate_cell(archive_dir: str, data_row: int, role: str) -> Dict[str, Any]:
    """Reopen the archived source and product and locate one note cell."""
    role = normalize_role(role)
    if role not in (ROLE_DEVICE, ROLE_MANUAL):
        raise NoteSwapError(f"role must be 'device' or 'manual', got {role!r}")
    archive = BatchArchive(archive_dir)
    match = None
    for record in _iter_jsonl(archive.records):
        if record.get("kind") == "data" and record.get("data_row") == data_row:
            match = record
            break
    if match is None:
        raise NoteSwapError(f"no data row {data_row} in {archive.records}")
    note = match["notes"][role]
    if note.get("raw_start") is not None and note.get("raw_end") is not None:
        source_window = _read_byte_window(archive.source, note["raw_start"], note["raw_end"])
    else:
        source_window = None
    output = note.get("output", {})
    product_window = None
    if os.path.exists(archive.swapped) and output and output.get("output_start") is not None:
        product_window = _read_byte_window(archive.swapped, output["output_start"], output["output_end"])
    return {
        "archive": archive.path,
        "data_row": data_row,
        "role": role,
        "record_ordinal": match["record_ordinal"],
        "source_cell": note,
        "source_reopen": source_window,
        "product_cell": output,
        "product_reopen": product_window,
    }


def locate_defect(archive_dir: str, defect_id: str) -> Dict[str, Any]:
    """Locate a recorded original-byte defect in source and reopened product."""
    archive = BatchArchive(archive_dir)
    target = None
    defect_index = -1
    for index, defect in enumerate(_iter_jsonl(archive.defects)):
        if defect.get("id") == defect_id or f"D{index + 1:06d}" == defect_id:
            target = defect
            defect_index = index
            break
    if target is None:
        for index, defect in enumerate(_iter_jsonl(archive.defects)):
            if defect_id == str(defect.get("offset")):
                target = defect
                defect_index = index
                break
    if target is None:
        raise NoteSwapError(f"defect {defect_id!r} not found in {archive.defects}")

    offset = int(target["offset"])
    length = int(target.get("length") or 1)
    source_window = _read_byte_window(archive.source, offset, offset + length)
    result: Dict[str, Any] = {
        "archive": archive.path,
        "defect_index": defect_index,
        "defect": target,
        "source_reopen": source_window,
        "product_reopen": None,
        "same_bytes_in_product": None,
    }
    mapped_offset = target.get("mapped_output_offset")
    mapped_end = target.get("mapped_output_end")
    if os.path.exists(archive.swapped) and mapped_offset is not None:
        end = int(mapped_end) if mapped_end is not None else int(mapped_offset) + length
        product_window = _read_byte_window(archive.swapped, int(mapped_offset), end)
        result["product_reopen"] = product_window
        defect_hex = target.get("bytes") or source_window["exact_hex"]
        result["same_bytes_in_product"] = product_window["exact_hex"] == defect_hex
    return result


def verify_archive(archive_dir: str) -> Dict[str, Any]:
    """Re-run read-back verification against the published archive artifacts."""
    archive = BatchArchive(archive_dir)
    if not os.path.exists(archive.manifest):
        raise NoteSwapError(f"manifest not found: {archive.manifest}")
    with open(archive.manifest, "r", encoding="utf-8") as handle:
        manifest = json.load(handle)
    policy = manifest.get("policy", {})
    locks = LockSet.from_data({"locks": policy.get("locks", [])})
    readback = readback_product(
        archive.source,
        archive.swapped,
        encoding=manifest.get("source", {}).get("encoding", "utf-8"),
        marker=policy.get("selected_marker"),
        locks=locks,
    )
    atomic_write_json(archive.readback, readback)
    return readback
