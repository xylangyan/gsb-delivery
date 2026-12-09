import os
import unittest
from io import BytesIO

import tracemalloc

from pyxlsb2.audit import (
    ApprovalList,
    AuditEngine,
    AuditReport,
    PackageReader,
    WorkbookSpec,
    SheetSpec,
    CellSpec,
    DefinedNameSpec,
    ExternalLinkSpec,
    ExternSheetSpec,
    RenameSpec,
    build_workbook,
    ORIGIN_CONSTANT,
    ORIGIN_FORMULA_CACHE,
    ORIGIN_ERROR_CACHE,
    ORIGIN_NO_VALUE,
    VERDICT_VERIFIED,
    VERDICT_STALE,
    VERDICT_UNAPPROVED,
)
from pyxlsb2.audit import ptgbuilder as ptg
from pyxlsb2.audit.binfmt import record, encode_type, encode_len
from pyxlsb2 import recordtypes as rt

LEDGER_SHEET = 10
TOTAL_SHEET = 5
EXT_SHEET = 99
MAIN_WB = 'WB-MAIN'
EXT_WB = 'WB-EXT'
OTHER_WB = 'WB-OTHER'


def manifest_entry(workbook_id, sheet_id, row, col, revision, dependencies=()):
    return {
        'workbook_id': workbook_id,
        'sheet_id': str(sheet_id),
        'row': row,
        'col': col,
        'revision': revision,
        'dependencies': [
            {'source': source, 'revision': dep_rev}
            for source, dep_rev in dependencies
        ],
    }


def main_workbook(a1_revision=3, external_revision=7, extra_sheets=0,
                  include_rename=False, defined_names=None):
    ledger = SheetSpec(sheet_id=LEDGER_SHEET, name='Ledger', cells={
        (0, 0): CellSpec('num', 100),
        (0, 1): CellSpec('fmla_num', 100, formula=ptg.ref(0, 0)),
        (0, 2): CellSpec('fmla_error', error_code=0x07,
                         formula=ptg.integer(1)),
        (0, 3): CellSpec('blank'),
        (1, 0): CellSpec('fmla_num', 50,
                         formula=ptg.ref3d(0, 2, 0)),
    }, revisions={
        (0, 0): a1_revision,
        (0, 1): 5,
        (0, 2): 5,
        (1, 0): 5,
    })

    sheets = [ledger]
    for index in range(extra_sheets):
        sheets.append(SheetSpec(sheet_id=1000 + index, name='Noise{}'.format(index)))

    renames = []
    if include_rename:
        renames.append(RenameSpec(LEDGER_SHEET, 'OldLedger', 'Ledger', 2))

    return WorkbookSpec(
        workbook_id=MAIN_WB,
        sheets=sheets,
        self_links=1,
        external_links=[ExternalLinkSpec('rIdExt', EXT_WB)],
        extern_sheets=[
            ExternSheetSpec(1, 0, 0),
        ],
        defined_names=defined_names or [],
        renames=renames,
    )


def external_workbook(revision=7):
    sheet = SheetSpec(sheet_id=EXT_SHEET, name='Ledger', cells={
        (2, 0): CellSpec('num', 50),
    }, revisions={(2, 0): revision})
    return WorkbookSpec(workbook_id=EXT_WB, sheets=[sheet])


def build(spec):
    return BytesIO(build_workbook(spec))


def engine_for(spec, manifest, external=None):
    external_readers = {}
    if external is not None:
        external_readers[EXT_WB] = PackageReader(build(external))
    return AuditEngine(build(spec), manifest, external_readers)


def matching_manifest(a1_revision=3, external_revision=7):
    return ApprovalList.from_manifest({'approvals': [
        manifest_entry(MAIN_WB, LEDGER_SHEET, 0, 0, a1_revision),
        manifest_entry(
            MAIN_WB, LEDGER_SHEET, 0, 1, 5,
            [('cell:{}:{}:0:0'.format(MAIN_WB, LEDGER_SHEET), a1_revision)]),
        manifest_entry(MAIN_WB, LEDGER_SHEET, 0, 2, 5),
        manifest_entry(
            MAIN_WB, LEDGER_SHEET, 1, 0, 5,
            [('cell:{}:{}:2:0'.format(EXT_WB, EXT_SHEET), external_revision)]),
    ]})


