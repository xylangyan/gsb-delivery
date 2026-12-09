"""Byte-accurate BER TLV scanning and exact value codecs.

All offsets are absolute offsets inside the volume file the bytes came from.
Half-open intervals ``[start, end)`` are used throughout.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction
from typing import Iterator, Optional, Sequence

UNIVERSAL_NAMES = {
    1: "BOOLEAN",
    2: "INTEGER",
    3: "BIT STRING",
    4: "OCTET STRING",
    5: "NULL",
    6: "OBJECT IDENTIFIER",
    7: "ObjectDescriptor",
    8: "EXTERNAL",
    9: "REAL",
    10: "ENUMERATED",
    11: "EMBEDDED PDV",
    12: "UTF8String",
    13: "RELATIVE-OID",
    16: "SEQUENCE",
    17: "SET",
    18: "NumericString",
    19: "PrintableString",
    20: "TeletexString",
    21: "VideotexString",
    22: "IA5String",
    23: "UTCTime",
    24: "GeneralizedTime",
    25: "GraphicString",
    26: "VisibleString",
    27: "GeneralString",
    28: "UniversalString",
    30: "BMPString",
}

CLASS_NAMES = {0: "U", 1: "A", 2: "C", 3: "P"}


class BERError(ValueError):
    """Raised when bytes are not a well-formed BER encoding for this tool."""


@dataclass(frozen=True)
class Tag:
    raw: bytes
    cls: int
    constructed: bool
    number: int

    @property
    def class_name(self) -> str:
        return CLASS_NAMES.get(self.cls, "?")

    @property
    def universal_name(self) -> Optional[str]:
        if self.cls == 0:
            return UNIVERSAL_NAMES.get(self.number)
        return None

    def token(self) -> str:
        """Compact path token, e.g. ``U:2`` (INTEGER) or ``C:0`` ([0])."""
        if self.cls == 0 and self.number in UNIVERSAL_NAMES:
            return f"U:{self.number}:{UNIVERSAL_NAMES[self.number].replace(' ', '_')}"
        return f"{self.class_name}:{self.number}"

    def label(self) -> str:
        if self.cls == 0 and self.number in UNIVERSAL_NAMES:
            return UNIVERSAL_NAMES[self.number]
        form = "CONSTRUCTED" if self.constructed else "PRIMITIVE"
        return f"{self.class_name}[{self.number}]{'+' if self.constructed else ''}"


@dataclass
class TLV:
    tag: Tag
    start: int
    tag_end: int
    value_start: int
    end: int
    length: int
    length_indefinite: bool = False
    content: bytes = b""
    children: Optional[list["TLV"]] = None
    parent: Optional["TLV"] = field(default=None, repr=False)
    eoc_range: Optional[tuple[int, int]] = None

    @property
    def unit_range(self) -> tuple[int, int]:
        return (self.start, self.end)

    @property
    def value_range(self) -> tuple[int, int]:
        return (self.value_start, self.end - (2 if self.length_indefinite else 0))

    @property
    def header_range(self) -> tuple[int, int]:
        return (self.start, self.value_start)

    @property
    def is_constructed(self) -> bool:
        return self.tag.constructed


def tlv_path(node: TLV, occurrence: Optional[dict[int, int]] = None) -> str:
    """Render a stable structural path with occurrence indices.

    Example: ``/U:16:SEQUENCE#0/U:2:INTEGER#0``.  Occurrence indices count
    siblings sharing the same tag token.
    """
    parts: list[str] = []
    cur: Optional[TLV] = node
    while cur is not None:
        token = cur.tag.token()
        idx = 0
        parent = cur.parent
        if parent is not None and parent.children:
            same = [c for c in parent.children if c.tag.token() == token]
            idx = same.index(cur) if cur in same else 0
        parts.append(f"{token}#{idx}")
        cur = parent
    parts.reverse()
    return "/" + "/".join(parts)


def tag_token(tag: Tag) -> str:
    return tag.token()


def parse_tag(data: bytes, pos: int, base: int = 0) -> tuple[Tag, int]:
    if pos >= len(data):
        raise BERError(f"truncated tag at offset {base + pos}")
    first = data[pos]
    cls = first >> 6
    constructed = bool(first & 0x20)
    number_low = first & 0x1F
    tag_bytes = bytearray([first])
    if number_low != 0x1F:
        return Tag(bytes(tag_bytes), cls, constructed, number_low), pos + 1
    number = 0
    p = pos + 1
    while True:
        if p >= len(data):
            raise BERError(f"truncated high-tag-number at offset {base + p}")
        octet = data[p]
        tag_bytes.append(octet)
        number = (number << 7) | (octet & 0x7F)
        p += 1
        if not (octet & 0x0080):
            break
        if len(tag_bytes) > 10:
            raise BERError("tag number encoding too long")
    return Tag(bytes(tag_bytes), cls, constructed, number), p


def parse_length(data: bytes, pos: int, base: int = 0) -> tuple[int, bool, int]:
    """Return (length, indefinite, position_after_length)."""
    if pos >= len(data):
        raise BERError(f"truncated length at offset {base + pos}")
    first = data[pos]
    if first < 0x80:
        return first, False, pos + 1
    if first == 0x80:
        return -1, True, pos + 1
    count = first & 0x7F
    if count == 0 or count > 8:
        raise BERError(f"invalid length encoding at offset {base + pos}")
    end = pos + 1 + count
    if end > len(data):
        raise BERError(f"truncated long length at offset {base + pos}")
    return int.from_bytes(data[pos + 1:end], "big"), False, end


def parse_tlv(data: bytes, pos: int = 0, base: int = 0, parse_children: bool = True) -> TLV:
    """Parse one complete TLV starting at ``pos`` in ``data``.

    ``base`` is the absolute file offset of ``data[0]``; returned ranges are
    absolute.  When ``parse_children`` is true, constructed units are fully
    parsed into :attr:`TLV.children`.
    """
    tag, after_tag = parse_tag(data, pos, base)
    length, indefinite, after_len = parse_length(data, after_tag, base)
    value_start_abs = base + after_len
    value_start_rel = after_len

    if not indefinite:
        content_end_rel = value_start_rel + length
        if content_end_rel > len(data):
            raise BERError(
                f"TLV {tag.label()} at {base + pos} declares length {length} "
                f"but only {len(data) - value_start_rel} value bytes remain"
            )
        end_abs = base + content_end_rel
        content = data[value_start_rel:content_end_rel]
        node = TLV(
            tag=tag,
            start=base + pos,
            tag_end=base + after_tag,
            value_start=value_start_abs,
            end=end_abs,
            length=length,
            content=content,
        )
        if tag.constructed and parse_children:
            node.children = parse_children_of(content, value_start_abs, node)
        return node

    # Indefinite length (BER): value is a sequence of TLVs terminated by EOC.
    rel = value_start_rel
    children: list[TLV] = []
    eoc_rel: Optional[tuple[int, int]] = None
    while True:
        if rel + 2 > len(data):
            raise BERError(f"indefinite TLV {tag.label()} at {base + pos} has no EOC")
        if data[rel] == 0x00 and data[rel + 1] == 0x00:
            eoc_rel = (rel, rel + 2)
            rel += 2
            break
        child = parse_tlv(data, rel, base, parse_children=parse_children)
        child.parent = None  # set below via parse_children_of path
        children.append(child)
        rel = child.end - base
    end_abs = base + rel
    node = TLV(
        tag=tag,
        start=base + pos,
        tag_end=base + after_tag,
        value_start=value_start_abs,
        end=end_abs,
        length=-1,
        length_indefinite=True,
        content=b"",
        children=children if parse_children else None,
        eoc_range=(base + eoc_rel[0], base + eoc_rel[1]) if eoc_rel else None,
    )
    if parse_children:
        for child in children:
            child.parent = node
    return node


def parse_children_of(content: bytes, content_base: int, parent: TLV) -> list[TLV]:
    children: list[TLV] = []
    pos = 0
    while pos < len(content):
        child = parse_tlv(content, pos, content_base, parse_children=True)
        child.parent = parent
        children.append(child)
        pos = child.end - content_base
    return children


def parse_tlv_tree(data: bytes, base: int = 0) -> list[TLV]:
    """Parse every top-level TLV in ``data`` with full descendant trees."""
    roots: list[TLV] = []
    pos = 0
    while pos < len(data):
        node = parse_tlv(data, pos, base, parse_children=True)
        roots.append(node)
        pos = node.end - base
    return roots


def iter_tlv_headers(data: bytes, base: int = 0) -> Iterator[dict]:
    """Yield header-only descriptors for top-level TLVs without parsing values.

    Each descriptor contains the absolute ranges and tag/length metadata but
    no content bytes.  This is the bounded-memory walker used for large sealed
    volumes.
    """
    pos = 0
    while pos < len(data):
        tag, after_tag = parse_tag(data, pos, base)
        length, indefinite, after_len = parse_length(data, after_tag, base)
        value_start = base + after_len
        if indefinite:
            end = None
            yield {
                "tag": tag,
                "start": base + pos,
                "tag_end": base + after_tag,
                "value_start": value_start,
                "end": None,
                "length": -1,
                "indefinite": True,
            }
            return
        end = value_start + length
        yield {
            "tag": tag,
            "start": base + pos,
            "tag_end": base + after_tag,
            "value_start": value_start,
            "end": end,
            "length": length,
            "indefinite": False,
        }
        pos = end - base


# ---------------------------------------------------------------------------
# Exact value codecs
# ---------------------------------------------------------------------------


def decode_integer(content: bytes) -> int:
    """BER INTEGER (X.690 8.3): two's-complement big-endian exact integer."""
    if len(content) == 0:
        raise BERError("INTEGER has empty content")
    return int.from_bytes(content, byteorder="big", signed=True)


