"""Resilient, resumable archiving of paginated WFS 2.0 GetFeature responses.

WFS 2.0 pages a result set with ``startindex`` + ``count``.  A production
archive of a cadastral volume has to survive the practical failure modes of
that protocol:

* a valid long GET URL is rejected with HTTP 414 (Request-URI Too Long);
* a ``200 OK`` reply is actually an OWS ``ExceptionReport``;
* a page is short at the tail, arrives out of order, or its acceptance
  confirmation is lost after the records were received;
* the same parcel outline appears under two approved directory versions;
* a page carries only a local ``xlink:href`` geometry whose target outline
  has not appeared yet.

This module keeps the requested filter, sort order and page window verbatim,
stores every accepted parcel with its full body and a single approved
version's geometry, records the exact missing index ranges, re-reads only
those ranges on resume, and refuses to seal an archive that is not complete.

State lives in ``archive-state.json`` (scope and counters) and ``archive.db``
(a durable page/gap/receipt ledger).  Raw pages are streamed to deterministic
gzip files under ``volumes/raw`` and an append-only ``receipts.jsonl`` records
each acknowledgement.  ``catalog.json`` and ``dashboard.json`` are exports.

The public API is :class:`ArchiveConfig`, :class:`FeatureArchive`,
:func:`harvest`, :func:`resume` and :func:`finalize`.
"""

import hashlib
import json
import logging
import os
import sqlite3
import tempfile
import time
import zlib
from dataclasses import asdict, dataclass, field
from io import BytesIO
from typing import List, Optional, Tuple

from owslib.etree import etree
from owslib.namespaces import Namespaces

LOGGER = logging.getLogger(__name__)

n = Namespaces()
WFS20_NAMESPACE = n.get_namespace("wfs20")
GML32_NAMESPACE = n.get_namespace("gml32")
GML_NAMESPACE = n.get_namespace("gml")
OWS110_NAMESPACE = n.get_namespace("ows110")
OGC_NAMESPACE = n.get_namespace("ogc")
FES_NAMESPACE = n.get_namespace("fes")
XLINK_NAMESPACE = n.get_namespace("xlink")

STATE_VERSION = 1
STATE_FILE = "archive-state.json"
DB_FILE = "archive.db"
RECEIPTS_FILE = "receipts.jsonl"
CATALOG_FILE = "catalog.json"
DASHBOARD_FILE = "dashboard.json"
VOLUME_DIR = os.path.join("volumes", "raw")


class ArchiveError(Exception):
    """Raised for an invalid archive request or unusable on-disk state."""


class ArchiveIncompleteError(ArchiveError):
    """Raised when sealing an archive that still has gaps or conflicts."""


@dataclass(frozen=True)
class ArchiveConfig:
    """Immutable scope of an archive attempt.

    The filter, sort order, bounding box and page size are part of the
    archive identity; changing any of them invalidates resumable state so
    two unrelated requests can never be mixed into one archive.
    """

    archive_dir: str
    typename: str
    filter: Optional[str] = None
    bbox: Optional[Tuple[float, float, float, float]] = None
    sortby: Tuple[str, ...] = ()
    page_size: int = 1000
    approved_version: str = ""
    srsname: Optional[str] = None
    output_format: Optional[str] = None
    max_attempts: int = 4
    retry_backoff: float = 0.5
    request_timeout: int = 30

    def __post_init__(self):
        if not self.typename:
            raise ArchiveError("typename is required")
        if self.page_size <= 0:
            raise ArchiveError("page_size must be positive")
        if not self.approved_version:
            raise ArchiveError("approved_version is required")

    @property
    def scope(self):
        return {
            "typename": self.typename,
            "filter": self.filter,
            "bbox": list(self.bbox) if self.bbox else None,
            "sortby": list(self.sortby),
            "approved_version": self.approved_version,
            "srsname": self.srsname,
            "output_format": self.output_format,
        }

    @property
    def scope_key(self):
        return _sha256_text(json.dumps(self.scope, sort_keys=True))

    @classmethod
    def from_state(cls, state):
        return cls(
            archive_dir=state["archive_dir"],
            typename=state["typename"],
            filter=state.get("filter"),
            bbox=tuple(state["bbox"]) if state.get("bbox") else None,
            sortby=tuple(state.get("sortby") or ()),
            page_size=state["page_size"],
            approved_version=state["approved_version"],
            srsname=state.get("srsname"),
            output_format=state.get("output_format"),
            max_attempts=state.get("max_attempts", 4),
            retry_backoff=state.get("retry_backoff", 0.5),
            request_timeout=state.get("request_timeout", 30),
        )


@dataclass
class RangeGap:
    start: int
    stop: int
    reason: str

    @property
    def count(self):
        return max(0, self.stop - self.start)

    def as_dict(self):
        return {"start": self.start, "stop": self.stop, "count": self.count,
                "reason": self.reason}


@dataclass
class PageReport:
    start: int
    requested: int
    matched: Optional[int]
    returned: int
    accepted: int
    duplicates: int
    rejected: int
    conflicts: List[str] = field(default_factory=list)
    retried: int = 0
    digest: str = ""
    stored: str = ""

    @property
    def short(self):
        return self.returned < self.requested


