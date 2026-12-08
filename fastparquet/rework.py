"""Dictionary-safe compaction of multi-row-group Parquet data-sets.

A row group carries its own dictionary page.  If row groups use different
dictionaries for the same categorical column, a reader that materialises one
categorical column cannot decode all groups consistently: whichever dictionary
is applied last silently relabels the codes of the earlier groups.

``fastparquet.core`` now resolves a shared label set when reading, but a file
delivered to a stock reader must have one identical dictionary - same labels
and same order - in every row group.  :func:`compact` produces such a file.

Signed row groups are never rewritten.  Their bytes are copied exactly, so
their page headers and compressed page bodies remain verifiable.  A JSON
manifest records, per row group and page, physical offsets, sizes and SHA-256
digests, and names the source row group.  Any remaining row group is rewritten;
the reported cost is the number of rows so rewritten.

When the signed groups do not already carry the same complete dictionary, no
file can satisfy both the signature and a single shared dictionary.  In that
case :class:`ReworkImpossible` names the conflicting source row groups and
their page evidence instead of emitting a wrong file.
"""

import hashlib
import json
import os
import struct
from copy import deepcopy

import numpy as np
import pandas as pd

from fastparquet import core, parquet_thrift
from fastparquet.cencoding import NumpyIO, ThriftObject, from_buffer
from fastparquet.compression import compress_data, decompress_data
from fastparquet.writer import MARKER, encode, make_definitions, write_thrift


class ReworkImpossible(RuntimeError):
    """No admissible rework can satisfy the signature and one dictionary."""

    def __init__(self, message, conflicts=None):
        super().__init__(message)
        self.conflicts = conflicts or []


def _column_name(column):
    return '.'.join(column.meta_data.path_in_schema)


def _nested(pf, column):
    from fastparquet.schema import _is_list_like, _is_map_like
    return _is_list_like(pf.schema, column) or _is_map_like(pf.schema, column)


def _json_value(value):
    if isinstance(value, (bytes, bytearray)):
        return value.decode('utf-8', 'replace')
    if isinstance(value, np.generic):
        return value.item()
    return value


def _jsonable_labels(index):
    return [_json_value(v) for v in index]


def _row_group_span(rg):
    starts = []
    ends = []
    for column in rg.columns:
        cmd = column.meta_data
        start = min(cmd.dictionary_page_offset or cmd.data_page_offset,
                    cmd.data_page_offset)
        starts.append(start)
        ends.append(start + cmd.total_compressed_size)
    return min(starts), max(ends)


def _chunk_span(column):
    cmd = column.meta_data
    start = min(cmd.dictionary_page_offset or cmd.data_page_offset,
                cmd.data_page_offset)
    return start, start + cmd.total_compressed_size


def page_ranges(pf, rg, column):
    """Page evidence for one column chunk: physical offset, sizes and digest."""
    fn = pf.row_group_filename(rg)
    out = []
    with pf.open(fn, 'rb') as f:
        start, end = _chunk_span(column)
        f.seek(start)
        while f.tell() < end:
            pos = f.tell()
            header = f.read(4096)
            io_obj = NumpyIO(np.frombuffer(header, dtype=np.uint8))
            ph = from_buffer(io_obj, "PageHeader")
            header_len = io_obj.tell()
            body = ph.compressed_page_size
            if header_len == 0 or body is None or \
                    pos + header_len + body > end:
                break
            digest = hashlib.sha256(header[:header_len])
            body_pos = pos + header_len
            f.seek(body_pos)
            remaining = body
            while remaining:
                block = f.read(min(remaining, end - f.tell(), 1 << 20))
                if not block:
                    break
                digest.update(block)
                remaining -= len(block)
            if remaining:
                break
            out.append({
                'page_type': parquet_thrift.PageType._VALUES_TO_NAMES.get(
                    ph.type, str(ph.type)),
                'offset': pos,
                'header_length': header_len,
                'compressed_page_size': body,
                'uncompressed_page_size': ph.uncompressed_page_size,
                'sha256': digest.hexdigest(),
            })
    return out


def column_labels(pf, rg, column):
    """Dictionary labels for one column chunk; reads only its dictionary page."""
    fn = pf.row_group_filename(rg)
    with pf.open(fn, 'rb') as f:
        return core.read_dictionary_labels(f, pf.schema, column)


def _find_column(rg, name):
    for column in rg.columns:
        if _column_name(column) == name:
            return column
    return None


def _label_dtype(column):
    for kv in (column.meta_data.key_value_metadata or []):
        if kv.key == b'label_dtype':
            return kv.value.decode()
    return None


