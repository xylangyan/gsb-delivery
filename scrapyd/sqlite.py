import datetime
import json
import sqlite3
import uuid
from pathlib import Path

from scrapyd import claims


# The database argument is "jobs" (in SqliteJobStorage), or a project (in SqliteSpiderQueue) from get_spider_queues(),
# which gets projects from get_project_list(), which gets projects from egg storage. We check for directory traversal
# in egg storage, instead.
def initialize(cls, config, database, table):
    dbs_dir = config.get("dbs_dir", "dbs")
    if dbs_dir == ":memory:":
        connection_string = dbs_dir
    else:
        dbs_path = Path(dbs_dir)
        if not dbs_path.exists():
            dbs_path.mkdir(parents=True, exist_ok=True)
        connection_string = str(dbs_path / f"{database}.db")

    return cls(connection_string, table)


# https://docs.python.org/3/library/sqlite3.html#sqlite3-adapter-converter-recipes
def adapt_datetime(val):
    return val.strftime("%Y-%m-%d %H:%M:%S.%f")


def convert_datetime(val):
    return datetime.datetime.strptime(val.decode(), "%Y-%m-%d %H:%M:%S.%f")


def convert_optional_datetime(value):
    if value is None or isinstance(value, datetime.datetime):
        return value
    if isinstance(value, bytes):
        value = value.decode()
    return datetime.datetime.strptime(value, "%Y-%m-%d %H:%M:%S.%f")


sqlite3.register_adapter(datetime.datetime, adapt_datetime)
sqlite3.register_converter("datetime", convert_datetime)


class SqliteMixin:
    def __init__(self, database, table):
        self.database = database or ":memory:"
        self.table = table
        # Regarding check_same_thread, see http://twistedmatrix.com/trac/ticket/4040
        self.conn = sqlite3.connect(self.database, check_same_thread=False)

    def __len__(self):
        return self.conn.execute(f"SELECT COUNT(*) FROM {self.table}").fetchone()[0]

    # SQLite JSON is enabled by default since 3.38.0 (2022-02-22), and JSONB is available since 3.45.0 (2024-01-15).
    # https://sqlite.org/json1.html
    def encode(self, obj):
        return sqlite3.Binary(json.dumps(obj).encode("ascii"))

    def decode(self, obj):
        return json.loads(bytes(obj).decode("ascii"))


