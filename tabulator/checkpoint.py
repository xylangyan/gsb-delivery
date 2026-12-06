# -*- coding: utf-8 -*-
from __future__ import division
from __future__ import print_function
from __future__ import absolute_import
from __future__ import unicode_literals

import csv
from . import exceptions


# Module API

class Checkpoint(object):
    """Forward-only reading position for a single CSV submission.

    The checkpoint keeps everything needed to resume a stream that can only be
    read forward:

    * the dialect that was trusted from the sniffing material;
    * the physical line number of the next line that has never been read;
    * the physical lines of the record whose beginning was seen but which is
      not complete yet, so it is neither skipped nor re-read;
    * every logical record already parsed, each mapped to the physical lines
      it occupies in the original text.

    Records move through three states:

    * ``header`` - one of the leading logical records used as the form header;
    * ``seen``  - only the beginning was read, the quoted field is still open;
    * ``ready`` - the record is complete but has not been handed to the auditor;
    * ``signed`` - the record was handed out and confirmed by the auditor.

    Public data-entry numbers start at 1 and skip the header records, so the
    first actual data row is always entry ``1`` regardless of the header size.

    """

    def __init__(self, sample_lines=None, dialect=None, next_physical_line=1,
                 header_rows=0):
        self.__dialect = dialect
        self.__next_physical_line = next_physical_line
        self.__header_rows = header_rows
        self.__pending = list(sample_lines or [])
        self.__records = {}
        self.__ready = []

    # Properties

    @property
    def dialect(self):
        return self.__dialect

    def set_dialect(self, dialect):
        """Trust the dialect inferred from the sniffing material.
        """
        self.__dialect = dialect

    @property
    def next_physical_line(self):
        """Physical line number of the first line never read from the source.
        """
        return self.__next_physical_line

    @property
    def pending_physical_lines(self):
        """Physical lines kept because their record is not complete yet.
        """
        return list(self.__pending)

    @property
    def record_count(self):
        """Number of logical records parsed so far (ready or signed).
        """
        return len(self.__records)

    # Reading

    def feed(self, physical_lines):
        """Register newly read physical lines as ``(number, text)`` pairs.
        """
        for number, text in physical_lines:
            self.__pending.append((number, text))
            if number >= self.__next_physical_line:
                self.__next_physical_line = number + 1

    def pull(self, stream, max_bytes=None):
        """Pull every currently available physical line from a text stream.

        Lines are numbered from :attr:`next_physical_line`, so a stream opened
        mid-submission keeps the original physical line numbering. No already
        consumed line is ever requested again.
        """
        lines = []
        total = 0
        while True:
            text = stream.readline()
            if text == '':
                break
            number = self.__next_physical_line
            lines.append((number, text))
            self.__next_physical_line += 1
            if isinstance(text, str):
                total += len(text.encode('utf-8'))
            else:
                total += len(text)
            if max_bytes and total >= max_bytes:
                break
        self.feed(lines)
        return lines

    def parse(self):
        """Parse every complete record, keeping the dangling one buffered.

        Complete records become ``ready`` (available to claim); the trailing
        record whose quoted field is still open stays ``seen`` only. Returns
        the number of newly ready records.

        """
        if self.__dialect is None:
            raise exceptions.DialectError(
                'No trusted CSV dialect: the sniffing sample was too short')

        complete, held = self.__split_pending()
        consumed = []

        def line_iter():
            for number, text in complete:
                consumed.append(number)
                yield text

        reader = csv.reader(line_iter(), dialect=self.__dialect)
        start = 0
        row_number = len(self.__records) + 1
        added = 0
        for row in reader:
            end = len(consumed)
            physical_lines = (consumed[start], consumed[end - 1])
            if row_number <= self.__header_rows:
                state = 'header'
            else:
                state = 'ready'
                self.__ready.append(row_number)
            self.__records[row_number] = {
                'row': list(row),
                'physicalLines': list(physical_lines),
                'state': state,
            }
            start = end
            row_number += 1
            added += 1

        self.__pending = held
        return added

    def has_ready(self):
        """Whether complete but unclaimed records are waiting.
        """
        return bool(self.__ready)

    def claim(self, limit=None):
        """Hand out up to ``limit`` ready records, marking them ``signed``.

        Returns ``(entry_number, row, physical_lines)`` tuples, where entry
        numbers count only data rows and start at 1. A claimed record is
        considered signed by the auditor.

        """
        claimed = []
        while self.__ready and (limit is None or len(claimed) < limit):
            record_number = self.__ready.pop(0)
            record = self.__records[record_number]
            record['state'] = 'signed'
            claimed.append((
                record_number - self.__header_rows,
                list(record['row']),
                tuple(record['physicalLines']),
            ))
        return claimed

    # Audit helpers

    @property
    def header_rows(self):
        """Number of leading logical records treated as the form header.
        """
        return self.__header_rows

    @property
    def headers(self):
        """Values of the header records (oldest first), if any.
        """
        return [
            list(self.__records[number]['row'])
            for number in sorted(self.__records)
            if self.__records[number]['state'] == 'header'
        ]

    def signed_records(self):
        """Data-entry numbers already handed out and confirmed.
        """
        return sorted(
            number - self.__header_rows
            for number, record in self.__records.items()
            if record['state'] == 'signed')

    def ready_records(self):
        """Data-entry numbers that are complete but not yet claimed.
        """
        return sorted(
            number - self.__header_rows
            for number, record in self.__records.items()
            if record['state'] == 'ready')

    def seen_record(self):
        """The record whose beginning was seen but which is not complete.

        Returns ``(entry_number, physical_lines)`` where ``entry_number`` is the
        data-entry number (headers excluded) and ``physical_lines`` is the list
        of concrete physical lines read so far, or ``None`` when every seen
        record is already complete.

        """
        if not self.__pending:
            return None
        entry_number = len(self.__records) + 1 - self.__header_rows
        return entry_number, [number for number, text in self.__pending]

    def physical_lines(self, entry_number):
        """Physical line range ``(first, last)`` of a data-entry number.
        """
        record_number = entry_number + self.__header_rows
        record = self.__records.get(record_number)
        if record is None or record['state'] == 'header':
            return None
        return tuple(record['physicalLines'])

    def to_dict(self):
        """JSON-serialisable snapshot of the whole reading position.
        """
        return {
            'version': 1,
            'headerRows': self.__header_rows,
            'dialect': _dialect_to_dict(self.__dialect),
            'nextPhysicalLine': self.__next_physical_line,
            'pending': [[number, text] for number, text in self.__pending],
            'ready': list(self.__ready),
            'records': {
                number: {
                    'row': record['row'],
                    'physicalLines': record['physicalLines'],
                    'state': record['state'],
                }
                for number, record in self.__records.items()
            },
        }

    @classmethod
    def from_dict(cls, data):
        checkpoint = cls(
            sample_lines=[
                (number, text) for number, text in data.get('pending', [])
            ],
            dialect=_dialect_from_dict(data.get('dialect')),
            next_physical_line=data.get('nextPhysicalLine', 1),
            header_rows=data.get('headerRows', 0),
        )
        checkpoint._Checkpoint__records = {
            int(number): {
                'row': record['row'],
                'physicalLines': list(record['physicalLines']),
                'state': record.get('state', 'signed'),
            }
            for number, record in data.get('records', {}).items()
        }
        checkpoint._Checkpoint__ready = list(data.get('ready', []))
        return checkpoint

    # Private

    def __split_pending(self):
        start = _dangling_start(
            [text for number, text in self.__pending],
            quotechar=self.__dialect.quotechar,
            escapechar=self.__dialect.escapechar,
            doublequote=self.__dialect.doublequote,
        )
        if start is None:
            return list(self.__pending), []
        return list(self.__pending[:start]), list(self.__pending[start:])


def _dangling_start(lines, quotechar, escapechar=None, doublequote=True):
    """Index of the physical line opening the still-unterminated record.
    """
    in_quote = False
    record_start = 0
    for index, line in enumerate(lines):
        if not in_quote:
            record_start = index
        position = 0
        while position < len(line):
            char = line[position]
            if escapechar is not None and char == escapechar:
                position += 2
                continue
            if char == quotechar:
                if (in_quote and doublequote and
                        position + 1 < len(line) and
                        line[position + 1] == quotechar):
                    position += 2
                    continue
                in_quote = not in_quote
            position += 1
    return record_start if in_quote else None


def _dialect_to_dict(dialect):
    if dialect is None:
        return None
    return {
        'delimiter': dialect.delimiter,
        'doublequote': dialect.doublequote,
        'escapechar': dialect.escapechar,
        'quotechar': dialect.quotechar,
        'quoting': dialect.quoting,
        'skipinitialspace': dialect.skipinitialspace,
        'lineterminator': dialect.lineterminator,
    }


def _dialect_from_dict(data):
    if data is None:
        return None

    class dialect(csv.excel):
        pass

    for name, value in data.items():
        setattr(dialect, name, value)
    return dialect
