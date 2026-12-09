"""Tests for graphtage.csvfix: joint CSV correction across two dialects."""

import csv
import io
import itertools
import json
import os
import random
import sys
import unittest
from tempfile import TemporaryDirectory

from graphtage.csvfix import (
    CellEdit,
    ConflictError,
    CSVDialectError,
    Dialect,
    PartySpec,
    _parse_events,
    _parse_single_field,
    apply_plan,
    fix_csv,
    iter_fields,
    main,
    parse_records,
    plan_correction,
    verify_correction,
)

EXCEL = Dialect()
SEMI = Dialect(delimiter=';')
SQUOTE = Dialect(quotechar="'")
ESC = Dialect(escapechar='\\')
NOQUOTE = Dialect(quotechar=None, escapechar='\\')


def write(path, data: bytes):
    with open(path, 'wb') as f:
        f.write(data)


def csv_module_records(path, dialect: Dialect):
    with open(path, newline='', encoding=dialect.encoding) as f:
        return list(csv.reader(f, **dialect.csv_kwargs()))


class TestParser(unittest.TestCase):
    """The position-tracking parser must reproduce CPython's csv reader exactly."""

    def check(self, data: bytes, dialect: Dialect = EXCEL):
        with TemporaryDirectory() as td:
            path = os.path.join(td, 'f.csv')
            write(path, data)
            expected = csv_module_records(path, dialect)
            actual = parse_records(path, dialect)
            self.assertEqual(expected, actual, f'{data!r} under {dialect}')
            return actual

    def test_directed_cases(self):
        self.check(b'')
        self.check(b'\n')
        self.check(b'\n\n\n')
        self.check(b'a,b\n')
        self.check(b'a,b')
        self.check(b'a,\n')
        self.check(b'a\n\n')
        self.check(b'a\n\nb\n')
        self.check(b',,')
        self.check(b',\n,')
        self.check(b'"",')
        self.check(b'"a"b,c')
        self.check(b'"a""b"')
        self.check(b'"a""b"', Dialect(doublequote=False))
        self.check(b'"a')
        self.check(b'"a\nb",c\nd,e')
        self.check(b' "a" ,b', Dialect(skipinitialspace=True))
        self.check(b'a\rb\r\nc\n')
        self.check(b'"a"x"y",z')
        self.check(b'a"b",c')
        self.check(b'"a" ,b')
        self.check(b'"q""",w')
        self.check(b'a\\\nb', ESC)
        self.check(b'a\\', ESC)
        self.check(b'"a\\"', ESC)
        self.check(b'"a\\"\nb', ESC)
        self.check(b'a\\,b\n', ESC)
        self.check(b'"a\\\nb",c', ESC)
        self.check(b'a\x00b')
        self.check(b'a\\\x00b', ESC)
        self.check(b'"multi\r\nline",x')
        self.check(b'no quotes here,x', NOQUOTE)
        self.check(b'a\\,b', NOQUOTE)
        self.check(b'a;";";c', SEMI)
        self.check(b'\xef\xbb\xbfa,b')
        self.check(b'  a', Dialect(skipinitialspace=True))
        self.check(b'trailing,spaces  ,x\n')
        self.check(b'"ends with quote""",x')
        self.check(b'cell,"multi\nline"\nlast,row\n')

    def test_strict_errors(self):
        with TemporaryDirectory() as td:
            path = os.path.join(td, 'f.csv')
            write(path, b'"a"x\n')
            with self.assertRaises(CSVDialectError):
                parse_records(path, Dialect(strict=True))

    def test_spans_cover_fields(self):
        data = b'a,"b,c",d\n\n"e""f",g,h\nlast,"x\ny"'
        with TemporaryDirectory() as td:
            path = os.path.join(td, 'f.csv')
            write(path, data)
            fields = list(iter_fields(path, EXCEL))
            # spans are ordered and non-overlapping
            for prev, cur in itertools.pairwise(fields):
                self.assertLessEqual(prev.end, cur.start)
            # every field's raw span re-parses to the same value in isolation
            for fld in fields:
                raw = data[fld.start:fld.end]
                self.assertEqual(_parse_single_field(raw, EXCEL), fld.value,
                                 f'field {(fld.row, fld.col)} raw {raw!r}')
            # delimiters sit between consecutive fields of a row
            by_row = {}
            for fld in fields:
                by_row.setdefault(fld.row, []).append(fld)
            for row_fields in by_row.values():
                for prev, cur in itertools.pairwise(row_fields):
                    self.assertEqual(data[prev.end:cur.start], b',')

    def test_fuzz_against_csv_module(self):
        rng = random.Random(20261209)
        dialects = [
            EXCEL,
            SEMI,
            SQUOTE,
            ESC,
            Dialect(escapechar='\\', doublequote=False),
            NOQUOTE,
            Dialect(skipinitialspace=True),
            Dialect(delimiter=';', quotechar="'", escapechar='\\', skipinitialspace=True),
        ]
        alphabet = ['a', 'b', 'x', ',', ';', '"', "'", '\\', ' ', '\r', '\n', 'é']
        for _ in range(300):
            dialect = rng.choice(dialects)
            delim = dialect.delimiter
            rows = []
            for _ in range(rng.randrange(0, 5)):
                nfields = rng.randrange(0, 4)
                fields = []
                for _ in range(nfields):
                    value = ''.join(rng.choice(alphabet) for _ in range(rng.randrange(0, 5)))
                    style = rng.randrange(0, 3)
                    if style == 0:
                        fields.append(value)
                    elif style == 1 and dialect.quotechar:
                        q = dialect.quotechar
                        fields.append(q + value + q)
                    else:
                        if dialect.escapechar and value:
                            pos = rng.randrange(0, len(value))
                            value = value[:pos] + dialect.escapechar + value[pos:]
                        fields.append(value)
                rows.append(delim.join(fields))
            terminator = rng.choice(['\n', '\r\n', '\r'])
            text = terminator.join(rows)
            if rows and rng.random() < 0.5:
                text += terminator
            data = text.encode('utf-8')
            with TemporaryDirectory() as td:
                path = os.path.join(td, 'f.csv')
                write(path, data)
                try:
                    expected = csv_module_records(path, dialect)
                except csv.Error:
                    continue
                self.assertEqual(expected, parse_records(path, dialect),
                                 f'{data!r} under {dialect}')

    def test_large_field_spills(self):
        big = 'x' * (3 * 1024 * 1024)
        data = ('a,"' + big + '\nstill",z\n').encode()
        with TemporaryDirectory() as td:
            path = os.path.join(td, 'f.csv')
            write(path, data)
            self.assertEqual([['a', big + '\nstill', 'z']], parse_records(path, EXCEL))
            fields = list(iter_fields(path, EXCEL))
            self.assertEqual(fields[1].value, (big + '\nstill').encode())
            self.assertEqual(fields[1].start, 2)
            self.assertEqual(data[fields[1].start:fields[1].end], b'"' + (big + '\nstill').encode() + b'"')