class JsonSqlitePriorityQueue(SqliteMixin):
    """
    SQLite priority queue. It relies on SQLite concurrency support for providing atomic inter-process operations.

    .. versionadded:: 1.0.0
    """

    def __init__(self, database=None, table="queue", project=None):
        super().__init__(database, table)
        self.project = project
        self.claims_table = f"{table}_claims"

        self.conn.execute(
            f"CREATE TABLE IF NOT EXISTS {table} (id integer PRIMARY KEY, priority real key, message blob)"
        )
        self.conn.execute(
            f"CREATE TABLE IF NOT EXISTS {self.claims_table} ("
            "claim_id text PRIMARY KEY, "
            "project text, spider text, job text, state text, message blob, owner text, "
            "created_at datetime, claimed_at datetime, starting_at datetime, started_at datetime, "
            "cancel_requested_at datetime, canceled_at datetime, ended_at datetime, "
            "start_time datetime, end_time datetime, cancel_prevstate text, cancel_signal text, "
            "cancel_started integer, attempts integer DEFAULT 0, error text)"
        )
        self.conn.execute(
            f"CREATE INDEX IF NOT EXISTS {self.claims_table}_job ON {self.claims_table} (project, job)"
        )
        self.conn.execute(
            f"CREATE INDEX IF NOT EXISTS {self.claims_table}_state ON {self.claims_table} (state)"
        )
        self.conn.commit()

    def put(self, message, priority=0.0):
        self.conn.execute(
            f"INSERT INTO {self.table} (priority, message) VALUES (?, ?)",
            (priority, self.encode(message)),
        )
        self.conn.commit()

    def put_claimed(self, claim_id, message, priority=0.0):
        """Queue a message and register its claim token atomically."""
        if not isinstance(message, dict):
            raise TypeError("A claimed queue message must be a dictionary")
        payload = dict(message)
        payload["_claim"] = claim_id
        self.conn.execute("BEGIN IMMEDIATE")
        self.conn.execute(
            f"INSERT INTO {self.table} (priority, message) VALUES (?, ?)",
            (priority, self.encode(payload)),
        )
        self.conn.execute(
            f"INSERT INTO {self.claims_table} "
            "(claim_id, project, spider, job, state, message, created_at, claimed_at, attempts) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, NULL, 0)",
            (
                claim_id,
                payload.get("_project", self.project),
                payload.get("name"),
                payload.get("_job"),
                claims.QUEUED,
                self.encode(payload),
                datetime.datetime.now(),
            ),
        )
        self.conn.commit()

    def pop(self, claim_id=None, owner=None):
        """Pop the next message and durably claim it, as one SQLite transaction.

        The returned message is a :class:`scrapyd.claims.ClaimedMessage`, which exposes the claim
        token (also through ``message["_claim"]``) without changing the dictionary seen by the
        existing launcher and environment code.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        row = self.conn.execute(f"SELECT id, message FROM {self.table} ORDER BY priority DESC LIMIT 1").fetchone()
        if row is None:
            self.conn.rollback()
            return None
        _id, encoded_message = row

        # If a row vanished, try again.
        if not self.conn.execute(f"DELETE FROM {self.table} WHERE id = ?", (_id,)).rowcount:
            self.conn.rollback()
            return self.pop(claim_id=claim_id, owner=owner)

        message = self.decode(encoded_message)
        if not isinstance(message, dict):
            # The queue historically accepts arbitrary JSON values.  Those are not jobs, so they
            # have no claim record.
            self.conn.commit()
            return message

        requested_claim_id = claim_id
        if requested_claim_id is None:
            requested_claim_id = message.pop("_claim", None)
        if requested_claim_id is None:
            requested_claim_id = uuid.uuid4().hex

        existing = self.conn.execute(
            f"SELECT state FROM {self.claims_table} WHERE claim_id = ?", (requested_claim_id,)
        ).fetchone()
        project = message.get("_project", self.project)
        spider = message.get("name")
        job = message.get("_job")
        if existing is None:
            self.conn.execute(
                f"INSERT INTO {self.claims_table} "
                "(claim_id, project, spider, job, state, message, owner, created_at, claimed_at, attempts) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
                (
                    requested_claim_id,
                    project,
                    spider,
                    job,
                    claims.CLAIMED,
                    self.encode(message),
                    owner,
                    datetime.datetime.now(),
                    datetime.datetime.now(),
                ),
            )
        elif existing[0] == claims.QUEUED:
            # The scheduler registered this token before the poller took it.  Preserve the
            # submission record and turn it into a claim, in the same transaction as the pop.
            self.conn.execute(
                f"UPDATE {self.claims_table} SET project = ?, spider = ?, job = ?, state = ?, message = ?, "
                "owner = ?, claimed_at = ?, attempts = COALESCE(attempts, 0) + 1 WHERE claim_id = ?",
                (
                    project,
                    spider,
                    job,
                    claims.CLAIMED,
                    self.encode(message),
                    owner,
                    datetime.datetime.now(),
                    requested_claim_id,
                ),
            )
        elif existing[0] == claims.REQUEUED:
            # A requeued claim keeps its token across restarts and across Scrapyd instances.
            self.conn.execute(
                f"UPDATE {self.claims_table} SET project = ?, spider = ?, job = ?, state = ?, message = ?, "
                "owner = ?, claimed_at = ?, starting_at = NULL, started_at = NULL, "
                "attempts = COALESCE(attempts, 0) + 1 WHERE claim_id = ?",
                (
                    project,
                    spider,
                    job,
                    claims.CLAIMED,
                    self.encode(message),
                    owner,
                    datetime.datetime.now(),
                    requested_claim_id,
                ),
            )
        else:
            # A stale queue row for a claim that is already active or terminal must not resurrect
            # it or reset its start evidence.  Skip it and try the next row.
            self.conn.commit()
            return self.pop(claim_id=claim_id, owner=owner)

        self.conn.commit()
        return claims.ClaimedMessage(message, requested_claim_id, owner=owner)

    def _claim_row(self, claim_id):
        row = self.conn.execute(
            f"SELECT claim_id, project, spider, job, state, message, owner, created_at, claimed_at, "
            "starting_at, started_at, cancel_requested_at, canceled_at, ended_at, start_time, end_time, "
            "cancel_prevstate, cancel_signal, cancel_started, attempts, error "
            f"FROM {self.claims_table} WHERE claim_id = ?",
            (claim_id,),
        ).fetchone()
        if row is None:
            return None
        keys = (
            "claim_id",
            "project",
            "spider",
            "job",
            "state",
            "message",
            "owner",
            "created_at",
            "claimed_at",
            "starting_at",
            "started_at",
            "cancel_requested_at",
            "canceled_at",
            "ended_at",
            "start_time",
            "end_time",
            "cancel_prevstate",
            "cancel_signal",
            "cancel_started",
            "attempts",
            "error",
        )
        claim = dict(zip(keys, row, strict=True))
        claim["message"] = self.decode(claim["message"])
        claim["cancel_started"] = bool(claim["cancel_started"]) if claim["cancel_started"] is not None else None
        for key in (
            "created_at",
            "claimed_at",
            "starting_at",
            "started_at",
            "cancel_requested_at",
            "canceled_at",
            "ended_at",
            "start_time",
            "end_time",
        ):
            claim[key] = convert_optional_datetime(claim[key])
        return claim

    def get_claim(self, claim_id):
        return self._claim_row(claim_id)

    def list_claims(self, project=None, job=None, states=None):
        query = f"SELECT claim_id FROM {self.claims_table}"
        where = []
        params = []
        if project is not None:
            where.append("project = ?")
            params.append(project)
        if job is not None:
            where.append("job = ?")
            params.append(job)
        if states:
            where.append(f"state IN ({','.join('?' for _ in states)})")
            params.extend(states)
        if where:
            query += " WHERE " + " AND ".join(where)
        query += " ORDER BY claimed_at, claim_id"
        return [self._claim_row(claim_id) for (claim_id,) in self.conn.execute(query, params)]

    def set_claim_state(self, claim_id, state, **values):
        fields = ["state = ?"]
        params = [state]
        for key, value in values.items():
            fields.append(f"{key} = ?")
            params.append(value)
        params.append(claim_id)
        self.conn.execute(f"UPDATE {self.claims_table} SET {', '.join(fields)} WHERE claim_id = ?", params)
        self.conn.commit()

    def begin_start(self, claim_id):
        """Mark a claim as being started, unless it was canceled first.

        This is the atomic gate between the poller's claim and ``reactor.spawnProcess``.  A claim
        that was canceled while it was waiting here returns ``False`` and must not be started.  A
        claim that is already past this gate also returns ``False``, so a duplicate callback cannot
        start the same job twice.
        """
        now = datetime.datetime.now()
        changed = self.conn.execute(
            f"UPDATE {self.claims_table} SET state = ?, starting_at = ? "
            "WHERE claim_id = ? AND state IN (?, ?) AND started_at IS NULL",
            (
                claims.STARTING,
                now,
                claim_id,
                claims.CLAIMED,
                claims.REQUEUED,
            ),
        ).rowcount
        self.conn.commit()
        return bool(changed)

    def mark_started(self, claim_id, start_time=None):
        now = datetime.datetime.now()
        changed = self.conn.execute(
            f"UPDATE {self.claims_table} SET "
            "state = CASE WHEN state = ? THEN ? ELSE ? END, "
            "started_at = COALESCE(started_at, ?), start_time = COALESCE(start_time, ?) "
            "WHERE claim_id = ? AND state IN (?, ?, ?, ?)",
            (
                claims.CANCEL_REQUESTED,
                claims.CANCEL_REQUESTED,
                claims.STARTED,
                now,
                start_time or now,
                claim_id,
                claims.CLAIMED,
                claims.STARTING,
                claims.STARTED,
                claims.CANCEL_REQUESTED,
            ),
        ).rowcount
        self.conn.commit()
        return bool(changed)

    def abort_start(self, claim_id):
        """Turn a start in progress into a canceled claim, unless a start was recorded."""
        now = datetime.datetime.now()
        changed = self.conn.execute(
            f"UPDATE {self.claims_table} SET state = ?, canceled_at = ?, "
            "cancel_prevstate = COALESCE(cancel_prevstate, ?), cancel_started = 0, "
            "end_time = COALESCE(end_time, ?), ended_at = COALESCE(ended_at, ?) "
            "WHERE claim_id = ? AND state IN (?, ?) AND started_at IS NULL",
            (
                claims.CANCELED,
                now,
                "pending",
                now,
                now,
                claim_id,
                claims.STARTING,
                claims.CANCEL_REQUESTED,
            ),
        ).rowcount
        self.conn.commit()
        return bool(changed)

    def mark_start_uncertain(self, claim_id, error=None):
        self.conn.execute(
            f"UPDATE {self.claims_table} SET state = ?, error = COALESCE(?, error) "
            "WHERE claim_id = ? AND state = ? AND started_at IS NULL",
            (claims.UNCERTAIN, error, claim_id, claims.STARTING),
        )
        self.conn.commit()

    def finish_claim(self, claim_id, end_time=None, start_time=None, error=None):
        now = end_time or datetime.datetime.now()
        self.conn.execute(
            f"UPDATE {self.claims_table} SET "
            "state = CASE WHEN state = ? THEN ? ELSE ? END, "
            "ended_at = ?, end_time = ?, error = COALESCE(?, error), "
            "start_time = COALESCE(start_time, ?) WHERE claim_id = ?",
            (
                claims.CANCEL_REQUESTED,
                claims.CANCELED,
                claims.FINISHED,
                now,
                now,
                error,
                start_time,
                claim_id,
            ),
        )
        self.conn.commit()
        return self._claim_row(claim_id)

    def cancel_claim(self, claim_id, signal=None):
        """Cancel a claim that has not started, or record a cancel request for a started claim.

        Returns ``(changed, claim)``.  A canceled-but-not-started claim is terminal and the
        launcher's claim gate will refuse to spawn it.  A started claim remains started until its
        own process reports completion, but the persisted receipt records the request.
        """
        now = datetime.datetime.now()
        self.conn.execute("BEGIN IMMEDIATE")
        claim = self._claim_row(claim_id)
        if claim is None:
            self.conn.rollback()
            return False, None

        if claim["state"] in (claims.CANCELED,):
            self.conn.rollback()
            return False, claim

        if claim["state"] in (claims.CLAIMED, claims.REQUEUED) and claim["started_at"] is None:
            self.conn.execute(
                f"UPDATE {self.claims_table} SET state = ?, canceled_at = ?, cancel_prevstate = ?, "
                "cancel_signal = ?, cancel_started = 0, end_time = COALESCE(end_time, ?), "
                "ended_at = COALESCE(ended_at, ?) WHERE claim_id = ?",
                (
                    claims.CANCELED,
                    now,
                    "pending",
                    str(signal) if signal is not None else None,
                    now,
                    now,
                    claim_id,
                ),
            )
            # A requeued message must not survive its cancellation.
            for row_id, encoded_message in list(self.conn.execute(f"SELECT id, message FROM {self.table}")):
                message = self.decode(encoded_message)
                if isinstance(message, dict) and message.get("_claim") == claim_id:
                    self.conn.execute(f"DELETE FROM {self.table} WHERE id = ?", (row_id,))

            self.conn.commit()
            return True, self._claim_row(claim_id)

        if claim["state"] == claims.QUEUED:
            self.conn.execute(
                f"UPDATE {self.claims_table} SET state = ?, canceled_at = ?, cancel_prevstate = ?, "
                "cancel_signal = ?, cancel_started = 0, end_time = COALESCE(end_time, ?), "
                "ended_at = COALESCE(ended_at, ?) WHERE claim_id = ?",
                (
                    claims.CANCELED,
                    now,
                    "pending",
                    str(signal) if signal is not None else None,
                    now,
                    now,
                    claim_id,
                ),
            )
            for row_id, encoded_message in list(self.conn.execute(f"SELECT id, message FROM {self.table}")):
                message = self.decode(encoded_message)
                if isinstance(message, dict) and message.get("_claim") == claim_id:
                    self.conn.execute(f"DELETE FROM {self.table} WHERE id = ?", (row_id,))
            self.conn.commit()
            return True, self._claim_row(claim_id)

        if claim["started_at"] is not None:
            self.conn.execute(
                f"UPDATE {self.claims_table} SET state = ?, cancel_requested_at = COALESCE(cancel_requested_at, ?), "
                "cancel_prevstate = ?, cancel_signal = ?, cancel_started = 1 WHERE claim_id = ?",
                (
                    claims.CANCEL_REQUESTED,
                    now,
                    "running",
                    str(signal) if signal is not None else None,
                    claim_id,
                ),
            )
            self.conn.commit()
            return True, self._claim_row(claim_id)

        if claim["state"] == claims.STARTING:
            # Start was attempted but has no evidence yet.  The launcher's gate will refuse to
            # spawn this claim, so this is a confirmed pre-start cancellation.
            self.conn.execute(
                f"UPDATE {self.claims_table} SET state = ?, canceled_at = ?, cancel_prevstate = ?, "
                "cancel_signal = ?, cancel_started = 0, end_time = COALESCE(end_time, ?), "
                "ended_at = COALESCE(ended_at, ?) WHERE claim_id = ?",
                (
                    claims.CANCELED,
                    now,
                    "pending",
                    str(signal) if signal is not None else None,
                    now,
                    now,
                    claim_id,
                ),
            )
            self.conn.commit()
            return True, self._claim_row(claim_id)

        self.conn.rollback()
        return False, claim

    def mark_uncertain(self, claim_id, error=None):
        self.conn.execute(
            f"UPDATE {self.claims_table} SET state = ?, error = COALESCE(?, error) "
            "WHERE claim_id = ? AND state IN (?, ?, ?) AND started_at IS NULL",
            (claims.UNCERTAIN, error, claim_id, claims.CLAIMED, claims.REQUEUED, claims.STARTING),
        )
        self.conn.commit()

    def _insert_queue_message(self, claim_id, message, priority=0.0):
        if isinstance(message, dict):
            message = dict(message)
            message["_claim"] = claim_id
        self.conn.execute(
            f"INSERT INTO {self.table} (priority, message) VALUES (?, ?)",
            (priority, self.encode(message)),
        )

    def requeue_claim(self, claim_id, message=None):
        """Put a claimed message back in the queue, keeping its claim token.

        Returns ``True`` if the message was requeued.  Claims with start evidence are never
        requeued: an operator must resolve those, because starting the same job again could run
        the crawl twice.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        claim = self._claim_row(claim_id)
        if claim is None or claim["state"] not in (claims.CLAIMED, claims.REQUEUED):
            self.conn.rollback()
            return False

        payload = message if message is not None else claim["message"]
        self._insert_queue_message(claim_id, payload)
        self.conn.execute(
            f"UPDATE {self.claims_table} SET state = ?, message = ? WHERE claim_id = ?",
            (claims.REQUEUED, self.encode(claim["message"]), claim_id),
        )
        self.conn.commit()
        return True

    def remove_queued_claim(self, claim_id):
        """Remove queued copies of a claim, without touching the claim record."""
        removed = 0
        for row_id, encoded_message in list(self.conn.execute(f"SELECT id, message FROM {self.table}")):
            message = self.decode(encoded_message)
            if isinstance(message, dict) and message.get("_claim") == claim_id:
                removed += self.conn.execute(f"DELETE FROM {self.table} WHERE id = ?", (row_id,)).rowcount
        self.conn.commit()
        return removed

    def recover_claims(self, owner=None):
        """Recover claims after a Scrapyd restart.

        -  A claim whose start was never attempted is put back in the queue, with its token.
        -  A claim with start evidence is recorded as finished with its persisted start time.
        -  A claim with a start attempt but no start evidence is marked ``uncertain`` and is not
           dispatched again.

        ``owner`` narrows recovery to this instance's records.  The default owner is stable per
        host, so a restarted process can recover its predecessor's claims without touching another
        live instance's in-flight jobs.
        """
        query = f"SELECT claim_id FROM {self.claims_table} WHERE state IN (?, ?, ?, ?, ?)"
        params = [claims.CLAIMED, claims.REQUEUED, claims.STARTING, claims.STARTED, claims.CANCEL_REQUESTED]
        query += " AND (owner IS NULL OR owner = ?)"
        params.append(owner or "")
        claim_ids = [row[0] for row in self.conn.execute(query, params)]

        requeued = []
        finished = []
        uncertain = []
        for claim_id in claim_ids:
            claim = self._claim_row(claim_id)
            if claim["started_at"] is not None:
                now = datetime.datetime.now()
                self.set_claim_state(
                    claim_id,
                    claims.FINISHED,
                    ended_at=now,
                    end_time=claim.get("end_time") or now,
                )
                finished.append(claim_id)
            elif claim["state"] == claims.REQUEUED and self._queue_has_claim(claim_id):
                # Already requeued before the restart; don't queue it a second time.
                requeued.append(claim_id)
            elif claim["state"] in (claims.CLAIMED, claims.REQUEUED) and claim["starting_at"] is None:
                if self.requeue_claim(claim_id):
                    requeued.append(claim_id)
                else:
                    self.mark_uncertain(claim_id)
                    uncertain.append(claim_id)
            else:
                # We saw an intent to start, but no evidence that a process started.  Starting it
                # again could duplicate the crawl, so it stays for operator confirmation.
                self.mark_uncertain(claim_id)
                uncertain.append(claim_id)

        return {"requeued": requeued, "finished": finished, "uncertain": uncertain}

    def _queue_has_claim(self, claim_id):
        for (encoded_message,) in self.conn.execute(f"SELECT message FROM {self.table}"):
            message = self.decode(encoded_message)
            if isinstance(message, dict) and message.get("_claim") == claim_id:
                return True
        return False

    def remove(self, func):
        deleted = 0
        for _id, message in self.conn.execute(f"SELECT id, message FROM {self.table}"):
            if func(self.decode(message)):
                # If a row vanished, try again.
                if not self.conn.execute(f"DELETE FROM {self.table} WHERE id = ?", (_id,)).rowcount:
                    self.conn.rollback()
                    return self.remove(func)
                deleted += 1

        self.conn.commit()
        return deleted

    def clear(self):
        self.conn.execute(f"DELETE FROM {self.table}")
        self.conn.commit()

    def __iter__(self):
        return (
            (self.decode(message), priority)
            for message, priority in self.conn.execute(
                f"SELECT message, priority FROM {self.table} ORDER BY priority DESC"
            )
        )


