"""Create redacted copies of Visual FoxPro DBF/FPT pairs.

The reader in :mod:`dbfread` deliberately treats its input as read-only.  This
module adds the opposite operation: it reads a DBF/FPT pair and writes a new
pair whose memo pointers and memo blocks have been approved by a handover
manifest.  Only the memo pointer bytes of the main table are changed; every
other DBF byte is copied unchanged.

The public entry point is :func:`redact`.  A manifest can be a mapping, a
:class:`Manifest`, or the path to a JSON document.  See ``docs/redaction.rst``
for the document format and for the meaning of the audit report.
"""

from __future__ import print_function

import argparse
import binascii
import hashlib
import json
import os
import struct
import sys
import tempfile

from .codepages import guess_encoding
from .dbf import DBFHeader, DBFField
from .exceptions import (CertificateError, LayoutError, ManifestError,
                         RedactionError, SignedRegionError,
                         VerificationError)
from .memo import VFPFileHeader
from .memo import find_memofile


MEMO_FIELD_TYPES = 'MGP'
VFP_DBVERSIONS = (0x30, 0x31, 0x32)
MEMO_HEADER_SIZE = 8
FPT_HEADER_SIZE = 512


def _path(value):
    fspath = getattr(os, 'fspath', None)
    if fspath is not None:
        return fspath(value)
    return str(value)


def _replace(src, dst):
    replace = getattr(os, 'replace', None)
    if replace is not None:
        replace(src, dst)
    else:
        if os.path.exists(dst):
            os.unlink(dst)
        os.rename(src, dst)


def _text(value):
    if isinstance(value, bytes):
        return value.decode('utf-8')
    if isinstance(value, str):
        return value
    return str(value)


def _first(mapping, names, default=None):
    for name in names:
        if name in mapping and mapping[name] is not None:
            return mapping[name]
    return default


def _integer(value, name):
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ManifestError('{} must be an integer, got {!r}'.format(
            name, value))
    return number


def _normalise_action(raw):
    value = _first(raw, ('action', 'mode', 'operation', 'kind'))
    if value is None:
        if _first(raw, ('text', 'approved', 'approved_text',
                        'replacement', 'value')) is not None:
            value = 'replace'
        elif raw.get('preserve') or raw.get('keep') or raw.get('locked'):
            value = 'preserve'
        elif raw.get('clear') or raw.get('no_memo') or raw.get('remove'):
            value = 'clear'
    if value is None:
        raise ManifestError('cell {!r} has no action'.format(raw))

    value = _text(value).lower()
    if value in ('replace', 'text', 'approve', 'approved', 'mask',
                 'redact', 'substitute'):
        return 'replace'
    if value in ('clear', 'none', 'no_memo', 'nomemo', 'remove', 'drop',
                 'empty', 'null'):
        return 'clear'
    if value in ('preserve', 'keep', 'lock', 'locked', 'original', 'retain'):
        return 'preserve'
    raise ManifestError('unknown cell action {!r}'.format(value))


def _normalise_fingerprint(value, algorithm=None):
    """Return ``(algorithm, lowercase_hex_digest)`` or ``None``."""
    if value is None:
        return None
    if isinstance(value, dict):
        for name in ('sha256', 'sha1', 'md5'):
            if name in value:
                return _normalise_fingerprint(value[name], name)
        value = _first(value, ('hex', 'digest', 'value', 'fingerprint'))
        if value is None:
            return None
    text = _text(value).strip().lower()
    if ':' in text:
        prefix, text = text.split(':', 1)
        if prefix in ('sha256', 'sha1', 'md5'):
            algorithm = prefix
    if algorithm is None:
        if len(text) == 64:
            algorithm = 'sha256'
        elif len(text) == 40:
            algorithm = 'sha1'
        elif len(text) == 32:
            algorithm = 'md5'
        else:
            algorithm = 'sha256'
    return _text(algorithm).lower(), text.replace(' ', '')


def _fingerprint(payload, algorithm='sha256'):
    try:
        digest = hashlib.new(algorithm)
    except ValueError:
        raise ManifestError('unknown fingerprint algorithm {!r}'.format(
            algorithm))
    digest.update(payload)
    return digest.hexdigest()


class Limits(object):
    """Import limits for the copy's FPT file."""

    def __init__(self, block_size=None, total_blocks=None,
                 header_blocks=None):
        self.block_size = block_size
        self.total_blocks = total_blocks
        self.header_blocks = header_blocks

    def with_defaults(self, block_size):
        if self.block_size is None:
            self.block_size = block_size
        if self.header_blocks is None:
            self.header_blocks = max(
                1, (FPT_HEADER_SIZE + self.block_size - 1) //
                self.block_size)
        return self

    def to_dict(self):
        return {'block_size': self.block_size,
                'total_blocks': self.total_blocks,
                'header_blocks': self.header_blocks}


class CellSpec(object):
    """One approved cell operation from the manifest."""

    def __init__(self, row, field, action, text=None, block=None, raw=None):
        self.row = row
        self.field = field
        self.action = action
        self.text = text
        self.block = block
        self.raw = raw or {}

    def to_dict(self):
        return {'row': self.row, 'field': self.field,
                'action': self.action, 'text': self.text,
                'block': self.block}


