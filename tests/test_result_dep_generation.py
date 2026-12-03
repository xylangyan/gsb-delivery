"""Regression tests for result_dep empty results and run generations.

The scenario is the warehouse inventory pipeline with three local tasks:

* ``A`` - warehouse ingestion, its structured result changes from
  ``{part: 3}`` to an explicit empty mapping ``{}``;
* ``B`` - analysis depending only on ``result_dep('A')``;
* ``C`` - analysis depending only on the unrelated task ``U``.

These tests pin down:

* an explicitly returned empty mapping/string replaces a previous concrete
  result (an empty result is a real completion);
* a failed attempt never deletes the last valid dependency receipt or the
  ``result_dep`` markers;
* a successful run whose interface produces no result (python action returns
  ``None``/``True``) preserves the previous result;
* each receipt carries a monotonic ``gen:`` run generation; stale late
  completions with an older generation are rejected, while replaying the
  same generation after a SQLite commit/reopen is idempotent;
* legacy JSONDB records without a generation key keep reading as generation
  ``0`` and do not make downstream ``result_dep`` tasks re-run;
* the original explicit ``result_hash=...`` entry point still works.
"""

import json
import os
import shutil
import sqlite3
import tempfile
import unittest

from doit.dependency import Dependency, JsonDB, SqliteDB, get_md5
from doit.task import Task, result_dep
from doit.control import TaskControl, ExecNode
from doit.runner import Runner
from doit.exceptions import TaskFailed
from tests.support import backend_map


class CountReporter:
    """Minimal reporter recording the task events the runner emits."""

    def __init__(self):
        self.events = []

    def get_status(self, task):
        pass

    def execute_task(self, task):
        pass

    def add_success(self, task):
        self.events.append(("success", task.name))

    def add_failure(self, task, exception):
        self.events.append(("fail", task.name))

    def skip_uptodate(self, task):
        self.events.append(("up-to-date", task.name))

    def skip_ignore(self, task):
        pass

    def cleanup_error(self, exception):
        pass

    def runtime_error(self, msg):
        pass

    def teardown_task(self, task):
        pass

    def complete_run(self):
        pass


class BackendMixin:
    backend_name = "json"

    def setUp(self):
        super().setUp()
        self.tmpdir = tempfile.mkdtemp(prefix="doit-gen-test-")
        self.db_path = os.path.join(self.tmpdir, "depdb")
        db_class = backend_map[self.backend_name]
        if self.backend_name.startswith("dbm."):
            self.dep = Dependency(db_class, self.db_path,
                                  module_name=self.backend_name)
        else:
            self.dep = Dependency(db_class, self.db_path)

    def tearDown(self):
        dep = getattr(self, "dep", None)
        if dep is not None and not dep._closed:
            dep.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)
        super().tearDown()

    def reopen(self):
        """Open a fresh Dependency handle on the same database file."""
        db_class = backend_map[self.backend_name]
        if self.backend_name.startswith("dbm."):
            return Dependency(db_class, self.db_path,
                              module_name=self.backend_name)
        return Dependency(db_class, self.db_path)


