import json
import os
import shutil
import tempfile
import unittest

import pywavefront
from pywavefront import exporter


# Two disjoint identical darts. Piece 1 is registered A,B,C,D with
# A=(0,0) B=(3,0) C=(1,1) D=(0,3); piece 2 is translated by (10,0) and
# registered starting from the corresponding B,C,D,A.
TWO_PIECES_OBJ = """\
v 0.0 0.0 0.0
v 3.0 0.0 0.0
v 1.0 1.0 0.0
v 0.0 3.0 0.0
v 10.0 0.0 0.0
v 13.0 0.0 0.0
v 11.0 1.0 0.0
v 10.0 3.0 0.0
vt 0.0 0.0
vt 1.0 0.0
vt 0.5 0.5
vt 0.0 1.0
vt 0.0 0.0
vt 1.0 0.0
vt 0.5 0.5
vt 0.0 1.0
vn 0.0 0.0 1.0
f 1/1/1 2/2/1 3/3/1 4/4/1
f 6/6/1 7/7/1 8/8/1 5/5/1
"""


def _piece_obj(vertices, face):
    lines = ['v {} {} 0.0'.format(x, y) for x, y in vertices]
    lines += ['vt 0.0 0.0', 'vt 1.0 0.0', 'vt 0.5 0.5', 'vt 0.0 1.0']
    lines.append('vn 0.0 0.0 1.0')
    lines.append('f ' + ' '.join('{0}/{0}/1'.format(i) for i in face))
    return '\n'.join(lines) + '\n'


# Piece 1 alone, registered A,B,C,D.
PIECE1_OBJ = _piece_obj(
    [(0.0, 0.0), (3.0, 0.0), (1.0, 1.0), (0.0, 3.0)], [1, 2, 3, 4])
# Piece 2 alone, translated by (10,0) and registered from B,C,D,A.
PIECE2_OBJ = _piece_obj(
    [(10.0, 0.0), (13.0, 0.0), (11.0, 1.0), (10.0, 3.0)], [2, 3, 4, 1])


def copies_obj(count):
    """Many translated duplicates of the dart, each with its own corners."""
    lines = []
    for k in range(count):
        dx = 10.0 * k
        for x, y in ((0.0, 0.0), (3.0, 0.0), (1.0, 1.0), (0.0, 3.0)):
            lines.append('v {} {} 0.0'.format(x + dx, y))
        base = 4 * k
        lines.append('f {} {} {} {}'.format(base + 1, base + 2, base + 3, base + 4))
    return '\n'.join(lines) + '\n'


class ExporterTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='pywavefront-exporter-')
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def write(self, name, content):
        path = os.path.join(self.tmp, name)
        with open(path, 'w', encoding='utf-8') as handle:
            handle.write(content)
        return path

    def write_two_pieces(self):
        return self.write('two_pieces.obj', TWO_PIECES_OBJ)

    def write_approval(self, groups, name='approval.json'):
        return self.write(name, json.dumps({'groups': groups}))

    def run_exporter(self, obj_path, groups):
        approval = self.write_approval(groups)
        output = os.path.join(self.tmp, 'delivery.obj')
        report, code = exporter.run(obj_path, approval, output)
        return report, code, output


class TestRotations(ExporterTestCase):
    def test_piece1_alone_rotation_0(self):
        obj = self.write('piece1.obj', PIECE1_OBJ)
        report, code, _ = self.run_exporter(obj, [
            {'name': 'g', 'faces': [0], 'rotations': [0, 1]}])
        self.assertEqual(code, 0)
        self.assertEqual(report['groups'][0]['rotation'], 0)
        self.assertEqual(report['stats']['f_lines'], 1)
        self.assertEqual(report['groups'][0]['faces'][0]['out_corners'], [[0, 1, 2, 3]])

    def test_piece2_alone_rotation_1(self):
        obj = self.write('piece2.obj', PIECE2_OBJ)
        report, code, _ = self.run_exporter(obj, [
            {'name': 'g', 'faces': [0], 'rotations': [0, 1]}])
        self.assertEqual(code, 0)
        self.assertEqual(report['groups'][0]['rotation'], 1)
        self.assertEqual(report['groups'][0]['faces'][0]['out_corners'], [[1, 2, 3, 0]])

    def test_both_pieces_whole_have_no_common_rotation(self):
        obj = self.write_two_pieces()
        report, code, _ = self.run_exporter(obj, [
            {'name': 'g', 'faces': [0, 1], 'rotations': [0, 1]}])
        self.assertEqual(code, 2)
        self.assertEqual(report['status'], 'infeasible')
        evidence = {e['face']: e['valid_rotations']
                    for e in report['groups'][0]['evidence']}
        # Two mutually incompatible rotation evidences.
        self.assertEqual(evidence, {0: [0], 1: [1]})