def _labels_with_dtype(pf, rg, column):
    labels = column_labels(pf, rg, column)
    if labels is None:
        return None
    dtype = _label_dtype(column)
    return pd.Index(labels, dtype=dtype) if dtype else pd.Index(labels)


def categorical_columns(pf, columns=None):
    """Categorical columns present (dictionary-encoded) in every row group."""
    names = set(columns or ())
    if columns is None:
        for m in pf.pandas_metadata.get('columns', []):
            if m.get('pandas_type') == 'categorical':
                names.add(m['name'])
    if not names:
        return set()
    out = set()
    for name in names:
        ok = True
        for rg in pf.row_groups:
            column = _find_column(rg, name)
            if column is None or _nested(pf, column) or \
                    column.meta_data.dictionary_page_offset is None:
                ok = False
                break
        if ok:
            out.add(name)
    return out


def _union_labels(orders):
    """Union of label indexes, in first-seen order, preserving the label dtype."""
    labels = None
    for local in orders:
        if local is None:
            continue
        if labels is None:
            labels = local
            continue
        missing = local[labels.get_indexer(local) < 0]
        if len(missing):
            if labels.dtype != missing.dtype:
                missing = missing.astype(labels.dtype)
            labels = labels.append(missing)
    return labels


def _covers(labels, union):
    """True if ``labels`` is already the complete shared dictionary, in order."""
    return labels is not None and labels.equals(pd.Index(union))


def _group_dicts(pf, name, rgs=None):
    rgs = pf.row_groups if rgs is None else rgs
    out = {}
    for i, rg in enumerate(pf.row_groups):
        if rg not in rgs:
            continue
        column = _find_column(rg, name)
        if column is None:
            continue
        out[i] = _labels_with_dtype(pf, rg, column)
    return out


def _signature_groups(pf, signed):
    """Resolve a signature specification to row-group positions.

    Accepts row-group positions, slices, ``'all'``, a callable receiving the
    ``ParquetFile``, or an iterable of those.
    """
    if signed is None or signed == [] or signed == ():
        return set()
    if signed == 'all':
        return set(range(len(pf.row_groups)))
    if isinstance(signed, (int, slice)):
        span = range(len(pf.row_groups))[signed]
        return {span} if isinstance(span, int) else set(span)
    if callable(signed):
        return _signature_groups(pf, signed(pf))
    out = set()
    for item in signed:
        out.update(_signature_groups(pf, item))
    return out


def _evidence(pf, name, groups):
    """JSON-ready original evidence for a conflict."""
    rows = []
    for i in groups:
        rg = pf.row_groups[i]
        column = _find_column(rg, name)
        if column is None:
            continue
        cmd = column.meta_data
        labels = _labels_with_dtype(pf, rg, column)
        rows.append({
            'column': name,
            'row_group': i,
            'num_rows': rg.num_rows,
            'dictionary_page_offset': cmd.dictionary_page_offset,
            'data_page_offset': cmd.data_page_offset,
            'total_compressed_size': cmd.total_compressed_size,
            'labels': _jsonable_labels(labels) if labels is not None else None,
            'pages': page_ranges(pf, rg, column),
        })
    return rows


def _code_dtype(nlabels):
    if nlabels <= np.iinfo(np.int8).max:
        return np.dtype('int8')
    if nlabels <= np.iinfo(np.int16).max:
        return np.dtype('int16')
    return np.dtype('int32')