class TestJointCorrection(unittest.TestCase):
    def run_fix(self, original: bytes, party_a: PartySpec, party_b: PartySpec):
        td = TemporaryDirectory()
        self.addCleanup(td.cleanup)
        orig = os.path.join(td.name, 'orig.csv')
        out = os.path.join(td.name, 'out.csv')
        write(orig, original)
        result = fix_csv(orig, out, party_a, party_b)
        with open(out, 'rb') as f:
            corrected = f.read()
        return result, orig, out, corrected

    def test_same_dialect_disjoint_edits(self):
        original = b'name,amount,note\nalpha,100,ok\nbeta,200,ok\ngamma,300,"keep\nthis"\n'
        pa = PartySpec(EXCEL, (CellEdit(1, 1, '150', old='100'),))
        pb = PartySpec(EXCEL, (CellEdit(2, 2, 'done'),))
        result, orig, out, corrected = self.run_fix(original, pa, pb)
        self.assertEqual('ok', result['status'])
        self.assertEqual(2, result['replacements'])
        records = parse_records(out, EXCEL)
        self.assertEqual(records[1], ['alpha', '150', 'ok'])
        self.assertEqual(records[2], ['beta', '200', 'done'])
        self.assertEqual(records[3], ['gamma', '300', 'keep\nthis'])
        self.assertEqual(records[0], ['name', 'amount', 'note'])
        # only the two cell spans may differ
        self.assertEqual(corrected, b'name,amount,note\nalpha,150,ok\nbeta,200,done\ngamma,300,"keep\nthis"\n')
        report = verify_correction(orig, out, pa, pb)
        self.assertTrue(report['ok'], report)
        self.assertTrue(report['bytes_preserved'])

    def test_shared_span_joint_encoding(self):
        # Party A reads "a" as the value a; party B (quotechar ') reads the raw bytes "a".
        original = b'x,"a",y\n'
        pa = PartySpec(EXCEL, (CellEdit(0, 1, 'b'),))
        pb = PartySpec(SQUOTE, (CellEdit(0, 1, '"b"'),))
        result, orig, out, corrected = self.run_fix(original, pa, pb)
        self.assertEqual('ok', result['status'])
        self.assertEqual(corrected, b'x,"b",y\n')
        self.assertEqual(parse_records(out, EXCEL)[0][1], 'b')
        self.assertEqual(parse_records(out, SQUOTE)[0][1], '"b"')
        self.assertTrue(verify_correction(orig, out, pa, pb)['ok'])

    def test_display_equivalent_cells(self):
        # "a" and a display identically; the correction rewrites one form to the other.
        original = b'h1,h2\nv1,"a"\nv2,a\nv3,"x\ny"\n'
        pa = PartySpec(EXCEL, (CellEdit(2, 1, 'b'),))
        pb = PartySpec(SQUOTE, (CellEdit(1, 1, 'a'), CellEdit(2, 1, 'b')))
        result, orig, out, corrected = self.run_fix(original, pa, pb)
        self.assertEqual('ok', result['status'])
        self.assertEqual(corrected, b'h1,h2\nv1,a\nv2,b\nv3,"x\ny"\n')
        # party A: value of (1,1) is still 'a' even though its bytes changed
        self.assertEqual(parse_records(out, EXCEL)[1][1], 'a')
        self.assertEqual(parse_records(out, EXCEL)[2][1], 'b')
        self.assertEqual(parse_records(out, EXCEL)[3][1], 'x\ny')
        # party B sees the embedded newline as a record break
        self.assertEqual(parse_records(out, SQUOTE)[1][1], 'a')
        report = verify_correction(orig, out, pa, pb)
        self.assertTrue(report['ok'], report)

    def test_fewest_modified_bytes_wins(self):
        original = b'k,x\n'
        pa = PartySpec(EXCEL, (CellEdit(0, 1, 'y'),))
        pb = PartySpec(EXCEL, (CellEdit(0, 1, 'y'),))
        td = TemporaryDirectory()
        self.addCleanup(td.cleanup)
        orig = os.path.join(td.name, 'o.csv')
        write(orig, original)
        plan = plan_correction(orig, pa, pb)
        self.assertEqual(1, len(plan.replacements))
        # 'y' (1 changed byte) beats the quoted '"y"' encoding
        self.assertEqual(plan.replacements[0].data, b'y')
        self.assertEqual(1, plan.changed_bytes)

    def test_noop_edit_keeps_bytes(self):
        original = b'a,"b",c\n'
        pa = PartySpec(EXCEL, (CellEdit(0, 1, 'b'),))
        pb = PartySpec(EXCEL, ())
        td = TemporaryDirectory()
        self.addCleanup(td.cleanup)
        orig = os.path.join(td.name, 'o.csv')
        write(orig, original)
        plan = plan_correction(orig, pa, pb)
        self.assertEqual([], plan.replacements)
        self.assertEqual(0, plan.changed_bytes)

    def test_conflict_unapproved_overlap(self):
        # A's approved cell b;c overlaps B's (delimiter ';') unapproved cell a,b.
        original = b'a,b;c\n'
        pa = PartySpec(EXCEL, (CellEdit(0, 1, 'X'),))
        pb = PartySpec(SEMI, ())
        td = TemporaryDirectory()
        self.addCleanup(td.cleanup)
        orig = os.path.join(td.name, 'o.csv')
        out = os.path.join(td.name, 'out.csv')
        write(orig, original)
        with self.assertRaises(ConflictError) as ctx:
            fix_csv(orig, out, pa, pb)
        report = ctx.exception.report
        self.assertEqual('conflict', report['status'])
        self.assertIn('segment', report)
        seg = report['segment']
        self.assertEqual(original[seg['start']:seg['end']], b'b;c')
        # the evidence explains both parties' views of the conflicting bytes
        a_cells = {(c['row'], c['col']): c for c in report['party_a']['cells']}
        b_cells = {(c['row'], c['col']): c for c in report['party_b']['cells']}
        self.assertEqual(a_cells[(0, 1)]['value'], 'b;c')
        self.assertTrue(a_cells[(0, 1)]['approved'])
        self.assertEqual(b_cells[(0, 0)]['value'], 'a,b')
        self.assertFalse(b_cells[(0, 0)]['approved'])
        self.assertFalse(os.path.exists(out))

    def test_conflict_missing_cell(self):
        original = b'a,b\n'
        pa = PartySpec(EXCEL, (CellEdit(5, 0, 'x'),))
        pb = PartySpec(EXCEL, ())
        td = TemporaryDirectory()
        self.addCleanup(td.cleanup)
        orig = os.path.join(td.name, 'o.csv')
        write(orig, original)
        with self.assertRaises(ConflictError) as ctx:
            plan_correction(orig, pa, pb)
        self.assertIn('missing_cells', ctx.exception.report)

    def test_conflict_signed_old_mismatch(self):
        original = b'a,b\n'
        pa = PartySpec(EXCEL, (CellEdit(0, 1, 'x', old='not-b'),))
        pb = PartySpec(EXCEL, ())
        td = TemporaryDirectory()
        self.addCleanup(td.cleanup)
        orig = os.path.join(td.name, 'o.csv')
        write(orig, original)
        with self.assertRaises(ConflictError) as ctx:
            plan_correction(orig, pa, pb)
        self.assertEqual('not-b', ctx.exception.report['signed_old'])

    def test_verify_detects_tampering(self):
        original = b'a,1,x\nb,2,y\n'
        pa = PartySpec(EXCEL, (CellEdit(0, 1, '10'),))
        pb = PartySpec(EXCEL, ())
        _, orig, out, corrected = self.run_fix(original, pa, pb)
        self.assertTrue(verify_correction(orig, out, pa, pb)['ok'])
        # tamper with an unapproved cell
        with open(out, 'wb') as f:
            f.write(corrected.replace(b'x', b'X'))
        report = verify_correction(orig, out, pa, pb)
        self.assertFalse(report['ok'])
        kinds = {p['kind'] for p in report['problems']}
        self.assertIn('unapproved-change', kinds)
        # tamper with the approved value
        with open(out, 'wb') as f:
            f.write(corrected.replace(b'10', b'11'))
        report = verify_correction(orig, out, pa, pb)
        self.assertFalse(report['ok'])
        kinds = {p['kind'] for p in report['problems']}
        self.assertIn('approved-value-mismatch', kinds)
        # flip a byte outside any cell span (the line ending)
        with open(out, 'wb') as f:
            f.write(corrected.replace(b'\nb', b'\r\nb'))
        report = verify_correction(orig, out, pa, pb)
        self.assertFalse(report['ok'])
        self.assertFalse(report['bytes_preserved'])

    def test_apply_plan_streams(self):
        original = b'a,1\nb,2\n'
        pa = PartySpec(EXCEL, (CellEdit(1, 1, '20'),))
        pb = PartySpec(EXCEL, ())
        td = TemporaryDirectory()
        self.addCleanup(td.cleanup)
        orig = os.path.join(td.name, 'o.csv')
        out = os.path.join(td.name, 'out.csv')
        write(orig, original)
        plan = plan_correction(orig, pa, pb)
        apply_plan(orig, plan, out)
        with open(out, 'rb') as f:
            self.assertEqual(f.read(), b'a,1\nb,20\n')

    def test_empty_file_and_empty_cells(self):
        original = b'a,,\n'
        pa = PartySpec(EXCEL, (CellEdit(0, 1, 'filled'),))
        pb = PartySpec(EXCEL, ())
        _, orig, out, corrected = self.run_fix(original, pa, pb)
        self.assertEqual(corrected, b'a,filled,\n')
        self.assertTrue(verify_correction(orig, out, pa, pb)['ok'])

    def test_quoted_value_with_delimiter_and_newline(self):
        original = b'a,1\nb,2\n'
        pa = PartySpec(EXCEL, (CellEdit(1, 1, 'x,y\nz'),))
        pb = PartySpec(EXCEL, ())
        _, orig, out, corrected = self.run_fix(original, pa, pb)
        self.assertEqual(corrected, b'a,1\nb,"x,y\nz"\n')
        self.assertEqual(parse_records(out, EXCEL)[1][1], 'x,y\nz')
        self.assertTrue(verify_correction(orig, out, pa, pb)['ok'])

    def test_conflict_embedded_newline_for_other_party(self):
        # A's approved value needs an embedded newline, which party B (quotechar ') would
        # read as a record break: no joint correction exists.
        original = b'a,1\nb,2\n'
        pa = PartySpec(EXCEL, (CellEdit(1, 1, 'x\ny'),))
        pb = PartySpec(SQUOTE, ())
        td = TemporaryDirectory()
        self.addCleanup(td.cleanup)
        orig = os.path.join(td.name, 'o.csv')
        out = os.path.join(td.name, 'out.csv')
        write(orig, original)
        with self.assertRaises(ConflictError) as ctx:
            fix_csv(orig, out, pa, pb)
        self.assertEqual('conflict', ctx.exception.report['status'])
        self.assertFalse(os.path.exists(out))

    def test_cross_dialect_joint_success(self):
        # delimiter ',' vs ';', shared quote char: disjoint cells, both structures preserved.
        original = b'a,1;x\nb,2;y\n'
        pa = PartySpec(EXCEL, (CellEdit(1, 0, 'B'),))
        pb = PartySpec(Dialect(delimiter=';'), (CellEdit(0, 1, 'X'),))
        result, orig, out, corrected = self.run_fix(original, pa, pb)
        self.assertEqual('ok', result['status'])
        self.assertEqual(corrected, b'a,1;X\nB,2;y\n')
        self.assertEqual(parse_records(out, EXCEL)[1], ['B', '2;y'])
        self.assertEqual(parse_records(out, Dialect(delimiter=';'))[0], ['a,1', 'X'])
        self.assertTrue(verify_correction(orig, out, pa, pb)['ok'])