class _ResultReceiptTests:
    """Dependency-level semantics shared by every backend."""

    def test_explicit_empty_dict_replaces_concrete_result(self):
        first = Task("A", None)
        first.result = {"part": 3}
        self.dep.save_success(first)
        self.assertEqual({"part": 3}, self.dep.get_result("A"))

        empty = Task("A", None)
        empty.result = {}
        self.assertTrue(self.dep.save_success(empty))
        self.assertEqual({}, self.dep.get_result("A"))

        self.dep.close()
        reopened = self.reopen()
        self.assertEqual({}, reopened.get_result("A"))
        reopened.close()

    def test_explicit_empty_string_is_an_empty_result(self):
        first = Task("A", None)
        first.result = "concrete"
        self.dep.save_success(first)
        empty = Task("A", None)
        empty.result = ""
        self.dep.save_success(empty)
        self.assertEqual(get_md5(""), self.dep.get_result("A"))

    def test_no_result_from_interface_preserves_previous_result(self):
        first = Task("A", None)
        first.result = {"part": 3}
        self.dep.save_success(first, generation=1)

        # a successful python action returning None leaves task.result None
        later = Task("A", None)
        later.result = None
        self.dep.save_success(later, generation=2)

        self.assertEqual({"part": 3}, self.dep.get_result("A"))
        self.assertEqual(2, self.dep.get_generation("A"))

    def test_failure_handling_keeps_last_valid_receipt(self):
        source = Task("A", None)
        source.result = {"part": 3}
        self.dep.save_success(source, generation=1)
        self.dep._set("B", "_values_:", {"_result:A": {"part": 3}})

        runner = Runner(self.dep, CountReporter())
        failed_node = ExecNode(Task("A", [(lambda: None)]), None)
        runner._handle_task_error(failed_node, TaskFailed("check failed"))

        self.assertEqual({"part": 3}, self.dep.get_result("A"))
        self.assertEqual(
            {"_result:A": {"part": 3}}, self.dep.get_values("B"))

        self.dep.close()
        reopened = self.reopen()
        self.assertEqual({"part": 3}, reopened.get_result("A"))
        self.assertEqual(
            {"_result:A": {"part": 3}}, reopened.get_values("B"))
        reopened.close()

    def test_generation_fencing_replay_and_stale_rejection(self):
        v1 = Task("A", None)
        v1.result = {"part": 3}
        self.assertTrue(self.dep.save_success(v1, generation=1))
        self.dep.commit()

        # the older executor is approved generation 2 but blocks and never
        # commits; the recovery run commits the empty result at generation 3
        self.assertEqual(2, self.dep.next_generation("A"))
        v3 = Task("A", None)
        v3.result = {}
        self.assertTrue(self.dep.save_success(v3, generation=3))
        self.dep.commit()
        self.assertEqual({}, self.dep.get_result("A"))
        self.assertEqual(3, self.dep.get_generation("A"))
        self.dep.close()

        # crash after the commit boundary: read back and replay same completion
        readback = self.reopen()
        self.assertEqual({}, readback.get_result("A"))
        self.assertEqual(3, readback.get_generation("A"))
        replay = Task("A", None)
        replay.result = {}
        self.assertTrue(readback.save_success(replay, generation=3))
        readback.commit()
        readback.close()

        # the stale executor now delivers its old non-empty result
        stale = self.reopen()
        old_one = Task("A", None)
        old_one.result = {"part": 3}
        self.assertFalse(stale.save_success(old_one, generation=1))
        old_two = Task("A", None)
        old_two.result = {"part": 3}
        self.assertFalse(stale.save_success(old_two, generation=2))
        self.assertEqual({}, stale.get_result("A"))
        self.assertEqual(3, stale.get_generation("A"))
        stale.close()

    def test_three_result_states_are_distinguishable(self):
        self.assertIsNone(self.dep.get_result("missing"))
        self.assertEqual(0, self.dep.get_generation("missing"))

        empty = Task("A", None)
        empty.result = {}
        self.dep.save_success(empty, generation=1)
        self.assertEqual({}, self.dep.get_result("A"))

        stale = Task("A", None)
        stale.result = {"old": True}
        self.assertFalse(self.dep.save_success(stale, generation=0))
        self.assertEqual({}, self.dep.get_result("A"))

    def test_explicit_result_hash_entry_remains_supported(self):
        task = Task("A", None)
        task.result = "computed"
        self.dep.save_success(task, result_hash="explicit-hash", generation=5)
        self.assertEqual("explicit-hash", self.dep.get_result("A"))
        self.assertEqual(5, self.dep.get_generation("A"))

        stale = Task("A", None)
        stale.result = {"part": 9}
        self.assertFalse(
            self.dep.save_success(stale, result_hash="old-hash", generation=4))
        self.assertEqual("explicit-hash", self.dep.get_result("A"))

        # reset-dep replays the stored result through the same entry point
        current = self.dep.get_result("A")
        self.dep.save_success(Task("A", None), result_hash=current)
        self.assertEqual("explicit-hash", self.dep.get_result("A"))


class TestResultReceiptJson(BackendMixin, _ResultReceiptTests, unittest.TestCase):
    backend_name = "json"


class TestResultReceiptSqlite(BackendMixin, _ResultReceiptTests,
                              unittest.TestCase):
    backend_name = "sqlite3"


