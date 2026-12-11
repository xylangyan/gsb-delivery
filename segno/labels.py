#
# Copyright (c) 2016 - 2024 -- Lars Heuer
# All rights reserved.
#
# License: BSD License
#
"""\
Planning of plain QR Code shipping labels for the offline scanner stations.

This module turns an ordered list of original fields, a list of approved seams
and a reader profile into a single plain (never Micro) QR Code symbol.

Each original field lands in exactly one segment. An approved seam merges two
*adjacent* original fields into one segment; the ledger keeps the character
span of every original field inside the merged segment. A label never contains
two symbols for two different readers.

Segment selection
-----------------

Only Numeric, Alphanumeric, Byte and QR's own Kanji mode are used. Byte data is
optionally preceded by an ECI indicator. The selected version is the minimal
plain QR Code version which fits the requested error correction level and, if
readers are supplied, which every supplied station can read back in the
original field order.

Reader semantics
----------------

``legacy``
    Byte segments are always read as ISO/IEC 8859-1; ECI indicators are
    ignored. Numeric, Alphanumeric and Kanji data are read normally.

``current``
    Byte segments are read with the encoding of the ECI indicator valid for
    that segment; without an ECI indicator ISO/IEC 8859-1 is used. Numeric,
    Alphanumeric and Kanji data are read normally.

``reopen``
    Starts at the segment header of a registered position (an explicit data
    bit offset or a named original field). It does not receive any preceding
    byte. Byte data is initially received as UTF-8 until an ECI indicator is
    actually seen; from then on the ECI encoding applies.

The data bit offset of a registered position is counted from the beginning of
the actual QR Code data bit stream (all segment headers included) and excludes
the terminator and the error correction codewords.

The normal Segno entry points (:py:func:`segno.make` etc.) are unchanged.
"""
import codecs
from collections import namedtuple
from itertools import product
from . import consts
from . import encoder

__all__ = ('Field', 'Seam', 'Reader', 'LabelPlan', 'LabelError', 'ReadResult',
           'SegmentRecord', 'make_label', 'read_data_bits', 'LEGACY_READER',
           'CURRENT_READER', 'REOPEN_READER')

#: Legacy station: byte data is ISO/IEC 8859-1, ECI is ignored.
LEGACY_READER = 'legacy'
#: Current station: byte data follows the effective ECI, if any.
CURRENT_READER = 'current'
#: Station which starts at a registered segment header.
REOPEN_READER = 'reopen'

_SUPPORTED_MODES = (consts.MODE_NUMERIC, consts.MODE_ALPHANUMERIC,
                    consts.MODE_BYTE, consts.MODE_KANJI)

_AUTO_MODE_ORDER = (consts.MODE_NUMERIC, consts.MODE_ALPHANUMERIC,
                    consts.MODE_BYTE, consts.MODE_KANJI)

_MODE_BY_NAME = {'numeric': consts.MODE_NUMERIC,
                 'alphanumeric': consts.MODE_ALPHANUMERIC,
                 'byte': consts.MODE_BYTE,
                 'kanji': consts.MODE_KANJI}

_ECI_TO_ENCODING = {number: name for name, number in consts.ECI_ASSIGNMENT_NUM.items()}

#: Result of reading a symbol as one station reads it.
ReadResult = namedtuple('ReadResult', 'reader text fields segments ok')

#: Description of one actually written segment (incl. all headers).
SegmentRecord = namedtuple('SegmentRecord',
                           'index mode encoding eci start length char_count text')

#: A permitted representation of one segment.
_Candidate = namedtuple('_Candidate', 'mode encoding eci order')


class LabelError(ValueError):
    """\
    Raised if no single plain QR Code satisfies the field, seam, reader and
    registered-offset constraints.
    """


class Field(namedtuple('Field', 'name text modes encodings')):
    """\
    An original field of the label.

    :param str name: Identifies the field (also in the ledger).
    :param str text: The original (Unicode) value.
    :param modes: Optional iterable of permitted modes for this field:
            ``"numeric"``, ``"alphanumeric"``, ``"byte"`` or ``"kanji"``. If
            ``None``, Segno's usual detection order is used.
    :param encodings: Optional iterable of permitted byte encodings. An item is
            either an encoding name (the global ``eci`` flag decides about the
            ECI indicator) or an explicit ``(encoding, use_eci)`` tuple.
    """

    __slots__ = ()

    def __new__(cls, name, text, modes=None, encodings=None):
        return super().__new__(cls, name, text,
                               None if modes is None else tuple(modes),
                               None if encodings is None else tuple(encodings))


class Seam(namedtuple('Seam', 'left right modes encodings')):
    """\
    Approval to encode two adjacent original fields into one segment.

    :param str left: Name of the first original field.
    :param str right: Name of the second, adjacent original field.
    :param modes: Iterable of permitted modes for the merged segment; the
            first applicable mode in the provided order is used.
    :param encodings: Optional iterable of permitted byte encodings (see
            :py:class:`Field`).
    """

    __slots__ = ()

    def __new__(cls, left, right, modes, encodings=None):
        return super().__new__(cls, left, right, tuple(modes),
                               None if encodings is None else tuple(encodings))


