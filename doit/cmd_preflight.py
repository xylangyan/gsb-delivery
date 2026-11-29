"""Read-only preflight command.

Evaluates local ``uptodate`` checks and writes a manifest that a later
``doit run --preflight`` can reuse.  It never executes actions and never
writes or clears successful run history in the dependency database.
"""

import json

from .cmd_base import DoitCmdBase
from .control import TaskControl
from . import preflight


opt_manifest = {
    'name': 'manifest',
    'short': 'm',
    'long': 'manifest',
    'type': str,
    'default': '.doit-preflight.json',
    'help': "write the preflight manifest to FILE [default: %(default)s]",
}

opt_preflight_all = {
    'name': 'preflight_all',
    'short': 'a',
    'long': 'all',
    'type': bool,
    'default': False,
    'help': "preflight all tasks instead of the default ones",
}

opt_preflight_json = {
    'name': 'json',
    'long': 'json',
    'type': bool,
    'default': False,
    'help': "write the report as JSON to stdout",
}


class Preflight(DoitCmdBase):
    doc_purpose = "evaluate local up-to-date checks without running tasks"
    doc_usage = "[TASK ...]"
    doc_description = """
Read-only preflight. Only ``uptodate`` checks that declare the configuration,
files or saved task values they use are evaluated; checks that would need an
external service (or do not declare their evidence) are reported as pending
and never executed. Tasks are classified as:

  run      - a local check failed: the task is certain to be rebuilt
  pending  - a check could not be evaluated (e.g. remote reconciliation)
  skip     - every declared check passed; the task *may* be skipped

The manifest written with ``--manifest`` can be handed to
``doit run --preflight FILE``. Successful run history is not modified.
"""

    cmd_options = (opt_manifest, opt_preflight_all, opt_preflight_json)

    dep_manager_readonly = True

    def _execute(self, manifest, preflight_all=False, json=False,
                 pos_args=None):
        # Task selection goes through TaskControl so wildcards and targets
        # behave exactly like `run`; invalid names raise InvalidCommand.
        selection = None if preflight_all else pos_args
        if selection is None:
            selection = self.sel_tasks
        task_control = TaskControl(self.task_list)
        task_control.process(selection)
        tasks = task_control.tasks
        selected = task_control.selected_tasks

        self.dep_manager.start_preflight()

        report = []
        for name in selected:
            task = tasks[name]
            status = self.dep_manager.get_status(task, tasks, get_log=True)
            pending = [preflight.check_id(utd)
                       if not isinstance(utd, bool) else 'bool'
                       for utd in getattr(task, 'preflight_checks', [])]
            if status.status == 'run':
                verdict = 'run'
            elif status.status == 'error':
                verdict = 'error'
            elif pending or status.status == 'pending':
                verdict = 'pending'
            else:
                verdict = 'skip'
            report.append({
                'task': name,
                'status': verdict,
                'checks': [
                    {'id': check_id,
                     'reason': 'evidence not declared'}
                    for check_id in pending
                ],
                'reason': status,
            })

        file_deps = {task.name: sorted(task.file_dep) for task in tasks.values()}
        self.dep_manager.save_preflight_manifest(
            manifest, self.task_list, selected, file_deps)
        self.dep_manager.close()

        if json:
            self._write_json(report, manifest)
        else:
            self._write_text(report, manifest)
        return 0 if all(item['status'] != 'error' for item in report) else 1

    def _write_text(self, report, manifest):
        for item in report:
            status = item['status'].upper()
            self.outstream.write('{:<8} {}\n'.format(status, item['task']))
            if item['status'] == 'pending':
                for check in item['checks']:
                    self.outstream.write('         pending: {}\n'.format(
                        check['id']))
        self.outstream.write('\npreflight manifest: {}\n'.format(manifest))

    def _write_json(self, report, manifest):
        data = {
            'manifest': manifest,
            'tasks': [
                {'task': item['task'], 'status': item['status'],
                 'pending': [check['id'] for check in item['checks']]}
                for item in report
            ],
        }
        json.dump(data, self.outstream, indent=2)
        self.outstream.write('\n')
