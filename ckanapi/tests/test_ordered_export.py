"""
Tests for ordered, resumable application-manifest dataset export.

The central scenario mirrors the task brief:

four ordered tickets request A@v7 (fixed id), ``garden`` bound to A@v7
(approved alias), B (fixed id) and ``grove`` bound to C@v3 (approved
alias).  B replies first and A is half-received when the local worker is
cut.  Before recovery the live catalog repoints ``garden`` at a new
dataset D and ``grove`` only sees C@v4.  Recovery must keep the old
approvals, never write D into the A slots, share one A@v7 body between
the two A slots, restore B with its original reply identity, and give
the C slot either the approved old C@v3 or concrete missing evidence.

Three explicitly required cases are covered:

* repeated receipt of the same item is idempotent;
* a brand-new application explicitly approving D exports D;
* the legacy plain ``ckanapi dump datasets`` path is unchanged.

The HTTP stand-in in ``ckanapi/tests/mock/order_ckan.py`` is exercised
too when the environment allows binding a localhost socket.
"""

import json
import os
import tempfile
import threading
import unittest
from io import BytesIO

from ckanapi.cli.dump import dump_things, dump_things_worker
from ckanapi.cli.utils import compact_json
from ckanapi.cli.ordered import (
    EXIT_OK, EXIT_WORKER_ERROR, EXIT_BAD_MANIFEST, EXIT_STATE_MISMATCH,
    Checkpoint, CheckpointMismatch, ManifestError, default_state_path,
    sha256_hex, export_application, load_manifest, parse_manifest,
    run_manifest_dump)
from ckanapi.errors import NotFound
from ckanapi.tests.mock import order_ckan


def body_sha(record):
    return sha256_hex(compact_json(record, sort_keys=True))


WORKER_ARGS = {
    '--datastore-fields': False,
    '--resource-views': False,
    '--insecure': False,
    '--include-users': False,
    '--api-tokens': False,
}

FOUR_TICKET_MANIFEST = {
    'application_id': 'GSB1109-four-tickets',
    'slots': [
        {'slot': 't1', 'request': {'kind': 'id', 'id': 'A', 'version': 7}},
        {'slot': 't2', 'request': {'kind': 'alias', 'name': 'garden',
                                   'binding': {'id': 'A', 'version': 7}}},
        {'slot': 't3', 'request': {'kind': 'id', 'id': 'B'}},
        {'slot': 't4', 'request': {'kind': 'alias', 'name': 'grove',
                                   'binding': {'id': 'C', 'version': 3}}},
    ],
}


def a_v7_record():
    return {'id': 'A', 'name': 'A', 'version': '7', 'title': 'Alpha seven',
            'body': 'A-approved-version-7-body'}


def b_record():
    return {'id': 'B', 'name': 'B', 'version': None, 'title': 'Beta fast',
            'body': 'B-original-reply-body'}


def c_v3_record():
    return {'id': 'C', 'name': 'C', 'version': '3', 'title': 'Gamma three',
            'body': 'C-approved-version-3-body'}


def c_v4_record():
    return {'id': 'C', 'name': 'C', 'version': '4', 'title': 'Gamma four',
            'body': 'C-new-version-4-body'}


def d_record():
    return {'id': 'D', 'name': 'garden', 'version': '1',
            'title': 'Garden replacement D', 'body': 'D-new-same-name-body'}


def initial_catalog():
    return {
        'datasets': {
            'A': {'id': 'A', 'name': 'A', 'versions': {'7': a_v7_record()}},
            'B': {'id': 'B', 'name': 'B', 'versions': {'': b_record()}},
            'C': {'id': 'C', 'name': 'C', 'versions': {'3': c_v3_record()}},
        },
        'names': {'A': 'A', 'B': 'B', 'C': 'C',
                  'garden': 'A', 'grove': 'C'},
    }


