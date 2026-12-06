"""ZIP verification for the cold-store object.

The legacy recovery program described in the brief reads the STORE ZIP's local
file header (``PK\\x03\\x04``) *before* opening a member body.  This module
implements that order directly with :mod:`struct`, and cross-checks the same
object with the standard library :mod:`zipfile` (central directory, header
CRC/sizes and extracted-content CRC).
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from io import BytesIO
from typing import List, Optional, Sequence

from zipfile import ZipFile, ZIP_STORED

from .model import Check, PlannedMember
from .errors import ObjectVerificationError

LOCAL_HEADER_SIGNATURE = b"PK\x03\x04"
LOCAL_HEADER_STRUCT = struct.Struct("<HHH4sIIIHH")
LOCAL_HEADER_FIXED_SIZE = 30

DATA_DESCRIPTOR_FLAG = 0b0000000000001000
UTF8_FLAG = 0b0000100000000000


@dataclass(frozen=True)
class LegacyLocalHeader:
    index: int
    header_offset: int
    body_offset: int
    name: str
    version_needed: int
    flags: int
    compression: int
    crc32: int
    compressed_size: int
    uncompressed_size: int
    name_length: int
    extra_length: int
    has_data_descriptor: bool

    def crc_matches_body(self, obj: bytes) -> bool:
        body = obj[self.body_offset:self.body_offset + self.compressed_size]
        return (zlib.crc32(body) & 0xFFFFFFFF) == self.crc32


def parse_local_headers(obj: bytes) -> List[LegacyLocalHeader]:
    """Walk local headers in file order, reading only headers first."""
    headers: List[LegacyLocalHeader] = []
    offset = 0
    index = 0
    while True:
        sig_pos = obj.find(LOCAL_HEADER_SIGNATURE, offset)
        if sig_pos < 0:
            break
        if sig_pos + LOCAL_HEADER_FIXED_SIZE > len(obj):
            raise ObjectVerificationError(f"truncated local header at offset {sig_pos}")
        (
            version_needed,
            flags,
            compression,
            _mod_time_date,
            crc32_value,
            compressed_size,
            uncompressed_size,
            name_length,
            extra_length,
        ) = LOCAL_HEADER_STRUCT.unpack_from(obj, sig_pos + 4)
        name_start = sig_pos + LOCAL_HEADER_FIXED_SIZE
        name_end = name_start + name_length
        if name_end + extra_length > len(obj):
            raise ObjectVerificationError(f"truncated local header name/extra at {sig_pos}")
        name_bytes = obj[name_start:name_end]
        try:
            name = name_bytes.decode("utf-8" if flags & UTF8_FLAG else "cp437")
        except UnicodeDecodeError:
            name = name_bytes.decode("utf-8", errors="replace")
        body_offset = name_end + extra_length
        headers.append(
            LegacyLocalHeader(
                index=index,
                header_offset=sig_pos,
                body_offset=body_offset,
                name=name,
                version_needed=version_needed,
                flags=flags,
                compression=compression,
                crc32=crc32_value,
                compressed_size=compressed_size,
                uncompressed_size=uncompressed_size,
                name_length=name_length,
                extra_length=extra_length,
                has_data_descriptor=bool(flags & DATA_DESCRIPTOR_FLAG),
            )
        )
        # For our STORE streamed members sizes are final in the local header and
        # the data-descriptor flag is clear, so the body length is authoritative.
        offset = body_offset + compressed_size
        index += 1
    return headers


def collect_zip_checks(obj: bytes, expected: Sequence[PlannedMember]) -> List[Check]:
    checks: List[Check] = []

    # 1) Legacy order: local headers first, metadata before any body open.
    try:
        headers = parse_local_headers(obj)
    except ObjectVerificationError as exc:
        return [Check("legacy-local-headers-parse", False, str(exc))]

    checks.append(
        Check(
            "legacy-local-headers-count",
            len(headers) == len(expected),
            f"parsed {len(headers)} local headers, expected {len(expected)}",
        )
    )

    for planned, header in zip(expected, headers):
        prefix = f"local-header:{planned.name}"
        checks.append(
            Check(
                f"{prefix}:name-order",
                header.name == planned.name,
                f"header name {header.name!r} vs planned {planned.name!r}",
            )
        )
        checks.append(
            Check(
                f"{prefix}:crc32-in-header",
                header.crc32 == planned.member_crc32,
                f"header crc32={header.crc32:08x} planned={planned.member_crc32:08x}",
            )
        )
        checks.append(
            Check(
                f"{prefix}:length-in-header",
                header.uncompressed_size == planned.member_length
                and header.compressed_size == planned.member_length,
                f"header sizes c={header.compressed_size} u={header.uncompressed_size} "
                f"planned length={planned.member_length}",
            )
        )
        checks.append(
            Check(
                f"{prefix}:stored-no-descriptor",
                header.compression == 0 and not header.has_data_descriptor,
                f"compression={header.compression} data_descriptor={header.has_data_descriptor}",
            )
        )
        checks.append(
            Check(
                f"{prefix}:body-crc-from-local-header",
                header.crc_matches_body(obj),
                f"body at offset {header.body_offset} crc matches local header",
            )
        )

    # 2) Standard library ZIP cross-check via the central directory.
    try:
        with ZipFile(BytesIO(obj)) as zf:
            bad = zf.testzip()
            checks.append(Check("zipfile-testzip-crc", bad is None, f"first bad member: {bad}"))
            infos = zf.infolist()
            checks.append(
                Check(
                    "zipfile-member-order",
                    [info.filename for info in infos] == [m.name for m in expected],
                    str([info.filename for info in infos]),
                )
            )
            for planned in expected:
                try:
                    info = zf.getinfo(planned.name)
                except KeyError:
                    checks.append(Check(f"zipfile-member:{planned.name}", False, "missing"))
                    continue
                content = zf.read(planned.name)
                checks.append(
                    Check(
                        f"zipfile-meta:{planned.name}",
                        info.CRC == planned.member_crc32
                        and info.file_size == planned.member_length
                        and info.compress_type == ZIP_STORED,
                        f"crc={info.CRC:08x} size={info.file_size} compress={info.compress_type}",
                    )
                )
                checks.append(
                    Check(
                        f"zipfile-content:{planned.name}",
                        content == planned.expected_body(),
                        f"read {len(content)} bytes; expected "
                        f"{planned.expected_body()!r}",
                    )
                )
    except Exception as exc:  # noqa: BLE001 - reported as a failed check
        checks.append(Check("zipfile-open", False, f"{type(exc).__name__}: {exc}"))

    return checks


def verify_zip_object(obj: bytes, expected: Sequence[PlannedMember]) -> None:
    """Commit-time verifier: raise ObjectVerificationError unless every check passes."""
    checks = collect_zip_checks(obj, expected)
    failures = [check for check in checks if not check.ok]
    if failures:
        details = "; ".join(f"{c.name}: {c.detail}" for c in failures[:5])
        raise ObjectVerificationError(f"ZIP object verification failed ({len(failures)} checks): {details}")


def verify_zip_object_generic(obj: bytes) -> None:
    """Recovery verifier without the in-memory plan: structural + CRC integrity."""
    headers = parse_local_headers(obj)
    if not headers:
        raise ObjectVerificationError("object contains no ZIP local headers")
    for header in headers:
        if header.has_data_descriptor:
            # Our releases never use descriptors; truncated prefixes may not even
            # reach this, but be strict for the recovery gate.
            raise ObjectVerificationError(
                f"member {header.name!r} uses a data descriptor; cannot verify from header"
            )
        if not header.crc_matches_body(obj):
            raise ObjectVerificationError(
                f"member {header.name!r} body CRC does not match its local header"
            )
    try:
        with ZipFile(BytesIO(obj)) as zf:
            bad = zf.testzip()
            if bad is not None:
                raise ObjectVerificationError(f"zipfile CRC failure at member {bad!r}")
            zf.readall()
    except ObjectVerificationError:
        raise
    except Exception as exc:
        raise ObjectVerificationError(f"standard zipfile cannot open object: {exc}") from exc
