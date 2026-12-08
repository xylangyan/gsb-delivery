import json
import os
import subprocess
import sys
import tempfile
import unittest

from tests.helpers import make_fb2, write_manifest

WORKSPACE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run_cli(*args, cwd):
    env = dict(os.environ)
    env['PYTHONPATH'] = WORKSPACE + os.pathsep + env.get('PYTHONPATH', '')
    return subprocess.run(
        [sys.executable, '-m', 'catalogplan'] + list(args),
        capture_output=True, text=True, cwd=cwd, env=env)


class CliTest(unittest.TestCase):
    def test_plan_apply_check_cycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_fb2(os.path.join(tmp, 'books', 'a1.fb2'), 'Alpha',
                     series='Space', number=1)
            doc = {
                'catalog_dir': 'catalog',
                'series': [
                    {'id': 'a',
                     'templates': [
                         {'id': 'main',
                          'filename_pattern': '{#Series/}{#Padnumber. }#Title'},
                     ],
                     'volumes': ['books/a1.fb2']},
                ],
            }
            manifest = write_manifest(os.path.join(tmp, 'manifest.json'), doc)
            plan_path = os.path.join(tmp, 'plan.json')

            result = run_cli('plan', manifest, '-o', plan_path, cwd=tmp)
            self.assertEqual(result.returncode, 0, result.stderr)
            with open(plan_path) as handle:
                plan = json.load(handle)
            self.assertEqual(plan['status'], 'ok')
            self.assertEqual(plan['volumes'][0]['receiving_name'],
                             'Space/01. Alpha.fb2')
            self.assertTrue(plan['read_stats']['within_budget'])

            result = run_cli('apply', plan_path, '--source-base', tmp, cwd=tmp)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(os.path.isfile(
                os.path.join(tmp, 'catalog', 'Space', '01. Alpha.fb2')))

            result = run_cli('check', plan_path, cwd=tmp)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_rejection_exit_code_and_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_fb2(os.path.join(tmp, 'books', 'a.fb2'), 'Same')
            make_fb2(os.path.join(tmp, 'books', 'b.fb2'), 'Same',
                     author=('Frank', 'Herbert'))
            doc = {
                'catalog_dir': 'catalog',
                'series': [
                    {'id': 'a',
                     'templates': [{'id': 't', 'filename_pattern': '#Title'}],
                     'volumes': ['books/a.fb2']},
                    {'id': 'b',
                     'templates': [{'id': 't', 'filename_pattern': '#Title'}],
                     'volumes': ['books/b.fb2']},
                ],
            }
            manifest = write_manifest(os.path.join(tmp, 'manifest.json'), doc)
            plan_path = os.path.join(tmp, 'plan.json')

            result = run_cli('plan', manifest, '-o', plan_path, cwd=tmp)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn('books/a.fb2', result.stderr)
            self.assertIn('books/b.fb2', result.stderr)
            self.assertIn('Same.fb2', result.stderr)
            with open(plan_path) as handle:
                plan = json.load(handle)
            self.assertEqual(plan['status'], 'rejected')
            kinds = {c['kind'] for c in plan['conflicts']}
            self.assertIn('cross', kinds)


if __name__ == '__main__':
    unittest.main()