@dataclass
class ArchiveResult:
    archive_dir: str
    complete: bool
    total_matched: Optional[int]
    accepted: int
    rejected: int
    duplicates: int
    conflicts: int
    gaps: List[dict]
    pages: int
    requests: int
    retries: int
    resumed: bool
    elapsed: float
    catalog_path: str = ""
    notes: List[str] = field(default_factory=list)

    def as_dict(self):
        return asdict(self)


def _sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def _atomic_json(path, value):
    _atomic_bytes(path, json.dumps(value, indent=2, sort_keys=True,
                                   ensure_ascii=False).encode("utf-8"))


def _atomic_bytes(path, payload):
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory or ".", prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _load_json(path, default=None):
    try:
        with open(path, "rb") as handle:
            return json.loads(handle.read().decode("utf-8"))
    except FileNotFoundError:
        return default


# ---------------------------------------------------------------------------
# XML helpers (streaming)
# ---------------------------------------------------------------------------


def _local(tag):
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _first_text(element, name):
    for item in element.iter():
        if _local(item.tag) == name and item.text:
            return item.text.strip()
    return None


def _feature_id(feature):
    return feature.get("{%s}id" % GML32_NAMESPACE) or feature.get(
        "{%s}id" % GML_NAMESPACE)


def _feature_version(feature):
    return feature.get("version") or _first_text(feature, "version")


def _feature_geometry(feature):
    """Return an inline geometry, or the ``xlink:href`` reference placeholder.

    A property that is only a local geometry reference still has a complete
    body; what it lacks is the target outline, which is resolved from the
    same volume once that target appears.
    """
    for element in feature.iter():
        local = _local(element.tag)
        if local in ("geometry", "Shape", "MultiSurface", "Polygon", "Surface"):
            href = element.get("{%s}href" % XLINK_NAMESPACE)
            if href:
                return None
            return etree.tostring(element, encoding="utf-8", xml_declaration=False)
    return None


def _first_href(feature):
    for element in feature.iter():
        href = element.get("{%s}href" % XLINK_NAMESPACE)
        if href:
            return href
    return None


def _geometry_digest(geometry):
    if not geometry:
        return ""
    try:
        tree = etree.fromstring(geometry)
        canonical = etree.tostring(tree, method="c14n", with_comments=False)
    except Exception:
        canonical = geometry
    return _sha256_bytes(canonical)


def exception_message(payload):
    """Return the OWS/WFS exception message in ``payload``, or ``None``."""
    try:
        tree = etree.fromstring(payload)
    except Exception:
        return None
    if tree.tag == "{%s}ExceptionReport" % OWS110_NAMESPACE:
        messages = []
        for element in tree.iter():
            if _local(element.tag) == "ExceptionText":
                text = " ".join(t.strip() for t in element.itertext() if t.strip())
                if text:
                    messages.append(text)
        return "\n".join(messages) or "OWS exception report"
    if tree.tag == "{%s}ServiceExceptionReport" % OGC_NAMESPACE:
        messages = []
        for element in tree.iter():
            if _local(element.tag) == "ServiceException":
                text = " ".join(t.strip() for t in element.itertext() if t.strip())
                if text:
                    messages.append(text)
        return "\n".join(messages) or "service exception report"
    return None


def iter_feature_members(payload):
    """Yield each feature of a stored page without holding the whole page."""
    source = BytesIO(payload) if isinstance(payload, (bytes, bytearray)) else payload
    parser = etree.iterparse(source, events=("start", "end"))
    root = None
    for event, element in parser:
        local = _local(element.tag)
        if root is None and event == "start":
            root = element
            continue
        if event == "end" and local in ("member", "featureMember", "featureMembers"):
            for child in list(element):
                if _local(child.tag) != "boundedBy":
                    yield child
            if root is not None:
                element.clear()
                while element.getprevious() is not None:
                    del element.getparent()[0]


def open_gzip_stream(path):
    """Open a stored page as a streaming file object (decompressed)."""
    import gzip as _gzip
    return _gzip.open(path, "rb")


def _number(element, name):
    value = element.get(name)
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Archive
# ---------------------------------------------------------------------------


