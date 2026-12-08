# -*- coding: utf-8 -*-
"""Auditable, durable EDN decimal intake.

This module layers multi-machine reconciliation on top of the package's
reader and writer.  It addresses three properties of EDN ``M`` numbers that
matter operationally:

* their exact spelling (scale, trailing zeros, signed zero) is part of the
  value, so ``1.0M`` and ``1.00M`` must not collide;
* reading must not depend on the caller's decimal context; and
* every published value, rejection position, station state and corrected
  signature must be reproducible from durable records.

The design is an append-only event ledger:

``Journal``
    One EDN file with one JSON-encoded EDN record per line.  ``flush(sync=True)``
    makes committed lines durable; an unterminated trailing line is never
    treated as a record.

``Ledger``
    ``plan`` / ``read`` / ``receipt`` / ``issue`` / ``correct`` append
    evidence records.  Every record carries its own sequence number and
    provenance, so a reader can find where each fact came from.

``Case`` / ``Reconciled``
    One ``Case`` is an order-independent fold of the evidence for one
    letter.  It validates every record against the dispatch it claims and
    publishes only facts belonging to that dispatch; contradictions and
    cross-station evidence are withheld but remain traceable.

A checkpoint is a signed performance cache holding the folded state plus the
journal's byte offset and rolling digest.  The journal, not the cache, is the
source of truth: :meth:`Ledger.full_replay` rebuilds every case from the
journal and must agree with the resumed state.
"""

from __future__ import absolute_import, division, print_function, unicode_literals

import decimal
import hashlib
import json
import os
import pickle
import re
import shutil
import struct
import tempfile
import threading
import zlib

from .edn_dump import dump as dumps
from .edn_parse import parse as loads
from .immutable_list import ImmutableList
from .immutable_dict import ImmutableDict
from .edn_lex import Keyword, Symbol


_EMPTY_CHAIN = hashlib.sha256(b'').hexdigest()
_FLAG_NAMES = (
    'Clamped', 'DivisionByZero', 'Inexact', 'InvalidOperation', 'Overflow',
    'Rounded', 'Subnormal', 'Underflow',
)



# ---------------------------------------------------------------------------
# Canonical text and digests
# ---------------------------------------------------------------------------

def canonical(value):
    """Deterministic EDN text used for storage and hashing."""
    return dumps(value, sort_keys=True, sort_sets=True)


