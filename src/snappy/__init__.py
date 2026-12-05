from __future__ import absolute_import

from .snappy import (
    compress,
    decompress,
    uncompress,
    stream_compress,
    stream_decompress,
    StreamCompressor,
    StreamDecompressor,
    UncompressError,
    HadoopStreamCompressor,
    HadoopStreamDecompressor,
    isValidCompressed,
)
from .members import (
    MEMBER_FORMATS,
    FrameRecord,
    MemberCursor,
    MemberInterval,
    MemberLedger,
    MemberReader,
    MemberReceipt,
    MemberError,
    VolumeSource,
    build_ledger,
    detect_member_format,
    extract_member,
    normalize_member_spec,
    open_member,
    read_member,
    read_members,
    MemberAutoReader,
    MemberResult,
    auto_read_member,
    member_auto_read,
    read_member_auto,
    decompress_member,
)

from . import member as member_module  # noqa: F401  (snappy.member shim)

__version__ = '0.7.1'
