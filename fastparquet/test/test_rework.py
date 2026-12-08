"""Tests for cross-row-group categorical dictionaries and compaction."""
import hashlib
import json
import os

import numpy as np
import pandas as pd
import pytest

from fastparquet import ParquetFile, write
from fastparquet import rework
from fastparquet.rework import ReworkImpossible, compact, plan

from .util import tempdir  # noqa: F401  (fixture)


def _append(name, frames, **kwargs):
    fn = os.path.join(name, 'data.parq')
    for i, frame in enumerate(frames):
        write(fn, frame, append=bool(i), **kwargs)
    return fn


def _cat(values, categories=None):
    return pd.Series(pd.Categorical(values, categories=categories))


def test_read_union_across_row_groups(tempdir):
    """Each group has its own dictionary; every group must decode with its own."""
    f1 = pd.DataFrame({'state': _cat(['A', 'B', 'A', 'C'])})
    f2 = pd.DataFrame({'state': _cat(['C', 'D', 'C'], ['D', 'C'])})
    f3 = pd.DataFrame({'state': _cat(['E', 'A', 'E'], ['E', 'A'])})
    fn = _append(tempdir, [f1, f2, f3])
    out = ParquetFile(fn).to_pandas()
    assert out['state'].tolist() == ['A', 'B', 'A', 'C', 'C', 'D', 'C',
                                     'E', 'A', 'E']
    assert out['state'].cat.categories.tolist() == ['A', 'B', 'C', 'D', 'E']


def test_read_append_keeps_first_group(tempdir):
    f1 = pd.DataFrame({'s': _cat(['A', 'B', 'A'], ['A', 'B']), 'v': [1, 2, 3]})
    f2 = pd.DataFrame({'s': _cat(['C', 'B', 'C'], ['C', 'B']), 'v': [4, 5, 6]})
    fn = _append(tempdir, [f1, f2])
    out = ParquetFile(fn).to_pandas()
    assert out['s'].tolist() == f1['s'].tolist() + f2['s'].tolist()


def test_read_categorical_index(tempdir):
    f1 = pd.DataFrame({'v': [1, 2, 3]},
                      index=pd.CategoricalIndex(_cat(['A', 'B', 'A']), name='s'))
    f2 = pd.DataFrame({'v': [4, 5, 6]},
                      index=pd.CategoricalIndex(_cat(['C', 'B', 'C'], ['C', 'B']),
                                                name='s'))
    fn = _append(tempdir, [f1, f2])
    out = ParquetFile(fn).to_pandas(index='s')
    assert out.index.tolist() == f1.index.tolist() + f2.index.tolist()


def test_read_null_codes_survive_remap(tempdir):
    f1 = pd.DataFrame({'s': _cat(['A', None, 'B', 'A'], ['A', 'B'])})
    f2 = pd.DataFrame({'s': _cat([None, 'C', 'B'], ['B', 'C'])})
    fn = _append(tempdir, [f1, f2])
    out = ParquetFile(fn).to_pandas()
    assert out['s'].isna().tolist() == [False, True, False, False,
                                       True, False, False]
    assert out['s'].dropna().tolist() == ['A', 'B', 'A', 'C', 'B']


def test_read_wide_label_union(tempdir):
    """The union may need a wider code dtype than the declared count."""
    many = [f'c{i}' for i in range(40000)]
    f1 = pd.DataFrame({'s': _cat(['a', 'b'] * 5, ['a', 'b'])})
    f2 = pd.DataFrame({'s': pd.Series(pd.Categorical(
        np.random.default_rng(0).choice(many, 20), categories=many))})
    fn = _append(tempdir, [f1, f2])
    out = ParquetFile(fn).to_pandas()
    assert len(out['s'].cat.categories) == 40002
    assert out['s'].iloc[:10].tolist() == ['a', 'b'] * 5


def test_merge_metadata_reads_correctly(tempdir):
    from fastparquet import writer
    f1 = pd.DataFrame({'s': _cat(['A', 'B', 'A', 'C'])})
    f2 = pd.DataFrame({'s': _cat(['C', 'D', 'C'], ['D', 'C'])})
    fn1 = os.path.join(tempdir, 'a.parq')
    fn2 = os.path.join(tempdir, 'b.parq')
    write(fn1, f1)
    write(fn2, f2)
    pf = writer.merge([fn1, fn2])
    out = pf.to_pandas()
    assert out['s'].tolist() == f1['s'].tolist() + f2['s'].tolist()