class RecordFramingTestCase(unittest.TestCase):
    def test_multibyte_type_and_length(self):
        from pyxlsb2.audit.reader import iter_raw_records
        payload = b'\x01\x02\x03'
        framed = record(rt.RR_CHG_CELL, payload)
        self.assertEqual(encode_type(rt.RR_CHG_CELL), b'\x99\x03')
        self.assertEqual(encode_len(200), b'\xc8\x01')
        parsed = list(iter_raw_records(framed))
        self.assertEqual(parsed, [(rt.RR_CHG_CELL, payload)])


class CachePreservationTestCase(unittest.TestCase):
    def test_package_bytes_and_cached_value_are_untouched(self):
        package_buffer = build(main_workbook())
        original_bytes = package_buffer.getvalue()
        external = PackageReader(build(external_workbook()))
        engine = AuditEngine(package_buffer, matching_manifest(),
                             {EXT_WB: external})
        evidence = engine.audit_cell(LEDGER_SHEET, 0, 1)
        engine.close()

        self.assertEqual(package_buffer.getvalue(), original_bytes)
        self.assertEqual(evidence.cached_value, 100.0)
        self.assertEqual(
            evidence.origin_ref, 'xl/worksheets/sheet1.bin!B1')

    def test_manifest_dependency_order_is_insignificant(self):
        reordered = ApprovalList.from_manifest({'approvals': [
            manifest_entry(MAIN_WB, LEDGER_SHEET, 0, 0, 3),
            manifest_entry(
                MAIN_WB, LEDGER_SHEET, 0, 1, 5,
                # Reversed ordering relative to the single stored dependency.
                [('cell:{}:{}:0:0'.format(MAIN_WB, LEDGER_SHEET), 3)]),
        ]})
        engine = engine_for(main_workbook(), reordered)
        evidence = engine.audit_cell(LEDGER_SHEET, 0, 1)
        engine.close()
        self.assertEqual(evidence.verdict, VERDICT_VERIFIED)

    def test_manifest_contract_carries_all_identity_coordinates(self):
        approval = matching_manifest().get(MAIN_WB, str(LEDGER_SHEET), 1, 0)
        self.assertEqual(approval.workbook_id, MAIN_WB)
        self.assertEqual(approval.sheet_id, str(LEDGER_SHEET))
        self.assertEqual(approval.revision, 5)
        self.assertTrue(approval.dependency_versions)


class OriginTestCase(unittest.TestCase):
    def setUp(self):
        self.engine = engine_for(main_workbook(), matching_manifest(),
                                 external_workbook())
        self.report = AuditReport(self.engine.audit_targets([
            (LEDGER_SHEET, 0, 0),
            (LEDGER_SHEET, 0, 1),
            (LEDGER_SHEET, 0, 2),
            (LEDGER_SHEET, 0, 3),
        ]))

    def tearDown(self):
        self.engine.close()

    def test_two_cells_showing_100_have_distinct_origins(self):
        constant = self.report.by_key((MAIN_WB, str(LEDGER_SHEET), 0, 0))
        cached = self.report.by_key((MAIN_WB, str(LEDGER_SHEET), 0, 1))

        self.assertEqual(constant.origin_kind, ORIGIN_CONSTANT)
        self.assertEqual(cached.origin_kind, ORIGIN_FORMULA_CACHE)
        self.assertEqual(constant.cell_revision.dependency_versions, ())
        self.assertTrue(cached.cell_revision.dependency_versions)
        # Both display 100 and the cached value is returned exactly as stored.
        self.assertEqual(constant.cached_value, 100.0)
        self.assertEqual(cached.cached_value, 100.0)

    def test_formula_and_cache_are_both_delivered(self):
        cached = self.report.by_key((MAIN_WB, str(LEDGER_SHEET), 0, 1))
        observation = self.engine.reader.read_sheet_by_id(LEDGER_SHEET)
        stored = observation.cells[(0, 1)]
        self.assertEqual(stored.formula, ptg.ref(0, 0))
        self.assertEqual(stored.value, 100.0)
        self.assertEqual(cached.cached_value, stored.value)

    def test_error_cache_and_blank_keep_origin_addresses(self):
        error = self.report.by_key((MAIN_WB, str(LEDGER_SHEET), 0, 2))
        blank = self.report.by_key((MAIN_WB, str(LEDGER_SHEET), 0, 3))

        self.assertEqual(error.origin_kind, ORIGIN_ERROR_CACHE)
        self.assertTrue(error.has_cached_value)
        self.assertTrue(error.origin_ref.endswith('!C1'))
        self.assertEqual(blank.origin_kind, ORIGIN_NO_VALUE)
        self.assertFalse(blank.has_cached_value)
        self.assertTrue(blank.origin_ref.endswith('!D1'))

    def test_origin_refs_are_part_qualified(self):
        for evidence in self.report.evidence:
            self.assertTrue(evidence.origin_ref.startswith('xl/worksheets/'))


