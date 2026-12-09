"""Evidence based audit engine.

For every selected cell the engine:

1. locates it through workbook identity plus stable sheet identity (never the
   literal sheet name);
2. records the stored origin kind (constant, formula cache, formula error
   cache or stored blank) and the original address;
3. extracts formula dependencies and resolves each one to its real source and
   current revision, including external workbooks and sheet local names;
4. compares the cell revision and every dependency revision against the
   approval manifest.

A cached value is only reported when the source matches the selected material
and all approved revisions still match. A changed dependency invalidates the
verdict but the cached value itself is returned untouched.
"""

from .model import (
    ApprovalList,
    CellRevision,
    EvidenceRecord,
    VERDICT_VERIFIED,
    VERDICT_STALE,
    VERDICT_UNAPPROVED,
    ORIGIN_NO_VALUE,
)
from .dependencies import extract_dependencies


class AuditEngine(object):
    def __init__(self, source, manifest, external_readers=None):
        from .reader import PackageReader
        self.reader = source if isinstance(source, PackageReader) else PackageReader(source)
        if isinstance(manifest, ApprovalList):
            self.approvals = manifest
        else:
            self.approvals = ApprovalList.from_manifest(manifest)
        self.external_readers = external_readers or {}
        if self.external_readers:
            self.reader.attach_external_readers(self.external_readers)
        self._sheet_cache = {}

    def close(self):
        self.reader.close()
        for external in self.external_readers.values():
            external.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()

    @property
    def bytes_read(self):
        total = self.reader.package.bytes_read
        for external in self.external_readers.values():
            total += external.package.bytes_read
        return total

    def _observation(self, reader, sheet_id):
        key = (reader.workbook_id, str(sheet_id))
        if key not in self._sheet_cache:
            self._sheet_cache[key] = reader.read_sheet_by_id(sheet_id)
        return self._sheet_cache[key]

    def _revision_for(self, dependency):
        if dependency.kind == 'cell':
            reader = self._reader_for(dependency.workbook_id)
            if reader is None or dependency.sheet_id is None:
                return None
            try:
                observation = self._observation(reader, dependency.sheet_id)
            except (KeyError, IndexError):
                return None
            return observation.revisions.get((dependency.row, dependency.col))
        if dependency.kind == 'name':
            itab = self._scope_itab(self.reader, dependency.scope_sheet_id)
            return self.reader.name_revision(itab, dependency.name)
        if dependency.kind == 'external_name':
            reader = self._reader_for(dependency.workbook_id)
            if reader is None:
                return None
            return reader.name_revision(0xFFFFFFFF, dependency.name)
        return None

    @staticmethod
    def _scope_itab(reader, scope_sheet_id):
        if scope_sheet_id is None:
            return 0xFFFFFFFF
        for index, sheet in enumerate(reader.sheets):
            if str(sheet.sheetId) == str(scope_sheet_id):
                return index
        return 0xFFFFFFFF

    def _reader_for(self, workbook_id):
        if workbook_id == self.reader.workbook_id:
            return self.reader
        return self.external_readers.get(workbook_id)

    def audit_cell(self, sheet_id, row, col):
        sheet_id = str(sheet_id)
        workbook_id = self.reader.workbook_id
        observation = self._observation(self.reader, sheet_id)
        observed = observation.cells.get((row, col))

        revision = observation.revisions.get((row, col), 0)
        cell_revision = CellRevision(workbook_id, sheet_id, row, col, revision)

        if observed is None:
            return self._evidence(
                VERDICT_UNAPPROVED, cell_revision, ORIGIN_NO_VALUE, None,
                '{}!{}'.format(observation.part_name,
                               cell_revision.address),
                note='no stored value at selected address')

        dependency_versions = ()
        if observed.formula:
            dependencies = extract_dependencies(
                self.reader, sheet_id, observed.formula)
            versions = []
            for dependency in dependencies:
                resolved = self._revision_for(dependency)
                versions.append((dependency.source,
                                 resolved if resolved is not None else -1))
            dependency_versions = tuple(sorted(versions))

        cell_revision = CellRevision(
            workbook_id, sheet_id, row, col, revision, dependency_versions)

        entry = self.approvals.get(workbook_id, sheet_id, row, col)
        if entry is None:
            return self._evidence(
                VERDICT_UNAPPROVED, cell_revision, observed.origin_kind,
                observed.value, observed.origin_ref,
                note='origin is not listed in the approval manifest')

        note = ''
        verdict = VERDICT_VERIFIED
        if entry.revision != revision:
            verdict = VERDICT_STALE
            note = 'cell revision {} conflicts with approved revision {}'.format(
                revision, entry.revision)
        elif entry.dependency_versions != dependency_versions:
            verdict = VERDICT_STALE
            note = ('dependency versions {} conflict with approved versions {}'
                    .format(dependency_versions, entry.dependency_versions))

        return self._evidence(
            verdict, cell_revision, observed.origin_kind, observed.value,
            observed.origin_ref, entry.dependency_versions, note)

    def audit_targets(self, targets):
        """Audit ``(sheet_id, row, col)`` targets in stable identity form."""
        return [self.audit_cell(sheet_id, row, col)
                for sheet_id, row, col in targets]

    @staticmethod
    def _evidence(verdict, cell_revision, origin_kind, cached_value,
                  origin_ref, approved_versions=(), note=''):
        return EvidenceRecord(
            verdict=verdict,
            workbook_id=cell_revision.workbook_id,
            sheet_id=cell_revision.sheet_id,
            row=cell_revision.row,
            col=cell_revision.col,
            origin_kind=origin_kind,
            cell_revision=cell_revision,
            has_cached_value=cached_value is not None,
            cached_value=cached_value,
            origin_ref=origin_ref,
            approved_dependency_versions=tuple(approved_versions),
            note=note,
        )


class AuditReport(object):
    def __init__(self, evidence):
        self.evidence = list(evidence)
        self.verified = [e for e in self.evidence if e.verdict == VERDICT_VERIFIED]
        self.stale = [e for e in self.evidence if e.verdict == VERDICT_STALE]
        self.unapproved = [e for e in self.evidence
                           if e.verdict == VERDICT_UNAPPROVED]

    @property
    def counts(self):
        return {
            VERDICT_VERIFIED: len(self.verified),
            VERDICT_STALE: len(self.stale),
            VERDICT_UNAPPROVED: len(self.unapproved),
        }

    def by_key(self, key):
        for evidence in self.evidence:
            if evidence.key == key:
                return evidence
        return None
