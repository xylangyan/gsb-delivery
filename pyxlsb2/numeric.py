"""Exact numeric evidence for XLSB literal values.

The normal reader exposes Python ``float`` values for convenience.  Amount
review, however, needs the stored form and exact value: an RK integer divided
by 100 is exactly 29/100, while a binary64 literal that displays as 0.29 is
usually not exactly 29/100.  This module keeps that distinction instead of
rounding it away.
"""

import math
import struct
from decimal import Decimal, localcontext
from fractions import Fraction


_RK_X100 = 0x01
_RK_INTEGER = 0x02

_UINT32 = struct.Struct('<I')
_INT32 = struct.Struct('<i')
_DOUBLE = struct.Struct('<d')


def _as_bytes(value):
    if isinstance(value, bytes):
        return value
    if isinstance(value, bytearray):
        return bytes(value)
    return bytes(bytearray(value))


def _hex(value):
    value = _as_bytes(value)
    result = value.hex() if hasattr(value, 'hex') else ''.join('%02x' % ord(b) for b in value)
    return result


def _bits(value):
    return ''.join(format(byte, '08b') for byte in bytearray(_as_bytes(value)))


def _is_finite(value):
    return not math.isinf(value) and not math.isnan(value)


def _fraction_to_decimal(value):
    """Convert a Fraction to an exact Decimal when the expansion terminates."""
    if value.denominator == 1:
        return Decimal(value.numerator)

    denominator = value.denominator
    twos = 0
    fives = 0
    while denominator % 2 == 0:
        denominator //= 2
        twos += 1
    while denominator % 5 == 0:
        denominator //= 5
        fives += 1
    if denominator != 1:
        return None

    scale = max(twos, fives)
    numerator = value.numerator * (10 ** scale // value.denominator)
    with localcontext() as context:
        context.prec = len(str(abs(numerator))) + scale + 2
        return Decimal(numerator).scaleb(-scale)


def _format_decimal(value):
    if value is None:
        return None
    if value == 0:
        return '0'
    text = format(value, 'f')
    if '.' in text:
        text = text.rstrip('0').rstrip('.')
    return text or '0'


class NumericEvidence(object):
    """The stored form and exact value of one numeric literal.

    Attributes:
        raw (bytes): The bytes as stored for the value.
        form (str): ``rk_integer``, ``rk_double`` or ``double``.
        value (float): The ordinary value exposed by the reader.
        fraction (fractions.Fraction): The exact stored value, when finite.
        divided_by_100 (bool): Whether the RK fX100 marker was applied.
        packed (int): The raw unsigned 32-bit RK word, or None.
        ieee_raw (bytes): The reconstructed/full 8-byte binary64 value.
        error (str): A description when the stored value was malformed.

    The ``raw_hex``/``raw_bits`` pair is the exact field bytes in storage byte
    order.  RK values additionally expose the packed word as
    ``packed_hex``/``packed_bits`` and its reconstructed binary64 value as
    ``ieee754_hex``/``ieee754_bits``.
    """

    __slots__ = ('raw', 'form', 'value', 'fraction', 'divided_by_100',
                 'packed', 'ieee_raw', 'error')

    def __init__(self, raw, form, value=None, fraction=None,
                 divided_by_100=False, packed=None, ieee_raw=None, error=None):
        self.raw = raw
        self.form = form
        self.value = value
        self.fraction = fraction
        self.divided_by_100 = divided_by_100
        self.packed = packed
        self.ieee_raw = ieee_raw
        self.error = error

    @property
    def storage(self):
        if self.form.startswith('rk_'):
            return 'rk'
        return 'double'

    @property
    def divisor(self):
        """The divisor implied by the RK fX100 flag."""
        return 100 if self.divided_by_100 else 1

    @property
    def stored_integer(self):
        """The signed 30-bit integer in an RK integer value, or None."""
        if self.form != 'rk_integer' or self.packed is None:
            return None
        integer = self.raw_int32
        if integer is None:
            return None
        return integer >> 2

    @property
    def raw_hex(self):
        return _hex(self.raw)

    @property
    def raw_bytes(self):
        return tuple(bytearray(self.raw))

    @property
    def raw_bits_hex(self):
        """The exact field bytes as hexadecimal in storage byte order."""
        return _hex(self.raw)

    @property
    def raw_bits(self):
        """The exact field bytes as a contiguous bit string."""
        return _bits(self.raw)

    @property
    def packed_bits(self):
        if self.packed is None:
            return None
        return _bits(_UINT32.pack(self.packed))

    @property
    def ieee754_bits(self):
        if self.ieee_raw is None:
            return None
        return _bits(self.ieee_raw)

    @property
    def packed_hex(self):
        if self.packed is None:
            return None
        return '%08x' % self.packed

    @property
    def packed_bits_hex(self):
        if self.packed is None:
            return None
        return '%08x' % self.packed

    @property
    def ieee754_bits_hex(self):
        return _hex(self.ieee_raw) if self.ieee_raw is not None else None

    @property
    def raw_uint32(self):
        return self.packed

    @property
    def raw_int32(self):
        if self.packed is None:
            return None
        if self.packed & 0x80000000:
            return self.packed - 0x100000000
        return self.packed

    @property
    def exact_value(self):
        """The exact value as a ``Decimal``, or None when not available."""
        if self.fraction is None:
            return None
        return _fraction_to_decimal(self.fraction)

    @property
    def exact_string(self):
        """The exact value without scientific notation."""
        return _format_decimal(self.exact_value)

    @property
    def cents(self):
        """Signed whole cents, or None when the exact value is not one."""
        if self.fraction is None:
            return None
        scaled = self.fraction * 100
        if scaled.denominator != 1:
            return None
        return scaled.numerator

    @property
    def is_whole_cents(self):
        return self.cents is not None

    def to_dict(self):
        return {
            'form': self.form,
            'storage': self.storage,
            'divided_by_100': self.divided_by_100,
            'divisor': self.divisor,
            'value': self.value,
            'exact_value': self.exact_string,
            'cents': self.cents,
            'stored_integer': self.stored_integer,
            'raw_hex': self.raw_hex,
            'raw_bits': self.raw_bits,
            'raw_bytes': list(self.raw_bytes),
            'packed_hex': self.packed_hex,
            'packed_bits': self.packed_bits,
            'raw_uint32': self.raw_uint32,
            'raw_int32': self.raw_int32,
            'ieee754_hex': self.ieee754_bits_hex,
            'ieee754_bits': self.ieee754_bits,
            'error': self.error,
        }

    def __repr__(self):
        return ('NumericEvidence(form={!r}, exact_value={!r}, '
                'divided_by_100={!r}, error={!r})').format(
                    self.form, self.exact_string, self.divided_by_100, self.error)


class RKValue(NumericEvidence):
    """An RK literal, retaining the packed word and RK kind."""

    __slots__ = ()


class DoubleValue(NumericEvidence):
    """A plain binary64 literal."""

    __slots__ = ()


def decode_rk(raw):
    """Decode a 4-byte RK value into exact numeric evidence.

    The low two bits are the RK flags: bit 0 means the value must be divided
    by 100 and bit 1 means the remaining 30 bits are a signed integer rather
    than the high 30 bits of a binary64 value.
    """
    raw = _as_bytes(raw)
    if len(raw) < 4:
        return RKValue(
            raw=raw,
            form='rk',
            error='truncated RK value: expected 4 bytes, got {}'.format(len(raw)))

    packed = _UINT32.unpack(raw[:4])[0]
    signed = _INT32.unpack(raw[:4])[0]
    divided = bool(packed & _RK_X100)

    if packed & _RK_INTEGER:
        form = 'rk_integer'
        integer = signed >> 2
        fraction = Fraction(integer, 1)
        value = float(integer)
        ieee_raw = None
    else:
        form = 'rk_double'
        ieee_raw = b'\x00\x00\x00\x00' + _UINT32.pack(packed & 0xFFFFFFFC)
        value = _DOUBLE.unpack(ieee_raw)[0]
        if _is_finite(value):
            fraction = Fraction.from_float(value)
        else:
            fraction = None

    error = None
    if divided:
        if fraction is not None:
            fraction /= 100
            value = float(fraction)
        else:
            value /= 100
    if fraction is None:
        error = 'RK value is not finite'

    return RKValue(raw=raw[:4], form=form, value=value, fraction=fraction,
                   divided_by_100=divided, packed=packed,
                   ieee_raw=ieee_raw, error=error)


def decode_double(raw):
    """Decode an 8-byte binary64 literal into exact numeric evidence."""
    raw = _as_bytes(raw)
    if len(raw) < 8:
        return DoubleValue(
            raw=raw,
            form='double',
            error='truncated binary64 value: expected 8 bytes, got {}'.format(len(raw)))

    value = _DOUBLE.unpack(raw[:8])[0]
    if _is_finite(value):
        fraction = Fraction.from_float(value)
        error = None
    else:
        fraction = None
        error = 'binary64 value is not finite'

    return DoubleValue(raw=raw[:8], form='double', value=value,
                       fraction=fraction, ieee_raw=raw[:8], error=error)
