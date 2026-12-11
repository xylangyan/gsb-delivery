# -*- coding: utf-8 -*-
"""The second read port and cross-port alignment.

Port one is :mod:`note_swap.scanner` (byte-exact, ``skipinitialspace``
equivalent to ``False``).  Port two is the repository's ``unicodecsv`` reader
backed by the standard library parser, configured with
``skipinitialspace=True``: it ignores ASCII spaces immediately after a
delimiter, exactly like the legacy repair-side reader described in the task.

Both ports identify a marker only through a parsed, *unquoted* field; the
alignment with the byte scanner supplies the original quoting information.
"""

from __future__ import annotations

import csv as _stdlib_csv
import queue
import threading
from dataclasses import dataclass
from typing import Callable, Iterator, List, Optional, Sequence, Tuple

from .scanner import RawRecord, iter_raw_records

try:  # unicodecsv is the seeded package and is installed editable in the venv
    import unicodecsv as _unicodecsv
except Exception:  # pragma: no cover - fallback when only stdlib is available
    _unicodecsv = None


@dataclass
class LenientRow:
    ordinal: int
    values: List[str]
    port: str


PortRow = LenientRow


def lenient_rows(
    path: str, encoding: str = "utf-8", skip_initial_space: bool = True
) -> Iterator[LenientRow]:
    """Yield parsed rows from the space-skipping read port.

    The binary file is iterated line by line; quoted records containing real
    newlines are reassembled by the CSV parser.  Decoding uses replacement so
    a defective byte is reported by the byte port instead of killing the
    cross-check.
    """
    with open(path, "rb") as handle:
        if _unicodecsv is not None:
            reader = _unicodecsv.reader(
                handle,
                encoding=encoding,
                errors="replace",
                skipinitialspace=skip_initial_space,
            )
            for ordinal, values in enumerate(reader):
                yield PortRow(ordinal=ordinal, values=list(values), port="lenient")
        else:  # pragma: no cover
            text_handle = _iter_decoded_lines(handle, encoding)
            reader = _stdlib_csv.reader(
                text_handle, skipinitialspace=skip_initial_space
            )
            for ordinal, values in enumerate(reader):
                yield PortRow(ordinal=ordinal, values=list(values), port="lenient")


def _iter_decoded_lines(handle, encoding: str) -> Iterator[str]:
    for raw_line in handle:
        yield raw_line.decode(encoding, errors="replace")


def strict_records(path: str, block_size: int = 65536) -> Iterator[RawRecord]:
    with open(path, "rb") as handle:
        yield from iter_raw_records(handle, block_size=block_size)


def align_pairs(
    strict_records: Iterator[RawRecord],
    lenient_row_iter: Iterator[PortRow],
) -> Iterator[Tuple[RawRecord, Optional[PortRow]]]:
    """Pair real records from both ports by ordinal order.

    The lenient port reports physical blank lines as empty rows; those are
    consumed and skipped so that real records stay aligned.  Blank source
    records from the byte port are yielded with ``None`` as the lenient side.
    """
    lenient_iterator = iter(lenient_row_iter)
    pending_blank_rows: List[PortRow] = []

    def next_real_row() -> Optional[PortRow]:
        while True:
            try:
                row = next(lenient_iterator)
            except StopIteration:
                return None
            if len(row.values) == 0:
                continue
            return row

    for record in strict_records:
        if record.blank:
            yield record, None
            continue
        yield record, next_real_row()


def iter_parallel_pairs(
    strict_factory: Callable[[], Iterator[RawRecord]],
    lenient_factory: Callable[[], Iterator[PortRow]],
    max_buffered: int = 16,
) -> Iterator[Tuple[RawRecord, Optional[PortRow]]]:
    """Streaming version of :func:`run_parallel_pair` with bounded queues."""
    strict_queue: "queue.Queue[object]" = queue.Queue(maxsize=max_buffered)
    lenient_queue: "queue.Queue[object]" = queue.Queue(maxsize=max_buffered)
    sentinel = object()
    errors: List[BaseException] = []

    def run_strict() -> None:
        try:
            for record in strict_factory():
                strict_queue.put(record)
        except BaseException as exc:  # pragma: no cover - propagated below
            errors.append(exc)
        finally:
            strict_queue.put(sentinel)

    def run_lenient() -> None:
        try:
            for row in lenient_factory():
                lenient_queue.put(row)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)
        finally:
            lenient_queue.put(sentinel)

    strict_thread = threading.Thread(target=run_strict, name="note-swap-strict-port", daemon=True)
    lenient_thread = threading.Thread(target=run_lenient, name="note-swap-lenient-port", daemon=True)
    strict_thread.start()
    lenient_thread.start()

    try:
        while True:
            strict_item = strict_queue.get()
            if strict_item is sentinel:
                break
            record = strict_item  # type: ignore[assignment]
            assert isinstance(record, RawRecord)
            if record.blank:
                yield record, None
                continue
            while True:
                lenient_item = lenient_queue.get()
                if lenient_item is sentinel:
                    yield record, None
                    break
                row = lenient_item  # type: ignore[assignment]
                assert isinstance(row, PortRow)
                if len(row.values) != 0:
                    yield record, row
                    break
        if errors:
            raise errors[0]
    finally:
        strict_thread.join(timeout=1.0)
        lenient_thread.join(timeout=1.0)


def run_parallel_pair(
    strict_factory: Callable[[], Iterator[RawRecord]],
    lenient_factory: Callable[[], Iterator[PortRow]],
    max_buffered: int = 16,
) -> List[Tuple[RawRecord, Optional[PortRow]]]:
    """Materialize parallel pairs (small fixtures / tests only)."""
    return list(iter_parallel_pairs(strict_factory, lenient_factory, max_buffered))


def canonical_record_signature(records: Sequence[RawRecord]) -> List[dict]:
    """Canonical, block-size-independent signature of a byte scan."""
    signature: List[dict] = []
    for record in records:
        signature.append(
            {
                "ordinal": record.ordinal,
                "abs_start": record.abs_start,
                "terminator": record.terminator.hex(),
                "blank": record.blank,
                "tokens": [
                    {
                        "start": token.start,
                        "end": token.end,
                        "quoted": token.quoted,
                        "raw_hex": record.token_bytes(token).hex(),
                    }
                    for token in record.tokens
                ],
                "defects": list(record.defects),
            }
        )
    return signature


def compare_block_sizes(
    path: str,
    encoding: str = "utf-8",
    block_sizes: Sequence[int] = (1, 2, 3, 7, 64, 4096, 65536),
) -> dict:
    """Scan the same file at several block sizes and compare signatures."""
    signatures = {}
    for block_size in block_sizes:
        records = scan_file_blocked(path, block_size)
        signatures[block_size] = canonical_record_signature(records)
    baseline_size = block_sizes[0]
    baseline = signatures[baseline_size]
    mismatches = []
    for block_size in block_sizes[1:]:
        if signatures[block_size] != baseline:
            mismatches.append(block_size)
    return {
        "consistent": not mismatches,
        "baseline_block_size": baseline_size,
        "mismatching_block_sizes": mismatches,
        "record_counts": {
            str(size): len(signatures[size]) for size in block_sizes
        },
    }


def scan_file_blocked(path: str, block_size: int) -> List[RawRecord]:
    from .scanner import scan_file

    return scan_file(path, block_size=block_size, encoding="utf-8")