class Reader:
    """\
    Describes one scanning station.

    :param str kind: ``"legacy"``, ``"current"`` or ``"reopen"``.
    :param int offset: For ``"reopen"``: explicit registered bit offset.
    :param str start_field: For ``"reopen"``: name of the original field whose
            segment is registered. Mutually exclusive with `offset`.
    :param str encoding: For ``"reopen"``: encoding used for byte data until
            an ECI indicator is actually seen (default: ``"utf-8"``).
    """

    __slots__ = ('encoding', 'kind', 'offset', 'start_field')

    def __init__(self, kind, offset=None, start_field=None, encoding='utf-8'):
        if kind not in (LEGACY_READER, CURRENT_READER, REOPEN_READER):
            raise LabelError(f'Unknown reader kind "{kind}"')
        if kind == REOPEN_READER:
            if (offset is None) == (start_field is None):
                raise LabelError('A reopening reader requires exactly one of '
                                 '"offset" and "start_field"')
            if offset is not None and (not isinstance(offset, int) or offset < 0):
                raise LabelError('The registered bit offset must be a non-negative integer')
        elif offset is not None or start_field is not None:
            raise LabelError('Only a reopening reader starts at a bit offset')
        self.kind = kind
        self.offset = offset
        self.start_field = start_field
        self.encoding = encoding

    def __repr__(self):
        position = self.offset if self.offset is not None else self.start_field
        return f'Reader({self.kind!r}, position={position!r}, encoding={self.encoding!r})'


class LabelPlan:
    """\
    The result of :py:func:`make_label`.

    All public segment records and the ledger are derived from the finished QR
    Code matrix, so the printed module positions and the actual segment reading
    can be verified from the same product.
    """

    __slots__ = (
        '_data_bits',
        '_field_span',
        '_groups',
        'fields',
        'qrcode',
        'readers',
        'seams',
        'segments',
    )

    def __init__(self, qrcode, fields, seams, segments, groups, field_span,
                 readers, data_bits):
        self.qrcode = qrcode
        self.fields = fields
        self.seams = seams
        self.segments = segments
        self.readers = readers
        self._groups = groups
        self._field_span = field_span
        self._data_bits = data_bits

    @property
    def version(self):
        return self.qrcode.version

    @property
    def error(self):
        return self.qrcode.error

    @property
    def symbol(self):
        return self.qrcode

    @property
    def matrix(self):
        return self.qrcode.matrix

    def save(self, out, kind=None, **kw):
        """\
        Serializes the generated QR Code; see :py:meth:`segno.QRCode.save`.
        """
        return self.qrcode.save(out, kind=kind, **kw)

    def segment_start(self, index):
        """\
        Returns the start bit of the segment with the provided index, counted
        from the beginning of the actual data bit stream (incl. all headers).
        """
        return self.segments[index].start

    def segment_length(self, index):
        """\
        Returns the actually written bit length of the segment with the
        provided index (ECI header, mode indicator, character count and data).
        """
        return self.segments[index].length

    def segment_at_offset(self, offset):
        """\
        Returns the segment whose header starts at the provided bit offset.
        """
        for segment in self.segments:
            if segment.start == offset:
                return segment
        raise LabelError(f'No segment header starts at bit offset {offset}; '
                         f'segment headers: {[s.start for s in self.segments]}')

    def segment_for_field(self, name):
        """\
        Returns the index of the segment which holds the provided original
        field.
        """
        for span in self._field_span:
            if span[0].name == name:
                return span[1]
        raise LabelError(f'Unknown field "{name}"')

    def read(self, reader):
        """\
        Reads the finished symbol as the provided station would read it.

        :param reader: A :py:class:`Reader` or a reader name
                (``"legacy"`` / ``"current"``).
        :rtype: ReadResult
        """
        reader = _as_reader(reader)
        offset = self._resolve_offset(reader)
        return _read(self._data_bits, reader, self.qrcode.version, offset)

    def verify(self, readers):
        """\
        Reads the finished symbol with all provided stations.

        Every station must reproduce its expected original fields in their
        original order: the combined read text must be identical to the
        original field values from the registered segment onwards. The
        original field start / end boundaries of merged segments are retained
        in :py:meth:`ledger`.

        :raises: :py:class:`LabelError` if any station rejects the symbol or
                 reads a different combined text.
        :return: Tuple of :py:class:`ReadResult`.
        """
        results = []
        for reader in readers:
            reader = _as_reader(reader)
            result = self.read(reader)
            expected = self._expected_text(reader)
            if not result.ok:
                raise LabelError(f'Reader "{reader.kind}" at '
                                 f'{self._resolve_offset(reader)} rejects the label')
            if result.text != expected:
                raise LabelError(f'Reader "{reader.kind}" reads "{result.text}" '
                                 f'instead of "{expected}"')
            self._check_field_boundaries(reader, result)
            results.append(result)
        return tuple(results)

    def _check_field_boundaries(self, reader, result):
        """\
        Checks that the original fields can be read back inside their
        segments. The concatenated text of the read segments must equal the
        concatenated text of the original fields; a merged segment is one read
        unit but its original field boundaries are recorded in the ledger.
        """
        first_segment = 0
        if reader.kind == REOPEN_READER:
            first_segment = self.segment_at_offset(self._resolve_offset(reader)).index
        expected = ''.join(field.text for group in self._groups[first_segment:]
                           for field in group)
        actual = ''.join(segment.text for segment in result.segments)
        if actual != expected:
            raise LabelError(f'Reader "{reader.kind}" reads "{actual}" instead '
                             f'of the original fields "{expected}"')

    def _expected_text(self, reader):
        if reader.kind != REOPEN_READER:
            return ''.join(field.text for field in self.fields)
        offset = self._resolve_offset(reader)
        segment = self.segment_at_offset(offset)
        return ''.join(span[0].text for span in self._field_span
                       if span[1] >= segment.index)

    def _resolve_offset(self, reader):
        if reader.kind != REOPEN_READER:
            return 0
        if reader.offset is not None:
            return reader.offset
        return self.segments[self.segment_for_field(reader.start_field)].start

    def ledger(self):
        """\
        Returns the ledger as a tuple of dictionaries, one per actually written
        segment, with the original columns which landed in it.

        Every field entry provides its character span in the concatenated
        original text, its segment, the segment mode / encoding / ECI number,
        the segment start bit and the actually written segment bit length. For
        byte segments the exact absolute bit span of the field data is given as
        well.
        """
        records = []
        for segment in self.segments:
            records.append({
                'segment': segment.index,
                'mode': segment.mode,
                'encoding': segment.encoding,
                'eci': segment.eci,
                'start': segment.start,
                'length': segment.length,
                'char_count': segment.char_count,
                'fields': [],
            })
        for field, group, char_start, char_end in self._field_span:
            segment = self.segments[group]
            entry = {
                'name': field.name,
                'text': field.text,
                'char_start': char_start,
                'char_end': char_end - 1,
                'segment': group,
                'mode': segment.mode,
                'encoding': segment.encoding,
                'start': segment.start,
                'length': segment.length,
                'data_start': None,
                'data_end': None,
            }
            if segment.mode == 'byte':
                entry['data_start'], entry['data_end'] = self._byte_span(
                    group, char_start, char_end)
            records[group]['fields'].append(entry)
        return tuple(records)

    def ledger_rows(self):
        """\
        Returns the ledger as flat rows, one per original column.

        Every row names the actual segment the original column landed in, the
        segment mode / encoding / ECI number, the segment's start bit and its
        actually written bit length, plus the column's character span. Byte
        columns also report the exact bit span of their data.
        """
        rows = []
        for record in self.ledger():
            for entry in record['fields']:
                row = dict(entry)
                row['segment_mode'] = record['mode']
                row['segment_encoding'] = record['encoding']
                row['segment_eci'] = record['eci']
                row['segment_start'] = record['start']
                row['segment_length'] = record['length']
                row['segment_char_count'] = record['char_count']
                rows.append(row)
        return tuple(rows)

    @property
    def groups(self):
        """\
        Returns the original field tuples which were encoded into one segment
        each (in segment order).
        """
        return self._groups

    def _byte_span(self, group, char_start, char_end):
        segment = self.segments[group]
        data_start = segment.start + segment.length - segment.char_count * 8
        prefix = 0
        for field, index, start, end in self._field_span:
            if index == group and start < char_start:
                prefix += len(field.text.encode(segment.encoding))
        length = 0
        for field, index, start, end in self._field_span:
            if index == group and char_start <= start < char_end:
                length += len(field.text.encode(segment.encoding))
        return data_start + prefix * 8, data_start + (prefix + length) * 8 - 1

    def registered_offsets(self):
        """\
        Returns the resolved bit offset of every reopening reader.
        """
        return tuple(self._resolve_offset(_as_reader(reader))
                     for reader in self.readers
                     if _as_reader(reader).kind == REOPEN_READER)


