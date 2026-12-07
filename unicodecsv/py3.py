# -*- coding: utf-8 -*-
import csv
from csv import *

from unicodecsv.chunked import (
    ChunkDecodeError, ChunkError, ChunkedDictReader, ChunkedReader,
    ChunkedUnicodeReader, ChunkReader, DictChunkReader, RecordReceipt,
    ReceiptBatch, ResumeConflict, ResumeState, UnicodeChunkReader,
    UnicodeChunkedReader, ByteChunkDictReader, ByteChunkReader,
    chunked_dict_reader, chunked_reader)


class _UnicodeWriteWrapper(object):
    """Simple write() wrapper that converts unicode to bytes."""

    def __init__(self, binary, encoding, errors):
        self.binary = binary
        self.encoding = encoding
        self.errors = errors

    def write(self, string):
        return self.binary.write(string.encode(self.encoding, self.errors))


class UnicodeWriter(object):
    def __init__(self, f, dialect=csv.excel, encoding='utf-8', errors='strict',
                 *args, **kwds):
        if f is None:
            raise TypeError

        f = _UnicodeWriteWrapper(f, encoding=encoding, errors=errors)
        self.writer = csv.writer(f, dialect, *args, **kwds)

    def writerow(self, row):
        return self.writer.writerow(row)

    def writerows(self, rows):
        return self.writer.writerows(rows)

    @property
    def dialect(self):
        return self.writer.dialect


class UnicodeReader(object):
    def __init__(self, f=None, dialect=None, encoding='utf-8', errors='strict',
                 **kwds):
        chunked = kwds.pop('chunked', False)
        if chunked:
            start = kwds.pop('start', 0)
            volume_id = kwds.pop('volume_id', None)
            resume = kwds.pop('resume', None)
            for alias in ('state', 'resume_state', 'checkpoint'):
                if alias in kwds and resume is None:
                    resume = kwds.pop(alias)
                else:
                    kwds.pop(alias, None)
            byte_order = kwds.pop('byte_order', None)
            chunks = None if f is None else f
            self.reader = ChunkedUnicodeReader(
                chunks, dialect, encoding=encoding, errors=errors,
                start=start, volume_id=volume_id, resume=resume,
                byte_order=byte_order, **kwds)
            self._chunked = True
            return

        format_params = ['delimiter', 'doublequote', 'escapechar',
                     'lineterminator', 'quotechar', 'quoting',
                     'skipinitialspace']

        if dialect is None:
            if not any([kwd_name in format_params
                        for kwd_name in kwds.keys()]):
                dialect = csv.excel

        f = (bs.decode(encoding, errors=errors) for bs in f)
        self.reader = csv.reader(f, dialect, **kwds)
        self._chunked = False

    def __next__(self):
        return self.reader.__next__()

    def __iter__(self):
        return self

    def next(self):
        return self.__next__()

    def feed(self, chunk, offset=None):
        return self.reader.feed(chunk, offset)

    push = feed
    write = feed
    read_chunk = feed
    add_chunk = feed
    feed_chunk = feed
    push_chunk = feed
    write_chunk = feed

    def finish(self):
        return self.reader.finish()

    close = finish
    flush = finish
    read = finish

    def state(self, include_raw=True):
        return self.reader.state(include_raw=include_raw)

    resume_state = state
    checkpoint = state

    @property
    def receipts(self):
        return self.reader.receipts

    @property
    def records(self):
        return self.reader.records

    @property
    def position(self):
        return self.reader.position

    @property
    def suspended(self):
        return self.reader.suspended

    @property
    def suspend_reason(self):
        return self.reader.suspend_reason

    @property
    def signature_range(self):
        return self.reader.signature_range

    @property
    def pending_bytes(self):
        return self.reader.pending_bytes

    @property
    def header_receipt(self):
        return self.reader.header_receipt

    @property
    def committed(self):
        return self.reader.committed

    @property
    def dialect(self):
        return self.reader.dialect

    @property
    def line_num(self):
        return self.reader.line_num


writer = UnicodeWriter
reader = UnicodeReader


class DictWriter(csv.DictWriter):
    def __init__(self, csvfile, fieldnames, restval='',
                 extrasaction='raise', dialect='excel', encoding='utf-8',
                 errors='strict', *args, **kwds):
        super().__init__(csvfile, fieldnames, restval,
                         extrasaction, dialect, *args, **kwds)
        self.writer = UnicodeWriter(csvfile, dialect, encoding=encoding,
                                    errors=errors, *args, **kwds)
        self.encoding_errors = errors

    def writeheader(self):
        header = dict(zip(self.fieldnames, self.fieldnames))
        self.writerow(header)


class DictReader(csv.DictReader):
    def __init__(self, csvfile=None, fieldnames=None, restkey=None, restval=None,
                 dialect='excel', encoding='utf-8', errors='strict', *args,
                 **kwds):
        chunked = kwds.pop('chunked', False)
        if chunked:
            self.reader = ChunkedDictReader(
                csvfile, fieldnames=fieldnames, restkey=restkey,
                restval=restval, dialect=dialect, encoding=encoding,
                errors=errors, *args, **kwds)
            self._chunked = True
            self._fieldnames = self.reader.fieldnames
            self.restkey = restkey
            self.restval = restval
            return

        self._chunked = False
        csv.DictReader.__init__(self, csvfile, fieldnames, restkey, restval,
                                dialect, *args, **kwds)
        self.reader = UnicodeReader(csvfile, dialect, encoding=encoding,
                                    errors=errors, *args, **kwds)

    def __next__(self):
        if self._chunked:
            item = next(self.reader)
            self._fieldnames = self.reader.fieldnames
            return item
        return csv.DictReader.__next__(self)

    def next(self):
        return self.__next__()

    def feed(self, chunk, offset=None):
        if not self._chunked:
            raise TypeError('feed() requires chunked=True')
        return self.reader.feed(chunk, offset)

    push = feed
    write = feed
    read_chunk = feed
    add_chunk = feed
    feed_chunk = feed
    push_chunk = feed
    write_chunk = feed

    def finish(self):
        if not self._chunked:
            raise TypeError('finish() requires chunked=True')
        receipt_batch = self.reader.finish()
        self._fieldnames = self.reader.fieldnames
        return receipt_batch

    close = finish
    flush = finish
    read = finish

    def state(self, include_raw=True):
        if not self._chunked:
            raise TypeError('state() requires chunked=True')
        return self.reader.state(include_raw=include_raw)

    resume_state = state
    checkpoint = state

    @property
    def receipts(self):
        if not self._chunked:
            return []
        return self.reader.receipts

    @property
    def records(self):
        return [receipt.row for receipt in self.receipts]

    @property
    def position(self):
        return self.reader.position if self._chunked else 0

    @property
    def suspended(self):
        return self.reader.suspended if self._chunked else False

    @property
    def pending_bytes(self):
        return self.reader.pending_bytes if self._chunked else b''

    @property
    def signature_range(self):
        return self.reader.signature_range if self._chunked else None

    @property
    def committed(self):
        return self.reader.committed if self._chunked else ()

    @property
    def fieldnames(self):
        if self._chunked:
            if self.reader.fieldnames is not None:
                return list(self.reader.fieldnames)
            return None
        return csv.DictReader.fieldnames.fget(self)

    @fieldnames.setter
    def fieldnames(self, value):
        if self._chunked:
            self.reader.fieldnames = value
            self.reader.reader.fieldnames = value
        else:
            self._fieldnames = value