def digest_text(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _chain(previous, line):
    return hashlib.sha256((previous + '\n' + line).encode('utf-8')).hexdigest()


def _lines(data):
    lines = data.split(b'\n')
    if lines and lines[-1] == b'':
        lines = lines[:-1]
    return lines


def encode_record(record):
    """Encode a record as one line of JSON.

    JSON is used as the journal line syntax because it is fast to decode
    and unambiguous.  EDN values are tagged explicitly: Decimals as
    ``{"$decimal": "<exact spelling>"}``, keywords and symbols likewise, so
    no precision, scale or type is lost.
    """
    def convert(value):
        if isinstance(value, decimal.Decimal):
            return {'$decimal': str(value)}
        if isinstance(value, Keyword):
            return {'$keyword': value.name}
        if isinstance(value, Symbol):
            return {'$symbol': value.name}
        if isinstance(value, (dict, ImmutableDict)):
            return {convert_key(key): convert(item)
                    for key, item in value.items()}
        if isinstance(value, (list, tuple, ImmutableList)):
            return [convert(item) for item in value]
        return value

    def convert_key(key):
        if isinstance(key, Keyword):
            return json.dumps(['$keyword', key.name])
        if isinstance(key, Symbol):
            return json.dumps(['$symbol', key.name])
        if isinstance(key, decimal.Decimal):
            return json.dumps(['$decimal', str(key)])
        if isinstance(key, tuple):
            return json.dumps(['$tuple', [convert_key(item) for item in key]])
        return json.dumps(key)

    return json.dumps(convert(record), sort_keys=True,
                      separators=(',', ':'), ensure_ascii=False)


def decode_record(text):
    """Decode :func:`encode_record` text back into a Python record."""
    def revive(value):
        if isinstance(value, dict):
            if len(value) == 1 and '$decimal' in value:
                return loads(value['$decimal'] + 'M')
            if len(value) == 1 and '$keyword' in value:
                return Keyword(value['$keyword'])
            if len(value) == 1 and '$symbol' in value:
                return Symbol(value['$symbol'])
            return {revive_key(key): revive(item)
                    for key, item in value.items()}
        if isinstance(value, list):
            return [revive(item) for item in value]
        return value

    def revive_key(key):
        # All keys are stored as JSON text.  A JSON array marks a non-string
        # key; a JSON scalar or plain text decodes to a string key.
        try:
            parsed = json.loads(key)
        except ValueError:
            return key
        if isinstance(parsed, list) and len(parsed) == 2:
            tag, value = parsed
            if tag == '$keyword':
                return Keyword(value)
            if tag == '$symbol':
                return Symbol(value)
            if tag == '$decimal':
                return loads(value + 'M')
            if tag == '$tuple':
                return tuple(revive_key(item) for item in value)
            raise ValueError('cannot revive map key {!r}'.format(key))
        if isinstance(parsed, str):
            return parsed
        if isinstance(parsed, bool) or parsed is None:
            return parsed
        if isinstance(parsed, (int, float)):
            return parsed
        raise ValueError('cannot revive map key {!r}'.format(key))

    return revive(json.loads(text))


def decimal_key(value):
    """Return the exact stored spelling of a :class:`decimal.Decimal`.

    ``str`` keeps the sign, all coefficient digits and the exponent.  It
    therefore preserves trailing zeros and negative zero, which numeric
    comparison deliberately discards.
    """
    if not isinstance(value, decimal.Decimal):
        raise TypeError('not a decimal.Decimal: {!r}'.format(value))
    return str(value)


class ExactDecimalMap(object):
    """A mapping whose Decimal keys are compared by exact EDN spelling.

    Ordinary dictionaries compare Decimal keys numerically, so
    ``Decimal('1.0')`` and ``Decimal('1.00')`` overwrite one another.  An
    intake ledger stores the received scale, so it must not.
    """

    __slots__ = ('_values',)

    def __init__(self, pairs=()):
        self._values = {}
        for key, value in pairs:
            self[key] = value

    def __getitem__(self, key):
        return self._values[decimal_key(key)]

    def __setitem__(self, key, value):
        self._values[decimal_key(key)] = value

    def __delitem__(self, key):
        del self._values[decimal_key(key)]

    def __contains__(self, key):
        return decimal_key(key) in self._values

    def get(self, key, default=None):
        return self._values.get(decimal_key(key), default)

    def setdefault(self, key, default=None):
        return self._values.setdefault(decimal_key(key), default)

    def __len__(self):
        return len(self._values)

    def __iter__(self):
        for spelling in self._values:
            yield loads(spelling + 'M')

    def keys(self):
        return list(iter(self))

    def values(self):
        return list(self._values.values())

    def items(self):
        return [(loads(spelling + 'M'), value)
                for spelling, value in self._values.items()]

    def __repr__(self):
        return 'ExactDecimalMap({!r})'.format(self._values)


# ---------------------------------------------------------------------------
# Station state
# ---------------------------------------------------------------------------

def decimal_flags(context=None):
    """Return the names of the condition flags currently raised."""
    context = decimal.getcontext() if context is None else context
    return [name for name in _FLAG_NAMES
            if context.flags[getattr(decimal, name)]]


class DecimalSlot(object):
    """One receiving machine's own decimal settings.

    ``precision`` and ``rounding`` are recorded and reported; they are never
    installed into a shared context.  ``flags`` is the state standing on the
    machine and ``replay`` is every flag it has ever witnessed, so clearing a
    machine cannot erase its audited history.
    """

    __slots__ = ('station', 'precision', 'rounding', 'flags', 'replay', '_lock')

    def __init__(self, station, precision=None, rounding=None,
                 flags=(), replay=()):
        context = decimal.getcontext()
        self.station = station
        self.precision = int(context.prec if precision is None else precision)
        self.rounding = context.rounding if rounding is None else rounding
        self.flags = frozenset(flags)
        self.replay = frozenset(replay)
        self._lock = threading.Lock()

    def observe(self, flags):
        flags = frozenset(flags or ())
        with self._lock:
            self.flags = self.flags | flags
            self.replay = self.replay | flags

    def clear(self):
        """Drop current flags; witnessed history survives."""
        with self._lock:
            self.flags = frozenset()

    reset = clear

    def snapshot(self):
        return {
            'station': self.station,
            'precision': self.precision,
            'rounding': self.rounding,
            'flags': sorted(self.flags),
            'replay': sorted(self.replay),
        }

    @classmethod
    def from_snapshot(cls, snapshot):
        return cls(
            snapshot['station'],
            precision=snapshot['precision'],
            rounding=snapshot['rounding'],
            flags=snapshot.get('flags', ()),
            replay=snapshot.get('replay', ()),
        )

    def __repr__(self):
        return 'DecimalSlot({!r})'.format(self.snapshot())


# ---------------------------------------------------------------------------
# Journal
# ---------------------------------------------------------------------------

def _truncate_torn_tail(path, start=0):
    """Discard a trailing fragment that was never terminated by a newline."""
    size = os.path.getsize(path) if os.path.exists(path) else 0
    if size <= start:
        return size
    with open(path, 'rb') as handle:
        handle.seek(size - 1)
        if handle.read(1) == b'\n':
            return size
        position = size - 1
        handle.seek(start)
        offset = start
        last_newline = None
        chunk = handle.read(65536)
        while chunk:
            index = chunk.rfind(b'\n')
            if index >= 0:
                last_newline = offset + index
            offset += len(chunk)
            chunk = handle.read(65536)
    keep = (last_newline + 1) if last_newline is not None else start
    with open(path, 'r+b') as handle:
        handle.truncate(keep)
    return keep


class Journal(object):
    """Append-only EDN journal with a byte offset and rolling digest.

    ``checkpoint`` is ``{'bytes', 'chain', 'records'}``.  Supplying one
    resumes without re-reading the committed prefix; without one the journal
    starts at the current file size.  The caller is responsible for feeding
    the records to the caller's fold.
    """

    def __init__(self, directory, log_id='ledger', checkpoint=None, sync=False):
        self.directory = directory
        self.log_id = log_id
        self.sync = sync
        os.makedirs(directory, exist_ok=True)
        self.path = os.path.join(directory, log_id + '.edn')
        self._lock = threading.Lock()
        if checkpoint:
            self.bytes = int(checkpoint['bytes'])
            self.chain = checkpoint.get('chain')
            self.records = int(checkpoint.get('records', 0))
            size = os.path.getsize(self.path) if os.path.exists(self.path) else 0
            if size < self.bytes:
                raise ValueError(
                    'journal shrank from {} to {} bytes'.format(
                        self.bytes, size))
            if size > self.bytes:
                self.bytes = _truncate_torn_tail(self.path, self.bytes)
        else:
            self.bytes = _truncate_torn_tail(self.path, 0)
            self.chain = None if self.bytes else _EMPTY_CHAIN
            self.records = 0
        self._handle = open(self.path, 'ab')
        self._handle.seek(0, os.SEEK_END)

    @property
    def size(self):
        return self.bytes

    def append(self, record):
        line = encode_record(record)
        data = (line + '\n').encode('utf-8')
        with self._lock:
            offset = self.bytes
            self._handle.write(data)
            self.bytes += len(data)
            self.chain = _chain(self.chain or _EMPTY_CHAIN, line)
            self.records += 1
            if self.sync:
                self._handle.flush()
                os.fsync(self._handle.fileno())
        return {
            'log': self.log_id,
            'offset': offset,
            'length': len(data),
            'digest': digest_text(line),
        }

    def flush(self, sync=False):
        with self._lock:
            if self._handle is None:
                return
            self._handle.flush()
            if sync:
                os.fsync(self._handle.fileno())

    def adopt(self, checkpoint):
        with self._lock:
            self.bytes = int(checkpoint['bytes'])
            self.chain = checkpoint['chain']
            self.records = int(checkpoint['records'])

    def checkpoint_value(self):
        with self._lock:
            if self.chain is None:
                raise ValueError('journal chain was never initialized')
            return {
                'bytes': self.bytes,
                'chain': self.chain,
                'records': self.records,
            }

    def close(self):
        with self._lock:
            if self._handle is not None:
                self._handle.flush()
                os.fsync(self._handle.fileno())
                self._handle.close()
                self._handle = None

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


def iter_entries(path, stats=None):
    """Yield journal entries lazily for an independent full replay."""
    if stats is None:
        stats = {'bytes_read': 0, 'reads': 0,
                 'parse_calls': 0, 'records': 0}
    if not os.path.exists(path):
        return
    with open(path, 'rb') as handle:
        offset = 0
        while True:
            raw = handle.readline()
            if not raw:
                break
            if not raw.endswith(b'\n'):
                break
            stats['bytes_read'] += len(raw)
            stats['reads'] += 1
            text = raw.decode('utf-8')
            stats['parse_calls'] += 1
            stats['records'] += 1
            yield {
                'record': decode_record(text),
                'frame': {'log': 'ledger', 'offset': offset,
                          'length': len(raw),
                          'digest': digest_text(text)},
            }
            offset += len(raw)


def _file_digest(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        while True:
            chunk = handle.read(1 << 20)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _file_digest_body(path):
    """Digest the checkpoint body, skipping its one-line header."""
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        handle.readline()
        while True:
            chunk = handle.read(1 << 20)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _load_stream_checkpoint(path):
    cases = {}
    plans = {}
    with open(path, 'rb') as handle:
        handle.readline()
        count = struct.unpack('<Q', handle.read(8))[0]
        for _ in range(count):
            letter, data, plan = pickle.load(handle)
            cases[letter] = _decode_case(letter, data)
            if plan is not None:
                plan = _decode_plan(plan)
                plans[letter] = plan
                cases[letter].plan = plan
                cases[letter].plan_digest = plan['digest']
        footer = pickle.load(handle)
    payload = {
        'cases': {letter: _encode_case(case)
                  for letter, case in cases.items()},
        'plans': {letter: _encode_plan(plan)
                  for letter, plan in plans.items()},
        'journal': footer['journal'],
        'seq': footer['seq'],
        'fingerprint': footer['fingerprint'],
        'slot_updates': footer['slot_updates'],
    }
    return payload


def _entries_from(path, offset, chain=_EMPTY_CHAIN):
    """Read entries starting exactly at ``offset`` bytes.

    Returns the entries plus a stats dict carrying the exact byte span and
    the rolling digest chain continued from ``chain``.
    """
    entries = []
    stats = {'bytes_read': 0, 'reads': 0, 'parse_calls': 0, 'records': 0}
    with open(path, 'rb') as handle:
        handle.seek(offset)
        position = offset
        while True:
            raw = handle.readline()
            if not raw:
                break
            if not raw.endswith(b'\n'):
                break
            stats['bytes_read'] += len(raw)
            stats['reads'] += 1
            text = raw.decode('utf-8')
            stats['parse_calls'] += 1
            stats['records'] += 1
            entries.append({
                'record': decode_record(text),
                'frame': {'log': 'ledger', 'offset': position,
                          'length': len(raw),
                          'digest': digest_text(text)},
            })
            chain = _chain(chain, text)
            position += len(raw)
    stats['chain'] = chain
    return entries, stats


def read_entries(path, checkpoint=None):
    """Read journal entries from ``checkpoint`` and count real work."""
    checkpoint = checkpoint or {}
    start = int(checkpoint.get('bytes', 0))
    chain = checkpoint.get('chain', _EMPTY_CHAIN)
    count = int(checkpoint.get('records', 0))
    size = os.path.getsize(path) if os.path.exists(path) else 0
    if size < start:
        raise ValueError('journal is shorter than its checkpoint')
    data = b''
    reads = 0
    if size > start:
        with open(path, 'rb') as handle:
            handle.seek(start)
            data = handle.read()
        reads = 1
    entries = []
    position = start
    parse_calls = 0
    for raw in _lines(data):
        text = raw.decode('utf-8')
        record = decode_record(text)
        parse_calls += 1
        entries.append({
            'record': record,
            'frame': {
                'log': 'ledger',
                'offset': position,
                'length': len(raw) + 1,
                'digest': digest_text(text),
            },
        })
        chain = _chain(chain, text)
        count += 1
        position += len(raw) + 1
    return entries, {'bytes': position, 'chain': chain, 'records': count}, {
        'bytes_read': len(data),
        'reads': reads,
        'parse_calls': parse_calls,
        'records': len(entries),
    }


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------

def _letter_id(value):
    if isinstance(value, (bytes, bytearray)):
        return value.decode('utf-8')
    return str(value)


class Dispatch(object):
    """Deterministic assignment of one letter to one station and original.

    Every machine computes the same plan from the same inputs.  Candidate
    stations and candidate originals remain in the plan in digest order, so
    an alternative reading can always be traced to its exact source text.
    """

    def __init__(self, stations):
        stations = sorted(stations)
        if not stations:
            raise ValueError('at least one station is required')
        self.stations = stations

    def station_for(self, letter):
        index = int(digest_text(_letter_id(letter))[:8], 16) % len(self.stations)
        return self.stations[index], index

    def plan(self, letter, originals, stations=None):
        letter = _letter_id(letter)
        if not originals:
            raise ValueError('at least one original is required')
        candidates = sorted(stations or self.stations)
        station, station_index = self.station_for(letter)
        if station not in candidates:
            station_index %= len(candidates)
            station = candidates[station_index]
        indexed = sorted(
            ((digest_text(text), index, text)
             for index, text in enumerate(originals)),
            key=lambda item: (item[0], item[1]))
        chosen_digest, _, chosen = indexed[0]
        return {
            'station': station,
            'station-candidates': candidates,
            'station-trail': (candidates[station_index:]
                              + candidates[:station_index]),
            'original-digest': chosen_digest,
            'original-trail': [item[0] for item in indexed],
            'original': chosen,
            'alternatives': [] if len(indexed) == 1 else [
                {'digest': digest, 'text': text}
                for digest, _, text in indexed[1:]
            ],
        }


def _plan_min(plan):
    """Reduce a plan to the facts reconciliation needs."""
    if 'digest' in plan:
        return {
            'digest': plan['digest'],
            'station': plan['station'],
            'original-digest': plan['original-digest'],
            'original': plan.get('original'),
            'original-trail': list(plan.get('original-trail', [])),
        }
    return {
        'digest': digest_text(canonical(plan)),
        'station': plan['station'],
        'original-digest': plan['original-digest'],
        'original-trail': list(plan.get('original-trail', [])),
        'station-trail': list(plan.get('station-trail', [])),
    }


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class ConflictError(ValueError):
    """Records that cannot be published without contradicting each other."""

    def __init__(self, conflicts):
        self.conflicts = conflicts
        super(ConflictError, self).__init__(
            'contradictory records: {}'.format(
                ', '.join(sorted(conflicts))))

    @property
    def withheld(self):
        return sorted(self.conflicts)


class DispatchError(ValueError):
    """A ledger operation cannot be performed for the requested station."""


class RecordError(ValueError):
    """A ledger operation is not acceptable in the current state."""


# ---------------------------------------------------------------------------
# One compact ledger state
# ---------------------------------------------------------------------------

class Reconciled(object):
    """Verified view of the ledger."""

    def __init__(self, cases, conflicts, provenance):
        self.cases = cases
        self.conflicts = conflicts
        self.provenance = provenance

    @property
    def values(self):
        return {letter: case['value'] for letter, case in self.cases.items()
                if case.get('value') is not None}

    @property
    def rejections(self):
        return {letter: case['rejection'] for letter, case in self.cases.items()
                if case.get('rejection') is not None}

    @property
    def issued(self):
        return {letter: case['issued'] for letter, case in self.cases.items()
                if case.get('issued') is not None}

    @property
    def pending(self):
        return {letter: case.get('pending', [])
                for letter, case in self.cases.items()
                if case.get('pending')}


    @property
    def ok(self):
        return not self.conflicts

    def publish(self, strict=True):
        if strict and self.conflicts:
            raise ConflictError({letter: conflict['reasons']
                                 for letter, conflict in self.conflicts.items()})
        return {
            'values': self.values,
            'rejections': self.rejections,
            'issued': self.issued,
            'pending': self.pending,
        }

    def fingerprint(self):
        return digest_text(canonical({
            'values': {letter: dumps(value) for letter, value
                       in sorted(self.values.items())},
            'rejections': self.rejections,
            'issued': {letter: {key: dumps(value) if key == 'value' else value
                                for key, value in record.items()}
                       for letter, record in sorted(self.issued.items())},
            'pending': self.pending,
            'conflicts': {letter: conflict['reasons']
                          for letter, conflict in sorted(self.conflicts.items())},
        }))


class Case(object):
    """Incremental per-letter fold of the evidence records."""

    __slots__ = ('letter', 'plan', 'plan_digest', 'reads', 'receipts',
                 'signatures', 'corrections')

    def __init__(self, letter):
        self.letter = letter
        self.plan = None
        self.plan_digest = None
        self.reads = []
        self.receipts = []
        self.signatures = []
        self.corrections = []


    def accepted_value(self):
        accepted = [read for read in self.reads
                    if read.get('status') == 'accepted'
                    and 'value' in read
                    and read.get('station') == (self.plan or {}).get('station')
                    and read.get('original-digest') ==
                    (self.plan or {}).get('original-digest')]
        return accepted[-1]['value'] if accepted else None

    def has_receipt(self, receipt_id):
        return any(receipt['receipt'] == receipt_id
                   for receipt in self.receipts)

    def merge_case(self, record, station):
        plan = record.get('plan')
        if plan:
            self.plan = {
                'digest': plan['digest'],
                'station': plan['station'],
                'original-digest': plan['original-digest'],
            }
            self.plan_digest = plan['digest']
        status = record.get('status')
        evidence = {
            'seq': record.get('seq', 0),
            'station': station,
            'status': status,
            'original-digest': (plan or {}).get('original-digest'),
        }
        if status == 'accepted':
            evidence['value'] = record.get('value')
        else:
            evidence['position'] = record.get('position')
            evidence['reason'] = record.get('reason')
        self.reads.append(evidence)

    def merge_receipt(self, record):
        self.receipts.append({
            'seq': record.get('seq', 0),
            'station': record.get('station'),
            'receipt': record.get('receipt'),
        })

    def merge_signature(self, record, corrected):
        if corrected:
            self.corrections.append({
                'seq': record.get('seq', 0),
                'station': record.get('station'),
                'corrected': record.get('value'),
                'receipt': record.get('receipt'),
            })
        else:
            self.signatures.append({
                'seq': record.get('seq', 0),
                'station': record.get('station'),
                'receipt': record.get('receipt'),
                'value': record.get('value'),
            })

    def reconcile(self):
        if self.plan is None:
            return None, ['no dispatch'], self.evidence()
        plan = self.plan
        if self.plan_digest is None:
            return None, ['unknown dispatch plan'], self.evidence()
        station = plan['station']
        original = plan['original-digest']
        reasons = []

        reads = sorted(self.reads, key=lambda item: item['seq'])
        accepted = [read for read in reads
                    if read['station'] == station
                    and read.get('original-digest') == original
                    and read['status'] == 'accepted'
                    and 'value' in read]
        rejected = [read for read in reads
                    if read['station'] == station
                    and read.get('original-digest') == original
                    and read['status'] == 'rejected']
        foreign = [read for read in reads
                   if read['station'] != station
                   or read.get('original-digest') != original]
        if foreign:
            reasons.append('read at another station or original')

        values = {dumps(read['value']) for read in accepted}
        if len(values) > 1:
            reasons.append('successful reads disagree')
        value = accepted[-1]['value'] if accepted and len(values) <= 1 else None
        rejection = None
        if value is None and rejected:
            best = rejected[-1]
            rejection = {
                'position': best.get('position'),
                'reason': best.get('reason'),
                'station': best.get('station'),
                'original-digest': best.get('original-digest'),
            }

        receipts = sorted(self.receipts, key=lambda item: item['seq'])
        valid_receipts = {receipt['receipt'] for receipt in receipts
                          if receipt['station'] == station}
        if any(receipt['station'] != station for receipt in receipts):
            reasons.append('receipt at another station')

        signatures = sorted(self.signatures, key=lambda item: item['seq'])
        valid = []
        for signature in signatures:
            if signature['station'] != station:
                reasons.append('signature at another station')
            elif value is None:
                reasons.append('signature without successful read')
            elif signature['receipt'] not in valid_receipts:
                reasons.append('signature without its receipt')
            elif dumps(signature['value']) != dumps(value):
                reasons.append('signature contradicts the read')
            else:
                valid.append(signature)

        corrections = sorted(self.corrections, key=lambda item: item['seq'])
        correction = None
        for candidate in corrections:
            if candidate['station'] != station:
                reasons.append('correction at another station')
            elif candidate['receipt'] not in valid_receipts:
                reasons.append('correction without its receipt')
            else:
                correction = candidate

        issued = None
        if correction is not None:
            value = correction['corrected']
            issued = {
                'station': station,
                'receipt': correction['receipt'],
                'value': value,
                'corrected': True,
            }
        elif len({dumps(signature['value']) for signature in valid}) > 1:
            reasons.append('contradictory signatures')
        elif valid:
            issued = {
                'station': valid[-1]['station'],
                'receipt': valid[-1]['receipt'],
                'value': valid[-1]['value'],
                'corrected': False,
            }

        case = {
            'value': value,
            'rejection': rejection if value is None else None,
            'issued': issued,
            'pending': [] if accepted or rejected else ['no accepted read'],
            'plan': plan,
            'evidence': self.evidence(),
        }
        if reasons:
            case = None
        return case, reasons, self.evidence()

    def evidence(self):
        entries = set()
        for read in self.reads:
            entries.add((read['seq'], 'read'))
        for receipt in self.receipts:
            entries.add((receipt['seq'], 'receipt'))
        for signature in self.signatures:
            entries.add((signature['seq'], 'signature'))
        for correction in self.corrections:
            entries.add((correction['seq'], 'correction'))
        return [{'seq': seq, 'kind': kind}
                for seq, kind in sorted(entries)]


# ---------------------------------------------------------------------------
# Intake ledger
# ---------------------------------------------------------------------------

def _parse_original(text):
    try:
        return loads(text), None, None
    except Exception as error:  # an unreadable original is a rejection
        return None, error, _error_position(error, text)


def _error_position(error, text):
    message = str(error)
    match = re.search(r'lexpos\s+(\d+)', message)
    if match:
        return int(match.group(1))
    args = getattr(error, 'args', ())
    if args:
        first = args[0]
        if hasattr(first, 'lexpos'):
            return first.lexpos
        if isinstance(first, dict) and 'lexpos' in first:
            return first['lexpos']
    if message == 'EOF Reached':
        return len(text)
    return 0


_EMPTY_CHECKPOINT = {'bytes': 0, 'chain': _EMPTY_CHAIN, 'records': 0}


def _replay_environment(module_root):
    environment = dict(os.environ)
    path = environment.get('PYTHONPATH')
    environment['PYTHONPATH'] = (
        module_root if not path else module_root + os.pathsep + path)
    return environment


def _replay_worker(path, output_path):
    """Replay a journal in a fresh process and write the conclusion."""
    try:
        stats = {'bytes_read': 0, 'reads': 0, 'parse_calls': 0, 'records': 0}
        entries = iter_entries(path, stats)
        rebuilt = Ledger.__new__(Ledger)
        rebuilt.directory = os.path.dirname(path)
        rebuilt.stations = []
        rebuilt.dispatch = None
        rebuilt.sync = False
        rebuilt._lock = threading.Lock()
        rebuilt.cases = {}
        rebuilt.plans = {}
        rebuilt.slot_updates = {}
        rebuilt._pending_plans = {}
        rebuilt._reconciled = None
        rebuilt.journal_size_marker = None
        rebuilt.seq = 0
        rebuilt._ingest(entries)
        view = rebuilt.reconcile()
        with open(output_path, 'wb') as handle:
            pickle.dump({
                'fingerprint': view.fingerprint(),
                'values': {letter: canonical(value) for letter, value
                           in view.values.items()},
                'rejections': view.rejections,
                'issued': {letter: {key: (str(item) if key == 'value' else item)
                                    for key, item in record.items()}
                           for letter, record in view.issued.items()},
                'conflicts': view.conflicts,
                'stats': stats,
            }, handle, protocol=pickle.HIGHEST_PROTOCOL)
        return 0
    except Exception as error:
        with open(output_path, 'wb') as handle:
            pickle.dump({'error': repr(error)}, handle)
        raise


def _encode_plan(plan):
    return (plan['digest'], plan['station'], plan['original-digest'],
            plan.get('original'), plan.get('original-trail'))


def _decode_plan(data):
    return {'digest': data[0], 'station': data[1],
            'original-digest': data[2],
            'original': data[3],
            'original-trail': data[4] or []}


def _encode_slots(slot_updates):
    return {station: [(seq, slot) for seq, slot in updates]
            for station, updates in slot_updates.items()}


def _encode_case(case):
    # The journal remains the source of truth for values.  The cache keeps
    # only the facts needed to resume a fold cheaply.
    return (
        _encode_plan(case.plan) if case.plan else None,
        [(item['seq'], item['station'], item['status'],
          item['original-digest'],
          item.get('position'), item.get('reason'))
         for item in case.reads],
        case.reads[-1]['value']
        if case.reads and 'value' in case.reads[-1] else None,
        [(item['seq'], item['station'], item['receipt'])
         for item in case.receipts],
        [(item['seq'], item['station'], item['receipt'],
          item.get('value'))
         for item in case.signatures],
        [(item['seq'], item['station'], item['receipt'],
          item.get('corrected'))
         for item in case.corrections],
    )


def _decode_case(letter, data):
    plan, reads, last_value, receipts, signatures, corrections = data
    case = Case(letter)
    case.plan = _decode_plan(plan) if plan else None
    case.plan_digest = case.plan['digest'] if case.plan else None
    decoded = []
    for seq, station, status, original_digest, position, reason in reads:
        decoded.append({'seq': seq, 'station': station, 'status': status,
                        'original-digest': original_digest,
                        'position': position, 'reason': reason})
    if decoded and last_value is not None:
        decoded[-1]['value'] = last_value
    case.reads = decoded
    case.receipts = [
        {'seq': seq, 'station': station, 'receipt': receipt}
        for seq, station, receipt in receipts]
    case.signatures = [
        {'seq': seq, 'station': station, 'receipt': receipt,
         'value': value}
        for seq, station, receipt, value in signatures]
    case.corrections = [
        {'seq': seq, 'station': station, 'receipt': receipt,
         'corrected': value}
        for seq, station, receipt, value in corrections]
    return case


class Ledger(object):
    """A journal-backed intake ledger for one dispatch.

    Each letter is folded into one :class:`Case`.  Appends are serialized;
    parsing happens outside the lock so independent callers can read in
    parallel.  ``full_replay`` rebuilds every case from the journal;
    ``feed`` folds only records after a given byte offset, which is what a
    restart after a checkpoint needs.
    """

    def __init__(self, directory, stations, checkpoint=None, sync=False):
        self.directory = directory
        self.stations = sorted(stations)
        self.dispatch = Dispatch(self.stations)
        self.sync = sync
        self._lock = threading.Lock()
        journal_checkpoint = (checkpoint or {}).get('journal')
        self.journal = Journal(directory, 'ledger',
                               checkpoint=journal_checkpoint, sync=sync)
        self.cases = {}
        self.plans = {}
        self.slot_updates = {}
        self._pending_plans = {}
        self._reconciled = None
        self.journal_size_marker = None
        self._fed_to = None
        self.seq = 0
        self.resume_stats = {'bytes_read': 0, 'reads': 0,
                             'parse_calls': 0, 'records': 0}
        if checkpoint:
            self._restore(checkpoint)
            # A checkpoint already folded the committed prefix.  Stop the
            # journal at that offset; the caller decides whether to feed
            # the post-checkpoint tail.
            self._fed_to = int(journal_checkpoint['bytes'])
        else:
            entries, adopted, self.resume_stats = read_entries(
                self.journal.path, _EMPTY_CHECKPOINT)
            self.journal.adopt(adopted)
            self._ingest(entries)
            self._fed_to = self.journal.size
        self.journal_size_marker = None

    # -- fold ------------------------------------------------------------

    def _ingest(self, entries):
        for entry in entries:
            record = entry['record']
            frame = entry['frame']
            seq = int(record.get('seq', 0))
            if seq > self.seq:
                self.seq = seq
            kind = record.get('kind')
            if kind in ('state', 'clear'):
                self.slot_updates.setdefault(record['station'], []).append(
                    (seq, record['slot']))
                continue
            letter = record.get('letter')
            if letter is None:
                continue
            case = self.cases.setdefault(letter, Case(letter))
            plan = record.get('plan')
            if plan:
                reduced = {'digest': plan['digest'],
                           'station': plan['station'],
                           'original-digest': plan['original-digest'],
                           'original': plan.get('original'),
                           'original-trail': plan.get('original-trail', [])}
                self.plans[letter] = reduced
                case.plan = reduced
                case.plan_digest = reduced['digest']
            if kind in ('accept', 'rejection'):
                case.merge_case(record, record['station'])
                continue
            if kind == 'receipt':
                case.merge_receipt(record)
            elif kind == 'signature':
                case.merge_signature(record, corrected=False)
            elif kind == 'correction':
                case.merge_signature(record, corrected=True)
            if record.get('slot'):
                self.slot_updates.setdefault(record.get('station'), []).append(
                    (seq, record['slot']))

    # -- resume ----------------------------------------------------------

    def feed(self, offset):
        """Fold only records appended after ``offset`` into the current state.

        Used with a checkpoint that carries the journal position: the caller
        either reloads a saved cache or keeps the state live, and then feeds
        the tail.  Records before ``offset`` are never re-read or re-parsed.
        """
        self.journal.flush()
        entries, stats = _entries_from(self.journal.path, offset,
                                        self.journal.chain or _EMPTY_CHAIN)
        start = self._fed_to
        if start is not None and offset < start:
            # Already folded up to this point; nothing new to read.
            return {'bytes_read': 0, 'reads': 0,
                    'parse_calls': 0, 'records': 0}
        self._fed_to = offset + stats['bytes_read']
        self.journal.bytes = offset + stats['bytes_read']
        self.journal.chain = stats['chain']
        self.journal.records = self.journal.records + stats['records']
        self.last_feed = stats
        self._ingest(entries)
        self.journal_size_marker = None
        self._reconciled = None
        return stats

    # -- checkpoint ------------------------------------------------------

    def _restore(self, checkpoint):
        self.plans = {letter: _decode_plan(plan) for letter, plan in
                      checkpoint.get('plans', {}).items()}
        self.slot_updates = {
            station: list(updates) for station, updates in
            checkpoint.get('slot_updates', {}).items()}
        self.seq = int(checkpoint.get('seq', 0))
        self.cases = {}
        for letter, data in checkpoint.get('cases', {}).items():
            case = _decode_case(letter, data)
            case.plan = self.plans.get(letter)
            case.plan_digest = case.plan['digest'] if case.plan else None
            self.cases[letter] = case

    def checkpoint(self, path):
        """Persist a signed, streamed resume cache plus the journal offset.

        The cache is written one case at a time, so peak memory is one case
        rather than the whole fold.  The journal remains the source of truth
        for values; the cache stores fold facts and every plan (including the
        original text needed to continue reading after a restart).
        """
        self.journal.flush(sync=True)
        fingerprint = self.reconcile().fingerprint()
        temp = path + '.body'
        with open(temp, 'wb') as body:
            body.write(struct.pack('<Q', len(self.cases)))
            for letter in sorted(self.cases):
                plan = self.plans.get(letter)
                pickle.dump((letter, _encode_case(self.cases[letter]),
                             _encode_plan(plan) if plan else None),
                            body, protocol=pickle.HIGHEST_PROTOCOL)
            pickle.dump({
                'journal': self.journal.checkpoint_value(),
                'seq': self.seq,
                'fingerprint': fingerprint,
                'slot_updates': _encode_slots(self.slot_updates),
            }, body, protocol=pickle.HIGHEST_PROTOCOL)
            body.flush()
            os.fsync(body.fileno())
        digest = _file_digest(temp)
        final = path + '.tmp'
        with open(final, 'wb') as handle, open(temp, 'rb') as source:
            handle.write(('EDN-INTAKE-CHECKPOINT2 ' + digest + '\n').encode('ascii'))
            while True:
                chunk = source.read(1 << 20)
                if not chunk:
                    break
                handle.write(chunk)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(final, path)
        os.remove(temp)
        size = os.path.getsize(path)
        return {'path': path, 'journal_bytes': self.journal.size,
                'checkpoint_bytes': size, 'digest': digest,
                'fingerprint': fingerprint}

    @staticmethod
    def load_checkpoint(path):
        with open(path, 'rb') as handle:
            first = handle.readline().decode('ascii').strip()
        kind, _, expected = first.partition(' ')
        if kind == 'EDN-INTAKE-CHECKPOINT2':
            if _file_digest_body(path) != expected:
                raise ValueError('checkpoint digest mismatch')
            return _load_stream_checkpoint(path)
        if kind == 'EDN-INTAKE-CHECKPOINT':
            with open(path, 'rb') as handle:
                body = handle.read()
            if hashlib.sha256(body).hexdigest() != expected:
                raise ValueError('checkpoint digest mismatch')
            return pickle.loads(zlib.decompress(body))
        raise ValueError('not a checkpoint file')

    @classmethod
    def resume(cls, directory, stations, checkpoint_path, sync=False):
        """Reopen a checkpointed ledger and fold its post-checkpoint tail."""
        checkpoint = cls.load_checkpoint(checkpoint_path)
        ledger = cls(directory, stations, checkpoint=checkpoint, sync=sync)
        ledger.feed(int(checkpoint['journal']['bytes']))
        return ledger

    def catch_up(self, checkpoint=None):
        """Resume from a checkpoint and read only the journal bytes after it."""
        if checkpoint is None:
            return self.reconcile(), self.resume_stats
        resumed = Ledger(self.directory, self.stations,
                         checkpoint=checkpoint, sync=False)
        try:
            start = int(checkpoint['journal']['bytes'])
            stats = resumed.feed(start)
            return resumed.reconcile(), stats
        finally:
            resumed.close()

    def full_replay_in_process(self):
        """Independent full replay via a separate process.

        The child imports the package from the source root and reads the
        journal itself; it does not inherit this process's folded state.
        Pending appends are flushed first so the child sees every committed
        record.
        """
        import subprocess
        import sys
        self.journal.flush()
        directory = tempfile.mkdtemp(prefix='edn-replay-')
        target = os.path.join(directory, 'result.pkl')
        module_root = os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)))
        process = subprocess.Popen(
            [sys.executable, os.path.join(module_root, 'verify_replay.py'),
             self.journal.path, target],
            cwd=module_root, env=_replay_environment(module_root),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        _, stderr = process.communicate()
        if process.returncode != 0:
            raise RuntimeError(
                'independent replay failed: {}'.format(
                    stderr.decode('utf-8', 'replace')[-2000:]))
        with open(target, 'rb') as handle:
            payload = pickle.load(handle)
        shutil.rmtree(directory)
        return payload

    def full_replay(self):
        """Rebuild every case from every committed line, ignoring caches."""
        self.journal.flush()
        stats = {'bytes_read': 0, 'reads': 0, 'parse_calls': 0, 'records': 0}
        entries = iter_entries(self.journal.path, stats)
        rebuilt = Ledger.__new__(Ledger)
        rebuilt.directory = self.directory
        rebuilt.stations = self.stations
        rebuilt.dispatch = self.dispatch
        rebuilt.sync = False
        rebuilt._lock = threading.Lock()
        rebuilt.cases = {}
        rebuilt.plans = {}
        rebuilt.slot_updates = {}
        rebuilt._pending_plans = {}
        rebuilt._reconciled = None
        rebuilt.journal_size_marker = None
        rebuilt.seq = 0
        rebuilt._ingest(entries)
        rebuilt.journal_size_marker = os.path.getsize(self.journal.path)
        return rebuilt.reconcile(), stats

    def replay(self):
        return self.full_replay()

    # -- append ----------------------------------------------------------

    def _append(self, record):
        with self._lock:
            seq = self.seq + 1
            record['seq'] = seq
            frame = self.journal.append(record)
            self.seq = seq
            self._reconciled = None
            self._ingest([{'record': record, 'frame': frame}])
            return record

    def declare(self, station, precision=None, rounding=None,
                flags=(), replay=()):
        if station not in self.stations:
            raise DispatchError('unknown station {!r}'.format(station))
        slot = DecimalSlot(station, precision=precision, rounding=rounding,
                           flags=flags, replay=replay)
        self._append({'kind': 'state', 'station': station,
                      'slot': slot.snapshot()})
        return slot

    def clear(self, station, slot=None):
        if station not in self.stations:
            raise DispatchError('unknown station {!r}'.format(station))
        if slot is None:
            slot = self.slot(station)
        slot.clear()
        self._append({'kind': 'clear', 'station': station,
                      'slot': slot.snapshot()})
        return slot

    def slot(self, station):
        updates = self.slot_updates.get(station)
        if not updates:
            context = decimal.getcontext()
            return DecimalSlot(station, precision=context.prec,
                               rounding=context.rounding)
        latest = sorted(updates, key=lambda item: item[0])[-1][1]
        replay = set()
        for _, slot in updates:
            replay.update(slot.get('flags', ()))
            replay.update(slot.get('replay', ()))
        snapshot = dict(latest, replay=sorted(replay))
        return DecimalSlot.from_snapshot(snapshot)

    # -- dispatch --------------------------------------------------------

    def plan(self, letter, originals):
        """Compute one feasible dispatch without writing a redundant record.

        The plan travels on the first evidence record for the letter, so the
        journal holds one line per event rather than a separate dispatch line
        plus its first event.
        """
        letter = _letter_id(letter)
        plan = self.dispatch.plan(letter, originals)
        self._pending_plans[letter] = plan
        return plan

    def read(self, letter, slot, original=None, originals=None,
             observed_flags=()):
        """Read the dispatched original; parsing happens outside the lock."""
        letter = _letter_id(letter)
        if slot.station not in self.stations:
            raise DispatchError('unknown station {!r}'.format(slot.station))
        if original is not None:
            originals = [original]
        if originals is None:
            plan = self._pending_plans.get(letter) or self._load_plan(letter)
            if plan is None:
                raise RecordError('letter {!r} has no dispatch'.format(letter))
        else:
            plan = self.dispatch.plan(letter, originals)
        if slot.station != plan['station']:
            raise DispatchError(
                'letter {!r} belongs to station {!r}'.format(
                    letter, plan['station']))
        text = plan['original']
        value, error, position = _parse_original(text)
        if observed_flags:
            slot.observe(observed_flags)
        record = {
            'kind': 'rejection' if error is not None else 'accept',
            'letter': letter,
            'station': slot.station,
            'plan': self._plan_record(plan),
        }
        if slot.flags or slot.replay:
            record['slot'] = slot.snapshot()
        if error is not None:
            record['status'] = 'rejected'
            record['position'] = position
            record['reason'] = str(error)
        else:
            record['status'] = 'accepted'
            record['value'] = value
        return self._append(record)

    def _plan_record(self, plan):
        if 'digest' in plan:
            return {key: plan.get(key) for key in (
                'digest', 'station', 'original-digest',
                'original', 'original-trail')}
        return {
            'digest': digest_text(canonical(plan)),
            'station': plan['station'],
            'original-digest': plan['original-digest'],
            'original': plan.get('original'),
            'original-trail': plan['original-trail'],
        }

    def _load_plan(self, letter):
        return self.plans.get(letter)

    def receipt(self, letter, receipt_id, slot, observed_flags=()):
        letter = _letter_id(letter)
        plan = self._pending_plans.get(letter) or self._load_plan(letter)
        if plan is None:
            raise RecordError('letter {!r} has no dispatch'.format(letter))
        if slot.station != plan['station']:
            raise DispatchError(
                'letter {!r} belongs to station {!r}'.format(
                    letter, plan['station']))
        if observed_flags:
            slot.observe(observed_flags)
        record = {
            'kind': 'receipt',
            'letter': letter,
            'station': slot.station,
            'receipt': str(receipt_id),
        }
        if letter not in self.plans:
            record['plan'] = self._plan_record(plan)
        if slot.flags or slot.replay:
            record['slot'] = slot.snapshot()
        return self._append(record)

    def issue(self, letter, receipt_id, slot):
        letter = _letter_id(letter)
        case = self._case(letter)
        plan = case.plan or {}
        if slot.station != plan.get('station'):
            raise DispatchError(
                'letter {!r} belongs to station {!r}'.format(
                    letter, plan.get('station')))
        value = case.accepted_value()
        if value is None:
            raise RecordError(
                'letter {!r} has no successful read'.format(letter))
        if not case.has_receipt(receipt_id):
            raise RecordError(
                'receipt {!r} is not on file for {!r}'.format(
                    receipt_id, letter))
        return self._append({
            'kind': 'signature',
            'letter': letter,
            'station': slot.station,
            'receipt': str(receipt_id),
            'value': value,
            'slot': slot.snapshot(),
        })

    def correct(self, letter, receipt_id, slot, value):
        letter = _letter_id(letter)
        case = self._case(letter)
        plan = case.plan or {}
        if slot.station != plan.get('station'):
            raise DispatchError(
                'letter {!r} belongs to station {!r}'.format(
                    letter, plan.get('station')))
        if case.accepted_value() is None:
            raise RecordError(
                'letter {!r} has no successful read'.format(letter))
        if not case.has_receipt(receipt_id):
            raise RecordError(
                'receipt {!r} is not on file for {!r}'.format(
                    receipt_id, letter))
        return self._append({
            'kind': 'correction',
            'letter': letter,
            'station': slot.station,
            'receipt': str(receipt_id),
            'value': value,
            'slot': slot.snapshot(),
        })

    def _case(self, letter):
        case = self.cases.get(letter)
        if case is None:
            raise RecordError('letter {!r} has no dispatch'.format(letter))
        return case

    # -- read side -------------------------------------------------------

    def reconcile(self):
        marker = (self.seq, getattr(self, 'journal_size_marker', None))
        cached = self.__dict__.get('_reconciled')
        if cached is not None and cached[0] == marker:
            return cached[1]
        cases = {}
        conflicts = {}
        for letter, case in self.cases.items():
            result, reasons, evidence = case.reconcile()
            if result is None:
                conflicts[letter] = {'reasons': reasons, 'evidence': evidence}
                continue
            cases[letter] = result
        result = Reconciled(cases, conflicts, {})
        self._reconciled = (marker, result)
        return result

    def provenance(self, letter):
        """Read the exact committed lines that mention ``letter``."""
        letter = _letter_id(letter)
        case = self.cases.get(letter)
        lines = []
        if case is None:
            return lines
        with open(self.journal.path, 'rb') as handle:
            for raw in handle:
                text = raw.decode('utf-8')
                record = decode_record(text)
                if record.get('letter') == letter:
                    lines.append(record)
        return lines

    def close(self):
        self.journal.close()