def test_compact_roundtrip_and_stock_reader(tempdir):
    pa = pytest.importorskip('pyarrow.parquet')
    f1 = pd.DataFrame({'s': _cat(['A', 'B', 'A', 'C'])})
    f2 = pd.DataFrame({'s': _cat(['C', 'D', 'C'], ['D', 'C'])})
    f3 = pd.DataFrame({'s': _cat(['E', 'A', 'E'], ['E', 'A'])})
    fn = _append(tempdir, [f1, f2, f3])
    result = compact(fn)
    expected = (f1['s'].tolist() + f2['s'].tolist() + f3['s'].tolist())
    assert ParquetFile(result['output']).to_pandas()['s'].tolist() == expected
    assert pa.read_table(result['output']).column('s').to_pylist() == expected


def test_compact_chooses_cheapest_rework(tempdir):
    """A superset dictionary already present means only later groups change."""
    full = pd.DataFrame({'s': _cat(['A', 'B', 'C', 'D'], ['A', 'B', 'C', 'D'])})
    small1 = pd.DataFrame({'s': _cat(['A', 'B'])})
    small2 = pd.DataFrame({'s': _cat(['C', 'D'])})
    fn = _append(tempdir, [full, small1, small2])
    p = plan(ParquetFile(fn))
    assert p['rewritten'] == [1, 2]
    assert p['preserved'] == [0]
    assert p['cost'] == 2 + 2
    result = compact(fn)
    out = ParquetFile(result['output']).to_pandas()
    assert out['s'].tolist() == full['s'].tolist() + small1['s'].tolist() + \
        small2['s'].tolist()


def test_compact_signed_bytes_preserved(tempdir):
    full = pd.DataFrame({'s': _cat(['A', 'B', 'C', 'D'], ['A', 'B', 'C', 'D'])})
    s1 = pd.DataFrame({'s': _cat(['A', 'B'])})
    s2 = pd.DataFrame({'s': _cat(['C', 'D'])})
    fn = _append(tempdir, [full, s1, s2])
    result = compact(fn, signed=[0], row_group_order=[2, 0, 1])
    src = open(fn, 'rb').read()
    dst = open(result['output'], 'rb').read()
    pf = ParquetFile(fn)
    start, end = rework._row_group_span(pf.row_groups[0])
    entry = [r for r in result['manifest']['row_groups']
             if r['source_row_group'] == 0][0]
    assert entry['preserved'] is True
    assert entry['sha256'] == hashlib.sha256(src[start:end]).hexdigest()
    out_start, out_end = entry['output_byte_range']
    assert dst[out_start:out_end] == src[start:end]
    # Source page evidence is recorded from the original file.
    pages = entry['columns'][0]['source']['pages']
    assert all(page['offset'] >= start and page['offset'] < end
               for page in pages)


def test_compact_impossible_reports_evidence(tempdir):
    d1 = pd.DataFrame({'s': _cat(['A', 'B', 'C'], ['A', 'B', 'C'])})
    d2 = pd.DataFrame({'s': _cat(['C', 'B'], ['C', 'B'])})
    d3 = pd.DataFrame({'s': _cat(['F'])})
    fn = _append(tempdir, [d1, d2, d3])
    with pytest.raises(ReworkImpossible) as err:
        plan(ParquetFile(fn), signed=[0, 1])
    conflict = err.value.conflicts[0]
    assert conflict['column'] == 's'
    assert conflict['row_groups'] == [0, 1]
    for item in conflict['evidence']:
        assert item['dictionary_page_offset'] is not None
        assert item['pages'][0]['page_type'] == 'DICTIONARY_PAGE'
        assert item['pages'][0]['offset'] == item['dictionary_page_offset']


