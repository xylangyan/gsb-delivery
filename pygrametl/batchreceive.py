"""Coalescing batch reception for an
:class:`~pygrametl.tables.AccumulatingSnapshotFactTable`.

Daily arrivals are supplemented several times into an accumulating snapshot
fact table: one receipt (收件号) may carry only the unloading value, the next
only the inspection value, a later one may correct an earlier value. Calling
``AccumulatingSnapshotFactTable.ensure`` for every receipt issues one lookup
and, whenever the receipt changes something, one INSERT/UPDATE per receipt.

:class:`BatchAccumulatingReceiver` accepts the same receipts in order but
merges them per fact primary key into a single effective row and only hands
that coalesced row to the real ``ensure`` at a persistence boundary. Thus a
sequence of partial supplements for one fact key costs at most one
INSERT/UPDATE per boundary instead of one per receipt, while the field
semantics of sequential ``ensure`` calls are preserved:

- a field absent from a receipt keeps the value currently accepted (and,
  after a flush, the committed value);
- an explicit ``None`` is handled by the wrapped table's current
  ``ignorenonerefs`` / ``ignorenonemeasures`` configuration (``True`` keeps
  the old value, ``False`` overwrites with NULL);
- ``namemapping`` is interpreted exactly as in
  ``AccumulatingSnapshotFactTable``: a mapping key is an effective destination
  column and the mapping value is the corresponding incoming row field.

Two kinds of observation points are supported:

- a *normal readback* (普通回条) reads the coalesced accepted buffer, including
  values produced by the table's ``factexpander`` (e.g. lag), without any
  database write;
- an *external audit point* (外部审核点) flushes the coalesced state through
  the real ``AccumulatingSnapshotFactTable.ensure`` and commits it, then reads
  the agreed columns with a brand-new PEP 249 connection. The observation is
  therefore a real read of committed state from another connection.

Durability and restart: a receipt journal (one row per 收件号, with the
receipt number as unique key) and audit checkpoints are stored in the same
database. An external audit commits the fact write, the checkpoint and the
event marks in one transaction. Reopening the receiver loads the journal,
deduplicates known receipt numbers and replays only events that were never
covered by a committed checkpoint, so a restart after a committed audit never
rewrites historical fact events.

The module only adds a receiver around an existing
``AccumulatingSnapshotFactTable``; direct ``ensure`` calls, standalone
``factexpander`` callbacks and ordinary SQLite usage are unaffected.
"""

# Copyright (c) 2023, Aalborg University (pygrametl@cs.aau.dk)
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are met:
#
# - Redistributions of source code must retain the above copyright notice,
#   this list of conditions and the following disclaimer.
# - Redistributions in binary form must reproduce the above copyright notice,
#   this list of conditions and the following disclaimer in the documentation
#   and/or other materials provided with the distribution.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
# ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE
# LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR
# CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF
# SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS
# INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN
# CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
# ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
# POSSIBILITY OF SUCH DAMAGE.

import json
import re
from collections import Counter
from datetime import datetime, timezone

try:  # pragma: no cover - sqlite3 is always available in the supported env
    import sqlite3
except ImportError:  # pragma: no cover
    sqlite3 = None

from pygrametl.tables import AccumulatingSnapshotFactTable

__all__ = [
    "BatchAccumulatingReceiver",
    "SqlStatementCounter",
    "ReceiptOutcome",
    "AuditOutcome",
]

_WRITE_RE = re.compile(
    r"^\s*(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+[\"\`\[\]]?([A-Za-z_][\w]*)",
    re.IGNORECASE,
)
_SELECT_FROM_RE = re.compile(
    r"^\s*SELECT\b.*?\bFROM\s+[\"\`\[\]]?([A-Za-z_][\w]*)",
    re.IGNORECASE | re.DOTALL,
)


def _quote_ident(name):
    """Quote a SQL identifier for SQLite-style databases."""
    return '"' + str(name).replace('"', '""') + '"'


