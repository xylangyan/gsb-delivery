from __future__ import print_function

import os
import sys
import unittest

try:
    from StringIO import StringIO   # Python 2.x
except ImportError:
    from io import StringIO         # Python 3.x

# Include parent path in case we are running within the tests directory
sys.path.insert(1, '../')
import f90nml


BASE_TEXT = """\
! run plan header
&config
    solver = 'fast'
    steps = 10
/

&run
    label = 'A'
    gain = 1.0
/
! note before B
&run
    label = 'B'
    gain = 2.0   ! calibrated
/

&run
    label = 'C'
    gain = 3.0
/
! trailing comment
"""


class TestMerge(unittest.TestCase):

    def setUp(self):
        if os.path.basename(os.getcwd()) != 'tests':
            os.chdir('tests')

        self.arch = f90nml.MergeArchive()
        self.arch.register(BASE_TEXT, 'v1')

        # 甲: remove A, insert D before C -> B, D, C
        self.wo_jia = f90nml.WorkOrder('v1', oid='WO-1', author='jia', ops=[
            f90nml.RemoveOp('run', 0),
            f90nml.InsertOp('run', 2, nml={'label': 'D', 'gain': 4.0}),
        ])
        # 乙: from the base version, edit gain of run[1] (-> B)
        self.wo_yi = f90nml.WorkOrder('v1', oid='WO-2', author='yi', ops=[
            f90nml.SetOp('run', 1, 'gain', 2.5),
        ])

    def make_v2(self):
        result = self.arch.merge('v1', [self.wo_jia], version='v2')
        self.assertTrue(result.ok)
        return result

    def test_register_and_index(self):
        # Occurrence indices are zero-based and follow the read order
        self.assertEqual(self.arch.uid('v1', 'run', 0), 'v1::run[0]')
        self.assertEqual(self.arch.uid('v1', 'run', 2), 'v1::run[2]')
        self.assertIsNone(self.arch.uid('v1', 'run', 3))
        self.assertIsNone(self.arch.uid('v1', 'run', -1))

        occs = self.arch.occurrences('v1')
        self.assertEqual([o.group for o in occs],
                         ['config', 'run', 'run', 'run'])
        self.assertEqual([o.index for o in occs], [0, 0, 1, 2])

        # The archived text is the original text
        self.assertEqual(self.arch.text('v1'), BASE_TEXT)

        # The scan order matches the order read by f90nml.read
        nml = f90nml.reads(BASE_TEXT)
        self.assertEqual([g['label'] for g in nml['run']],
                         ['A', 'B', 'C'])

        with self.assertRaises(ValueError):
            self.arch.register(BASE_TEXT, 'v1')
        with self.assertRaises(ValueError):
            self.arch.occurrences('v99')

        # Versions may also be registered from a path or a file object
        with open('merge_register.nml', 'w') as nml_file:
            nml_file.write(BASE_TEXT)
        try:
            self.arch.register(path='merge_register.nml', version='v_path')
            with open('merge_register.nml') as nml_file:
                self.arch.register(nml_file, version='v_file')
        finally:
            os.remove('merge_register.nml')
        self.assertEqual(self.arch.text('v_path'), BASE_TEXT)
        self.assertEqual(self.arch.text('v_file'), BASE_TEXT)
        self.assertIn('v_path', self.arch.versions())

    def test_remove_and_insert(self):
        result = self.make_v2()

        nml = result.namelist()
        self.assertEqual([g['label'] for g in nml['run']],
                         ['B', 'D', 'C'])

        # Untouched groups and comments are preserved verbatim
        self.assertIn("&config\n    solver = 'fast'\n    steps = 10\n/",
                      result.text)
        self.assertIn("&run\n    label = 'C'\n    gain = 3.0\n/",
                      result.text)
        self.assertIn('! note before B', result.text)
        self.assertIn('! trailing comment', result.text)
        self.assertIn('! calibrated', result.text)

        # The removed group is gone
        self.assertNotIn("'A'", result.text)

        # Provenance: B and C keep their identities, D is new
        prov = result.provenance
        self.assertEqual([p['group'] for p in prov],
                         ['config', 'run', 'run', 'run'])
        self.assertEqual([p['uid'] for p in prov],
                         ['v1::config[0]', 'v1::run[1]', 'WO-1#1',
                          'v1::run[2]'])
        self.assertEqual(prov[2]['origin'], None)
        self.assertEqual(prov[2]['order'], 'WO-1')
        self.assertEqual(prov[1]['origin'], 'v1::run[1]')

        # The new version is archived with the same identities
        self.assertEqual(self.arch.uid('v2', 'run', 0), 'v1::run[1]')
        self.assertEqual(self.arch.uid('v2', 'run', 1), 'WO-1#1')
        self.assertEqual(self.arch.uid('v2', 'run', 2), 'v1::run[2]')

    def test_cross_version_same_index(self):
        self.make_v2()

        # 丙: from 甲's new version, edit gain of run[1] (-> D)
        wo_bing = f90nml.WorkOrder('v2', oid='WO-3', author='bing', ops=[
            f90nml.SetOp('run', 1, 'gain', 4.5),
        ])

        # Both tickets write run[1], but the first only reaches B and the
        # second only reaches D; both are kept and C is not updated.
        result = self.arch.merge(
            'v1', [self.wo_jia, self.wo_yi, wo_bing], version='v3')
        self.assertTrue(result.ok)

        nml = result.namelist()
        runs = nml['run']
        self.assertEqual([g['label'] for g in runs], ['B', 'D', 'C'])
        self.assertEqual(runs[0]['gain'], 2.5)
        self.assertEqual(runs[1]['gain'], 4.5)
        self.assertEqual(runs[2]['gain'], 3.0)

        # C's original text is untouched
        self.assertIn("&run\n    label = 'C'\n    gain = 3.0\n/",
                      result.text)

        # The merged document can be read back with f90nml.read
        result.write('merge_out.nml')
        try:
            reread = f90nml.read('merge_out.nml')
        finally:
            os.remove('merge_out.nml')
        self.assertEqual([g['label'] for g in reread['run']],
                         ['B', 'D', 'C'])

        # Modification responsibility can be queried by the index read at
        # the time, or by the original occurrence identity
        resp = self.arch.responsibility('v3', 'run', 0)
        self.assertEqual([r['order'] for r in resp], ['WO-2'])
        self.assertEqual(resp[0]['author'], 'yi')
        self.assertEqual(resp[0]['variable'], 'gain')

        resp = self.arch.responsibility('v3', 'run', 1)
        self.assertEqual([r['order'] for r in resp], ['WO-1', 'WO-3'])
        self.assertEqual([r['op'] for r in resp], ['insert', 'set'])

        # C was never updated
        self.assertEqual(self.arch.responsibility('v3', 'run', 2), [])

        uid_b = self.arch.uid('v1', 'run', 1)
        resp = self.arch.responsibility('v3', uid=uid_b)
        self.assertEqual([r['order'] for r in resp], ['WO-2'])

    def test_remove_edit_conflict(self):
        # 丁 removes B from the base version without an approval
        # cancelling 乙's already delivered edit of B.
        wo_ding = f90nml.WorkOrder('v1', oid='WO-4', author='ding', ops=[
            f90nml.RemoveOp('run', 1),
        ])

        result = self.arch.merge('v1', [self.wo_yi, wo_ding])
        self.assertFalse(result)
        self.assertIsNone(result.text)

        # Both original work orders are left for review
        self.assertEqual(len(result.conflicts), 1)
        self.assertEqual(sorted(result.conflicts[0]['orders']),
                         ['WO-2', 'WO-4'])

        # The base version remains usable
        self.assertEqual(self.arch.text('v1'), BASE_TEXT)
        nml = f90nml.reads(self.arch.text('v1'))
        self.assertEqual([g['label'] for g in nml['run']],
                         ['A', 'B', 'C'])

    def test_remove_edit_approval_order(self):
        # The removal is approved after the edit, so it cancels it
        wo_edit = f90nml.WorkOrder('v1', oid='WO-5', approval=1, ops=[
            f90nml.SetOp('run', 1, 'gain', 2.5),
        ])
        wo_rm = f90nml.WorkOrder('v1', oid='WO-6', approval=2, ops=[
            f90nml.RemoveOp('run', 1),
        ])

        result = self.arch.merge('v1', [wo_edit, wo_rm])
        self.assertTrue(result.ok)

        nml = result.namelist()
        self.assertEqual([g['label'] for g in nml['run']], ['A', 'C'])

        # The cancelled edit is reported as superseded
        self.assertEqual(len(result.superseded), 1)
        self.assertEqual(result.superseded[0]['order'], 'WO-5')

        # An edit approved after the removal cannot modify the removed
        # group, and remains a conflict
        wo_edit2 = f90nml.WorkOrder('v1', oid='WO-7', approval=3, ops=[
            f90nml.SetOp('run', 1, 'gain', 2.5),
        ])
        result = self.arch.merge('v1', [wo_rm, wo_edit2])
        self.assertFalse(result.ok)
        self.assertEqual(sorted(result.conflicts[0]['orders']),
                         ['WO-6', 'WO-7'])

    def test_value_conflict(self):
        wo_a = f90nml.WorkOrder('v1', oid='WO-8', ops=[
            f90nml.SetOp('run', 1, 'gain', 2.5),
        ])
        wo_b = f90nml.WorkOrder('v1', oid='WO-9', ops=[
            f90nml.SetOp('run', 1, 'gain', 9.9),
        ])

        # No approval order: genuine conflict, both left for review
        result = self.arch.merge('v1', [wo_a, wo_b])
        self.assertFalse(result.ok)
        self.assertEqual(sorted(result.conflicts[0]['orders']),
                         ['WO-8', 'WO-9'])

        # Approval order resolves the conflict
        wo_a.approval = 1
        wo_b.approval = 2
        result = self.arch.merge('v1', [wo_a, wo_b])
        self.assertTrue(result.ok)
        self.assertEqual(result.namelist()['run'][1]['gain'], 9.9)
        self.assertEqual([s['order'] for s in result.superseded], ['WO-8'])

        # Agreeing edits are compatible and both are credited
        wo_c = f90nml.WorkOrder('v1', oid='WO-10', ops=[
            f90nml.SetOp('run', 1, 'gain', 2.5),
        ])
        wo_d = f90nml.WorkOrder('v1', oid='WO-11', ops=[
            f90nml.SetOp('run', 1, 'gain', 2.5),
        ])
        result = self.arch.merge('v1', [wo_c, wo_d])
        self.assertTrue(result.ok)
        self.assertEqual(result.namelist()['run'][1]['gain'], 2.5)
        self.assertEqual(sorted(a['order'] for a in result.applied),
                         ['WO-10', 'WO-11'])

    def test_shrink_and_regrow(self):
        self.make_v2()

        # Remove B and D from v2: only C remains
        wo_rm = f90nml.WorkOrder('v2', oid='WO-11', ops=[
            f90nml.RemoveOp('run', 0),
            f90nml.RemoveOp('run', 1),
        ])
        result = self.arch.merge('v2', [wo_rm], version='v4')
        self.assertTrue(result.ok)
        nml = result.namelist()
        self.assertEqual(nml['run']['label'], 'C')

        # Add same-named groups back
        wo_add = f90nml.WorkOrder('v4', oid='WO-12', ops=[
            f90nml.InsertOp('run', 0, nml={'label': 'E', 'gain': 5.0}),
            f90nml.InsertOp('run', 0, nml={'label': 'F', 'gain': 6.0}),
        ])
        result = self.arch.merge('v4', [wo_add], version='v5')
        self.assertTrue(result.ok)
        nml = result.namelist()
        self.assertEqual([g['label'] for g in nml['run']],
                         ['E', 'F', 'C'])

        # C kept its identity through the shrink and regrowth
        self.assertEqual(self.arch.uid('v5', 'run', 2), 'v1::run[2]')

        # Old tickets still locate their original occurrences: 乙's edit
        # targets B and 丙's edit targets D, never the regrown E or F.
        wo_bing = f90nml.WorkOrder('v2', oid='WO-3', author='bing', ops=[
            f90nml.SetOp('run', 1, 'gain', 4.5),
        ])
        result = self.arch.merge('v5', [self.wo_yi, wo_bing])
        self.assertFalse(result.ok)
        self.assertEqual(sorted(h['order'] for h in result.held),
                         ['WO-2', 'WO-3'])

        # Re-running the original merge reproduces the same document
        first = self.arch.merge('v1', [self.wo_jia, self.wo_yi, wo_bing])
        second = self.arch.merge('v1', [self.wo_jia, self.wo_yi, wo_bing])
        self.assertTrue(first.ok)
        self.assertEqual(first.text, second.text)

    def test_held_work_orders(self):
        # An edit only recognises occurrences found in its own version
        wo_bad = f90nml.WorkOrder('v1', oid='WO-13', ops=[
            f90nml.SetOp('run', 5, 'gain', 0.0),
        ])
        result = self.arch.merge('v1', [wo_bad])
        self.assertFalse(result.ok)
        self.assertEqual(result.held[0]['order'], 'WO-13')

        # Tickets against unregistered versions cannot be resolved
        wo_unknown = f90nml.WorkOrder('v99', oid='WO-14', ops=[
            f90nml.SetOp('run', 0, 'gain', 0.0),
        ])
        result = self.arch.merge('v1', [wo_unknown])
        self.assertFalse(result.ok)
        self.assertEqual(result.held[0]['order'], 'WO-14')

        # Invalid insert text is held as well
        wo_bad_insert = f90nml.WorkOrder('v1', oid='WO-15', ops=[
            f90nml.InsertOp('run', 0, text='&run /\n&run /\n'),
        ])
        result = self.arch.merge('v1', [wo_bad_insert])
        self.assertFalse(result.ok)
        self.assertEqual(result.held[0]['order'], 'WO-15')

    def test_insert_text_and_comments(self):
        text = "! new schedule\n&run\n    label = 'D'\n    gain = 4.0\n/\n"
        wo = f90nml.WorkOrder('v1', oid='WO-16', ops=[
            f90nml.InsertOp('run', 2, text=text),
        ])
        result = self.arch.merge('v1', [wo])
        self.assertTrue(result.ok)
        self.assertIn(text, result.text)
        nml = result.namelist()
        self.assertEqual([g['label'] for g in nml['run']],
                         ['A', 'B', 'D', 'C'])

    def test_insert_before_inserted_group(self):
        self.make_v2()

        # A ticket against v2 inserts E before D (itself an inserted
        # group), and another edits the inserted D
        wo_e = f90nml.WorkOrder('v2', oid='WO-17', ops=[
            f90nml.InsertOp('run', 1, nml={'label': 'E', 'gain': 5.0}),
        ])
        wo_d = f90nml.WorkOrder('v2', oid='WO-18', ops=[
            f90nml.SetOp('run', 1, 'gain', 4.5),
        ])
        result = self.arch.merge('v1', [self.wo_jia, wo_e, wo_d])
        self.assertTrue(result.ok)
        nml = result.namelist()
        runs = nml['run']
        self.assertEqual([g['label'] for g in runs],
                         ['B', 'E', 'D', 'C'])
        self.assertEqual(runs[2]['gain'], 4.5)

    def test_other_groups_untouched(self):
        # Edits to one group never rewrite the text of other groups
        wo = f90nml.WorkOrder('v1', oid='WO-19', ops=[
            f90nml.SetOp('config', 0, 'steps', 20),
        ])
        result = self.arch.merge('v1', [wo])
        self.assertTrue(result.ok)
        self.assertIn('steps = 20', result.text)
        self.assertIn("&run\n    label = 'A'\n    gain = 1.0\n/",
                      result.text)
        self.assertIn('! run plan header', result.text)

    def test_merge_result_write(self):
        result = self.arch.merge('v1', [self.wo_yi])
        self.assertTrue(result.ok)

        result.write('merge_write.nml')
        with self.assertRaises(IOError):
            result.write('merge_write.nml')
        result.write('merge_write.nml', force=True)
        try:
            nml = f90nml.read('merge_write.nml')
            self.assertEqual(nml['run'][1]['gain'], 2.5)
        finally:
            os.remove('merge_write.nml')

        # A failed merge has no namelist to write
        wo_bad = f90nml.WorkOrder('v1', oid='WO-20', ops=[
            f90nml.SetOp('run', 9, 'gain', 0.0),
        ])
        failed = self.arch.merge('v1', [wo_bad])
        with self.assertRaises(ValueError):
            failed.namelist()
        with self.assertRaises(ValueError):
            failed.write('merge_failed.nml')

    def test_out_path_and_module_entry(self):
        # f90nml.merge is the module-level entry point
        result = f90nml.merge(self.arch, 'v1', [self.wo_yi],
                              out_path='merge_entry.nml')
        self.assertTrue(result.ok)
        try:
            nml = f90nml.read('merge_entry.nml')
            self.assertEqual(nml['run'][1]['gain'], 2.5)
        finally:
            os.remove('merge_entry.nml')

        # A single work order is accepted without a list
        result = f90nml.merge(self.arch, 'v1', self.wo_yi)
        self.assertTrue(result.ok)

    def test_existing_patch_behaviour(self):
        # f90nml.patch keeps its per-group behaviour
        out = StringIO()
        nml = f90nml.patch(StringIO(BASE_TEXT),
                           {'run': {'gain': 9.9}}, out)
        self.assertIn('gain = 9.9', out.getvalue())
        self.assertIn('! note before B', out.getvalue())


if __name__ == '__main__':
    unittest.main()