def read_data_bits(qrcode):
    """\
    Returns the actual data bit stream of a finished plain QR Code.

    Every bit is read out of the symbol matrix (placed codewords, unmasked
    with the format information mask). The Reed-Solomon interleaving is
    undone, so the result is the data bit stream as it was encoded; the
    terminator, the error correction codewords and remainder bits are
    excluded.

    :param qrcode: A plain (non-Micro) :py:class:`segno.QRCode` or a
            :py:class:`LabelPlan`.
    :rtype: tuple of int
    """
    if isinstance(qrcode, LabelPlan):
        qrcode = qrcode.qrcode
    if qrcode.is_micro:
        raise LabelError('Shipping labels are plain QR Codes (no Micro QR Codes)')
    version = int(qrcode.version)
    error = encoder.normalize_errorlevel(qrcode.error)
    mask = qrcode.mask
    matrix = qrcode.matrix
    width = len(matrix)
    function_matrix = encoder.make_matrix(width, width)
    encoder.add_finder_patterns(function_matrix, width, width)
    encoder.add_alignment_patterns(function_matrix, width, width)
    function_matrix[-8][8] = 0x1
    mask_function = encoder.get_data_mask_functions(False)[mask]
    bits = []
    for right in range(width - 1, 0, -2):
        if right <= 6:
            right -= 1
        for vertical in range(width):
            for offset in range(2):
                column = right - offset
                upwards = (right & 2) == 0
                upwards ^= column < 6
                row = (width - 1 - vertical) if upwards else vertical
                if function_matrix[row][column] > 0x1:
                    bits.append(int(matrix[row][column]) ^ bool(mask_function(row, column)))
    return tuple(_deinterleave(bits, version, error))


