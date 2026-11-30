"""A byte-preserving archive for MessagePack observation reports.

A report is a MessagePack array.  Every member is::

    [time, original_id, body]

``time`` is the actual observation time, ``original_id`` is unique within the
sending station, and ``body`` is an arbitrary MessagePack value.  Reports from
different stations are merged into immutable volumes ordered by actual time,
then by configured station order, then by original id.

The implementation reads and copies MessagePack bytes directly instead of
re-packing values.  Non-shortest integer encodings, original map key order, and
every other detail of a member's original encoding therefore survive.

Example::

    archive = Archive("/srv/observations", stations=["station-b", "station-a"])
    archive.ingest("station-a", report_bytes, confirm_to=6)
    archive.ingest("station-b", other_bytes, confirm_to=5)
    volume = archive.seal_until(2)
    entry = archive.get("station-a", 17)
    entry.original_range    # range in the original report
    entry.volume_range      # range in the sealed volume

An incomplete batch is spooled to disk.  Nothing from that batch, including its
confirmation watermark, becomes visible until the whole batch has been parsed
and every report item has been validated.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import uuid
from typing import BinaryIO, Iterable, Sequence

from .errors import (
    ArchiveCorruptError,
    ConfirmationViolationError,
    IncompleteBatchError,
    ItemConflictError,
    LateItemError,
    NoPendingBatchError,
    NothingToSealError,
    ReportShapeError,
    SealNotReadyError,
    SealOrderError,
    UnknownStation,
)
from .models import ByteRange, Conflict, Entry, IngestResult, Volume
from .raw import (
    ReportStore,
    ReportView,
    files_ranges_equal,
    ranges_equal,
    scan_batch,
    scan_report,
)
from .store import (
    StateStore,
    decode_value,
    encode_value,
    id_sort_key,
    time_db_value,
    time_number,
)
from .volume import (
    read_manifest,
    spool_path,
    validate_header,
    volume_paths,
    volume_sha256,
    write_manifest,
)


class BatchWriter:
    """A batch being spooled to local disk.

    Bytes may be supplied in chunks cut at any offset.  ``commit()`` parses the
    complete spool before making the batch or its confirmation visible.  If the
    spool ends in the middle of a report, ``commit()`` raises
    :class:`IncompleteBatchError` and leaves the batch open so more bytes can be
    appended.
    """

    def __init__(
        self,
        archive: "Archive",
        station: str,
        confirm_to=None,
        *,
        path: str | None = None,
        fp: BinaryIO | None = None,
    ):
        self.archive = archive
        self.station = station
        self.confirm_to = confirm_to
        self.path = path or os.path.join(
            archive.spool_dir, f"batch-{uuid.uuid4().hex}.part"
        )
        self._fp = fp or open(self.path, "ab")
        self._closed = False
        self.bytes_written = self._fp.tell()

    def feed(self, data) -> int:
        if self._closed:
            raise ValueError("batch is already closed")
        view = memoryview(data)
        if view.itemsize != 1:
            raise ValueError("batch data must be a single-byte buffer")
        if not view.contiguous:
            view = memoryview(view.tobytes())
        written = self._fp.write(view)
        self.bytes_written += written
        self._fp.flush()
        return written

    write = feed
    append = feed

    def commit(self) -> IngestResult:
        if self._closed:
            raise ValueError("batch is already closed")
        self._fp.flush()
        os.fsync(self._fp.fileno())
        self._fp.close()
        self._closed = True
        try:
            result = self.archive._accept_batch(
                self.station,
                self.path,
                self.bytes_written,
                self.confirm_to,
            )
        except IncompleteBatchError:
            self._fp = open(self.path, "ab")
            self._closed = False
            raise
        except BaseException:
            self._remove()
            self.archive._drop_active(self)
            self.archive._clear_active_meta()
            raise
        self._remove()
        self.archive._drop_active(self)
        self.archive._clear_active_meta()
        return result

    finish = commit

    def abort(self) -> None:
        if not self._closed:
            self._fp.close()
            self._closed = True
        self.archive._drop_active(self)
        self.archive._clear_active_meta()
        self._remove()

    def _remove(self) -> None:
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass


class Archive:
    """Persistent archive of original MessagePack report bytes."""

    def __init__(
        self,
        root: str,
        stations: Sequence[str] | None = None,
        *,
        create: bool = True,
    ):
        self.root = os.path.abspath(os.fspath(root))
        self.reports_dir = os.path.join(self.root, "reports")
        self.volumes_dir = os.path.join(self.root, "volumes")
        self.spool_dir = os.path.join(self.root, "spool")
        if create:
            for directory in (self.reports_dir, self.volumes_dir, self.spool_dir):
                os.makedirs(directory, exist_ok=True)
        elif not os.path.isdir(self.root):
            raise FileNotFoundError(self.root)

        self.state = StateStore(os.path.join(self.root, "state.sqlite3"))
        self.state.require_schema()
        self.report_store = ReportStore(self.reports_dir)
        self._active: BatchWriter | None = None
        self._station_order = self._load_or_register_stations(stations, create=create)
        self._ordinals = {name: i for i, name in enumerate(self._station_order)}

    def close(self) -> None:
        if self._active is not None:
            self._active._fp.flush()
            os.fsync(self._active._fp.fileno())
            self._active._fp.close()
            self._active._closed = True
            self._active = None
        self.state.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def _load_or_register_stations(
        self, stations: Sequence[str] | None, *, create: bool
    ) -> tuple[str, ...]:
        rows = self.state.conn.execute(
            "SELECT name, ordinal FROM stations ORDER BY ordinal"
        ).fetchall()
        stored = tuple(row["name"] for row in rows)
        if stations is None:
            if not stored:
                raise UnknownStation("no stations configured in this archive")
            return stored

        names = tuple(stations)
        if not names or len(set(names)) != len(names):
            raise ValueError("station names must be non-empty and unique")
        if any(not isinstance(name, str) or not name for name in names):
            raise ValueError("station names must be non-empty strings")

        if stored:
            if stored != names:
                raise UnknownStation(
                    f"station order mismatch: archive has {stored!r}, got {names!r}"
                )
            return stored
        if not create:
            raise UnknownStation("archive has no stations")
        with self.state.transaction():
            for ordinal, name in enumerate(names):
                self.state.conn.execute(
                    "INSERT INTO stations (name, ordinal) VALUES (?, ?)",
                    (name, ordinal),
                )
            self.state.set_meta("station_order", json.dumps(list(names)))
        return names

    @property
    def stations(self) -> tuple[str, ...]:
        return self._station_order

    @property
    def last_sealed_time(self):
        text = self.state.get_meta("last_sealed_time")
        return decode_value(text) if text is not None else None

    @property
    def last_volume_id(self) -> int:
        row = self.state.conn.execute("SELECT MAX(volume_id) AS m FROM volumes").fetchone()
        return int(row["m"] or 0)

    def _require_station(self, station: str) -> int:
        try:
            return self._ordinals[station]
        except KeyError:
            raise UnknownStation(station) from None

    # ------------------------------------------------------------------
    # ingestion

    def begin_batch(
        self, station: str, confirm_to=None, *, resume: bool = False
    ) -> BatchWriter:
        self._require_station(station)
        if self._active is not None:
            raise RuntimeError("a batch is already being written")
        if confirm_to is not None:
            _validate_confirmation(confirm_to)
        if resume:
            writer = self._open_resumed_batch()
            if writer is not None:
                if writer.station != station:
                    writer._fp.close()
                    writer._closed = True
                    raise RuntimeError(
                        f"spooled batch belongs to station {writer.station!r}"
                    )
                if confirm_to is not None:
                    writer.confirm_to = confirm_to
                self._active = writer
                return writer
        writer = BatchWriter(self, station, confirm_to)
        self._active = writer
        self._write_active_meta(writer)
        return writer

    def _open_resumed_batch(self) -> BatchWriter | None:
        meta_path = self._active_meta_path()
        try:
            with open(meta_path, "r", encoding="utf-8") as fp:
                meta = json.load(fp)
        except FileNotFoundError:
            return None
        part = os.path.join(self.spool_dir, meta["part"])
        if not os.path.exists(part):
            os.unlink(meta_path)
            return None
        fp = open(part, "ab")
        return BatchWriter(
            self,
            meta["station"],
            decode_value(meta["confirm_to"]) if meta.get("confirm_to") else None,
            path=part,
            fp=fp,
        )

    def resume_batch(self) -> BatchWriter:
        if self._active is not None:
            return self._active
        writer = self._open_resumed_batch()
        if writer is None:
            raise NoPendingBatchError("no spooled batch to resume")
        self._active = writer
        return writer

    @property
    def has_active_batch(self) -> bool:
        return self._active is not None or os.path.exists(self._active_meta_path())

    def feed(self, data) -> int:
        if self._active is None:
            self.resume_batch()
        return self._active.feed(data)

    append = feed

    def commit_batch(self) -> IngestResult:
        if self._active is None:
            self.resume_batch()
        return self._active.commit()

    finish_batch = commit_batch

    def abort_batch(self) -> None:
        if self._active is not None:
            self._active.abort()
            return
        meta_path = self._active_meta_path()
        try:
            with open(meta_path, "r", encoding="utf-8") as fp:
                meta = json.load(fp)
        except FileNotFoundError:
            return
        part = os.path.join(self.spool_dir, meta["part"])
        try:
            os.unlink(part)
        except FileNotFoundError:
            pass
        self._clear_active_meta()

    discard_batch = abort_batch

    def ingest(self, station: str, payload, confirm_to=None) -> IngestResult:
        """Accept one complete batch supplied as a bytes-like object.

        If ``payload`` does not end on a report boundary the batch is discarded
        and :class:`IncompleteBatchError` is raised.  Use ``begin_batch`` and
        ``feed`` to retain a partial batch and finish it later.
        """

        writer = self.begin_batch(station, confirm_to)
        try:
            writer.feed(payload)
            return writer.commit()
        except IncompleteBatchError:
            writer.abort()
            raise
        except BaseException:
            if self._active is writer:
                writer.abort()
            raise

    def ingest_chunks(
        self, station: str, chunks: Iterable, confirm_to=None
    ) -> IngestResult:
        writer = self.begin_batch(station, confirm_to)
        try:
            for chunk in chunks:
                writer.feed(chunk)
            return writer.commit()
        except IncompleteBatchError:
            writer.abort()
            raise
        except BaseException:
            if self._active is writer:
                writer.abort()
            raise

    def ingest_file(self, station: str, file, confirm_to=None) -> IngestResult:
        """Ingest a complete batch from a binary file object."""

        return self.ingest_chunks(station, iter(lambda: file.read(1024 * 1024), b""), confirm_to)

    def ingest_path(self, station: str, path: str, confirm_to=None) -> IngestResult:
        """Ingest a complete batch from a local file."""

        with open(path, "rb") as fp:
            return self.ingest_file(station, fp, confirm_to)

    def confirm(self, station: str, confirm_to) -> None:
        """Advance a station's confirmation watermark without a new report."""

        self._require_station(station)
        _validate_confirmation(confirm_to)
        with self.state.transaction():
            self._apply_confirmation(station, confirm_to)

    def _apply_confirmation(self, station: str, confirm_to) -> None:
        row = self.state.conn.execute(
            "SELECT confirm_to FROM stations WHERE name = ?", (station,)
        ).fetchone()
        previous = decode_value(row["confirm_to"]) if row["confirm_to"] else None
        if previous is not None and _compare_times(confirm_to, previous) <= 0:
            return
        self.state.conn.execute(
            "UPDATE stations SET confirm_to = ? WHERE name = ?",
            (encode_value(confirm_to), station),
        )

    def _accept_batch(
        self,
        station: str,
        path: str,
        length: int,
        confirm_to,
    ) -> IngestResult:
        self._require_station(station)

        with open(path, "rb") as fp:
            reports, batch_sha256 = scan_batch(
                fp, start=0, end=length, store=self.report_store
            )

        self._validate_report_boundaries(reports, length)

        accepted_count = 0
        duplicate_count = 0

        with self.state.transaction():
            station_row = self.state.conn.execute(
                "SELECT confirm_to, stream_length FROM stations WHERE name = ?",
                (station,),
            ).fetchone()
            previous = (
                decode_value(station_row["confirm_to"])
                if station_row["confirm_to"]
                else None
            )
            stream_base = int(station_row["stream_length"])
            sealed_to = self.last_sealed_time

            batch_cursor = self.state.conn.execute(
                "INSERT INTO batches "
                "(station, sha256, length, report_count, item_count, accepted, confirm_to) "
                "VALUES (?, ?, ?, ?, 0, 0, ?)",
                (
                    station,
                    batch_sha256,
                    length,
                    len(reports),
                    encode_value(confirm_to) if confirm_to is not None else None,
                ),
            )
            batch_id = int(batch_cursor.lastrowid)

            for report_index, report in enumerate(reports):
                report_path = self.report_store.path_for(report.sha256)

                def consume(member, _report_start=report.start, _header=report.header_length):
                    nonlocal accepted_count, duplicate_count
                    _validate_member_fields(member)
                    key = encode_value(member.original_id)
                    row = self.state.conn.execute(
                        "SELECT * FROM entries WHERE station = ? AND id_json = ?",
                        (station, key),
                    ).fetchone()
                    if row is not None:
                        entry = self._entry_from_row(row)
                        if not self._member_bytes_match(entry, report_path, member):
                            raise ItemConflictError(_make_conflict(entry, member))
                        duplicate_count += 1
                        return

                    if sealed_to is not None and _compare_times(
                        member.time, sealed_to
                    ) <= 0:
                        raise LateItemError(
                            station, member.original_id, member.time, sealed_to
                        )
                    if previous is not None and _compare_times(
                        member.time, previous
                    ) <= 0:
                        raise ConfirmationViolationError(
                            station, member.time, previous
                        )

                    batch_offset = report.start + member.offset
                    entry = Entry(
                        station=station,
                        original_id=member.original_id,
                        time=member.time,
                        original_range=ByteRange(member.offset, member.length),
                        batch_range=ByteRange(batch_offset, member.length),
                        stream_range=ByteRange(
                            stream_base + batch_offset, member.length
                        ),
                        report_sha256=report.sha256,
                        report_index=report_index,
                        item_index=member.item_index,
                        report_length=report.length,
                        raw_length=member.length,
                        sha256=member.sha256,
                    )
                    self._insert_entry(entry, batch_sha256)
                    accepted_count += 1

                with self.report_store.open(report.sha256) as report_fp:
                    rescanned = scan_report(
                        report_fp,
                        report_index,
                        expected_length=report.length,
                        consumer=consume,
                    )
                if (
                    rescanned.sha256 != report.sha256
                    or rescanned.length != report.length
                    or rescanned.item_count != report.item_count
                ):
                    raise ArchiveCorruptError(
                        f"stored report {report.sha256} changed between scans"
                    )

            for report in reports:
                self.state.conn.execute(
                    "INSERT OR IGNORE INTO reports "
                    "(sha256, length, header_length, item_count) VALUES (?, ?, ?, ?)",
                    (report.sha256, report.length, report.header_length, report.item_count),
                )
                row = self.state.conn.execute(
                    "SELECT length FROM reports WHERE sha256 = ?", (report.sha256,)
                ).fetchone()
                if row is None or row["length"] != report.length:
                    raise ArchiveCorruptError(
                        f"report hash {report.sha256} has conflicting lengths"
                    )

            self.state.conn.execute(
                "UPDATE batches SET item_count = ?, accepted = 1 WHERE batch_id = ?",
                (accepted_count + duplicate_count, batch_id),
            )
            self.state.conn.execute(
                "UPDATE stations SET stream_length = stream_length + ?, "
                "batch_count = batch_count + 1, report_count = report_count + ? "
                "WHERE name = ?",
                (length, len(reports), station),
            )
            if confirm_to is not None:
                self._apply_confirmation(station, confirm_to)

        return IngestResult(
            station=station,
            confirm_to=confirm_to,
            accepted_count=accepted_count,
            duplicate_count=duplicate_count,
            batch_length=length,
            report_count=len(reports),
            batch_sha256=batch_sha256,
            batch_id=batch_id,
        )

    def _validate_report_boundaries(self, reports, length: int) -> None:
        if not reports:
            raise IncompleteBatchError("batch contains no complete report", unread=0)
        offset = 0
        for report in reports:
            if report.start != offset:
                raise ArchiveCorruptError("report offsets are not contiguous")
            if report.length <= 0:
                raise ArchiveCorruptError("empty report range")
            offset += report.length
        if offset != length:
            raise ArchiveCorruptError("trailing bytes after the last report")

    def _member_bytes_match(self, entry: Entry, report_path: str, member) -> bool:
        if entry.raw_length != member.length or entry.sha256 != member.sha256:
            return False
        existing_path = self.report_store.path_for(entry.report_sha256)
        try:
            return files_ranges_equal(
                existing_path,
                entry.original_range.start,
                report_path,
                member.offset,
                member.length,
            )
        except FileNotFoundError:
            return False
        except OSError:
            return False

    def _insert_entry(self, entry: Entry, batch_sha256: str) -> None:
        self.state.conn.execute(
            "INSERT INTO entries ("
            "station, id_json, id_sort, time_json, time_num, "
            "original_start, original_length, batch_start, batch_length, "
            "stream_start, stream_length, report_sha256, report_length, "
            "report_index, item_index, sha256, raw_length, batch_sha256"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                entry.station,
                encode_value(entry.original_id),
                _id_sort_text(entry.original_id),
                encode_value(entry.time),
                time_db_value(entry.time),
                entry.original_range.start,
                entry.original_range.length,
                entry.batch_range.start,
                entry.batch_range.length,
                entry.stream_range.start,
                entry.stream_range.length,
                entry.report_sha256,
                entry.report_length,
                entry.report_index,
                entry.item_index,
                entry.sha256,
                entry.raw_length,
                batch_sha256,
            ),
        )

    # ------------------------------------------------------------------
    # sealing

    def seal_until(self, seal_time) -> Volume:
        """Publish all unsealed members with ``time <= seal_time``.

        Sealing is allowed only when every configured station has confirmed at
        least to ``seal_time``.  The volume is immutable and its members retain
        their original MessagePack bytes.
        """

        _validate_confirmation(seal_time)
        previous_seal = self.last_sealed_time
        if previous_seal is not None and _compare_times(seal_time, previous_seal) < 0:
            raise SealOrderError(
                f"seal time {seal_time!r} precedes previous seal {previous_seal!r}"
            )

        confirmations = {name: self.confirmation(name) for name in self._station_order}
        missing = {
            name: value
            for name, value in confirmations.items()
            if value is None or _compare_times(value, seal_time) < 0
        }
        if missing:
            raise SealNotReadyError(seal_time, missing)

        candidates = [
            entry
            for entry in self.pending_entries()
            if _compare_times(entry.time, seal_time) <= 0
        ]
        if not candidates:
            raise NothingToSealError(f"no unsealed members at or before {seal_time!r}")

        candidates.sort(key=self._entry_sort_key)
        volume_id = self.last_volume_id + 1
        final_path, manifest_path = volume_paths(self.root, volume_id)
        temp_path = spool_path(self.root, volume_id)

        header_length, total_size, ranges, volume_hash = self._write_volume_file(
            temp_path, candidates
        )
        if total_size != os.path.getsize(temp_path):
            os.unlink(temp_path)
            raise ArchiveCorruptError("volume size changed while writing")

        manifest = {
            "format": "gsb-archive-volume",
            "version": 1,
            "volume_id": volume_id,
            "seal_time": _json_value(seal_time),
            "member_count": len(candidates),
            "header_length": header_length,
            "size": total_size,
            "sha256": volume_hash,
            "members": [
                {
                    "station": entry.station,
                    "original_id": _json_value(entry.original_id),
                    "time": _json_value(entry.time),
                    "original_report_sha256": entry.report_sha256,
                    "original_range": entry.original_range.as_dict(),
                    "batch_range": entry.batch_range.as_dict(),
                    "stream_range": entry.stream_range.as_dict(),
                    "volume_range": byte_range.as_dict(),
                    "sha256": entry.sha256,
                }
                for entry, byte_range in zip(candidates, ranges)
            ],
        }

        try:
            os.replace(temp_path, final_path)
            _fsync_dir(self.volumes_dir)
            write_manifest(manifest_path, manifest)
        except BaseException:
            for path in (temp_path, final_path, manifest_path):
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass
            raise

        sealed_entries = tuple(
            Entry(
                station=entry.station,
                original_id=entry.original_id,
                time=entry.time,
                original_range=entry.original_range,
                batch_range=entry.batch_range,
                stream_range=entry.stream_range,
                report_sha256=entry.report_sha256,
                report_index=entry.report_index,
                item_index=entry.item_index,
                report_length=entry.report_length,
                raw_length=entry.raw_length,
                sha256=entry.sha256,
                volume_id=volume_id,
                volume_range=byte_range,
            )
            for entry, byte_range in zip(candidates, ranges)
        )

        try:
            with self.state.transaction():
                for entry in sealed_entries:
                    cursor = self.state.conn.execute(
                        "UPDATE entries SET volume_id = ?, volume_start = ?, "
                        "volume_length = ? WHERE station = ? AND id_json = ? "
                        "AND volume_id IS NULL",
                        (
                            volume_id,
                            entry.volume_range.start,
                            entry.volume_range.length,
                            entry.station,
                            encode_value(entry.original_id),
                        ),
                    )
                    if cursor.rowcount != 1:
                        raise ArchiveCorruptError("pending entry changed during seal")
                self.state.conn.execute(
                    "INSERT INTO volumes "
                    "(volume_id, seal_time, path, manifest_path, size, "
                    "header_length, member_count, sha256) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        volume_id,
                        encode_value(seal_time),
                        os.path.relpath(final_path, self.root),
                        os.path.relpath(manifest_path, self.root),
                        total_size,
                        header_length,
                        len(sealed_entries),
                        volume_hash,
                    ),
                )
                self.state.set_meta("last_sealed_time", encode_value(seal_time))
        except BaseException:
            for path in (final_path, manifest_path):
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass
            raise

        return self.volume(volume_id)

    seal = seal_until
    seal_to = seal_until
    publish = seal_until

    def _write_volume_file(self, path: str, entries: Sequence[Entry]):
        header = _array_header(len(entries))
        header_length = len(header)
        ranges: list[ByteRange] = []
        offset = header_length
        current_digest = None
        current_view = None

        try:
            with open(path, "wb") as out:
                out.write(header)
                for entry in entries:
                    if current_digest != entry.report_sha256:
                        if current_view is not None:
                            current_view.__exit__(None, None, None)
                        current_view = ReportView(
                            self.report_store.path_for(entry.report_sha256),
                            entry.report_sha256,
                        )
                        current_view.__enter__()
                        current_digest = entry.report_sha256
                    member_hash = hashlib.sha256()
                    current_view.copy_range(
                        entry.original_range.start,
                        entry.original_range.length,
                        out,
                        hasher=member_hash,
                    )
                    if member_hash.hexdigest() != entry.sha256:
                        raise ArchiveCorruptError(
                            "stored report bytes changed for "
                            f"{entry.station}/{entry.original_id!r}"
                        )
                    ranges.append(ByteRange(offset, entry.original_range.length))
                    offset += entry.original_range.length
                out.flush()
                os.fsync(out.fileno())
        finally:
            if current_view is not None:
                current_view.__exit__(None, None, None)

        volume_hash = volume_sha256(path)
        return header_length, offset, ranges, volume_hash

    # ------------------------------------------------------------------
    # queries

    def station_stream_length(self, station: str) -> int:
        self._require_station(station)
        row = self.state.conn.execute(
            "SELECT stream_length FROM stations WHERE name = ?", (station,)
        ).fetchone()
        return int(row["stream_length"])

    def confirmation(self, station: str):
        self._require_station(station)
        row = self.state.conn.execute(
            "SELECT confirm_to FROM stations WHERE name = ?", (station,)
        ).fetchone()
        return decode_value(row["confirm_to"]) if row["confirm_to"] else None

    confirm_to = confirmation

    def get(self, station: str, original_id) -> Entry | None:
        self._require_station(station)
        row = self.state.conn.execute(
            "SELECT * FROM entries WHERE station = ? AND id_json = ?",
            (station, encode_value(original_id)),
        ).fetchone()
        return self._entry_from_row(row) if row is not None else None

    item = get
    lookup = get

    def ranges(self, station: str, original_id) -> dict:
        entry = self.get(station, original_id)
        if entry is None:
            raise KeyError((station, original_id))
        return {
            "original": entry.original_range.as_dict(),
            "batch": entry.batch_range.as_dict(),
            "stream": entry.stream_range.as_dict(),
            "volume": (
                entry.volume_range.as_dict() if entry.volume_range is not None else None
            ),
            "volume_id": entry.volume_id,
        }

    def entries(
        self,
        station: str | None = None,
        *,
        sealed: bool | None = None,
        volume_id: int | None = None,
    ) -> tuple[Entry, ...]:
        clauses = []
        args: list = []
        if station is not None:
            self._require_station(station)
            clauses.append("station = ?")
            args.append(station)
        if sealed is True:
            clauses.append("volume_id IS NOT NULL")
        elif sealed is False:
            clauses.append("volume_id IS NULL")
        if volume_id is not None:
            clauses.append("volume_id = ?")
            args.append(volume_id)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.state.conn.execute(
            "SELECT * FROM entries" + where, tuple(args)
        ).fetchall()
        entries = [self._entry_from_row(row) for row in rows]
        entries.sort(key=self._entry_sort_key)
        return tuple(entries)

    def iter_entries(self, **kwargs):
        yield from self.entries(**kwargs)

    def pending_entries(self) -> list[Entry]:
        rows = self.state.conn.execute(
            "SELECT * FROM entries WHERE volume_id IS NULL"
        ).fetchall()
        return [self._entry_from_row(row) for row in rows]

    def volumes(self) -> tuple[Volume, ...]:
        rows = self.state.conn.execute(
            "SELECT * FROM volumes ORDER BY volume_id"
        ).fetchall()
        return tuple(self._volume_from_row(row) for row in rows)

    def volume(self, volume_id: int) -> Volume:
        row = self.state.conn.execute(
            "SELECT * FROM volumes WHERE volume_id = ?", (volume_id,)
        ).fetchone()
        if row is None:
            raise KeyError(volume_id)
        return self._volume_from_row(row)

    def manifest(self, volume_id: int) -> dict:
        volume = self.volume(volume_id)
        return read_manifest(volume.manifest_path)

    def read_original(self, station_or_entry, original_id=None) -> bytes:
        entry = self._coerce_entry(station_or_entry, original_id)
        with self._report_view(entry) as view:
            return view.read_range(entry.original_range.start, entry.original_range.length)

    def read_member(self, station_or_entry, original_id=None) -> bytes:
        return self.read_original(station_or_entry, original_id)

    def read_volume_member(self, station_or_entry, original_id=None) -> bytes:
        entry = self._coerce_entry(station_or_entry, original_id)
        if entry.volume_id is None or entry.volume_range is None:
            raise ArchiveCorruptError("member is not sealed")
        volume = self.volume(entry.volume_id)
        with open(volume.path, "rb") as fp:
            fp.seek(entry.volume_range.start)
            data = fp.read(entry.volume_range.length)
        if len(data) != entry.volume_range.length:
            raise ArchiveCorruptError("volume ended before member range")
        return data

    def read_report(self, report_sha256: str) -> bytes:
        with self.report_store.open(report_sha256) as fp:
            return fp.read()

    def _report_view(self, entry: Entry) -> ReportView:
        path = self.report_store.path_for(entry.report_sha256)
        if not os.path.exists(path):
            raise ArchiveCorruptError(
                f"stored report {entry.report_sha256} is missing"
            )
        return ReportView(path, entry.report_sha256)

    def _coerce_entry(self, station_or_entry, original_id) -> Entry:
        if isinstance(station_or_entry, Entry):
            return station_or_entry
        entry = self.get(station_or_entry, original_id)
        if entry is None:
            raise KeyError((station_or_entry, original_id))
        return entry

    def _entry_sort_key(self, entry: Entry):
        return (
            entry.time,
            self._ordinals[entry.station],
            id_sort_key(entry.original_id),
        )

    def verify(self, volume_id: int | None = None, *, deep: bool = True) -> bool:
        """Verify sealed volumes against the stored original report bytes."""

        volumes = (self.volume(volume_id),) if volume_id is not None else self.volumes()
        for volume in volumes:
            if not os.path.exists(volume.path):
                raise ArchiveCorruptError(f"volume {volume.volume_id} is missing")
            actual_hash = volume_sha256(volume.path)
            if actual_hash != volume.sha256:
                raise ArchiveCorruptError(f"volume {volume.volume_id} hash mismatch")
            if os.path.getsize(volume.path) != volume.size:
                raise ArchiveCorruptError(f"volume {volume.volume_id} size mismatch")
            with open(volume.path, "rb") as fp:
                header = fp.read(volume.header_length)
            if not validate_header(header, volume.member_count):
                raise ArchiveCorruptError(f"volume {volume.volume_id} header mismatch")
            entries = self.entries(volume_id=volume.volume_id)
            if len(entries) != volume.member_count:
                raise ArchiveCorruptError(
                    f"volume {volume.volume_id} member count mismatch"
                )
            expected_start = volume.header_length
            for entry in entries:
                if entry.volume_range is None or entry.volume_range.start != expected_start:
                    raise ArchiveCorruptError(
                        f"volume {volume.volume_id} member ranges are not contiguous"
                    )
                expected_start = entry.volume_range.end
            if expected_start != volume.size:
                raise ArchiveCorruptError(f"volume {volume.volume_id} trailing bytes")
            if not deep:
                continue
            with open(volume.path, "rb") as volume_fp:
                for entry in entries:
                    with self._report_view(entry) as report_view:
                        same = ranges_equal(
                            report_view._fp,
                            entry.original_range.start,
                            entry.original_range.length,
                            volume_fp,
                            entry.volume_range.start,
                            entry.volume_range.length,
                        )
                    if not same:
                        raise ArchiveCorruptError(
                            "sealed member differs from its original bytes: "
                            f"{entry.station}/{entry.original_id!r}"
                        )
        return True

    def opening(self, volume_id: int) -> dict:
        """Return a compact, JSON-friendly view of a sealed volume."""

        volume = self.volume(volume_id)
        return {
            "volume_id": volume.volume_id,
            "seal_time": _json_value(volume.seal_time),
            "path": volume.path,
            "size": volume.size,
            "header_length": volume.header_length,
            "sha256": volume.sha256,
            "members": [
                {
                    "station": entry.station,
                    "original_id": _json_value(entry.original_id),
                    "time": _json_value(entry.time),
                    "original_range": entry.original_range.as_dict(),
                    "volume_range": entry.volume_range.as_dict(),
                    "sha256": entry.sha256,
                }
                for entry in volume.entries
            ],
        }

    # ------------------------------------------------------------------
    # row helpers

    def _entry_from_row(self, row) -> Entry:
        volume_range = None
        if row["volume_id"] is not None:
            volume_range = ByteRange(row["volume_start"], row["volume_length"])
        return Entry(
            station=row["station"],
            original_id=decode_value(row["id_json"]),
            time=decode_value(row["time_json"]),
            original_range=ByteRange(row["original_start"], row["original_length"]),
            batch_range=ByteRange(row["batch_start"], row["batch_length"]),
            stream_range=ByteRange(row["stream_start"], row["stream_length"]),
            report_sha256=row["report_sha256"],
            report_index=row["report_index"],
            item_index=row["item_index"],
            report_length=row["report_length"],
            raw_length=row["raw_length"],
            sha256=row["sha256"],
            volume_id=row["volume_id"],
            volume_range=volume_range,
        )

    def _volume_from_row(self, row) -> Volume:
        volume_id = row["volume_id"]
        return Volume(
            volume_id=volume_id,
            seal_time=decode_value(row["seal_time"]),
            path=os.path.join(self.root, row["path"]),
            size=row["size"],
            header_length=row["header_length"],
            member_count=row["member_count"],
            sha256=row["sha256"],
            entries=self.entries(volume_id=volume_id),
        )

    # ------------------------------------------------------------------
    # spool metadata used to survive reopening the process

    def _active_meta_path(self) -> str:
        return os.path.join(self.spool_dir, "active.json")

    def _write_active_meta(self, writer: BatchWriter) -> None:
        meta = {
            "part": os.path.basename(writer.path),
            "station": writer.station,
            "confirm_to": (
                encode_value(writer.confirm_to)
                if writer.confirm_to is not None
                else None
            ),
        }
        temp = self._active_meta_path() + ".tmp"
        with open(temp, "w", encoding="utf-8") as fp:
            json.dump(meta, fp)
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(temp, self._active_meta_path())

    def _drop_active(self, writer: BatchWriter) -> None:
        if self._active is writer:
            self._active = None

    def _clear_active_meta(self) -> None:
        try:
            os.unlink(self._active_meta_path())
        except FileNotFoundError:
            pass

    def reset(self) -> None:
        """Remove all archive state.  Primarily useful in tests."""

        if self._active is not None:
            self._active.abort()
        self.close()
        shutil.rmtree(self.root)