@dataclass(frozen=True)
class ExactReal:
    value: Fraction
    encoding_family: str  # "binary" | "decimal" | "zero-empty"
    canonical_text: str
    original_text: Optional[str] = None

    @property
    def finite(self) -> bool:
        return True

    def naive_float_text(self) -> str:
        """Ordinary float rendering of the exact value (the trap comparator)."""
        return repr(float(self.value))


@dataclass(frozen=True)
class SpecialReal:
    kind: str  # "positive_infinity" | "negative_infinity" | "nan" | "negative_zero"

    @property
    def finite(self) -> bool:
        return False

    def naive_float_text(self) -> str:
        return {
            "positive_infinity": "inf",
            "negative_infinity": "-inf",
            "nan": "nan",
            "negative_zero": "-0.0",
        }[self.kind]


RealValue = ExactReal | SpecialReal

# Safety bounds for exact rational expansion.  Measurement encodings in scope
# use small exponents and mantissas; the Free ASN.1 compliance suite contains
# deliberately astronomical exponent fields (tc15/tc17) whose exact Fraction
# would never terminate.  Such encodings are rejected as not confirmable within
# the workbench's exact-value budget rather than hanging.
MAX_EXPONENT_ABS = 4096
MAX_MANTISSA_BYTES = 256

SPECIAL_KINDS = {
    0x40: "positive_infinity",
    0x41: "negative_infinity",
    0x42: "nan",
    0x43: "negative_zero",
}


