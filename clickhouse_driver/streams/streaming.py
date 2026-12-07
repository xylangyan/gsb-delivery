"""
Streaming native writer for ``Map(String, JSON)`` and
``Array(Map(String, JSON))`` columns.

The ordinary :func:`clickhouse_driver.columns.service.write_column`
needs the whole block in memory at once: the JSON object prefix (the
sorted dynamic path list) is data-dependent, and the JSON body is
columnar (one discriminator block and one value run per path). A long
archive cannot pay for keeping every consumed JSON document, every
offset table entry and every per-value type position in memory.

This writer pulls ``(key, json_dict)`` pairs one at a time from a
forward-only source and serialises each occurrence *immediately* into a
local temporary spool directory:

  * outer Array offsets, per-Map offsets, Map keys -- one spool file
    each, appended per occurrence;
  * JSON leaf values -- sectioned spool files per observed
    ``(path, spec)`` whose on-disk concatenation order reproduces the
    columnar native body exactly (Array offsets stay cumulative, Tuple
    sub-columns stay grouped);
  * JSON discriminators -- one byte file per dynamic path (one byte per
    consumed JSON item);
  * in memory -- only path names, specs, occurrence counts and the
    scratch objects for the pair currently being consumed.

Nothing is written to the destination until the whole source has been
consumed successfully: if the source raises, or a value cannot be
serialised in streaming mode, the temporary area is discarded and the
append-only destination receives zero bytes.

Source protocol (all levels are plain forward iterators; restarting an
exhausted iterator is never attempted):

  * ``Array(Map(String, JSON))``: rows -> maps -> ``(key, value)``
    pairs. An empty map is a map iterator yielding zero pairs; an empty
    array is a row iterator yielding zero maps.
  * ``Map(String, JSON)``: rows -> ``(key, value)`` pairs, one map per
    row.

The borrowed ``value`` dict is inspected once, when the pair is handed
over, so the caller may clear and refill it before yielding the next
pair.
"""

import os
import shutil
import struct
import tempfile

from ..columns.dynamiccolumn import (
    DYNAMIC_V2,
    SHARED_VARIANT_NAME,
    VARIANT_MODE_BASIC,
)
from ..columns.mapcolumn import comma_re
from ..columns.service import get_column_by_spec
from ..columns.newjsoncolumn import OBJECT_V2
from ..varint import make_varint, write_varint
from ..writer import write_binary_str, write_binary_uint64


_UINT64_STRUCT = struct.Struct('<Q')
_COPY_CHUNK = 1 << 16
_ZERO_BLOCK = b'\x00' * _COPY_CHUNK


class StreamingValueError(ValueError):
    """Raised when a value cannot be written by the streaming writer.

    The destination sink is guaranteed to be untouched when this (or any
    other) exception propagates: all partial bytes live in the temporary
    spool area, which is discarded.
    """


class AppendOnlySink(object):
    """Write-only, forward-only view of a local archive buffer.

    Wraps any binary file-like object exposing ``write`` (and optionally
    ``flush``). The wrapper deliberately exposes no read/seek/truncate
    surface and tracks how many bytes have been committed, so callers can
    prove a failed block added nothing after their marker.
    """

    __slots__ = ('_stream', '_size')

    def __init__(self, stream):
        self._stream = stream
        position = stream.tell() if hasattr(stream, 'tell') else None
        self._size = position if isinstance(position, int) else 0

    @property
    def size(self):
        return self._size

    def write(self, data):
        self._stream.write(data)
        self._size += len(data)

    def flush(self):
        flush = getattr(self._stream, 'flush', None)
        if flush is not None:
            flush()


class _SpoolBuffer(object):
    """Minimal buffered-writer surface over a real spool file.

    The column writers only need ``write`` plus ``write_strings`` (used
    by the String column); keeping this pure Python avoids pulling the
    Cython buffered writer into temporary-file territory.
    """

    __slots__ = ('_file',)

    def __init__(self, file):
        self._file = file

    def write(self, data):
        self._file.write(data)

    def flush(self):
        self._file.flush()

    def write_strings(self, items, encoding=None):
        for value in items:
            if not isinstance(value, bytes):
                value = value.encode(encoding or 'utf-8')
            self.write(make_varint(len(value)))
            self.write(value)