class FakeCKAN(object):
    """In-process CKAN double recording every package_show parameter."""

    def __init__(self, catalog=None):
        self.catalog = catalog or initial_catalog()
        self.calls = []

    def call_action(self, name, data_dict, requests_kwargs=None):
        if name != 'package_show':
            raise NotFound('unknown action {0}'.format(name))
        self.calls.append(dict(data_dict))
        return self.package_show(data_dict)

    def package_show(self, params):
        requested = params.get('id')
        version = params.get('version')
        catalog = self.catalog
        dataset = catalog['datasets'].get(requested)
        if dataset is None:
            target = catalog['names'].get(requested)
            dataset = catalog['datasets'].get(target) if target else None
        if dataset is None:
            raise NotFound('Dataset {0!r} not found'.format(requested))
        if version is not None:
            key = str(version)
            if key not in dataset['versions']:
                available = sorted(dataset['versions'])
                raise NotFound(
                    'Version {0} of dataset {1} is not available; '
                    'catalog has versions {2}'.format(
                        key, dataset['id'], available))
            return dict(dataset['versions'][key])
        current = dataset.get('current') or next(iter(dataset['versions']))
        return dict(dataset['versions'][current])

    def mutate_before_recovery(self):
        """The post-cut catalog change from the brief."""
        self.catalog['datasets']['D'] = {
            'id': 'D', 'name': 'garden', 'versions': {'1': d_record()}}
        self.catalog['names']['garden'] = 'D'
        self.catalog['datasets']['C'] = {
            'id': 'C', 'name': 'C', 'current': '4',
            'versions': {'4': c_v4_record()}}

    def core_calls(self):
        return [(c.get('id'), c.get('version')) for c in self.calls]


class WorkerCut(Exception):
    """Raised by a scripted pool to simulate the local worker being cut."""


class ScriptedPool(object):
    """
    Worker-pool stand-in with the same ``(cmd, processes, job_iter)``
    signature as ``ckanapi.cli.workers.worker_pool``.

    Jobs are application group messages; each delivered gid is answered by
    running the real ``dump_things_worker`` in-process against the supplied
    CKAN double (so the worker's job parsing and reply protocol are
    exercised).  ``delivery`` is the order in which group results are
    yielded; ``cut`` raises WorkerCut after that delivery sequence.
    A gid may appear twice to simulate duplicate receipt.
    """

    def __init__(self, ckan, delivery=None, cut=False, worker_args=None):
        self.ckan = ckan
        self.delivery = list(delivery or [])
        self.cut = cut
        self.worker_args = worker_args or WORKER_ARGS
        self.jobs = []
        self.executed_gids = []
        self._results = {}

    def _result_for(self, gid, line):
        if gid not in self._results:
            out = BytesIO()
            dump_things_worker(self.ckan, 'datasets', self.worker_args,
                               stdin=BytesIO(line), stdout=out)
            self._results[gid] = out.getvalue()
            self.executed_gids.append(gid)
        return self._results[gid]

    def __call__(self, cmd, processes, job_iter):
        self.jobs = list(job_iter)
        lines = {gid: line for gid, line in self.jobs}

        def generate():
            for gid in self.delivery:
                yield ([], gid, self._result_for(gid, lines[gid]))
            if self.cut:
                raise WorkerCut('local worker process killed')
            for gid, _line in self.jobs:
                if gid not in self.delivery:
                    yield ([], gid, self._result_for(gid, lines[gid]))

        return generate()


def write_json(path, payload):
    with open(path, 'w', encoding='utf-8') as handle:
        json.dump(payload, handle, ensure_ascii=False)
    return path


def read_json(path):
    with open(path, 'r', encoding='utf-8') as handle:
        return json.load(handle)


def read_jsonl(stream_or_path):
    if hasattr(stream_or_path, 'read'):
        raw = stream_or_path.getvalue() if hasattr(stream_or_path, 'getvalue') \
            else stream_or_path.read()
        if isinstance(raw, bytes):
            raw = raw.decode('utf-8')
        return [json.loads(line) for line in raw.splitlines() if line.strip()]
    with open(stream_or_path, 'r', encoding='utf-8') as handle:
        return [json.loads(line) for line in handle if line.strip()]


