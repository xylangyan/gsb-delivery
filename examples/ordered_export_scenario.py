#!/usr/bin/env python3
"""
End-to-end scenario driver for ordered application-manifest export.

Runs the exact four-ticket story from the task brief against a local
stateful CKAN stand-in, driving the real ``ckanapi dump datasets
--manifest`` CLI (real worker subprocesses) and a real worker cut:

  ticket t1: fixed id A pinned to version 7
  ticket t2: name "garden" with the round-approved binding -> A@7
  ticket t3: fixed id B
  ticket t4: name "grove" with the round-approved binding -> C@3

Phase 1 gives A@7 and C@3 response latency so B (t3) is confirmed first;
once the checkpoint records B, the phase-1 CLI process group is killed
(simulating cutting the local worker).  During the downtime the stand-in
catalog is mutated: "garden" now points at a brand-new dataset D and
"grove" only has C version 4.  Phase 2 resumes with the same manifest and
checkpoint.

The driver then cross-checks the actual package_show call log, the ordered
JSONL envelopes and the recovered application positions in the checkpoint.

Usage (from the repository root, with the project venv):

    .venv/bin/python examples/ordered_export_scenario.py

Exit code 0 means every scenario invariant held.  The three additional
required cases (duplicate delivery, a new application approving D, and
the legacy plain dump) are covered by
``ckanapi/tests/test_ordered_export.py``.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

from ckanapi.tests.mock import order_ckan


MANIFEST = {
    'application_id': 'GSB1109-four-tickets-scenario',
    'slots': [
        {'slot': 't1', 'request': {'kind': 'id', 'id': 'A', 'version': 7}},
        {'slot': 't2', 'request': {
            'kind': 'alias', 'name': 'garden',
            'binding': {'id': 'A', 'version': 7}}},
        {'slot': 't3', 'request': {'kind': 'id', 'id': 'B'}},
        {'slot': 't4', 'request': {
            'kind': 'alias', 'name': 'grove',
            'binding': {'id': 'C', 'version': 3}}},
    ],
}

TICKET_ORDER = ['t1', 't2', 't3', 't4']


def find_cli():
    candidates = [
        os.path.join(sys.prefix, 'bin', 'ckanapi'),
        shutil.which('ckanapi') or '',
    ]
    for candidate in candidates:
        if candidate and os.path.exists(candidate) and os.access(candidate, os.X_OK):
            return [candidate]
    return [sys.executable, '-m', 'ckanapi.cli.main']


def core_call(params):
    return params.get('id'), params.get('version')


def load_json(path):
    with open(path, 'r', encoding='utf-8') as handle:
        return json.load(handle)


def load_jsonl(path):
    with open(path, 'r', encoding='utf-8') as handle:
        return [json.loads(line) for line in handle if line.strip()]


class Report(object):
    def __init__(self):
        self.checks = []

    def check(self, name, condition, detail=''):
        self.checks.append((name, bool(condition), detail))
        marker = 'PASS' if condition else 'FAIL'
        print('  [{0}] {1}{2}'.format(
            marker, name, (' -- ' + detail) if detail else ''))
        return condition

    def all_passed(self):
        return all(ok for _name, ok, _detail in self.checks)


def wait_for_slot(state_path, slot_id, status='complete', timeout=20.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            state = load_json(state_path)
            if state['slots'].get(slot_id, {}).get('status') == status:
                return state
        except (OSError, ValueError, KeyError):
            pass
        time.sleep(0.1)
    return None


def main():
    workdir = tempfile.mkdtemp(prefix='ordered-export-scenario-')
    manifest_path = os.path.join(workdir, 'application.json')
    state_path = os.path.join(workdir, 'application.checkpoint.json')
    out1_path = os.path.join(workdir, 'run1.jsonl')
    out2_path = os.path.join(workdir, 'run2.jsonl')
    log1_path = os.path.join(workdir, 'phase1.log')
    log2_path = os.path.join(workdir, 'phase2.log')
    with open(manifest_path, 'w', encoding='utf-8') as handle:
        json.dump(MANIFEST, handle, ensure_ascii=False, indent=2)

    try:
        httpd, server_state = order_ckan.create_server(port=0)
    except PermissionError as exc:
        print('cannot bind the local CKAN stand-in socket: {0}'.format(exc))
        print('this scenario needs permission to bind localhost TCP; '
              'the in-process coverage lives in '
              'ckanapi/tests/test_ordered_export.py')
        return 3
    port = httpd.server_address[1]
    server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    server_thread.start()
    base_url = 'http://127.0.0.1:{0}'.format(port)
    print('CKAN stand-in listening on {0} (workdir {1})'.format(base_url, workdir))

    cli = find_cli()
    env = dict(os.environ)
    env['PATH'] = os.path.join(sys.prefix, 'bin') + os.pathsep + env.get('PATH', '')

    def cli_args(output):
        return cli + [
            'dump', 'datasets',
            '--manifest', manifest_path,
            '--state', state_path,
            '-O', output,
            '-r', base_url,
            '-p', '3',
            '-q',
        ]

    report = Report()
    try:
        # ---- phase 1: slow A/C so fast B is confirmed first ----
        server_state.set_latency([
            {'id': 'A', 'version': '7', 'delay': 8.0},
            {'id': 'C', 'version': '3', 'delay': 8.0},
        ])
        log1 = open(log1_path, 'wb')
        phase1 = subprocess.Popen(
            cli_args(out1_path), stdout=log1, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, start_new_session=True, env=env)

        state1 = wait_for_slot(state_path, 't3', timeout=25.0)
        if state1 is None:
            print('phase 1 never recorded B; phase1 log:')
            with open(log1_path, 'rb') as handle:
                print(handle.read().decode('utf-8', 'replace'))
            return 1
        print('phase 1: B (t3) confirmed in checkpoint; cutting worker group')

        try:
            os.killpg(phase1.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            phase1.wait(timeout=10)
        except subprocess.TimeoutExpired:
            phase1.kill()
        log1.close()
        time.sleep(0.5)

        calls_after_phase1 = len(server_state.calls)
        phase1_calls = [core_call(c['params']) for c in server_state.calls]
        print('phase 1 package_show calls observed: {0}'.format(phase1_calls))
        report.check('phase1 checkpoint keeps B complete',
                     state1['slots']['t3']['status'] == 'complete'
                     and state1['slots']['t3']['resolved']['id'] == 'B')
        report.check('phase1 A slots still pending (half-received not saved)',
                     state1['slots']['t1']['status'] == 'pending'
                     and state1['slots']['t2']['status'] == 'pending')
        report.check('phase1 C slot still pending',
                     state1['slots']['t4']['status'] == 'pending')

        # ---- downtime mutation: garden -> D, grove only sees C@4 ----
        snapshot = server_state.mutate_phase_two()
        print('catalog after mutation: names={0} C versions={1}'.format(
            snapshot['names'], snapshot['datasets']['C']['versions']))
        server_state.set_latency([])

        # ---- phase 2: resume to completion ----
        with open(log2_path, 'wb') as log2:
            phase2 = subprocess.run(cli_args(out2_path), stdout=log2,
                                    stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, env=env,
                                    timeout=90)
        if phase2.returncode != 0:
            print('phase 2 failed with code {0}; log:'.format(phase2.returncode))
            with open(log2_path, 'rb') as handle:
                print(handle.read().decode('utf-8', 'replace'))
            return 1
        print('phase 2: resumed export completed (exit 0)')

        envelopes = load_jsonl(out2_path)
        state2 = load_json(state_path)
        by_slot = {env['slot']: env for env in envelopes}
        phase2_calls = [core_call(c['params'])
                        for c in server_state.calls[calls_after_phase1:]]
        all_calls = [core_call(c['params']) for c in server_state.calls]

        print('\n--- ordered JSONL (slot order) ---')
        for env in envelopes:
            resolved = env.get('resolved') or {}
            print('  {order} {slot:<4} {status:<8} -> {id}@{version} '
                  'sha={sha} shared={shared}'.format(
                      order=env['order'] + 1, slot=env['slot'],
                      status=env['status'], id=resolved.get('id'),
                      version=resolved.get('version'),
                      sha=(env.get('body_sha256') or '')[:12],
                      shared=env.get('shared_body')))
            if env['status'] == 'error':
                print('         evidence: {0}'.format(
                    (env.get('evidence') or {}).get('detail')))

        print('\n--- recovered application positions (checkpoint) ---')
        for slot_id in TICKET_ORDER:
            slot_state = state2['slots'][slot_id]
            print('  {slot:<4} order={order} status={status:<8} '
                  'attempts={attempts} request={request}'.format(
                      slot=slot_id, order=slot_state['order'],
                      status=slot_state['status'],
                      attempts=slot_state['attempts'],
                      request=json.dumps(slot_state['request'],
                                         ensure_ascii=False)))

        print('\n--- actual package_show calls ---')
        print('  all calls:   {0}'.format(all_calls))
        print('  phase 2 new: {0}'.format(phase2_calls))

        # ---- cross-checks ----
        report.check('output has exactly four ordered envelopes',
                     [e['slot'] for e in envelopes] == TICKET_ORDER)
        report.check('t1 (fixed A@7) delivered approved version 7',
                     by_slot['t1']['status'] == 'complete'
                     and by_slot['t1']['resolved'] ==
                     {'id': 'A', 'name': 'A', 'version': '7'})
        report.check('t2 (garden alias) keeps original alias+binding identity',
                     by_slot['t2']['request']['kind'] == 'alias'
                     and by_slot['t2']['request']['name'] == 'garden'
                     and by_slot['t2']['request']['binding'] ==
                     {'id': 'A', 'version': '7'})
        report.check('t2 resolves to approved A@7, not live D',
                     by_slot['t2']['status'] == 'complete'
                     and by_slot['t2']['resolved']['id'] == 'A'
                     and by_slot['t2']['resolved']['version'] == '7'
                     and by_slot['t2']['record']['id'] == 'A')
        report.check('two A slots share one body fingerprint',
                     by_slot['t1']['body_sha256'] == by_slot['t2']['body_sha256']
                     and by_slot['t1']['shared_body']
                     and by_slot['t2']['shared_body'])
        report.check('B survived with its original reply identity',
                     by_slot['t3']['status'] == 'complete'
                     and by_slot['t3']['record']['body']
                     == 'B-original-reply-body'
                     and state2['slots']['t3']['attempts'] == 1)
        report.check('C slot reports concrete missing evidence for C@3',
                     by_slot['t4']['status'] == 'error'
                     and by_slot['t4']['error'] == 'NotFound'
                     and 'Version 3' in
                     (by_slot['t4']['evidence'] or {}).get('detail', '')
                     and by_slot['t4']['evidence']['request_params']
                     == {'id': 'C', 'version': '3'})
        report.check('phase 2 fetched only A@7 (shared) and C@3',
                     sorted(phase2_calls) == sorted([('A', '7'), ('C', '3')]),
                     detail=str(phase2_calls))
        report.check('no live garden/D resolution and no C@4 substitution',
                     ('garden', None) not in all_calls
                     and ('garden', '1') not in all_calls
                     and ('D', None) not in all_calls
                     and ('D', '1') not in all_calls
                     and ('C', '4') not in all_calls)
        report.check('checkpoint has no pending slots after recovery',
                     all(state2['slots'][s]['status'] in ('complete', 'error')
                         for s in TICKET_ORDER))
        report.check('shared A body stored once in checkpoint bodies',
                     sum(1 for body in state2['bodies'].values()
                         if isinstance(body, dict) and body.get('id') == 'A')
                     == 1)

    finally:
        httpd.shutdown()
        httpd.server_close()

    print('\nartifacts:')
    print('  manifest : {0}'.format(manifest_path))
    print('  state    : {0}'.format(state_path))
    print('  jsonl    : {0}'.format(out2_path))
    print('  logs     : {0}'.format(log1_path))
    print('             {0}'.format(log2_path))

    if report.all_passed():
        print('\nSCENARIO OK: all {0} invariants held.'.format(len(report.checks)))
        return 0
    print('\nSCENARIO FAILED: {0}/{1} checks passed.'.format(
        sum(1 for _n, ok, _d in report.checks if ok), len(report.checks)))
    return 1


if __name__ == '__main__':
    sys.exit(main())