def plan(pf, signed=(), select='all', columns=None):
    """Choose the shared dictionary and the cheapest admissible rewrite set.

    A row group can be preserved only when its dictionary is already identical
    (same labels, same order) to the shared dictionary.  Signed groups must be
    preserved.  The shared dictionary must contain every label seen anywhere,
    otherwise values would be lost; this is also what makes the result
    independent of row-group order for a stock reader.

    Returns a dict with the target labels, preserved/rewritten group indices and
    the rework cost in rows.  Raises :class:`ReworkImpossible` with original
    group/page evidence when the signed groups cannot share one dictionary.
    """
    n = len(pf.row_groups)
    pinned = _signature_groups(pf, signed)
    if select == 'all':
        allowed = set(range(n))
    else:
        allowed = _signature_groups(pf, select)
    rewritten_allowed = allowed - pinned
    names = categorical_columns(pf, columns)
    if not names:
        return {'target': {}, 'preserved': list(range(n)), 'rewritten': [],
                'signed': sorted(pinned), 'cost': 0, 'cost_by_group': {}}

    dicts = {name: _group_dicts(pf, name) for name in names}
    target = {}
    conflicts = []
    for name, orders in dicts.items():
        union = _union_labels(orders.values())
        if union is None:
            continue
        if pinned & set(orders):
            pinned_here = sorted(pinned & set(orders))
            ref = orders[pinned_here[0]]
            bad = [i for i in pinned_here if not orders[i].equals(ref)]
            if bad or not _covers(ref, union):
                # Report the signed groups that disagree (or, when they agree
                # but do not cover every label, all of them).
                groups = sorted(set(pinned_here) & set(bad) | {pinned_here[0]}) \
                    if bad else pinned_here
                evidence = _evidence(pf, name, groups)
                conflicts.append({
                    'column': name,
                    'reason': ('signed row groups disagree on the dictionary'
                               if bad else
                               'signed row groups do not cover every label'),
                    'row_groups': groups,
                    'evidence': evidence,
                })
                continue
            # The signed dictionary is fixed by the signature.
            target[name] = ref
            continue

        # Every label must be in the shared dictionary, so the union is the
        # admissible set.  Rewriting a group lets us choose its order freely;
        # a preserved group forces its existing order.  Prefer a union order
        # that preserves the most rows among groups that may not be rewritten;
        # otherwise any order costs at most those rows anyway.
        blocked = allowed - rewritten_allowed
        blocked_orders = [orders[i] for i in blocked if i in orders]
        if blocked_orders:
            ref = blocked_orders[0]
            if not _covers(ref, union):
                # A non-rewritable group is not the full dictionary; since it
                # cannot be rewritten, no admissible file exists.
                evidence = _evidence(pf, name, sorted(blocked))
                conflicts.append({
                    'column': name,
                    'reason': 'row group(s) that may not be rewritten do not '
                              'carry the complete shared dictionary',
                    'row_groups': sorted(blocked),
                    'evidence': evidence,
                })
                continue
            target[name] = ref
        else:
            # Any group already holding the complete union is a free choice:
            # picking its exact order avoids rewriting it.  Prefer the order
            # shared by the largest number of rows.
            candidates = [i for i, labels in orders.items()
                          if _covers(labels, union)]
            if candidates:
                rows = {i: pf.row_groups[i].num_rows for i in candidates}
                choice = max(candidates,
                             key=lambda i: (
                                 sum(rows[j] for j in candidates
                                     if orders[j].equals(orders[i])),
                                 -i))
                target[name] = orders[choice]
            else:
                target[name] = union

    if conflicts:
        first = conflicts[0]
        msg = (
            'No admissible file: %s. %d conflicting original row group(s), '
            'page evidence attached (dictionary page offsets: %s).' % (
                first['reason'], len(first['row_groups']),
                ', '.join('%s=%s' % (e['row_group'],
                                     e['dictionary_page_offset'])
                          for e in first['evidence'])))
        raise ReworkImpossible(msg, conflicts)

    for name in target:
        target[name] = pd.Index(target[name])

    cost_by_group = {}
    rewritten = set()
    preserved = []
    for i, rg in enumerate(pf.row_groups):
        differs = any(dicts[name].get(i) is not None and
                      not dicts[name][i].equals(target[name])
                      for name in target)
        if differs:
            if i not in rewritten_allowed:
                raise ReworkImpossible(
                    'Row group %d may not be rewritten and its dictionary '
                    'differs from the required shared dictionary.' % i,
                    [{'column': name,
                      'row_groups': [i],
                      'evidence': _evidence(pf, name, [i])}
                     for name in target
                     if dicts[name].get(i) is not None and
                     not dicts[name][i].equals(target[name])])
            rewritten.add(i)
            cost_by_group[i] = rg.num_rows
        else:
            preserved.append(i)

    return {
        'target': {name: {'labels': labels,
                          'code_dtype': _code_dtype(len(labels))}
                   for name, labels in target.items()},
        'preserved': preserved,
        'rewritten': sorted(rewritten),
        'signed': sorted(pinned),
        'cost': sum(cost_by_group.values()),
        'cost_by_group': cost_by_group,
    }


def _encode_dictionary(f, labels, selement, name, compression):
    dph = parquet_thrift.DictionaryPageHeader(
        num_values=len(labels), encoding=parquet_thrift.Encoding.PLAIN, i32=1)
    bdata = encode['PLAIN'](pd.Series(labels, name=name), selement)
    l0 = len(bdata)
    if compression:
        bdata = compress_data(bdata, compression)
    l1 = len(bdata)
    ph = parquet_thrift.PageHeader(
        type=parquet_thrift.PageType.DICTIONARY_PAGE,
        uncompressed_page_size=l0, compressed_page_size=l1,
        dictionary_page_header=dph, crc=None, i32=1)
    page_start = f.tell()
    write_thrift(f, ph)
    f.write(bdata)
    return l0, l1, f.tell() - page_start, len(ph.to_bytes())