def _deinterleave(bits, version, error):
    """\
    Undoes the interleaved final message of ISO/IEC 18004 (7.6).

    The first interleaved codewords belong to the data blocks, the following
    interleaved codewords to the error correction blocks. The data codewords
    are distributed round-robin over the blocks (``zip_longest`` semantics),
    every block is filled up to its data codeword count, and the blocks are
    concatenated in their original order.
    """
    infos = consts.ECC[version][error]
    data_blocks = []
    data_codeword_count = 0
    for info in infos:
        for _ in range(info.num_blocks):
            data_blocks.append(info.num_data)
            data_codeword_count += info.num_data
    interleaved = []
    for index in range(data_codeword_count):
        interleaved.append(_bits_to_int(bits, index * 8, 8))
    blocks = [[] for _ in data_blocks]
    block_index = 0
    for value in interleaved:
        while len(blocks[block_index % len(blocks)]) >= data_blocks[block_index % len(blocks)]:
            block_index += 1
        blocks[block_index % len(blocks)].append(value)
        block_index += 1
    result = []
    for block in blocks:
        for value in block:
            result.extend((value >> shift) & 1 for shift in reversed(range(8)))
    return result


def make_label(fields, seams=(), error='L', eci=True, version=None, readers=()):
    """\
    Creates one plain QR Code for the provided original fields.

    :param fields: Iterable of :py:class:`Field` (or ``(name, text)`` tuples)
            in their fixed original order.
    :param seams: Iterable of :py:class:`Seam` approvals.
    :param error: Fixed error correction level (default: ``"L"``).
    :param bool eci: Indicates if a non-default byte encoding is written with
            its ECI indicator unless the approval explicitly decides with an
            ``(encoding, use_eci)`` item.
    :param version: ``None`` selects the minimal plain QR Code version which
            fits and lets all supplied readers read the label; an integer fixes
            the version.
    :param readers: Iterable of :py:class:`Reader` instances (or reader names)
            which must accept and reproduce the label.
    :raises: :py:class:`LabelError` if no single label satisfies everything.
    :rtype: LabelPlan
    """
    fields = tuple(_as_field(field) for field in fields)
    if not fields:
        raise LabelError('At least one original field is required')
    seams = tuple(_as_seam(seam) for seam in seams)
    groups, seams_by_position = _build_groups(fields, seams)
    error_level = encoder.normalize_errorlevel(error)
    version = encoder.normalize_version(version)
    if version is not None and version < 1:
        raise LabelError('Shipping labels are plain QR Codes (no Micro QR Codes)')
    readers = tuple(_as_reader(reader) for reader in readers)
    choices = _group_choices(fields, groups, seams_by_position, eci)
    explicit_offsets = tuple(reader.offset for reader in readers
                             if reader.kind == REOPEN_READER and reader.offset is not None)
    versions = (version,) if version is not None else tuple(range(1, 41))
    near_misses = []
    minimal_version = None
    best = None
    for candidate_version in versions:
        capacity = consts.SYMBOL_CAPACITY[candidate_version][error_level]
        in_version = []
        for combination in product(*choices):
            bits, layout, total_length = _compose_cached(groups, combination, candidate_version)
            if total_length > capacity:
                continue
            starts = [segment[0] for segment in layout]
            if explicit_offsets and not all(offset in starts for offset in explicit_offsets):
                near_misses.append((candidate_version, tuple(layout), tuple(starts),
                                    _offset_mismatch_message(explicit_offsets, starts)))
                continue
            if readers:
                try:
                    _verify(bits, fields, readers, layout, candidate_version, groups)
                except LabelError as ex:
                    near_misses.append((candidate_version, tuple(layout), tuple(starts),
                                        str(ex)))
                    continue
            in_version.append((tuple((start, length) for start, length, _, _ in layout),
                               _order_key(combination), tuple(bits), layout))
        if in_version:
            in_version.sort(key=lambda item: (item[0], item[1]))
            minimal_version = candidate_version
            best = in_version[0]
            break
    if best is None:
        raise LabelError(_infeasible_message(fields, seams, groups, readers,
                                            explicit_offsets, near_misses))
    _, _, bits, layout = best
    plan = _build_plan(bits, fields, seams, groups, layout, minimal_version,
                       error_level, readers)
    if explicit_offsets:
        for offset in explicit_offsets:
            plan.segment_at_offset(offset)
    if readers:
        plan.verify(readers)
    return plan


def _verify(bits, fields, readers, layout, version, groups):
    """\
    Verifies the composed bit stream (before the symbol is printed) against
    the reader profile. Raises :py:class:`LabelError` on the first mismatch.
    """
    for reader in readers:
        reader = _as_reader(reader)
        offset = _reader_offset(reader, layout, fields, groups)
        result = _read(bits, reader, version, offset)
        if not result.ok:
            raise LabelError(f'Reader "{reader.kind}" at {offset} rejects the label')
        expected = _expected_text(reader, fields, layout, offset, groups)
        if result.text != expected:
            raise LabelError(f'Reader "{reader.kind}" reads "{result.text}" '
                             f'instead of "{expected}"')


def _reader_offset(reader, layout, fields, groups):
    if reader.kind != REOPEN_READER:
        return 0
    if reader.offset is not None:
        return reader.offset
    return _layout_segment_start(reader.start_field, layout, groups)


def _layout_segment_start(name, layout, groups):
    for segment_index, group in enumerate(groups):
        if any(field.name == name for field in group):
            return layout[segment_index][0]
    raise LabelError(f'Unknown field "{name}"')


def _expected_text(reader, fields, layout, offset, groups):
    if reader.kind != REOPEN_READER:
        return ''.join(field.text for field in fields)
    for index, (start, _, _, _) in enumerate(layout):
        if start == offset:
            break
    else:
        raise LabelError(f'No segment header starts at bit offset {offset}')
    return ''.join(field.text for group in groups[index:] for field in group)


