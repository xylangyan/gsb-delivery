"""Ingestion semantics for correction (upsert) streams.

Producers send two shapes of correction for the same key:

* ``FULL_RECORD``: the message carries the complete post-correction row;
  every live column is present, including explicit nulls.
* ``PARTIAL``: the message carries only the columns corrected in this
  batch; absent columns keep their previously stored value and must never
  be blanked out just because they are missing from the message.

A column may also be retired by the producer's field table. A retired
column no longer appears in the current warehouse column set, but the raw
historical messages and any explicit-null clearing event remain queryable
in the archive.

When the record-level scope declaration contradicts the field table, the
single offending record is quarantined for verification. Other records in
the same batch are still produced normally.

This module does not change how ordinary Singer messages are read.
Consumers that only use ``RecordMessage``/``parse_message`` keep working
exactly as before; these helpers sit beside them on the ingestion side.
"""

import copy

PARTIAL = "PARTIAL"
FULL_RECORD = "FULL_RECORD"
_SCOPES = (PARTIAL, FULL_RECORD)


class CorrectionError(Exception):
    """Base class for correction interpretation errors."""


class CorrectionConflict(CorrectionError):
    """A record-level scope declaration contradicts the field table.

    The record must be held for verification instead of being merged.
    """

    def __init__(self, stream, key, scope, conflicts, record):
        self.stream = stream
        self.key = key
        self.scope = scope
        self.conflicts = conflicts
        self.record = record
        detail = ", ".join(conflicts)
        super().__init__(
            "Correction for stream {!r} key {!r} declared {} but conflicts "
            "with the field table on: {}".format(stream, key, scope, detail))


def schema_fields(schema):
    """Return the column names declared by a JSON Schema field table."""
    if not schema:
        return set()
    return set((schema.get("properties") or {}).keys())


def retired_fields(previous_schema, current_schema):
    """Columns present in an older field table but absent from the current one."""
    return schema_fields(previous_schema) - schema_fields(current_schema)


def _key_value(record, key_properties):
    missing = [name for name in key_properties if name not in record]
    if missing:
        raise CorrectionError(
            "Record is missing key property {}: {}".format(missing, record))
    return tuple((name, record[name]) for name in key_properties)


def _unpack_message(item):
    if isinstance(item, dict):
        return item["scope"], item["record"]
    return item


def interpret_correction(record,
                         scope,
                         current_schema,
                         key_properties,
                         previous_schema=None,
                         stream=None):
    """Interpret one correction message into a merge plan.

    Returns a plain dict describing what the target should write. A
    ``PARTIAL`` plan lists the live columns that must keep their stored
    value; explicit nulls are always retained in the merge payload so the
    clearing evidence is written through.

    Raises ``CorrectionConflict`` when the declared scope contradicts the
    field table. Callers should quarantine that record rather than merge
    it.
    """
    if scope not in _SCOPES:
        raise ValueError(
            "scope must be one of {} but got {!r}".format(_SCOPES, scope))
    if not key_properties:
        raise ValueError("key_properties are required to interpret corrections")

    key = _key_value(record, key_properties)
    live_fields = schema_fields(current_schema)
    present = set(record.keys())
    payload_fields = present - set(key_properties)

    if scope == FULL_RECORD:
        # A full row must carry every live column (explicit null counts as
        # present) and must not carry columns the field table does not know.
        conflicts = sorted((live_fields - present) | (payload_fields - live_fields))
    else:
        # A partial patch may only touch columns the field table still owns.
        conflicts = sorted(payload_fields - live_fields)

    if conflicts:
        raise CorrectionConflict(stream, dict(key), scope, conflicts, record)

    retired = retired_fields(previous_schema, current_schema) if previous_schema else set()
    explicit_nulls = sorted(
        name for name in record
        if record[name] is None and name in live_fields)

    merge = {
        name: record[name]
        for name in record
        if name in live_fields or name in key_properties
    }
    preserved = sorted(live_fields - present) if scope == PARTIAL else []

    return {
        "stream": stream,
        "scope": scope,
        "key": dict(key),
        "merge": merge,
        "preserved": preserved,
        "explicit_nulls": explicit_nulls,
        "retired": sorted(retired),
        "live_fields": sorted(live_fields),
    }


