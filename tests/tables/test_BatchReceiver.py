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

import random
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pygrametl
from pygrametl import ConnectionWrapper
from pygrametl.batchreceive import (
    BatchAccumulatingReceiver,
    SqlStatementCounter,
)
from pygrametl.tables import AccumulatingSnapshotFactTable

FACT = "arrival_fact"
AUDIT_FIELDS = ["unload", "inspect", "status", "lag"]
JOURNAL = ("batch_receipt_event", "batch_audit_checkpoint")


def lag_expander(row, namemapping, updated):
    def col(name):
        return row[namemapping.get(name) or name]

    unload = col("unload")
    inspect = col("inspect")
    status = col("status")
    if status in ("CANCELLED", "VOID") or unload is None or inspect is None:
        row["lag"] = None
    else:
        row["lag"] = inspect - unload


class World(object):
    """A file-backed SQLite world with traced writer connection."""

    def __init__(self, directory, tag="w", ignore_measures=False,
                 seed=("A1",), expander=lag_expander, counter=None):
        self.path = Path(directory) / ("%s.sqlite3" % tag)
        self.counter = counter or SqlStatementCounter(FACT, JOURNAL)
        self.conn = sqlite3.connect(str(self.path))
        self.counter.attach(self.conn, "writer")
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS %s ("
            "arrival_id TEXT NOT NULL PRIMARY KEY, "
            "unload INTEGER, inspect INTEGER, status TEXT, lag INTEGER)"
            % FACT
        )
        for key in seed:
            self.conn.execute(
                "INSERT INTO %s (arrival_id, unload, inspect, status, lag) "
                "VALUES (?, NULL, NULL, NULL, NULL)" % FACT,
                (key,),
            )
        self.conn.commit()
        self.seed_writes = self.counter.fact_write_count
        self.old_default = pygrametl._defaulttargetconnection
        self.wrapper = ConnectionWrapper(self.conn)
        self.table = AccumulatingSnapshotFactTable(
            name=FACT,
            keyrefs=["arrival_id"],
            otherrefs=["status"],
            measures=["unload", "inspect", "lag"],
            ignorenonerefs=True,
            ignorenonemeasures=ignore_measures,
            factexpander=expander,
            targetconnection=self.wrapper,
        )
        self.recv = BatchAccumulatingReceiver(
            self.table, dbpath=str(self.path), counter=self.counter
        )

    def raw_read(self, fields=AUDIT_FIELDS, key="A1"):
        conn = sqlite3.connect(str(self.path))
        try:
            cur = conn.execute(
                "SELECT %s FROM %s WHERE arrival_id = ?"
                % (", ".join(fields), FACT),
                (key,),
            )
            names = [d[0] for d in cur.description]
            value = cur.fetchone()
            return dict(zip(names, value)) if value else None
        finally:
            conn.close()

    def close(self):
        try:
            self.wrapper.close()
        except Exception:
            pass
        pygrametl._defaulttargetconnection = self.old_default


class BatchReceiveScenarioTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def world(self, **kwargs):
        return World(self.dir, **kwargs)

    # ------------------------------------------------------------------
    # The exact scenario from the task statement
    # ------------------------------------------------------------------

    def test_main_scenario_observations_and_write_counts(self):
        world = self.world(tag="main", ignore_measures=False)
        try:
            recv = world.recv
            counter = world.counter

            recv.receive("JS-001", {"arrival_id": "A1", "unload": 10})
            recv.receive("JS-002", {"arrival_id": "A1", "inspect": 13})
            normal = recv.normal_readback({"arrival_id": "A1"})
            self.assertEqual(normal["lag"], 3)
            # The normal readback is buffer-only: only the seed INSERT exists.
            self.assertEqual(counter.fact_write_count, world.seed_writes)

            recv.receive("JS-003", {"arrival_id": "A1", "unload": 11})
            buffered = recv.normal_readback({"arrival_id": "A1"})
            self.assertEqual((buffered["unload"], buffered["inspect"],
                              buffered["lag"]), (11, 13, 2))

            audit1 = recv.external_audit("AUDIT-1", AUDIT_FIELDS)
            self.assertEqual(audit1.audit_row["lag"], 2)
            self.assertEqual(audit1.audit_row["inspect"], 13)
            self.assertEqual(
                audit1.flushes,
                [({"arrival_id": "A1"}, ["inspect", "lag", "unload"])],
            )
            self.assertEqual(
                counter.fact_write_count - world.seed_writes, 1
            )
            update_sql = [
                record[3] for record in counter.fact_write_records()
                if record[1] == "fact_update"
            ][-1]
            self.assertRegex(
                update_sql,
                r"^UPDATE arrival_fact SET .+ WHERE arrival_id\s*=",
            )
            for column in ("unload", "inspect", "lag"):
                self.assertIn(column, update_sql.split("WHERE")[0])

            # Explicit None clears inspection because ignore is off.
            clear = recv.receive(
                "JS-004", {"arrival_id": "A1", "inspect": None}
            )
            self.assertIsNone(clear.observation["inspect"])
            self.assertIsNone(clear.observation["lag"])
            n2 = recv.normal_readback({"arrival_id": "A1"})
            self.assertIsNone(n2["lag"])

            duplicate = recv.receive(
                "JS-004", {"arrival_id": "A1", "inspect": None}
            )
            self.assertTrue(duplicate.duplicate)

            audit2 = recv.external_audit("AUDIT-2", AUDIT_FIELDS)
            self.assertIsNone(audit2.audit_row["inspect"])
            self.assertIsNone(audit2.audit_row["lag"])
            self.assertEqual(
                counter.fact_write_count - world.seed_writes, 2
            )
            self.assertEqual(world.raw_read(),
                             {"unload": 11, "inspect": None,
                              "status": None, "lag": None})
        finally:
            world.close()

    def test_first_normal_readback_as_external_costs_extra_write(self):
        world = self.world(tag="variant", ignore_measures=False)
        try:
            recv = world.recv
            counter = world.counter
            recv.receive("JS-001", {"arrival_id": "A1", "unload": 10})
            recv.receive("JS-002", {"arrival_id": "A1", "inspect": 13})

            first = recv.external_audit("AUDIT-0", AUDIT_FIELDS)
            # The replaced first slip must report the then-current truth (3),
            # not the final state (NULL).
            self.assertEqual(first.audit_row["lag"], 3)
            self.assertEqual(counter.fact_write_count - world.seed_writes, 1)

            recv.receive("JS-003", {"arrival_id": "A1", "unload": 11})
            audit1 = recv.external_audit("AUDIT-1", AUDIT_FIELDS)
            self.assertEqual(audit1.audit_row["lag"], 2)

            recv.receive("JS-004", {"arrival_id": "A1", "inspect": None})
            recv.receive("JS-004", {"arrival_id": "A1", "inspect": None})
            audit2 = recv.external_audit("AUDIT-2", AUDIT_FIELDS)
            self.assertIsNone(audit2.audit_row["lag"])

            # Three external boundaries -> three coalesced fact writes, i.e.
            # exactly one more than the main timeline's two.
            self.assertEqual(
                counter.fact_write_count - world.seed_writes, 3
            )
            lags = [
                outcome.audit_row["lag"]
                for outcome in (first, audit1, audit2)
            ]
            self.assertEqual(lags, [3, 2, None])
        finally:
            world.close()

    def test_ignore_on_keeps_old_value_for_explicit_none(self):
        world = self.world(tag="ignore_on", ignore_measures=True)
        try:
            recv = world.recv
            counter = world.counter
            recv.receive("JS-001", {"arrival_id": "A1", "unload": 10})
            recv.receive("JS-002", {"arrival_id": "A1", "inspect": 13})
            recv.normal_readback({"arrival_id": "A1"})
            recv.receive("JS-003", {"arrival_id": "A1", "unload": 11})
            audit1 = recv.external_audit("AUDIT-1", AUDIT_FIELDS)
            self.assertEqual(audit1.audit_row["lag"], 2)

            cleared = recv.receive(
                "JS-004", {"arrival_id": "A1", "inspect": None}
            )
            self.assertEqual(cleared.observation["inspect"], 13)
            self.assertEqual(cleared.observation["lag"], 2)

            audit2 = recv.external_audit("AUDIT-2", AUDIT_FIELDS)
            self.assertEqual(audit2.flushes, [])
            self.assertEqual(audit2.audit_row["inspect"], 13)
            self.assertEqual(audit2.audit_row["lag"], 2)
            # No change at the second boundary -> no fact write.
            self.assertEqual(
                counter.fact_write_count - world.seed_writes, 1
            )
        finally:
            world.close()

    def test_namemapping_uses_effective_destination_columns(self):
        world = self.world(tag="mapping", ignore_measures=True)
        try:
            recv = world.recv
            mapping = {"arrival_id": "aid", "unload": "xh", "inspect": "jy"}
            recv.receive("NM-001", {"aid": "A1", "xh": 10}, mapping)
            recv.receive("NM-002", {"aid": "A1", "jy": 13}, mapping)
            readback = recv.normal_readback({"aid": "A1"},
                                            {"arrival_id": "aid"})
            self.assertEqual(readback["lag"], 3)
            recv.receive("NM-003", {"aid": "A1", "xh": 11}, mapping)
            audit = recv.external_audit("AUDIT-MAP", AUDIT_FIELDS)
            self.assertEqual(
                audit.audit_row,
                {"unload": 11, "inspect": 13, "status": None, "lag": 2},
            )
            update_sql = [
                record[3] for record in world.counter.fact_write_records()
                if record[1] == "fact_update"
            ][-1]
            self.assertIn("unload", update_sql)
            self.assertIn("inspect", update_sql)
            self.assertIn("lag", update_sql)
            self.assertNotIn("xh", update_sql)
            self.assertNotIn("jy", update_sql)
        finally:
            world.close()

    def test_external_audit_reads_committed_state_from_other_connection(self):
        world = self.world(tag="audit_conn")
        try:
            recv = world.recv
            path = str(world.path)
            # A reader connection opened before any flush sees the seed.
            reader = sqlite3.connect(path)
            try:
                def reader_lag():
                    cur = reader.execute(
                        "SELECT lag FROM %s WHERE arrival_id='A1'" % FACT
                    )
                    return cur.fetchone()[0]

                self.assertIsNone(reader_lag())
                recv.receive("JS-001", {"arrival_id": "A1", "unload": 10})
                recv.receive("JS-002", {"arrival_id": "A1", "inspect": 13})
                # Buffer-only normal readback must not persist anything.
                self.assertEqual(recv.normal_readback(
                    {"arrival_id": "A1"})["lag"], 3)
                self.assertIsNone(reader_lag())

                with mock.patch("pygrametl.batchreceive.sqlite3.connect",
                                wraps=sqlite3.connect) as patched_connect:
                    audit = recv.external_audit("AUDIT-1", ["lag"])
                self.assertEqual(audit.audit_row["lag"], 3)
                # The audit opened a fresh connection via the module's
                # sqlite3.connect (distinct from the traced writer conn).
                audit_connect_calls = [
                    call for call in patched_connect.call_args_list
                    if call.args and str(call.args[0]) == path
                ]
                self.assertTrue(audit_connect_calls)
                # The pre-existing other connection now sees the commit.
                self.assertEqual(reader_lag(), 3)
                audit_selects = [
                    record for record in world.counter.records
                    if record[0] == "audit" and record[1] == "fact_select"
                ]
                self.assertTrue(audit_selects)
            finally:
                reader.close()
        finally:
            world.close()

    # ------------------------------------------------------------------
    # Durability / restart
    # ------------------------------------------------------------------

    def test_reopen_after_committed_audit_does_not_rewrite_history(self):
        path = Path(self.dir) / "crash.sqlite3"
        counter = SqlStatementCounter(FACT, JOURNAL)

        world_a = World(self.dir, tag="crash", ignore_measures=False,
                        counter=counter)
        self.assertEqual(str(world_a.path), str(path))
        ra = world_a.recv
        ra.receive("JS-001", {"arrival_id": "A1", "unload": 10})
        ra.receive("JS-002", {"arrival_id": "A1", "inspect": 13})
        ra.normal_readback({"arrival_id": "A1"})
        ra.receive("JS-003", {"arrival_id": "A1", "unload": 11})
        audit1 = ra.external_audit("AUDIT-1", AUDIT_FIELDS)
        self.assertEqual(audit1.audit_row["lag"], 2)
        world_a.close()  # interruption after the committed audit

        # Reopen with brand-new connections and receiver.
        world_b = World(self.dir, tag="crash", ignore_measures=False,
                        seed=(), counter=counter)
        rb = world_b.recv
        self.assertEqual(rb.checkpoints, ["AUDIT-1"])
        self.assertTrue({"JS-001", "JS-002", "JS-003"}
                        <= rb._known_receipts)

        snapshot = counter.snapshot()
        for no, row in (
            ("JS-001", {"arrival_id": "A1", "unload": 10}),
            ("JS-002", {"arrival_id": "A1", "inspect": 13}),
            ("JS-003", {"arrival_id": "A1", "unload": 11}),
        ):
            outcome = rb.receive(no, row)
            self.assertTrue(outcome.duplicate)
        self.assertEqual(counter.fact_write_delta(snapshot), 0)

        resume = rb.external_audit("AUDIT-RESUME", AUDIT_FIELDS)
        self.assertEqual(resume.flushes, [])
        self.assertEqual(resume.audit_row["lag"], 2)
        self.assertEqual(counter.fact_write_delta(snapshot), 0)

        snap2 = counter.snapshot()
        rb.receive("JS-004", {"arrival_id": "A1", "inspect": None})
        self.assertIsNone(rb.normal_readback(
            {"arrival_id": "A1"})["lag"])
        rb.receive("JS-004", {"arrival_id": "A1", "inspect": None})
        audit2 = rb.external_audit("AUDIT-2", AUDIT_FIELDS)
        self.assertEqual(len(audit2.flushes), 1)
        self.assertIsNone(audit2.audit_row["lag"])
        self.assertEqual(counter.fact_write_delta(snap2), 1)
        self.assertEqual(world_b.raw_read(),
                         {"unload": 11, "inspect": None,
                          "status": None, "lag": None})
        world_b.close()

    # ------------------------------------------------------------------
    # Equivalence with ordered direct ensure (randomized)
    # ------------------------------------------------------------------

    def test_random_sequence_matches_direct_ensure(self):
        for ignore_measures in (False, True):
            with self.subTest(ignore_measures=ignore_measures):
                self._random_equivalence_round(ignore_measures)

    def _random_equivalence_round(self, ignore_measures):
        rng = random.Random(20261205 + int(ignore_measures))
        batch = self.world(tag="rand_batch_%s" % ignore_measures,
                           ignore_measures=ignore_measures,
                           seed=("K1", "K2"))
        ref_path = Path(self.dir) / ("rand_ref_%s.sqlite3" % ignore_measures)
        ref_counter = SqlStatementCounter(FACT, JOURNAL)
        ref_conn = sqlite3.connect(str(ref_path))
        ref_counter.attach(ref_conn, "writer-ref")
        ref_conn.execute(
            "CREATE TABLE %s (arrival_id TEXT NOT NULL PRIMARY KEY, "
            "unload INTEGER, inspect INTEGER, status TEXT, lag INTEGER)"
            % FACT
        )
        for key in ("K1", "K2"):
            ref_conn.execute(
                "INSERT INTO %s VALUES (?, NULL, NULL, NULL, NULL)" % FACT,
                (key,),
            )
        ref_conn.commit()
        old_default = pygrametl._defaulttargetconnection
        ref_wrapper = ConnectionWrapper(ref_conn)
        ref_table = AccumulatingSnapshotFactTable(
            name=FACT, keyrefs=["arrival_id"], otherrefs=["status"],
            measures=["unload", "inspect", "lag"],
            ignorenonerefs=True,
            ignorenonemeasures=ignore_measures,
            factexpander=lag_expander,
            targetconnection=ref_wrapper,
        )

        try:
            events = []
            columns = ("status", "unload", "inspect")
            values = {
                "status": [None, "OPEN", "DONE", "CANCEL"],
                "unload": [None, 1, 2, 5, 8, 13],
                "inspect": [None, 1, 3, 7, 13, 21],
            }
            previous = None
            for i in range(70):
                if previous is not None and rng.random() < 0.08:
                    # Exact redelivery of the previous receipt (same 收件号
                    # and payload): batch dedups it, direct ensure no-ops.
                    events.append(previous)
                    continue
                key = rng.choice(("K1", "K2"))
                mapping = {}
                row = {"arrival_id": key}
                mode = rng.randrange(3)
                for col in columns:
                    if rng.random() < 0.6:
                        value = rng.choice(values[col])
                        if mode == 1:
                            mapping[col] = "src_" + col
                            row["src_" + col] = value
                        elif mode == 2 and rng.random() < 0.5:
                            mapping[col] = "src_" + col
                            row["src_" + col] = value
                        else:
                            row[col] = value
                if mode == 1:
                    mapping["arrival_id"] = "src_arrival_id"
                    row["src_arrival_id"] = key
                    del row["arrival_id"]
                event = ("R%04d" % i, key, row, mapping)
                events.append(event)
                previous = event

            checkpoint_indexes = {i for i in range(11, len(events), 12)}
            batch_obs_at_checkpoints = []
            for i, (no, key, row, mapping) in enumerate(events):
                batch.recv.receive(no, row, mapping)
                ref_table.ensure(row, mapping)
                ref_wrapper.commit()
                if i in checkpoint_indexes:
                    outcome = batch.recv.external_audit(
                        "CP-%03d" % i,
                        ["arrival_id", "unload", "inspect", "status", "lag"],
                    )
                    rows = outcome.audit_row
                    if isinstance(rows, dict):
                        rows = [rows]
                    batch_obs_at_checkpoints.append(
                        {r["arrival_id"]: r for r in rows}
                    )
                    ref_rows = {}
                    reader = sqlite3.connect(str(ref_path))
                    try:
                        cur = reader.execute(
                            "SELECT arrival_id, unload, inspect, status, lag "
                            "FROM %s" % FACT
                        )
                        names = [d[0] for d in cur.description]
                        for values_row in cur.fetchall():
                            d = dict(zip(names, values_row))
                            ref_rows[d["arrival_id"]] = d
                    finally:
                        reader.close()
                    for key_id, batch_row in batch_obs_at_checkpoints[-1].items():
                        self.assertEqual(
                            {k: batch_row[k] for k in AUDIT_FIELDS},
                            {k: ref_rows[key_id][k] for k in AUDIT_FIELDS},
                            msg="checkpoint %d key %s mismatch" % (i, key_id),
                        )

            final_audit = batch.recv.external_audit(
                "CP-END", ["arrival_id", "unload", "inspect", "status", "lag"]
            )
            batch_rows = final_audit.audit_row
            if isinstance(batch_rows, dict):
                batch_rows = [batch_rows]
            batch_final = {r["arrival_id"]: r for r in batch_rows}
            reader = sqlite3.connect(str(ref_path))
            try:
                cur = reader.execute(
                    "SELECT arrival_id, unload, inspect, status, lag "
                    "FROM %s ORDER BY arrival_id" % FACT
                )
                names = [d[0] for d in cur.description]
                ref_final = {
                    d["arrival_id"]: d
                    for d in (dict(zip(names, row)) for row in cur.fetchall())
                }
            finally:
                reader.close()
            self.assertEqual(set(batch_final), set(ref_final))
            for key_id in ref_final:
                for col in ALL_COLUMNS:
                    self.assertEqual(
                        batch_final[key_id][col], ref_final[key_id][col],
                        msg="final mismatch key=%s col=%s" % (key_id, col),
                    )

            batch_writes = (batch.counter.fact_write_count
                            - batch.seed_writes)
            ref_writes = ref_counter.fact_write_count - 2  # two seed rows
            self.assertLessEqual(batch_writes, ref_writes)
            self.assertGreaterEqual(batch_writes, 1)
        finally:
            try:
                ref_wrapper.close()
            except Exception:
                pass
            pygrametl._defaulttargetconnection = old_default
            batch.close()

    def test_empty_table_first_flush_is_insert(self):
        world = self.world(tag="empty", seed=())
        try:
            recv = world.recv
            recv.receive("R1", {"arrival_id": "NEW", "unload": 7})
            outcome = recv.external_audit("CP1", AUDIT_FIELDS)
            self.assertEqual(outcome.audit_row["unload"], 7)
            inserts = [r for r in world.counter.fact_write_records()
                       if r[1] == "fact_insert"]
            self.assertEqual(len(inserts), 1)
            self.assertTrue(inserts[0][3].startswith("INSERT INTO arrival_fact"))
            self.assertEqual(world.raw_read(key="NEW")["unload"], 7)
        finally:
            world.close()

    # ------------------------------------------------------------------
    # Library robustness and instrumentation
    # ------------------------------------------------------------------

    def test_direct_ensure_sparse_duplicate_after_clear_does_not_raise(self):
        # Regression: after an expander recomputes an empty difference set,
        # ensure must not emit "UPDATE t SET  WHERE ...".
        world = self.world(tag="guard", ignore_measures=False, seed=("A1",))
        try:
            table = world.table
            counter = world.counter
            table.ensure({"arrival_id": "A1", "unload": 10})
            world.wrapper.commit()
            table.ensure({"arrival_id": "A1", "inspect": 13})
            world.wrapper.commit()
            table.ensure({"arrival_id": "A1", "unload": 11})
            world.wrapper.commit()
            table.ensure({"arrival_id": "A1", "inspect": None})
            world.wrapper.commit()
            writes_before = counter.fact_write_count
            # Sparse duplicate of the clearing receipt.
            table.ensure({"arrival_id": "A1", "inspect": None})
            world.wrapper.commit()
            self.assertEqual(counter.fact_write_count, writes_before)
            self.assertEqual(world.raw_read(),
                             {"unload": 11, "inspect": None,
                              "status": None, "lag": None})
        finally:
            world.close()

    def test_counter_classifies_statements(self):
        counter = SqlStatementCounter(FACT, JOURNAL)
        conn = sqlite3.connect(":memory:")
        counter.attach(conn, "test")
        try:
            conn.execute("CREATE TABLE arrival_fact (arrival_id TEXT PRIMARY KEY)")
            conn.execute("INSERT INTO arrival_fact (arrival_id) VALUES (?)",
                         ("A1",))
            conn.execute("UPDATE arrival_fact SET arrival_id = ? WHERE arrival_id = ?",
                         ("A1", "A1"))
            conn.execute("SELECT arrival_id FROM arrival_fact")
            conn.execute("CREATE TABLE batch_receipt_event (receipt_no TEXT)")
            conn.execute("INSERT INTO batch_receipt_event (receipt_no) VALUES (?)",
                         ("R1",))
            self.assertEqual(counter.counts["fact_insert"], 1)
            self.assertEqual(counter.counts["fact_update"], 1)
            self.assertEqual(counter.counts["fact_select"], 1)
            self.assertEqual(counter.counts["journal_insert"], 1)
            self.assertEqual(counter.fact_write_count, 2)
        finally:
            conn.close()


ALL_COLUMNS = ["arrival_id", "unload", "inspect", "status", "lag"]


if __name__ == "__main__":
    unittest.main()
