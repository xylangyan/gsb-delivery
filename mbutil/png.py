"""Small, dependency-free PNG codec used by the offline read-back tools.

Supports the non-interlaced PNG variants used by map tiles: grayscale,
gray+alpha, RGB, RGBA and palette images at bit depths 1, 2, 4 and 8.
Decoding returns a row-major 8-bit RGBA buffer.  Encoding helpers emit
compact 256x256 palette tiles for the bundled fixtures.
"""

import struct
import zlib

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
_VALID_DEPTHS = {0: (1, 2, 4, 8), 2: (8,), 3: (1, 2, 4, 8), 4: (8,), 6: (8,)}
_ADAM7 = (
    (0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4),
    (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2),
)


class PngError(ValueError):
    pass


class Raster(object):
    """A decoded 8-bit RGBA raster."""

    __slots__ = ("width", "height", "pixels")

    def __init__(self, width, height, pixels):
        self.width = width
        self.height = height
        self.pixels = pixels

    @property
    def nbytes(self):
        return len(self.pixels)

    def pixel(self, x, y):
        if x < 0 or y < 0 or x >= self.width or y >= self.height:
            raise PngError("pixel out of range: %r, %r" % (x, y))
        offset = (y * self.width + x) * 4
        p = self.pixels
        return p[offset], p[offset + 1], p[offset + 2], p[offset + 3]

    def rgb(self, x, y):
        return self.pixel(x, y)[:3]


def _chunk(kind, payload):
    return (struct.pack(">I", len(payload)) + kind + payload
            + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF))


def encode_rgba(width, height, pixels, compress_level=9):
    if len(pixels) != width * height * 4:
        raise PngError("RGBA buffer has wrong length")
    return _encode(width, height, 6, 8, pixels, 4, compress_level)


def encode_rgb(width, height, pixels, compress_level=9):
    if len(pixels) != width * height * 3:
        raise PngError("RGB buffer has wrong length")
    return _encode(width, height, 2, 8, pixels, 3, compress_level)


def encode_palette(width, height, indices, palette, compress_level=9):
    """Encode palette indices (one byte per pixel) with the smallest bit depth."""
    for entry in palette:
        if len(entry) not in (3, 4):
            raise PngError("palette entries must be RGB or RGBA")
    bits = 1 if len(palette) <= 2 else 2 if len(palette) <= 4 else 4 if len(palette) <= 16 else 8
    stride = (width * bits + 7) // 8
    raw = bytearray()
    per_byte = 8 // bits
    mask = (1 << bits) - 1
    for y in range(height):
        raw.append(0)
        line = bytearray(stride)
        base = y * width
        for x in range(width):
            value = indices[base + x]
            if value < 0 or value > mask:
                raise PngError("palette index exceeds depth")
            shift = (per_byte - 1 - (x % per_byte)) * bits
            line[x // per_byte] |= value << shift
        raw.extend(line)
    plte = bytearray()
    trns = bytearray()
    has_alpha = False
    for entry in palette:
        plte.extend(entry[:3])
        if len(entry) == 4:
            has_alpha = True
            trns.append(entry[3])
    compressed = zlib.compress(bytes(raw), compress_level)
    tail = _chunk(b"PLTE", bytes(plte))
    if has_alpha:
        tail += _chunk(b"tRNS", bytes(trns))
    return (PNG_SIGNATURE
            + _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, bits, 3, 0, 0, 0))
            + tail
            + _chunk(b"IDAT", compressed)
            + _chunk(b"IEND", b""))


def _encode(width, height, color_type, depth, pixels, bpp, compress_level):
    stride = width * bpp
    raw = bytearray()
    for y in range(height):
        raw.append(0)  # filter: None, which is also the fastest to encode
        raw.extend(pixels[y * stride:(y + 1) * stride])
    header = struct.pack(">IIBBBBB", width, height, depth, color_type, 0, 0, 0)
    return (PNG_SIGNATURE
            + _chunk(b"IHDR", header)
            + _chunk(b"IDAT", zlib.compress(bytes(raw), compress_level))
            + _chunk(b"IEND", b""))


