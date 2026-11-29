#!/usr/bin/env python
# -*- coding: UTF-8 -*-
#
# Copyright 2016-2026 European Commission (JRC);
# Licensed under the EUPL (the 'Licence');
# You may not use this work except in compliance with the Licence.
# You may obtain a copy of the Licence at: http://ec.europa.eu/idabc/eupl

"""
Regression tests for warehouse receipts fed by nested external links.

The generated inbox has this shape (``depth`` controls how many ``in``
folders each warehouse owns)::

    receipt.ods                     # total receipt, opened from the inbox root
    east/receipt.ods|xlsx           # east warehouse receipt
    east/in/.../lots.xlsx           # east warehouse's own source
    west/receipt.ods|xlsx           # west warehouse receipt
    west/in/.../lots.xlsx           # west warehouse's own source
    in/.../lots.xlsx                # archived copy at the inbox root

Each warehouse receipt reads ``Data!A1`` from its own relative
``in/.../lots.xlsx``.  The total receipt reads east's cell in A1, west's in B1,
and their sum in C1.  The archive copy at the root has the same sheet and cell
names, so reading it by mistake is observable.

Checks are generated per stage and per warehouse (``direct/east``,
``total/west``, ``trial/sum``, ...), so a wrong east value does not stop west
from being verified and the failure message names the first wrong stage.

Coverage:

* Direct reads: east and west quantities, after both source updates, and
  after an archive-only update.
* Total imports: both XLSX (all three columns) and the per-warehouse columns
  for mixed/ODS pairs.
* Archive isolation and a missing east source.
* Trial batches: the compiled three-column result and write-back + re-import.

Current behaviour: a nested ODS warehouse link resolves against the inbox root
instead of the warehouse directory.  Only the affected total/reimport checks
carry ``expectedFailure``; every other check in the same inbox still runs.
"""
import io
import os
import re
import shutil
import tempfile
import unittest
import contextlib
import os.path as osp
import zipfile
from xml.sax.saxutils import quoteattr

import openpyxl
from formulas.excel import ExcelModel
from formulas.ranges import Ranges

try:
    import ezodf  # noqa: F401  (required by formulas to read ODS files)
    HAS_EZODF = True
except ImportError:
    HAS_EZODF = False

EXTRAS = os.environ.get('EXTRAS', 'all')

_REF = '#REF!'
_SHEET = 'Receipt'
_DATA_SHEET = 'Data'


# --------------------------------------------------------------------------
# Minimal ODS / XLSX writers for the generated inbox.
# --------------------------------------------------------------------------
_ODS_HEAD = '''<?xml version="1.0" encoding="UTF-8"?>
<office:document-content
 xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
 xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0"
 xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"
 xmlns:xlink="http://www.w3.org/1999/xlink"
 office:version="1.2"><office:body><office:spreadsheet>'''
_ODS_TAIL = '</office:spreadsheet></office:body></office:document-content>'
_ODS_MANIFEST = '''<?xml version="1.0" encoding="UTF-8"?>
<manifest:manifest xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0" manifest:version="1.2">
<manifest:file-entry manifest:full-path="/" manifest:media-type="application/vnd.oasis.opendocument.spreadsheet"/>
<manifest:file-entry manifest:full-path="content.xml" manifest:media-type="text/xml"/>
</manifest:manifest>'''
_XLSX_NS = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
_XLSX_RNS = ('http://schemas.openxmlformats.org/officeDocument/2006/'
             'relationships')


def _col_row(coord):
    match = re.match(r'([A-Z]+)(\d+)', coord.upper())
    col = 0
    for char in match.group(1):
        col = col * 26 + ord(char) - 64
    return col, int(match.group(2))


