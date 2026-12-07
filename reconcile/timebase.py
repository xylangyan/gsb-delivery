"""UTC time math and the legacy BSON UTCdatetime millisecond bridge.

The old archive was written with the vendored ``bson`` codec
(``bson/codec.py``), whose UTCdatetime encoder stores
``int(round(seconds * 1000 + microsecond / 1000.0))`` -- i.e. the moment is
rounded to the nearest millisecond and only that int64 survives a read.

Reconciliation math stays in integer microseconds relative to a
timezone-aware base instant.  Every millisecond consistency check goes
through the *same* codec, so a corrected UTC moment is accepted against an
old receipt exactly when re-encoding it with this library yields the
archived millisecond value.
"""
from __future__ import annotations

import struct
from datetime import datetime, timedelta
from typing import Iterator

from dateutil.tz import tzutc

from bson.codec import encode_utc_datetime_element

UTC = tzutc()
UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
DEFAULT_BASE_ISO = "1970-01-01T00:00:00+00:00"


def parse_iso(value: str) -> datetime:
    """Parse an ISO-8601 date, treating a bare value as UTC."""
    text = str(value).strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def to_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat()


def base_datetime(base_iso: str | None) -> datetime:
    if not base_iso:
        return UNIX_EPOCH
    return parse_iso(base_iso)


def moment_datetime(base: datetime, microseconds: int) -> datetime:
    """Absolute UTC datetime for ``microseconds`` after ``base``."""
    return base + timedelta(microseconds=int(microseconds))


def bson_utc_ms(dt: datetime) -> int:
    """Return the int64 millisecond value the legacy bson codec writes."""
    element = encode_utc_datetime_element("t", dt)
    return struct.unpack("<q", element[-8:])[0]


def corrected_bson_ms(base_iso: str | None, actual_us: int) -> int:
    return bson_utc_ms(moment_datetime(base_datetime(base_iso), actual_us))


def unpack_utc_datetime_ms(document: bytes, field_name: str = "archived_at") -> int | None:
    """Extract the raw 0x09 UTCdatetime int64 for ``field_name`` in a BSON doc.

    This reads the stored millisecond column directly, without going through
    the datetime decode path.
    """
    pos = 4  # skip document length
    end = struct.unpack_from("<i", document, 0)[0]
    while pos < end - 1:
        element_type = document[pos]
        pos += 1
        nul = document.index(0, pos)
        name = document[pos:nul].decode("utf-8")
        pos = nul + 1
        if element_type == 0x09:
            value = struct.unpack_from("<q", document, pos)[0]
            pos += 8
            if name == field_name:
                return value
        else:
            # Skip the element using the same framing as the codec reader.
            if element_type == 0x01:  # double
                pos += 8
            elif element_type == 0x02:  # string
                length = struct.unpack_from("<i", document, pos)[0]
                pos += 4 + length
            elif element_type in (0x03, 0x04):  # document / array
                length = struct.unpack_from("<i", document, pos)[0]
                pos += length
            elif element_type == 0x05:  # binary
                length = struct.unpack_from("<i", document, pos)[0]
                pos += 5 + length
            elif element_type == 0x07:  # object id
                pos += 12
            elif element_type == 0x08:  # boolean
                pos += 1
            elif element_type == 0x0A:  # null
                pass
            elif element_type == 0x10:  # int32
                pos += 4
            elif element_type in (0x11, 0x12):  # uint64 / int64
                pos += 8
            else:
                raise ValueError(f"unsupported BSON element type 0x{element_type:02x}")
    return None


def iter_bson_stream(data: bytes) -> Iterator[tuple[int, int, dict]]:
    """Yield ``(offset, length, decoded_dict)`` for concatenated BSON docs."""
    from bson import loads

    pos = 0
    total = len(data)
    while pos < total:
        (length,) = struct.unpack_from("<i", data, pos)
        if length < 5 or pos + length > total:
            raise ValueError(f"truncated or invalid BSON document at offset {pos}")
        document = data[pos:pos + length]
        yield pos, length, loads(document)
        pos += length