class VerdictTestCase(unittest.TestCase):
    def test_verified_when_sources_and_revisions_match(self):
        engine = engine_for(main_workbook(), matching_manifest(),
                            external_workbook())
        report = AuditReport(engine.audit_targets([
            (LEDGER_SHEET, 0, 0),
            (LEDGER_SHEET, 0, 1),
            (LEDGER_SHEET, 0, 2),
            (LEDGER_SHEET, 1, 0),
        ]))
        engine.close()
        self.assertEqual(report.counts[VERDICT_VERIFIED], 4)
        self.assertEqual(report.counts[VERDICT_STALE], 0)

    def test_changed_dependency_is_stale_but_cache_is_preserved(self):
        # A1 changed from revision 3 to 4; B1's cached 100 must survive.
        engine = engine_for(main_workbook(a1_revision=4),
                            matching_manifest(a1_revision=3))
        evidence = engine.audit_cell(LEDGER_SHEET, 0, 1)
        engine.close()
        self.assertEqual(evidence.verdict, VERDICT_STALE)
        self.assertEqual(evidence.cached_value, 100.0)
        self.assertTrue(evidence.has_cached_value)
        self.assertIn('dependency versions', evidence.note)

    def test_cell_revision_conflict_is_stale(self):
        manifest = ApprovalList.from_manifest({'approvals': [
            manifest_entry(MAIN_WB, LEDGER_SHEET, 0, 0, 99),
        ]})
        engine = engine_for(main_workbook(), manifest)
        evidence = engine.audit_cell(LEDGER_SHEET, 0, 0)
        engine.close()
        self.assertEqual(evidence.verdict, VERDICT_STALE)
        self.assertIn('cell revision', evidence.note)

    def test_unapproved_origin_stays_pending(self):
        engine = engine_for(main_workbook(), ApprovalList.from_manifest(
            {'approvals': []}))
        evidence = engine.audit_cell(LEDGER_SHEET, 0, 3)
        engine.close()
        self.assertEqual(evidence.verdict, VERDICT_UNAPPROVED)

    def test_external_dependency_change_is_stale(self):
        engine = engine_for(
            main_workbook(), matching_manifest(external_revision=7),
            external_workbook(revision=8))
        evidence = engine.audit_cell(LEDGER_SHEET, 1, 0)
        engine.close()
        self.assertEqual(evidence.verdict, VERDICT_STALE)
        self.assertEqual(evidence.cached_value, 50.0)
        source = evidence.cell_revision.dependency_versions[0][0]
        self.assertTrue(source.startswith('cell:{}:'.format(EXT_WB)))