def _source_field(namemapping, destination):
    """Return the incoming row key for a destination column.

    This mirrors ``AccumulatingSnapshotFactTable.__diffhelper``: the
    namemapping maps an effective destination attribute to the name used in
    the incoming row.
    """
    return namemapping.get(destination) or destination


class SqlStatementCounter(object):
    """Count SQL statements as observed through SQLite trace callbacks.

    Every statement executed on a connection that has
    :meth:`attach` called is recorded with its role (e.g. ``"writer"`` or
    ``"audit"``) and classified. The write counts used by the task are the
    ``fact_insert``/``fact_update`` counters: one such statement is exactly
    one INSERT or UPDATE changing one fact primary key row. Statements on the
    receipt journal/checkpoint tables are counted separately as bookkeeping.
    """

    def __init__(self, fact_table, journal_tables=()):
        self.fact_table = fact_table
        self.journal_tables = tuple(journal_tables)
        self.records = []
        self.counts = Counter()

    def attach(self, connection, role):
        """Attach the tracing callback to a raw PEP 249/SQLite connection."""
        connection.set_trace_callback(lambda sql: self.record(role, sql))
        return self

    def record(self, role, sql):
        text = " ".join(str(sql).split())
        category, table = self._classify(text)
        self.records.append((role, category, table, text))
        self.counts[category] += 1
        return category

    def _classify(self, normalized_sql):
        match = _WRITE_RE.match(normalized_sql)
        if match:
            verb = normalized_sql.split()[0].upper()
            table = match.group(1)
            if table == self.fact_table:
                category = {
                    "INSERT": "fact_insert",
                    "UPDATE": "fact_update",
                    "DELETE": "fact_delete",
                }.get(verb, "fact_write_other")
            elif table in self.journal_tables:
                category = "journal_" + verb.lower()
            else:
                category = "other_" + verb.lower()
            return category, table
        select = _SELECT_FROM_RE.match(normalized_sql)
        if select:
            table = select.group(1)
            if table == self.fact_table:
                return "fact_select", table
            if table in self.journal_tables:
                return "journal_select", table
            return "other_select", table
        head = normalized_sql.split()[0].upper() if normalized_sql else ""
        if head in ("CREATE", "DROP", "ALTER"):
            return "ddl", None
        if head == "PRAGMA":
            return "pragma", None
        if head in ("BEGIN", "COMMIT", "ROLLBACK"):
            return "transaction", None
        return "other", None

    def snapshot(self):
        """Return a plain ``dict`` of category -> statement count."""
        return dict(self.counts)

    @property
    def fact_write_count(self):
        """Number of fact-table INSERT/UPDATE statements traced."""
        return self.counts["fact_insert"] + self.counts["fact_update"]

    def fact_write_records(self):
        """Return the traced fact INSERT/UPDATE records in execution order."""
        return [
            record for record in self.records
            if record[1] in ("fact_insert", "fact_update")
        ]

    def fact_write_delta(self, snapshot):
        """Fact write count added since ``snapshot`` (a :meth:`snapshot`)."""
        return self.fact_write_count - (
            snapshot.get("fact_insert", 0) + snapshot.get("fact_update", 0)
        )


class ReceiptOutcome(object):
    """Result of :meth:`BatchAccumulatingReceiver.receive`."""

    def __init__(self, receipt_no, duplicate, key, applied, observation,
                 coalesced_updated):
        self.receipt_no = receipt_no
        self.duplicate = duplicate
        self.key = key
        self.applied = applied
        self.observation = observation
        self.coalesced_updated = coalesced_updated

    def as_dict(self):
        return {
            "receipt_no": self.receipt_no,
            "duplicate": self.duplicate,
            "key": self.key,
            "applied": list(self.applied),
            "observation": dict(self.observation),
            "coalesced_updated": sorted(self.coalesced_updated),
        }