def _map_codes(codes, local, labels, code_dtype):
    """Map local dictionary codes onto the shared labels, keeping NULL (``-1``)."""
    remap = pd.Index(labels).get_indexer(pd.Index(local))
    if (remap < 0).any():
        raise ReworkImpossible(
            'Rewritten row group has labels missing from the shared '
            'dictionary: %r' % (list(pd.Index(local)[remap < 0]),))
    codes = np.asarray(codes)
    valid = codes >= 0
    out = codes.astype(code_dtype, copy=True)
    out[valid] = remap[codes[valid]].astype(code_dtype)
    return out


def _write_data_page(f, target_codes, labels, compression):
    """Write one v1 dictionary-encoded data page; return its byte sizes."""
    page_nulls = int((target_codes < 0).sum())
    page = pd.Series(
        pd.Categorical.from_codes(target_codes, categories=labels))
    definition, clean = make_definitions(
        page, page_nulls == 0, datapage_version=1)
    body = encode['RLE_DICTIONARY'](pd.Series(clean.cat.codes), None)
    # V1 data pages compress definitions and values as one block.
    page_body = definition + body
    uncompressed_size = len(page_body)
    if compression:
        page_body = compress_data(page_body, compression)
    dph = parquet_thrift.DataPageHeader(
        num_values=len(target_codes),
        encoding=parquet_thrift.Encoding.RLE_DICTIONARY,
        definition_level_encoding=parquet_thrift.Encoding.RLE,
        repetition_level_encoding=parquet_thrift.Encoding.BIT_PACKED,
        i32=1)
    ph = parquet_thrift.PageHeader(
        type=parquet_thrift.PageType.DATA_PAGE,
        uncompressed_page_size=uncompressed_size,
        compressed_page_size=len(page_body),
        data_page_header=dph, i32=1)
    write_thrift(f, ph)
    f.write(page_body)
    return page_nulls, len(ph.to_bytes()) + uncompressed_size, \
        len(ph.to_bytes()) + len(page_body)


def _write_categorical_chunk(f, pages, name, selement, labels,
                             code_dtype, compression, num_rows):
    """Write one categorical chunk, one source page at a time.

    ``pages`` is an iterable of already-decoded local code arrays.  Rewriting
    page by page keeps peak memory to a single page, not a whole row group.
    The output keeps one data page per input page, so a reader sees the same
    page boundaries as the source.
    """
    chunk_start = f.tell()
    l0, l1, dict_written, dict_header = _encode_dictionary(
        f, labels, selement, name, compression)
    data_page_offset = f.tell()
    nulls = 0
    page_count = 0
    uncompressed = dict_header + l0
    compressed = dict_written
    for codes, local in pages:
        target_codes = _map_codes(codes, local, labels, code_dtype)
        page_nulls, delta_uncompressed, delta_compressed = _write_data_page(
            f, target_codes, labels, compression)
        nulls += page_nulls
        page_count += 1
        uncompressed += delta_uncompressed
        compressed += delta_compressed
    rows = num_rows
    kvm = [
        parquet_thrift.KeyValue(key='num_categories', value=str(len(labels))),
        parquet_thrift.KeyValue(key='numpy_dtype', value=str(code_dtype)),
        parquet_thrift.KeyValue(key='label_dtype',
                                value=str(pd.Index(labels).dtype)),
    ]
    cmd = ThriftObject.from_fields(
        "ColumnMetaData", type=selement.type, path_in_schema=[name],
        encodings=[parquet_thrift.Encoding.PLAIN,
                   parquet_thrift.Encoding.RLE_DICTIONARY],
        codec=(getattr(parquet_thrift.CompressionCodec, compression.upper())
               if compression else 0),
        num_values=rows,
        statistics=parquet_thrift.Statistics(null_count=nulls),
        data_page_offset=data_page_offset,
        dictionary_page_offset=chunk_start,
        key_value_metadata=kvm,
        total_uncompressed_size=uncompressed,
        total_compressed_size=compressed,
        encoding_stats=[
            parquet_thrift.PageEncodingStats(
                page_type=parquet_thrift.PageType.DICTIONARY_PAGE,
                encoding=parquet_thrift.Encoding.PLAIN, count=1, i32=1),
            parquet_thrift.PageEncodingStats(
                page_type=parquet_thrift.PageType.DATA_PAGE,
                encoding=parquet_thrift.Encoding.RLE_DICTIONARY,
                count=page_count, i32=1)],
        i32list=[1, 4])
    return parquet_thrift.ColumnChunk(
        file_offset=chunk_start, meta_data=cmd, file_path=None)


def _copy(f, src, start, size):
    src.seek(start)
    remaining = size
    while remaining:
        block = src.read(min(remaining, 1 << 20))
        if not block:
            raise IOError('Unexpected EOF copying row-group bytes')
        f.write(block)
        remaining -= len(block)