class SqliteFinishedJobs(SqliteMixin):
    """
    SQLite finished jobs.

    .. versionadded:: 1.3.0
       Job storage was previously in-memory only.
    """

    def __init__(self, database=None, table="finished_jobs"):
        super().__init__(database, table)

        self.conn.execute(
            f"CREATE TABLE IF NOT EXISTS {table} "
            "(id integer PRIMARY KEY, project text, spider text, job text, start_time datetime, end_time datetime)"
        )

    def add(self, job):
        self.conn.execute(
            f"INSERT INTO {self.table} (project, spider, job, start_time, end_time) VALUES (?, ?, ?, ?, ?)",
            (job.project, job.spider, job.job, job.start_time, job.end_time),
        )
        self.conn.commit()

    def clear(self, finished_to_keep=None):
        where = ""
        if finished_to_keep:
            limit = len(self) - finished_to_keep
            if limit <= 0:
                return  # nothing to delete
            where = f"WHERE id <= (SELECT max(id) FROM (SELECT id FROM {self.table} ORDER BY end_time LIMIT {limit}))"

        self.conn.execute(f"DELETE FROM {self.table} {where}")
        self.conn.commit()

    def __iter__(self):
        return (
            (
                project,
                spider,
                job,
                datetime.datetime.strptime(start_time, "%Y-%m-%d %H:%M:%S.%f"),
                datetime.datetime.strptime(end_time, "%Y-%m-%d %H:%M:%S.%f"),
            )
            for project, spider, job, start_time, end_time in self.conn.execute(
                f"SELECT project, spider, job, start_time, end_time FROM {self.table} ORDER BY end_time DESC"
            )
        )