def _order_key(combination):
    return tuple(candidate.order for candidate in combination)


def _build_groups(fields, seams):
    """\
    Groups the original fields into segments. Returns a tuple of groups (every
    group is a tuple of original fields) and the seams by field position.
    """
    names = [field.name for field in fields]
    if len(set(names)) != len(names):
        raise LabelError('Field names must be unique')
    seams_by_position = {}
    for seam in seams:
        if seam.left not in names or seam.right not in names:
            raise LabelError(f'Unknown seam field "{seam.left}" / "{seam.right}"')
        left, right = names.index(seam.left), names.index(seam.right)
        if right != left + 1:
            raise LabelError(f'Seam between "{seam.left}" and "{seam.right}" '
                             'does not join adjacent original fields')
        if right in seams_by_position or left in seams_by_position:
            raise LabelError('A field cannot take part in more than one seam')
        if not seam.modes:
            raise LabelError(f'Seam between "{seam.left}" and "{seam.right}" '
                             'approves no modes')
        seams_by_position[right] = seam
    groups = []
    current = [fields[0]]
    for index in range(1, len(fields)):
        if index in seams_by_position:
            current.append(fields[index])
        else:
            groups.append(tuple(current))
            current = [fields[index]]
    groups.append(tuple(current))
    return tuple(groups), seams_by_position


def _group_permissions(group, seams_by_position, names):
    if len(group) > 1:
        seam = seams_by_position[names.index(group[-1].name)]
        return seam.modes, seam.encodings
    field = group[0]
    return field.modes, field.encodings


def _group_choices(fields, groups, seams_by_position, global_eci):
    """\
    Returns the permitted representations of every group.

    The permutation of the single-field groups is bundled here: only
    permutations which differ in the selected mode / encoding are kept, and
    they follow the original field order (the first field provides the first
    permitted representation).
    """
    names = [field.name for field in fields]
    result = []
    for group in groups:
        modes, encodings = _group_permissions(group, seams_by_position, names)
        result.append(_candidates(group, modes, encodings, global_eci))
    return tuple(result)


def _candidates(fields, modes, encodings, global_eci):
    """\
    Returns the permitted representations of one segment.

    Explicit mode / encoding permissions are exhaustive: an explicitly
    permitted mode list does not silently fall back to another mode, and an
    explicitly permitted byte encoding list does not fall back to the default
    encoding. If nothing is approved, Segno's detection order is used.
    """
    mode_values = tuple(_mode_of(mode) for mode in modes) if modes else _AUTO_MODE_ORDER
    result = []
    for mode_order, mode in enumerate(mode_values):
        if mode != consts.MODE_BYTE:
            if all(_fits(field, mode) for field in fields):
                result.append(_Candidate(mode, None, False, (mode_order, 0)))
            continue
        if encodings:
            encoding_values = _encoding_candidates(encodings)
        else:
            encoding_values = (('iso-8859-1', None), ('utf-8', None))
        for encoding_order, (encoding, requested_eci) in enumerate(encoding_values):
            if not all(_fits(field, consts.MODE_BYTE, encoding) for field in fields):
                continue
            use_eci = _resolve_eci(encoding, requested_eci, global_eci)
            if use_eci:
                _eci_number(encoding)
            result.append(_Candidate(mode, encoding, use_eci,
                                     (mode_order, encoding_order)))
    if not result:
        names = ', '.join(f'"{field.name}"' for field in fields)
        raise LabelError(f'No approved mode / encoding fits the field(s) {names}')
    return tuple(result)


def _mode_of(value):
    if isinstance(value, int):
        if value not in _SUPPORTED_MODES:
            raise LabelError(f'Mode constant "{value}" is not supported for shipping labels')
        return value
    try:
        return _MODE_BY_NAME[str(value).lower()]
    except KeyError:
        raise LabelError(f'Mode "{value}" is not supported for shipping labels')


def _normalize_encoding(name):
    return codecs.lookup(name).name


def _eci_number(encoding):
    try:
        return encoder.get_eci_assignment_number(encoding)
    except ValueError:
        raise LabelError(f'No ECI designator is known for encoding "{encoding}"')


def _is_default_encoding(encoding):
    return _normalize_encoding(encoding) == consts.DEFAULT_BYTE_ENCODING


def _encoding_candidates(encodings):
    result = []
    for item in encodings:
        if isinstance(item, tuple):
            name, use_eci = item
            result.append((_normalize_encoding(name), bool(use_eci)))
        else:
            result.append((_normalize_encoding(item), None))
    return tuple(result)


def _resolve_eci(encoding, requested, global_eci):
    if requested is not None:
        return requested
    return False if _is_default_encoding(encoding) else bool(global_eci)


def _fits(field, mode, encoding=None):
    text = field.text
    if not text:
        return False
    if mode == consts.MODE_NUMERIC:
        return text.isascii() and text.isdigit()
    if mode == consts.MODE_ALPHANUMERIC:
        allowed = consts.ALPHANUMERIC_CHARS.decode('ascii')
        return all(char in allowed for char in text)
    if mode == consts.MODE_KANJI:
        try:
            data = text.encode(consts.KANJI_ENCODING)
        except UnicodeError:
            return False
        return len(data) % 2 == 0 and encoder.is_kanji(data)
    if mode == consts.MODE_BYTE:
        if encoding is None:
            return (_fits(field, consts.MODE_BYTE, consts.DEFAULT_BYTE_ENCODING)
                    or _fits(field, consts.MODE_BYTE, 'utf-8'))
        try:
            text.encode(encoding)
        except UnicodeError:
            return False
        return True
    return False