class TestResultReceiptDbm(BackendMixin, _ResultReceiptTests, unittest.TestCase):
    backend_name = "dbm"


class _ThreeTaskTimelineTests:
    """End-to-end A/B/C timeline driven by the real Runner."""

    backend_name = "json"

    def build_harness(self):
        tmpdir = tempfile.mkdtemp(prefix="doit-timeline-")
        self.addCleanup(shutil.rmtree, tmpdir, True)
        db_path = os.path.join(tmpdir, "timeline-db")
        counters = {"A": 0, "B": 0, "U": 0, "C": 0}
        state = {"mode": "part3"}
        db_class = backend_map[self.backend_name]

        def a_action():
            counters["A"] += 1
            mode = state["mode"]
            if mode == "part3":
                return {"part": 3}
            if mode == "empty":
                return {}
            if mode == "none":
                return None
            if mode == "fail":
                return TaskFailed("A pre-commit check failed")
            raise RuntimeError("unknown A mode")

        def b_action():
            counters["B"] += 1
            return {"b_run": counters["B"]}

        def u_action():
            counters["U"] += 1
            return {"u": 1}

        def c_action():
            counters["C"] += 1
            return {"c_run": counters["C"]}

        def one_run():
            tasks = [
                Task("A", [(a_action,)]),
                Task("B", [(b_action,)], uptodate=[result_dep("A")]),
                Task("U", [(u_action,)]),
                Task("C", [(c_action,)], uptodate=[result_dep("U")]),
            ]
            dep = Dependency(db_class, db_path)
            reporter = CountReporter()
            runner = Runner(dep, reporter)
            control = TaskControl(tasks)
            control.process(None)
            rc = runner.run_all(control.task_dispatcher())
            return rc, reporter.events

        def read_state():
            dep = Dependency(db_class, db_path)
            state_data = (
                dep.get_result("A"),
                dep.get_generation("A"),
                dep.get_values("B"),
                dep.get_values("C"),
            )
            dep.close()
            return state_data

        return state, counters, one_run, read_state

    def test_empty_transition_update_reuse_failure_and_no_result(self):
        state, counters, one_run, read_state = self.build_harness()

        rc, events = one_run()
        self.assertEqual(0, rc)
        self.assertEqual({"A": 1, "B": 1, "U": 1, "C": 1}, counters)
        a_result, a_gen, b_values, c_values = read_state()
        self.assertEqual({"part": 3}, a_result)
        self.assertEqual(1, a_gen)
        self.assertEqual({"part": 3}, b_values.get("_result:A"))
        self.assertEqual(1, b_values.get("_result_gen:A"))
        self.assertEqual({"u": 1}, c_values.get("_result:U"))

        # second successful A returns an explicit empty mapping -> B updates
        state["mode"] = "empty"
        rc, _ = one_run()
        self.assertEqual(0, rc)
        self.assertEqual(2, counters["A"])
        self.assertEqual(2, counters["B"])
        self.assertEqual(1, counters["C"])
        a_result, a_gen, b_values, _ = read_state()
        self.assertEqual({}, a_result)
        self.assertEqual(2, a_gen)
        self.assertEqual({}, b_values.get("_result:A"))
        self.assertEqual(2, b_values.get("_result_gen:A"))

        # next A is again explicitly empty with no other change -> B reuses
        rc, events = one_run()
        self.assertEqual(0, rc)
        self.assertEqual(2, counters["B"])
        self.assertEqual(1, counters["C"])
        self.assertIn(("up-to-date", "B"), events)
        self.assertIn(("up-to-date", "C"), events)

        # A's check fails before commit: last valid state stays readable
        state["mode"] = "fail"
        rc, events = one_run()
        self.assertNotEqual(0, rc)
        self.assertEqual(4, counters["A"])
        self.assertEqual(2, counters["B"])
        self.assertIn(("fail", "A"), events)
        a_result, a_gen, b_values, _ = read_state()
        self.assertEqual({}, a_result)
        self.assertEqual(3, a_gen)
        self.assertEqual({}, b_values.get("_result:A"))

        # A succeeds but the interface gives no result: do not overwrite
        state["mode"] = "none"
        rc, events = one_run()
        self.assertEqual(0, rc)
        self.assertEqual(5, counters["A"])
        self.assertEqual(2, counters["B"])
        self.assertNotIn(("success", "B"), events)
        a_result, a_gen, b_values, _ = read_state()
        self.assertEqual({}, a_result)
        self.assertEqual(4, a_gen)
        self.assertEqual({}, b_values.get("_result:A"))


