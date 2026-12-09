"""Formula dependency extraction with real provenance.

Formula PTG bytes are parsed through the stock :class:`TokenReader`. Each
reference is converted into an explicit source description that carries the
resolved workbook and stable sheet identity. In sheet references (``Ref3d``)
and external book references are therefore distinguishable even when several
sheets share one literal name, and a sheet local defined name is never merged
with a workbook global name of the same spelling.
"""

from ..tokenreader import TokenReader
from .. import ptgs


class Dependency(object):
    """One provenance carrying reference found in a formula."""

    __slots__ = ('kind', 'workbook_id', 'sheet_id', 'row', 'col',
                 'name', 'scope_sheet_id', 'broken', 'source')

    def __init__(self, kind, workbook_id, sheet_id=None, row=None, col=None,
                 name=None, scope_sheet_id=None, broken=False):
        self.kind = kind
        self.workbook_id = workbook_id
        self.sheet_id = sheet_id
        self.row = row
        self.col = col
        self.name = name
        self.scope_sheet_id = scope_sheet_id
        self.broken = broken
        self.source = self._build_source()

    def _build_source(self):
        if self.kind == 'cell':
            return 'cell:{}:{}:{}:{}'.format(
                self.workbook_id, self.sheet_id, self.row, self.col)
        if self.kind == 'name':
            scope = self.scope_sheet_id if self.scope_sheet_id is not None else '*'
            return 'name:{}:{}:{}'.format(self.workbook_id, scope, self.name)
        if self.kind == 'external_name':
            return 'extname:{}:{}'.format(self.workbook_id, self.name)
        return 'broken:{}:{}'.format(self.workbook_id, self.kind)

    def __repr__(self):
        return 'Dependency({})'.format(self.source)


class FormulaDependencies(object):
    def __init__(self, reader, current_sheet_id):
        self._reader = reader
        self._current_sheet_id = current_sheet_id
        self._workbook_id = reader.workbook_id

    def extract(self, formula_bytes, _depth=0):
        if not formula_bytes or _depth > 8:
            return []
        dependencies = []
        seen = set()
        for token in TokenReader(formula_bytes):
            for dependency in self._from_token(token, _depth):
                if dependency.source not in seen:
                    seen.add(dependency.source)
                    dependencies.append(dependency)
        return dependencies

    def _from_token(self, token, depth):
        if isinstance(token, ptgs.RefPtg):
            yield Dependency(
                'cell', self._workbook_id, self._current_sheet_id,
                token.row, token.col)
        elif isinstance(token, ptgs.RefNPtg):
            yield Dependency(
                'cell', self._workbook_id, self._current_sheet_id,
                token.row, token.col)
        elif isinstance(token, ptgs.AreaPtg):
            for row, col in self._enumerate_area(
                    token.first_row, token.last_row,
                    token.first_col, token.last_col):
                yield Dependency('cell', self._workbook_id,
                                 self._current_sheet_id, row, col)
        elif isinstance(token, ptgs.AreaNPtg):
            for row, col in self._enumerate_area(
                    token.first_row, token.last_row,
                    token.first_col, token.last_col):
                yield Dependency('cell', self._workbook_id,
                                 self._current_sheet_id, row, col)
        elif isinstance(token, (ptgs.Ref3dPtg, ptgs.Area3dPtg)):
            for dependency in self._from_3d(token):
                yield dependency
        elif isinstance(token, ptgs.NamePtg):
            for dependency in self._from_defined_name(token.idx, depth):
                yield dependency
        elif isinstance(token, ptgs.NameXPtg):
            for dependency in self._from_external_name(token, depth):
                yield dependency
        elif isinstance(token, (ptgs.RefErrPtg, ptgs.AreaErrPtg,
                                ptgs.RefErr3dPtg, ptgs.AreaErr3dPtg,
                                ptgs.MemErrPtg)):
            yield Dependency('broken', self._workbook_id, broken=True)

    def _from_3d(self, token):
        try:
            workbook_id, sheet_id = self._reader.resolve_extern(
                token.extern_sheet_idx)
        except (IndexError, TypeError):
            yield Dependency('broken', self._workbook_id, broken=True)
            return

        if isinstance(token, ptgs.Ref3dPtg):
            yield Dependency('cell', workbook_id, str(sheet_id),
                             token.row, token.col)
            return

        for row, col in self._enumerate_area(
                token.first_row, token.last_row,
                token.first_col, token.last_col):
            yield Dependency('cell', workbook_id, str(sheet_id), row, col)

    def _from_defined_name(self, name_index, depth):
        list_index = name_index - 1
        name_keys = self._reader.name_keys
        if not 0 <= list_index < len(name_keys):
            yield Dependency('broken', self._workbook_id,
                             name=str(name_index), broken=True)
            return

        itab, name = name_keys[list_index]
        scope_sheet_id = None
        if 0 <= itab < len(self._reader.sheets):
            scope_sheet_id = str(self._reader.sheets[itab].sheetId)

        yield Dependency('name', self._workbook_id, name=name,
                         scope_sheet_id=scope_sheet_id)

        defined = self._reader.defined_name(itab, name)
        if defined is not None and defined.formula_raw and depth < 8:
            target_sheet = (scope_sheet_id if scope_sheet_id is not None
                            else self._current_sheet_id)
            nested = FormulaDependencies(self._reader, target_sheet)
            for dependency in nested.extract(defined.formula_raw, depth + 1):
                yield dependency

    def _from_external_name(self, token, depth):
        try:
            workbook_id, _sheet_id = self._reader.resolve_extern(token.sheet_idx)
        except (IndexError, TypeError):
            yield Dependency('broken', self._workbook_id, broken=True)
            return
        yield Dependency('external_name', workbook_id,
                         name='name#{}'.format(token.name_idx))

    @staticmethod
    def _enumerate_area(first_row, last_row, first_col, last_col):
        for row in range(first_row, last_row + 1):
            for col in range(first_col, last_col + 1):
                yield row, col


def extract_dependencies(reader, current_sheet_id, formula_bytes):
    return FormulaDependencies(reader, current_sheet_id).extract(formula_bytes)