def _ods_sheet(name, formulas):
    parts = ['<table:table table:name=%s>' % quoteattr(name),
             '<table:table-column/>']
    cells = {}
    for coord, formula in formulas.items():
        col, row = _col_row(coord)
        cells.setdefault(row, {})[col] = formula
    max_row = max(cells, default=1)
    max_col = max((max(row) for row in cells.values()), default=1)
    for row in range(1, max_row + 1):
        parts.append('<table:table-row>')
        for col in range(1, max_col + 1):
            formula = cells.get(row, {}).get(col)
            if formula is None:
                parts.append('<table:table-cell/>')
            else:
                parts.append(
                    '<table:table-cell table:formula=%s/>'
                    % quoteattr(formula)
                )
        parts.append('</table:table-row>')
    parts.append('</table:table>')
    return ''.join(parts)


def write_ods(path, sheets, external_tables=()):
    """Write a small ODS workbook with formula cells and external sources.

    :param path: Output file.
    :param sheets: ``{sheet_name: {coordinate: odf_formula}}``.
    :param external_tables: ``[(table_name, href, source_sheet)]`` where
        ``table_name`` is the ODF external sheet id (e.g.
        ``'file:///.../lots.xlsx'#Data``).
    """
    parts = [_ODS_HEAD]
    for name, formulas in sheets.items():
        parts.append(_ods_sheet(name, formulas))
    for table_name, href, source_sheet in external_tables:
        parts.append(
            '<table:table table:name=%s>'
            '<table:table-source xlink:type="simple" xlink:href=%s '
            'table:table-name=%s table:mode="copy-results-only"/>'
            '<table:table-column/><table:table-row><table:table-cell/>'
            '</table:table-row></table:table>'
            % (quoteattr(table_name), quoteattr(href),
               quoteattr(source_sheet))
        )
    parts.append(_ODS_TAIL)
    with zipfile.ZipFile(path, 'w') as zf:
        zf.writestr(
            'mimetype', 'application/vnd.oasis.opendocument.spreadsheet',
            compress_type=zipfile.ZIP_STORED
        )
        zf.writestr('content.xml', ''.join(parts))
        zf.writestr('META-INF/manifest.xml', _ODS_MANIFEST)


def _write_lots(path, quantity):
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = _DATA_SHEET
    sheet['A1'] = quantity
    book.save(path)


def _add_xlsx_external_link(path, target):
    """Add an Excel external workbook link, referenced as ``[1]Data!A1``."""
    with zipfile.ZipFile(path) as zf:
        files = {name: zf.read(name) for name in zf.namelist()}

    rels_name = 'xl/_rels/workbook.xml.rels'
    rels = files[rels_name].decode('utf-8')
    workbook = files['xl/workbook.xml'].decode('utf-8')
    content_types = files['[Content_Types].xml'].decode('utf-8')

    if 'xmlns:r=' not in workbook.split('>', 1)[0]:
        workbook = workbook.replace(
            '<workbook ', '<workbook xmlns:r="%s" ' % _XLSX_RNS, 1
        )

    ids = [int(x) for x in re.findall(r'Id="rId(\d+)"', rels)]
    rel_id = 'rId%d' % (max(ids or [0]) + 1)
    part_name = 'externalLinks/externalLink1.xml'

    files['xl/%s' % part_name] = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<externalLink xmlns="%s"><externalBook xmlns:r="%s" r:id="rId1">'
        '<sheetNames><sheetName val=%s/></sheetNames>'
        '<sheetDataSet><sheetData sheetId="0" refreshError="1"/>'
        '</sheetDataSet></externalBook></externalLink>'
        % (_XLSX_NS, _XLSX_RNS, quoteattr(_DATA_SHEET))
    ).encode('utf-8')
    files['xl/externalLinks/_rels/externalLink1.xml.rels'] = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/'
        '2006/relationships"><Relationship Id="rId1" Type="%s/'
        'externalLinkPath" Target=%s TargetMode="External"/>'
        '</Relationships>' % (_XLSX_RNS, quoteattr(target))
    ).encode('utf-8')

    rels = rels.replace(
        '</Relationships>',
        '<Relationship Id="%s" Type="%s/externalLink" Target="%s"/>'
        '</Relationships>' % (rel_id, _XLSX_RNS, part_name)
    )
    workbook = workbook.replace(
        '</sheets>',
        '</sheets><externalReferences><externalReference r:id="%s"/>'
        '</externalReferences>' % rel_id
    )
    content_types = content_types.replace(
        '</Types>',
        '<Override PartName="/xl/%s" ContentType="application/'
        'vnd.openxmlformats-officedocument.spreadsheetml.externalLink+xml"/>'
        '</Types>' % part_name
    )

    files[rels_name] = rels.encode('utf-8')
    files['xl/workbook.xml'] = workbook.encode('utf-8')
    files['[Content_Types].xml'] = content_types.encode('utf-8')
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)


