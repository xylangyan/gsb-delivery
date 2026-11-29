"""Resumable dual-path forwarding for Singer messages.

This module lets one Singer message log be forwarded to two independent
sinks (for example a billing database and a history registry) with
exactly-once, resumable semantics:

  * The caller stamps every line with an export id and the line number
    counted from the start of the export file.  Re-reads of the same
    export reuse the original line numbers, so (export_id, line_no) is
    the idempotency key.  A sink recognizes a re-sent position and
    reports it as a duplicate instead of applying it twice.

  * A fixed StreamRouter decides which sink(s) receive each stream.
    STATE messages go to every sink; lines a sink is not routed are
    recorded as skipped so the sink can still tell whether a STATE line
    is fully covered.  Skipped lines need no acknowledgement of their
    own.

  * Every received message is persisted in a MessageStore keyed by
    (export_id, line_no) and carries a status that distinguishes
    staged (received but not yet visible) from effective data.

  * A STATE value is the tap's complete recovery value.  A sink only
    advances its confirmed STATE watermark to a STATE line when every
    earlier line of the export is accounted for (received or skipped)
    and the sink has no staged records still waiting to take effect.
    The confirmed value is stored verbatim.

  * The tap may only resume from the latest STATE that ALL sinks have
    confirmed; DualForwarder.resume_state computes that position.
"""

from singer.exceptions import SingerConfigurationError, SingerSyncError
from singer.messages import (
    ActivateVersionMessage,
    RecordMessage,
    SchemaMessage,
    StateMessage,
)

# Inbox entry statuses.
INBOX_STAGED = 'staged'
INBOX_EFFECTIVE = 'effective'
INBOX_SKIPPED = 'skipped'
INBOX_SUPERSEDED = 'superseded'


class InboxEntry:
    """One persisted position of an export, as received by a sink."""

    def __init__(self, export_id, line_no, message, status):
        self.export_id = export_id
        self.line_no = line_no
        self.message = message
        self.status = status

    def __repr__(self):
        return (f"InboxEntry(export_id={self.export_id!r}, "
                f"line_no={self.line_no}, status={self.status!r}, "
                f"message={self.message!r})")


class Ack:
    """Acknowledgement returned by a sink for one forwarded line.

    duplicate is True when the sink had already persisted this
    (export_id, line_no) position.  state_confirmed is only meaningful
    for STATE lines: True when the sink advanced its confirmed STATE
    watermark to this line.
    """

    def __init__(self, sink, line_no, duplicate=False, skipped=False,
                 state_confirmed=None):
        self.sink = sink
        self.line_no = line_no
        self.duplicate = duplicate
        self.skipped = skipped
        self.state_confirmed = state_confirmed

    def __repr__(self):
        return (f"Ack(sink={self.sink!r}, line_no={self.line_no}, "
                f"duplicate={self.duplicate}, skipped={self.skipped}, "
                f"state_confirmed={self.state_confirmed})")


class MessageStore:
    """Persistent inbox of a sink, queryable by export id and line no."""

    def __init__(self):
        self._entries = {}

    def get(self, export_id, line_no):
        return self._entries.get((export_id, line_no))

    def put(self, entry):
        self._entries[(entry.export_id, entry.line_no)] = entry

    def entries(self, export_id):
        """All persisted entries of an export, ordered by line number."""
        return [entry for (_, line_no), entry in sorted(self._entries.items())
                if entry.export_id == export_id]


class StreamRouter:
    """Fixed routing from stream name to a set of sink names.

    STATE messages are always routed to every sink.  SCHEMA, RECORD and
    ACTIVATE_VERSION messages are routed by their stream name.
    """

    def __init__(self, stream_sinks):
        self._stream_sinks = {stream: set(sinks)
                              for stream, sinks in stream_sinks.items()}

    def route(self, message, all_sinks):
        if isinstance(message, StateMessage):
            return set(all_sinks)
        stream = message.stream
        if stream not in self._stream_sinks:
            raise SingerConfigurationError(
                f"No route configured for stream '{stream}'")
        return set(self._stream_sinks[stream])