def _group_bytes(fields, mode, encoding):
    if mode == consts.MODE_BYTE:
        # The encoder may have selected the raw bytes without an ECI; the
        # encoding is then not part of the symbol.
        resolved = encoding or consts.DEFAULT_BYTE_ENCODING
        return b''.join(_field_bytes(field, resolved) for field in fields)
    if mode == consts.MODE_KANJI:
        return b''.join(field.text.encode(consts.KANJI_ENCODING) for field in fields)
    return ''.join(field.text for field in fields).encode('ascii')


def _field_bytes(field, encoding):
    try:
        return field.text.encode(encoding)
    except UnicodeError:
        raise LabelError(f'Field "{field.name}" cannot be encoded with "{encoding}"')


def _char_count(data, mode):
    return len(data) // 2 if mode == consts.MODE_KANJI else len(data)


def _append_data(buff, data, mode):
    append_bits = buff.append_bits
    if mode == consts.MODE_NUMERIC:
        for index in range(0, len(data), 3):
            chunk = data[index:index + 3]
            append_bits(int(chunk), len(chunk) * 3 + 1)
    elif mode == consts.MODE_ALPHANUMERIC:
        find = consts.ALPHANUMERIC_CHARS.find
        for index in range(0, len(data), 2):
            chunk = data[index:index + 2]
            if len(chunk) > 1:
                append_bits(find(chunk[0]) * 45 + find(chunk[1]), 11)
            else:
                append_bits(find(chunk), 6)
    elif mode == consts.MODE_BYTE:
        for value in data:
            append_bits(value, 8)
    else:
        for index in range(0, len(data), 2):
            code = (data[index] << 8) | data[index + 1]
            var = code - 0x8140 if 0x8140 <= code <= 0x9ffc else code - 0xc140
            append_bits(((var >> 8) * 0xc0) + (var & 0xff), 13)


def _count_indicator_length(mode, version):
    return consts.CHAR_COUNT_INDICATOR_LENGTH[mode][encoder.version_range(version)]


def _write_segment(buff, fields, candidate, version):
    """\
    Appends one segment (ECI header, mode indicator, character count and all
    field data) to `buff`. Returns ``(start, length)``.
    """
    start = len(buff)
    if candidate.eci:
        buff.append_bits(consts.MODE_ECI, 4)
        buff.append_bits(_eci_number(candidate.encoding), 8)
    data = _group_bytes(fields, candidate.mode, candidate.encoding)
    buff.append_bits(candidate.mode, 4)
    buff.append_bits(_char_count(data, candidate.mode),
                     _count_indicator_length(candidate.mode, version))
    _append_data(buff, data, candidate.mode)
    return start, len(buff) - start


def _composition(groups, candidates, version):
    """\
    Builds the complete data bit stream of one candidate combination.

    :return: ``(bits, layout)`` where every layout item is
             ``(start, length, segment index, candidate)``.
    """
    buff = encoder.Buffer()
    layout = []
    for index, (group, candidate) in enumerate(zip(groups, candidates)):
        start, length = _write_segment(buff, group, candidate, version)
        layout.append((start, length, index, candidate))
    return tuple(buff.getbits()), tuple(layout)


def _compose_cached(groups, candidates, version):
    """\
    Like :py:func:`_composition`, but reuses the bit stream of a group
    representation across combinations. Returns ``(bits, layout, total)``.
    """
    buff = encoder.Buffer()
    layout = []
    for index, (group, candidate) in enumerate(zip(groups, candidates)):
        cached = _SEGMENT_CACHE.get((group, candidate, version))
        if cached is None:
            segment_buff = encoder.Buffer()
            _, length = _write_segment(segment_buff, group, candidate, version)
            cached = (tuple(segment_buff.getbits()), length)
            if len(_SEGMENT_CACHE) > 4096:
                _SEGMENT_CACHE.clear()
            _SEGMENT_CACHE[(group, candidate, version)] = cached
        segment_bits, length = cached
        layout.append((len(buff), length, index, candidate))
        buff.extend(segment_bits)
    return tuple(buff.getbits()), tuple(layout), len(buff)


_SEGMENT_CACHE = {}


def _build_plan(bits, fields, seams, groups, layout, version, error, readers):
    from . import QRCode
    proxy = _SegmentsProxy([candidate.mode for _, _, _, candidate in layout])
    code = encoder._encode_data_bits(encoder.Buffer(bits), proxy, error, version, None)
    qrcode = QRCode(code)
    actual_bits = read_data_bits(qrcode)
    actual_segments = _parse_all_segments(actual_bits, version)
    expected = [(start, length) for start, length, _, _ in layout]
    actual = [(segment.start, segment.length) for segment in actual_segments]
    if actual != expected:  # pragma: no cover - internal consistency guard
        raise LabelError(f'Internal error: written segments {actual}, expected {expected}')
    for segment, (_, _, _, candidate) in zip(actual_segments, layout):
        if encoder.get_mode_name(candidate.mode) != segment.mode:
            raise LabelError('Internal error: written segment mode mismatch')
        expected_encoding = candidate.encoding if candidate.mode == consts.MODE_BYTE else None
        # Without an ECI indicator the encoding of read-back byte data is not
        # part of the symbol; only the written ECI / mode are verifiable.
        if candidate.eci and expected_encoding is not None \
                and _normalize_encoding(expected_encoding) != _normalize_encoding(segment.encoding):
            raise LabelError('Internal error: written segment encoding mismatch')
        if candidate.eci != (segment.eci is not None) and candidate.mode == consts.MODE_BYTE:
            raise LabelError('Internal error: written segment ECI mismatch')
    field_span = []
    for group, (field_group, segment) in enumerate(zip(groups, actual_segments)):
        position = _group_char_start(field_group, fields)
        for field in field_group:
            field_span.append((field, group, position, position + len(field.text)))
            position += len(field.text)
    records = []
    for segment, (_, _, _, candidate) in zip(actual_segments, layout):
        encoding = candidate.encoding if candidate.mode == consts.MODE_BYTE else None
        group = groups[segment.index]
        records.append(SegmentRecord(
            segment.index, segment.mode,
            _normalize_encoding(encoding) if encoding else None,
            segment.eci, segment.start, segment.length, segment.char_count,
            ''.join(field.text for field in group)))
    return LabelPlan(qrcode, fields, seams, tuple(records), groups, tuple(field_span),
                     readers, actual_bits)