def _write_xlsx_receipt(path, target):
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = _SHEET
    sheet['A1'] = "='[1]Data'!A1"
    book.save(path)
    _add_xlsx_external_link(path, target)


# --------------------------------------------------------------------------
# Inbox generation and reads.
# --------------------------------------------------------------------------
def _file_url(path):
    return 'file://%s' % osp.abspath(path)


def build_inbox(root, depth, east_fmt, west_fmt, east_qty, west_qty,
                archive_qty, remove_east=False):
    """Build the inbox described in the module docstring."""
    shutil.rmtree(root, ignore_errors=True)
    rel_in = '/'.join(['in'] * depth)
    east_dir, west_dir = osp.join(root, 'east'), osp.join(root, 'west')
    for directory in (east_dir, west_dir, root):
        os.makedirs(osp.join(directory, rel_in), exist_ok=True)

    for name, directory, quantity in (
            ('east', east_dir, east_qty),
            ('west', west_dir, west_qty),
            ('archive', root, archive_qty)):
        if name == 'east' and remove_east:
            continue
        _write_lots(osp.join(directory, rel_in, 'lots.xlsx'), quantity)

    meta = {'root': osp.abspath(root), 'depth': depth, 'rel_in': rel_in,
            'east_fmt': east_fmt, 'west_fmt': west_fmt}
    for side, fmt in (('east', east_fmt), ('west', west_fmt)):
        directory = osp.join(root, side)
        lots = osp.join(directory, rel_in, 'lots.xlsx')
        receipt = osp.join(directory, 'receipt.%s' % fmt)
        if fmt == 'ods':
            write_ods(
                receipt,
                {_SHEET: {
                    'A1': "of:=['%s'#$%s.A1]"
                          % (_file_url(lots), _DATA_SHEET)
                }},
                [("'%s'#%s" % (_file_url(lots), _DATA_SHEET),
                  osp.abspath(lots), _DATA_SHEET)]
            )
        else:
            _write_xlsx_receipt(receipt, '%s/lots.xlsx' % rel_in)
        meta['%s_receipt' % side] = receipt

    east_receipt, west_receipt = meta['east_receipt'], meta['west_receipt']
    external = [
        ("'%s'#%s" % (_file_url(path), _SHEET), osp.abspath(path), _SHEET)
        for path in (east_receipt, west_receipt)
    ]
    total = osp.join(root, 'receipt.ods')
    write_ods(
        total,
        {_SHEET: {
            'A1': "of:=['%s'#$%s.A1]" % (_file_url(east_receipt), _SHEET),
            'B1': "of:=['%s'#$%s.A1]" % (_file_url(west_receipt), _SHEET),
            'C1': 'of:=[.A1]+[.B1]'
        }},
        external
    )
    meta['total'] = total
    return meta


def _scalar(value):
    if hasattr(value, 'value'):
        value = value.value.ravel()[0]
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return float(value)
    return str(value)


def _get_cell(solution, book, sheet, cell):
    wanted = "'[%s]%s'!%s" % (book, sheet.upper(), cell.upper())
    for key, value in solution.items():
        if str(key).upper() == wanted.upper():
            return _scalar(value)
    raise KeyError('%s not found in solution.' % wanted)


@contextlib.contextmanager
def _quiet():
    with contextlib.redirect_stderr(io.StringIO()):
        yield


