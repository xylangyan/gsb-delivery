"""Optional local query index for :mod:`pysondb.db`.

The index is an opt-in, on-disk inverted index that backs the ordinary
``getByQuery`` lookups.  It is deliberately conservative:

* The index only ever produces candidate record ids; every indexed query is
  still checked with the exact same Python predicate as the plain scan
  (``field in record and record[field] == query[field]``).
* A content signature (sha256 + size + mtime) of the database file is stored
  in the index.  Before serving a query the signature is re-checked; an index
  that did not observe a write is treated as stale and rebuilt from the real
  database before any result is returned.  A wrong-version or corrupted
  index can therefore never filter actual records.
* Persistence is atomic (temp file + ``os.replace``) and the index payload is
  checksummed, so an interrupted update leaves either the previous usable
  index or a repairable file.

Value keys reproduce Python's usual equality for JSON data: ``True``, ``1``
and ``1.0`` share a key, dictionaries are key-order independent and lists
stay order sensitive.  A missing field is tracked in a separate posting list
from an explicit JSON ``null``.
"""

from __future__ import annotations

import copy
import glob
import hashlib
import hmac
import json
import math
import os
from fractions import Fraction
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union

INDEX_FORMAT = "pysondb.query-index"
INDEX_FORMAT_VERSION = 1

TICKET_FORMAT = "pysondb.query-ticket"
TICKET_FORMAT_VERSION = 1


class QueryIndexError(Exception):
    """Base class for query index errors."""


class TicketError(QueryIndexError):
    """Raised when a result ticket is missing, malformed or tampered with."""


def default_index_path(db_filename: str) -> str:
    """Return the default index file path next to ``db_filename``."""
    return "{0}.query-index.json".format(db_filename)


# ---------------------------------------------------------------------------
# Equality-faithful canonical keys
# ---------------------------------------------------------------------------


def _number_token(value: Union[int, float, bool]) -> str:
    # Bool is a subclass of int and Python equality treats True == 1 == 1.0,
    # so every numeric value is reduced to the exact rational it denotes.
    if isinstance(value, bool):
        value = int(value)
    if isinstance(value, int):
        fraction = Fraction(value)
    else:
        if math.isnan(value):
            return "num:nan"
        if math.isinf(value):
            return "num:+inf" if value > 0 else "num:-inf"
        fraction = Fraction(value)
    return "num:{0}/{1}".format(fraction.numerator, fraction.denominator)


def canonical_struct(value: Any) -> Any:
    """Convert a JSON-compatible value into a canonical, hashable-ready form.

    The result is made only of ``None``/``bool``/``int``/``str``/``list``
    so it can be serialized with :func:`json.dumps`.  Equal Python values for
    the JSON domain always produce the same structure.
    """
    if value is None:
        return ["null"]
    if isinstance(value, bool):
        return ["num", _number_token(value)]
    if isinstance(value, int):
        return ["num", _number_token(value)]
    if isinstance(value, float):
        return ["num", _number_token(value)]
    if isinstance(value, str):
        return ["str", value]
    if isinstance(value, list):
        return ["lst", [canonical_struct(item) for item in value]]
    if isinstance(value, tuple):
        # tuple != list under Python equality, keep a distinct tag.
        return ["tpl", [canonical_struct(item) for item in value]]
    if isinstance(value, dict):
        items = [
            [json.dumps(canonical_struct(key), sort_keys=True, separators=(",", ":")),
             canonical_struct(item)]
            for key, item in value.items()
        ]
        items.sort(key=lambda pair: pair[0])
        return ["obj", items]
    raise TypeError(
        "Values of type {0!r} cannot be stored in the query index".format(
            type(value).__name__
        )
    )


def canonical_key(value: Any) -> str:
    """Return a deterministic string key with Python-equality semantics."""
    return json.dumps(
        canonical_struct(value), sort_keys=True, separators=(",", ":"),
        ensure_ascii=False,
    )