def _parse_exact_decimal(text: str) -> Fraction:
    """Parse ISO 6093 NR1/NR2/NR3 decimal text into an exact Fraction."""
    s = text.strip()
    if not s:
        raise BERError("empty decimal REAL text")
    sign = 1
    if s[0] in "+-":
        if s[0] == "-":
            sign = -1
        s = s[1:]
    exponent = 0
    if s and s[-1] in "eE":
        raise BERError("malformed decimal REAL exponent")
    for marker in ("e", "E"):
        if marker in s:
            mantissa, exp_text = s.split(marker, 1)
            exp_text = exp_text.strip()
            if not exp_text:
                raise BERError("malformed decimal REAL exponent")
            exponent = int(exp_text)
            s = mantissa
            break
    if "." in s:
        whole, frac = s.split(".", 1)
        if not whole.isdigit() or not frac.isdigit():
            raise BERError(f"malformed decimal REAL digits: {text!r}")
        digits = whole + frac
        scale = 10 ** len(frac)
        mantissa = int(digits) if digits else 0
        value = Fraction(sign * mantissa, scale)
    else:
        if not s.isdigit():
            raise BERError(f"malformed decimal REAL digits: {text!r}")
        value = Fraction(sign * int(s))
    if exponent:
        value *= Fraction(10) ** exponent
    return value