class TestSplitDelivery(ExporterTestCase):
    def approval_groups(self):
        return [{
            'name': 'g',
            'faces': [0, 1],
            'rotations': [0, 1],
            'splits': [{'face': 0, 'diagonal': [0, 2], 'first': [0, 2]}],
        }]

    def test_group_split_delivery(self):
        obj = self.write_two_pieces()
        report, code, output = self.run_exporter(obj, self.approval_groups())
        self.assertEqual(code, 0)
        self.assertEqual(report['status'], 'ok')
        group = report['groups'][0]
        self.assertEqual(group['rotation'], 1)
        # Piece 1 delivers two triangles, piece 2 one quad: three f lines.
        self.assertEqual(report['stats']['f_lines'], 3)
        self.assertEqual(group['faces'][0]['decision'], 'split')
        self.assertEqual(group['faces'][0]['out_corners'], [[1, 2, 0], [3, 0, 2]])
        self.assertEqual(group['faces'][1]['decision'], 'whole')
        self.assertEqual(group['faces'][1]['out_corners'], [[1, 2, 3, 0]])

        with open(output, 'r', encoding='utf-8') as handle:
            f_lines = [l.strip() for l in handle if l.startswith('f ')]
        self.assertEqual(f_lines, [
            'f 2/2/1 3/3/1 1/1/1',
            'f 4/4/1 1/1/1 3/3/1',
            'f 7/7/1 8/8/1 5/5/1 6/6/1',
        ])

    def test_delivery_reopens_with_stock_reader(self):
        obj = self.write_two_pieces()
        _, code, output = self.run_exporter(obj, self.approval_groups())
        self.assertEqual(code, 0)
        # The normal reading entry reopens the delivery.
        scene = pywavefront.Wavefront(output)
        self.assertEqual(len(scene.vertices), 8)
        collected = pywavefront.Wavefront(output, collect_faces=True)
        faces = [t for mesh in collected.mesh_list for t in mesh.faces]
        # Two delivered triangles plus the quad expanded by the frozen fan rule.
        self.assertEqual(faces, [[1, 2, 0], [3, 0, 2], [6, 7, 4], [5, 6, 4]])
        # Expanded vertex attributes stay aligned with the signed-off corners.
        material = collected.mesh_list[0].materials[0]
        self.assertEqual(material.vertex_format, 'T2F_N3F_V3F')
        self.assertEqual(len(material.vertices), 4 * 3 * 8)

    def test_every_triangle_traces_back(self):
        obj = self.write_two_pieces()
        report, code, _ = self.run_exporter(obj, self.approval_groups())
        self.assertEqual(code, 0)
        triangles = [t for face in report['out_faces'] for t in face['triangles']]
        self.assertEqual(len(triangles), 4)
        for tri in triangles:
            self.assertIn(tri['source_face'], (0, 1))
            self.assertEqual(len(tri['source_corners']), 3)
            for corner in tri['source_corners']:
                self.assertIn(corner, range(4))

    def test_validation_checks_all_pass(self):
        obj = self.write_two_pieces()
        report, code, _ = self.run_exporter(obj, self.approval_groups())
        self.assertEqual(code, 0)
        checks = report['validation']['checks']
        self.assertTrue(all(checks.values()), checks)
        self.assertEqual(report['validation']['problems'], [])


class TestPlanningRules(ExporterTestCase):
    def test_split_not_used_when_whole_works(self):
        # Fewest f lines wins: an approved split stays unused when the
        # whole face already fits the group rotation.
        obj = self.write('piece1.obj', PIECE1_OBJ)
        report, code, _ = self.run_exporter(obj, [{
            'name': 'g',
            'faces': [0],
            'rotations': [0, 1],
            'splits': [{'face': 0, 'diagonal': [0, 2]}],
        }])
        self.assertEqual(code, 0)
        self.assertEqual(report['stats']['f_lines'], 1)
        self.assertEqual(report['groups'][0]['faces'][0]['decision'], 'whole')

    def test_rotation_tie_prefers_approval_order(self):
        # Rotations 0 and 2 both fan inside the dart; approval order breaks
        # the tie.
        obj = self.write('piece1.obj', PIECE1_OBJ)
        report, code, _ = self.run_exporter(obj, [
            {'name': 'g', 'faces': [0], 'rotations': [2, 0]}])
        self.assertEqual(code, 0)
        self.assertEqual(report['groups'][0]['rotation'], 2)

    def test_many_duplicate_outlines(self):
        obj = self.write('copies.obj', copies_obj(25))
        report, code, output = self.run_exporter(obj, [
            {'name': 'g', 'faces': list(range(25)), 'rotations': [0, 1]}])
        self.assertEqual(code, 0)
        self.assertEqual(report['stats']['f_lines'], 25)
        self.assertEqual(report['stats']['triangles'], 50)
        scene = pywavefront.Wavefront(output, collect_faces=True)
        self.assertEqual(sum(len(m.faces) for m in scene.mesh_list), 50)