def _parse_column_spec(spec):
    """Return ``(container, key_spec, value_spec)`` for the supported
    streaming specs; raise for anything else."""
    spec = spec.strip()

    if spec.startswith('Array(') and spec.endswith(')'):
        container = 'array'
        map_spec = spec[6:-1].strip()
    else:
        container = 'map'
        map_spec = spec

    if not (map_spec.startswith('Map(') and map_spec.endswith(')')):
        raise StreamingValueError(
            'Streaming writer supports Map(String, JSON) and '
            'Array(Map(String, JSON)), got {}'.format(spec))

    parts = comma_re.split(map_spec[4:-1])
    if len(parts) != 2:
        raise StreamingValueError(
            'Cannot parse Map spec {}'.format(map_spec))
    key_spec, value_spec = parts[0].strip(), parts[1].strip()
    if key_spec != 'String' or value_spec != 'JSON':
        raise StreamingValueError(
            'Streaming writer supports String keys and JSON values, '
            'got {}'.format(spec))

    return container, key_spec, value_spec


# ----------------------------------------------------------------------
# Sectioned leaf spools
#
# Each spool accepts one row value at a time and, at commit, emits the
# exact native column body for every row consumed. On-disk section order
# mirrors the production column writers (Array: offsets then nulls then
# leaves; Tuple: one full sub-column body at a time), so nothing larger
# than the current row ever sits in memory.
# ----------------------------------------------------------------------


class _LeafSpool(object):
    def __init__(self, tmp_dir, seq, registry, context):
        self._tmp_dir = tmp_dir
        self._seq = seq
        self._registry = registry
        self._context = context
        self._files = []

    def _open(self, prefix):
        self._seq[0] += 1
        path = os.path.join(
            self._tmp_dir, '{}-{}'.format(prefix, self._seq[0]))
        file = open(path, 'w+b')
        # Register centrally so a failure while building a nested spool
        # never leaves an already-opened sibling file without a closer.
        self._registry.append(file)
        self._files.append(file)
        return file

    def commit(self, sink):
        for file in self._files:
            file.flush()
            file.seek(0)
            while True:
                block = file.read(_COPY_CHUNK)
                if not block:
                    break
                sink.write(block)


class _ScalarSpool(_LeafSpool):
    """Bare scalar column (Int64, Float64, Bool, String, ...).

    Single-value encodings concatenate into the column body directly."""

    def __init__(self, spec, tmp_dir, seq, registry, context):
        super(_ScalarSpool, self).__init__(
            tmp_dir, seq, registry, context)
        self._column = get_column_by_spec(
            spec, {'context': context})
        self._buf = _SpoolBuffer(self._open('scalar'))
        self.null_value = self._column.null_value
        self.rows = 0

    def add(self, value):
        self._column.write_items([value], self._buf)
        self.rows += 1


class _NullableSpool(_LeafSpool):
    """Nullable(inner): null map first, then the inner body with one
    placeholder entry per null row, matching Column.prepare_items."""

    def __init__(self, inner_spec, tmp_dir, seq, registry, context):
        super(_NullableSpool, self).__init__(
            tmp_dir, seq, registry, context)
        self._nulls = self._open('nulls')
        self._inner = _build_spool(
            inner_spec, tmp_dir, seq, registry, context)
        self._null_placeholder = self._inner.null_value
        self.rows = 0

    def add(self, value):
        is_null = value is None
        self._nulls.write(b'\x01' if is_null else b'\x00')
        self._inner.add(self._null_placeholder if is_null else value)
        self.rows += 1

    def commit(self, sink):
        self._nulls.flush()
        self._nulls.seek(0)
        while True:
            block = self._nulls.read(_COPY_CHUNK)
            if not block:
                break
            sink.write(block)
        self._inner.commit(sink)


class _ArraySpool(_LeafSpool):
    """Array(inner): cumulative UInt64 offsets, then the inner body over
    the flattened elements."""

    def __init__(self, inner_spec, tmp_dir, seq, registry, context):
        super(_ArraySpool, self).__init__(
            tmp_dir, seq, registry, context)
        self._offsets = self._open('array-offsets')
        self._inner = _build_spool(
            inner_spec, tmp_dir, seq, registry, context)
        self._total = 0
        self.rows = 0

    @property
    def null_value(self):
        return []

    def add(self, value):
        self._total += len(value)
        self._offsets.write(_UINT64_STRUCT.pack(self._total))
        for element in value:
            self._inner.add(element)
        self.rows += 1

    def commit(self, sink):
        self._offsets.flush()
        self._offsets.seek(0)
        while True:
            block = self._offsets.read(_COPY_CHUNK)
            if not block:
                break
            sink.write(block)
        self._inner.commit(sink)