def _decode_pages(pf, rg, column):
    """Yield ``(codes, local_labels)`` for each data page of a chunk.

    Only one page's worth of data is held at a time.  ``codes`` uses the
    source dictionary (``-1`` for NULL); ``local_labels`` is the source
    dictionary, decoded once from the dictionary page.
    """
    name = _column_name(column)
    se = pf.schema.schema_element(column.meta_data.path_in_schema)
    fn = pf.row_group_filename(rg)
    codes_out = []
    local = None
    with pf.open(fn, 'rb') as f:
        start, end = _chunk_span(column)
        f.seek(start)
        while f.tell() < end:
            pos = f.tell()
            header = f.read(4096)
            io_obj = NumpyIO(np.frombuffer(header, dtype=np.uint8))
            ph = from_buffer(io_obj, "PageHeader")
            header_len = io_obj.tell()
            body_len = ph.compressed_page_size
            if header_len == 0 or pos + header_len + body_len > end:
                break
            f.seek(pos + header_len)
            body = f.read(body_len)
            if ph.type == parquet_thrift.PageType.DICTIONARY_PAGE:
                if local is not None:
                    raise ReworkImpossible(
                        'Column %s has more than one dictionary page in row '
                        'group %d.' % (name, pf.row_groups.index(rg)))
                raw = decompress_data(body, ph.uncompressed_page_size,
                                      column.meta_data.codec)
                labels = core.read_dictionary_page(
                    NumpyIO(np.frombuffer(raw, dtype=np.uint8)),
                    pf.schema, ph, column.meta_data,
                    utf=se.converted_type == parquet_thrift.ConvertedType.UTF8)
                local = core.convert(labels, se)
                continue
            if ph.type not in (parquet_thrift.PageType.DATA_PAGE,
                              parquet_thrift.PageType.DATA_PAGE_V2):
                continue
            if local is None:
                raise ReworkImpossible(
                    'Column %s in row group %d has no dictionary page.' %
                    (name, pf.row_groups.index(rg)))
            if ph.type == parquet_thrift.PageType.DATA_PAGE:
                daph = ph.data_page_header
                enc = daph.encoding
                raw = decompress_data(body, ph.uncompressed_page_size,
                                      column.meta_data.codec)
                page_io = NumpyIO(np.frombuffer(raw, dtype=np.uint8))
                rep, defi, n = _read_levels(page_io, daph, pf, column)
                n_values = daph.num_values - _null_count(defi, n)
            else:
                daph = ph.data_page_header_v2
                enc = daph.encoding
                raw = decompress_data(
                    body, ph.uncompressed_page_size, column.meta_data.codec) \
                    if daph.is_compressed else body
                page_io = NumpyIO(np.frombuffer(raw, dtype=np.uint8))
                page_io.seek(daph.repetition_levels_byte_length)
                defi, n = _read_v2_defi(page_io, daph, pf, column)
                page_io.seek(daph.repetition_levels_byte_length +
                             daph.definition_levels_byte_length)
                n_values = daph.num_values - daph.num_nulls
            if enc not in (parquet_thrift.Encoding.PLAIN_DICTIONARY,
                           parquet_thrift.Encoding.RLE_DICTIONARY):
                raise ReworkImpossible(
                    'Column %s in row group %d is not dictionary-encoded on '
                    'every data page.' % (name, pf.row_groups.index(rg)))
            width = page_io.read_byte()
            if width:
                # The bit-packed decoder writes one 32-bit item per value and
                # consumes a whole run regardless of output room, so a page must
                # be decoded as a unit.  Memory is bounded by the largest data
                # page actually rewritten, not by the whole file.
                out = np.empty(n_values, dtype='int32')
                remaining = len(raw) - page_io.tell()
                core.encoding.read_rle_bit_packed_hybrid(
                    page_io, width, remaining,
                    NumpyIO(out.view('uint8')), itemsize=4)
                out = out[:n_values]
            else:
                out = np.zeros(n_values, dtype='int32')
            total = daph.num_values
            max_def = pf.schema.max_definition_level(
                column.meta_data.path_in_schema)
            if defi is None:
                page_codes = out
            else:
                page_codes = np.full(total, -1, dtype='int32')
                page_codes[defi == max_def] = out
            yield page_codes, local


def _null_count(defi, n):
    return 0 if defi is None else int(n - (defi == defi.max()).sum())


def _read_levels(page_io, daph, pf, column):
    """Read repetition/definition levels of a v1 page; returns rep, defi, n."""
    rep = core.read_rep(page_io, daph, pf.schema, column.meta_data)
    defi, _ = core.read_def(page_io, daph, pf.schema, column.meta_data)
    return rep, defi, daph.num_values


