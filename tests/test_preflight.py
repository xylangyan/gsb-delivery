"""Tests for preflight: read-only evaluation and night reuse."""

import json
import os
import shutil
import tempfile
import unittest
from io import StringIO

from doit import preflight
from doit import tools
from doit.dependency import DbmDB, Dependency
from doit.cmd_base import ModuleTaskLoader
from doit.cmd_preflight import Preflight
from doit.cmd_run import Run
from doit.control import TaskControl
from doit.doit_cmd import DoitMain
from doit.task import Task


class Scenario:
    """Build the 'take/summary' sample from the specification.

    ``take`` saves its policy (7, or 8 when a marker file exists) into its
    task values.  ``summary`` declares three checks:

    - a saved-value comparison against ``take``'s policy;
    - a ``config_changed`` on a fixed summary configuration;
    - a "remote reconciliation" callable that does not declare its evidence.
    """
    def __init__(self, directory):
        self.dir = directory
        self.remote_calls = 0
        self.policy = 7
        self.remote_ok = True
        self.summary_config = {'kind': 'summary'}

    def _take(self):
        if os.path.exists(os.path.join(self.dir, 'bump')):
            self.policy = 8
        return {'policy': self.policy}

    def _summary(self):
        return {'policy': self.policy}

    def _remote(self, task, values):
        self.remote_calls += 1
        return self.remote_ok

    def tasks(self):
        take = Task(
            'take', [(self._take,)],
            file_dep=[os.path.join(self.dir, 'take_input')],
        )
        summary = Task(
            'summary', [(self._summary,)],
            file_dep=[os.path.join(self.dir, 'summary_input')],
            task_dep=['take'],
            uptodate=[
                tools.saved_value_unchanged('policy', ['take']),
                tools.config_changed(self.summary_config),
                self._remote,
            ],
        )
        return [take, summary]