class IdentityTestCase(unittest.TestCase):
    def test_same_literal_sheet_name_keeps_distinct_identities(self):
        revised = main_workbook(include_rename=True)
        other = WorkbookSpec(workbook_id=OTHER_WB, sheets=[
            SheetSpec(sheet_id=20, name='Ledger', cells={
                (0, 0): CellSpec('num', 100),
            }, revisions={(0, 0): 1}),
        ])

        revised_reader = PackageReader(build(revised))
        other_reader = PackageReader(build(other))
        try:
            identities = {
                (reader.workbook_id, sheet.sheetId)
                for reader in (revised_reader, other_reader)
                for sheet in reader.sheets
                if sheet.name == 'Ledger'
            }
            self.assertEqual(identities, {
                (MAIN_WB, LEDGER_SHEET),
                (OTHER_WB, 20),
            })
        finally:
            revised_reader.close()
            other_reader.close()

    def test_rename_log_connects_old_and_revised_revision(self):
        old = WorkbookSpec(workbook_id=MAIN_WB, sheets=[
            SheetSpec(sheet_id=LEDGER_SHEET, name='OldLedger'),
        ])
        revised = main_workbook(include_rename=True)

        old_reader = PackageReader(build(old))
        revised_reader = PackageReader(build(revised))
        try:
            self.assertEqual(old_reader.sheets[0].name, 'OldLedger')
            self.assertEqual(revised_reader.sheets[0].name, 'Ledger')
            self.assertEqual(len(revised_reader.renames), 1)
            rename = revised_reader.renames[0]
            self.assertEqual(rename.sheet_id, str(LEDGER_SHEET))
            self.assertEqual(rename.old_name, 'OldLedger')
            self.assertEqual(rename.new_name, 'Ledger')
            # The stable sheet id is identical across both revisions.
            self.assertEqual(old_reader.sheets[0].sheetId,
                             revised_reader.sheets[0].sheetId)
            # Both revisions can still be reopened and read independently.
            self.assertTrue(old_reader.read_sheet_by_id(LEDGER_SHEET))
            self.assertTrue(revised_reader.read_sheet_by_id(LEDGER_SHEET))
        finally:
            old_reader.close()
            revised_reader.close()


class DefinedNameTestCase(unittest.TestCase):
    def _spec(self):
        total_sheet = SheetSpec(sheet_id=TOTAL_SHEET, name='Total', cells={
            (0, 0): CellSpec('num', 7),
        }, revisions={(0, 0): 4})
        ledger = SheetSpec(sheet_id=LEDGER_SHEET, name='Ledger', cells={
            (0, 0): CellSpec('fmla_num', 7, formula=ptg.name_ref(1)),
            (0, 1): CellSpec('fmla_num', 7,
                             formula=ptg.ref3d(0, 0, 0)),
            (0, 2): CellSpec('fmla_num', 9, formula=ptg.name_ref(2)),
        }, revisions={(0, 0): 1, (0, 1): 1, (0, 2): 1})
        return WorkbookSpec(
            workbook_id=MAIN_WB,
            sheets=[ledger, total_sheet],
            self_links=1,
            extern_sheets=[ExternSheetSpec(0, 1, 1)],
            defined_names=[
                DefinedNameSpec('Total', ptg.integer(7),
                                itab=0xFFFFFFFF, revision=2),
                DefinedNameSpec('Rate', ptg.ref(0, 0),
                                itab=0, revision=3),
            ],
        )

    def test_sheet_name_and_defined_name_are_separate_sources(self):
        reader = PackageReader(build(self._spec()))
        try:
            observation = reader.read_sheet_by_id(LEDGER_SHEET)
            from pyxlsb2.audit.dependencies import extract_dependencies

            name_deps = extract_dependencies(
                reader, str(LEDGER_SHEET), observation.cells[(0, 0)].formula)
            sheet_deps = extract_dependencies(
                reader, str(LEDGER_SHEET), observation.cells[(0, 1)].formula)

            self.assertEqual(name_deps[0].source,
                             'name:{}:*:Total'.format(MAIN_WB))
            self.assertEqual(sheet_deps[0].source,
                             'cell:{}:{}:0:0'.format(MAIN_WB, TOTAL_SHEET))
            self.assertNotEqual(name_deps[0].source, sheet_deps[0].source)
        finally:
            reader.close()

    def test_sheet_local_name_is_scoped(self):
        reader = PackageReader(build(self._spec()))
        try:
            observation = reader.read_sheet_by_id(LEDGER_SHEET)
            from pyxlsb2.audit.dependencies import extract_dependencies

            deps = extract_dependencies(
                reader, str(LEDGER_SHEET), observation.cells[(0, 2)].formula)
            sources = {dep.source for dep in deps}
            self.assertIn('name:{}:{}:Rate'.format(MAIN_WB, LEDGER_SHEET),
                          sources)
            self.assertIn('cell:{}:{}:0:0'.format(MAIN_WB, LEDGER_SHEET),
                          sources)
        finally:
            reader.close()

    def test_same_spelling_global_and_local_name_are_not_merged(self):
        spec = WorkbookSpec(
            workbook_id=MAIN_WB,
            sheets=[SheetSpec(sheet_id=LEDGER_SHEET, name='Ledger', cells={
                (0, 0): CellSpec('fmla_num', 1, formula=ptg.name_ref(1)),
                (0, 1): CellSpec('fmla_num', 2, formula=ptg.name_ref(2)),
            }, revisions={(0, 0): 1, (0, 1): 1})],
            self_links=1,
            defined_names=[
                DefinedNameSpec('Dup', ptg.integer(1),
                                itab=0xFFFFFFFF, revision=1),
                DefinedNameSpec('Dup', ptg.integer(2),
                                itab=0, revision=1),
            ],
        )
        reader = PackageReader(build(spec))
        try:
            observation = reader.read_sheet_by_id(LEDGER_SHEET)
            from pyxlsb2.audit.dependencies import extract_dependencies

            global_dep = extract_dependencies(
                reader, str(LEDGER_SHEET),
                observation.cells[(0, 0)].formula)[0]
            local_dep = extract_dependencies(
                reader, str(LEDGER_SHEET),
                observation.cells[(0, 1)].formula)[0]

            self.assertEqual(global_dep.source,
                             'name:{}:*:Dup'.format(MAIN_WB))
            self.assertEqual(local_dep.source,
                             'name:{}:{}:Dup'.format(MAIN_WB, LEDGER_SHEET))
            self.assertNotEqual(global_dep.source, local_dep.source)
        finally:
            reader.close()


