# -*- coding: utf-8 -*-
from __future__ import division
from __future__ import print_function
from __future__ import absolute_import
from __future__ import unicode_literals

import csv

from ..parser import Parser
from ..checkpoint import Checkpoint
from .. import config
from .. import exceptions


# Module API

class ForwardCSVParser(Parser):
    """Forward-only CSV parser that can pause and resume a single stream.

    Unlike :class:`tabulator.parsers.csv.CSVParser`, this parser never seeks
    backwards: every physical line is read at most once. Material already read
    to guess the dialect is kept inside the :class:`Checkpoint`, so it is
    neither skipped as a non-official read nor re-read on resume.

    The dialect is guessed strictly. A sample with no trustworthy delimiter
    raises :class:`tabulator.exceptions.DialectError`, and a sample that two
    legal dialects turn into a different number of storage columns raises
    :class:`tabulator.exceptions.AmbiguousDialectError`.

    """

    options = [
        'delimiter',
        'doublequote',
        'escapechar',
        'quotechar',
        'quoting',
        'skipinitialspace',
        'lineterminator',
        'checkpoint',
        'snif_bytes',
        'reopened',
        'header_rows',
    ]

    def __init__(self, loader, force_parse=False, checkpoint=None,
                 snif_bytes=config.CSV_FORWARD_SNIF_BYTES, reopened=True,
                 header_rows=0, **options):
        self.__loader = loader
        self.__options = options
        self.__force_parse = force_parse
        self.__snif_bytes = snif_bytes
        self.__reopened = reopened
        self.__header_rows = header_rows
        self.__chars = None
        self.__encoding = None
        self.__dialect = None
        self.__checkpoint = checkpoint
        self.__extended_rows = None

    @property
    def closed(self):
        return self.__chars is None or self.__chars.closed

    def open(self, source, encoding=None):
        self.close()
        self.__chars = self.__loader.load(source, encoding=encoding)
        self.__encoding = getattr(self.__chars, 'encoding', encoding)
        if self.__encoding:
            self.__encoding.lower()

        # Resume an existing reading position without re-emitting anything
        if self.__checkpoint is not None:
            if self.__reopened:
                self.__fast_forward()
            self.__dialect = self.__checkpoint.dialect
        else:
            self.__checkpoint = Checkpoint(header_rows=self.__header_rows)
            self.__checkpoint.pull(self.__chars, max_bytes=self.__snif_bytes)
            self.__dialect = resolve_dialect(
                self.__checkpoint.pending_physical_lines, self.__options)
            self.__checkpoint.set_dialect(self.__dialect)

        # Make the header and every already complete record available without
        # waiting for the auditor to ask. On resume only the dangling record is
        # pending, so this is a no-op when nothing more can be completed.
        self.__checkpoint.parse()

        # One persistent iterator: Stream re-reads this property per row, so a
        # fresh generator here would silently drop already claimed rows.
        self.__extended_rows = self.__iter_extended_rows()

    def __fast_forward(self):
        """Skip physical lines already consumed on a freshly reopened source.

        Reading forward and discarding keeps the forward-only guarantee: the
        bytes pass through once more but are neither parsed nor handed out, and
        the checkpoint's buffered (dangling) record is not duplicated.

        """
        for _ in range(self.__checkpoint.next_physical_line - 1):
            if self.__chars.readline() == '':
                break

    def close(self):
        if not self.closed:
            self.__chars.close()

    def reset(self):
        message = 'A forward-only CSV stream cannot be reset'
        raise exceptions.TabulatorException(message)

    @property
    def encoding(self):
        return self.__encoding

    @property
    def dialect(self):
        if self.__dialect:
            dialect = {
                'delimiter': self.__dialect.delimiter,
                'doubleQuote': self.__dialect.doublequote,
                'lineTerminator': self.__dialect.lineterminator,
                'quoteChar': self.__dialect.quotechar,
                'skipInitialSpace': self.__dialect.skipinitialspace,
            }
            if self.__dialect.escapechar is not None:
                dialect['escapeChar'] = self.__dialect.escapechar
            return dialect

    @property
    def checkpoint(self):
        """Reading position, including signed/seen records and physical lines.
        """
        return self.__checkpoint

    def read_rows(self, limit=None):
        """Hand out complete rows available right now.

        Each row is a ``(entry_number, headers, row, physical_lines)`` tuple,
        where ``entry_number`` counts data rows (headers excluded) from 1 and
        ``physical_lines`` is the inclusive ``(first, last)`` range of physical
        lines the row occupies in the original text. Claimed rows become
        ``signed`` in the checkpoint. A record whose quoted field is still open
        stays buffered as "seen" only and is never returned. Reading stops as
        soon as ``limit`` rows are claimed or no further complete data is
        available, so the call never blocks on a still-growing stream.

        """
        result = []
        while limit is None or len(result) < limit:
            if not self.__checkpoint.has_ready():
                self.__checkpoint.pull(self.__chars)
                self.__checkpoint.parse()
                if not self.__checkpoint.has_ready():
                    break
            remaining = None if limit is None else limit - len(result)
            for entry_number, row, physical_lines in \
                    self.__checkpoint.claim(limit=remaining):
                result.append((entry_number, None, list(row), physical_lines))
        return result

    @property
    def extended_rows(self):
        return self.__extended_rows

    # Private

    def __iter_extended_rows(self):
        while True:
            batch = self.read_rows()
            if not batch:
                return
            for row_number, headers, row, physical_lines in batch:
                yield (row_number, headers, row)


