import struct
import xml.etree.ElementTree as ET

import numpy as np


def _varlen(n):
    return b"\x01" + struct.pack("<B", n) if n < 256 else b"\x04" + struct.pack("<I", n)


def _chunk(tag, content, stream_id=None):
    body = struct.pack("<H", tag)
    if stream_id is not None:
        body += struct.pack("<I", stream_id)
    body += content
    return _varlen(len(body)) + body


def stream_header(stream_id, *, name, type, **extra):
    info = ET.Element("info")
    for key, value in {
        "name": name,
        "type": type,
        "channel_count": "1",
        "channel_format": "float32",
        "nominal_srate": "10",
        **extra,
    }.items():
        if isinstance(value, ET.Element):
            info.append(value)
        else:
            ET.SubElement(info, key).text = str(value)
    xml = "<?xml version='1.0'?>" + ET.tostring(info, encoding="unicode")
    return _chunk(2, xml.encode(), stream_id)


def samples(stream_id, values=((0.0,), (1.0,))):
    parts = [_varlen(len(values))]
    for value in values:
        parts.append(b"\x00")
        parts.append(np.asarray(value, dtype="<f4").tobytes())
    return _chunk(3, b"".join(parts), stream_id)


def volume(*headers, with_samples=True):
    parts = [
        b"XDF:",
        _chunk(1, b"<?xml version='1.0'?><info><version>1.0</version></info>"),
    ]
    for stream_id, kwargs in headers:
        parts.append(stream_header(stream_id, **kwargs))
        if with_samples:
            parts.append(samples(stream_id))
    return b"".join(parts)


__all__ = ["samples", "stream_header", "volume"]