class TestThreeTaskTimelineJson(_ThreeTaskTimelineTests, unittest.TestCase):
    backend_name = "json"


class TestThreeTaskTimelineSqlite(_ThreeTaskTimelineTests, unittest.TestCase):
    backend_name = "sqlite3"


class TestLegacyJsonDbGenerationCompatibility(unittest.TestCase):
    """Old JSONDB records without gen: must stay readable and quiet."""

    def setUp(self):
        super().setUp()
        self.tmpdir = tempfile.mkdtemp(prefix="doit-legacy-")
        self.db_path = os.path.join(self.tmpdir, "legacy.json")
        legacy = {
            "A": {
                "result:": {"part": 3},
                "_values_:": {},
                "checker:": "MD5Checker",
                "deps:": [],
            },
            "B": {
                "_values_:": {"_result:A": {"part": 3}},
                "checker:": "MD5Checker",
                "deps:": [],
            },
        }
        with open(self.db_path, "w") as stream:
            json.dump(legacy, stream)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)
        super().tearDown()

    def test_legacy_record_is_up_to_date_and_migrates_on_new_success(self):
        dep = Dependency(JsonDB, self.db_path)
        self.assertEqual({"part": 3}, dep.get_result("A"))
        self.assertEqual(0, dep.get_generation("A"))

        b_task = Task("B", None, uptodate=[result_dep("A")])
        tasks_dict = {"A": Task("A", None), "B": b_task}
        status = dep.get_status(b_task, tasks_dict)
        self.assertEqual("up-to-date", status.status)

        a_new = Task("A", None)
        a_new.result = {}
        self.assertTrue(dep.save_success(a_new))
        self.assertEqual(1, dep.get_generation("A"))
        self.assertEqual({}, dep.get_result("A"))

        status = dep.get_status(b_task, tasks_dict)
        self.assertEqual("run", status.status)

        b_task.save_extra_values()
        dep.save_success(b_task)
        dep.commit()
        dep.close()

        reopened = Dependency(JsonDB, self.db_path)
        b_next = Task("B", None, uptodate=[result_dep("A")])
        status = reopened.get_status(
            b_next, {"A": Task("A", None), "B": b_next})
        self.assertEqual("up-to-date", status.status)
        markers = reopened.get_values("B")
        self.assertEqual({}, markers.get("_result:A"))
        self.assertEqual(1, markers.get("_result_gen:A"))
        reopened.close()

        with open(self.db_path) as stream:
            raw = json.load(stream)
        self.assertEqual(1, raw["A"]["gen:"])


class TestSqliteCommitBoundaryAndRawState(unittest.TestCase):
    """Verify the SQLite commit-then-reopen boundary and raw table state."""

    def setUp(self):
        super().setUp()
        self.tmpdir = tempfile.mkdtemp(prefix="doit-sqlite-")
        self.db_path = os.path.join(self.tmpdir, "state.sqlite")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)
        super().tearDown()

    def test_commit_after_success_is_visible_to_new_connection(self):
        dep = Dependency(SqliteDB, self.db_path)
        task = Task("A", None)
        task.result = {}
        dep.save_success(task, generation=3)
        dep.commit()

        conn = sqlite3.connect(self.db_path)
        row = conn.execute(
            "select task_data from doit where task_id=?", ("A",)).fetchone()
        conn.close()
        self.assertIsNotNone(row)
        raw = json.loads(row[0])
        self.assertEqual({}, raw["result:"])
        self.assertEqual(3, raw["gen:"])
        dep.close()

        reopened = Dependency(SqliteDB, self.db_path)
        self.assertEqual({}, reopened.get_result("A"))
        self.assertEqual(3, reopened.get_generation("A"))
        reopened.close()


if __name__ == "__main__":
    unittest.main()