class _TupleSpool(_LeafSpool):
    """Tuple(...): each sub-column's full body in declaration order."""

    def __init__(self, element_specs, tmp_dir, seq, registry, context):
        super(_TupleSpool, self).__init__(
            tmp_dir, seq, registry, context)
        self._elements = [
            _build_spool(spec, tmp_dir, seq, registry, context)
            for spec in element_specs
        ]
        self.null_value = tuple(
            element.null_value for element in self._elements)
        self.rows = 0

    def add(self, value):
        for element, sub_value in zip(self._elements, value):
            element.add(sub_value)
        self.rows += 1

    def commit(self, sink):
        for element in self._elements:
            element.commit(sink)


def _split_top_level(inner):
    parts = []
    depth = 0
    start = 0
    for i, ch in enumerate(inner):
        if ch == '(':
            depth += 1
        elif ch == ')':
            depth -= 1
        elif ch == ',' and depth == 0:
            parts.append(inner[start:i].strip())
            start = i + 1
    last = inner[start:].strip()
    if last:
        parts.append(last)
    return parts


def _build_spool(spec, tmp_dir, seq, registry, context):
    spec = spec.strip()

    if spec.startswith('Nullable('):
        return _NullableSpool(
            spec[9:-1].strip(), tmp_dir, seq, registry, context)

    if spec.startswith('Array('):
        return _ArraySpool(
            spec[6:-1].strip(), tmp_dir, seq, registry, context)

    if spec.startswith('Tuple('):
        return _TupleSpool(
            _split_top_level(spec[6:-1]), tmp_dir, seq, registry, context)

    if spec.startswith('LowCardinality(') or spec.startswith('Map(') \
            or spec == 'JSON' or 'JSON' in spec:
        # Arrays/rows of objects need the block writer's nested object
        # prefixes, which cannot be emitted one value at a time. Fail the
        # whole block atomically rather than produce a partial archive.
        raise StreamingValueError(
            'Streaming writer cannot serialise spec {}'.format(spec))

    return _ScalarSpool(spec, tmp_dir, seq, registry, context)