class ManifestParsingTests(unittest.TestCase):
    def test_four_ticket_manifest_normalizes_approved_targets(self):
        app = parse_manifest(FOUR_TICKET_MANIFEST)
        self.assertEqual(app['application_id'], 'GSB1109-four-tickets')
        self.assertEqual([s['slot'] for s in app['slots']],
                         ['t1', 't2', 't3', 't4'])
        by_slot = {s['slot']: s for s in app['slots']}

        self.assertEqual(by_slot['t1']['params'], {'id': 'A', 'version': '7'})
        self.assertEqual(by_slot['t1']['target_key'], ['A', '7'])
        # version integer in the manifest is coerced to the CKAN version string
        self.assertEqual(by_slot['t2']['request']['kind'], 'alias')
        self.assertEqual(by_slot['t2']['request']['name'], 'garden')
        self.assertEqual(by_slot['t2']['params'], {'id': 'A', 'version': '7'})
        self.assertEqual(by_slot['t2']['target_key'], ['A', '7'])
        self.assertEqual(by_slot['t3']['params'], {'id': 'B'})
        self.assertEqual(by_slot['t3']['target_key'], ['B', None])
        self.assertEqual(by_slot['t4']['params'], {'id': 'C', 'version': '3'})

    def test_flat_and_bare_list_forms_accepted(self):
        app = parse_manifest([
            {'slot': 'a', 'id': 'A', 'version': 7},
            {'slot': 'b', 'name': 'grove', 'approved': {'id': 'C', 'version': 3}},
            {'name': 'plain-name'},
        ])
        self.assertEqual(app['slots'][0]['request']['kind'], 'id')
        self.assertEqual(app['slots'][1]['request']['binding']['id'], 'C')
        self.assertEqual(app['slots'][2]['request']['kind'], 'name')
        self.assertEqual(app['slots'][2]['params'], {'id': 'plain-name'})
        self.assertTrue(app['application_id'].startswith('application-'))

    def test_bad_manifests_rejected(self):
        bad_cases = [
            {},
            {'slots': []},
            {'slots': [{'slot': 'x'}]},
            {'slots': [{'slot': 'x', 'name': 'garden', 'binding': None}]},
            {'slots': [{'slot': 'x', 'name': 'garden', 'binding': {'version': 7}}]},
            {'slots': [{'slot': 'x', 'request': {'kind': 'alias', 'name': 'g'}}]},
            {'slots': [{'slot': 'x', 'id': 'A', 'version': True}]},
            {'slots': [{'slot': 'dup', 'id': 'A'},
                       {'slot': 'dup', 'id': 'B'}]},
            'not-json-at-all',
        ]
        for bad in bad_cases:
            with self.assertRaises(ManifestError):
                if isinstance(bad, str):
                    with tempfile.NamedTemporaryFile('w', suffix='.json',
                                                      delete=False) as fh:
                        fh.write(bad)
                        path = fh.name
                    try:
                        load_manifest(path)
                    finally:
                        os.unlink(path)
                else:
                    parse_manifest(bad)

    def test_checkpoint_mismatch_for_different_application(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest_a = write_json(os.path.join(tmp, 'a.json'),
                                    FOUR_TICKET_MANIFEST)
            state = os.path.join(tmp, 'state.json')
            app_a = load_manifest(manifest_a)
            Checkpoint.open_or_create(state, app_a)

            other = dict(FOUR_TICKET_MANIFEST, application_id='different-app')
            manifest_b = write_json(os.path.join(tmp, 'b.json'), other)
            app_b = load_manifest(manifest_b)
            with self.assertRaises(CheckpointMismatch):
                Checkpoint.load(state, app_b)


class FourTicketCutAndResumeScenarioTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.manifest = write_json(os.path.join(self.dir, 'application.json'),
                                    FOUR_TICKET_MANIFEST)
        self.state = os.path.join(self.dir, 'application.checkpoint.json')
        self.ckan = FakeCKAN()
        self.stderr = BytesIO()

    def tearDown(self):
        self.tmp.cleanup()

    def run_phase(self, pool, output):
        return export_application(
            self.ckan, self.manifest, state_path=self.state,
            output_stream=output, arguments=WORKER_ARGS,
            worker_pool=pool, stderr=self.stderr)

    def test_b_called_first_a_half_then_cut_and_resume(self):
        # ---- phase 1: B (group gid 1) completes first; A group is cut ----
        out1 = BytesIO()
        pool1 = ScriptedPool(self.ckan, delivery=[1], cut=True)
        code1 = self.run_phase(pool1, out1)
        self.assertEqual(code1, EXIT_WORKER_ERROR, self.stderr.getvalue())

        # only the delivered B job reached the real worker/CKAN
        self.assertEqual(pool1.executed_gids, [1])
        self.assertEqual(self.ckan.core_calls(), [('B', None)])

        state1 = read_json(self.state)
        self.assertEqual(state1['format'], 'ckanapi-ordered-checkpoint/v1')
        slots1 = state1['slots']
        # checkpoint is a per-slot map, not a contiguous prefix
        self.assertEqual(slots1['t3']['status'], 'complete')
        self.assertEqual(slots1['t3']['resolved']['id'], 'B')
        self.assertEqual(slots1['t3']['attempts'], 1)
        b_sha = body_sha(b_record())
        self.assertIn(b_sha, state1['bodies'])
        self.assertEqual(state1['bodies'][b_sha]['body'],
                         'B-original-reply-body')
        for sid in ('t1', 't2', 't4'):
            self.assertEqual(slots1[sid]['status'], 'pending', sid)
            self.assertEqual(slots1[sid]['attempts'], 0)
        # original requests/approvals are preserved verbatim in the state
        self.assertEqual(slots1['t2']['request']['name'], 'garden')
        self.assertEqual(slots1['t2']['request']['binding'],
                         {'id': 'A', 'version': '7'})
        self.assertEqual(slots1['t4']['request']['binding'],
                         {'id': 'C', 'version': '3'})
        # an interrupted run must not publish a fake ordered JSONL
        self.assertEqual(out1.getvalue(), b'')

        # ---- catalog mutates during downtime ----
        self.ckan.mutate_before_recovery()

        # ---- phase 2: resume; C@3 answered with evidence first, A@7 then ----
        out2 = BytesIO()
        pool2 = ScriptedPool(self.ckan, delivery=[1, 0])
        code2 = self.run_phase(pool2, out2)
        self.assertEqual(code2, EXIT_OK, self.stderr.getvalue())

        envelopes = read_jsonl(out2)
        self.assertEqual([e['slot'] for e in envelopes],
                         ['t1', 't2', 't3', 't4'])
        by_slot = {e['slot']: e for e in envelopes}

        # the two A tickets both resolve to approved A@7, never to D
        self.assertEqual(by_slot['t1']['status'], 'complete')
        self.assertEqual(by_slot['t1']['resolved'],
                         {'id': 'A', 'name': 'A', 'version': '7'})
        self.assertEqual(by_slot['t1']['record']['body'],
                         'A-approved-version-7-body')

        self.assertEqual(by_slot['t2']['status'], 'complete')
        self.assertEqual(by_slot['t2']['request']['kind'], 'alias')
        self.assertEqual(by_slot['t2']['request']['name'], 'garden')
        self.assertEqual(by_slot['t2']['request']['binding'],
                         {'id': 'A', 'version': '7'})
        self.assertEqual(by_slot['t2']['resolved'],
                         {'id': 'A', 'name': 'A', 'version': '7'})
        self.assertEqual(by_slot['t2']['record']['body'],
                         'A-approved-version-7-body')

        # same approved version -> shared body fingerprint, distinct slots
        self.assertEqual(by_slot['t1']['body_sha256'],
                         by_slot['t2']['body_sha256'])
        self.assertTrue(by_slot['t1']['shared_body'])
        self.assertTrue(by_slot['t2']['shared_body'])
        self.assertNotEqual(by_slot['t1']['slot'], by_slot['t2']['slot'])

        # B survived the cut with its original reply identity, no re-fetch
        self.assertEqual(by_slot['t3']['status'], 'complete')
        self.assertEqual(by_slot['t3']['resolved']['id'], 'B')
        self.assertEqual(by_slot['t3']['record']['body'],
                         'B-original-reply-body')
        self.assertEqual(by_slot['t3']['attempts'], 1)
        state2 = read_json(self.state)
        self.assertEqual(state2['slots']['t3']['attempts'], 1)
        self.assertEqual(
            state2['slots']['t3']['body_sha256'],
            by_slot['t3']['body_sha256'])

        # last ticket: approved old C@3 is gone -> concrete missing evidence
        self.assertEqual(by_slot['t4']['status'], 'error')
        self.assertEqual(by_slot['t4']['error'], 'NotFound')
        evidence = by_slot['t4']['evidence']
        self.assertEqual(evidence['request_params'], {'id': 'C', 'version': '3'})
        self.assertIn('Version 3', evidence['detail'])
        self.assertIn('C', evidence['detail'])
        self.assertIn('4', evidence['detail'])
        self.assertIsNone(by_slot['t4']['record'])

        # exactly the expected package_show calls reached the CKAN double:
        # B once (phase 1), A@7 once shared by t1+t2, C@3 once; never
        # garden/D live resolution and never C@4 substitution
        core = self.ckan.core_calls()
        self.assertEqual(core.count(('B', None)), 1)
        self.assertEqual(core.count(('A', '7')), 1)
        self.assertEqual(core.count(('C', '3')), 1)
        self.assertNotIn(('garden', None), core)
        self.assertNotIn(('garden', '1'), core)
        self.assertNotIn(('D', None), core)
        self.assertNotIn(('D', '1'), core)
        self.assertNotIn(('C', '4'), core)

        # a fresh process can reload the recovered application positions
        app = load_manifest(self.manifest)
        reloaded = Checkpoint.load(self.state, app)
        self.assertEqual(reloaded.pending(app['slots']), [])
        self.assertEqual(
            sorted(reloaded.data['slots']), ['t1', 't2', 't3', 't4'])
        # the shared A body is stored exactly once
        a_sha = by_slot['t1']['body_sha256']
        self.assertEqual(len(reloaded.data['bodies']), 2)  # A body + B body
        self.assertEqual(reloaded.data['bodies'][a_sha]['id'], 'A')

        # re-running the completed application is a no-op resume that
        # reproduces the same ordered JSONL without new API calls
        calls_before = len(self.ckan.calls)
        out3 = BytesIO()
        code3 = self.run_phase(ScriptedPool(self.ckan, delivery=[]), out3)
        self.assertEqual(code3, EXIT_OK, self.stderr.getvalue())
        self.assertEqual(len(self.ckan.calls), calls_before)
        again = read_jsonl(out3)
        self.assertEqual([e['slot'] for e in again],
                         ['t1', 't2', 't3', 't4'])
        self.assertEqual(
            [e['body_sha256'] for e in again],
            [e['body_sha256'] for e in envelopes])

    def test_approved_old_c_still_available_is_delivered(self):
        """The last slot gets the approved old C@3 when the stand-in has it."""
        out = BytesIO()
        pool = ScriptedPool(self.ckan, delivery=[0, 1, 2])
        code = self.run_phase(pool, out)
        self.assertEqual(code, EXIT_OK, self.stderr.getvalue())
        by_slot = {e['slot']: e for e in read_jsonl(out)}
        self.assertEqual(by_slot['t4']['status'], 'complete')
        self.assertEqual(by_slot['t4']['resolved'],
                         {'id': 'C', 'name': 'C', 'version': '3'})
        self.assertEqual(by_slot['t4']['record']['body'],
                         'C-approved-version-3-body')
        self.assertIn(('C', '3'), self.ckan.core_calls())


class DuplicateReceiptTests(unittest.TestCase):
    def test_same_group_reply_delivered_twice_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_json(os.path.join(tmp, 'app.json'), {
                'application_id': 'dup-app',
                'slots': [
                    {'slot': 's1', 'request': {'kind': 'id', 'id': 'A',
                                               'version': 7}},
                    {'slot': 's2', 'request': {'kind': 'alias',
                                               'name': 'garden',
                                               'binding': {'id': 'A',
                                                           'version': 7}}},
                ],
            })
            state = os.path.join(tmp, 'state.json')
            ckan = FakeCKAN()
            out = BytesIO()
            # one target group (gid 0) whose complete reply arrives twice
            pool = ScriptedPool(ckan, delivery=[0, 0])
            code = export_application(ckan, manifest, state_path=state,
                                      output_stream=out, arguments=WORKER_ARGS,
                                      worker_pool=pool, stderr=BytesIO())
            self.assertEqual(code, EXIT_OK)
            envelopes = read_jsonl(out)
            self.assertEqual([e['slot'] for e in envelopes], ['s1', 's2'])
            self.assertEqual(len(ckan.calls), 1)  # one real package_show
            self.assertEqual(envelopes[0]['body_sha256'],
                             envelopes[1]['body_sha256'])
            state_data = read_json(state)
            self.assertEqual(state_data['slots']['s1']['duplicates'], 1)
            self.assertEqual(state_data['slots']['s2']['duplicates'], 1)
            self.assertEqual(len(state_data['bodies']), 1)

    def test_checkpoint_share_across_resume_without_refetch(self):
        """A complete A@7 left by run one is reused by the alias slot."""
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_json(os.path.join(tmp, 'app.json'), {
                'application_id': 'share-resume',
                'slots': [
                    {'slot': 'a-fixed', 'request': {'kind': 'id', 'id': 'A',
                                                    'version': 7}},
                    {'slot': 'garden-alias', 'request': {'kind': 'alias',
                                                         'name': 'garden',
                                                         'binding': {'id': 'A',
                                                                     'version': 7}}},
                ],
            })
            state = os.path.join(tmp, 'state.json')
            ckan = FakeCKAN()
            app_full = load_manifest(manifest)

            # seed a recovery checkpoint where only the fixed A slot has a
            # confirmed complete A@7 body (the alias slot is still pending)
            cp = Checkpoint.open_or_create(state, app_full)
            a_sha = body_sha(a_v7_record())
            cp.data['bodies'][a_sha] = a_v7_record()
            donor = cp.slot_state('a-fixed')
            donor['status'] = 'complete'
            donor['body_sha256'] = a_sha
            donor['resolved'] = {'id': 'A', 'name': 'A', 'version': '7'}
            donor['settled_at'] = '2026-12-04T00:00:00+00:00'
            donor['first_settled_at'] = donor['settled_at']
            cp.save()

            calls_before = len(ckan.calls)
            out = BytesIO()
            pool = ScriptedPool(ckan, delivery=[])
            code = export_application(ckan, app_full, state_path=state,
                                      output_stream=out, arguments=WORKER_ARGS,
                                      worker_pool=pool, stderr=BytesIO())
            self.assertEqual(code, EXIT_OK, out.getvalue())
            self.assertEqual(len(ckan.calls), calls_before)  # no fetch at all
            envelopes = read_jsonl(out)
            self.assertEqual([e['slot'] for e in envelopes],
                             ['a-fixed', 'garden-alias'])
            self.assertEqual(envelopes[1]['shared_from'], 'a-fixed')
            self.assertEqual(envelopes[0]['body_sha256'],
                             envelopes[1]['body_sha256'])


class NewApplicationApprovingDTests(unittest.TestCase):
    def test_new_manifest_explicitly_approves_d(self):
        with tempfile.TemporaryDirectory() as tmp:
            ckan = FakeCKAN()
            ckan.mutate_before_recovery()  # garden now -> D in the live catalog

            # the OLD application's state must not be reused for a new app
            old_manifest = write_json(os.path.join(tmp, 'old.json'),
                                      FOUR_TICKET_MANIFEST)
            old_state = os.path.join(tmp, 'old.state.json')
            old_app = load_manifest(old_manifest)
            Checkpoint.open_or_create(old_state, old_app)

            new_manifest = write_json(os.path.join(tmp, 'new-d.json'), {
                'application_id': 'APP-explicit-D-20261204',
                'slots': [
                    {'slot': 'd-via-garden',
                     'request': {'kind': 'alias', 'name': 'garden',
                                 'binding': {'id': 'D'}}},
                    {'slot': 'd-fixed',
                     'request': {'kind': 'id', 'id': 'D'}},
                ],
            })
            new_state = os.path.join(tmp, 'new-d.state.json')
            out = BytesIO()
            # both D slots approve the same target -> one fetch group
            pool = ScriptedPool(ckan, delivery=[0])
            code = run_manifest_dump(
                ckan,
                {'--manifest': new_manifest, '--state': new_state,
                 '--output': None, '--gzip': False, '--quiet': True,
                 '--processes': '1', '--insecure': False},
                stdout=out, stderr=BytesIO(), worker_pool=pool)
            self.assertEqual(code, EXIT_OK)
            envelopes = read_jsonl(out)
            self.assertEqual([e['slot'] for e in envelopes],
                             ['d-via-garden', 'd-fixed'])
            for env in envelopes:
                self.assertEqual(env['status'], 'complete')
                self.assertEqual(env['resolved']['id'], 'D')
                self.assertEqual(env['record']['body'], 'D-new-same-name-body')
            # the new approval targets D explicitly; the live garden->D
            # resolution happens to agree, but the request params are the
            # approved binding id D, never an unapproved name lookup
            core = ckan.core_calls()
            self.assertIn(('D', None), core)
            self.assertNotIn(('garden', None), core)

            # reusing the old application's checkpoint for the new manifest
            # is rejected instead of silently mixing approvals
            stderr = BytesIO()
            code = run_manifest_dump(
                ckan,
                {'--manifest': new_manifest, '--state': old_state,
                 '--output': None, '--gzip': False, '--quiet': True,
                 '--processes': '1', '--insecure': False},
                stdout=BytesIO(), stderr=stderr,
                worker_pool=ScriptedPool(ckan))
            self.assertEqual(code, EXIT_STATE_MISMATCH)
            self.assertIn(b'belongs to application', stderr.getvalue())


class LegacyPlainDumpTests(unittest.TestCase):
    def test_legacy_dump_keeps_ordered_raw_jsonl(self):
        """The existing ID_OR_NAME dump path and output format are intact."""
        from ckanapi.tests.test_cli_dump import MockCKAN as DumpMockCKAN

        ckan = DumpMockCKAN()
        stdout = BytesIO()
        stderr = BytesIO()

        def legacy_pool(cmd, processes, job_iter):
            jobs = list(job_iter)
            self.assertEqual([j[0] for j in jobs], [0, 1, 2, 3])
            for jid, line in jobs:
                name = json.loads(line.decode('utf-8'))
                record = {'id': name}
                yield ([], jid, json.dumps(
                    ['some-date', None, record]).encode('utf-8') + b'\n')

        args = {
            '--quiet': True, '--ckan-user': None, '--config': None,
            '--remote': None, '--apikey': None, '--worker': False,
            '--log': None, '--output': None, '--datapackages': None,
            '--gzip': False, '--all': False,
            'ID_OR_NAME': ['P', 'Q', 'R', 'S'], '--processes': '1',
            '--get-request': False, '--datastore-fields': False,
            '--resource-views': False, '--insecure': False,
            '--include-users': False, '--api-tokens': False,
        }
        code = dump_things(ckan, 'organizations', args,
                           worker_pool=legacy_pool, stdout=stdout,
                           stderr=stderr)
        self.assertIsNone(code)
        self.assertEqual(stdout.getvalue(),
                         b'{"id":"P"}\n{"id":"Q"}\n'
                         b'{"id":"R"}\n{"id":"S"}\n')

    def test_dump_things_routes_manifest_option_to_ordered_engine(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_json(os.path.join(tmp, 'app.json'), {
                'application_id': 'wiring-app',
                'slots': [{'slot': 'w1', 'id': 'A', 'version': 7}],
            })
            state = os.path.join(tmp, 'state.json')
            ckan = FakeCKAN()
            stdout = BytesIO()
            pool = ScriptedPool(ckan, delivery=[0])
            args = {
                '--worker': False,
                '--manifest': manifest, '--state': state,
                '--quiet': True, '--output': None, '--gzip': False,
                '--processes': '1', '--insecure': False,
            }
            code = dump_things(ckan, 'datasets', args,
                               worker_pool=pool, stdout=stdout,
                               stderr=BytesIO())
            self.assertEqual(code, EXIT_OK)
            envelopes = read_jsonl(stdout)
            self.assertEqual(len(envelopes), 1)
            self.assertEqual(envelopes[0]['slot'], 'w1')
            self.assertEqual(envelopes[0]['resolved']['version'], '7')


class CLIManifestErrorTests(unittest.TestCase):
    def test_invalid_manifest_returns_bad_manifest_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = write_json(os.path.join(tmp, 'bad.json'),
                             {'slots': [{'slot': 'x'}]})
            stderr = BytesIO()
            code = run_manifest_dump(
                FakeCKAN(),
                {'--manifest': bad, '--state': None, '--output': None,
                 '--gzip': False, '--quiet': False, '--processes': '1'},
                stdout=BytesIO(), stderr=stderr, worker_pool=lambda *a: None)
            self.assertEqual(code, EXIT_BAD_MANIFEST)
            self.assertIn(b'invalid --manifest', stderr.getvalue())

    def test_default_state_path_derived_next_to_manifest(self):
        self.assertEqual(
            default_state_path('/tmp/order/application.json'),
            '/tmp/order/application.checkpoint.json')
        self.assertIsNone(default_state_path(None))


class StandinWSGIDirectTests(unittest.TestCase):
    """Exercise the CKAN stand-in WSGI app without opening a socket."""

    def _call(self, app, path, method='POST', body=None):
        payload = json.dumps(body or {}).encode('utf-8') if body is not None else b''
        environ = {
            'REQUEST_METHOD': method,
            'PATH_INFO': path,
            'QUERY_STRING': '',
            'CONTENT_TYPE': 'application/json',
            'CONTENT_LENGTH': str(len(payload)),
            'wsgi.input': BytesIO(payload),
        }
        captured = {}

        def start_response(status, headers):
            captured['status'] = status
            captured['headers'] = headers

        chunks = list(app(environ, start_response))
        captured['body'] = b''.join(chunks).decode('utf-8')
        return captured

    def test_package_show_version_pin_and_mutation(self):
        state = order_ckan.OrderCKANState()
        app = order_ckan.make_app(state)

        resp = self._call(app, '/api/action/package_show',
                          body={'id': 'A', 'version': 7})
        self.assertEqual(resp['status'], '200 OK')
        result = json.loads(resp['body'])['result']
        self.assertEqual(result['title'], 'Alpha approved version 7')

        resp = self._call(app, '/api/action/package_show',
                          body={'id': 'garden'})
        self.assertEqual(json.loads(resp['body'])['result']['id'], 'A')

        state.mutate_phase_two()
        resp = self._call(app, '/api/action/package_show',
                          body={'id': 'garden'})
        self.assertEqual(json.loads(resp['body'])['result']['id'], 'D')

        resp = self._call(app, '/api/action/package_show',
                          body={'id': 'C', 'version': 3})
        self.assertEqual(resp['status'], '404 Not Found')
        error = json.loads(resp['body'])['error']
        self.assertEqual(error['__type'], 'Not Found Error')
        self.assertIn('Version 3', error['message'])

        resp = self._call(app, '/__control/calls', method='GET')
        calls = json.loads(resp['body'])['calls']
        self.assertIn({'id': 'C', 'version': 3},
                      [c['params'] for c in calls])


class HTTPStandinScenarioTests(unittest.TestCase):
    """
    End-to-end over real TCP against the local CKAN stand-in using
    RemoteCKAN.  Skipped in sandboxes that forbid localhost bind.
    """

    def setUp(self):
        try:
            self.httpd, self.state = order_ckan.create_server(port=0)
        except PermissionError:
            self.skipTest('socket binding is not permitted in this environment')
        self.port = self.httpd.server_address[1]
        self.server_thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True)
        self.server_thread.start()
        from ckanapi.remoteckan import RemoteCKAN
        self.ckan = RemoteCKAN('http://127.0.0.1:{0}'.format(self.port))
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.manifest = write_json(os.path.join(self.dir, 'application.json'),
                                   FOUR_TICKET_MANIFEST)
        self.state_path = os.path.join(self.dir, 'state.json')

    def tearDown(self):
        try:
            self.ckan.close()
        except Exception:
            pass
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass
        self.tmp.cleanup()

    def test_full_scenario_over_http_with_duplicate_and_d_approval(self):
        # phase 1: B only, then cut
        out1 = BytesIO()
        code1 = export_application(
            self.ckan, self.manifest, state_path=self.state_path,
            output_stream=out1, arguments=WORKER_ARGS,
            worker_pool=ScriptedPool(self.ckan, delivery=[1], cut=True),
            stderr=BytesIO())
        self.assertEqual(code1, EXIT_WORKER_ERROR)
        state1 = read_json(self.state_path)
        self.assertEqual(state1['slots']['t3']['status'], 'complete')
        self.assertEqual(state1['slots']['t1']['status'], 'pending')

        # mutate the stand-in catalog through its control endpoint
        import requests
        base = 'http://127.0.0.1:{0}'.format(self.port)
        r = requests.post(base + '/__control/mutate-phase2', timeout=5)
        self.assertEqual(r.status_code, 200)

        # phase 2: resume with a duplicated A-group reply on top
        out2 = BytesIO()
        pool2 = ScriptedPool(self.ckan, delivery=[1, 0, 0])
        code2 = export_application(
            self.ckan, self.manifest, state_path=self.state_path,
            output_stream=out2, arguments=WORKER_ARGS,
            worker_pool=pool2, stderr=BytesIO())
        self.assertEqual(code2, EXIT_OK)
        envelopes = read_jsonl(out2)
        self.assertEqual([e['slot'] for e in envelopes],
                         ['t1', 't2', 't3', 't4'])
        by_slot = {e['slot']: e for e in envelopes}
        self.assertEqual(by_slot['t1']['resolved']['version'], '7')
        self.assertEqual(by_slot['t2']['resolved']['id'], 'A')
        self.assertEqual(by_slot['t3']['resolved']['id'], 'B')
        self.assertEqual(by_slot['t4']['status'], 'error')
        self.assertIn('Version 3', by_slot['t4']['evidence']['detail'])

        call_params = [c['params'] for c in self.state.calls]
        self.assertEqual(
            [p for p in call_params if p.get('id') == 'A'
             and p.get('version') == '7'],
            [{'id': 'A', 'version': '7', 'include_datasets': False,
              'include_password_hash': True}])
        self.assertFalse(any(p.get('id') == 'garden' for p in call_params))
        self.assertFalse(any(p.get('version') == '4' for p in call_params))


class CLIMainEntryTests(unittest.TestCase):
    """Drive ``ckanapi.cli.main`` docopt parsing and dispatch end to end."""

    def test_main_manifest_invocation_writes_jsonl_and_state(self):
        import sys
        from ckanapi.cli import main as cli_main

        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_json(os.path.join(tmp, 'application.json'), {
                'application_id': 'main-entry-app',
                'slots': [
                    {'slot': 'm1', 'id': 'A', 'version': 7},
                    {'slot': 'm2', 'name': 'garden',
                     'binding': {'id': 'A', 'version': 7}},
                ],
            })
            state = os.path.join(tmp, 'state.json')
            output = os.path.join(tmp, 'ordered.jsonl')
            ckan = FakeCKAN()

            def fake_pool(cmd, processes, job_iter):
                return ScriptedPool(ckan, delivery=[0])(cmd, processes, job_iter)

            argv = ['ckanapi', 'dump', 'datasets', '--manifest', manifest,
                    '--state', state, '-O', output, '-r',
                    'http://127.0.0.1:9', '-p', '1', '-q']
            with unittest.mock.patch.object(sys, 'argv', argv), \
                    unittest.mock.patch.object(cli_main, 'RemoteCKAN',
                                               lambda *a, **k: ckan), \
                    unittest.mock.patch('ckanapi.cli.workers.worker_pool',
                                        fake_pool):
                code = cli_main.main()

            self.assertEqual(code, EXIT_OK)
            envelopes = read_jsonl(output)
            self.assertEqual([e['slot'] for e in envelopes], ['m1', 'm2'])
            self.assertTrue(all(e['status'] == 'complete' for e in envelopes))
            state_data = read_json(state)
            self.assertEqual(state_data['application_id'], 'main-entry-app')
            self.assertEqual(state_data['slots']['m2']['shared_from'], None)
            self.assertEqual(ckan.core_calls().count(('A', '7')), 1)


if __name__ == '__main__':
    unittest.main()