def merge_partial(stored_row, patch):
    """Merge a partial patch onto a stored row.

    Absent columns keep their previous value; a column present with an
    explicit null overwrites the stored value with None, preserving the
    clearing evidence.
    """
    merged = dict(stored_row or {})
    merged.update(patch)
    return merged


def interpret_batch(messages,
                    current_schema,
                    key_properties,
                    previous_schema=None,
                    stream=None):
    """Interpret a mixed batch of correction messages.

    ``messages`` is an iterable of ``(scope, record)`` tuples or
    ``{"scope": ..., "record": ...}`` dicts. Returns a
    ``(plans, quarantined)`` pair: every well-formed record yields a plan
    while contradictory records are returned as ``CorrectionConflict``
    objects. One bad record never blocks the rest of the batch.
    """
    plans = []
    quarantined = []
    for item in messages:
        scope, record = _unpack_message(item)
        try:
            plans.append(interpret_correction(
                record,
                scope,
                current_schema,
                key_properties,
                previous_schema=previous_schema,
                stream=stream))
        except CorrectionConflict as conflict:
            quarantined.append(conflict)
    return plans, quarantined


class CorrectionIngestor:
    """Stateful per-key interpreter for a keyed correction stream.

    Tracks the last stored row per key, the raw message archive and
    explicit-null clearing events, plus the columns retired by the
    producer's field table. Absent keys in a ``PARTIAL`` message are never
    nulled; contradictory records go to ``quarantine`` untouched.
    """

    def __init__(self, stream, current_schema, key_properties, previous_schema=None):
        self.stream = stream
        self.current_schema = current_schema
        self.key_properties = list(key_properties)
        self.retired = retired_fields(previous_schema, current_schema) if previous_schema else set()
        self.quarantine = []
        self._stored = {}
        self._archive = {}
        self._events = {}
        self._seq = 0

    @property
    def live_fields(self):
        return sorted(schema_fields(self.current_schema))

    def apply_schema(self, current_schema, previous_schema=None):
        """Move to a new field table, dropping newly retired columns.

        Stored rows lose the retired columns so the current warehouse
        structure matches the field table; archived messages and clearing
        events are untouched and remain queryable.
        """
        previous = previous_schema or self.current_schema
        newly_retired = retired_fields(previous, current_schema)
        self.current_schema = current_schema
        self.retired |= newly_retired
        for row in self._stored.values():
            for name in newly_retired:
                row.pop(name, None)

    def handle(self, scope, record):
        """Handle one correction; return its plan or None if quarantined."""
        self._seq += 1
        seq = self._seq
        try:
            plan = interpret_correction(
                record,
                scope,
                self.current_schema,
                self.key_properties,
                previous_schema=None,
                stream=self.stream)
        except CorrectionConflict as conflict:
            self.quarantine.append(conflict)
            return None

        key = _key_value(record, self.key_properties)
        prior = self._stored.get(key, {})
        if plan["scope"] == PARTIAL:
            row = merge_partial(prior, plan["merge"])
        else:
            row = dict(plan["merge"])
        row = {name: value for name, value in row.items() if name not in self.retired}
        self._stored[key] = row

        self._archive.setdefault(key, []).append({
            "seq": seq,
            "scope": scope,
            "record": copy.deepcopy(record),
        })
        for name in plan["explicit_nulls"]:
            self._events.setdefault(key, []).append({
                "seq": seq,
                "event": "explicit_null",
                "field": name,
            })
        return plan

    def _lookup_key(self, key):
        if isinstance(key, dict):
            return tuple((name, key[name]) for name in self.key_properties)
        return _key_value(key, self.key_properties)

    def current_row(self, key):
        """Return the current stored row for a key, or None if unseen."""
        stored = self._stored.get(self._lookup_key(key))
        return copy.deepcopy(stored) if stored is not None else None

    def message_archive(self, key):
        """Return the raw inbound messages kept for a key, oldest first."""
        return copy.deepcopy(self._archive.get(self._lookup_key(key), []))

    def clearing_events(self, key):
        """Return the explicit-null clearing evidence recorded for a key."""
        return copy.deepcopy(self._events.get(self._lookup_key(key), []))