def test_compact_reordered_matches_stock(tempdir):
    pa = pytest.importorskip('pyarrow.parquet')
    f1 = pd.DataFrame({'s': _cat(['A', 'B'], ['A', 'B'])})
    f2 = pd.DataFrame({'s': _cat(['C', 'D'], ['C', 'D'])})
    f3 = pd.DataFrame({'s': _cat(['A', 'C'], ['A', 'C'])})
    fn = _append(tempdir, [f1, f2, f3])
    result = compact(fn, row_group_order=[2, 0, 1])
    expected = f3['s'].tolist() + f1['s'].tolist() + f2['s'].tolist()
    assert ParquetFile(result['output']).to_pandas()['s'].tolist() == expected
    assert pa.read_table(result['output']).column('s').to_pylist() == expected


def test_compact_compression_change_preserves_values(tempdir):
    pa = pytest.importorskip('pyarrow.parquet')
    f1 = pd.DataFrame({'s': _cat(['A', 'B', 'A']), 'v': [1, 2, 3]})
    f2 = pd.DataFrame({'s': _cat(['C', 'B'], ['C', 'B']), 'v': [4, 5]})
    fn = _append(tempdir, [f1, f2])
    result = compact(fn, compression='SNAPPY')
    expected = f1['s'].tolist() + f2['s'].tolist()
    assert ParquetFile(result['output']).to_pandas()['s'].tolist() == expected
    assert pa.read_table(result['output']).column('s').to_pylist() == expected


def test_compact_zero_cost_when_dictionaries_agree(tempdir):
    d = pd.DataFrame({'s': _cat(['A', 'B', 'C', 'A'], ['A', 'B', 'C'])})
    fn = _append(tempdir, [d, d.copy(), d.copy()])
    result = compact(fn)
    assert result['rework_cost'] == 0
    assert result['plan']['rewritten'] == []
    out = ParquetFile(result['output']).to_pandas()
    assert out['s'].tolist() == d['s'].tolist() * 3


def test_compact_manifest_is_json(tempdir):
    f1 = pd.DataFrame({'s': _cat(['A', 'B'])})
    f2 = pd.DataFrame({'s': _cat(['C', 'B'], ['C', 'B'])})
    fn = _append(tempdir, [f1, f2])
    result = compact(fn)
    manifest = json.load(open(result['output'] + '.manifest.json'))
    assert manifest['rework_rows'] == len(f1) + len(f2)
    assert len(manifest['shared_dictionaries']['s']['labels']) == 3
    for rg in manifest['row_groups']:
        for column in rg['columns']:
            assert column['source']['pages']


def test_verify_passes_and_detects_tampering(tempdir):
    import shutil
    f1 = pd.DataFrame({'s': _cat(['A', 'B', 'C'])})
    f2 = pd.DataFrame({'s': _cat(['A', 'B'])})
    fn = _append(tempdir, [f1, f2])
    result = compact(fn, signed=[0])
    assert rework.verify(result['output']) == []
    tampered = os.path.join(tempdir, 'tampered.parq')
    shutil.copy(result['output'], tampered)
    preserved = [r for r in result['manifest']['row_groups']
                 if r['preserved']][0]
    start = preserved['output_byte_range'][0]
    data = bytearray(open(tampered, 'rb').read())
    data[start + 20] ^= 0x01
    open(tampered, 'wb').write(data)
    problems = rework.verify(
        tampered, manifest_path=result['output'] + '.manifest.json')
    assert any('preserved bytes differ' in p for p in problems)


def test_read_v2_dictionaries(tempdir):
    from fastparquet import writer
    f1 = pd.DataFrame({'s': _cat(['A', 'B', 'A', 'C']), 'v': [1, 2, 3, 4]})
    f2 = pd.DataFrame({'s': _cat(['C', 'D', 'C'], ['D', 'C']), 'v': [5, 6, 7]})
    fn = os.path.join(tempdir, 'v2.parq')
    old = writer.DATAPAGE_VERSION
    writer.DATAPAGE_VERSION = 2
    try:
        write(fn, f1)
        write(fn, f2, append=True)
    finally:
        writer.DATAPAGE_VERSION = old
    out = ParquetFile(fn).to_pandas()
    assert out['s'].tolist() == (f1['s'].tolist() + f2['s'].tolist())
    result = compact(fn)
    assert ParquetFile(result['output']).to_pandas()['s'].tolist() == \
        f1['s'].tolist() + f2['s'].tolist()