class Sink:
    """One receiving endpoint of the dual forward.

    The sink object is long-lived (it models the database itself);
    connect()/disconnect() only model the session.  State survives
    reconnection.
    """

    def __init__(self, name, store=None):
        self.name = name
        self._store = store if store is not None else MessageStore()
        self._connected = True
        # export_id -> (line_no, value) of the latest confirmed STATE.
        self._confirmed = {}

    # -- session handling -------------------------------------------------

    def connect(self):
        self._connected = True

    def disconnect(self):
        self._connected = False

    @property
    def is_connected(self):
        return self._connected

    def _ensure_connected(self):
        if not self._connected:
            raise ConnectionError(f"Sink '{self.name}' is not connected")

    # -- queries ------------------------------------------------------------

    def get_received(self, export_id, line_no):
        """The persisted entry for one position, or None."""
        return self._store.get(export_id, line_no)

    def entries(self, export_id):
        return self._store.entries(export_id)

    def confirmed_state(self, export_id):
        """(line_no, value) of the latest confirmed STATE, or None."""
        return self._confirmed.get(export_id)

    def confirmed_line(self, export_id):
        confirmed = self._confirmed.get(export_id)
        return confirmed[0] if confirmed else None

    def seed_confirmed(self, export_id, line_no, value=None):
        """Declare that everything up to line_no is already confirmed.

        Used when an export continues earlier history that predates this
        forwarding session.
        """
        self._confirmed[export_id] = (line_no, value)

    # -- receiving ----------------------------------------------------------

    def receive(self, export_id, line_no, message):
        """Persist one routed message; idempotent per (export, line)."""
        self._ensure_connected()
        if isinstance(message, StateMessage):
            return self._receive_state(export_id, line_no, message)
        existing = self._store.get(export_id, line_no)
        if existing is not None:
            if existing.status == INBOX_SKIPPED:
                raise SingerSyncError(
                    f"Routing conflict at ({export_id}, {line_no}): "
                    "position was recorded as skipped")
            return Ack(self.name, line_no, duplicate=True)
        entry = InboxEntry(export_id, line_no, message, INBOX_EFFECTIVE)
        self._apply(export_id, line_no, message, entry)
        self._store.put(entry)
        return Ack(self.name, line_no, duplicate=False)

    def note_skipped(self, export_id, line_no):
        """Record that this line was routed away from this sink."""
        self._ensure_connected()
        existing = self._store.get(export_id, line_no)
        if existing is not None:
            return Ack(self.name, line_no, duplicate=True, skipped=True)
        self._store.put(InboxEntry(export_id, line_no, None, INBOX_SKIPPED))
        return Ack(self.name, line_no, duplicate=False, skipped=True)

    def _receive_state(self, export_id, line_no, message):
        existing = self._store.get(export_id, line_no)
        if existing is not None and existing.status == INBOX_EFFECTIVE:
            return Ack(self.name, line_no, duplicate=True, state_confirmed=True)
        if (self._coverage_complete(export_id, line_no)
                and self._ready_to_confirm(export_id)):
            self._store.put(InboxEntry(export_id, line_no, message,
                                       INBOX_EFFECTIVE))
            self._confirmed[export_id] = (line_no, message.value)
            return Ack(self.name, line_no, duplicate=existing is not None,
                       state_confirmed=True)
        if existing is None:
            self._store.put(InboxEntry(export_id, line_no, message,
                                       INBOX_STAGED))
        return Ack(self.name, line_no, duplicate=existing is not None,
                   state_confirmed=False)

    def _coverage_complete(self, export_id, line_no):
        confirmed = self._confirmed.get(export_id)
        start = confirmed[0] + 1 if confirmed else 1
        return all(self._store.get(export_id, line) is not None
                   for line in range(start, line_no))

    def _ready_to_confirm(self, export_id):
        """Whether staged data, if any, may still block STATE confirmation."""
        return True

    # -- message application (overridable) -----------------------------------

    def _apply(self, export_id, line_no, message, entry):
        if isinstance(message, RecordMessage):
            self._apply_record(export_id, line_no, message, entry)
        elif isinstance(message, SchemaMessage):
            self._apply_schema(export_id, line_no, message, entry)
        elif isinstance(message, ActivateVersionMessage):
            self._apply_activate(export_id, line_no, message, entry)

    def _apply_record(self, export_id, line_no, message, entry):
        entry.status = INBOX_EFFECTIVE

    def _apply_schema(self, export_id, line_no, message, entry):
        entry.status = INBOX_EFFECTIVE

    def _apply_activate(self, export_id, line_no, message, entry):
        entry.status = INBOX_EFFECTIVE


class RegistrySink(Sink):
    """History registry: records take effect immediately on receipt.

    Business keys may repeat (corrections); the latest record received
    for a key is the current value.  Key properties are declared at
    startup per stream (e.g. the single-column key 'id').
    """

    def __init__(self, name, stream_keys, store=None):
        super().__init__(name, store=store)
        self._stream_keys = {stream: list(keys)
                             for stream, keys in stream_keys.items()}
        # stream -> key tuple -> (record, (export_id, line_no))
        self._current = {}

    def _apply_record(self, export_id, line_no, message, entry):
        stream = message.stream
        if stream not in self._stream_keys:
            raise SingerConfigurationError(
                f"Sink '{self.name}' has no key declared for stream "
                f"'{stream}'")
        key = tuple(message.record[prop]
                    for prop in self._stream_keys[stream])
        self._current.setdefault(stream, {})[key] = (
            message.record, (export_id, line_no))
        entry.status = INBOX_EFFECTIVE

    def current_value(self, stream, key):
        """The currently effective record for a business key, or None."""
        current = self._current.get(stream, {}).get(tuple(key))
        return current[0] if current else None

    def current_position(self, stream, key):
        """(export_id, line_no) that produced the current value."""
        current = self._current.get(stream, {}).get(tuple(key))
        return current[1] if current else None


