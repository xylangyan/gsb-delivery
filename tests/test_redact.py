"""Tests for dbfread.redact."""
import hashlib
import json
import os
import struct

from pytest import raises

from dbfread import DBF
from dbfread.exceptions import LayoutError, ManifestError
from dbfread.redact import Manifest, redact

from redact_fixture import write_pair


ALPHA = u'α' * 40


def fingerprint(data):
    return hashlib.sha256(data).hexdigest()


def base_manifest(dbf, fpt, signed, cells):
    return {
        'dbf': os.path.basename(dbf),
        'fpt': os.path.basename(fpt),
        'limits': {'block_size': 64, 'total_blocks': 28,
                   'header_blocks': 8},
        'signed_regions': [{
            'start_block': 18,
            'block_count': 2,
            'fingerprint': {'sha256': fingerprint(signed)},
        }],
        'encoding_certificates': [{
            'file': os.path.basename(fpt),
            'block': 8,
            'encoding': 'cp437',
            'fingerprint': {
                'sha256': fingerprint(ALPHA.encode('cp437')),
            },
        }],
        'cells': cells,
    }


def first_manifest(dbf, fpt, signed):
    cells = [
        {'row': 7, 'field': 'MEMO', 'action': 'preserve', 'block': 8},
        {'row': 1, 'field': 'MEMO', 'action': 'replace', 'text': 'A' * 185},
        {'row': 2, 'field': 'MEMO', 'action': 'replace', 'text': 'B' * 121},
        {'row': 3, 'field': 'MEMO', 'action': 'replace', 'text': 'C' * 121},
        {'row': 4, 'field': 'MEMO', 'action': 'replace', 'text': 'D' * 57},
        {'row': 5, 'field': 'MEMO', 'action': 'replace', 'text': 'E' * 57},
        {'row': 6, 'field': 'MEMO', 'action': 'replace', 'text': 'F' * 57},
    ]
    return base_manifest(dbf, fpt, signed, cells)


def second_manifest(dbf, fpt, signed):
    cells = [
        {'row': 7, 'field': 'MEMO', 'action': 'preserve', 'block': 8},
        {'row': 1, 'field': 'MEMO', 'action': 'replace', 'text': 'A' * 249},
        {'row': 2, 'field': 'MEMO', 'action': 'replace', 'text': 'B' * 249},
        {'row': 3, 'field': 'MEMO', 'action': 'replace', 'text': 'C' * 185},
        {'row': 4, 'field': 'MEMO', 'action': 'replace', 'text': 'D'},
        {'row': 5, 'field': 'MEMO', 'action': 'replace', 'text': 'E'},
        {'row': 6, 'field': 'MEMO', 'action': 'clear'},
    ]
    return base_manifest(dbf, fpt, signed, cells)


def run(tmpdir, manifest, name='out'):
    out_dir = os.path.join(tmpdir, name)
    os.mkdir(out_dir)
    manifest_path = os.path.join(tmpdir, 'manifest.json')
    with open(manifest_path, 'w') as outfile:
        json.dump(manifest, outfile)
    return redact(manifest_path, out_dir=out_dir,
                  report_path=os.path.join(out_dir, 'report.json'))


def test_feasible_manifest_produces_readable_pair(tmpdir):
    tmpdir = str(tmpdir)
    dbf, fpt, signed = write_pair(tmpdir, 'sample')
    report = run(tmpdir, first_manifest(dbf, fpt, signed))

    assert report['status'] == 'delivered'
    copy_dbf = os.path.join(tmpdir, 'out', 'sample.dbf')
    copy_fpt = os.path.join(tmpdir, 'out', 'sample.fpt')
    table = DBF(copy_dbf)

    assert [record['MEMO'] for record in table.records] == [
        'A' * 185, 'B' * 121, 'C' * 121, 'D' * 57, 'E' * 57, 'F' * 57]
    assert list(table.deleted)[0]['MEMO'] == ALPHA

    items = {item['row']: item for item in report['items']}
    assert items[7]['copy_block'] == 8
    assert items[7]['block_range'] == [8, 9]
    assert {items[row]['copy_block'] for row in (1, 2, 3, 4, 5, 6)} == {
        10, 20, 23, 14, 16, 26}
    assert all(items[row]['block_range'][1] <= 27
               for row in range(1, 7))

    with open(copy_fpt, 'rb') as infile:
        data = infile.read()
    assert len(data) == 28 * 64
    assert data[18 * 64:20 * 64] == signed
    for item in report['items']:
        start = item['copy_block'] * 64
        length = struct.unpack('>L', data[start + 4:start + 8])[0]
        end = start + 8 + length
        assert not any(data[end:(item['copy_block'] +
                                item['allocated_blocks']) * 64])