class ResourceBudgetTestCase(unittest.TestCase):
    NOISE_SHEETS = 400
    TWO_MIB = 2 * 1024 * 1024
    SIXTY_FOUR_MIB = 64 * 1024 * 1024

    def _credentials(self, spec, external):
        engine = engine_for(spec, matching_manifest(), external)
        tracemalloc.start()
        evidence = engine.audit_targets([
            (LEDGER_SHEET, 0, 0),
            (LEDGER_SHEET, 0, 1),
            (LEDGER_SHEET, 0, 2),
            (LEDGER_SHEET, 1, 0),
        ])
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        bytes_read = engine.bytes_read
        engine.close()
        credentials = [
            (e.verdict, e.origin_kind,
             getattr(e.cached_value, 'value', e.cached_value),
             tuple(s for s, _ in e.cell_revision.dependency_versions))
            for e in evidence
        ]
        return credentials, bytes_read, peak

    def test_budget_and_equivalent_credentials(self):
        valid_names = [
            DefinedNameSpec('ValidRate', ptg.integer(5),
                            itab=0xFFFFFFFF, revision=1),
            DefinedNameSpec('LocalBase', ptg.ref(0, 0),
                            itab=0, revision=1),
        ]
        small_spec = main_workbook(defined_names=valid_names)
        large_spec = main_workbook(extra_sheets=self.NOISE_SHEETS,
                                   defined_names=valid_names)
        external = external_workbook()

        small_credentials, _, small_peak = self._credentials(small_spec, external)
        large_credentials, large_bytes, large_peak = self._credentials(
            large_spec, external)

        self.assertEqual(large_credentials, small_credentials)
        self.assertLess(large_bytes, self.TWO_MIB)
        self.assertLess(large_peak, self.SIXTY_FOUR_MIB)
        self.assertLess(small_peak, self.SIXTY_FOUR_MIB)


if __name__ == '__main__':
    unittest.main()
