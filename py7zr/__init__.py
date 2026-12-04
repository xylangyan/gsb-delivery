#!/usr/bin/env python
#
#    Pure python p7zr implementation
#    Copyright (C) 2019-2021 Hiroshi Miura
#
#    This library is free software; you can redistribute it and/or
#    modify it under the terms of the GNU Lesser General Public
#    License as published by the Free Software Foundation; either
#    version 2.1 of the License, or (at your option) any later version.
#
#    This library is distributed in the hope that it will be useful,
#    but WITHOUT ANY WARRANTY; without even the implied warranty of
#    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
#    Lesser General Public License for more details.
#
#    You should have received a copy of the GNU Lesser General Public
#    License along with this library; if not, write to the Free Software
#    Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA  02110-1301  USA

from py7zr.exceptions import (
    Bad7zFile,
    DecompressionBombError,
    DecompressionError,
    PasswordRequired,
    UnsupportedCompressionMethodError,
)
from py7zr.io import Py7zIO, WriterFactory
from py7zr.properties import (
    CHECK_CRC32,
    CHECK_CRC64,
    CHECK_NONE,
    CHECK_SHA256,
    FILTER_ARM,
    FILTER_ARMTHUMB,
    FILTER_BROTLI,
    FILTER_BZIP2,
    FILTER_COPY,
    FILTER_CRYPTO_AES256_SHA256,
    FILTER_DEFLATE,
    FILTER_DELTA,
    FILTER_IA64,
    FILTER_LZMA,
    FILTER_LZMA2,
    FILTER_POWERPC,
    FILTER_PPMD,
    FILTER_SPARC,
    FILTER_X86,
    FILTER_ZSTD,
    PRESET_DEFAULT,
    PRESET_EXTREME,
)
from py7zr.py7zr import ArchiveInfo, FileInfo, SevenZipFile, is_7zfile, pack_7zarchive, unpack_7zarchive
from py7zr.reissue import (
    REMOVE,
    REMOVE_ALL,
    MemberTimeEvidence,
    ReissueError,
    ReissueResult,
    TimeEditError,
    TimeEvidence,
    TimeState,
    UnsupportedReissue,
    apply_time_edits,
    canonical_kind,
    decode_time_property,
    encode_time_property,
    evidence_from_sevenzip,
    get_time_evidence,
    inspect_time_evidence,
    inspect_times,
    load_edit_spec,
    local_reissue,
    normalize_json_spec,
    patch_timestamps,
    read_file_times,
    read_time_evidence,
    reissue_archive,
    reissue_from_json_spec,
    reissue_times,
    reissue_timestamps,
    repack_manifest,
    resubmit_timestamps,
    rewrite_timestamps,
    time_report,
    update_timestamps,
    write_time_manifest,
)
from py7zr.version import __version__

__copyright__ = "Copyright (C) 2019-2021 Hiroshi Miura"


__all__ = [
    "__version__",
    "ArchiveInfo",
    "FileInfo",
    "SevenZipFile",
    "is_7zfile",
    "pack_7zarchive",
    "unpack_7zarchive",
    "PasswordRequired",
    "UnsupportedCompressionMethodError",
    "Bad7zFile",
    "DecompressionBombError",
    "DecompressionError",
    "Py7zIO",
    "WriterFactory",
    "FILTER_LZMA",
    "FILTER_LZMA2",
    "FILTER_DELTA",
    "FILTER_COPY",
    "FILTER_CRYPTO_AES256_SHA256",
    "FILTER_X86",
    "FILTER_ARM",
    "FILTER_SPARC",
    "FILTER_POWERPC",
    "FILTER_IA64",
    "FILTER_ARMTHUMB",
    "FILTER_BZIP2",
    "FILTER_DEFLATE",
    "FILTER_ZSTD",
    "FILTER_PPMD",
    "FILTER_BROTLI",
    "CHECK_SHA256",
    "CHECK_CRC64",
    "CHECK_CRC32",
    "CHECK_NONE",
    "PRESET_DEFAULT",
    "PRESET_EXTREME",
    "REMOVE",
    "REMOVE_ALL",
    "TimeState",
    "MemberTimeEvidence",
    "TimeEvidence",
    "ReissueResult",
    "ReissueError",
    "UnsupportedReissue",
    "TimeEditError",
    "inspect_time_evidence",
    "read_time_evidence",
    "evidence_from_sevenzip",
    "inspect_times",
    "get_time_evidence",
    "read_file_times",
    "time_report",
    "load_edit_spec",
    "normalize_json_spec",
    "reissue_from_json_spec",
    "reissue_timestamps",
    "reissue_times",
    "reissue_archive",
    "rewrite_timestamps",
    "update_timestamps",
    "patch_timestamps",
    "repack_manifest",
    "resubmit_timestamps",
    "local_reissue",
    "write_time_manifest",
    "apply_time_edits",
    "encode_time_property",
    "decode_time_property",
    "canonical_kind",
]