def read_direct(receipt):
    with _quiet():
        model = ExcelModel().loads(receipt).finish()
        solution = model.calculate()
    return _get_cell(solution, osp.basename(receipt), _SHEET, 'A1')


def read_total(meta):
    with _quiet():
        model = ExcelModel().loads(meta['total']).finish()
        solution = model.calculate()
    return {
        'east': _get_cell(solution, 'receipt.ods', _SHEET, 'A1'),
        'west': _get_cell(solution, 'receipt.ods', _SHEET, 'B1'),
        'sum': _get_cell(solution, 'receipt.ods', _SHEET, 'C1')
    }


def _set_lots(path, quantity):
    book = openpyxl.load_workbook(path)
    book[_DATA_SHEET]['A1'] = quantity
    book.save(path)


def _same(left, right):
    if isinstance(left, float) or isinstance(right, float):
        try:
            return abs(float(left) - float(right)) < 1e-9
        except (TypeError, ValueError):
            return False
    return left == right


def _slug(config):
    name, depth, east_fmt, west_fmt = config
    return '%s-%d-%s-%s' % (name, depth, east_fmt, west_fmt)


class _WarehouseBase(unittest.TestCase):
    CONFIGS = (
        ('shallow', 1, 'ods', 'xlsx'),
        ('shallow', 1, 'xlsx', 'ods'),
        ('shallow', 1, 'xlsx', 'xlsx'),
        ('shallow', 1, 'ods', 'ods'),
        ('deep', 2, 'ods', 'xlsx'),
        ('deep', 2, 'xlsx', 'ods'),
        ('deep', 2, 'xlsx', 'xlsx'),
        ('deep', 2, 'ods', 'ods'),
    )
    TRIALS = ((5, 3), (20, 11), (0, 9))

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix='formulas-warehouse-')
        self.addCleanup(shutil.rmtree, self.tmpdir, ignore_errors=True)

    def _inbox(self, name, config, east_qty, west_qty, archive_qty,
               remove_east=False):
        _, depth, east_fmt, west_fmt = config
        return build_inbox(
            osp.join(self.tmpdir, name, _slug(config)), depth, east_fmt,
            west_fmt, east_qty, west_qty, archive_qty, remove_east=remove_east
        )