class _JsonSpooler(object):
    """Serialises one JSON column's worth of items into spool files.

    One item is one Map value (one ``(key, value)`` pair's value dict).
    Memory holds path names, specs and counts only; every payload byte
    lives on disk.
    """

    def __init__(self, tmp_dir, context):
        self._tmp_dir = tmp_dir
        self._context = context
        # Reuse the production JSON column's own unfolding/spec
        # inference so streaming and block writes classify values
        # identically. Only its pure-Python helpers are used.
        self._json_column = get_column_by_spec(
            'JSON', {'context': context})
        self._string_column = self._json_column.string_column

        self._seq = [0]
        # Every opened spool file (discriminators and leaf sections) is
        # registered here so a failure while constructing a nested spool
        # still lets close() release every handle opened so far.
        self._registry = []
        # path -> {'disc_file', 'specs': {spec: spool}, 'ids': [spec]}
        self._paths = {}
        self.item_count = 0

    def _new_file(self, prefix):
        self._seq[0] += 1
        path = os.path.join(
            self._tmp_dir, '{}-{}'.format(prefix, self._seq[0]))
        file = open(path, 'w+b')
        self._registry.append(file)
        return file

    def add(self, value):
        """Account and spool one JSON item."""
        item_index = self.item_count
        self.item_count = item_index + 1

        if value is None:
            value = {}
        elif isinstance(value, str):
            from ..util.compat import json
            value = json.loads(value)
        elif not isinstance(value, dict):
            raise StreamingValueError(
                'JSON Map values must be dict or JSON text, got {}'.format(
                    type(value)))

        # Same per-item unfolding the block writer uses, discarded as
        # soon as the leaf bytes have been spooled. The borrowed dict
        # itself is never retained. ``_unfold_json_item`` leaves a
        # trailing dot on each dotted path; the block writer strips it
        # in ``_unfold_json``, so do the same here.
        unfolded = self._json_column._unfold_json_item(
            value, depth=0, result={}, row_count=0)

        present = {}
        for dotted_path, spec_groups in unfolded.items():
            path = dotted_path[:-1]
            path_state = self._paths.get(path)
            if path_state is None:
                disc_file = self._new_file('disc')
                # Backfill discriminator bytes for the items already
                # consumed before this path was first seen. Write in
                # fixed chunks so a long archive never allocates an
                # item-count-sized bytes object in one go.
                remaining = item_index
                while remaining:
                    chunk = min(remaining, _COPY_CHUNK)
                    disc_file.write(b'\xff' * chunk)
                    remaining -= chunk
                path_state = {'disc_file': disc_file, 'specs': {},
                              'ids': []}
                self._paths[path] = path_state

            for spec, group in spec_groups.items():
                spool = path_state['specs'].get(spec)
                if spool is None:
                    spool = _build_spool(
                        spec, self._tmp_dir, self._seq,
                        self._registry, self._context)
                    path_state['specs'][spec] = spool
                    path_state['ids'].append(spec)
                leaf_value = group['values'][0]
                if spec.startswith('Array('):
                    # Mirror NewJsonColumn._write_values: mixed arrays
                    # are coerced to the inferred element spec before the
                    # column writer sees them.
                    leaf_value = self._json_column._preprocess_array(
                        [leaf_value], spec[6:-1])[0]
                spool.add(leaf_value)
                # Local discriminator: 1-based position in the path's
                # spec creation order; translated to the global Variant
                # index at commit time.
                present[path] = path_state['ids'].index(spec) + 1

        # Every path gets exactly one discriminator byte per item,
        # including paths absent from this item.
        for path, path_state in self._paths.items():
            local_id = present.get(path)
            if local_id is None:
                path_state['disc_file'].write(b'\xff')
            else:
                path_state['disc_file'].write(struct.pack('B', local_id))

    def write_prefix(self, sink):
        write_binary_uint64(OBJECT_V2, sink)
        path_names = sorted(self._paths)
        write_varint(len(path_names), sink)
        _write_strings(sink, path_names)

        for path in path_names:
            specs = sorted(self._paths[path]['specs'])
            write_binary_uint64(DYNAMIC_V2, sink)
            write_varint(len(specs), sink)
            _write_strings(sink, specs)
            write_binary_uint64(VARIANT_MODE_BASIC, sink)

    def write_body(self, sink):
        for path in sorted(self._paths):
            path_state = self._paths[path]
            specs = sorted(path_state['specs'])
            self._write_discriminators(path_state, specs, sink)

            for spec in specs:
                path_state['specs'][spec].commit(sink)

        # Shared-data Array(Tuple(String, String)) offsets: all zero.
        total = self.item_count * 8
        while total:
            chunk = min(total, _COPY_CHUNK)
            sink.write(_ZERO_BLOCK[:chunk])
            total -= chunk

    def _write_discriminators(self, path_state, specs, sink):
        # Global discriminator index follows the Variant column's
        # alphabetical sort including the implicit SharedVariant,
        # matching NewJsonColumn._get_row_positions. The remap table is
        # bounded by the number of specs on this path; the per-item
        # discriminator bytes themselves stay on disk and are re-emitted
        # one fixed-size chunk at a time, never accumulated.
        sorted_names = sorted(specs + [SHARED_VARIANT_NAME])
        global_index = {name: i for i, name in enumerate(sorted_names)}
        local_to_global = {
            local_id: global_index[spec]
            for local_id, spec in enumerate(path_state['ids'], start=1)
        }

        disc_file = path_state['disc_file']
        disc_file.flush()
        disc_file.seek(0)
        written = 0
        while True:
            block = disc_file.read(_COPY_CHUNK)
            if not block:
                break
            written += len(block)
            sink.write(bytes(
                0xff if byte == 0xff else local_to_global[byte]
                for byte in block
            ))

        if written != self.item_count:
            raise StreamingValueError(
                'Discriminator spool truncated: have {} bytes, '
                'want {}'.format(written, self.item_count))

    def close(self):
        for file in self._registry:
            try:
                file.close()
            except ValueError:
                pass

    def stats(self):
        return {
            'json_items': self.item_count,
            'paths': {
                path: {
                    spec: spool.rows
                    for spec, spool in path_state['specs'].items()
                }
                for path, path_state in self._paths.items()
            },
        }


def _write_strings(sink, values):
    for value in values:
        write_binary_str(value, sink)