# ----------------------------------------------------------------------
# helpers


def _array_header(count: int) -> bytes:
    if count <= 0x0F:
        return bytes([0x90 + count])
    if count <= 0xFFFF:
        return b"\xdc" + count.to_bytes(2, "big")
    if count <= 0xFFFFFFFF:
        return b"\xdd" + count.to_bytes(4, "big")
    raise ValueError("too many volume members")


def _validate_confirmation(value) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError("confirmation time must be an integer or float")
    time_number(value)


def _validate_member_fields(member) -> None:
    if isinstance(member.time, bool) or not isinstance(member.time, (int, float)):
        raise ReportShapeError("report item time must be numeric")
    if isinstance(member.time, float) and not math.isfinite(member.time):
        raise ReportShapeError("report item time must be finite")
    time_number(member.time)
    if isinstance(member.original_id, bool) or not isinstance(
        member.original_id, (int, str, bytes)
    ):
        raise ReportShapeError(
            "report item original id must be int, str, or bytes"
        )
    if member.length <= 0:
        raise ArchiveCorruptError("report item has an empty byte range")


def _compare_times(a, b) -> int:
    if a == b:
        return 0
    return -1 if a < b else 1


def _id_sort_text(value) -> str:
    # Human inspection only.  Ordering is done in Python so integer ids sort
    # numerically rather than lexically.
    return encode_value(value)


def _json_value(value):
    if isinstance(value, bytes):
        return {"__bytes__": value.hex()}
    return value


def _make_conflict(entry: Entry, member) -> Conflict:
    return Conflict(
        station=entry.station,
        original_id=entry.original_id,
        existing_sha256=entry.sha256,
        new_sha256=member.sha256,
        existing_length=entry.raw_length,
        new_length=member.length,
        sealed=entry.sealed,
    )


def _fsync_dir(path: str) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
