# -*- coding: utf-8 -*-
from __future__ import division
from __future__ import print_function
from __future__ import absolute_import
from __future__ import unicode_literals


# Module API

class TabulatorException(Exception):
    """Base class for all tabulator exceptions.
    """
    pass


class SourceError(TabulatorException):
    """The source file could not be parsed correctly.
    """
    pass


class SchemeError(TabulatorException):
    """The file scheme is not supported.
    """
    pass


class FormatError(TabulatorException):
    """The file format is unsupported or invalid.
    """
    pass


class EncodingError(TabulatorException):
    """Encoding error
    """
    pass


class CompressionError(TabulatorException):
    """Compression error
    """
    pass


class DialectError(FormatError):
    """CSV dialect (delimiter) could not be trusted from the available sample.

    Raised when the sniffing sample is too short to contain a trustworthy
    delimiter. The submission has to be rejected instead of guessing.
    """
    pass


class AmbiguousDialectError(DialectError):
    """More than one legal CSV dialect fits the sample.

    The candidate dialects parse the same sample into a different number of
    storage columns, so the batch has to be held for verification instead of
    picking one arbitrarily.
    """
    def __init__(self, message, candidates=None):
        super(AmbiguousDialectError, self).__init__(message)
        self.candidates = candidates or {}


# Deprecated

OptionsError = TabulatorException
ResetError = TabulatorException


class IOError(SchemeError):
    """Local loading error
    """
    pass


class LoadingError(IOError):
    """Local loading error
    """
    pass


class HTTPError(LoadingError):
    """Remote loading error
    """
    pass