def stream_write_column(sink, spec, rows, context, tmp_dir=None):
    """Stream one native column into an :class:`AppendOnlySink`.

    ``rows`` is the forward-only source described in the module docstring.
    Returns a stats dict with row/map/pair counts and per-path JSON
    occurrence counts. The sink is touched only after the whole source
    has been consumed without error.
    """
    container, _, _ = _parse_column_spec(spec)

    own_tmp_dir = tmp_dir is None
    if own_tmp_dir:
        tmp_dir = tempfile.mkdtemp(prefix='ch-stream-')

    outer_offsets = None
    map_offsets = None
    keys_file = None
    spooler = None
    try:
        if container == 'array':
            outer_offsets = open(
                os.path.join(tmp_dir, 'outer-offsets'), 'w+b')
        map_offsets = open(
            os.path.join(tmp_dir, 'map-offsets'), 'w+b')
        keys_file = open(os.path.join(tmp_dir, 'keys'), 'w+b')
        spooler = _JsonSpooler(tmp_dir, context)
        keys_buf = _SpoolBuffer(keys_file)

        row_count = 0
        map_count = 0
        pair_count = 0

        for row in rows:
            row_count += 1

            if container == 'map':
                # Bare Map column: each row is one map of pairs.
                map_iterables = (row,)
            else:
                map_iterables = row

            for pairs in map_iterables:
                map_count += 1

                for key, value in pairs:
                    if not isinstance(key, str):
                        raise StreamingValueError(
                            'Map keys must be str, got {}'.format(type(key)))
                    pair_count += 1
                    write_binary_str(key, keys_buf)
                    spooler.add(value)

                # Inner Map offset: cumulative pair count. An empty map
                # simply repeats the previous total.
                map_offsets.write(_UINT64_STRUCT.pack(pair_count))

            if container == 'array':
                # Outer Array offset: cumulative map count. An empty row
                # repeats the previous total, distinct from an empty map.
                outer_offsets.write(_UINT64_STRUCT.pack(map_count))

        keys_buf.flush()

        if pair_count != spooler.item_count:
            raise StreamingValueError(
                'Pair/JSON item count mismatch: {} vs {}'.format(
                    pair_count, spooler.item_count))

        # Commit point: every byte below goes straight to the
        # append-only sink, in native column order (state prefix first).
        spooler.write_prefix(sink)
        if container == 'array':
            _copy_file(outer_offsets, sink)
        _copy_file(map_offsets, sink)
        _copy_file(keys_file, sink)
        spooler.write_body(sink)
        sink.flush()

        stats = spooler.stats()
        stats.update({
            'rows': row_count,
            'maps': map_count,
            'pairs': pair_count,
        })
        return stats

    finally:
        if spooler is not None:
            spooler.close()
        for file in (outer_offsets, map_offsets, keys_file):
            if file is not None:
                file.close()
        if own_tmp_dir:
            shutil.rmtree(tmp_dir, ignore_errors=True)


def _copy_file(file, sink):
    file.flush()
    file.seek(0)
    while True:
        block = file.read(_COPY_CHUNK)
        if not block:
            break
        sink.write(block)


class StreamingRows(object):
    """Marks a forward-only row source for :func:`stream_write_block`.

    The wrapped iterable follows the module-level source protocol and is
    consumed exactly once. A plain list/tuple source is treated as an
    in-memory column instead and goes through the ordinary writer.
    """

    __slots__ = ('rows',)

    def __init__(self, rows):
        self.rows = rows


def _is_streaming_spec(spec):
    try:
        _parse_column_spec(spec)
    except StreamingValueError:
        return False
    return True


