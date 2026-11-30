"""Domain model for the acquisition roll write-back workflow.

A roll ("原卷") is a flat byte buffer. Fixed-length substreams cover windows
of that roll. Each sign-off sheet (``Submission``) hands back the complete
bytes of one substream through the existing Kaitai write-back path, while
``Approval`` records name exactly which writable bits are actually signed.
Bits that are merely echoed back without an approval stay archive background
and never propagate into the assembled roll.
"""

STATUS_DRAFT = "draft"
STATUS_PREVIEW = "preview"
STATUS_PENDING_REVIEW = "pending_review"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUS_COMMITTED = "committed"


class BitRange:
    """Inclusive bit range inside one byte, bit 0 is the least significant bit."""

    def __init__(self, byte_pos, low, high):
        if not (0 <= low <= high <= 7):
            msg = f"bit range must satisfy 0 <= low <= high <= 7, got {low}..{high}"
            raise ValueError(msg)
        self.byte_pos = byte_pos
        self.low = low
        self.high = high

    @property
    def width(self):
        return self.high - self.low + 1

    @property
    def mask(self):
        return (((1 << self.width) - 1) << self.low) & 0xFF

    def as_tuple(self):
        return (self.byte_pos, self.low, self.high)

    def __eq__(self, other):
        return isinstance(other, BitRange) and self.as_tuple() == other.as_tuple()

    def __hash__(self):
        return hash(self.as_tuple())

    def __repr__(self):
        return f"BitRange(byte_pos={self.byte_pos}, low={self.low}, high={self.high})"


class Approval:
    """A signed bit field at one substream-relative byte position.

    ``value`` is the natural field value (0 .. 2**width-1); it is shifted into
    its bit position when stored as ``bits``. Signing a value identical to the
    original roll is still a valid approval.
    """

    def __init__(self, byte_pos, low, high, value, source):
        self.bit_range = BitRange(byte_pos, low, high)
        max_value = (1 << self.bit_range.width) - 1
        if not 0 <= value <= max_value:
            msg = f"value {value} does not fit {self.bit_range.width} bits"
            raise ValueError(msg)
        self.field_value = value
        self.mask = self.bit_range.mask
        self.bits = (value << self.bit_range.low) & 0xFF
        self.source = source

    @classmethod
    def whole_byte(cls, byte_pos, value, source):
        return cls(byte_pos, 0, 7, value, source)

    @classmethod
    def high_nibble(cls, byte_pos, value, source):
        return cls(byte_pos, 4, 7, value, source)

    @classmethod
    def low_nibble(cls, byte_pos, value, source):
        return cls(byte_pos, 0, 3, value, source)

    @property
    def local_byte_pos(self):
        return self.bit_range.byte_pos

    def __repr__(self):
        return (
            f"Approval(pos={self.bit_range.byte_pos}, "
            f"bits={self.bit_range.low}..{self.bit_range.high}, "
            f"value=0x{self.field_value:X}, source={self.source!r})"
        )


class Submission:
    """One sign-off sheet: full substream bytes plus the bits it approves.

    ``parent_offset`` is relative to the enclosing view. For a top-level
    substream it is the absolute parent roll position; when ``nested_in``
    names another substream, it is relative to that substream's start and the
    volume resolves it through the nesting chain to the true parent byte.
    """

    def __init__(
        self,
        substream_id,
        payload,
        parent_offset,
        approvals,
        length=None,
        source=None,
        nested_in=None,
    ):
        self.substream_id = substream_id
        self.payload = bytes(payload)
        self.parent_offset = parent_offset
        self.approvals = list(approvals)
        self.declared_length = length if length is not None else len(self.payload)
        self.source = source if source is not None else substream_id
        self.nested_in = nested_in

        if self.declared_length != len(self.payload):
            msg = (
                f"fixed-length substream {substream_id!r} declares "
                f"{self.declared_length} bytes but payload has {len(self.payload)}"
            )
            raise ValueError(msg)


class WriteBackRecord:
    """A raw write-back record that may cross the declared substream boundary.

    Positions are substream-relative. Records reaching past the declared
    window cannot be committed automatically: the volume surfaces the
    out-of-bounds parent positions and a preview instead.
    """

    def __init__(self, record_id, substream_id, target_offset, data):
        self.record_id = record_id
        self.substream_id = substream_id
        self.target_offset = target_offset
        self.data = bytes(data)