def value_is_indexable(value: Any) -> bool:
    """Return whether ``value`` belongs to the JSON value domain."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return True
    if isinstance(value, (list, tuple)):
        return all(value_is_indexable(item) for item in value)
    if isinstance(value, dict):
        return all(
            isinstance(key, str) and value_is_indexable(item)
            for key, item in value.items()
        )
    return False


def _canonical_json_bytes(payload: Dict[str, Any]) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _checksum(payload: Dict[str, Any]) -> str:
    return "sha256:" + hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()


def atomic_write_json(path: str, payload: Dict[str, Any]) -> None:
    """Write JSON atomically: temp file in the same directory then replace."""
    temporary_path = path + ".tmp"
    try:
        with open(temporary_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
        directory = os.path.dirname(os.path.abspath(path))
        try:
            directory_fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            # Directory fsync is a durability nicety; the replace is atomic.
            pass
    except BaseException:
        try:
            os.remove(temporary_path)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Result tickets
# ---------------------------------------------------------------------------


def read_ticket(ticket_path: str) -> Dict[str, Any]:
    """Load and verify a result ticket written by :meth:`QueryIndex.issue_ticket`.

    The ticket is a self-contained snapshot of one query answer together with
    the database version it was produced against.  A ticket from an older
    database version still reads as the old answer; it is never used to filter
    the current database.
    """
    try:
        with open(ticket_path, "r", encoding="utf-8") as handle:
            ticket = json.load(handle)
    except (FileNotFoundError, json.JSONDecodeError, OSError) as exc:
        raise TicketError("Cannot read ticket {0!r}: {1}".format(ticket_path, exc)) from exc

    if not isinstance(ticket, dict):
        raise TicketError("Ticket {0!r} is not a JSON object".format(ticket_path))
    if ticket.get("ticket_format") != TICKET_FORMAT:
        raise TicketError("Ticket {0!r} has an unknown format".format(ticket_path))
    if ticket.get("ticket_format_version") != TICKET_FORMAT_VERSION:
        raise TicketError(
            "Ticket {0!r} uses unsupported version {1!r}".format(
                ticket_path, ticket.get("ticket_format_version")
            )
        )

    checksum = ticket.get("checksum")
    body = {key: value for key, value in ticket.items() if key != "checksum"}
    if not isinstance(checksum, str) or not hmac.compare_digest(
        checksum, _checksum(body)
    ):
        raise TicketError("Ticket {0!r} failed its checksum verification".format(ticket_path))
    return ticket


# ---------------------------------------------------------------------------
# The index
# ---------------------------------------------------------------------------


class QueryIndex:
    """Versioned local inverted index for one PysonDB JSON database.

    Parameters
    ----------
    db:
        A :class:`pysondb.db.JsonDatabase` instance or a path to a ``.json``
        database file.
    index_path:
        Override the index file location (default: ``<db>.query-index.json``).
    fields:
        Optional allow-list of field names to index.  When omitted every
        field appearing in any record is indexed.  Queries touching a
        non-indexed field transparently fall back to the plain scan.
    """

    def __init__(
        self,
        db: Union[Any, str, os.PathLike],
        index_path: Optional[str] = None,
        fields: Optional[Sequence[str]] = None,
    ) -> None:
        if isinstance(db, (str, os.PathLike)):
            from pysondb.db import JsonDatabase

            self._db = JsonDatabase(os.fspath(db))
        else:
            self._db = db

        self.db_filename: str = self._db.filename
        self.id_fieldname: str = self._db.id_fieldname
        self.index_path: str = index_path or default_index_path(self.db_filename)
        self.fields_config: Optional[List[str]] = (
            list(fields) if fields is not None else None
        )

        self._state: Optional[Dict[str, Any]] = None
        self._index_file_sig: Optional[Tuple[int, int]] = None

        # Observability counters (handy for tests and diagnostics).
        self.rebuild_count = 0
        self.incremental_count = 0
        self.recovery_count = 0

    # ------------------------------------------------------------------
    # Database / index file primitives
    # ------------------------------------------------------------------

    def _read_records(self) -> List[Dict[str, Any]]:
        with open(self.db_filename, "r", encoding="utf-8") as handle:
            db_data = json.load(handle)
        return list(db_data.get("data", []))

    def _db_signature(self) -> Dict[str, Any]:
        stat_result = os.stat(self.db_filename)
        digest = hashlib.sha256()
        with open(self.db_filename, "rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 16), b""):
                digest.update(chunk)
        return {
            "sha256": digest.hexdigest(),
            "size": stat_result.st_size,
            "mtime_ns": stat_result.st_mtime_ns,
        }

    def _index_stat_sig(self) -> Optional[Tuple[int, int]]:
        try:
            stat_result = os.stat(self.index_path)
        except FileNotFoundError:
            return None
        return (stat_result.st_size, stat_result.st_mtime_ns)

    def _stale_temp_paths(self) -> List[str]:
        paths = [self.index_path + ".tmp"]
        directory = os.path.dirname(os.path.abspath(self.index_path))
        basename = os.path.basename(self.index_path)
        paths.extend(glob.glob(os.path.join(directory, "." + basename + ".*.tmp")))
        result = []
        for path in paths:
            if os.path.exists(path) and path not in result:
                result.append(path)
        return result

    def _load_index_from_disk(self) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        try:
            with open(self.index_path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except FileNotFoundError:
            return None, "index_missing"
        except (json.JSONDecodeError, OSError, UnicodeDecodeError):
            return None, "index_corrupt"

        if not isinstance(payload, dict) or payload.get("format") != INDEX_FORMAT:
            return None, "index_bad_format"
        if payload.get("format_version") != INDEX_FORMAT_VERSION:
            return None, "index_bad_version"

        checksum = payload.get("checksum")
        body = {key: value for key, value in payload.items() if key != "checksum"}
        if not isinstance(checksum, str) or not hmac.compare_digest(
            checksum, _checksum(body)
        ):
            return None, "index_bad_checksum"

        required_keys = ("db", "fields", "missing", "id_order", "records")
        if any(key not in body for key in required_keys):
            return None, "index_incomplete"
        return body, "ok"

    def _persist_state(self) -> None:
        assert self._state is not None
        payload = dict(self._state)
        payload["checksum"] = _checksum(self._state)
        atomic_write_json(self.index_path, payload)
        self._index_file_sig = self._index_stat_sig()

    def invalidate(self) -> None:
        """Drop the cached in-memory index; the next query rebuilds it."""
        self._state = None
        self._index_file_sig = None

    # ------------------------------------------------------------------
    # Building / freshness / recovery
    # ------------------------------------------------------------------

    def _indexed_field_names(self, records: Iterable[Dict[str, Any]]) -> List[str]:
        if self.fields_config is not None:
            return list(self.fields_config)
        names = set()
        for record in records:
            names.update(record.keys())
        return sorted(names)

    def _build_state(self, records: List[Dict[str, Any]]) -> Dict[str, Any]:
        field_names = self._indexed_field_names(records)
        fields: Dict[str, Dict[str, List[int]]] = {name: {} for name in field_names}
        missing: Dict[str, List[int]] = {name: [] for name in field_names}
        id_order: List[int] = []
        snapshots: Dict[str, Dict[str, Any]] = {}

        for record in records:
            record_id = int(record[self.id_fieldname])
            id_order.append(record_id)
            snapshots[str(record_id)] = copy.deepcopy(record)
            for field in field_names:
                if field in record:
                    key = canonical_key(record[field])
                    fields[field].setdefault(key, []).append(record_id)
                else:
                    missing[field].append(record_id)

        previous_revision = (self._state or {}).get("revision", 0)
        return {
            "format": INDEX_FORMAT,
            "format_version": INDEX_FORMAT_VERSION,
            "db_filename": self.db_filename,
            "fields_config": self.fields_config,
            "revision": int(previous_revision) + 1,
            "db": {},
            "id_order": id_order,
            "fields": fields,
            "missing": missing,
            "records": snapshots,
        }

    def rebuild(self, reason: str = "full_rebuild") -> Dict[str, Any]:
        """Full scan of the database and atomic rewrite of the index."""
        records = self._read_records()
        state = self._build_state(records)
        state["db"] = self._db_signature()
        state["last_rebuild_reason"] = reason
        self._state = state
        self._persist_state()
        self.rebuild_count += 1
        return state

    build = rebuild

    def ensure_fresh(self) -> Dict[str, Any]:
        """Return a usable index state, rebuilding if the on-disk index or
        the database version is not trustworthy."""
        index_sig = self._index_stat_sig()
        if self._state is None or index_sig != self._index_file_sig:
            state, reason = self._load_index_from_disk()
            if state is None:
                return self.rebuild(reason=reason or "index_unavailable")
            self._state = state
            self._index_file_sig = index_sig

        state = self._state
        if state.get("fields_config") != self.fields_config:
            return self.rebuild(reason="fields_config_changed")

        signature = state.get("db") or {}
        try:
            current_stat = os.stat(self.db_filename)
            fast_path = (
                signature.get("size") == current_stat.st_size
                and signature.get("mtime_ns") == current_stat.st_mtime_ns
            )
        except FileNotFoundError:
            fast_path = False

        if fast_path:
            return state

        current = self._db_signature()
        if current["sha256"] != signature.get("sha256"):
            return self.rebuild(reason="db_version_changed")
        # Content identical but metadata changed (e.g. a touch): adopt it.
        state["db"] = current
        return state

    def recover(self) -> Dict[str, Any]:
        """Clean interrupted-update leftovers and repair the index locally.

        Safe to call any time; returns a small status dictionary.  Acquires the
        database lock when the backing database exposes one.
        """
        lock = getattr(self._db, "lock", None)
        if lock is not None:
            with lock:
                return self.recover_locked()
        return self.recover_locked()

    def recover_locked(self) -> Dict[str, Any]:
        removed_temp: List[str] = []
        for stale_path in self._stale_temp_paths():
            try:
                os.remove(stale_path)
                removed_temp.append(stale_path)
            except OSError:
                pass

        state, reason = self._load_index_from_disk()
        if state is not None:
            self._state = state
            self._index_file_sig = self._index_stat_sig()
            current = self._db_signature()
            if (
                state.get("fields_config") == self.fields_config
                and state.get("db", {}).get("sha256") == current["sha256"]
            ):
                return {
                    "recovered": False,
                    "reason": "ok",
                    "removed_temp": removed_temp,
                    "records": len(state.get("id_order", [])),
                    "index_path": self.index_path,
                }
            reason = "db_version_changed"
        else:
            reason = reason or "index_unavailable"

        rebuilt = self.rebuild(reason="recovery:{0}".format(reason))
        self.recovery_count += 1
        return {
            "recovered": True,
            "reason": reason,
            "removed_temp": removed_temp,
            "records": len(rebuilt.get("id_order", [])),
            "index_path": self.index_path,
        }

    # ------------------------------------------------------------------
    # Querying
    # ------------------------------------------------------------------

    def _lookup_ids(
        self, state: Dict[str, Any], field: str, wanted: Any
    ) -> List[int]:
        field_map = state.get("fields", {}).get(field)
        if not field_map:
            return []
        if wanted is None:
            # Explicit JSON null only; records missing the field live in
            # state["missing"][field] and must never match a null query.
            return list(field_map.get(canonical_key(None), []))
        return list(field_map.get(canonical_key(wanted), []))

    def _legacy_scan(self, query: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Exact replica of ``JsonDatabase.getByQuery`` for fallback cases."""
        records = self._read_records()
        result = []
        for record in records:
            if all(field in record and record[field] == wanted
                   for field, wanted in query.items()):
                result.append(record)
        return result

    def query_locked(self, query: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Indexed query; caller must hold the database lock when one exists."""
        if not isinstance(query, dict):
            raise TypeError("query must be a dictionary of field values")

        state = self.ensure_fresh()

        if not query:
            ordered_ids = list(state.get("id_order", []))
        else:
            if self.fields_config is not None and any(
                field not in self.fields_config for field in query
            ):
                return self._legacy_scan(query)
            if not all(value_is_indexable(value) for value in query.values()):
                return self._legacy_scan(query)

            ordered_ids: Optional[List[int]] = None
            for field, wanted in query.items():
                bucket_ids = self._lookup_ids(state, field, wanted)
                if ordered_ids is None:
                    ordered_ids = bucket_ids
                else:
                    bucket_set = set(bucket_ids)
                    ordered_ids = [
                        record_id for record_id in ordered_ids
                        if record_id in bucket_set
                    ]
                if not ordered_ids:
                    return []

        results: List[Dict[str, Any]] = []
        snapshots = state.get("records", {})
        for record_id in ordered_ids:
            record = snapshots.get(str(record_id))
            if record is None:
                # Snapshot and posting list disagree; rebuild once and retry.
                state = self.rebuild(reason="snapshot_gap")
                return self.query_locked(query)
            if all(
                field in record and record[field] == wanted
                for field, wanted in query.items()
            ):
                results.append(copy.deepcopy(record))
        return results

    def query(self, query: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Run an indexed ``getByQuery`` equivalent with lock coordination."""
        lock = getattr(self._db, "lock", None)
        if lock is not None:
            with lock:
                return self.query_locked(query)
        return self.query_locked(query)

    # ------------------------------------------------------------------
    # Result tickets
    # ------------------------------------------------------------------

    def issue_ticket_locked(
        self, query: Dict[str, Any], ticket_path: Optional[str] = None
    ) -> Dict[str, Any]:
        """Produce a versioned, self-contained result ticket for ``query``."""
        records = self.query_locked(query)
        state = self.ensure_fresh()
        ticket = {
            "ticket_format": TICKET_FORMAT,
            "ticket_format_version": TICKET_FORMAT_VERSION,
            "query": copy.deepcopy(query),
            "revision": state.get("revision"),
            "db": copy.deepcopy(state.get("db", {})),
            "ids": [int(record[self.id_fieldname]) for record in records],
            "count": len(records),
            "records": records,
        }
        ticket["checksum"] = _checksum(
            {key: value for key, value in ticket.items() if key != "checksum"}
        )
        if ticket_path is not None:
            atomic_write_json(ticket_path, ticket)
        return ticket

    def issue_ticket(
        self, query: Dict[str, Any], ticket_path: Optional[str] = None
    ) -> Dict[str, Any]:
        lock = getattr(self._db, "lock", None)
        if lock is not None:
            with lock:
                return self.issue_ticket_locked(query, ticket_path)
        return self.issue_ticket_locked(query, ticket_path)

    # ------------------------------------------------------------------
    # Incremental maintenance (called by JsonDatabase write paths while the
    # database lock is held).  These update only the touched posting lists;
    # they never rescan the whole database.
    # ------------------------------------------------------------------

    def _require_state(self) -> Dict[str, Any]:
        if self._state is None:
            self.ensure_fresh()
        assert self._state is not None
        return self._state

    def _rank_map(self, state: Dict[str, Any]) -> Dict[int, int]:
        return {record_id: position for position, record_id in enumerate(state["id_order"])}

    def _ensure_field(self, state: Dict[str, Any], field: str) -> None:
        if field in state["fields"]:
            return
        state["fields"][field] = {}
        missing_list: List[int] = []
        for record_id in state["id_order"]:
            record = state["records"].get(str(record_id), {})
            if field not in record:
                missing_list.append(record_id)
        state["missing"][field] = missing_list

    def _sort_ids_by_row_order(
        self, ids: List[int], rank: Dict[int, int]
    ) -> None:
        ids.sort(key=lambda record_id: rank.get(record_id, 1 << 30))

    def _remove_record_contributions(
        self, state: Dict[str, Any], record_id: int, old_record: Dict[str, Any]
    ) -> None:
        for field in list(state.get("fields", {}).keys()):
            field_map = state["fields"][field]
            if field in old_record:
                key = canonical_key(old_record[field])
                bucket = field_map.get(key)
                if bucket is not None and record_id in bucket:
                    bucket.remove(record_id)
                    if not bucket:
                        del field_map[key]
            else:
                missing_list = state.get("missing", {}).get(field)
                if missing_list and record_id in missing_list:
                    missing_list.remove(record_id)

    def _index_record(
        self,
        state: Dict[str, Any],
        record: Dict[str, Any],
        rank: Dict[int, int],
    ) -> None:
        record_id = int(record[self.id_fieldname])
        for field, value in record.items():
            if self.fields_config is not None and field not in self.fields_config:
                continue
            self._ensure_field(state, field)
            key = canonical_key(value)
            bucket = state["fields"][field].setdefault(key, [])
            if record_id not in bucket:
                bucket.append(record_id)
                self._sort_ids_by_row_order(bucket, rank)

    def _commit_mutation(self) -> None:
        state = self._require_state()
        state["revision"] = int(state.get("revision", 0)) + 1
        state["db"] = self._db_signature()
        self._persist_state()
        self.incremental_count += 1

    def apply_records_added(self, records: List[Dict[str, Any]]) -> None:
        state = self._require_state()
        for record in records:
            record_id = int(record[self.id_fieldname])
            if record_id not in state["id_order"]:
                state["id_order"].append(record_id)
            state["records"][str(record_id)] = copy.deepcopy(record)
        rank = self._rank_map(state)
        for record in records:
            self._index_record(state, record, rank)
        self._commit_mutation()

    def apply_records_updated(
        self, pairs: List[Tuple[Any, Dict[str, Any], Dict[str, Any]]]
    ) -> None:
        """Apply confirmed small corrections: ``(pk, old_record, new_record)``."""
        state = self._require_state()
        rank = self._rank_map(state)
        for pk, old_record, new_record in pairs:
            record_id = int(pk)
            self._remove_record_contributions(state, record_id, old_record)
            state["records"][str(record_id)] = copy.deepcopy(new_record)
            rank = self._rank_map(state)
            self._index_record(state, new_record, rank)
        self._commit_mutation()

    def apply_record_deleted(
        self, pk: Any, old_record: Dict[str, Any]
    ) -> None:
        state = self._require_state()
        record_id = int(pk)
        self._remove_record_contributions(state, record_id, old_record)
        state["records"].pop(str(record_id), None)
        if record_id in state["id_order"]:
            state["id_order"].remove(record_id)
        self._commit_mutation()

    def apply_reset(self) -> None:
        """Replace the whole index after ``deleteAll``."""
        state = self._build_state([])
        state["db"] = self._db_signature()
        state["last_rebuild_reason"] = "delete_all"
        self._state = state
        self._persist_state()
        self.incremental_count += 1

    # ------------------------------------------------------------------
    # Introspection helpers
    # ------------------------------------------------------------------

    def summary(self) -> Dict[str, Any]:
        state = self.ensure_fresh()
        return {
            "index_path": self.index_path,
            "db_filename": self.db_filename,
            "revision": state.get("revision"),
            "record_count": len(state.get("id_order", [])),
            "fields": {
                field: {
                    "distinct_values": len(buckets),
                    "missing": len(state.get("missing", {}).get(field, [])),
                }
                for field, buckets in state.get("fields", {}).items()
            },
            "rebuild_count": self.rebuild_count,
            "incremental_count": self.incremental_count,
        }