def test_dbf_bytes_outside_pointers_are_unchanged(tmpdir):
    tmpdir = str(tmpdir)
    dbf, fpt, signed = write_pair(tmpdir, 'sample')
    run(tmpdir, first_manifest(dbf, fpt, signed))

    with open(dbf, 'rb') as infile:
        source = infile.read()
    with open(os.path.join(tmpdir, 'out', 'sample.dbf'), 'rb') as infile:
        copy = infile.read()
    differing = [offset for offset, (before, after)
                 in enumerate(zip(source, copy)) if before != after]
    assert differing
    assert len(source) == len(copy)
    assert len(differing) <= 7 * 4


def test_infeasible_manifest_is_refused_and_names_conflict(tmpdir):
    tmpdir = str(tmpdir)
    dbf, fpt, signed = write_pair(tmpdir, 'sample')
    with raises(LayoutError) as caught:
        run(tmpdir, second_manifest(dbf, fpt, signed))

    report = caught.value.report
    assert report['status'] == 'refused'
    assert report['capacity']['free_blocks'] == 16
    assert report['capacity']['movable_blocks'] == 16
    conflict_rows = sorted(group['cells'][0]['row']
                           for group in report['conflict'])
    assert conflict_rows == [1, 2, 3]
    assert not os.path.exists(os.path.join(tmpdir, 'out', 'sample.dbf'))
    assert not os.path.exists(os.path.join(tmpdir, 'out', 'sample.fpt'))


def test_unlisted_memo_cell_is_refused(tmpdir):
    tmpdir = str(tmpdir)
    dbf, fpt, signed = write_pair(tmpdir, 'sample')
    manifest = first_manifest(dbf, fpt, signed)
    manifest['cells'] = [cell for cell in manifest['cells']
                         if cell['row'] != 6]
    with raises(ManifestError) as caught:
        run(tmpdir, manifest)
    assert caught.value.report['unlisted_cells'] == [
        {'row': 6, 'field': 'MEMO', 'original_block': 21}]


def test_manifest_accepts_aliases_and_mapping(tmpdir):
    tmpdir = str(tmpdir)
    dbf, fpt, signed = write_pair(tmpdir, 'sample')
    manifest = {
        'fpt_limits': {'blocksize': 64, 'max_blocks': 28,
                       'reserved_blocks': 8},
        'dbf': os.path.basename(dbf),
        'fpt': os.path.basename(fpt),
        'signed': [{'start': 18, 'blocks': 2}],
        'provenance': [{'original_block': 8, 'codepage': 'cp437'}],
        'entries': [
            {'row': 7, 'field_name': 'MEMO', 'mode': 'keep'},
            {'row': 1, 'column': 'MEMO', 'replacement': 'A' * 185},
            {'row': 2, 'column': 'MEMO', 'replacement': 'B' * 121},
            {'row': 3, 'column': 'MEMO', 'replacement': 'C' * 121},
            {'row': 4, 'column': 'MEMO', 'replacement': 'D' * 57},
            {'row': 5, 'column': 'MEMO', 'replacement': 'E' * 57},
            {'row': 6, 'column': 'MEMO', 'replacement': 'F' * 57},
        ],
    }
    parsed = Manifest.from_dict(manifest, base_dir=tmpdir)
    assert parsed.limits.block_size == 64
    assert len(parsed.cells) == 7
    assert parsed.cells[0].action == 'preserve'


def test_two_preserved_cells_can_share_one_block(tmpdir):
    tmpdir = str(tmpdir)
    dbf, fpt, signed = write_pair(tmpdir, 'sample')
    manifest = first_manifest(dbf, fpt, signed)
    manifest['cells'].append(
        {'row': 1, 'field': 'MEMO', 'action': 'preserve', 'block': 8})
    manifest['cells'] = [cell for cell in manifest['cells']
                         if not (cell['row'] == 1 and
                                 cell['action'] == 'replace')]
    report = run(tmpdir, manifest)
    rows = {item['row']: item for item in report['items']}
    assert rows[1]['copy_block'] == 8
    assert rows[7]['copy_block'] == 8
    assert rows[1]['block_range'] == [8, 9]
    assert rows[7]['block_range'] == [8, 9]


def test_preserved_binary_memo_is_copied_verbatim(tmpdir):
    tmpdir = str(tmpdir)
    dbf, fpt, signed = write_pair(tmpdir, 'sample')
    with open(fpt, 'rb') as infile:
        data = bytearray(infile.read())
    payload = b'\x00\xffbinary\x00payload'
    struct.pack_into('>LL', data, 8 * 64, 0, len(payload))
    data[8 * 64 + 8:8 * 64 + 8 + len(payload)] = payload
    struct.pack_into('>LL', data, 9 * 64, 0, 0)
    with open(fpt, 'wb') as outfile:
        outfile.write(data)
    manifest = first_manifest(dbf, fpt, signed)
    manifest['encoding_certificates'] = []
    report = run(tmpdir, manifest)
    with open(os.path.join(tmpdir, 'out', 'sample.fpt'), 'rb') as infile:
        copy = infile.read()
    assert copy[8 * 64 + 8:8 * 64 + 8 + len(payload)] == payload
    assert report['items'][0]['action'] == 'preserve'