class FeatureArchive:
    """Durable archive of accepted parcels plus an exact gap ledger."""

    def __init__(self, config, reopen=True):
        self.config = config
        self.directory = os.path.abspath(config.archive_dir)
        os.makedirs(self.directory, exist_ok=True)
        os.makedirs(os.path.join(self.directory, VOLUME_DIR), exist_ok=True)
        self.state_path = os.path.join(self.directory, STATE_FILE)
        self.db_path = os.path.join(self.directory, DB_FILE)
        self.receipts_path = os.path.join(self.directory, RECEIPTS_FILE)
        self.catalog_path = os.path.join(self.directory, CATALOG_FILE)
        self.state = _load_json(self.state_path)
        self.resumed = self.state is not None
        if self.state is not None:
            if self.state.get("scope_key") != config.scope_key:
                raise ArchiveError(
                    "archive already holds a different request scope; refusing to mix"
                )
            if not reopen:
                raise ArchiveError("archive %s is already initialised" % self.directory)
        else:
            self.state = {
                "state_version": STATE_VERSION,
                "archive_dir": self.directory,
                "scope_key": config.scope_key,
                "typename": config.typename,
                "filter": config.filter,
                "bbox": list(config.bbox) if config.bbox else None,
                "sortby": list(config.sortby),
                "page_size": config.page_size,
                "approved_version": config.approved_version,
                "srsname": config.srsname,
                "output_format": config.output_format,
                "max_attempts": config.max_attempts,
                "retry_backoff": config.retry_backoff,
                "request_timeout": config.request_timeout,
                "status": "running",
                "total_matched": None,
                "accepted": 0,
                "rejected": 0,
                "duplicates": 0,
                "conflicts": 0,
                "created_at": time.time(),
            }
            self._atomic_state()
        self._db = sqlite3.connect(self.db_path, timeout=30)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._create_schema()
        self._reconcile_confirmation()
        # A sealed archive can be reopened for reading without pretending a
        # new run has started; harvest() flips it back to "running" itself.
        if self.state.get("status") != "complete":
            self.state["status"] = "running"
        self._atomic_state()

    # -- schema ---------------------------------------------------------

    def _create_schema(self):
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS pages (
                page_key TEXT PRIMARY KEY,
                start INTEGER NOT NULL,
                requested INTEGER NOT NULL,
                matched INTEGER,
                returned INTEGER,
                accepted INTEGER DEFAULT 0,
                duplicates INTEGER DEFAULT 0,
                rejected INTEGER DEFAULT 0,
                wrong_version INTEGER DEFAULT 0,
                status TEXT,
                digest TEXT,
                stored TEXT
            );
            CREATE TABLE IF NOT EXISTS records (
                feature_id TEXT PRIMARY KEY,
                version TEXT NOT NULL,
                page_key TEXT NOT NULL,
                ordinal INTEGER NOT NULL,
                payload_digest TEXT NOT NULL,
                geometry_digest TEXT NOT NULL,
                geometry TEXT,
                resolved_from TEXT,
                geometry_reference TEXT,
                active INTEGER DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS receipts (
                receipt_id TEXT PRIMARY KEY,
                feature_id TEXT NOT NULL,
                version TEXT NOT NULL,
                page_key TEXT NOT NULL,
                recorded_at REAL NOT NULL,
                payload_digest TEXT NOT NULL,
                geometry_digest TEXT NOT NULL,
                status TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS gaps (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                start INTEGER NOT NULL,
                stop INTEGER NOT NULL,
                reason TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS gap_reasons (
                start INTEGER NOT NULL,
                stop INTEGER NOT NULL,
                reason TEXT NOT NULL,
                PRIMARY KEY (start, stop)
            );
            CREATE TABLE IF NOT EXISTS covered (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                start INTEGER NOT NULL,
                stop INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS pending_refs (
                ref TEXT NOT NULL,
                feature_id TEXT NOT NULL,
                page_key TEXT NOT NULL,
                ordinal INTEGER NOT NULL,
                PRIMARY KEY (ref, feature_id)
            );
            CREATE TABLE IF NOT EXISTS conflicts (
                feature_id TEXT NOT NULL,
                version TEXT NOT NULL,
                page_key TEXT NOT NULL,
                seen_digest TEXT NOT NULL,
                kept_digest TEXT NOT NULL
            );
            """
        )
        self._db.commit()

    def _atomic_state(self):
        self.state["updated_at"] = time.time()
        _atomic_json(self.state_path, self.state)

    # -- count helpers --------------------------------------------------

    def _scalar(self, sql, default=0):
        row = self._db.execute(sql).fetchone()
        if row is None:
            return default
        return row[0] if row[0] is not None else default

    @property
    def total_matched(self):
        return self.state.get("total_matched")

    def record_total(self, matched):
        if matched is None:
            return
        matched = int(matched)
        previous = self.state.get("total_matched")
        if previous not in (None, matched):
            self.state.setdefault("notes", []).append(
                "numberMatched changed: %s -> %s" % (previous, matched)
            )
        self.state["total_matched"] = matched
        self._atomic_state()

    def mark_covered(self, start, stop):
        """Record that ``[start,stop)`` was read and accepted."""
        start, stop = int(start), int(stop)
        if stop <= start:
            return
        self._db.execute(
            "INSERT INTO covered(start, stop) VALUES (?,?)", (start, stop)
        )
        rows = self._db.execute(
            "SELECT id,start,stop FROM covered ORDER BY start"
        ).fetchall()
        merged = []
        for row in rows:
            if merged and row["start"] <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], row["stop"])
            else:
                merged.append([row["start"], row["stop"]])
        self._db.execute("DELETE FROM covered")
        for a, b in merged:
            self._db.execute(
                "INSERT INTO covered(start, stop) VALUES (?,?)", (a, b)
            )
        self._db.commit()
        self._refresh_gaps()

    def _covered_intervals(self):
        return [
            (row["start"], row["stop"])
            for row in self._db.execute(
                "SELECT start,stop FROM covered ORDER BY start"
            )
        ]

    def _refresh_gaps(self):
        """Recompute the exact unread ranges from durable coverage only.

        Coverage is the single source of truth.  A gap exists exactly where
        an index in ``[0, total_matched)`` has not been covered, so duplicate
        or contradictory gap rows cannot accumulate.
        """
        total = self.state.get("total_matched")
        if total is None:
            return
        intervals = self._covered_intervals()
        holes = []
        cursor = 0
        for a, b in intervals:
            if a > cursor:
                holes.append((cursor, min(a, total)))
            cursor = max(cursor, b)
            if cursor >= total:
                break
        if cursor < total:
            holes.append((cursor, total))
        reasons = dict(
            ((row["start"], row["stop"]), row["reason"])
            for row in self._db.execute("SELECT start,stop,reason FROM gap_reasons")
        )
        self._db.execute("DELETE FROM gaps")
        for a, b in holes:
            reason = reasons.get((a, b), "unread")
            self._db.execute(
                "INSERT INTO gaps(start, stop, reason) VALUES (?,?,?)",
                (a, b, reason),
            )
        self._db.commit()

    # -- gap ledger (exact index ranges) --------------------------------

    def add_gap(self, start, stop, reason):
        """Record a reason for an unread range; coverage defines the range."""
        start, stop = int(start), int(stop)
        if stop <= start:
            return
        self._db.execute(
            "INSERT OR REPLACE INTO gap_reasons(start, stop, reason) VALUES (?,?,?)",
            (start, stop, reason),
        )
        self._db.commit()
        self._refresh_gaps()

    def mark_unread(self, start, stop, reason):
        self.add_gap(start, stop, reason)

    def cover(self, start, stop):
        self.mark_covered(start, stop)

    def pending_gaps(self):
        rows = self._db.execute(
            "SELECT start,stop,reason FROM gaps ORDER BY start"
        ).fetchall()
        return [RangeGap(row["start"], row["stop"], row["reason"]) for row in rows]

    # -- page storage ---------------------------------------------------

    def _page_relpath(self, start):
        return os.path.join(VOLUME_DIR, "page-%08d.xml.gz" % int(start))

    def store_chunk_stream(self, start, chunks):
        """Stream response bytes into a deterministic gzip page file.

        Returns ``(digest, stored_relpath, raw_size, stored_size, prefix)``.
        The prefix is enough to classify an exception report without keeping
        the whole body in memory.
        """
        relpath = self._page_relpath(start)
        absolute = os.path.join(self.directory, relpath)
        os.makedirs(os.path.dirname(absolute), exist_ok=True)
        digest = hashlib.sha256()
        raw_size = 0
        prefix = b""
        raw_temp = absolute + ".raw.part"
        gz_temp = absolute + ".gz.part"
        try:
            with open(raw_temp, "wb") as raw_handle:
                for chunk in chunks:
                    if not chunk:
                        continue
                    if len(prefix) < 8192:
                        prefix += chunk[:8192 - len(prefix)]
                    digest.update(chunk)
                    raw_size += len(chunk)
                    raw_handle.write(chunk)
                raw_handle.flush()
                os.fsync(raw_handle.fileno())
            with open(raw_temp, "rb") as source:
                checksum = 0
                with open(gz_temp, "wb") as target:
                    compressor = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS)
                    target.write(b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x02\xff")
                    while True:
                        block = source.read(65536)
                        if not block:
                            break
                        checksum = zlib.crc32(block, checksum)
                        target.write(compressor.compress(block))
                    target.write(compressor.flush())
                    import struct
                    target.write(struct.pack("<II", checksum & 0xFFFFFFFF,
                                             raw_size & 0xFFFFFFFF))
            os.replace(gz_temp, absolute)
        finally:
            if os.path.exists(raw_temp):
                os.unlink(raw_temp)
            if os.path.exists(gz_temp):
                os.unlink(gz_temp)
        return digest.hexdigest(), relpath, raw_size, os.path.getsize(absolute), prefix

    def store_bytes(self, start, payload):
        return self.store_chunk_stream(start, [payload])

    def read_page(self, relpath):
        import gzip as _gzip
        with open(os.path.join(self.directory, relpath), "rb") as handle:
            with _gzip.GzipFile(fileobj=handle) as gz:
                return gz.read()

    # -- acceptance -----------------------------------------------------

    def accept_page(self, start, requested, digest, relpath, payload=None):
        """Verify and accept one page; returns a :class:`PageReport`.

        The stored gzip page is streamed: only one feature member is held
        in memory at a time, so a large page (big geometries, many parts)
        does not need its full decompressed size resident.
        """
        report = PageReport(start=start, requested=requested, matched=None,
                            returned=0, accepted=0, duplicates=0, rejected=0,
                            digest=digest, stored=relpath)
        path = os.path.join(self.directory, relpath)
        if payload is not None:
            source = BytesIO(payload)
        else:
            source = open_gzip_stream(path)
        try:
            parser = etree.iterparse(source, events=("start", "end"))
            root = None
            ordinal = 0
            deferred = []
            wrong_version = 0
            for event, element in parser:
                local = _local(element.tag)
                if root is None and event == "start":
                    root = element
                    if local in ("ExceptionReport", "ServiceExceptionReport"):
                        raise ArchiveError(
                            "page start=%d stored an exception report, not features"
                            % start
                        )
                    if local != "FeatureCollection":
                        raise ArchiveError(
                            "page start=%d is not a FeatureCollection (got %s)"
                            % (start, local)
                        )
                    report.matched = _number(root, "numberMatched")
                    report.returned = _number(root, "numberReturned")
                    continue
                if event == "end" and local in ("member", "featureMember", "featureMembers"):
                    for feature in list(element):
                        if _local(feature.tag) == "boundedBy":
                            continue
                        feature_id = _feature_id(feature)
                        if feature_id is None:
                            report.rejected += 1
                            wrong_version += 1
                            ordinal += 1
                            continue
                        outcome = self._accept_feature(feature_id, feature, start, ordinal)
                        if outcome == "accepted":
                            report.accepted += 1
                        elif outcome == "duplicate":
                            report.duplicates += 1
                        elif outcome == "conflict":
                            report.conflicts.append(feature_id)
                            report.rejected += 1
                        elif outcome == "pending-reference":
                            deferred.append(feature_id)
                        else:
                            report.rejected += 1
                            wrong_version += 1
                        ordinal += 1
                    if root is not None:
                        element.clear()
                        while element.getprevious() is not None:
                            del element.getparent()[0]
        finally:
            if payload is None:
                source.close()
        if report.returned is None:
            report.returned = ordinal
        if report.matched is None:
            report.matched = report.returned
        self._resolve_pending()
        # A deferred reference is only rejected if, after resolution, it still
        # has no record; otherwise it was accepted from a later page.
        still_pending = 0
        for feature_id in deferred:
            row = self._db.execute(
                "SELECT 1 FROM records WHERE feature_id=?", (feature_id,)
            ).fetchone()
            if row is None:
                still_pending += 1
            else:
                report.accepted += 1
        report.rejected += still_pending
        self._db.execute(
            "INSERT OR REPLACE INTO pages(page_key,start,requested,matched,returned,"
            "accepted,duplicates,rejected,wrong_version,status,digest,stored) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (str(start), start, requested, report.matched, report.returned,
             report.accepted, report.duplicates, report.rejected, wrong_version,
             "conflict" if report.conflicts else "complete", digest, relpath),
        )
        self._db.commit()
        self.state["accepted"] = self._scalar("SELECT COUNT(*) FROM records")
        self.state["rejected"] = self.state.get("rejected", 0) + report.rejected
        self.state["duplicates"] = self.state.get("duplicates", 0) + report.duplicates
        self.state["conflicts"] = self.state.get("conflicts", 0) + len(report.conflicts)
        self._atomic_state()
        return report

    def _accept_feature(self, feature_id, feature, start, ordinal):
        version = _feature_version(feature)
        if version != self.config.approved_version:
            return "wrong-version"
        payload = etree.tostring(feature, encoding="utf-8", xml_declaration=False)
        payload_digest = _sha256_bytes(payload)
        geometry = _feature_geometry(feature)
        reference = _first_href(feature)
        existing = self._db.execute(
            "SELECT payload_digest FROM records WHERE feature_id=?",
            (feature_id,),
        ).fetchone()
        if existing is not None:
            if existing["payload_digest"] == payload_digest:
                return "duplicate"
            self._db.execute(
                "INSERT INTO conflicts(feature_id, version, page_key, seen_digest, kept_digest) "
                "VALUES (?,?,?,?,?)",
                (feature_id, version, str(start), payload_digest, existing["payload_digest"]),
            )
            self._db.commit()
            return "conflict"
        if geometry is None:
            if reference:
                target = self._db.execute(
                    "SELECT geometry, geometry_digest FROM records WHERE feature_id=?",
                    (reference.lstrip("#"),),
                ).fetchone()
                if target is not None:
                    self._write_acceptance(
                        feature_id, version, str(start), ordinal, payload,
                        payload_digest, target["geometry"].encode("utf-8"),
                        reference.lstrip("#"), reference,
                    )
                    return "accepted"
                self._db.execute(
                    "INSERT OR REPLACE INTO pending_refs(ref, feature_id, page_key, ordinal) "
                    "VALUES (?,?,?,?)",
                    (reference.lstrip("#"), feature_id, str(start), ordinal),
                )
                self._db.commit()
                return "pending-reference"
            return "missing-geometry"
        self._write_acceptance(feature_id, version, str(start), ordinal, payload,
                               payload_digest, geometry, None, reference)
        return "accepted"

    def _write_acceptance(self, feature_id, version, page_key, ordinal, payload,
                          payload_digest, geometry, resolved_from, reference):
        geometry_digest = _geometry_digest(geometry)
        self._db.execute(
            "INSERT OR REPLACE INTO records(feature_id, version, page_key, ordinal, "
            "payload_digest, geometry_digest, geometry, resolved_from, geometry_reference, active) "
            "VALUES (?,?,?,?,?,?,?,?,?,1)",
            (feature_id, version, page_key, ordinal, payload_digest, geometry_digest,
             geometry.decode("utf-8") if isinstance(geometry, bytes) else geometry,
             resolved_from, reference),
        )
        receipt_id = "%s-%s" % (version, feature_id)
        self._db.execute(
            "INSERT OR REPLACE INTO receipts(receipt_id, feature_id, version, page_key, "
            "recorded_at, payload_digest, geometry_digest, status) "
            "VALUES (?,?,?,?,?,?,?, 'acknowledged')",
            (receipt_id, feature_id, version, page_key, time.time(),
             payload_digest, geometry_digest),
        )
        self._db.commit()
        self._append_receipt(receipt_id, feature_id, version, page_key, payload_digest,
                             geometry_digest)

    def _append_receipt(self, receipt_id, feature_id, version, page_key,
                        payload_digest, geometry_digest):
        line = json.dumps({
            "receipt_id": receipt_id,
            "feature_id": feature_id,
            "version": version,
            "page_key": page_key,
            "recorded_at": time.time(),
            "payload_digest": payload_digest,
            "geometry_digest": geometry_digest,
            "status": "acknowledged",
        }, sort_keys=True, ensure_ascii=False).encode("utf-8") + b"\n"
        with open(self.receipts_path, "ab") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())

    def _resolve_pending(self):
        pending = self._db.execute(
            "SELECT ref, feature_id, page_key, ordinal FROM pending_refs"
        ).fetchall()
        for row in pending:
            target = self._db.execute(
                "SELECT geometry, geometry_digest FROM records WHERE feature_id=?",
                (row["ref"],),
            ).fetchone()
            if target is None:
                continue
            accepted = self._accept_referrer_from_page(row, target)
            if accepted:
                self._db.execute(
                    "DELETE FROM pending_refs WHERE ref=? AND feature_id=?",
                    (row["ref"], row["feature_id"]),
                )
                self._db.commit()

    def _accept_referrer_from_page(self, row, target):
        page = self._db.execute(
            "SELECT stored FROM pages WHERE page_key=?", (row["page_key"],)
        ).fetchone()
        if page is None or not page["stored"]:
            return False
        payload = self.read_page(page["stored"])
        for feature in iter_feature_members(payload):
            if _feature_id(feature) != row["feature_id"]:
                continue
            if _feature_version(feature) != self.config.approved_version:
                return False
            body = etree.tostring(feature, encoding="utf-8", xml_declaration=False)
            self._write_acceptance(
                row["feature_id"], self.config.approved_version, row["page_key"],
                row["ordinal"], body, _sha256_bytes(body),
                target["geometry"].encode("utf-8"), row["ref"],
                _first_href(feature),
            )
            return True
        return False

    def resolve_references(self):
        """Accept parcels whose awaited target outline is now present."""
        self._resolve_pending()

    # -- confirmation recovery -----------------------------------------

    def _reconcile_confirmation(self):
        """Rebuild missing receipts so the ledger agrees with the catalog.

        A crash between a record write and its receipt must not leave an
        accepted parcel unacknowledged, nor silently trust a receipt whose
        record write failed.
        """
        missing = self._db.execute(
            "SELECT r.feature_id, r.version, r.page_key, r.payload_digest, r.geometry_digest "
            "FROM records r LEFT JOIN receipts s ON s.receipt_id = r.version || '-' || r.feature_id "
            "WHERE s.receipt_id IS NULL"
        ).fetchall()
        for row in missing:
            self._write_receipt_only(row)
        orphan = self._db.execute(
            "SELECT s.receipt_id FROM receipts s LEFT JOIN records r "
            "ON r.feature_id = s.feature_id WHERE r.feature_id IS NULL"
        ).fetchall()
        for row in orphan:
            self._db.execute(
                "UPDATE receipts SET status='unverified' WHERE receipt_id=?",
                (row["receipt_id"],),
            )
        self._db.commit()

    def _write_receipt_only(self, row):
        receipt_id = "%s-%s" % (row["version"], row["feature_id"])
        self._db.execute(
            "INSERT OR IGNORE INTO receipts(receipt_id, feature_id, version, page_key, "
            "recorded_at, payload_digest, geometry_digest, status) "
            "VALUES (?,?,?,?,?,?,?, 'recovered')",
            (receipt_id, row["feature_id"], row["version"], row["page_key"],
             time.time(), row["payload_digest"], row["geometry_digest"]),
        )

    # -- verification and sealing ---------------------------------------

    def verify(self):
        """Return a list of consistency problems in accepted records.

        Only the digest columns are selected so a large geometry is never
        loaded just to verify its presence.
        """
        problems = []
        for row in self._db.execute(
            "SELECT feature_id, version, payload_digest, geometry_digest FROM records"
        ):
            if not row["payload_digest"]:
                problems.append({"feature_id": row["feature_id"], "problem": "empty body"})
            if not row["geometry_digest"]:
                problems.append({"feature_id": row["feature_id"], "problem": "missing geometry"})
            if row["version"] != self.config.approved_version:
                problems.append({"feature_id": row["feature_id"], "problem": "wrong version"})
            receipt = self._db.execute(
                "SELECT status FROM receipts WHERE receipt_id=?",
                (row["version"] + "-" + row["feature_id"],),
            ).fetchone()
            if receipt is None:
                problems.append({"feature_id": row["feature_id"], "problem": "missing receipt"})
            elif receipt["status"] == "unverified":
                problems.append({"feature_id": row["feature_id"], "problem": "unverified receipt"})
        for row in self._db.execute("SELECT * FROM conflicts"):
            problems.append({"feature_id": row["feature_id"], "problem": "body conflict"})
        wrong = self._scalar(
            "SELECT COALESCE(SUM(wrong_version),0) FROM pages"
        )
        if wrong:
            problems.append({
                "problem": "features rejected outside the approved version",
                "count": int(wrong),
            })
        return problems

    def get(self, feature_id):
        """Return the stored full body and geometry for an accepted parcel."""
        row = self._db.execute(
            "SELECT * FROM records WHERE feature_id=?", (feature_id,)
        ).fetchone()
        if row is None:
            return None
        page = self._db.execute(
            "SELECT stored FROM pages WHERE page_key=?", (row["page_key"],)
        ).fetchone()
        body = None
        if page is not None and page["stored"]:
            for feature in iter_feature_members(self.read_page(page["stored"])):
                if _feature_id(feature) == feature_id:
                    body = etree.tostring(feature, encoding="utf-8",
                                          xml_declaration=False).decode("utf-8")
                    break
        return {
            "feature_id": feature_id,
            "version": row["version"],
            "body": body,
            "geometry": row["geometry"],
            "geometry_digest": row["geometry_digest"],
            "resolved_from": row["resolved_from"],
        }

    def export_catalog(self):
        """Write the catalog incrementally so it never holds every record.

        Returns the number of exported records; the file is valid JSON that
        maps each feature id to its version, page and digests.
        """
        rows = self._db.execute(
            "SELECT feature_id, version, page_key, ordinal, payload_digest, "
            "geometry_digest, geometry_reference, resolved_from FROM records "
            "ORDER BY feature_id"
        )
        directory = os.path.dirname(self.catalog_path)
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory or ".", prefix=".catalog-")
        count = 0
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write("{")
                first = True
                for row in rows:
                    if not first:
                        handle.write(",")
                    first = False
                    entry = {
                        "version": row["version"],
                        "page": row["page_key"],
                        "ordinal": row["ordinal"],
                        "payload_digest": row["payload_digest"],
                        "geometry_digest": row["geometry_digest"],
                        "geometry_reference": row["geometry_reference"],
                        "resolved_from": row["resolved_from"],
                    }
                    handle.write("\n")
                    handle.write(json.dumps(str(row["feature_id"]),
                                            ensure_ascii=False))
                    handle.write(": ")
                    handle.write(json.dumps(entry, sort_keys=True, ensure_ascii=False))
                    count += 1
                handle.write("\n}\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.catalog_path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return count

    def finalize(self):
        """Seal the archive, refusing to do so while gaps or conflicts remain."""
        gaps = self.pending_gaps()
        problems = self.verify()
        self.export_catalog()
        if problems:
            self._dashboard(gaps, complete=False, problems=problems)
            raise ArchiveIncompleteError(
                "accepted records are not consistent: %s" % problems[:5]
            )
        if gaps:
            self._dashboard(gaps, complete=False, problems=[])
            raise ArchiveIncompleteError(
                "archive still has %d unread range(s): %s"
                % (len(gaps), [gap.as_dict() for gap in gaps[:5]])
            )
        unresolved = self._scalar("SELECT COUNT(*) FROM pending_refs")
        if unresolved:
            self._dashboard(gaps, complete=False, problems=[])
            raise ArchiveIncompleteError(
                "archive still has %d unresolved geometry reference(s)" % unresolved
            )
        self.state["status"] = "complete"
        self._atomic_state()
        self._dashboard([], complete=True, problems=[])
        return True

    def _dashboard(self, gaps, complete, problems):
        _atomic_json(os.path.join(self.directory, DASHBOARD_FILE), {
            "complete": complete,
            "accepted": self._scalar("SELECT COUNT(*) FROM records"),
            "total_matched": self.state.get("total_matched"),
            "gaps": [gap.as_dict() for gap in gaps],
            "problems": problems,
        })

    def close(self):
        self._db.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


class _Requester:
    def __init__(self, wfs, config):
        self.wfs = wfs
        self.config = config
        self.requests = 0
        self.retries = 0

    def fetch(self, start, count):
        attempt = 0
        delay = self.config.retry_backoff
        while True:
            attempt += 1
            self.requests += 1
            try:
                stream = self._fetch_stream(start, count)
                return self._checked_stream(stream, start), attempt
            except Exception as exc:
                if attempt >= self.config.max_attempts:
                    raise ArchiveError(
                        "page start=%d count=%d failed after %d attempts: %s"
                        % (start, count, attempt, exc)
                    ) from exc
                self.retries += 1
                time.sleep(delay)
                delay = min(delay * 2, 30.0)

    @staticmethod
    def _checked_stream(stream, start):
        """Read the first chunk now so a 200-status exception can be retried.

        The leading bytes are classified before the response is persisted; a
        later chunk cannot turn an already stored page into an error.
        """
        iterator = iter(stream)
        first = b""
        for chunk in iterator:
            if chunk:
                first = chunk
                break
        message = exception_message(first) if _looks_like_xml(first[:8192]) else None
        if message is not None:
            raise ArchiveError(
                "page start=%d returned an exception report: %s" % (start, message)
            )
        return _chain(first, iterator)

    def _fetch_stream(self, start, count):
        kwargs = dict(
            typename=self.config.typename,
            filter=self.config.filter,
            bbox=self.config.bbox,
            maxfeatures=count,
            startindex=start,
            sortby=list(self.config.sortby) or None,
            srsname=self.config.srsname,
            outputFormat=self.config.output_format,
        )
        iterator = getattr(self.wfs, "getfeature_iter", None)
        if iterator is not None:
            return iterator(**kwargs)
        response = self.wfs.getfeature(**kwargs)
        return [response.read()]


def _looks_like_xml(data):
    return data.lstrip().startswith(b"<")


def _chain(first, iterator):
    if first:
        yield first
    for chunk in iterator:
        yield chunk


def harvest(wfs, config, archive=None):
    """Archive a paginated WFS 2.0 query, resuming any recorded gaps.

    Only the recorded missing index ranges are re-read.  The filter, sort,
    page size and approved directory version are always preserved.
    """
    started = time.time()
    archive = archive or FeatureArchive(config)
    if archive.state.get("status") == "complete":
        raise ArchiveError("archive is already sealed; reopen with a new run to extend")
    archive.state["status"] = "running"
    archive._atomic_state()
    requester = _Requester(wfs, config)
    pages = 0
    notes = []

    def read(start, count, reason="unread"):
        nonlocal pages, notes
        pages += 1
        last_error = None
        for attempt in range(1, config.max_attempts + 1):
            stream, attempts = requester.fetch(start, count)
            digest, relpath, raw_size, stored_size, prefix = archive.store_chunk_stream(
                start, stream
            )
            try:
                report = archive.accept_page(start, count, digest, relpath)
            except ArchiveError as exc:
                # A body that is not a FeatureCollection (for example a very
                # large exception report) is discarded and retried.
                last_error = exc
                pages += 0
                if os.path.exists(os.path.join(archive.directory, relpath)):
                    os.unlink(os.path.join(archive.directory, relpath))
                if attempt >= config.max_attempts:
                    raise
                time.sleep(min(config.retry_backoff * attempt, 30.0))
                continue
            if report.matched is not None:
                archive.record_total(report.matched)
            # Coverage is the number of records actually received; a short
            # page leaves its remainder in the ledger instead of pretending
            # it is read.
            archive.mark_covered(start, start + min(report.returned, count))
            if report.conflicts:
                notes.append("conflicting bodies on page start=%d: %s"
                             % (start, report.conflicts[:3]))
            return report
        raise last_error

    total = archive.total_matched
    fresh = not archive.resumed
    if fresh and total is None:
        report = read(0, config.page_size)
        total = report.matched if report.matched is not None else report.returned
        archive.record_total(total)
        archive._refresh_gaps()
        cursor = report.returned
    else:
        cursor = 0

    if fresh:
        # Walk the volume one page at a time, persisting coverage after each.
        # A crash therefore leaves only the truly unread tail in the ledger.
        while cursor < total:
            count = min(config.page_size, total - cursor)
            report = read(cursor, count)
            if report.returned == 0:
                # A zero-record window is a definite empty answer only when
                # the server also reports nothing left there.  Treat it as an
                # unread window so a retry can still recover records.
                archive.mark_unread(cursor, cursor + count, "empty-page")
                cursor += count
                archive.state["cursor"] = cursor
                archive._atomic_state()
                continue
            cursor += report.returned
            archive.state["cursor"] = cursor
            archive._atomic_state()

    stagnant = 0
    last_gaps = None
    while archive.pending_gaps():
        gaps = list(archive.pending_gaps())
        key = tuple((gap.start, gap.stop, gap.reason) for gap in gaps)
        if key == last_gaps:
            stagnant += 1
            if stagnant >= config.max_attempts:
                break
        else:
            stagnant = 0
            last_gaps = key
        for gap in gaps:
            if gap.reason == "conflict":
                continue
            cursor = gap.start
            while cursor < gap.stop:
                count = min(config.page_size, gap.stop - cursor)
                report = read(cursor, count, reason=gap.reason)
                if report.returned == 0:
                    # Probe the next window instead of re-requesting the
                    # same empty start.  The window is not marked read: a
                    # server that owes records but returns none has left a
                    # real gap that only a later run may be able to fill.
                    cursor += count
                    continue
                cursor += report.returned
                if report.returned < count:
                    # A short refill leaves the remainder as an exact gap.
                    break


    archive.resolve_references()
    gaps = archive.pending_gaps()
    wrong_version = archive._scalar(
        "SELECT COALESCE(SUM(wrong_version),0) FROM pages"
    )
    accepted_total = archive._scalar("SELECT COUNT(*) FROM records")
    returned_total = archive._scalar("SELECT COALESCE(SUM(returned),0) FROM pages")
    # Derive the residual rejections from durable page data so a deferred
    # reference that was accepted later is not double counted.  Rejections
    # cover wrong-version bodies as well as any otherwise unusable record.
    rejected_total = max(
        0,
        returned_total - accepted_total
        - archive._scalar("SELECT COUNT(*) FROM conflicts"),
    )
    complete = (
        not gaps
        and not archive._scalar("SELECT COUNT(*) FROM conflicts")
        and not archive._scalar("SELECT COUNT(*) FROM pending_refs")
        and wrong_version == 0
        and (total is None or accepted_total == total)
    )
    if total == 0:
        complete = True

    archive.export_catalog()
    result = ArchiveResult(
        archive_dir=archive.directory,
        complete=complete,
        total_matched=total,
        accepted=accepted_total,
        rejected=rejected_total,
        duplicates=archive.state.get("duplicates", 0),
        conflicts=archive._scalar("SELECT COUNT(*) FROM conflicts"),
        gaps=[gap.as_dict() for gap in gaps],
        pages=pages,
        requests=requester.requests,
        retries=requester.retries,
        resumed=archive.resumed,
        elapsed=time.time() - started,
        catalog_path=archive.catalog_path,
        notes=notes,
    )
    archive.state["status"] = "complete" if complete else "incomplete"
    archive.state["notes"] = notes
    archive._atomic_state()
    return result


def resume(wfs, archive_dir):
    """Reopen an interrupted archive and read only its recorded gaps."""
    state = _load_json(os.path.join(archive_dir, STATE_FILE))
    if state is None:
        raise ArchiveError("no archive state at %s" % archive_dir)
    config = ArchiveConfig.from_state(state)
    archive = FeatureArchive(config, reopen=True)
    try:
        return harvest(wfs, config, archive=archive)
    finally:
        archive.close()


def finalize(archive_dir):
    """Verify and seal an archive; raises when anything is still missing."""
    state = _load_json(os.path.join(archive_dir, STATE_FILE))
    if state is None:
        raise ArchiveError("no archive state at %s" % archive_dir)
    config = ArchiveConfig.from_state(state)
    archive = FeatureArchive(config, reopen=True)
    try:
        return archive.finalize()
    finally:
        archive.close()