def _read_v2_defi(page_io, daph, pf, column):
    n = daph.num_values
    max_def = pf.schema.max_definition_level(column.meta_data.path_in_schema)
    if not max_def or not daph.num_nulls:
        page_io.seek(daph.repetition_levels_byte_length)
        return None, n
    page_io.seek(daph.repetition_levels_byte_length)
    width = core.encoding.width_from_max_int(max_def)
    defi = np.empty(n, dtype=np.uint8)
    core.encoding.read_rle_bit_packed_hybrid(
        NumpyIO(page_io.read(daph.definition_levels_byte_length)),
        width, n, NumpyIO(defi), itemsize=1)
    return defi, n


def _copy_chunk(f, src, column):
    start, end = _chunk_span(column)
    new_start = f.tell()
    _copy(f, src, start, end - start)
    # ``THriftObject.copy`` is shallow; the nested ``ColumnMetaData`` would
    # otherwise be shared with the source and the offset fixes below would
    # corrupt the original metadata used for the manifest.
    new_column = deepcopy(column)
    new_column.file_offset = new_start
    new_column.meta_data.data_page_offset += new_start - start
    if new_column.meta_data.dictionary_page_offset is not None:
        new_column.meta_data.dictionary_page_offset += new_start - start
    new_column.meta_data.index_page_offset = None
    new_column.meta_data.bloom_filter_offset = None
    new_column.offset_index_offset = None
    new_column.offset_index_length = None
    new_column.column_index_offset = None
    new_column.column_index_length = None
    return new_column


def _rewrite_row_group(pf, rg, f, src, target, compression):
    columns = []
    for column in rg.columns:
        name = _column_name(column)
        info = target.get(name)
        if info is None or _nested(pf, column):
            columns.append(_copy_chunk(f, src, column))
            continue
        selement = pf.schema.schema_element(name)
        columns.append(_write_categorical_chunk(
            f, _decode_pages(pf, rg, column), name, selement, info['labels'],
            info['code_dtype'], compression, rg.num_rows))
    return ThriftObject.from_fields(
        "RowGroup", num_rows=rg.num_rows, columns=columns,
        total_byte_size=sum(c.meta_data.total_uncompressed_size
                            for c in columns))


def _update_pandas_metadata(fmd, target):
    if not target:
        return fmd
    kvs = list(fmd.key_value_metadata or [])
    for kv in kvs:
        if kv.key != b'pandas':
            continue
        meta = json.loads(kv.value)
        for column in meta.get('columns', []):
            if column.get('name') in target:
                column.setdefault('metadata', {})['num_categories'] = \
                    len(target[column['name']]['labels'])
        kv.value = json.dumps(meta, sort_keys=True).encode()
    return fmd


def _row_manifest(pf, rg, source_index, preserved, rewritten, new_start):
    start, end = _row_group_span(rg)
    columns = []
    for column in rg.columns:
        name = _column_name(column)
        columns.append({
            'path_in_schema': list(column.meta_data.path_in_schema),
            'rewritten': name in rewritten,
            'source': {
                'dictionary_page_offset': column.meta_data.dictionary_page_offset,
                'data_page_offset': column.meta_data.data_page_offset,
                'total_compressed_size': column.meta_data.total_compressed_size,
                'pages': page_ranges(pf, rg, column),
            },
        })
    return {
        'source_row_group': source_index,
        'num_rows': rg.num_rows,
        'preserved': bool(preserved),
        # For preserved groups this is the exact byte range moved from the
        # source; for rewritten groups it is the source range that was replaced.
        'source_byte_range': [start, end],
        'output_byte_range': [new_start, new_start + (end - start)],
        'sha256': _range_digest(pf, rg, start, end),
        'columns': columns,
    }


def _range_digest(pf, rg, start, end):
    fn = pf.row_group_filename(rg)
    digest = hashlib.sha256()
    with pf.open(fn, 'rb') as f:
        f.seek(start)
        remaining = end - start
        while remaining:
            block = f.read(min(remaining, 1 << 20))
            if not block:
                break
            digest.update(block)
            remaining -= len(block)
    return digest.hexdigest()


