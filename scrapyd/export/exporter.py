"""
Retention-aware export of finished Scrapyd jobs from the SQLite job storage.

The original storage prunes rows by insertion id (an ever-rising water mark). A job that finished early but is
inserted late is then mistaken for a new job, and a not-yet-exported row can be swept away with it. This module
prunes by what actually happened instead: the rows with the latest ``end_time`` are retained (ties broken by
insertion order), and every other row is deleted only once:

- its exact content has been acknowledged by an exporter, and
- no exporter still holds a read lease (a "ticket") on it.

Exporters first :meth:`FinishedJobExporter.claim` a ticket, which pins an occurrence (row) and the content version
present at claim time. The ticket stays readable across database close/reopen. Late corrections -- the same job id
or even the same end time appearing again -- are read alongside the pinned content; an acknowledgement that arrives
late for an old content version never makes the corrected, currently registered version deletable.

A cleanup is first planned with :meth:`~FinishedJobExporter.plan_cleanup` without touching the data, and applied
with :meth:`~FinishedJobExporter.commit_cleanup`, which re-evaluates retention, acknowledgement and ticket state
against the database as it is at commit time. Replaying the same cleanup ticket is idempotent: rows it already
deleted are reported as such and never resurrected.
"""

import uuid
from datetime import datetime

from scrapyd.sqlite import SqliteFinishedJobs, convert_datetime


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")


class ExporterError(Exception):
    """Raised when a ticket or acknowledgement cannot be honored."""