class BillingSink(Sink):
    """Billing database: versioned records are staged until activation.

    Records of versioned streams are persisted as staged on receipt.
    Staged records of all streams become effective together only when
    every stream that has a SCHEMA has also been activated for the
    records' version, and every configured reference (e.g. an order
    pointing at a customer) resolves to a record of the same version.
    A STATE line can only be confirmed while nothing remains staged.
    """

    def __init__(self, name, references=None, store=None):
        super().__init__(name, store=store)
        # stream -> [(target_stream, key_fn), ...]
        self._references = references or {}
        self._schemas = {}
        self._activated = {}
        # stream -> key tuple -> (record, version, (export_id, line_no))
        self._staged = {}
        self._effective = {}
        # stream -> key tuple -> inbox entry of the staged record
        self._staged_entries = {}

    def _apply_schema(self, export_id, line_no, message, entry):
        self._schemas[message.stream] = message
        entry.status = INBOX_EFFECTIVE

    def _apply_activate(self, export_id, line_no, message, entry):
        self._activated[message.stream] = message.version
        entry.status = INBOX_EFFECTIVE
        self._try_promote()

    def _apply_record(self, export_id, line_no, message, entry):
        stream = message.stream
        schema = self._schemas.get(stream)
        if schema is None:
            raise SingerSyncError(
                f"RECORD for stream '{stream}' arrived before its SCHEMA")
        key = tuple(message.record[prop]
                    for prop in schema.key_properties)
        staged = self._staged.setdefault(stream, {})
        staged_entries = self._staged_entries.setdefault(stream, {})
        previous = staged_entries.get(key)
        if previous is not None:
            previous.status = INBOX_SUPERSEDED
        staged[key] = (message.record, message.version, (export_id, line_no))
        staged_entries[key] = entry
        entry.status = INBOX_STAGED
        self._try_promote()

    def _records_of_version(self, stream, version):
        merged = {}
        for source in (self._effective.get(stream, {}),
                       self._staged.get(stream, {})):
            for key, (record, rec_version, _) in source.items():
                if rec_version == version:
                    merged[key] = record
        return merged

    def _try_promote(self):
        if not self._schemas:
            return
        for stream in self._schemas:
            if stream not in self._activated:
                return
        # Every reference must resolve within the same activated version.
        for stream, refs in self._references.items():
            version = self._activated.get(stream)
            if version is None:
                continue
            records = self._records_of_version(stream, version)
            for target_stream, key_fn in refs:
                target_version = self._activated.get(target_stream)
                targets = self._records_of_version(target_stream,
                                                   target_version)
                for record in records.values():
                    if tuple(key_fn(record)) not in targets:
                        return
        for stream, staged in self._staged.items():
            version = self._activated.get(stream)
            effective = self._effective.setdefault(stream, {})
            for key, (record, rec_version, position) in list(staged.items()):
                if rec_version != version:
                    continue
                effective[key] = (record, rec_version, position)
                self._staged_entries[stream][key].status = INBOX_EFFECTIVE
                del staged[key]
                del self._staged_entries[stream][key]

    def _ready_to_confirm(self, export_id):
        return not any(self._staged.values())

    # -- queries ------------------------------------------------------------

    def staged_records(self, stream):
        """Business key -> record for staged (not yet visible) data."""
        return {key: value[0]
                for key, value in self._staged.get(stream, {}).items()}

    def effective_records(self, stream):
        """Business key -> record for effective (visible) data."""
        return {key: value[0]
                for key, value in self._effective.get(stream, {}).items()}

    def activated_version(self, stream):
        return self._activated.get(stream)


class DualForwarder:
    """Fans one Singer message log out to two sinks with resume support."""

    def __init__(self, router, sinks):
        self._router = router
        self._sinks = dict(sinks)

    def forward(self, export_id, line_no, message):
        """Forward one line; returns sink name -> Ack or Exception.

        A sink that raises (e.g. a lost connection) does not stop
        delivery to the remaining sinks; the exception is returned in
        the result so the caller can react.
        """
        targets = self._router.route(message, self._sinks.keys())
        results = {}
        for name, sink in self._sinks.items():
            try:
                if name in targets:
                    results[name] = sink.receive(export_id, line_no, message)
                else:
                    results[name] = sink.note_skipped(export_id, line_no)
            except Exception as exc:  # keep other sinks going
                results[name] = exc
        return results

    def resume_state(self, export_id):
        """Latest STATE confirmed by ALL sinks: (line_no, value) or None.

        The value is the tap's recovery value stored verbatim by the
        sinks, so the tap can resume the export from that line.
        """
        best = None
        for sink in self._sinks.values():
            confirmed = sink.confirmed_state(export_id)
            if confirmed is None:
                return None
            if best is None or confirmed[0] < best[0]:
                best = confirmed
        return best