def decode_real(content: bytes) -> RealValue:
    """Decode a BER REAL to an exact :class:`Fraction` or a special value.

    The wire rules mirror X.690 8.5 (and the decoder shipped in this
    workspace's ``asn1`` package), but unlike that decoder no ``float`` is
    produced for finite values.
    """
    if len(content) == 0:
        return ExactReal(Fraction(0), "zero-empty", "0")

    info = content[0]

    # Special values are indicated by a first octet in 0x40..0x43 (top two
    # bits 01).  The reference decoder honors the indicator even when the value
    # block contains extra octets (compliance vector tc8).
    if (info & 0xC0) == 0x40:
        if info in SPECIAL_KINDS:
            return SpecialReal(SPECIAL_KINDS[info])
        raise BERError(f"invalid REAL special value indicator 0x{info:02x}")

    # Decimal encoding: top two bits are 00.
    if (info & 0xC0) == 0x00:
        nr = info & 0x3F
        if nr not in (0x01, 0x02, 0x03):
            raise BERError(f"invalid decimal REAL NR form: {nr}")
        original = content[1:].decode("ascii")
        exact = _parse_exact_decimal(original)
        return ExactReal(exact, "decimal", _fraction_canonical(exact), original)

    # The binary encoding flag (bit 8 / 0x80) must be set otherwise.
    if not (info & 0x80):
        raise BERError(f"unrecognized REAL first octet 0x{info:02x}")

    # Binary encoding per X.690 8.5.7.
    negative = bool(info & 0x40)
    base_bits = (info & 0x30) >> 4
    if base_bits == 0x03:
        raise BERError("reserved REAL base encoding (11)")
    base = (2, 8, 16)[base_bits]
    scaling = (info & 0x0C) >> 2
    exponent_fmt = info & 0x03

    if exponent_fmt == 0x00:
        exponent_bytes = content[1:2]
        used = 1
    elif exponent_fmt == 0x01:
        exponent_bytes = content[1:3]
        used = 2
    elif exponent_fmt == 0x02:
        exponent_bytes = content[1:4]
        used = 3
    else:
        if len(content) < 2:
            raise BERError("binary REAL exponent length octet missing")
        exponent_count = content[1]
        if exponent_count == 0:
            raise BERError("binary REAL exponent byte count is zero")
        exponent_bytes = content[2:2 + exponent_count]
        used = 1 + exponent_count
    if len(exponent_bytes) == 0:
        raise BERError("binary REAL exponent is empty")
    exponent = decode_integer(exponent_bytes)
    if abs(exponent) > MAX_EXPONENT_ABS:
        raise BERError(
            f"REAL exponent magnitude {exponent} exceeds exact decoder bound {MAX_EXPONENT_ABS}"
        )

    mantissa_bytes = content[used + 1:]
    if len(mantissa_bytes) > MAX_MANTISSA_BYTES:
        raise BERError(
            f"REAL mantissa is {len(mantissa_bytes)} octets; exact decoder bound is {MAX_MANTISSA_BYTES}"
        )
    if len(mantissa_bytes) == 0:
        mantissa = 0
    else:
        mantissa = int.from_bytes(mantissa_bytes, "big", signed=False)
    if negative:
        mantissa = -mantissa
    mantissa *= 2 ** scaling
    exact = Fraction(mantissa) * Fraction(base) ** exponent
    return ExactReal(exact, "binary", _fraction_canonical(exact))


def _fraction_canonical(value: Fraction) -> str:
    if value.denominator == 1:
        return str(value.numerator)
    return f"{value.numerator}/{value.denominator}"


def decode_octet_string_payload(node_or_content) -> bytes:
    """Return the original payload of an OCTET STRING.

    Primitive OCTET STRING content is the payload directly.  Constructed OCTET
    STRINGs (BER segmentation) concatenate the content octets of their
    primitive segments in order; the caller still retains the complete unit
    range of the constructed TLV for verification.
    """
    if isinstance(node_or_content, bytes):
        return node_or_content
    node = node_or_content
    if not node.tag.constructed:
        return node.content
    parts: list[bytes] = []
    for child in node.children or []:
        if child.tag.number != 4 or child.tag.cls != 0:
            raise BERError("constructed OCTET STRING contains non-OCTET STRING segment")
        parts.append(decode_octet_string_payload(child))
    return b"".join(parts)


def sha256_hex(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def hex_preview(data: bytes, limit: int = 48) -> str:
    return data[:limit].hex() + ("..." if len(data) > limit else "")