class SignedRegion(object):
    """A byte range of the original FPT that must be copied verbatim."""

    def __init__(self, start_block, block_count, byte_length=None,
                 fingerprint=None, label=None):
        self.start_block = start_block
        self.block_count = block_count
        self.byte_length = byte_length
        self.fingerprint = fingerprint
        self.label = label
        self.byte_offset = None
        self.copy_length = None
        self._block_size = None

    def finish(self, block_size):
        self._block_size = block_size
        self.byte_offset = self.start_block * block_size
        if self.byte_length is None:
            self.byte_length = self.block_count * block_size
        self.copy_length = max(self.byte_length,
                               self.block_count * block_size)
        return self

    @property
    def byte_end(self):
        return self.byte_offset + self.copy_length

    @property
    def end_block(self):
        if not self.copy_length:
            return self.start_block
        return ((self.byte_offset + self.copy_length - 1) //
                self._block_size)

    def touched_blocks(self, block_size):
        first = self.byte_offset // block_size
        last = ((self.byte_offset + self.copy_length - 1) // block_size
                if self.copy_length else self.byte_offset // block_size)
        return list(range(first, last + 1))

    def to_dict(self):
        return {'start_block': self.start_block,
                'block_count': self.block_count,
                'byte_offset': self.byte_offset,
                'byte_length': self.byte_length,
                'copy_length': self.copy_length,
                'fingerprint': self.fingerprint,
                'label': self.label}


class EncodingCertificate(object):
    """A confirmed source encoding for one original memo payload."""

    def __init__(self, encoding, file=None, block=None, fingerprint=None):
        self.encoding = encoding
        self.file = file
        self.block = block
        self.fingerprint = fingerprint

    def matches_file(self, path):
        if not self.file:
            return True
        wanted = os.path.normcase(os.path.basename(_text(self.file)))
        have = os.path.normcase(os.path.basename(path))
        if wanted == have:
            return True
        return os.path.normcase(_text(self.file)) == os.path.normcase(path)

    def matches(self, path, block, payload):
        if not self.matches_file(path):
            return False
        if self.block is not None and self.block != block:
            return False
        if self.fingerprint is not None:
            algorithm, expected = self.fingerprint
            if _fingerprint(payload, algorithm) != expected:
                return False
        return True

    def to_dict(self):
        return {'encoding': self.encoding, 'file': self.file,
                'block': self.block, 'fingerprint': self.fingerprint}


class Manifest(object):
    """Normalised handover manifest."""

    def __init__(self, limits=None, cells=None, signed_regions=None,
                 certificates=None, dbf=None, fpt=None, output_dbf=None,
                 output_fpt=None, out_dir=None, report_path=None,
                 raw=None):
        self.limits = limits or Limits()
        self.cells = cells or []
        self.signed_regions = signed_regions or []
        self.certificates = certificates or []
        self.dbf = dbf
        self.fpt = fpt
        self.output_dbf = output_dbf
        self.output_fpt = output_fpt
        self.out_dir = out_dir
        self.report_path = report_path
        self.raw = raw or {}

    @classmethod
    def load(cls, source, base_dir=None):
        if isinstance(source, Manifest):
            return source
        if isinstance(source, dict):
            data = source
        else:
            filename = _path(source)
            with open(filename, 'r') as infile:
                data = json.load(infile)
            if base_dir is None:
                base_dir = os.path.dirname(os.path.abspath(filename))
        return cls.from_dict(data, base_dir=base_dir)

    @classmethod
    def from_dict(cls, data, base_dir=None):
        if not isinstance(data, dict):
            raise ManifestError('manifest must be a JSON object')
        raw_limits = data.get('limits') or data.get('fpt_limits') or {}
        if not isinstance(raw_limits, dict):
            raw_limits = {}
        block_size = _first(raw_limits, ('block_size', 'blocksize',
                                         'block', 'size'))
        if block_size is None:
            block_size = _first(data, ('block_size', 'blocksize',
                                       'fpt_block_size'))
        total_blocks = _first(raw_limits, ('total_blocks', 'total',
                                            'max_blocks', 'block_count',
                                            'blocks'))
        if total_blocks is None:
            total_blocks = _first(data, ('total_blocks', 'max_blocks',
                                         'block_limit', 'fpt_blocks',
                                         'block_count'))
        header_blocks = _first(raw_limits, ('header_blocks', 'reserved_blocks',
                                            'header'))
        if header_blocks is None:
            header_blocks = _first(data, ('header_blocks', 'reserved_blocks'))
        limits = Limits(
            block_size=(_integer(block_size, 'block_size')
                        if block_size is not None else None),
            total_blocks=(_integer(total_blocks, 'total_blocks')
                          if total_blocks is not None else None),
            header_blocks=(_integer(header_blocks, 'header_blocks')
                           if header_blocks is not None else None))

        raw_cells = _first(data, ('cells', 'entries', 'changes', 'redactions',
                                  'approved_cells', 'items'), [])
        if not isinstance(raw_cells, list):
            raise ManifestError('cells must be a list')
        cells = []
        seen = set()
        for index, raw in enumerate(raw_cells):
            if not isinstance(raw, dict):
                raise ManifestError('cell {} must be an object'.format(index))
            row = _first(raw, ('row', 'record', 'physical_row', 'line',
                               'record_number', 'rownum'))
            if row is None:
                raise ManifestError('cell {} has no row'.format(index))
            row = _integer(row, 'row')
            if row < 1:
                raise ManifestError('row must be 1-based, got {}'.format(row))
            field = _first(raw, ('field', 'field_name', 'column', 'name'))
            if field is None:
                raise ManifestError('cell {} has no field'.format(index))
            field = _text(field)
            action = _normalise_action(raw)
            text = _first(raw, ('text', 'approved', 'approved_text',
                                'replacement', 'value'))
            if text is not None:
                text = _text(text)
            block = _first(raw, ('block', 'original_block', 'lock_block',
                                 'start_block'))
            if block is not None:
                block = _integer(block, 'block')
            key = (row, field.upper())
            if key in seen:
                raise ManifestError(
                    'duplicate cell row {} field {!r}'.format(row, field))
            seen.add(key)
            if action == 'replace' and text is None:
                raise ManifestError(
                    'row {} field {!r} is missing approved text'.format(
                        row, field))
            if action == 'preserve' and block is None:
                block = None
            cells.append(CellSpec(row, field, action, text=text, block=block,
                                  raw=raw))

        raw_signed = _first(data, ('signed_regions', 'signed', 'attachments',
                                   'signed_attachments', 'signed_areas'), [])
        if not isinstance(raw_signed, list):
            raise ManifestError('signed_regions must be a list')
        signed = []
        for index, raw in enumerate(raw_signed):
            if not isinstance(raw, dict):
                raise ManifestError('signed region {} must be an object'
                                    .format(index))
            start = _first(raw, ('start_block', 'start', 'block',
                                 'first_block'))
            blocks = _first(raw, ('block_count', 'blocks', 'count', 'length',
                                  'num_blocks'))
            if start is None:
                raise ManifestError('signed region {} has no start block'
                                    .format(index))
            start = _integer(start, 'start_block')
            if isinstance(blocks, list):
                if not blocks:
                    raise ManifestError('signed region {} has empty blocks'
                                        .format(index))
                start = _integer(blocks[0], 'block')
                count = len(blocks)
            elif blocks is None:
                count = 1
            else:
                count = _integer(blocks, 'block_count')
            length = _first(raw, ('byte_length', 'length_bytes',
                                  'length', 'size'))
            length = (_integer(length, 'byte_length')
                      if length is not None else None)
            fingerprint = _normalise_fingerprint(_first(
                raw, ('fingerprint', 'sha256', 'digest', 'hash')))
            label = _first(raw, ('label', 'name', 'id'))
            signed.append(SignedRegion(start, count, byte_length=length,
                                       fingerprint=fingerprint,
                                       label=label))

        raw_certs = _first(data, ('encoding_certificates', 'certificates',
                                  'provenance', 'encodings',
                                  'confirmed_encodings'), [])
        if not isinstance(raw_certs, list):
            raise ManifestError('encoding_certificates must be a list')
        certs = []
        for index, raw in enumerate(raw_certs):
            if not isinstance(raw, dict):
                raise ManifestError('certificate {} must be an object'
                                    .format(index))
            encoding = _first(raw, ('encoding', 'source_encoding', 'codepage',
                                    'charset'))
            if encoding is None:
                raise ManifestError('certificate {} has no encoding'
                                    .format(index))
            file = _first(raw, ('file', 'original_file', 'source_file',
                                'filename'))
            block = _first(raw, ('block', 'original_block', 'start_block'))
            if block is not None:
                block = _integer(block, 'block')
            fingerprint = _normalise_fingerprint(_first(
                raw, ('fingerprint', 'payload_fingerprint', 'sha256',
                      'digest', 'hash')))
            certs.append(EncodingCertificate(_text(encoding), file=file,
                                             block=block,
                                             fingerprint=fingerprint))

        output = data.get('output') or {}
        if not isinstance(output, dict):
            output = {}
        dbf = _first(data, ('dbf', 'dbf_file', 'source_dbf'))
        fpt = _first(data, ('fpt', 'fpt_file', 'source_fpt', 'memo_file'))
        if isinstance(dbf, dict):
            dbf = _first(dbf, ('file', 'path'))
        if isinstance(fpt, dict):
            fpt = _first(fpt, ('file', 'path'))
        out_dbf = _first(output, ('dbf', 'dbf_file', 'path'))
        if out_dbf is None:
            out_dbf = _first(data, ('output_dbf', 'output_file'))
        out_fpt = _first(output, ('fpt', 'fpt_file', 'memo_file'))
        if out_fpt is None:
            out_fpt = _first(data, ('output_fpt', 'output_memo'))
        out_dir = _first(output, ('dir', 'directory', 'out_dir'))
        if out_dir is None:
            out_dir = _first(data, ('out_dir', 'output_dir'))
        report_path = _first(output, ('report', 'report_path', 'audit'))
        if report_path is None:
            report_path = _first(data, ('report_path', 'audit_path'))

        def resolve_path(value):
            if value is None or base_dir is None:
                return value
            value = _path(value)
            if os.path.isabs(value):
                return value
            return os.path.join(base_dir, value)

        return cls(limits=limits, cells=cells, signed_regions=signed,
                   certificates=certs, dbf=resolve_path(dbf),
                   fpt=resolve_path(fpt), output_dbf=resolve_path(out_dbf),
                   output_fpt=resolve_path(out_fpt),
                   out_dir=resolve_path(out_dir),
                   report_path=resolve_path(report_path), raw=data)

    def certificate_for(self, filename, block, payload):
        for cert in self.certificates:
            if cert.matches(filename, block, payload):
                return cert
        return None

    def to_dict(self):
        return {'limits': self.limits.to_dict(),
                'cells': [cell.to_dict() for cell in self.cells],
                'signed_regions': [region.to_dict()
                                   for region in self.signed_regions],
                'certificates': [cert.to_dict()
                                 for cert in self.certificates],
                'dbf': self.dbf, 'fpt': self.fpt,
                'output_dbf': self.output_dbf,
                'output_fpt': self.output_fpt,
                'out_dir': self.out_dir,
                'report_path': self.report_path}


RedactionManifest = Manifest


class MemoPayload(object):
    def __init__(self, block, memo_type, length, payload, occupied):
        self.block = block
        self.type = memo_type
        self.length = length
        self.payload = payload
        self.occupied = occupied

    def to_dict(self):
        return {'block': self.block, 'type': self.type,
                'length': self.length, 'occupied_blocks': self.occupied,
                'fingerprint': _fingerprint(self.payload)}


class DbfSource(object):
    """Minimal byte-preserving view of a DBF table."""

    def __init__(self, filename):
        self.filename = filename
        with open(filename, 'rb') as infile:
            self.data = infile.read()
        if len(self.data) < DBFHeader.size:
            raise ManifestError('{} is too short to be a DBF file'.format(
                filename))
        self.header = DBFHeader.unpack(self.data[:DBFHeader.size])
        if self.header.headerlen < DBFHeader.size + 1:
            raise ManifestError('invalid DBF header length {}'.format(
                self.header.headerlen))
        try:
            self.encoding = guess_encoding(self.header.language_driver)
        except LookupError:
            self.encoding = 'ascii'
        self.fields = []
        offset = DBFHeader.size
        while offset < self.header.headerlen:
            if self.data[offset:offset + 1] in (b'\r', b'\n', b''):
                break
            if offset + DBFField.size > len(self.data):
                raise ManifestError('truncated DBF field header')
            field = DBFField.unpack(self.data[offset:offset + DBFField.size])
            field.type = chr(ord(field.type))
            if field.type in 'C':
                field.length |= field.decimal_count << 8
                field.decimal_count = 0
            raw_name = field.name.split(b'\0')[0]
            field.name = raw_name.decode(self.encoding, 'replace')
            self.fields.append(field)
            offset += DBFField.size
        self.field_map = {field.name.upper(): field for field in self.fields}
        self.row_count = self.header.numrecords
        self.recordlen = self.header.recordlen
        self.headerlen = self.header.headerlen
        if self.recordlen <= 0:
            raise ManifestError('invalid DBF record length {}'.format(
                self.recordlen))

    def field(self, name):
        try:
            return self.field_map[name.upper()]
        except KeyError:
            raise ManifestError('field {!r} does not exist'.format(name))

    def row_offset(self, row):
        return self.headerlen + (row - 1) * self.recordlen

    def row_bytes(self, row):
        start = self.row_offset(row)
        end = start + self.recordlen
        if row < 1 or row > self.row_count or end > len(self.data):
            raise ManifestError(
                'physical row {} is outside the DBF table'.format(row))
        return self.data[start:end]

    def status(self, row):
        return self.row_bytes(row)[0:1]

    def cell_bytes(self, row, field):
        data = self.row_bytes(row)
        start = field.address
        end = start + field.length
        if start < 0 or end > len(data):
            raise ManifestError(
                'field {!r} lies outside physical row {}'.format(
                    field.name, row))
        return data[start:end]

    def pointer(self, row, field):
        data = self.cell_bytes(row, field)
        if len(data) == 4:
            return struct.unpack('<I', data)[0]
        text = data.strip(b' \x00')
        if not text:
            return 0
        try:
            return int(text)
        except ValueError:
            raise ManifestError(
                'memo pointer in row {} field {!r} is not an integer: {!r}'
                .format(row, field.name, data))


class FptSource(object):
    """Byte-preserving view of a Visual FoxPro FPT memo file."""

    def __init__(self, filename, limits):
        self.filename = filename
        with open(filename, 'rb') as infile:
            self.data = infile.read()
        if len(self.data) < FPT_HEADER_SIZE:
            raise ManifestError('{} is too short to be an FPT file'.format(
                filename))
        self.header = VFPFileHeader.unpack(self.data[:FPT_HEADER_SIZE])
        self.block_size = self.header.blocksize
        if self.block_size <= 0:
            raise ManifestError('invalid FPT block size {}'.format(
                self.block_size))
        self.limits = limits.with_defaults(self.block_size)
        if (limits.block_size is not None and
                limits.block_size != self.block_size):
            raise ManifestError(
                'manifest block size {} does not match FPT block size {}'
                .format(limits.block_size, self.block_size))
        self.header_blocks = self.limits.header_blocks
        self.source_blocks = ((len(self.data) + self.block_size - 1) //
                              self.block_size)

    @property
    def total_blocks(self):
        if self.limits.total_blocks is not None:
            return self.limits.total_blocks
        return self.source_blocks

    def read(self, block):
        if block <= 0:
            return None
        start = block * self.block_size
        if start + MEMO_HEADER_SIZE > len(self.data):
            raise ManifestError('memo block {} is outside the FPT file'
                                .format(block))
        memo_type, length = struct.unpack(
            '>LL', self.data[start:start + MEMO_HEADER_SIZE])
        payload_start = start + MEMO_HEADER_SIZE
        payload_end = payload_start + length
        if payload_end > len(self.data):
            raise ManifestError(
                'memo block {} declares {} bytes but the FPT file is shorter'
                .format(block, length))
        occupied = (MEMO_HEADER_SIZE + length + self.block_size - 1) // \
            self.block_size
        payload = self.data[payload_start:payload_end]
        return MemoPayload(block, memo_type, length, payload, occupied)

class ContentGroup(object):
    """A memo payload that needs one contiguous run of blocks."""

    def __init__(self, key, payload, memo_type, action, lock_block=None,
                 original_block=None, cells=None, source_encoding=None,
                 source_payload=None):
        self.key = key
        self.payload = payload
        self.memo_type = memo_type
        self.action = action
        self.lock_block = lock_block
        self.original_block = original_block
        self.cells = cells or []
        self.source_encoding = source_encoding
        self.source_payload = source_payload
        self.size = 0
        self.start_block = None
        self.blocks = 0
        self.assigned_run = None

    def block_count(self, block_size):
        return (MEMO_HEADER_SIZE + len(self.payload) + block_size - 1) // \
            block_size

    def allocate(self, start, block_size):
        self.start_block = start
        self.blocks = self.block_count(block_size)
        return self

    def to_dict(self):
        return {'key': [_jsonable(part) for part in self.key],
                'action': self.action,
                'lock_block': self.lock_block,
                'original_block': self.original_block,
                'copy_block': self.start_block, 'blocks': self.blocks,
                'payload_bytes': len(self.payload),
                'source_encoding': self.source_encoding,
                'cells': [cell.to_dict() for cell in self.cells]}


def _run_capacity(runs):
    return sum(run[1] for run in runs)


def _pack_items(items, runs):
    """Return assignments ``[(item, run_index)]`` or None.

    Items may be placed in any order.  This is an exact multi-knapsack
    search; the small block counts involved make the memoized search cheap.
    """
    ordered = sorted(items, key=lambda item: (-item.size, item.key))
    remaining = [length for (_start, length) in runs]
    failed = set()

    def search(index, remaining):
        if index == len(ordered):
            return []
        state = (index, tuple(sorted(remaining)))
        if state in failed:
            return None
        item = ordered[index]
        tried = set()
        for run_index, free in enumerate(remaining):
            if free < item.size or free in tried:
                continue
            tried.add(free)
            remaining[run_index] -= item.size
            result = search(index + 1, remaining)
            remaining[run_index] += item.size
            if result is not None:
                return [(item, run_index)] + result
        failed.add(state)
        return None

    return search(0, remaining)


def _smallest_conflict(items, runs):
    """Return a smallest subset of items that cannot fit the runs.

    Used for refusal diagnostics: it tells the reviewer exactly which memos
    compete for the same contiguous space rather than listing every movable
    memo.
    """
    ordered = sorted(items, key=lambda item: (-item.size, item.key))
    for count in range(2, min(len(ordered), 5) + 1):
        combinations = _combinations(ordered, count)
        for subset in combinations:
            if _pack_items(list(subset), runs) is None:
                return list(subset)
    return ordered


def _combinations(items, count):
    if count == 0:
        yield ()
        return
    for index in range(len(items) - count + 1):
        for rest in _combinations(items[index + 1:], count - 1):
            yield (items[index],) + rest


def _best_effort(items, runs):
    """Place as much memo demand as possible, for failure diagnostics."""
    ordered = sorted(items, key=lambda item: (-item.size, item.key))
    remaining = [length for (_start, length) in runs]
    memo = {}

    def search(index):
        if index == len(ordered):
            return 0, [], tuple(remaining)
        state = (index, tuple(remaining))
        if state in memo:
            return memo[state]
        item = ordered[index]
        best = search(index + 1)
        best = best[0], [item] + best[1], best[2]
        tried = set()
        for run_index, free in enumerate(remaining):
            if free < item.size or free in tried:
                continue
            tried.add(free)
            remaining[run_index] -= item.size
            placed, unplaced, left = search(index + 1)
            remaining[run_index] += item.size
            if placed + item.size > best[0]:
                best = placed + item.size, unplaced, left
        memo[state] = best
        return best

    placed, unplaced, left = search(0)
    return placed, unplaced, list(left)


def _free_runs(header_blocks, total_blocks, occupied):
    runs = []
    start = None
    for block in range(header_blocks, total_blocks):
        if block in occupied:
            if start is not None:
                runs.append((start, block - start))
                start = None
        elif start is None:
            start = block
    if start is not None:
        runs.append((start, total_blocks - start))
    return runs


def _roundtrip(text, encoding, where):
    try:
        payload = text.encode(encoding)
    except UnicodeEncodeError:
        raise ManifestError(
            '{} cannot be encoded in the main table code page {}'.format(
                where, encoding))
    try:
        decoded = payload.decode(encoding)
    except UnicodeDecodeError:
        raise ManifestError(
            '{} does not round-trip through {}'.format(where, encoding))
    if decoded != text:
        raise ManifestError(
            '{} does not round-trip exactly through {}'.format(
                where, encoding))
    return payload


def _jsonable(value):
    if isinstance(value, bytes):
        return {'hex': binascii.hexlify(value).decode('ascii')}
    if isinstance(value, tuple):
        return [_jsonable(part) for part in value]
    return value


class RedactionReport(dict):
    """Audit information for a redaction attempt."""

    def write(self, filename):
        with open(filename, 'w') as outfile:
            json.dump(self, outfile, indent=2, sort_keys=True)
            outfile.write('\n')
        return filename

    @property
    def ok(self):
        return self.get('status') == 'delivered'


def _report_base(source_dbf, source_fpt):
    return {
        'tool': 'dbfread.redact',
        'status': 'pending',
        'source': {'dbf': source_dbf, 'fpt': source_fpt},
        'main_encoding': None,
        'limits': {},
        'items': [],
        'locked_items': [],
        'signed_regions': [],
        'capacity': {},
        'warnings': [],
    }


def _make_item(cell, group, source_payload, source_block, text,
               block_size):
    start = group.start_block if group and group.start_block is not None \
        else 0
    blocks = group.blocks if group and group.start_block is not None else 0
    item = {
        'row': cell.row,
        'physical_row': cell.row,
        'field': cell.field,
        'action': cell.action,
        'original_block': source_block,
        'copy_block': start if cell.action != 'clear' else 0,
        'allocated_blocks': blocks if cell.action != 'clear' else 0,
        'block_range': ([start, start + blocks - 1]
                        if cell.action != 'clear' and blocks else []),
        'byte_offset': start * block_size if cell.action != 'clear' else None,
        'byte_end': ((start + blocks) * block_size
                     if cell.action != 'clear' and blocks else None),
        'payload_bytes': (len(group.payload) if group else 0),
        'source_payload_bytes': (len(source_payload.payload)
                                 if source_payload is not None else 0),
        'text': text,
    }
    if source_payload is not None:
        item['source_fingerprint'] = {
            'sha256': _fingerprint(source_payload.payload)}
    if group is not None:
        item['source_encoding'] = group.source_encoding
    return item


def _collect(manifest, dbf_source, fpt_source):
    block_size = fpt_source.block_size
    total_blocks = fpt_source.total_blocks
    header_blocks = fpt_source.header_blocks
    encoding = dbf_source.encoding

    if header_blocks < 1 or header_blocks > total_blocks:
        raise LayoutError('header blocks {} are outside the {} block limit'
                          .format(header_blocks, total_blocks))
    if total_blocks <= header_blocks:
        raise LayoutError('no data blocks remain: header reserves blocks '
                          '0-{}, limit is {} blocks'.format(
                              header_blocks - 1, total_blocks),
                          {'limits': {'header_blocks': header_blocks,
                                      'total_blocks': total_blocks}})

    # Validate cells and build logical content groups.
    groups = {}
    cell_records = []
    unlisted = []
    listed = set()
    for cell in manifest.cells:
        field = dbf_source.field(cell.field)
        if field.type not in MEMO_FIELD_TYPES:
            raise ManifestError(
                'row {} field {!r} has non-memo type {!r}'.format(
                    cell.row, cell.field, field.type))
        listed.add((cell.row, field.name.upper()))
        source_block = dbf_source.pointer(cell.row, field)
        source_payload = None
        source_encoding = None
        text = None
        if cell.action in ('preserve', 'clear') and source_block:
            source_payload = fpt_source.read(source_block)
        group = None
        if cell.action == 'replace':
            text = cell.text
            payload = _roundtrip(
                text, encoding,
                'approved text for row {} field {!r}'.format(
                    cell.row, cell.field))
            key = ('text', payload, 1)
            group = groups.get(key)
            if group is None:
                group = ContentGroup(key, payload, 1, 'replace')
                groups[key] = group
        elif cell.action == 'clear':
            text = None
            group = None
        else:
            if source_block == 0 or source_payload is None:
                raise ManifestError(
                    'row {} field {!r} is marked preserve but has no memo'
                    .format(cell.row, cell.field))
            if cell.block is not None and cell.block != source_block:
                raise ManifestError(
                    'row {} field {!r} locks block {} but the original block '
                    'is {}; preserved cells must keep their original block'
                    .format(cell.row, cell.field, cell.block, source_block))
            cert = manifest.certificate_for(
                manifest.fpt or fpt_source.filename, source_block,
                source_payload.payload)
            if source_payload.type == 1 or source_payload.type == 0:
                if cert is None:
                    source_encoding = encoding
                else:
                    source_encoding = cert.encoding
                try:
                    source_text = source_payload.payload.decode(
                        source_encoding)
                except (UnicodeDecodeError, LookupError) as exc:
                    raise CertificateError(
                        'cannot decode original payload in row {} field {!r} '
                        '(block {}) as {}: {}'.format(
                            cell.row, cell.field, source_block,
                            source_encoding, exc))
                text = source_text
                payload = _roundtrip(
                    text, encoding,
                    'preserved text for row {} field {!r}'.format(
                        cell.row, cell.field))
                memo_type = source_payload.type
            else:
                source_encoding = cert.encoding if cert is not None else None
                text = None
                payload = source_payload.payload
                memo_type = source_payload.type
            key = ('preserve', source_block)
            group = groups.get(key)
            if group is None:
                group = ContentGroup(
                    key, payload, memo_type, 'preserve',
                    lock_block=cell.block if cell.block is not None
                    else source_block,
                    original_block=source_block,
                    source_encoding=source_encoding,
                    source_payload=source_payload.payload)
                groups[key] = group
            else:
                if group.payload != payload:
                    raise ManifestError(
                        'row {} field {!r} points at block {} but contains '
                        'different text'.format(
                            cell.row, cell.field, source_block))
        if group is not None:
            group.cells.append(cell)
        cell_records.append((cell, group, source_block, source_payload, text))

    # Every non-empty memo cell must be accounted for, otherwise an old
    # pointer would survive into a copy whose old memo has been removed.
    for row in range(1, dbf_source.row_count + 1):
        for field in dbf_source.fields:
            if field.type not in MEMO_FIELD_TYPES:
                continue
            if (row, field.name.upper()) in listed:
                continue
            pointer = dbf_source.pointer(row, field)
            if pointer:
                unlisted.append({'row': row, 'field': field.name,
                                 'original_block': pointer})
    if unlisted:
        raise ManifestError(
            'manifest leaves non-empty memo cells unhandled',
            {'unlisted_cells': unlisted})

    # Signed regions are fixed byte ranges.  Reserve every block they touch.
    signed = []
    signed_blocks = set()
    for region in manifest.signed_regions:
        region.finish(block_size)
        if region.byte_offset < 0 or region.byte_length < 0:
            raise SignedRegionError('signed region has a negative range')
        if region.end_block >= total_blocks:
            raise SignedRegionError(
                'signed region blocks {}-{} exceed the {} block limit'
                .format(region.start_block, region.end_block, total_blocks))
        if region.byte_offset < header_blocks * block_size:
            raise SignedRegionError(
                'signed region blocks {}-{} overlap the reserved FPT header '
                'blocks 0-{}'.format(region.start_block, region.end_block,
                                     header_blocks - 1))
        start_byte = region.byte_offset
        end_byte = start_byte + region.byte_length
        copy_end = start_byte + region.copy_length
        if end_byte > len(fpt_source.data) or \
                copy_end > len(fpt_source.data):
            raise SignedRegionError(
                'signed region blocks {}-{} lie outside the source FPT'
                .format(region.start_block, region.end_block))
        payload = fpt_source.data[start_byte:end_byte]
        if region.fingerprint is not None:
            algorithm, expected = region.fingerprint
            if _fingerprint(payload, algorithm) != expected:
                raise SignedRegionError(
                    'signed region blocks {}-{} does not match its '
                    'fingerprint'.format(region.start_block,
                                         region.end_block))
        for block in region.touched_blocks(block_size):
            if block in signed_blocks:
                raise SignedRegionError(
                    'signed region block {} is specified more than once'
                    .format(block))
            signed_blocks.add(block)
        signed.append({'label': region.label,
                       'start_block': region.start_block,
                       'end_block': region.end_block,
                       'blocks': region.touched_blocks(block_size),
                       'byte_offset': region.byte_offset,
                       'byte_length': region.byte_length,
                       'copy_length': region.copy_length,
                       'fingerprint': region.fingerprint})
    if signed_blocks:
        for group in groups.values():
            if group.action != 'preserve':
                continue
            need = group.block_count(block_size)
            start = group.lock_block
            if start is None:
                start = group.original_block
            for block in range(start, start + need):
                if block in signed_blocks:
                    raise SignedRegionError(
                        'preserved memo for row(s) {} would overlap signed '
                        'block {}'.format(
                            ', '.join(str(cell.row)
                                      for cell in group.cells), block))

    # A preserved group must not overwrite another live memo in the source.
    source_live = set()
    for row in range(1, dbf_source.row_count + 1):
        for field in dbf_source.fields:
            if field.type not in MEMO_FIELD_TYPES:
                continue
            pointer = dbf_source.pointer(row, field)
            if pointer:
                memo = fpt_source.read(pointer)
                for block in range(pointer,
                                   pointer + memo.occupied):
                    source_live.add(block)
    for group in groups.values():
        if group.action != 'preserve':
            continue
        start = group.lock_block if group.lock_block is not None \
            else group.original_block
        for block in range(start, start + group.block_count(block_size)):
            if block in signed_blocks:
                raise SignedRegionError(
                    'preserved memo for row(s) {} would overlap signed block '
                    '{}'.format(', '.join(str(cell.row)
                                          for cell in group.cells), block))
            if block not in source_live or block == group.original_block:
                continue
            owner = None
            for other in groups.values():
                if other is group or other.original_block is None:
                    continue
                span = range(other.original_block,
                             other.original_block +
                             other.block_count(block_size))
                if block in span:
                    owner = ', '.join(str(cell.row)
                                      for cell in other.cells)
                    break
            if owner is None:
                owner = 'an unlisted memo'
            raise LayoutError(
                'preserved memo for row(s) {} needs block {}, which still '
                'holds the original memo for row(s) {}'.format(
                    ', '.join(str(cell.row) for cell in group.cells),
                    block, owner),
                {'cells': [cell.to_dict() for cell in group.cells],
                 'conflict_rows': owner, 'block': block})

    # Fixed preserved groups consume their original block and may grow into
    # following blocks.
    fixed = {}
    for group in groups.values():
        group.size = group.block_count(block_size)
        if group.action != 'preserve':
            continue
        start = group.lock_block
        if start is None:
            start = group.original_block
        for other in group.cells:
            if other.block is not None and other.block != start:
                raise ManifestError(
                    'cells sharing original block {} request different '
                    'locked blocks'.format(group.original_block))
        if start < header_blocks:
            raise LayoutError(
                'locked memo for row(s) {} starts in reserved header block {}'
                .format(', '.join(str(cell.row)
                                  for cell in group.cells), start),
                {'cells': [cell.to_dict() for cell in group.cells],
                 'limit': 'header_blocks', 'value': header_blocks})
        if start + group.size > total_blocks:
            raise LayoutError(
                'locked memo for row(s) {} needs blocks {}-{}, beyond the '
                '{} block limit'.format(
                    ', '.join(str(cell.row) for cell in group.cells),
                    start, start + group.size - 1, total_blocks),
                {'cells': [cell.to_dict() for cell in group.cells],
                 'limit': 'total_blocks', 'value': total_blocks})
        for block in range(start, start + group.size):
            if block in fixed:
                raise LayoutError(
                    'locked memos for rows {} and {} both need block {}'
                    .format(fixed[block], ', '.join(
                        str(cell.row) for cell in group.cells), block))
            fixed[block] = ', '.join(str(cell.row) for cell in group.cells)
        group.allocate(start, block_size)

    occupied = set(fixed) | signed_blocks
    runs = _free_runs(header_blocks, total_blocks, occupied)
    movable = [group for group in groups.values()
               if group.action == 'replace']
    for group in movable:
        group.blocks = group.block_count(block_size)
        group.size = group.blocks

    total_demand = sum(group.size for group in movable)
    capacity = _run_capacity(runs)
    capacity_info = {
        'block_size': block_size,
        'header_blocks': header_blocks,
        'total_blocks': total_blocks,
        'free_runs': [{'start_block': start, 'blocks': length}
                      for start, length in runs],
        'free_blocks': capacity,
        'movable_blocks': total_demand,
        'fixed_blocks': sorted(fixed),
        'signed_blocks': sorted(signed_blocks),
    }
    if capacity < total_demand or _pack_items(movable, runs) is None:
        _placed, unplaced, left = _best_effort(movable, runs)
        witness_runs = []
        for index, (start, length) in enumerate(runs):
            witness_runs.append({'start_block': start,
                                 'blocks': length,
                                 'remaining_blocks': left[index]})
        report = {
            'reason': 'no assignment of each memo to one contiguous free '
                      'run exists',
            'capacity': capacity_info,
            'memos': [group.to_dict() for group in movable],
            'best_effort': {
                'placed_blocks': _placed,
                'unplaced': [group.to_dict() for group in unplaced],
                'runs': witness_runs,
            },
            'refused_cells': [
                cell.to_dict() for group in movable for cell in group.cells],
            'conflict': [group.to_dict()
                         for group in _smallest_conflict(movable, runs)],
        }
        raise LayoutError(
            'need {} movable blocks in free runs {} but no legal '
            'contiguous placement exists'.format(
                total_demand,
                ', '.join('{}-{}'.format(start, start + length - 1)
                          for start, length in runs) or 'none'), report)

    assignment = _pack_items(movable, runs)

    # Place assigned groups deterministically inside each run.
    by_run = {}
    for group, run_index in assignment:
        by_run.setdefault(run_index, []).append(group)
    for run_index, run_groups in by_run.items():
        start, _length = runs[run_index]
        run_groups.sort(key=lambda group: min(
            (cell.row, cell.field) for cell in group.cells))
        cursor = start
        for group in run_groups:
            group.allocate(cursor, block_size)
            group.assigned_run = run_index
            cursor += group.size
    for group in movable:
        if group.start_block is None:
            # Every group is assigned by the exact search, but keep this
            # guard so a future allocator cannot silently drop a memo.
            raise LayoutError('internal allocation error for memo {!r}'
                              .format(group.key))

    # Build the cell-level report now that every group has its final block.
    items = []
    locked = []
    for cell, group, source_block, source_payload, text in cell_records:
        item = _make_item(cell, group, source_payload, source_block, text,
                          block_size)
        items.append(item)
        if cell.action == 'preserve':
            locked.append(dict(item))
    return {
        'encoding': encoding,
        'block_size': block_size,
        'total_blocks': total_blocks,
        'header_blocks': header_blocks,
        'groups': groups,
        'movable': movable,
        'fixed': fixed,
        'signed': signed,
        'signed_blocks': signed_blocks,
        'runs': runs,
        'capacity': capacity_info,
        'items': items,
        'locked_items': locked,
        'cell_records': cell_records,
        'nextblock': total_blocks,
    }


def _build_fpt(plan, fpt_source):
    block_size = plan['block_size']
    total_blocks = plan['total_blocks']
    image = bytearray(block_size * total_blocks)
    source_header = fpt_source.data[:FPT_HEADER_SIZE]
    image[:FPT_HEADER_SIZE] = source_header
    header = bytearray(source_header)
    struct.pack_into('>L', header, 0, plan['nextblock'])
    struct.pack_into('>H', header, 6, block_size)
    image[:FPT_HEADER_SIZE] = header

    # Signed attachment bytes are copied verbatim, including their padding.
    for region in plan['signed']:
        start = region['byte_offset']
        end = start + region['copy_length']
        image[start:end] = fpt_source.data[start:end]

    for group in plan['groups'].values():
        if group.start_block is None:
            continue
        offset = group.start_block * block_size
        struct.pack_into('>LL', image, offset, group.memo_type,
                         len(group.payload))
        image[offset + MEMO_HEADER_SIZE:
              offset + MEMO_HEADER_SIZE + len(group.payload)] = \
            group.payload
    return bytes(image)


def _build_dbf(plan, dbf_source):
    image = bytearray(dbf_source.data)
    for cell, group, source_block, _source_payload, _text in \
            plan['cell_records']:
        field = dbf_source.field(cell.field)
        offset = dbf_source.row_offset(cell.row) + field.address
        if field.length == 4:
            pointer = group.start_block if cell.action != 'clear' else 0
            raw = struct.pack('<I', pointer)
        else:
            pointer = group.start_block if cell.action != 'clear' else 0
            raw = str(pointer).encode('ascii').rjust(field.length, b' ')
        image[offset:offset + field.length] = raw
    return bytes(image)


def _verify(plan, dbf_image, fpt_image, dbf_source):
    block_size = plan['block_size']
    encoding = plan['encoding']
    cache = {}

    def memo(block):
        if block == 0:
            return None, b''
        if block not in cache:
            start = block * block_size
            if start + MEMO_HEADER_SIZE > len(fpt_image):
                raise VerificationError(
                    'copy memo block {} is outside the copy FPT'.format(
                        block))
            memo_type, length = struct.unpack(
                '>LL', fpt_image[start:start + MEMO_HEADER_SIZE])
            payload = fpt_image[start + MEMO_HEADER_SIZE:
                                start + MEMO_HEADER_SIZE + length]
            if len(payload) != length:
                raise VerificationError(
                    'copy memo block {} is truncated'.format(block))
            cache[block] = (memo_type, payload)
        return cache[block]

    for cell, group, _source_block, _source_payload, text in \
            plan['cell_records']:
        field = dbf_source.field(cell.field)
        offset = dbf_source.row_offset(cell.row) + field.address
        raw = dbf_image[offset:offset + field.length]
        if field.length == 4:
            pointer = struct.unpack('<I', raw)[0]
        else:
            pointer = int(raw.strip() or b'0')
        if cell.action == 'clear':
            if pointer != 0:
                raise VerificationError(
                    'row {} field {!r} should be cleared but points at block '
                    '{}'.format(cell.row, cell.field, pointer))
            continue
        if pointer != group.start_block:
            raise VerificationError(
                'row {} field {!r} points at block {} instead of {}'.format(
                    cell.row, cell.field, pointer, group.start_block))
        memo_type, payload = memo(pointer)
        expected = group.payload
        if payload != expected:
            raise VerificationError(
                'row {} field {!r} does not read back as approved text'
                .format(cell.row, cell.field))
        if cell.action == 'replace' or memo_type in (0, 1):
            try:
                decoded = payload.decode(encoding)
            except UnicodeDecodeError:
                raise VerificationError(
                    'row {} field {!r} cannot be decoded with {}'.format(
                        cell.row, cell.field, encoding))
            if text is not None and decoded != text:
                raise VerificationError(
                    'row {} field {!r} reads back as {!r}, not {!r}'.format(
                        cell.row, cell.field, decoded, text))

    # All DBF bytes outside the approved memo pointer cells must be identical
    # to the read-only source.
    if len(dbf_image) != len(dbf_source.data):
        raise VerificationError('copy DBF length changed')
    allowed = set()
    for cell, _group, _source_block, _source_payload, _text in \
            plan['cell_records']:
        field = dbf_source.field(cell.field)
        start = dbf_source.row_offset(cell.row) + field.address
        allowed.update(range(start, start + field.length))
    for offset, (before, after) in enumerate(
            zip(dbf_source.data, dbf_image)):
        if before != after and offset not in allowed:
            raise VerificationError(
                'DBF byte {} changed outside an approved memo pointer'
                .format(offset))

    # Signed bytes must be identical.
    for region in plan['signed']:
        start = region['byte_offset']
        end = start + region['copy_length']
        if fpt_image[start:end] != fpt_source_bytes(plan, start, end):
            raise VerificationError(
                'signed region blocks {}-{} was modified'.format(
                    region['start_block'], region['end_block']))

    # Data blocks that hold no memo or signed bytes, and the unused tail of
    # each allocated block, must be zero.  The reserved FPT header blocks are
    # not data blocks and are copied as-is.
    block_size = plan['block_size']
    used = set(range(plan['header_blocks']))
    for group in plan['groups'].values():
        if group.start_block is None:
            continue
        used.update(range(group.start_block,
                          group.start_block + group.blocks))
        tail_start = group.start_block * block_size + MEMO_HEADER_SIZE + \
            len(group.payload)
        tail_end = (group.start_block + group.blocks) * block_size
        if any(fpt_image[tail_start:tail_end]):
            raise VerificationError(
                'unused tail of copy memo block {} is not zero'.format(
                    group.start_block))
    for region in plan['signed']:
        used.update(region['blocks'])
    for block in range(plan['header_blocks'], plan['total_blocks']):
        if block in used:
            continue
        start = block * block_size
        if any(fpt_image[start:start + block_size]):
            raise VerificationError(
                'unused copy memo block {} is not zero'.format(block))


def fpt_source_bytes(plan, start, end):
    source = plan.get('source_fpt')
    if source is None:
        return plan['signed_source'][start:end]
    return source[start:end]


def _output_paths(manifest, source_dbf, source_fpt, out_dir,
                  output_dbf, output_fpt):
    if out_dir is None:
        if output_dbf or output_fpt:
            out_dir = os.path.dirname(os.path.abspath(
                output_dbf or output_fpt))
        else:
            out_dir = os.path.dirname(os.path.abspath(source_dbf))
    if not os.path.isdir(out_dir):
        raise ManifestError('output directory does not exist: {!r}'.format(
            out_dir))
    stem = os.path.splitext(os.path.basename(source_dbf))[0]
    if output_dbf is None:
        output_dbf = os.path.join(out_dir, stem + '.dbf')
    if output_fpt is None:
        output_fpt = os.path.join(out_dir, stem + '.fpt')
    return output_dbf, output_fpt


def _atomic_write(path, data):
    directory = os.path.dirname(os.path.abspath(path)) or '.'
    handle, temporary = tempfile.mkstemp(prefix='.dbfread-redact-',
                                         dir=directory)
    try:
        with os.fdopen(handle, 'wb') as outfile:
            outfile.write(data)
            outfile.flush()
            os.fsync(outfile.fileno())
        _replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _atomic_write_pair(dbf_path, dbf_data, fpt_path, fpt_data):
    """Write two files, publishing neither if either write fails."""
    dbf_dir = os.path.dirname(os.path.abspath(dbf_path)) or '.'
    fpt_dir = os.path.dirname(os.path.abspath(fpt_path)) or '.'
    for directory in (dbf_dir, fpt_dir):
        if not os.path.isdir(directory):
            raise ManifestError(
                'output directory does not exist: {!r}'.format(directory))
    pending = []
    published = []
    try:
        for path, data in ((fpt_path, fpt_data), (dbf_path, dbf_data)):
            directory = os.path.dirname(os.path.abspath(path)) or '.'
            handle, temporary = tempfile.mkstemp(
                prefix='.dbfread-redact-', dir=directory)
            pending.append(temporary)
            with os.fdopen(handle, 'wb') as outfile:
                outfile.write(data)
                outfile.flush()
                os.fsync(outfile.fileno())
        for temporary, path in zip(pending, (fpt_path, dbf_path)):
            _replace(temporary, path)
            published.append(path)
    except Exception:
        for temporary in pending:
            try:
                os.unlink(temporary)
            except OSError:
                pass
        for path in published:
            try:
                os.unlink(path)
            except OSError:
                pass
        raise


def _resolve_sources(manifest, dbf, fpt, out_dir, output_dbf, output_fpt):
    source_dbf = _path(dbf) if dbf is not None else manifest.dbf
    if source_dbf is None:
        raise ManifestError('no source DBF was given')
    source_dbf = os.path.abspath(source_dbf)
    if not os.path.isfile(source_dbf):
        raise ManifestError('source DBF does not exist: {!r}'.format(
            source_dbf))
    if fpt is not None:
        source_fpt = _path(fpt)
    elif manifest.fpt is not None:
        source_fpt = manifest.fpt
    else:
        source_fpt = find_memofile(source_dbf)
        if source_fpt is None:
            source_fpt = os.path.splitext(source_dbf)[0] + '.fpt'
    source_fpt = os.path.abspath(source_fpt)
    if not os.path.isfile(source_fpt):
        raise ManifestError('source FPT does not exist: {!r}'.format(
            source_fpt))
    if out_dir is None:
        out_dir = manifest.out_dir
    if output_dbf is None:
        output_dbf = manifest.output_dbf
    if output_fpt is None:
        output_fpt = manifest.output_fpt
    output_dbf, output_fpt = _output_paths(
        manifest, source_dbf, source_fpt, out_dir, output_dbf, output_fpt)
    if os.path.abspath(output_dbf) == source_dbf or \
            os.path.abspath(output_fpt) == source_fpt:
        raise ManifestError('output paths must differ from read-only sources')
    if os.path.abspath(output_dbf) == os.path.abspath(output_fpt):
        raise ManifestError('DBF and FPT outputs must be different files')
    return source_dbf, source_fpt, output_dbf, output_fpt


def redact(source, dbf=None, fpt=None, out_dir=None, output_dbf=None,
           output_fpt=None, report_path=None, dry_run=False,
           write_report=True):
    """Create a redacted DBF/FPT pair from a read-only source pair.

    ``source`` is a :class:`Manifest`, a mapping, or a path to a JSON
    manifest.  The source and output paths may also be supplied directly;
    explicit arguments override values in the manifest.

    The result is a :class:`RedactionReport`.  When a copy cannot be
    delivered safely, :class:`dbfread.exceptions.RedactionError` is raised and
    neither output file is written.  The exception's ``report`` attribute
    contains the cell and limit details needed for review.
    """
    manifest = Manifest.load(source) if not isinstance(source, Manifest) \
        else source
    source_dbf, source_fpt, output_dbf, output_fpt = _resolve_sources(
        manifest, dbf, fpt, out_dir, output_dbf, output_fpt)
    report = RedactionReport(_report_base(source_dbf, source_fpt))
    if report_path is None:
        report_path = manifest.report_path

    try:
        dbf_source = DbfSource(source_dbf)
        if dbf_source.header.dbversion not in VFP_DBVERSIONS:
            raise ManifestError(
                'redaction supports Visual FoxPro DBF files only (found '
                '0x{:02x})'.format(dbf_source.header.dbversion))
        fpt_source = FptSource(source_fpt, manifest.limits)
        plan = _collect(manifest, dbf_source, fpt_source)
        plan['source_fpt'] = fpt_source.data
        report['main_encoding'] = plan['encoding']
        report['limits'] = plan['capacity']
        report['items'] = plan['items']
        report['locked_items'] = plan['locked_items']
        report['signed_regions'] = plan['signed']
        report['capacity'] = plan['capacity']

        dbf_image = _build_dbf(plan, dbf_source)
        fpt_image = _build_fpt(plan, fpt_source)
        _verify(plan, dbf_image, fpt_image, dbf_source)
        plan['source_fpt'] = None

        report['outputs'] = {'dbf': output_dbf, 'fpt': output_fpt}
        report['status'] = 'dry_run' if dry_run else 'delivered'
        if not dry_run:
            _atomic_write_pair(output_dbf, dbf_image,
                               output_fpt, fpt_image)
        if write_report:
            if report_path is None:
                report_path = os.path.splitext(output_dbf)[0] + '.report.json'
            report.write(report_path)
        return report
    except RedactionError as exc:
        if exc.report:
            report.update(exc.report)
        report['status'] = 'refused'
        report['error'] = {'code': exc.code, 'message': str(exc)}
        exc.report = report
        if write_report and not dry_run:
            if report_path is None:
                report_path = os.path.splitext(output_dbf)[0] + \
                    '.report.json'
            report.write(report_path)
        raise


def plan_redaction(source, dbf=None, fpt=None):
    """Plan a redaction without writing files.

    Returns the same report as :func:`redact` with ``status == 'planned'``.
    """
    report = redact(source, dbf=dbf, fpt=fpt, dry_run=True,
                    write_report=False)
    report['status'] = 'planned'
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Create a redacted DBF/FPT copy using a handover '
                    'manifest.')
    parser.add_argument('manifest', help='handover manifest (JSON)')
    parser.add_argument('--dbf', help='override source DBF path')
    parser.add_argument('--fpt', help='override source FPT path')
    parser.add_argument('--out-dir', help='output directory')
    parser.add_argument('--output-dbf', help='output DBF path')
    parser.add_argument('--output-fpt', help='output FPT path')
    parser.add_argument('--report', help='audit report path')
    parser.add_argument('--plan', action='store_true',
                        help='validate and report without writing copies')
    args = parser.parse_args(argv)
    try:
        report = redact(args.manifest, dbf=args.dbf, fpt=args.fpt,
                        out_dir=args.out_dir, output_dbf=args.output_dbf,
                        output_fpt=args.output_fpt,
                        report_path=args.report, dry_run=args.plan)
    except RedactionError as exc:
        json.dump(exc.report, sys.stderr, indent=2, sort_keys=True)
        sys.stderr.write('\n')
        sys.stderr.write('{}: {}\n'.format(exc.code, exc))
        return 2
    json.dump(report, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write('\n')
    return 0


if __name__ == '__main__':
    sys.exit(main())

