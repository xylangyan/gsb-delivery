# -*- coding: utf-8 -*-
from __future__ import division
from __future__ import print_function
from __future__ import absolute_import
from __future__ import unicode_literals

from copy import copy

from . import config
from . import helpers
from .checkpoint import Checkpoint
from .parsers.forward_csv import ForwardCSVParser


# Module API

class ForwardStream(object):
    """Forward-only CSV stream for batched audit review.

    The stream can only move forward. An auditor opens it, claims the first few
    complete records, pauses (possibly closing the stream), and later resumes
    from the same logical point without any record being skipped or read twice
    as data. Material read while guessing the dialect is retained inside the
    checkpoint, so it is treated as ordinary reading position.

    Each logical row carries the inclusive physical line range it occupies in
    the original text, including rows whose quoted fields span several lines.

    """

    def __init__(self, source, encoding=config.DEFAULT_ENCODING,
                 snif_bytes=config.CSV_FORWARD_SNIF_BYTES, checkpoint=None,
                 header_rows=1, **options):
        self.__source = source
        self.__encoding = encoding
        self.__snif_bytes = snif_bytes
        self.__checkpoint = checkpoint
        self.__header_rows = header_rows
        self.__options = options
        self.__loader = None
        self.__parser = None

    def __enter__(self):
        if self.closed:
            self.open()
        return self

    def __exit__(self, type, value, traceback):
        if not self.closed:
            self.close()

    @property
    def closed(self):
        return not self.__parser or self.__parser.closed

    def open(self):
        scheme, _format = helpers.detect_scheme_and_format(self.__source)
        if scheme is None:
            scheme = config.DEFAULT_SCHEME
        loader_class = helpers.import_attribute(config.LOADERS[scheme])
        # No exploratory seek: the source is read strictly forward
        self.__loader = loader_class(bytes_sample_size=0)

        parser_options = helpers.extract_options(
            copy(self.__options), ForwardCSVParser.options)
        self.__parser = ForwardCSVParser(
            self.__loader,
            snif_bytes=self.__snif_bytes,
            checkpoint=self.__checkpoint,
            header_rows=self.__header_rows,
            **parser_options)
        self.__parser.open(self.__source, encoding=self.__encoding)
        return self

    def close(self):
        if self.__parser:
            self.__parser.close()

    @classmethod
    def resume(cls, source, snapshot, reopened=True, **kwargs):
        """Reopen a stream from a checkpoint snapshot.

        ``snapshot`` is either a :class:`Checkpoint` instance or the plain
        dictionary returned by :meth:`snapshot`. The reopened stream continues
        right after the records already signed, keeping the dangling record as
        "seen" only.

        Set ``reopened=False`` when ``source`` is the same, already positioned
        forward-only object from the previous shift: then not a single physical
        line is read again. With the default ``reopened=True`` a fresh source
        is fast-forwarded to the checkpoint by reading and discarding the old
        physical lines once.

        """
        checkpoint = snapshot
        if isinstance(snapshot, dict):
            checkpoint = Checkpoint.from_dict(snapshot)
        stream = cls(source, checkpoint=checkpoint, reopened=reopened,
                     **kwargs)
        return stream

    @property
    def checkpoint(self):
        return self.__parser.checkpoint

    @property
    def dialect(self):
        return self.__parser.dialect

    @property
    def headers(self):
        """Leading header record values (or an empty list if there is none).
        """
        headers = self.checkpoint.headers
        return headers[0] if headers else []

    @property
    def encoding(self):
        return self.__parser.encoding or 'no'

    def read_rows(self, limit=None):
        """Return currently complete data rows as
        ``(entry_number, row, physical_lines)`` tuples.

        ``entry_number`` counts data rows only (the leading header records are
        excluded) and starts at 1. ``physical_lines`` is the inclusive
        ``(first, last)`` physical line range the row occupies. A record whose
        quoted field is not closed yet is buffered as "seen" and is never
        returned. The call never blocks, so on a still-growing stream it
        returns whatever is complete.

        """
        rows = []
        for entry_number, headers, row, physical_lines in \
                self.__parser.read_rows(limit=limit):
            rows.append((entry_number, list(row), physical_lines))
        return rows

    def read(self, limit=None):
        """Return the values of currently complete data rows, without spans.
        """
        return [row for entry_number, row, physical_lines in
                self.read_rows(limit=limit)]

    def signed_records(self):
        """Data-entry numbers already handed out and confirmed.
        """
        return self.checkpoint.signed_records()

    def seen_record(self):
        """The record whose beginning was seen but which is not complete.

        Returns ``(entry_number, physical_lines)`` with the concrete physical
        lines read so far, or ``None`` when every seen record is complete.

        """
        return self.checkpoint.seen_record()

    def physical_lines(self, entry_number):
        """Physical line range ``(first, last)`` of a data-entry number.
        """
        return self.checkpoint.physical_lines(entry_number)

    def snapshot(self):
        """JSON-serialisable reading position for handing over the shift.
        """
        return self.checkpoint.to_dict()