def _paeth(a, b, c):
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _unfilter(raw, width, height, bpp, stride):
    out = bytearray(stride * height)
    prev = bytearray(stride)
    pos = 0
    for y in range(height):
        if pos >= len(raw):
            raise PngError("truncated PNG image data")
        ftype = raw[pos]
        pos += 1
        line = bytearray(raw[pos:pos + stride])
        pos += stride
        if len(line) != stride:
            raise PngError("truncated PNG scanline")
        if ftype == 0:
            pass
        elif ftype == 1:
            for i in range(bpp, stride):
                line[i] = (line[i] + line[i - bpp]) & 0xFF
        elif ftype == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif ftype == 3:
            for i in range(stride):
                left = line[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:
            for i in range(stride):
                left = line[i - bpp] if i >= bpp else 0
                upleft = prev[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + _paeth(left, prev[i], upleft)) & 0xFF
        else:
            raise PngError("unsupported PNG filter %r" % ftype)
        out[y * stride:(y + 1) * stride] = line
        prev = line
    return out


def _bits_to_samples(rows, width, height, stride, depth, samples_per_pixel):
    if depth == 8:
        return rows
    per_byte = 8 // depth
    mask = (1 << depth) - 1
    count = width * samples_per_pixel
    out = bytearray(count * height)
    for y in range(height):
        base = y * stride
        target = y * count
        for i in range(count):
            shift = (per_byte - 1 - (i % per_byte)) * depth
            out[target + i] = (rows[base + i // per_byte] >> shift) & mask
    return out


def _decode_pass(data, width, height, depth, color_type, palette, transparency):
    channels = _CHANNELS[color_type]
    bits_per_pixel = channels * depth
    bpp = max(1, bits_per_pixel // 8)
    stride = (width * bits_per_pixel + 7) // 8
    samples = _bits_to_samples(_unfilter(data, width, height, bpp, stride),
                               width, height, stride, depth, channels)
    rgba = bytearray(width * height * 4)
    if color_type == 6:
        rgba[:] = samples
    elif color_type == 2:
        for i in range(width * height):
            rgba[i * 4:i * 4 + 4] = (samples[i * 3], samples[i * 3 + 1],
                                     samples[i * 3 + 2], 255)
    elif color_type == 0:
        scale = 255 // ((1 << depth) - 1)
        for i in range(width * height):
            value = samples[i] * scale
            rgba[i * 4:i * 4 + 4] = (value, value, value, 255)
    elif color_type == 4:
        for i in range(width * height):
            value = samples[i * 2]
            rgba[i * 4:i * 4 + 4] = (value, value, value, samples[i * 2 + 1])
    else:  # palette
        if palette is None:
            raise PngError("palette PNG without PLTE")
        entries = len(palette) // 3
        for i in range(width * height):
            index = samples[i]
            if index >= entries:
                raise PngError("palette index out of range")
            alpha = (transparency[index] if transparency and index < len(transparency)
                     else 255)
            rgba[i * 4:i * 4 + 4] = (palette[index * 3],
                                     palette[index * 3 + 1],
                                     palette[index * 3 + 2], alpha)
    return rgba


def decode(data):
    """Decode PNG bytes into a :class:`Raster`."""
    if not data.startswith(PNG_SIGNATURE):
        raise PngError("not a PNG")
    pos = len(PNG_SIGNATURE)
    ihdr = None
    palette = None
    transparency = None
    idat = bytearray()
    while pos < len(data):
        if pos + 12 > len(data):
            raise PngError("truncated PNG chunk")
        length, kind = struct.unpack(">I4s", data[pos:pos + 8])
        payload = data[pos + 8:pos + 8 + length]
        if pos + 12 + length > len(data):
            raise PngError("truncated PNG chunk")
        crc = struct.unpack(">I", data[pos + 8 + length:pos + 12 + length])[0]
        if (zlib.crc32(kind + payload) & 0xFFFFFFFF) != crc:
            raise PngError("bad CRC for %r" % kind)
        pos += 12 + length
        if kind == b"IHDR":
            ihdr = struct.unpack(">IIBBBBB", payload)
        elif kind == b"PLTE":
            palette = payload
        elif kind == b"tRNS":
            transparency = payload
        elif kind == b"IDAT":
            idat.extend(payload)
        elif kind == b"IEND":
            break
    if ihdr is None:
        raise PngError("missing IHDR")
    width, height, depth, color_type, compression, filter_method, interlace = ihdr
    if color_type not in _CHANNELS:
        raise PngError("unsupported PNG color type %d" % color_type)
    if depth not in _VALID_DEPTHS[color_type]:
        raise PngError("unsupported PNG bit depth %d" % depth)
    if compression != 0 or filter_method != 0:
        raise PngError("unsupported PNG compression/filter method")
    raw = zlib.decompress(bytes(idat))
    if interlace == 0:
        return Raster(width, height,
                      _decode_pass(raw, width, height, depth, color_type,
                                   palette, transparency))
    if interlace != 1:
        raise PngError("unsupported interlace method %d" % interlace)
    # Adam7: decode each reduced pass and scatter it into the full raster.
    rgba = bytearray(width * height * 4)
    pos = 0
    for x0, y0, dx, dy in _ADAM7:
        pass_width = (width - x0 + dx - 1) // dx if width > x0 else 0
        pass_height = (height - y0 + dy - 1) // dy if height > y0 else 0
        if pass_width == 0 or pass_height == 0:
            continue
        channels = _CHANNELS[color_type]
        bpp = max(1, (channels * depth) // 8)
        stride = (pass_width * channels * depth + 7) // 8
        needed = pass_height * (stride + 1)
        chunk = raw[pos:pos + needed]
        pos += needed
        block = _decode_pass(chunk, pass_width, pass_height, depth,
                             color_type, palette, transparency)
        for py in range(pass_height):
            target_y = y0 + py * dy
            for px in range(pass_width):
                source = (py * pass_width + px) * 4
                target = (target_y * width + x0 + px * dx) * 4
                rgba[target:target + 4] = block[source:source + 4]
    return Raster(width, height, rgba)