def stream_write_block(sink, columns_with_types, sources, context,
                       tmp_dir=None):
    """Stream one native block into an :class:`AppendOnlySink`.

    ``columns_with_types`` is the usual ``[(name, spec), ...]`` list;
    ``sources`` aligns with it one-to-one. A :class:`StreamingRows`
    source is consumed pair-by-pair via :func:`stream_write_column`;
    any other source is taken as the fully materialised column items and
    written through the ordinary native column entry.

    The block header and every column byte land in the sink only when all
    sources have been consumed successfully. Returns the block row count
    plus per-column stats.
    """
    from ..block import BlockInfo
    from ..columns.service import write_column
    from .. import defines
    from ..varint import write_varint
    from ..writer import write_binary_str, write_binary_uint8

    if len(columns_with_types) != len(sources):
        raise ValueError(
            'columns_with_types and sources must have the same length')

    own_tmp_dir = tmp_dir is None
    if own_tmp_dir:
        tmp_dir = tempfile.mkdtemp(prefix='ch-block-')

    column_spools = []
    row_counts = []
    stats = []
    try:
        for index, ((name, spec), source) in enumerate(
                zip(columns_with_types, sources)):
            column_dir = os.path.join(tmp_dir, 'col-{}'.format(index))
            os.mkdir(column_dir)
            spool_path = os.path.join(column_dir, 'column')
            spool_file = open(spool_path, 'w+b')
            column_spools.append(spool_file)

            if isinstance(source, StreamingRows) or (
                    _is_streaming_spec(spec)
                    and not isinstance(source, (list, tuple))):
                row_source = source.rows if isinstance(
                    source, StreamingRows) else source
                column_sink = AppendOnlySink(spool_file)
                column_stats = stream_write_column(
                    column_sink, spec, row_source, context,
                    tmp_dir=column_dir)
                row_counts.append(column_stats['rows'])
                stats.append(column_stats)
            else:
                items = list(source)
                write_column(
                    context, name, spec, items,
                    _SpoolBuffer(spool_file))
                spool_file.flush()
                row_counts.append(len(items))
                stats.append(None)

        distinct_rows = set(row_counts)
        if len(distinct_rows) > 1:
            raise ValueError(
                'Different rows length in streaming block: {}'.format(
                    row_counts))
        n_rows = row_counts[0] if row_counts else 0
        n_columns = len(columns_with_types)

        revision = _used_revision(context)

        # Commit point: header first, then each spooled column in order.
        if revision >= defines.DBMS_MIN_REVISION_WITH_BLOCK_INFO:
            BlockInfo().write(sink)

        write_varint(n_columns, sink)
        write_varint(n_rows, sink)

        custom_serialization = (
            revision >= defines.DBMS_MIN_REVISION_WITH_CUSTOM_SERIALIZATION)
        for (name, spec), spool_file in zip(
                columns_with_types, column_spools):
            write_binary_str(name, sink)
            write_binary_str(spec, sink)
            if custom_serialization:
                write_binary_uint8(0, sink)
            _copy_file(spool_file, sink)

        sink.flush()
        return {'rows': n_rows, 'columns': stats}

    finally:
        for spool_file in column_spools:
            spool_file.close()
        if own_tmp_dir:
            shutil.rmtree(tmp_dir, ignore_errors=True)


def _used_revision(context):
    server_info = getattr(context, 'server_info', None)
    if server_info is None:
        # Offline use: frame as the newest revision the driver speaks.
        from .. import defines
        return defines.CLIENT_REVISION
    return server_info.used_revision


def read_native_block(data, context):
    """Read one native block (as produced by the block writers) from
    ``data`` bytes and return a :class:`ColumnOrientedBlock`-like object.
    Honors ``ordered_maps`` in the context's client settings."""
    from ..bufferedreader import CompressedBufferedReader
    from ..block import BlockInfo
    from ..columns.service import read_column
    from .. import defines
    from ..reader import read_binary_str, read_binary_uint8
    from ..varint import read_varint

    chunks = [data]
    reader = CompressedBufferedReader(
        lambda: chunks.pop() if chunks else b'', _COPY_CHUNK)

    revision = _used_revision(context)
    info = BlockInfo()
    if revision >= defines.DBMS_MIN_REVISION_WITH_BLOCK_INFO:
        info.read(reader)

    n_columns = read_varint(reader)
    n_rows = read_varint(reader)

    names, types, columns = [], [], []
    for _ in range(n_columns):
        name = read_binary_str(reader)
        spec = read_binary_str(reader)
        has_custom_serialization = False
        if revision >= defines.DBMS_MIN_REVISION_WITH_CUSTOM_SERIALIZATION:
            has_custom_serialization = bool(read_binary_uint8(reader))
        names.append(name)
        types.append(spec)
        if n_rows:
            columns.append(read_column(
                context, spec, n_rows, reader,
                has_custom_serialization=has_custom_serialization))

    from ..block import ColumnOrientedBlock
    return ColumnOrientedBlock(
        columns_with_types=list(zip(names, types)),
        data=columns,
        info=info,
    )


def read_streamed_column(spec, data, n_rows, context):
    """Read back bytes produced by :func:`stream_write_column` using
    the ordinary native column entry. Convenience wrapper for callers
    that already hold the committed bytes in memory."""
    from ..bufferedreader import CompressedBufferedReader
    from ..columns.service import read_column

    chunks = [data]
    reader = CompressedBufferedReader(
        lambda: chunks.pop() if chunks else b'', _COPY_CHUNK)
    return list(read_column(context, spec, n_rows, reader))