class TestCLI(unittest.TestCase):
    def test_apply_and_verify_cli(self):
        with TemporaryDirectory() as td:
            orig = os.path.join(td, 'orig.csv')
            out = os.path.join(td, 'out.csv')
            write(orig, b'a,1\nb,2\n')
            party = {'dialect': {'delimiter': ','}, 'edits': [{'row': 1, 'col': 1, 'value': '20'}]}
            pa_path = os.path.join(td, 'a.json')
            pb_path = os.path.join(td, 'b.json')
            with open(pa_path, 'w') as f:
                json.dump(party, f)
            with open(pb_path, 'w') as f:
                json.dump({'dialect': {}, 'edits': []}, f)
            rc = main(['apply', '--original', orig, '--output', out,
                       '--party-a', pa_path, '--party-b', pb_path])
            self.assertEqual(0, rc)
            rc = main(['verify', '--original', orig, '--corrected', out,
                       '--party-a', pa_path, '--party-b', pb_path])
            self.assertEqual(0, rc)
            # verify must reject a corrupted file
            with open(out, 'wb') as f:
                f.write(b'a,1\nb,21\n')
            rc = main(['verify', '--original', orig, '--corrected', out,
                       '--party-a', pa_path, '--party-b', pb_path])
            self.assertEqual(1, rc)

    def test_apply_conflict_exit_code(self):
        with TemporaryDirectory() as td:
            orig = os.path.join(td, 'orig.csv')
            out = os.path.join(td, 'out.csv')
            write(orig, b'a,b;c\n')
            pa_path = os.path.join(td, 'a.json')
            pb_path = os.path.join(td, 'b.json')
            with open(pa_path, 'w') as f:
                json.dump({'dialect': {}, 'edits': [{'row': 0, 'col': 1, 'value': 'X'}]}, f)
            with open(pb_path, 'w') as f:
                json.dump({'dialect': {'delimiter': ';'}, 'edits': []}, f)
            report_path = os.path.join(td, 'report.json')
            rc = main(['apply', '--original', orig, '--output', out,
                       '--party-a', pa_path, '--party-b', pb_path, '--report', report_path])
            self.assertEqual(2, rc)
            with open(report_path) as f:
                report = json.load(f)
            self.assertEqual('conflict', report['status'])
            self.assertFalse(os.path.exists(out))


