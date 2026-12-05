"""Consts and function to handle target format.
ALL_SUPPORTED_FORMATS - list of supported formats
get_decompress_function - returns stream decompress function for a current
    format (specified or autodetected)
get_compress_function - returns compress function for a current format
    (specified or default)
"""
from __future__ import absolute_import

from .snappy import (
    HadoopStreamDecompressor, StreamDecompressor,
    hadoop_stream_compress, hadoop_stream_decompress, raw_stream_compress,
    raw_stream_decompress, stream_compress, stream_decompress,
    UncompressError
)


# Means format auto detection.
# For compression will be used framing format.
# In case of decompression will try to detect a format from the input stream
# header.
DEFAULT_FORMAT = "auto"

ALL_SUPPORTED_FORMATS = ["framing", "auto"]

_COMPRESS_METHODS = {
    "framing": stream_compress,
    "hadoop": hadoop_stream_compress,
    "raw": raw_stream_compress
}

_DECOMPRESS_METHODS = {
    "framing": stream_decompress,
    "hadoop": hadoop_stream_decompress,
    "raw": raw_stream_decompress
}

# We will use framing format as the default to compression.
# And for decompression, if it's not defined explicitly, we will try to
# guess the format from the file header.
_DEFAULT_COMPRESS_FORMAT = "framing"


def uvarint(fin):
    """Read uint64 nbumber from varint encoding in a stream"""
    result = 0
    shift = 0
    while True:
        byte = fin.read(1)[0]
        result |= (byte & 0x7F) << shift
        if (byte & 0x80) == 0:
            break
        shift += 7
    return result


def check_unframed_format(fin, reset=False):
    """Can this be read using the raw codec

    This function wil return True for all snappy raw streams, but
    True does not mean that we can necessarily decode the stream.

    A raw Snappy stream starts with the varint-encoded uncompressed length
    followed by Snappy element tags; the first element must be a literal.
    Only the leading structure is inspected and every length is checked
    against the end of the (possibly bounded member) stream.  In particular
    the uncompressed length is NOT compared with the compressed length: a
    legal raw member may compress to either side of its original size.
    """
    try:
        if reset:
            fin.seek(0)
        size = uvarint(fin)
        assert size < 2**32 - 1
        tag = fin.read(1)[0]
        assert tag & 0b11 == 0  # must start with literal block
        length_code = tag >> 2
        if length_code < 60:
            literal_length = length_code + 1
        else:
            extra_length_bytes = length_code - 59
            assert extra_length_bytes <= 4
            length_bytes = fin.read(extra_length_bytes)
            assert len(length_bytes) == extra_length_bytes
            literal_length = int.from_bytes(length_bytes, "little") + 1
        first_literal_end = fin.tell() + literal_length
        end = fin.seek(0, 2)
        assert first_literal_end <= end
        return True
    except:
        return False


# The tuple contains an ordered sequence of a format checking function and
# a format-specific decompression function.
# Framing format has it's header, that may be recognized.
_DECOMPRESS_FORMAT_FUNCS = {
    "framed": stream_decompress,
    "hadoop": hadoop_stream_decompress,
    "raw": raw_stream_decompress
}


def guess_format_by_header(fin):
    """Tries to guess a compression format for the given input file by it's
    header.

    :return: format name (str), stream decompress function (callable)
    """
    if StreamDecompressor.check_format(fin):
        form = "framed"
    elif HadoopStreamDecompressor.check_format(fin):
        form = "hadoop"
    elif check_unframed_format(fin, reset=True):
        form = "raw"
    else:
        raise UncompressError("Can't detect format")
    return form, _DECOMPRESS_FORMAT_FUNCS[form]


def detect_auto_format(fin):
    """Run the original auto-detection path exactly once.

    :return: tuple ``(format_name, decompress_func)`` where format_name is
        one of ``"framed"``, ``"hadoop"`` or ``"raw"``.  The stream position
        is left at the natural decoder start: right after the ten-byte
        framing header for ``framed`` (the decompressor re-injects that
        header virtually), and at the stream/member head for ``hadoop`` and
        ``raw`` because those probes may seek to EOF.
    """
    format, decompress_func = guess_format_by_header(fin)
    if format in ("hadoop", "raw"):
        # These probes seek to EOF; the decoder needs the complete stream.
        fin.seek(0)
    return format, decompress_func


def get_decompress_function(specified_format, fin):
    if specified_format == "auto":
        _format, decompress_func = detect_auto_format(fin)
        return decompress_func
    return _DECOMPRESS_METHODS[specified_format]


def get_compress_function(specified_format):
    if specified_format == "auto":
        return _COMPRESS_METHODS[_DEFAULT_COMPRESS_FORMAT]
    return _COMPRESS_METHODS[specified_format]


_MEMBER_API_NAMES = (
    "MemberInterval", "MemberCursor", "MemberReader", "MemberReceipt",
    "FrameRecord", "MemberLedger", "MemberError", "VolumeSource",
    "open_member", "read_member", "read_members", "build_ledger",
    "extract_member", "detect_member_format", "normalize_member_spec",
    "MEMBER_FORMATS",
)


def __getattr__(name):
    # Lazy re-export of the member-combined-volume entry points.  Imported
    # lazily to keep the snappy_formats <-> members import cycle safe.
    if name in _MEMBER_API_NAMES:
        from . import members
        return getattr(members, name)
    raise AttributeError("module {!r} has no attribute {!r}".format(__name__, name))