class TestValidation(ExporterTestCase):
    @staticmethod
    def fresh_checks():
        return {'orientation': True, 'boundary': True, 'area': True,
                'containment': True, 'no_overlap': True}

    def test_tampered_delivery_is_rejected(self):
        obj = self.write_two_pieces()
        model = exporter.SourceModel(obj)
        cache = exporter.GeometryCache()
        groups = exporter.load_approval({
            'groups': [{'name': 'g', 'faces': [0, 1], 'rotations': [0, 1],
                        'splits': [{'face': 0, 'diagonal': [0, 2]}]}]}, model)
        plans = [exporter.plan_group(g, model, cache) for g in groups]
        output = os.path.join(self.tmp, 'delivery.obj')
        exporter.write_delivery(model, plans, output)
        good = exporter.validate_delivery(model, plans, output)
        self.assertTrue(good['ok'], good['problems'])

        # Fan the first dart from B: the diagonal B-D crosses the notch.
        # The reversed notch triangle keeps the signed area sum equal, so
        # the area check alone cannot catch this; orientation and
        # containment do.
        checks = self.fresh_checks()
        problems = []
        exporter._validate_face(model, 0, [(1, 2, 3), (1, 3, 0)], checks, problems)
        self.assertFalse(checks['orientation'])
        self.assertFalse(checks['containment'])
        self.assertTrue(problems)

    def test_area_sum_alone_is_not_enough(self):
        # (A,B,D) covers the notch too; (D,B,C) subtracts it back reversed.
        # Signed area sum and even the canceled boundary match the outline,
        # yet the pair is invalid: orientation, containment, and overlap
        # checks must reject it.
        obj = self.write_two_pieces()
        model = exporter.SourceModel(obj)
        checks = self.fresh_checks()
        problems = []
        exporter._validate_face(model, 0, [(0, 1, 3), (3, 1, 2)], checks, problems)
        self.assertTrue(checks['area'])
        self.assertTrue(checks['boundary'])
        self.assertFalse(checks['orientation'])
        self.assertFalse(checks['containment'])
        self.assertFalse(checks['no_overlap'])
        self.assertTrue(problems)


class TestCli(ExporterTestCase):
    def test_main_end_to_end(self):
        obj = self.write_two_pieces()
        approval = self.write_approval([{
            'name': 'g',
            'faces': [0, 1],
            'rotations': [0, 1],
            'splits': [{'face': 0, 'diagonal': [0, 2], 'first': [0, 2]}],
        }])
        output = os.path.join(self.tmp, 'delivery.obj')
        report_path = os.path.join(self.tmp, 'report.json')
        code = exporter.main([obj, '--approval', approval,
                              '--output', output, '--report', report_path])
        self.assertEqual(code, 0)
        with open(report_path, 'r', encoding='utf-8') as handle:
            report = json.load(handle)
        self.assertEqual(report['status'], 'ok')
        self.assertEqual(report['stats']['f_lines'], 3)
        self.assertTrue(os.path.exists(output))

    def test_main_infeasible_exit_code(self):
        obj = self.write_two_pieces()
        approval = self.write_approval([
            {'name': 'g', 'faces': [0, 1], 'rotations': [0, 1]}])
        output = os.path.join(self.tmp, 'delivery.obj')
        report_path = os.path.join(self.tmp, 'report.json')
        code = exporter.main([obj, '--approval', approval,
                              '--output', output, '--report', report_path])
        self.assertEqual(code, 2)
        with open(report_path, 'r', encoding='utf-8') as handle:
            report = json.load(handle)
        self.assertEqual(report['status'], 'infeasible')
        self.assertFalse(os.path.exists(output))

    def test_approval_must_cover_every_face(self):
        obj = self.write_two_pieces()
        approval = self.write_approval([
            {'name': 'g', 'faces': [0], 'rotations': [0]}])
        output = os.path.join(self.tmp, 'delivery.obj')
        code = exporter.main([obj, '--approval', approval, '--output', output])
        self.assertEqual(code, 1)


if __name__ == '__main__':
    unittest.main()