class AuditOutcome(object):
    """Result of :meth:`BatchAccumulatingReceiver.external_audit`."""

    def __init__(self, point_name, flushes, audit_row, audit_fields,
                 checkpoint_created):
        self.point_name = point_name
        # flushes: list of (key dict, sorted planned destination columns)
        self.flushes = flushes
        self.audit_row = audit_row
        self.audit_fields = audit_fields
        self.checkpoint_created = checkpoint_created

    def as_dict(self):
        return {
            "point_name": self.point_name,
            "flushes": [
                {"key": key, "updated": list(updated)}
                for key, updated in self.flushes
            ],
            "audit_row": dict(self.audit_row) if self.audit_row else None,
            "audit_fields": list(self.audit_fields),
            "checkpoint_created": self.checkpoint_created,
        }


class BatchAccumulatingReceiver(object):
    """Coalesce ordered receipts for an accumulating snapshot fact table.

    Arguments:

    - facttable: an existing
      :class:`~pygrametl.tables.AccumulatingSnapshotFactTable`. Its
      ``keyrefs``, ``otherrefs``, ``measures``, ignore flags and
      ``factexpander`` define the field semantics and the persistence path.
      The table's ``targetconnection`` (a :class:`pygrametl.ConnectionWrapper`)
      is used for all fact and journal SQL.
    - dbpath: path to the SQLite database file. Required for external audit
      points, which open a second connection to read committed state. The
      journal tables live in this same database.
    - event_table / checkpoint_table: names of the durable journal tables.
    - counter: optional :class:`SqlStatementCounter` (useful when several
      receiver generations share one trace). A new one is created otherwise.
    - clock: optional zero-argument callable returning a
      ``datetime``/string for checkpoint timestamps (mainly for tests).
    """

    def __init__(
        self,
        facttable,
        dbpath=None,
        event_table="batch_receipt_event",
        checkpoint_table="batch_audit_checkpoint",
        counter=None,
        clock=None,
    ):
        if not isinstance(facttable, AccumulatingSnapshotFactTable):
            raise TypeError(
                "BatchAccumulatingReceiver requires an "
                "AccumulatingSnapshotFactTable instance"
            )
        self.table = facttable
        self.wrapper = facttable.targetconnection
        self.dbpath = dbpath
        self.event_table = event_table
        self.checkpoint_table = checkpoint_table
        self.counter = counter or SqlStatementCounter(
            facttable.name,
            (event_table, checkpoint_table),
        )
        self._clock = clock or (
            lambda: datetime.now(timezone.utc).isoformat()
        )

        # keyid (JSON of destination key values) -> buffer state
        self._states = {}
        self._known_receipts = set()
        self.checkpoints = []

        self._ensure_journal()
        self._recover()

    # ------------------------------------------------------------------
    # Durable journal / recovery
    # ------------------------------------------------------------------

    def _ensure_journal(self):
        event_table = _quote_ident(self.event_table)
        checkpoint_table = _quote_ident(self.checkpoint_table)
        self.wrapper.execute(
            "CREATE TABLE IF NOT EXISTS " + event_table + " ("
            "seq INTEGER PRIMARY KEY AUTOINCREMENT, "
            "receipt_no TEXT NOT NULL UNIQUE, "
            "fact_key TEXT NOT NULL, "
            "payload TEXT NOT NULL, "
            "checkpoint_point TEXT)",
            translate=False,
        )
        self.wrapper.execute(
            "CREATE TABLE IF NOT EXISTS " + checkpoint_table + " ("
            "point_name TEXT PRIMARY KEY, "
            "fact_key TEXT, "
            "committed_at TEXT NOT NULL, "
            "observation TEXT)",
            translate=False,
        )
        self.wrapper.commit()

    def _fetch_dicts(self):
        """Fetch all rows of the wrapper's current result as dicts."""
        names = self.wrapper.resultnames()
        return [
            dict(zip(names, row)) for row in self.wrapper.fetchalltuples()
        ]

    def _recover(self):
        """Rebuild dedup set and replay events not covered by a checkpoint."""
        self.wrapper.execute(
            "SELECT point_name FROM "
            + _quote_ident(self.checkpoint_table)
            + " ORDER BY rowid"
        )
        self.checkpoints = [row["point_name"] for row in self._fetch_dicts()]

        self.wrapper.execute(
            "SELECT receipt_no, fact_key, payload, checkpoint_point "
            "FROM " + _quote_ident(self.event_table) + " ORDER BY seq"
        )
        events = self._fetch_dicts()

        pending = []
        for event in events:
            self._known_receipts.add(event["receipt_no"])
            if event["checkpoint_point"] is None:
                pending.append(event)

        for event in pending:
            keyvals = json.loads(event["fact_key"])
            state = self._state_for(keyvals, create=True)
            canonical = json.loads(event["payload"])
            self._apply_canonical(state, canonical)

        for state in self._states.values():
            self._refresh_observation(state)

    # ------------------------------------------------------------------
    # Key / state handling
    # ------------------------------------------------------------------

    @staticmethod
    def _keyid(keyvals):
        return json.dumps(keyvals, sort_keys=True, separators=(",", ":"))

    def _resolve_key(self, row, namemapping):
        return {
            key: row[_source_field(namemapping, key)]
            for key in self.table.keyrefs
        }

    def _load_committed(self, keyvals):
        """Read the current committed/visible fact row through the table."""
        result = self.table.lookup(keyvals, {})
        if result is None:
            return {att: None for att in self.table.all}
        return dict(result)

    def _state_for(self, keyvals, create=False):
        keyid = self._keyid(keyvals)
        state = self._states.get(keyid)
        if state is None and create:
            committed = self._load_committed(keyvals)
            state = {
                "keyvals": dict(keyvals),
                "committed": committed,
                "pending": dict(committed),
            }
            self._states[keyid] = state
        return state

    # ------------------------------------------------------------------
    # Field-merging semantics (equivalent to ordered ensure calls)
    # ------------------------------------------------------------------

    def _canonicalize(self, row, namemapping):
        """Project an incoming row to effective destination column names.

        Only fields actually present in the incoming row are included, so
        absence stays distinguishable from an explicit ``None``.
        """
        canonical = {}
        for dest in self.table.all:
            source = _source_field(namemapping, dest)
            if source in row:
                canonical[dest] = row[source]
        return canonical

    def _apply_canonical(self, state, canonical):
        """Merge canonical provided fields into the pending buffer.

        Returns the list of destination columns whose effective value changed
        in the buffer. Absent fields are never touched; explicit ``None`` is
        governed by the table's ignore flags.
        """
        pending = state["pending"]
        applied = []

        for key in self.table.keyrefs:
            if key in canonical and pending.get(key) != canonical[key]:
                pending[key] = canonical[key]

        for dest in self.table.otherrefs:
            if dest not in canonical:
                continue
            value = canonical[dest]
            if value is None and self.table.ignorenonerefs:
                continue  # explicit None is ignored: keep old value
            if pending.get(dest) != value:
                pending[dest] = value
                applied.append(dest)

        for dest in self.table.measures:
            if dest not in canonical:
                continue
            value = canonical[dest]
            if value is None and self.table.ignorenonemeasures:
                continue  # explicit None is ignored: keep old value
            if pending.get(dest) != value:
                pending[dest] = value
                applied.append(dest)

        return applied

    def _diff_set(self, oldrow, newrow):
        """Ignore-aware difference set using the table's own configuration."""
        differences = set()
        for dest in self.table.otherrefs:
            new_value = newrow.get(dest)
            if oldrow.get(dest) != new_value and (
                new_value is not None or not self.table.ignorenonerefs
            ):
                differences.add(dest)
        for dest in self.table.measures:
            new_value = newrow.get(dest)
            if oldrow.get(dest) != new_value and (
                new_value is not None or not self.table.ignorenonemeasures
            ):
                differences.add(dest)
        return differences

    def _refresh_observation(self, state):
        """Run the table's factexpander on the coalesced buffer row.

        The expander is invoked with destination-column names and an empty
        namemapping (the buffer is already canonical), and with the set of
        columns coalesced-changed relative to the last persisted state --
        the same ``updated`` set the real ``ensure`` will compute at flush.
        """
        updated = self._diff_set(state["committed"], state["pending"])
        if self.table.factexpander is not None:
            self.table.factexpander(state["pending"], {}, updated)
        state["plan"] = sorted(self._diff_set(state["committed"], state["pending"]))
        return state["plan"]

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def receive(self, receipt_no, row, namemapping=None):
        """Accept one receipt (收件) into the coalescing buffer.

        ``receipt_no`` is the durable 收件号 used for exactly-once dedup: a
        repeated number is treated as a fully duplicate delivery and never
        changes the buffer or writes. ``row`` and optional ``namemapping``
        follow the same conventions as
        :meth:`AccumulatingSnapshotFactTable.ensure`.

        Returns a :class:`ReceiptOutcome` with the buffer observation at this
        point (including factexpander-derived columns).
        """
        if namemapping is None:
            namemapping = {}

        keyvals = self._resolve_key(row, namemapping)

        # Durable duplicate check (also covers redelivery after restart).
        self.wrapper.execute(
            "SELECT receipt_no FROM " + _quote_ident(self.event_table)
            + " WHERE receipt_no = %(receipt_no)s",
            {"receipt_no": receipt_no},
        )
        existing = self.wrapper.fetchone(["receipt_no"])
        is_duplicate = bool(existing and existing.get("receipt_no"))

        state = self._state_for(keyvals, create=True)

        if is_duplicate or receipt_no in self._known_receipts:
            self._refresh_observation(state)
            observation = dict(state["pending"])
            return ReceiptOutcome(
                receipt_no=receipt_no,
                duplicate=True,
                key=dict(keyvals),
                applied=[],
                observation=observation,
                coalesced_updated=set(state.get("plan", [])),
            )

        canonical = self._canonicalize(row, namemapping)
        applied = self._apply_canonical(state, canonical)
        plan = self._refresh_observation(state)

        self.wrapper.execute(
            "INSERT INTO " + _quote_ident(self.event_table)
            + " (receipt_no, fact_key, payload, checkpoint_point) "
            "VALUES (%(receipt_no)s, %(fact_key)s, %(payload)s, NULL)",
            {
                "receipt_no": receipt_no,
                "fact_key": self._keyid(keyvals),
                "payload": json.dumps(canonical, sort_keys=True, default=str),
            },
        )
        # The receipt is durable immediately; the fact effect is coalesced
        # until the next persistence boundary.
        self.wrapper.commit()
        self._known_receipts.add(receipt_no)

        return ReceiptOutcome(
            receipt_no=receipt_no,
            duplicate=False,
            key=dict(keyvals),
            applied=applied,
            observation=dict(state["pending"]),
            coalesced_updated=set(plan),
        )

    def normal_readback(self, key, namemapping=None):
        """Read the coalesced accepted buffer for ``key`` (普通回条).

        ``key`` is a dict of keyref destination values (or incoming key
        fields when ``namemapping`` is given). No database write occurs and
        no database read is required: the returned row is the merged buffer
        state at this point, including factexpander results.
        """
        if namemapping:
            key = self._resolve_key(key, namemapping)
        state = self._state_for(key, create=False)
        if state is None:
            raise KeyError(
                "No accepted receipt for fact key %r; a normal readback can "
                "only read the accepted buffer" % (key,)
            )
        self._refresh_observation(state)
        return dict(state["pending"])

    def plan(self):
        """Return the minimal coalesced write plan for all buffered keys.

        Each entry is ``(keyvals, [destination columns to write])``. Keys
        with no effective change are omitted (they would cost no INSERT or
        UPDATE).
        """
        result = []
        for state in self._states.values():
            columns = self._refresh_observation(state)
            if columns:
                result.append((dict(state["keyvals"]), list(columns)))
        return result

    def flush(self):
        """Persist all coalesced buffer states through the real ``ensure``.

        Each dirty fact key causes exactly one
        :meth:`AccumulatingSnapshotFactTable.ensure` call and hence at most
        one fact INSERT/UPDATE. The writer transaction is committed. No
        audit connection read or checkpoint row is created; use
        :meth:`external_audit` at external audit points.
        """
        flushes = []
        for state in self._states.values():
            columns = self._refresh_observation(state)
            if not columns:
                continue
            self.table.ensure(dict(state["pending"]), {})
            flushes.append((dict(state["keyvals"]), list(columns)))
        self.wrapper.commit()
        for state in self._states.values():
            state["committed"] = self._load_committed(state["keyvals"])
            state["pending"] = dict(state["committed"])
            state["plan"] = []
        return flushes

    def external_audit(self, point_name, fields=None):
        """Flush and commit, then read committed state via another connection.

        This is the 外部审核点: the coalesced plan is written through the
        wrapped fact table's real ``ensure`` and committed together with a
        checkpoint row and the event marks; afterwards a brand-new SQLite
        connection to :attr:`dbpath` reads ``fields`` (default: all fact
        columns) for every buffered key. The returned
        :class:`AuditOutcome` contains the independent read observations.
        """
        if self.dbpath is None or sqlite3 is None:
            raise RuntimeError(
                "external_audit requires a SQLite database path so another "
                "connection can read the committed state"
            )

        flushes = self.plan()
        for state in self._states.values():
            columns = state.get("plan", [])
            if not columns:
                continue
            # One real ensure per fact primary key -> one fact write max.
            self.table.ensure(state["pending"], {})

        fact_key_summary = json.dumps(
            [key for key, _ in flushes], sort_keys=True, default=str
        )
        self.wrapper.execute(
            "INSERT INTO " + _quote_ident(self.checkpoint_table)
            + " (point_name, fact_key, committed_at, observation) "
            "VALUES (%(point_name)s, %(fact_key)s, %(committed_at)s, NULL)",
            {
                "point_name": point_name,
                "fact_key": fact_key_summary,
                "committed_at": self._clock(),
            },
        )
        self.wrapper.execute(
            "UPDATE " + _quote_ident(self.event_table)
            + " SET checkpoint_point = %(point_name)s "
            "WHERE checkpoint_point IS NULL",
            {"point_name": point_name},
        )
        self.wrapper.commit()

        for state in self._states.values():
            state["committed"] = self._load_committed(state["keyvals"])
            state["pending"] = dict(state["committed"])
            state["plan"] = []
        self.checkpoints.append(point_name)

        audit_fields = list(fields) if fields is not None else list(self.table.all)
        audit_rows = self._independent_read(audit_fields)
        # Single-key convenience: expose the row for the only/first key.
        if len(audit_rows) == 1:
            audit_row = audit_rows[0]
        elif audit_rows:
            audit_row = audit_rows
        else:
            audit_row = None

        self.wrapper.execute(
            "UPDATE " + _quote_ident(self.checkpoint_table)
            + " SET observation = %(obs)s WHERE point_name = %(p)s",
            {
                "obs": json.dumps(audit_row, sort_keys=True, default=str),
                "p": point_name,
            },
        )
        self.wrapper.commit()

        return AuditOutcome(
            point_name=point_name,
            flushes=flushes,
            audit_row=audit_row,
            audit_fields=audit_fields,
            checkpoint_created=True,
        )

    def _independent_read(self, fields):
        """Read the agreed fields with a fresh connection (external audit)."""
        audit_conn = sqlite3.connect(self.dbpath)
        self.counter.attach(audit_conn, "audit")
        try:
            select_cols = ", ".join(_quote_ident(field) for field in fields)
            where = " AND ".join(
                "%s = ?" % _quote_ident(key) for key in self.table.keyrefs
            )
            sql = "SELECT %s FROM %s WHERE %s" % (
                select_cols,
                _quote_ident(self.table.name),
                where,
            )
            rows = []
            for state in self._states.values():
                params = tuple(
                    state["keyvals"][key] for key in self.table.keyrefs
                )
                cursor = audit_conn.execute(sql, params)
                names = [description[0] for description in cursor.description]
                value = cursor.fetchone()
                if value is not None:
                    rows.append(dict(zip(names, value)))
            return rows
        finally:
            audit_conn.close()

    def close(self):
        """Close the wrapped target connection (and its cursor)."""
        try:
            self.wrapper.close()
        except Exception:
            pass