class TestStreamingMemory(unittest.TestCase):
    """Re-open verification of a large ledger must stay within a small memory envelope."""

    def test_large_file_bounded_memory(self):
        import resource
        row = b'alpha,beta,gamma,delta,epsilon,zeta,eta,theta\n'
        target_size = 8 * 1024 * 1024
        with TemporaryDirectory() as td:
            orig = os.path.join(td, 'big.csv')
            with open(orig, 'wb') as f:
                written = 0
                while written < target_size:
                    f.write(row)
                    written += len(row)
            nrows = target_size // len(row) + 1
            pa = PartySpec(EXCEL, (
                CellEdit(3, 1, 'BETA'),
                CellEdit(nrows - 2, 6, 'ETA'),
            ))
            pb = PartySpec(EXCEL, ())

            baseline = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            result = fix_csv(orig, os.path.join(td, 'out.csv'), pa, pb)
            report = verify_correction(orig, os.path.join(td, 'out.csv'), pa, pb)
            peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            # ru_maxrss counts KiB on Linux and bytes on macOS
            delta_kib = (peak - baseline) // 1024 if sys.platform == 'darwin' else peak - baseline
            self.assertEqual('ok', result['status'])
            self.assertTrue(report['ok'], report)
            self.assertLess(delta_kib, 48 * 1024,
                            f'peak memory grew by {delta_kib / 1024:.1f} MiB, beyond the 48 MiB envelope')


if __name__ == '__main__':
    unittest.main()