def _group_char_start(group, fields):
    if not group:
        return 0
    position = 0
    target = group[0].name
    for field in fields:
        if field.name == target:
            return position
        position += len(field.text)
    raise LabelError(f'Unknown field "{target}"')


class _SegmentsProxy:
    """\
    Minimal segment sequence attached to the generated code so that the usual
    :py:class:`segno.QRCode` properties (i.e. ``mode``) keep working.
    """
    __slots__ = ('modes',)

    def __init__(self, modes):
        self.modes = tuple(modes)

    def __len__(self):
        return len(self.modes)

    def __getitem__(self, item):
        return _ProxySegment(self.modes[item])


class _ProxySegment:
    __slots__ = ('mode',)

    def __init__(self, mode):
        self.mode = mode


def _bits_to_int(bits, position, length):
    value = 0
    for index in range(position, position + length):
        value = (value << 1) | bits[index]
    return value


def _parse_all_segments(bits, version):
    """\
    Parses all segments of the actual data bit stream. Used for the
    product-derived ledger.
    """
    result = []
    position = 0
    pending_eci = None
    segment_start = 0
    while position + 4 <= len(bits):
        mode = _bits_to_int(bits, position, 4)
        if mode == 0:
            break
        if mode == consts.MODE_ECI:
            if position + 12 > len(bits):
                break
            pending_eci = _bits_to_int(bits, position + 4, 8)
            position += 12
            segment_start = position - 12
            continue
        if mode not in _SUPPORTED_MODES:
            break
        count_bits = _count_indicator_length(mode, version)
        if position + 4 + count_bits > len(bits):
            break
        char_count = _bits_to_int(bits, position + 4, count_bits)
        data_position = position + 4 + count_bits
        data_length = _data_bit_length(char_count, mode)
        if data_position + data_length > len(bits):
            break
        encoding = None
        if mode == consts.MODE_BYTE:
            encoding = _ECI_TO_ENCODING.get(pending_eci) if pending_eci is not None \
                else consts.DEFAULT_BYTE_ENCODING
        text = _decode(bits, data_position, char_count, mode, pending_eci,
                       CURRENT_READER, None)
        if text is None:
            text = ''
        result.append(SegmentRecord(len(result),
                                    encoder.get_mode_name(mode),
                                    _normalize_encoding(encoding) if encoding else None,
                                    pending_eci, segment_start,
                                    data_position + data_length - segment_start,
                                    char_count, text))
        pending_eci = None
        position = data_position + data_length
        segment_start = position
    return result