class FinishedJobExporter:
    """
    Retention-aware exporter for the finished-jobs SQLite database.

    The underlying :class:`~scrapyd.sqlite.SqliteFinishedJobs` schema is left untouched. Export state (tickets,
    acknowledgements and the content version each one pins, plus cleanup tickets) lives in side tables in the same
    database file, so that it survives a close/reopen and so that several exporters can work concurrently with
    their own tickets.
    """

    def __init__(self, database, table="finished_jobs"):
        self.table = table
        self.jobs = SqliteFinishedJobs(database, table)
        self.database = self.jobs.database
        self.conn = self.jobs.conn
        self._create_tables()

    def _create_tables(self):
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS export_tickets "
            "(ticket_id text PRIMARY KEY, exporter text NOT NULL, row_id integer NOT NULL, "
            "version text NOT NULL, claimed_at text NOT NULL, closed_at text)"
        )
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS export_acks "
            "(exporter text NOT NULL, row_id integer NOT NULL, version text NOT NULL, acked_at text NOT NULL, "
            "PRIMARY KEY (exporter, row_id, version))"
        )
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS export_cleanups "
            "(cleanup_id text PRIMARY KEY, keep integer NOT NULL, planned blob NOT NULL, "
            "created_at text NOT NULL, committed_at text)"
        )
        self.conn.commit()

    @classmethod
    def from_storage(cls, storage):
        """Wrap an existing :class:`~scrapyd.jobstorage.SqliteJobStorage`'s finished-jobs table."""
        return cls(storage.jobs.database, storage.jobs.table)

    def close(self):
        self.conn.close()

    def reopen(self):
        """Close and reopen the database; claimed-but-unacknowledged tickets remain readable afterwards."""
        self.conn.close()
        self.jobs = SqliteFinishedJobs(self.database, self.table)
        self.conn = self.jobs.conn
        self._create_tables()
        return self

    def _row(self, row_id):
        return self.conn.execute(
            f"SELECT id, project, spider, job, start_time, end_time FROM {self.table} WHERE id = ?",
            (row_id,),
        ).fetchone()

    def _version(self, row):
        # A content digest of the row's own fields (the occurrence id is excluded: a late re-insertion gets a new
        # id, but may carry identical content).
        project, spider, job, start_time, end_time = row[1], row[2], row[3], row[4], row[5]
        return f"{project}\x1f{spider}\x1f{job}\x1f{start_time}\x1f{end_time}"

    def _as_datetime(self, value):
        if isinstance(value, datetime):
            return value
        if isinstance(value, bytes):
            return convert_datetime(value)
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S.%f")

    def _decode(self, row):
        return {
            "id": row[0],
            "project": row[1],
            "spider": row[2],
            "job": row[3],
            "start_time": self._as_datetime(row[4]),
            "end_time": self._as_datetime(row[5]),
            "version": self._version(row),
        }

    def list_rows(self):
        """Return all rows, newest completion first; ties are broken by insertion order (oldest id first)."""
        rows = self.conn.execute(
            f"SELECT id, project, spider, job, start_time, end_time FROM {self.table} ORDER BY end_time DESC, id ASC"
        ).fetchall()
        return [self._decode(row) for row in rows]

    def retained_ids(self, keep):
        """
        Return the ids of the rows retained by the real-occurrence rule.

        The ``keep`` rows with the latest ``end_time`` are kept; rows sharing an end time are ranked by insertion
        order, so the rule is total and stable even when several jobs finish at the same instant.
        """
        if keep < 0:
            raise ValueError("keep must be non-negative")
        return [
            row[0]
            for row in self.conn.execute(
                f"SELECT id FROM {self.table} ORDER BY end_time DESC, id ASC LIMIT ?",
                (keep,),
            ).fetchall()
        ]

    def claim(self, exporter, row_id):
        """
        Issue a read ticket to ``exporter`` for one occurrence (``row_id``) and its current content version.

        The ticket can be replayed after the database is reopened. Re-claiming while the exporter still holds an
        open ticket for the row returns that same ticket. A claim on a missing row raises :class:`ExporterError`;
        the caller may retry once the late job has been inserted.
        """
        row = self._row(row_id)
        if row is None:
            raise ExporterError(f"no finished job row with id={row_id}")
        version = self._version(row)
        existing = self.conn.execute(
            "SELECT ticket_id FROM export_tickets WHERE exporter = ? AND row_id = ? AND closed_at IS NULL",
            (exporter, row_id),
        ).fetchone()
        if existing:
            ticket_id = existing[0]
        else:
            ticket_id = uuid.uuid4().hex
            self.conn.execute(
                "INSERT INTO export_tickets (ticket_id, exporter, row_id, version, claimed_at, closed_at) "
                "VALUES (?, ?, ?, ?, ?, NULL)",
                (ticket_id, exporter, row_id, version, _now()),
            )
            self.conn.commit()
        return self.read_ticket(ticket_id)

    def read_ticket(self, ticket_id):
        """
        Replay a ticket: return the pinned occurrence and the content readable under it.

        The pinned row is returned (while it exists) with the version fixed at claim time, alongside the currently
        registered version -- so a late correction can be read without invalidating the ticket. Rows sharing the
        job id or the end time with the pinned occurrence are included as well, since either may be a late-arriving
        correction that appeared after the ticket was issued.
        """
        ticket = self.conn.execute(
            "SELECT ticket_id, exporter, row_id, version, closed_at FROM export_tickets WHERE ticket_id = ?",
            (ticket_id,),
        ).fetchone()
        if ticket is None:
            raise ExporterError(f"unknown ticket {ticket_id}")
        _, exporter, row_id, pinned_version, closed_at = ticket
        pinned = self._row(row_id)

        related = []
        if pinned is not None:
            _, _, _, job, _, end_time = pinned
            related = [
                self._decode(row)
                for row in self.conn.execute(
                    f"SELECT id, project, spider, job, start_time, end_time FROM {self.table} "
                    "WHERE job = ? OR end_time = ? ORDER BY end_time DESC, id ASC",
                    (job, end_time),
                ).fetchall()
            ]
        return {
            "ticket_id": ticket_id,
            "exporter": exporter,
            "row_id": row_id,
            "pinned_version": pinned_version,
            "current_version": self._version(pinned) if pinned is not None else None,
            "closed": closed_at is not None,
            "pinned": self._decode(pinned) if pinned is not None else None,
            "related": related,
        }

    def acknowledge(self, exporter, row_id, version):
        """
        Record that ``exporter`` has confirmed the exact ``version`` of occurrence ``row_id``.

        An acknowledgement only ever covers the content named by ``version``. If that occurrence has since been
        corrected in place (a different current version), the old acknowledgement is kept on record but does not
        make the current version deletable.
        """
        self.conn.execute(
            "INSERT OR IGNORE INTO export_acks (exporter, row_id, version, acked_at) VALUES (?, ?, ?, ?)",
            (exporter, row_id, version, _now()),
        )
        self.conn.commit()

    def acknowledge_ticket(self, ticket_id, version=None):
        """
        Acknowledge the content pinned by a ticket and close the ticket (the read credential is now honored).

        By default the pinned version is acknowledged; an explicit ``version`` may be given instead, for example
        when the exporter confirmed the corrected current version after reconciling late rows.
        """
        ticket = self.read_ticket(ticket_id)
        acknowledged_version = version or ticket["pinned_version"]
        if ticket["pinned"] is None:
            raise ExporterError(f"ticket {ticket_id} pins a row that no longer exists")
        self.acknowledge(ticket["exporter"], ticket["row_id"], acknowledged_version)
        self.release(ticket_id)
        return self.read_ticket(ticket_id)

    def release(self, ticket_id):
        """Close a ticket once the exporter is done reading it, freeing the occurrence for cleanup."""
        self.conn.execute(
            "UPDATE export_tickets SET closed_at = ? WHERE ticket_id = ? AND closed_at IS NULL",
            (_now(), ticket_id),
        )
        self.conn.commit()

    def open_ticket_ids(self, row_id):
        return [
            row[0]
            for row in self.conn.execute(
                "SELECT ticket_id FROM export_tickets WHERE row_id = ? AND closed_at IS NULL",
                (row_id,),
            ).fetchall()
        ]

    def _acknowledged_version(self, row_id, version):
        # A row is content-confirmed only if an acknowledgement covers the exact version still registered.
        return (
            self.conn.execute(
                "SELECT 1 FROM export_acks WHERE row_id = ? AND version = ? LIMIT 1",
                (row_id, version),
            ).fetchone()
            is not None
        )

    def cleanup_candidates(self, keep):
        """
        Evaluate the cleanup without changing any data.

        Each row outside the retained set is classified with the reasons it cannot yet be deleted. A row is
        deletable only when its current content is acknowledged and no open ticket is held against it.
        """
        retained = set(self.retained_ids(keep))
        candidates = []
        for row in self.conn.execute(
            f"SELECT id, project, spider, job, start_time, end_time FROM {self.table} ORDER BY id ASC"
        ).fetchall():
            row_id = row[0]
            if row_id in retained:
                continue
            version = self._version(row)
            open_tickets = self.open_ticket_ids(row_id)
            reasons = []
            if not self._acknowledged_version(row_id, version):
                reasons.append("unacknowledged current content")
            if open_tickets:
                reasons.append("open read ticket")
            candidates.append(
                {
                    "row_id": row_id,
                    "version": version,
                    "deletable": not reasons,
                    "reasons": reasons,
                    "open_tickets": open_tickets,
                }
            )
        return candidates

    def preview_cleanup(self, keep):
        """Return the ids that a cleanup would delete right now, without deleting anything."""
        return [candidate["row_id"] for candidate in self.cleanup_candidates(keep) if candidate["deletable"]]

    def plan_cleanup(self, keep):
        """
        Issue a cleanup ticket from a preview.

        The ticket pins the retention size ``keep`` and the rows planned at preview time. Nothing is deleted. The
        same ticket is later passed to :meth:`commit_cleanup`, which re-validates every planned row against the
        retention, acknowledgement and ticket state then current.
        """
        candidates = self.cleanup_candidates(keep)
        planned = [candidate["row_id"] for candidate in candidates if candidate["deletable"]]
        cleanup_id = uuid.uuid4().hex
        self.conn.execute(
            "INSERT INTO export_cleanups (cleanup_id, keep, planned, created_at, committed_at) "
            "VALUES (?, ?, ?, ?, NULL)",
            (cleanup_id, keep, self.jobs.encode(planned), _now()),
        )
        self.conn.commit()
        return {
            "cleanup_id": cleanup_id,
            "keep": keep,
            "planned": planned,
            "held_back": [
                {"row_id": candidate["row_id"], "reasons": candidate["reasons"]}
                for candidate in candidates
                if not candidate["deletable"]
            ],
        }

    def _load_cleanup(self, cleanup_id):
        row = self.conn.execute(
            "SELECT cleanup_id, keep, planned, committed_at FROM export_cleanups WHERE cleanup_id = ?",
            (cleanup_id,),
        ).fetchone()
        if row is None:
            raise ExporterError(f"unknown cleanup ticket {cleanup_id}")
        return row[0], row[1], self.jobs.decode(row[2]), row[3]

    def commit_cleanup(self, cleanup_id):
        """
        Apply a cleanup ticket, re-evaluating eligibility at commit time.

        Only rows named by the preview ticket can be deleted, and only if they still satisfy the then-current
        retention, acknowledgement and ticket rules. Rows blocked in the meantime are returned with their reasons,
        and rows already deleted by an earlier replay are reported instead of resurrected. Eligible rows that
        appeared after planning are left for a new cleanup ticket.
        """
        _, keep, planned, committed_at = self._load_cleanup(cleanup_id)
        live = {candidate["row_id"]: candidate for candidate in self.cleanup_candidates(keep)}

        deleted = []
        already_deleted = []
        held_back = []
        for row_id in planned:
            candidate = live.get(row_id)
            if candidate is None:
                if self._row(row_id) is None:
                    already_deleted.append(row_id)
                else:
                    held_back.append({"row_id": row_id, "reasons": ["now retained by current retention rule"]})
            elif candidate["deletable"]:
                deleted.append(row_id)
            else:
                held_back.append({"row_id": row_id, "reasons": candidate["reasons"]})

        for row_id in deleted:
            self.conn.execute(f"DELETE FROM {self.table} WHERE id = ?", (row_id,))
            self.conn.execute("DELETE FROM export_tickets WHERE row_id = ?", (row_id,))
            self.conn.execute("DELETE FROM export_acks WHERE row_id = ?", (row_id,))
        self.conn.execute(
            "UPDATE export_cleanups SET committed_at = ? WHERE cleanup_id = ?",
            (_now(), cleanup_id),
        )
        self.conn.commit()

        planned_set = set(planned)
        return {
            "cleanup_id": cleanup_id,
            "deleted": deleted,
            "already_deleted": already_deleted,
            "held_back": held_back,
            "retained": self.retained_ids(keep),
            "eligible_not_planned": [row_id for row_id in self.preview_cleanup(keep) if row_id not in planned_set],
            "replayed": committed_at is not None,
        }
