"""Pure-Python baseline JPEG lossless cropping at MCU grid boundaries.

The cropper walks the entropy stream, decodes every DCT block coefficient using
the source Huffman tables, keeps the blocks belonging to the requested MCU
rectangle, and re-encodes those coefficients with the same quantisation and
Huffman tables.  The DCT coefficients are preserved verbatim, so the crop is
lossless in the JPEG domain (decoded pixels are the source region; decoder
chroma upsampling at subsampled crop edges may differ by interpolation context,
which the independent verifier checks with tolerances).

The original source bytes are never modified; this module only produces new
JPEG byte strings.  Progressive JPEGs are rejected loudly rather than approximated.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

SOI = b"\xff\xd8"
EOI = b"\xff\xd9"


class JpegCodecError(RuntimeError):
    pass


@dataclass
class ComponentInfo:
    cid: int
    h_factor: int
    v_factor: int
    quant_id: int
    dc_table: int = 0
    ac_table: int = 0


@dataclass
class HuffTable:
    table_class: int  # 0 = DC, 1 = AC
    table_id: int
    counts: List[int] = field(default_factory=lambda: [0] * 16)
    symbols: List[int] = field(default_factory=list)
    decode_map: Dict[Tuple[int, int], int] = field(default_factory=dict)
    encode_map: Dict[int, Tuple[int, int]] = field(default_factory=dict)

    def build(self) -> None:
        code = 0
        index = 0
        for length in range(1, 17):
            for _ in range(self.counts[length - 1]):
                symbol = self.symbols[index]
                self.decode_map[(code, length)] = symbol
                self.encode_map[symbol] = (code, length)
                index += 1
                code += 1
            code <<= 1
        if index != len(self.symbols):
            raise JpegCodecError("Huffman table counts do not match symbols")


@dataclass
class JpegStructure:
    data: bytes
    segments: List[Tuple[int, bytes]]  # (marker, raw segment incl. marker+length)
    width: int
    height: int
    precision: int
    components: List[ComponentInfo]
    mcu_width: int
    mcu_height: int
    mcu_cols: int
    mcu_rows: int
    total_mcus: int
    dri_interval: Optional[int]
    huff_tables: Dict[Tuple[int, int], HuffTable]
    sos_header: bytes
    scan_start: int
    scan_end: int


def _u16(b: bytes, off: int) -> int:
    return struct.unpack_from(">H", b, off)[0]


def parse_jpeg(data: bytes) -> JpegStructure:
    if len(data) < 4 or data[:2] != SOI:
        raise JpegCodecError("not a JPEG (missing SOI)")

    segments: List[Tuple[int, bytes]] = []
    huff_tables: Dict[Tuple[int, int], HuffTable] = {}
    width = height = 0
    precision = 8
    components: List[ComponentInfo] = []
    mh = mv = 1
    dri_interval: Optional[int] = None
    sos_header = b""
    scan_start = -1
    scan_end = len(data)

    pos = 2
    n = len(data)
    while pos < n:
        if data[pos] != 0xFF:
            raise JpegCodecError(f"expected marker at offset {pos}, got 0x{data[pos]:02x}")
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            raise JpegCodecError("truncated marker")
        marker_byte = data[pos]
        marker = 0xFF00 | marker_byte
        marker_start = pos - 1
        pos += 1

        if marker_byte == 0xD8:  # SOI
            continue
        if marker_byte == 0xD9:  # EOI
            scan_end = marker_start
            break
        if 0xD0 <= marker_byte <= 0xD7 or marker_byte == 0x01:  # RST / TEM
            continue

        if pos + 2 > n:
            raise JpegCodecError("truncated segment length")
        seg_len = _u16(data, pos)
        if seg_len < 2 or pos + seg_len > n:
            raise JpegCodecError(f"bad segment length {seg_len} at marker 0x{marker:04x}")
        seg_raw = data[marker_start:pos + seg_len]
        payload = data[pos + 2:pos + seg_len]
        segments.append((marker, seg_raw))

        if marker == 0xFFC0 or marker == 0xFFC1:  # SOF0 baseline / SOF1 extended
            if len(payload) < 6:
                raise JpegCodecError("bad SOF segment")
            precision = payload[0]
            height = _u16(payload, 1)
            width = _u16(payload, 3)
            nf = payload[5]
            components = []
            off = 6
            for _ in range(nf):
                cid = payload[off]
                sampling = payload[off + 1]
                tq = payload[off + 2]
                components.append(ComponentInfo(
                    cid=cid,
                    h_factor=(sampling >> 4) & 0x0F,
                    v_factor=sampling & 0x0F,
                    quant_id=tq,
                ))
                off += 3
            mh = max(c.h_factor for c in components)
            mv = max(c.v_factor for c in components)
        elif marker == 0xFFC2:
            raise JpegCodecError("progressive JPEG is not supported by the lossless cropper")
        elif marker == 0xFFC4:  # DHT
            off = 0
            while off < len(payload):
                info = payload[off]
                table_class = (info >> 4) & 0x01
                table_id = info & 0x0F
                counts = list(payload[off + 1:off + 17])
                total = sum(counts)
                symbols = list(payload[off + 17:off + 17 + total])
                table = HuffTable(table_class=table_class, table_id=table_id,
                                  counts=counts, symbols=symbols)
                table.build()
                huff_tables[(table_class, table_id)] = table
                off += 17 + total
        elif marker == 0xFFDD:  # DRI
            dri_interval = _u16(payload, 0)
        elif marker == 0xFFDA:  # SOS
            sos_header = seg_raw
            ns = payload[0]
            for i in range(ns):
                cs = payload[1 + 2 * i]
                td_ta = payload[2 + 2 * i]
                comp = next((c for c in components if c.cid == cs), None)
                if comp is None:
                    raise JpegCodecError(f"SOS references unknown component id {cs}")
                comp.dc_table = (td_ta >> 4) & 0x0F
                comp.ac_table = td_ta & 0x0F
            scan_start = pos + seg_len
            eoi = data.find(EOI, scan_start)
            if eoi != -1:
                scan_end = eoi
            break

        pos = pos + seg_len

    if width == 0 or not components:
        raise JpegCodecError("no SOF frame found")
    if scan_start < 0:
        raise JpegCodecError("no SOS scan found")

    mcu_width = 8 * mh
    mcu_height = 8 * mv
    mcu_cols = (width + mcu_width - 1) // mcu_width
    mcu_rows = (height + mcu_height - 1) // mcu_height

    return JpegStructure(
        data=data,
        segments=segments,
        width=width,
        height=height,
        precision=precision,
        components=components,
        mcu_width=mcu_width,
        mcu_height=mcu_height,
        mcu_cols=mcu_cols,
        mcu_rows=mcu_rows,
        total_mcus=mcu_cols * mcu_rows,
        dri_interval=dri_interval,
        huff_tables=huff_tables,
        sos_header=sos_header,
        scan_start=scan_start,
        scan_end=scan_end,
    )


class BitReader:
    def __init__(self, entropy: bytes):
        self.data = entropy
        self.byte_pos = 0
        self.bit_pos = 0

    def read_bits(self, count: int) -> int:
        value = 0
        for _ in range(count):
            if self.byte_pos >= len(self.data):
                raise JpegCodecError("entropy stream overrun while reading bits")
            byte = self.data[self.byte_pos]
            bit = (byte >> (7 - self.bit_pos)) & 1
            value = (value << 1) | bit
            self.bit_pos += 1
            if self.bit_pos == 8:
                self.bit_pos = 0
                self.byte_pos += 1
        return value

    def read_huffman(self, table: HuffTable) -> int:
        code = 0
        for length in range(1, 17):
            code = (code << 1) | self.read_bits(1)
            symbol = table.decode_map.get((code, length))
            if symbol is not None:
                return symbol
        raise JpegCodecError("invalid Huffman code in entropy stream")


class BitWriter:
    def __init__(self) -> None:
        self.bits: List[int] = []

    def write_bits(self, value: int, count: int) -> None:
        for shift in range(count - 1, -1, -1):
            self.bits.append((value >> shift) & 1)

    def write_huffman(self, table: HuffTable, symbol: int) -> None:
        code, length = table.encode_map[symbol]
        self.write_bits(code, length)

    def align_and_bytes(self) -> bytes:
        while len(self.bits) % 8 != 0:
            self.bits.append(1)
        out = bytearray()
        for i in range(0, len(self.bits), 8):
            byte = 0
            for bit in self.bits[i:i + 8]:
                byte = (byte << 1) | bit
            out.append(byte)
        return bytes(out)


def split_restart_intervals(struct: JpegStructure) -> List[bytes]:
    """Split the scan region on RST markers; un-stuff FF00 inside intervals."""
    scan = struct.data[struct.scan_start:struct.scan_end]
    intervals: List[bytes] = []
    current = bytearray()
    i = 0
    n = len(scan)
    while i < n:
        b = scan[i]
        if b == 0xFF and i + 1 < n:
            nxt = scan[i + 1]
            if nxt == 0x00:
                current.append(0xFF)
                i += 2
                continue
            if 0xD0 <= nxt <= 0xD7:
                intervals.append(bytes(current))
                current = bytearray()
                i += 2
                continue
            if nxt == 0xD9:
                break
            break
        current.append(b)
        i += 1
    intervals.append(bytes(current))
    return [iv for iv in intervals if iv]


def _decode_one_mcu(reader: BitReader, struct: JpegStructure,
                     predictors: List[int]) -> List[List[List[int]]]:
    mcu_blocks: List[List[List[int]]] = []
    for ci, comp in enumerate(struct.components):
        dc_table = struct.huff_tables[(0, comp.dc_table)]
        ac_table = struct.huff_tables[(1, comp.ac_table)]
        comp_blocks: List[List[int]] = []
        for _block in range(comp.h_factor * comp.v_factor):
            block = [0] * 64
            dc_symbol = reader.read_huffman(dc_table)
            if dc_symbol > 0:
                diff_bits = reader.read_bits(dc_symbol)
                if diff_bits & (1 << (dc_symbol - 1)):
                    diff = diff_bits
                else:
                    diff = diff_bits - (1 << dc_symbol) + 1
                predictors[ci] += diff
            block[0] = predictors[ci]
            coeff_index = 1
            while coeff_index < 64:
                symbol = reader.read_huffman(ac_table)
                if symbol == 0x00:  # EOB
                    break
                if symbol == 0xF0:  # ZRL
                    coeff_index += 16
                    continue
                run = (symbol >> 4) & 0x0F
                category = symbol & 0x0F
                coeff_index += run
                if coeff_index >= 64:
                    break
                if category > 0:
                    bits = reader.read_bits(category)
                    if bits & (1 << (category - 1)):
                        block[coeff_index] = bits
                    else:
                        block[coeff_index] = bits - (1 << category) + 1
                coeff_index += 1
            comp_blocks.append(block)
        mcu_blocks.append(comp_blocks)
    return mcu_blocks


def decode_mcus(struct: JpegStructure) -> List[List[List[List[List[int]]]]]:
    """Decode all MCUs into ``mcus[my][mx][component][block][zigzag_coef]``."""
    intervals = split_restart_intervals(struct)
    mcus: List[List[Optional[List[List[List[int]]]]]] = [
        [None for _ in range(struct.mcu_cols)] for _ in range(struct.mcu_rows)
    ]

    total = struct.total_mcus
    decoded = 0
    interval_idx = 0
    while decoded < total:
        if interval_idx >= len(intervals):
            raise JpegCodecError("scan ended before all MCUs were decoded")
        interval = intervals[interval_idx]
        reader = BitReader(interval)
        predictors = [0] * len(struct.components)
        if struct.dri_interval:
            budget = min(struct.dri_interval, total - decoded)
        else:
            budget = total - decoded
        for _ in range(budget):
            g = decoded
            my = g // struct.mcu_cols
            mx = g - my * struct.mcu_cols
            mcus[my][mx] = _decode_one_mcu(reader, struct, predictors)
            decoded += 1
        interval_idx += 1

    for my in range(struct.mcu_rows):
        for mx in range(struct.mcu_cols):
            if mcus[my][mx] is None:
                raise JpegCodecError(f"missing MCU at ({mx},{my})")
    return mcus  # type: ignore[return-value]


def _category_bits(value: int) -> Tuple[int, int]:
    """Return ``(category, encoded_bits)`` for a JPEG DC/AC coefficient.

    Positive values are their own ``s``-bit binary value; negative values use
    the JPEG complement code ``2**s - 1 + value`` (the decoder sign-extends
    patterns whose top bit is clear).
    """
    if value == 0:
        return 0, 0
    category = abs(value).bit_length()
    if value > 0:
        return category, value
    return category, (1 << category) - 1 + value


def _stuff_bytes(raw: bytes) -> bytes:
    out = bytearray()
    for b in raw:
        out.append(b)
        if b == 0xFF:
            out.append(0x00)
    return bytes(out)


def encode_cropped_scan(struct: JpegStructure,
                         mcus: List[List[List[List[List[int]]]]],
                         cx0: int, cy0: int, cw_mcu: int, ch_mcu: int) -> bytes:
    """Encode the retained MCU rectangle; one RST-delimited interval per row."""
    scan = bytearray()
    for out_row in range(ch_mcu):
        writer = BitWriter()
        predictors = [0] * len(struct.components)
        for out_col in range(cw_mcu):
            src_mcu = mcus[cy0 + out_row][cx0 + out_col]
            for ci, comp in enumerate(struct.components):
                dc_table = struct.huff_tables[(0, comp.dc_table)]
                ac_table = struct.huff_tables[(1, comp.ac_table)]
                for block in src_mcu[ci]:
                    dc = block[0]
                    diff = dc - predictors[ci]
                    cat, encoded = _category_bits(diff)
                    writer.write_huffman(dc_table, cat)
                    if cat:
                        writer.write_bits(encoded, cat)
                    predictors[ci] = dc

                    zi = 1
                    while zi < 64:
                        if block[zi] == 0:
                            run = 0
                            j = zi
                            while j < 64 and block[j] == 0:
                                run += 1
                                j += 1
                            if j == 64:
                                writer.write_huffman(ac_table, 0x00)  # EOB
                                break
                            while run >= 16:
                                writer.write_huffman(ac_table, 0xF0)  # ZRL
                                run -= 16
                            cat, encoded = _category_bits(block[j])
                            writer.write_huffman(ac_table, (run << 4) | cat)
                            if cat:
                                writer.write_bits(encoded, cat)
                            zi = j + 1
                        else:
                            cat, encoded = _category_bits(block[zi])
                            writer.write_huffman(ac_table, (0 << 4) | cat)
                            if cat:
                                writer.write_bits(encoded, cat)
                            zi += 1
        scan += _stuff_bytes(writer.align_and_bytes())
        scan += b"\xff" + bytes([0xD0 + (out_row % 8)])
    return bytes(scan)


def lossless_crop_jpeg(data: bytes, x: int, y: int, w: int, h: int) -> bytes:
    """Losslessly crop a baseline JPEG to stored-pixel rect ``(x, y, w, h)``.

    The rectangle must be aligned to the MCU grid (``x``/``w`` multiples of
    ``8 * max horizontal sampling`` and ``y``/``h`` multiples of
    ``8 * max vertical sampling``).  Source EXIF APP1 is omitted from the crop;
    the caller inserts the desired orientation EXIF.
    """
    info = parse_jpeg(data)
    mw, mh = info.mcu_width, info.mcu_height
    if x < 0 or y < 0 or w <= 0 or h <= 0:
        raise JpegCodecError("crop rectangle must have positive coordinates")
    if x + w > info.width or y + h > info.height:
        raise JpegCodecError(
            f"crop rect ({x},{y},{w},{h}) exceeds image {info.width}x{info.height}"
        )
    if x % mw != 0 or w % mw != 0 or y % mh != 0 or h % mh != 0:
        raise JpegCodecError(
            f"crop rect ({x},{y},{w},{h}) is not MCU-aligned (MCU {mw}x{mh}); "
            "lossless crop requires an aligned rectangle"
        )
    cx0, cy0 = x // mw, y // mh
    cw_mcu, ch_mcu = w // mw, h // mh

    mcus = decode_mcus(info)
    scan_payload = encode_cropped_scan(info, mcus, cx0, cy0, cw_mcu, ch_mcu)

    out = bytearray(SOI)
    dri_written = False
    for marker, raw in info.segments:
        if marker == 0xFFDA:
            continue
        if marker in (0xFFC0, 0xFFC1):
            payload = bytearray(raw[4:])
            struct.pack_into(">H", payload, 1, h)
            struct.pack_into(">H", payload, 3, w)
            out += b"\xff" + bytes([marker & 0xFF])
            out += struct.pack(">H", len(payload) + 2) + bytes(payload)
            continue
        if marker == 0xFFDD:
            out += b"\xff\xdd" + struct.pack(">H", 4) + struct.pack(">H", cw_mcu)
            dri_written = True
            continue
        if marker == 0xFFE1 and raw[4:10] == b"Exif\x00\x00":
            continue  # source EXIF replaced by the orientation step
        out += raw

    if not dri_written:
        out += b"\xff\xdd" + struct.pack(">H", 4) + struct.pack(">H", cw_mcu)

    out += info.sos_header
    out += scan_payload
    out += EOI
    return bytes(out)


def coefficient_blocks(data: bytes):
    """Return ``(structure, mcus)`` for independent coefficient verification."""
    info = parse_jpeg(data)
    return info, decode_mcus(info)