def _data_bit_length(char_count, mode):
    if mode == consts.MODE_NUMERIC:
        return (char_count // 3) * 10 + (4 if char_count % 3 == 1
                                         else 7 if char_count % 3 == 2 else 0)
    if mode == consts.MODE_ALPHANUMERIC:
        return (char_count // 2) * 11 + (6 if char_count % 2 else 0)
    if mode == consts.MODE_BYTE:
        return char_count * 8
    return char_count * 13


def _read(bits, reader, version, offset):
    if offset > len(bits):
        return ReadResult(reader.kind, '', (), (), False)
    position = offset
    text_parts = []
    segments = []
    pending_eci = None
    active_encoding = reader.encoding if reader.kind == REOPEN_READER else None
    ok = True
    while position + 4 <= len(bits):
        mode = _bits_to_int(bits, position, 4)
        if mode == 0:
            break
        segment_start = position
        if mode == consts.MODE_ECI:
            if position + 12 > len(bits):
                ok = False
                break
            pending_eci = _bits_to_int(bits, position + 4, 8)
            position += 12
            segment_start = position - 12
            continue
        if mode not in _SUPPORTED_MODES:
            ok = False
            break
        count_bits = _count_indicator_length(mode, version)
        if position + 4 + count_bits > len(bits):
            ok = False
            break
        char_count = _bits_to_int(bits, position + 4, count_bits)
        data_position = position + 4 + count_bits
        data_length = _data_bit_length(char_count, mode)
        if data_position + data_length > len(bits):
            ok = False
            break
        text = _decode(bits, data_position, char_count, mode, pending_eci,
                       reader.kind, active_encoding)
        if text is None:
            ok = False
            break
        encoding = None
        if mode == consts.MODE_BYTE:
            if reader.kind == LEGACY_READER:
                encoding = consts.DEFAULT_BYTE_ENCODING
            elif pending_eci is not None:
                encoding = _ECI_TO_ENCODING.get(pending_eci)
            elif reader.kind == REOPEN_READER and active_encoding is not None:
                encoding = active_encoding
            else:
                encoding = consts.DEFAULT_BYTE_ENCODING
            if reader.kind == REOPEN_READER:
                active_encoding = encoding
        segments.append(SegmentRecord(len(segments),
                                      encoder.get_mode_name(mode),
                                      _normalize_encoding(encoding) if encoding else None,
                                      pending_eci, segment_start,
                                      data_position + data_length - segment_start,
                                      char_count, text))
        text_parts.append(text)
        pending_eci = None
        position = data_position + data_length
    return ReadResult(reader.kind, ''.join(text_parts), tuple(text_parts),
                      tuple(segments), ok)


def _decode(bits, position, char_count, mode, eci, reader_kind, active_encoding):
    if mode == consts.MODE_BYTE:
        data = bytes(_bits_to_int(bits, position + index * 8, 8)
                     for index in range(char_count))
        if reader_kind == LEGACY_READER:
            encoding = consts.DEFAULT_BYTE_ENCODING
        elif eci is not None:
            encoding = _ECI_TO_ENCODING.get(eci)
        elif reader_kind == REOPEN_READER and active_encoding is not None:
            encoding = active_encoding
        else:
            encoding = consts.DEFAULT_BYTE_ENCODING
        if encoding is None:
            return None
        try:
            return data.decode(encoding)
        except (UnicodeError, LookupError):
            return None
    if mode == consts.MODE_NUMERIC:
        result = []
        remaining = char_count
        index = position
        while remaining:
            group = min(remaining, 3)
            result.append(str(_bits_to_int(bits, index, group * 3 + 1)).zfill(group))
            index += group * 3 + 1
            remaining -= group
        return ''.join(result)
    if mode == consts.MODE_ALPHANUMERIC:
        chars = consts.ALPHANUMERIC_CHARS
        result = []
        remaining = char_count
        index = position
        while remaining:
            if remaining >= 2:
                value = _bits_to_int(bits, index, 11)
                first, second = divmod(value, 45)
                result.append(chars[first:first + 1].decode('ascii'))
                result.append(chars[second:second + 1].decode('ascii'))
                index += 11
                remaining -= 2
            else:
                value = _bits_to_int(bits, index, 6)
                result.append(chars[value:value + 1].decode('ascii'))
                index += 6
                remaining -= 1
        return ''.join(result)
    data = bytearray()
    for index in range(char_count):
        value = _bits_to_int(bits, position + index * 13, 13)
        var = ((value // 0xc0) << 8) | (value % 0xc0)
        code = var + 0x8140 if var + 0x8140 <= 0x9ffc else var + 0xc140
        data.append(code >> 8)
        data.append(code & 0xff)
    try:
        return bytes(data).decode(consts.KANJI_ENCODING)
    except UnicodeError:
        return None


def _as_field(field):
    if isinstance(field, Field):
        return field
    if isinstance(field, tuple):
        return Field(*field)
    raise LabelError('A field must be a Field instance or a (name, text) tuple')


def _as_seam(seam):
    if isinstance(seam, Seam):
        return seam
    if isinstance(seam, tuple):
        return Seam(*seam)
    raise LabelError('A seam must be a Seam instance or a tuple')


def _as_reader(reader):
    if isinstance(reader, Reader):
        return reader
    return Reader(reader)


def _offset_mismatch_message(offsets, starts):
    return (f'registered segment header offset(s) {list(offsets)} do not match '
            f'the actual segment header offsets {starts}')


def _distinct_offset_details(offsets, near_misses):
    details = []
    seen = set()
    for _, layout, starts, _ in near_misses:
        if len(layout) < 2:
            continue
        front = layout[0][3]
        key = (front.mode, front.encoding, front.eci)
        if key in seen:
            continue
        seen.add(key)
        details.append(f'front segment in {encoder.get_mode_name(front.mode)}'
                       + (f' {front.encoding}' if front.encoding else '')
                       + f' puts the back segment header at bit {starts[-1]}')
    return '; '.join(details)


def _infeasible_message(fields, seams, groups, readers, explicit_offsets, near_misses):
    messages = []
    if explicit_offsets:
        starts = sorted({start for _, _, starts_, _ in near_misses
                         for start in starts_})
        detail = _distinct_offset_details(explicit_offsets, near_misses)
        messages.append(f'registered segment header offset(s) '
                        f'{list(explicit_offsets)} do not match the actual '
                        f'segment header offsets {starts} of any approved plan'
                        + (': ' + detail if detail else ''))
    if readers:
        details = []
        for reader in readers:
            if reader.kind == REOPEN_READER:
                position = reader.offset if reader.offset is not None else reader.start_field
                details.append(f'reopening reader at {position!r} (initial byte '
                               'encoding UTF-8)')
            else:
                details.append(f'{reader.kind} reader')
        messages.append('no combination lets all required readers reproduce the '
                        'original fields: ' + ', '.join(details))
        reasons = sorted({reason for *_, reason in near_misses})
        if reasons and explicit_offsets:
            reasons = [reason for reason in reasons
                       if 'do not match the actual' not in reason]
        if reasons:
            messages.append('observed: ' + ' | '.join(reasons))
    if not messages:
        messages.append('the approved modes / encodings do not produce a plain QR Code')
    return '; '.join(messages)