class TestWarehouseReceipts(_WarehouseBase):
    """Direct, total, archive, missing-source and trial checks.

    Each test covers one stage and one or two warehouses.  Tests whose names
    mention a format pair carry ``expectedFailure`` only for that pair, so an
    ODS-specific defect does not mask the XLSX checks.
    """

    # -- direct reads ------------------------------------------------------
    def _read_direct(self, config, side, east_qty, west_qty, archive_qty,
                     update=None):
        meta = self._inbox('direct-%s' % side, config, east_qty, west_qty,
                           archive_qty)
        if update:
            _set_lots(osp.join(meta['root'], 'east', meta['rel_in'],
                               'lots.xlsx'), update[0])
            _set_lots(osp.join(meta['root'], 'west', meta['rel_in'],
                               'lots.xlsx'), update[1])
            east_qty, west_qty = update
        expected = east_qty if side == 'east' else west_qty
        return read_direct(meta['%s_receipt' % side]), expected

    def test_direct_east(self):
        for config in self.CONFIGS:
            with self.subTest(config=config):
                actual, expected = self._read_direct(config, 'east', 17, 7, 20)
                self.assertEqual(actual, expected, 'direct/east wrong source')

    def test_direct_west(self):
        for config in self.CONFIGS:
            with self.subTest(config=config):
                actual, expected = self._read_direct(config, 'west', 17, 7, 20)
                self.assertEqual(actual, expected, 'direct/west wrong source')

    def test_direct_after_update(self):
        for config in self.CONFIGS:
            for side in ('east', 'west'):
                with self.subTest(config=config, warehouse=side):
                    actual, expected = self._read_direct(
                        config, side, 12, 12, 12, update=(17, 7))
                    self.assertEqual(
                        actual, expected,
                        'direct/%s did not follow its updated source' % side
                    )

    def test_direct_ignores_archive_update(self):
        for config in self.CONFIGS:
            meta = self._inbox('direct-archive', config, 17, 7, 12)
            _set_lots(osp.join(meta['root'], meta['rel_in'], 'lots.xlsx'), 20)
            with self.subTest(config=config):
                self.assertEqual(read_direct(meta['east_receipt']), 17,
                                 'direct/east followed the archive')
                self.assertEqual(read_direct(meta['west_receipt']), 7,
                                 'direct/west followed the archive')

    # -- total imports -----------------------------------------------------
    def _total(self, config, east_qty=17, west_qty=7, archive_qty=12,
               update=None):
        meta = self._inbox('total', config, east_qty, west_qty, archive_qty)
        if update:
            _set_lots(osp.join(meta['root'], 'east', meta['rel_in'],
                               'lots.xlsx'), update[0])
            _set_lots(osp.join(meta['root'], 'west', meta['rel_in'],
                               'lots.xlsx'), update[1])
            east_qty, west_qty = update
        return read_total(meta)

    def _assert_total(self, values, east_qty, west_qty):
        self.assertEqual(values['east'], east_qty, 'total/east wrong source')
        self.assertEqual(values['west'], west_qty, 'total/west wrong source')
        self.assertEqual(values['sum'], east_qty + west_qty,
                         'total/sum wrong total')

    def test_total_xlsx(self):
        for config in self.CONFIGS:
            if config[2:] != ('xlsx', 'xlsx'):
                continue
            with self.subTest(config=config):
                self._assert_total(self._total(config), 17, 7)

    def test_total_west_xlsx(self):
        # East ODS is known-bad; west XLSX must still be right.
        for config in self.CONFIGS:
            if config[2:] != ('ods', 'xlsx'):
                continue
            with self.subTest(config=config):
                values = self._total(config)
                self.assertEqual(values['west'], 7,
                                 'total/west wrong source')

    @unittest.expectedFailure
    def test_total_east_ods(self):
        for config in self.CONFIGS:
            if config[2:] != ('ods', 'xlsx'):
                continue
            with self.subTest(config=config):
                values = self._total(config)
                self.assertEqual(values['west'], 7,
                                 'total/west regressed on a mixed pair')
                self.assertEqual(values['east'], 17,
                                 'total/east read the archive')
                self.assertEqual(values['sum'], 24, 'total/sum wrong total')

    def test_total_east_xlsx(self):
        # West ODS is known-bad; east XLSX must still be right.
        for config in self.CONFIGS:
            if config[2:] != ('xlsx', 'ods'):
                continue
            with self.subTest(config=config):
                values = self._total(config)
                self.assertEqual(values['east'], 17,
                                 'total/east wrong source')

    @unittest.expectedFailure
    def test_total_west_ods(self):
        for config in self.CONFIGS:
            if config[2:] != ('xlsx', 'ods'):
                continue
            with self.subTest(config=config):
                values = self._total(config)
                self.assertEqual(values['east'], 17,
                                 'total/east regressed on a mixed pair')
                self.assertEqual(values['west'], 7,
                                 'total/west read the archive')
                self.assertEqual(values['sum'], 24, 'total/sum wrong total')

    @unittest.expectedFailure
    def test_total_both_ods(self):
        for config in self.CONFIGS:
            if config[2:] != ('ods', 'ods'):
                continue
            with self.subTest(config=config):
                self._assert_total(self._total(config), 17, 7)

    def test_total_after_update_xlsx(self):
        for config in self.CONFIGS:
            if config[2:] != ('xlsx', 'xlsx'):
                continue
            with self.subTest(config=config):
                values = self._total(config, 12, 12, 12, update=(17, 7))
                self._assert_total(values, 17, 7)

    @unittest.expectedFailure
    def test_total_after_update_east_ods(self):
        for config in self.CONFIGS:
            if config[2:] != ('ods', 'xlsx'):
                continue
            with self.subTest(config=config):
                values = self._total(config, 12, 12, 12, update=(17, 7))
                self.assertEqual(values['west'], 7,
                                 'total/west regressed after the update')
                self.assertEqual(values['east'], 17,
                                 'total/east followed the old/archived '
                                 'value after the source update')

    def test_total_after_update_west_xlsx(self):
        for config in self.CONFIGS:
            if config[2:] != ('ods', 'xlsx'):
                continue
            with self.subTest(config=config):
                values = self._total(config, 12, 12, 12, update=(17, 7))
                self.assertEqual(values['west'], 7,
                                 'total/west wrong source after update')

    def test_archive_update_ignored_east(self):
        for config in self.CONFIGS:
            if config[2] != 'xlsx':
                continue
            meta = self._inbox('archive', config, 17, 7, 12)
            _set_lots(osp.join(meta['root'], meta['rel_in'], 'lots.xlsx'), 20)
            with self.subTest(config=config):
                self.assertEqual(read_total(meta)['east'], 17,
                                 'total/east followed the archive update')

    def test_archive_update_ignored_west(self):
        for config in self.CONFIGS:
            if config[3] != 'xlsx':
                continue
            meta = self._inbox('archive', config, 17, 7, 12)
            _set_lots(osp.join(meta['root'], meta['rel_in'], 'lots.xlsx'), 20)
            with self.subTest(config=config):
                self.assertEqual(read_total(meta)['west'], 7,
                                 'total/west followed the archive update')

    @unittest.expectedFailure
    def test_archive_update_ignored_east_ods_west_xlsx(self):
        # The east ODS side currently resolves against the archive.
        for config in self.CONFIGS:
            if config[2:] != ('ods', 'xlsx'):
                continue
            meta = self._inbox('archive', config, 17, 7, 12)
            _set_lots(osp.join(meta['root'], meta['rel_in'], 'lots.xlsx'), 20)
            with self.subTest(config=config):
                self.assertEqual(read_total(meta)['east'], 17)

    @unittest.expectedFailure
    def test_archive_update_ignored_both_ods(self):
        for config in self.CONFIGS:
            if config[2:] != ('ods', 'ods'):
                continue
            meta = self._inbox('archive', config, 17, 7, 12)
            _set_lots(osp.join(meta['root'], meta['rel_in'], 'lots.xlsx'), 20)
            with self.subTest(config=config):
                values = read_total(meta)
                self.assertEqual(values['east'], 17)
                self.assertEqual(values['west'], 7)

    # -- missing east source ----------------------------------------------
    def test_missing_east_direct(self):
        for config in self.CONFIGS:
            meta = self._inbox('missing', config, 17, 7, 20,
                               remove_east=True)
            with self.subTest(config=config):
                self.assertEqual(read_direct(meta['east_receipt']), _REF,
                                 'direct/east should be #REF!')
                self.assertEqual(read_direct(meta['west_receipt']), 7,
                                 'direct/west wrong source')

    def test_missing_east_total_west_xlsx(self):
        for config in self.CONFIGS:
            if config[3] != 'xlsx':
                continue
            meta = self._inbox('missing-total', config, 17, 7, 20,
                               remove_east=True)
            with self.subTest(config=config):
                self.assertEqual(read_total(meta)['west'], 7,
                                 'total/west wrong source')

    @unittest.expectedFailure
    def test_missing_east_total_west_ods(self):
        for config in self.CONFIGS:
            if config[3] != 'ods':
                continue
            meta = self._inbox('missing-total', config, 17, 7, 20,
                               remove_east=True)
            with self.subTest(config=config):
                self.assertEqual(read_total(meta)['west'], 7,
                                 'total/west found the archive copy')

    def test_missing_east_total_ref_xlsx(self):
        # With an XLSX east receipt the missing source correctly becomes
        # #REF!, while west keeps its own value.
        for config in self.CONFIGS:
            if config[2] != 'xlsx':
                continue
            meta = self._inbox('missing-total', config, 17, 7, 20,
                               remove_east=True)
            with self.subTest(config=config):
                values = read_total(meta)
                self.assertEqual(values['east'], _REF,
                                 'total/east should be #REF!')
                self.assertEqual(values['sum'], _REF,
                                 'total/sum should be #REF!')

    @unittest.expectedFailure
    def test_missing_east_total_ref_ods(self):
        # An ODS east receipt currently finds the archive instead of #REF!.
        for config in self.CONFIGS:
            if config[2] != 'ods':
                continue
            meta = self._inbox('missing-total', config, 17, 7, 20,
                               remove_east=True)
            with self.subTest(config=config):
                values = read_total(meta)
                self.assertEqual(values['east'], _REF,
                                 'total/east found the archive copy')
                self.assertEqual(values['sum'], _REF,
                                 'total/sum should be #REF!')

    # -- trial batches -----------------------------------------------------
    @staticmethod
    def _compile(meta):
        east = "'east/[%s]%s'!A1" % (
            osp.basename(meta['east_receipt']), _SHEET.upper())
        west = "'west/[%s]%s'!A1" % (
            osp.basename(meta['west_receipt']), _SHEET.upper())
        outputs = ["'[receipt.ods]%s'!%s" % (_SHEET.upper(), cell)
                   for cell in ('A1', 'B1', 'C1')]
        with _quiet():
            model = ExcelModel().loads(meta['total']).finish()
            func = model.compile([east, west], outputs)
        return func, east, west

    def _trial(self, config, trial_e, trial_w):
        meta = self._inbox('trial', config, 17, 7, 12)
        func, east_input, west_input = self._compile(meta)
        result = func(
            Ranges().push(east_input, [[trial_e]]),
            Ranges().push(west_input, [[trial_w]])
        )
        return [_scalar(value) for value in result]

    def test_trial_columns(self):
        """The compiled trial computes east, west and the total."""
        for config in self.CONFIGS:
            for trial_e, trial_w in self.TRIALS:
                got = self._trial(config, trial_e, trial_w)
                for side, index, expected in (
                        ('east', 0, trial_e), ('west', 1, trial_w),
                        ('sum', 2, trial_e + trial_w)):
                    with self.subTest(config=config, batch=(trial_e, trial_w),
                                      warehouse=side):
                        self.assertEqual(
                            got[index], expected,
                            'trial/%s got %r for batch %r; expected %r.'
                            % (side, got[index], (trial_e, trial_w), expected)
                        )

    def _reimport_sum(self, config, trial_e, trial_w):
        expected = self._trial(config, trial_e, trial_w)
        replay = self._inbox(
            'replay-%d-%d' % (trial_e, trial_w), config,
            trial_e, trial_w, 12
        )
        values = read_total(replay)
        self.assertEqual(
            values['sum'], expected[2],
            'reimport/sum disagrees with the trial (%r); the write-back '
            'and total import are not consistent.' % (expected[2],)
        )

    def test_reimport_xlsx(self):
        for config in self.CONFIGS:
            if config[2:] != ('xlsx', 'xlsx'):
                continue
            for batch in self.TRIALS:
                with self.subTest(config=config, batch=batch):
                    self._reimport_sum(config, *batch)

    @unittest.expectedFailure
    def test_reimport_west_ods(self):
        for config in self.CONFIGS:
            if config[2:] != ('xlsx', 'ods'):
                continue
            for batch in self.TRIALS:
                with self.subTest(config=config, batch=batch):
                    self._reimport_sum(config, *batch)

    @unittest.expectedFailure
    def test_reimport_east_ods_west_xlsx(self):
        for config in self.CONFIGS:
            if config[2:] != ('ods', 'xlsx'):
                continue
            for batch in self.TRIALS:
                with self.subTest(config=config, batch=batch):
                    self._reimport_sum(config, *batch)

    @unittest.expectedFailure
    def test_reimport_both_ods(self):
        for config in self.CONFIGS:
            if config[2:] != ('ods', 'ods'):
                continue
            for batch in self.TRIALS:
                with self.subTest(config=config, batch=batch):
                    self._reimport_sum(config, *batch)


if __name__ == "__main__":
    unittest.main()