def resolve_dialect(sample_lines, options):
    """Trust a single dialect from the sniffing material, or reject.

    ``sample_lines`` is a list of ``(physical_line_number, text)`` pairs kept
    from the forward-only read.

    """
    sample = ''.join(text for number, text in sample_lines)
    explicit_delimiter = options.get('delimiter')

    # An explicitly provided delimiter is trusted, mirroring the classic parser
    if explicit_delimiter:
        return _build_dialect(sample, explicit_delimiter, options)

    candidates = {}
    for delimiter in config.CSV_SNIFF_DELIMITERS:
        dialect = _sniff_one(sample, delimiter)
        if dialect is None:
            continue
        column_count = _column_count(sample, dialect)
        if column_count is not None:
            candidates[delimiter] = (dialect, column_count)

    if not candidates:
        message = ('No trustworthy CSV delimiter could be guessed from the '
                   'short sniffing sample; the submission is rejected')
        raise exceptions.DialectError(message)

    column_counts = set(
        column_count for dialect, column_count in candidates.values())
    if len(column_counts) > 1:
        summary = {
            delimiter: column_count
            for delimiter, (dialect, column_count) in candidates.items()
        }
        message = ('Several legal CSV dialects fit the sample but produce '
                   'different storage columns %r; held for verification'
                   % summary)
        raise exceptions.AmbiguousDialectError(message, candidates=summary)

    delimiter = sorted(candidates)[0]
    return candidates[delimiter][0]


def _sniff_one(sample, delimiter):
    try:
        dialect = csv.Sniffer().sniff(sample, delimiter)
    except csv.Error:
        return None
    if not dialect.escapechar:
        dialect.doublequote = True
    if getattr(dialect, 'quotechar', None) == '':
        setattr(dialect, 'quoting', csv.QUOTE_NONE)
    return dialect


def _build_dialect(sample, delimiter, options):
    dialect = _sniff_one(sample, delimiter)
    if dialect is None:
        class dialect(csv.excel):
            pass
        dialect.delimiter = delimiter
    for key, value in options.items():
        setattr(dialect, key, value)
    if getattr(dialect, 'quotechar', None) == '':
        setattr(dialect, 'quoting', csv.QUOTE_NONE)
    return dialect


def _column_count(sample, dialect):
    try:
        rows = list(csv.reader(sample.splitlines(), dialect=dialect))
    except csv.Error:
        return None
    for row in rows:
        if row:
            return len(row)
    return None