def compact(input_path, output_path=None, *, signed=(), select='all',
            compression=None, columns=None, row_group_order=None,
            open_with=open, manifest_path=None):
    """Write a single-dictionary copy, rewriting only what is necessary.

    Parameters
    ----------
    input_path : str or ParquetFile
        Simple (single-file) data-set.  Directories and ``_metadata`` files are
        not supported.
    output_path : str, optional
        Defaults to ``<input>.compact.parquet``.
    signed : iterable
        Row groups whose physical bytes must be preserved.  Accepts positions,
        slices, ``'all'``, callables or an iterable of these.
    select : 'all' or iterable
        Row groups allowed to be rewritten.  Others are treated as signed.
    compression : str or None
        Compression for rewritten categorical pages.  Other chunks keep the
        compression they already have.
    columns : iterable of str, optional
        Columns to unify.  Defaults to the pandas-metadata categorical columns.
    row_group_order : iterable of int, optional
        Output order, given as source row-group positions.  The default keeps
        the input order.
    open_with : callable
        ``open_with(path, mode)`` used for reading and writing.
    manifest_path : str or None
        Page-evidence JSON.  Defaults to ``<output>.manifest.json``; pass
        ``False`` to skip writing it.

    Returns
    -------
    dict with ``output``, ``plan``, ``manifest`` and ``rework_cost``.
    """
    from fastparquet import ParquetFile
    pf = input_path if isinstance(input_path, ParquetFile) else ParquetFile(
        input_path, open_with=open_with)
    if pf.file_scheme != 'simple':
        raise ValueError('compact() requires a simple (single-file) data-set')
    p = plan(pf, signed=signed, select=select, columns=columns)
    target = p['target']
    output_path = output_path or (pf.fn + '.compact.parquet')
    order = list(row_group_order) if row_group_order is not None \
        else list(range(len(pf.row_groups)))
    if sorted(order) != list(range(len(pf.row_groups))):
        raise ValueError('row_group_order must be a permutation of row groups')

    tmp = output_path + '.tmp'
    src = pf.open(pf.fn, 'rb')
    manifest = {
        'source': pf.fn,
        'output': output_path,
        'signed_row_groups': p['signed'],
        'preserved_row_groups': p['preserved'],
        'rewritten_row_groups': p['rewritten'],
        'rework_rows': p['cost'],
        'rework_by_group': {str(k): v for k, v in p['cost_by_group'].items()},
        'shared_dictionaries': {
            name: {'num_categories': len(info['labels']),
                   'labels': _jsonable_labels(info['labels'])}
            for name, info in target.items()},
        'row_groups': [],
        'rewritten_byte_ranges': [],
    }
    rgs = []
    with open_with(tmp, 'wb') as f:
        f.write(MARKER)
        for i in order:
            rg = pf.row_groups[i]
            preserved = i not in p['rewritten']
            new_start = f.tell()
            if preserved:
                start, end = _row_group_span(rg)
                _copy(f, src, start, end - start)
                new_rg = deepcopy(rg)
                for column in new_rg.columns:
                    column.file_offset = new_start + (column.file_offset or 0) - start
                    column.meta_data.data_page_offset += new_start - start
                    if column.meta_data.dictionary_page_offset is not None:
                        column.meta_data.dictionary_page_offset += \
                            new_start - start
                    column.meta_data.index_page_offset = None
                    column.meta_data.bloom_filter_offset = None
                    column.offset_index_offset = None
                    column.offset_index_length = None
                    column.column_index_offset = None
                    column.column_index_length = None
            else:
                new_rg = _rewrite_row_group(pf, rg, f, src, target,
                                            compression)
            group_end = f.tell()
            rgs.append(new_rg)
            entry = _row_manifest(
                pf, rg, i, preserved,
                set(target) & {_column_name(c) for c in rg.columns},
                new_start)
            entry['output_byte_range'] = [new_start, group_end]
            entry['output_position'] = len(rgs) - 1
            entry['output_columns'] = [
                {
                    'path_in_schema': list(c.meta_data.path_in_schema),
                    'dictionary_page_offset': c.meta_data.dictionary_page_offset,
                    'data_page_offset': c.meta_data.data_page_offset,
                    'total_compressed_size': c.meta_data.total_compressed_size,
                }
                for c in new_rg.columns
            ]
            if not preserved:
                manifest['rewritten_byte_ranges'].append(
                    [i, new_start, group_end])
            manifest['row_groups'].append(entry)

    fmd = pf.fmd.copy()
    fmd.row_groups = rgs
    fmd.num_rows = sum(rg.num_rows for rg in rgs)
    _update_pandas_metadata(fmd, target)
    with open_with(tmp, 'ab') as f:
        foot_size = write_thrift(f, fmd)
        f.write(struct.pack('<I', foot_size))
        f.write(MARKER)
    src.close()
    os.replace(tmp, output_path)
    if manifest_path is None:
        manifest_path = output_path + '.manifest.json'
    if manifest_path:
        with open(manifest_path, 'w') as f:
            json.dump(manifest, f, indent=2)
    return {'output': output_path, 'plan': p, 'manifest': manifest,
            'rework_cost': p['cost']}