class PreflightBase(unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.dir = tempfile.mkdtemp(prefix='doit-preflight-')
        self.manifest = os.path.join(self.dir, 'manifest.json')
        self.db = os.path.join(self.dir, 'db')
        for name, content in (('take_input', 'a'), ('summary_input', 'b')):
            with open(os.path.join(self.dir, name), 'w') as out:
                out.write(content)
        self.scenario = Scenario(self.dir)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def cmd(self, cmd_class, tasks, sel_tasks, **kwargs):
        loader = ModuleTaskLoader({'task_take': None})
        cmd = cmd_class(task_loader=loader, config={})
        cmd.dep_manager = Dependency(DbmDB, self.db)
        cmd.task_list = tasks
        cmd.sel_tasks = sel_tasks
        cmd.sel_default_tasks = False
        cmd.outstream = StringIO()
        return cmd

    def run_plain(self, tasks=('take', 'summary')):
        cmd = self.cmd(Run, self.scenario.tasks(), list(tasks))
        return cmd._execute(StringIO())

    def run_night(self, tasks=('take', 'summary'), stats=False):
        cmd = self.cmd(Run, self.scenario.tasks(), list(tasks))
        out = StringIO()
        result = cmd._execute(out, preflight=self.manifest,
                              preflight_stats=stats)
        return result, out.getvalue()

    def run_preflight(self, tasks=('take', 'summary')):
        cmd = self.cmd(Preflight, self.scenario.tasks(), None)
        out = StringIO()
        cmd.outstream = out
        result = cmd._execute(self.manifest, pos_args=list(tasks))
        return result, out

    def read_manifest(self):
        with open(self.manifest) as manifest_file:
            return json.load(manifest_file)

    def values(self, task_name):
        dep = Dependency(DbmDB, self.db)
        try:
            return dep.get_values(task_name)
        finally:
            dep.close()


class TestPreflightReadOnly(PreflightBase):

    def test_preflight_does_not_create_db(self):
        self.run_preflight()
        self.assertFalse(os.path.exists(self.db))
        self.assertTrue(os.path.exists(self.manifest))

    def test_preflight_does_not_modify_success_history(self):
        self.run_plain()
        with open(self.db + '.db', 'rb') as db_file:
            before = db_file.read()
        self.run_preflight()
        with open(self.db + '.db', 'rb') as db_file:
            after = db_file.read()
        self.assertEqual(before, after)


class TestPreflightClassification(PreflightBase):

    def test_certain_rebuild_and_pending(self):
        self.run_plain()
        # take input changed => take must rebuild
        with open(os.path.join(self.dir, 'take_input'), 'a') as take_file:
            take_file.write('changed')

        result, out = self.run_preflight()
        self.assertEqual(0, result)
        text = out.getvalue()
        self.assertIn('RUN      take', text)
        self.assertIn('PENDING  summary', text)

        manifest = self.read_manifest()
        summary = manifest['tasks']['summary']
        self.assertEqual(
            True, summary['checks'][0]['result'])  # saved policy compare
        self.assertEqual(
            True, summary['checks'][1]['result'])  # config check
        self.assertEqual(1, len(summary['pending']))
        self.assertIn('_remote', summary['pending'][0]['id'])
        self.assertEqual('evidence not declared',
                         summary['pending'][0]['reason'])

    def test_pending_never_reported_as_skip(self):
        self.run_plain()
        _, out = self.run_preflight()
        self.assertNotIn('summary', [
            line.split()[-1] for line in out.getvalue().splitlines()
            if line.startswith('SKIP')])

    def test_remote_check_not_called_in_preflight(self):
        self.run_plain()
        before = self.scenario.remote_calls
        _, out = self.run_preflight()
        self.assertEqual(before, self.scenario.remote_calls)


class TestNightRun(PreflightBase):

    def prepare(self):
        self.run_plain()
        with open(os.path.join(self.dir, 'take_input'), 'a') as take_file:
            take_file.write('changed')
        self.run_preflight()

    def test_policy_unchanged_reuses_two_checks(self):
        self.prepare()
        before = self.scenario.remote_calls
        result, out = self.run_night(stats=True)
        self.assertEqual(0, result)
        # summary is skipped after the remote reconciliation passes
        self.assertIn('-- summary', out)
        self.assertIn('2 reused, 1 rechecked', out)
        self.assertEqual(before + 1, self.scenario.remote_calls)
        self.assertEqual(7, self.values('summary')['policy'])

    def test_policy_changed_forces_summary(self):
        self.prepare()
        with open(os.path.join(self.dir, 'bump'), 'w'):
            pass
        result, out = self.run_night(stats=True)
        self.assertEqual(0, result)
        self.assertIn('.  summary', out)
        self.assertIn('1 reused, 2 rechecked', out)
        self.assertIn('config_changed', out)
        self.assertEqual(8, self.values('take')['policy'])
        self.assertEqual(8, self.values('summary')['policy'])

    def test_only_summary_selected_runs_take_dependency(self):
        """summary's ordinary task dependency is rebuilt before its checks."""
        self.prepare()
        with open(os.path.join(self.dir, 'bump'), 'w'):
            pass
        cmd = self.cmd(Run, self.scenario.tasks(), ['summary'])
        out = StringIO()
        result = cmd._execute(out, preflight=self.manifest,
                              preflight_stats=True)
        self.assertEqual(0, result)
        text = out.getvalue()
        self.assertIn('.  take', text)
        self.assertIn('.  summary', text)
        self.assertEqual(8, self.values('summary')['policy'])

    def test_plain_run_after_night_skips(self):
        self.prepare()
        with open(os.path.join(self.dir, 'bump'), 'w'):
            pass
        self.run_night()
        result = self.run_plain()
        self.assertEqual(0, result)

    def test_remote_failure_keeps_task(self):
        self.prepare()
        self.scenario.remote_ok = False
        before = self.scenario.remote_calls
        result, out = self.run_night()
        self.assertEqual(0, result)
        self.assertIn('.  summary', out)
        self.assertEqual(before + 1, self.scenario.remote_calls)

    def test_reused_checks_keep_side_effects_for_next_run(self):
        """summary runs because of its own file_dep; reused checks must still
        register the value savers needed by the following plain run."""
        self.prepare()
        with open(os.path.join(self.dir, 'summary_input'), 'a') as summary:
            summary.write('changed')
        result, out = self.run_night(stats=True)
        self.assertEqual(0, result)
        self.assertIn('.  summary', out)
        self.assertIn('2 reused', out)

        # config_changed and saved value are still saved correctly
        values = self.values('summary')
        self.assertEqual(7, values['policy'])
        self.assertIn('_config_changed', values)

        # the next plain run must skip summary (all its inputs unchanged)
        cmd = self.cmd(Run, self.scenario.tasks(), ['take', 'summary'])
        out = StringIO()
        cmd._execute(out)
        self.assertIn('-- summary', out.getvalue())

    def test_pending_check_never_skipped_without_manifest_entry(self):
        """A manifest lacking the pending task must not skip it."""
        self.prepare()
        # remove the pending summary entry: night run must evaluate it
        manifest = self.read_manifest()
        del manifest['tasks']['summary']['pending']
        with open(self.manifest, 'w') as manifest_file:
            json.dump(manifest, manifest_file)
        before = self.scenario.remote_calls
        result, out = self.run_night()
        self.assertEqual(0, result)
        self.assertEqual(before + 1, self.scenario.remote_calls)


class TestCheckIds(unittest.TestCase):

    def test_config_changed_ids_are_distinct(self):
        first = tools.config_changed({'a': 1})
        second = tools.config_changed({'a': 2})
        self.assertNotEqual(first.preflight_id(), second.preflight_id())

    def test_saved_value_evidence(self):
        dep = Dependency(DbmDB, os.path.join(tempfile.mkdtemp(), 'db'))
        try:
            dep._set('take', '_values_:', {'policy': 7})
            check = tools.saved_value_unchanged('policy', ['take'])
            dep.start_night_run(None)
            check.setup(dep, {})
            evidence = tools.check_evidence(check, {'policy': 8})
            self.assertEqual({'kind': 'saved', 'own': 8,
                              'others': {'take': 7}}, evidence)
        finally:
            dep.close()

    def test_file_md5_evidence_changes_with_content(self):
        directory = tempfile.mkdtemp()
        try:
            path = os.path.join(directory, 'input')
            with open(path, 'w') as out:
                out.write('one')
            check = tools.file_md5_unchanged(path)
            before = tools.check_evidence(check)
            with open(path, 'w') as out:
                out.write('two')
            after = tools.check_evidence(check)
            self.assertNotEqual(before, after)
        finally:
            shutil.rmtree(directory, ignore_errors=True)


class TestCommandRegistration(unittest.TestCase):

    def test_preflight_command_available(self):
        main = DoitMain()
        self.assertIn('preflight', main.get_cmds())