def verify(output_path, manifest_path=None, open_with=open):
    """Re-check a compacted file against its manifest.

    Every preserved row group must occur byte-for-byte at the recorded output
    range, with the recorded SHA-256.  For every column chunk, the page header
    sizes parsed from the delivered file must match the physical bytes.

    Returns a list of problems (empty when the file verifies).
    """
    from fastparquet import ParquetFile
    manifest_path = manifest_path or output_path + '.manifest.json'
    with open(manifest_path) as f:
        manifest = json.load(f)
    problems = []
    pf = ParquetFile(output_path, open_with=open_with)
    for entry in manifest['row_groups']:
        rg = pf.row_groups[entry['output_position']]
        start, end = entry['output_byte_range']
        if entry['preserved']:
            digest = hashlib.sha256()
            with open_with(output_path, 'rb') as f:
                f.seek(start)
                remaining = end - start
                while remaining:
                    block = f.read(min(remaining, 1 << 20))
                    if not block:
                        problems.append('row group %d: short read at %d' %
                                        (entry['source_row_group'], start))
                        break
                    digest.update(block)
                    remaining -= len(block)
            if digest.hexdigest() != entry['sha256']:
                problems.append('row group %d: preserved bytes differ from '
                                'source hash' % entry['source_row_group'])
        for column, out_column in zip(entry.get('output_columns', []),
                                      rg.columns):
            if list(out_column.meta_data.path_in_schema) != \
                    column['path_in_schema']:
                problems.append('row group %d: column order differs' %
                                entry['source_row_group'])
                continue
            if out_column.meta_data.data_page_offset != \
                    column['data_page_offset']:
                problems.append('row group %d / %s: data page offset differs' %
                                (entry['source_row_group'], column['path_in_schema']))
            for page in page_ranges(pf, rg, out_column):
                if page['offset'] + page['header_length'] + \
                        page['compressed_page_size'] > end:
                    problems.append(
                        'row group %d / %s: page at %d overruns group' %
                        (entry['source_row_group'], column['path_in_schema'],
                         page['offset']))
            if entry['preserved'] and 'source' in column:
                # Spot-check the signed pages at their shifted output offset:
                # every page's header+body digest must match the manifest.
                source = column['source']
                shift = start - entry['source_byte_range'][0]
                out_pages = {(p['offset'] - shift):
                             dict(p, offset=p['offset'] - shift)
                             for p in page_ranges(pf, rg, out_column)}
                for page in source['pages']:
                    out_page = out_pages.get(page['offset'])
                    if out_page is None:
                        problems.append(
                            'row group %d / %s: signed page at %d is missing '
                            'from the delivered file' %
                            (entry['source_row_group'],
                             column['path_in_schema'], page['offset']))
                    elif out_page['sha256'] != page['sha256']:
                        problems.append(
                            'row group %d / %s: signed page at %d differs' %
                            (entry['source_row_group'],
                             column['path_in_schema'], page['offset']))
    return problems


def _parse_groups(text):
    out = []
    for part in str(text).split(','):
        part = part.strip()
        if not part:
            continue
        out.append(int(part))
    return out


def main(argv=None):
    """Command-line entry point: ``python -m fastparquet.rework``.

    Example::

        python -m fastparquet.rework in.parq --out out.parq \\
            --signed 0 --compression SNAPPY
    """
    import argparse
    parser = argparse.ArgumentParser(
        description='Rewrite a simple Parquet file with one shared dictionary '
                    'per categorical column, preserving signed row groups.')
    parser.add_argument('input')
    parser.add_argument('--out', dest='output', default=None)
    parser.add_argument('--signed', default='',
                        help='comma-separated row-group positions to keep '
                             'byte-identical')
    parser.add_argument('--select', default='all',
                        help='"all" or a comma-separated list of row groups '
                             'allowed to be rewritten')
    parser.add_argument('--compression', default=None)
    parser.add_argument('--order', default=None,
                        help='comma-separated source row-group positions')
    parser.add_argument('--manifest', default=None)
    parser.add_argument('--no-manifest', action='store_true')
    parser.add_argument('--verify', action='store_true',
                        help='re-check the delivered file against its manifest')
    args = parser.parse_args(argv)
    select = 'all' if args.select == 'all' else _parse_groups(args.select)
    result = compact(
        args.input, args.output, signed=_parse_groups(args.signed),
        select=select, compression=args.compression,
        row_group_order=(_parse_groups(args.order) if args.order else None),
        manifest_path=(False if args.no_manifest else args.manifest))
    print('wrote %s (rework cost: %d rows)' %
          (result['output'], result['rework_cost']))
    if args.verify:
        problems = verify(result['output'])
        if problems:
            for problem in problems:
                print('VERIFY:', problem)
            raise SystemExit(1)
        print('verified')
    return result


if __name__ == '__main__':
    main()
