"""Temperature log volumes stored as bit-level delta codes.

A temperature log ("volume") is a sequence of records. Each record is either a
delta sample, whose value is the change in the running cumulative temperature,
or an absolute report, which resets the running cumulative value back to a
known baseline. Deltas are unsigned exponential-Golomb codes (the ``ue``
dtype); absolute reports use a fixed-width unsigned field. Padding up to the
shift's alignment boundary follows an absolute report, and, when the shift
format asks for it, delta records too (after every delta or periodically).

Everything in this module is addressed in *bits*, including the record
positions handed to operators: the old volume is read-only and the queries
already opened against it use the original record numbers and original bit
sections, so those must never be renumbered or shifted by a correction. A
correction produces a new, separately readable volume plus a mapping between
the two.

A correction can make a bit position and the cumulative value re-converge at
different records: an intermediate alignment can absorb a position shift while
the cumulative value only settles at a later absolute report. A suffix is
therefore reused only once its position, its format and its cumulative state
are all confirmed again, so a local correction in a long volume never
re-decodes a confirmed tail.
"""

from __future__ import annotations

import dataclasses
from typing import BinaryIO

from bitstring import BitArray, Bits, ReadError, Reader

__all__ = [
    "ShiftFormat",
    "Record",
    "ParsedVolume",
    "TemperatureVolume",
    "CorrectionOrder",
    "CorrectionResult",
    "RecordMapping",
    "LegacyQuery",
    "correct",
    "apply_corrections",
    "ue_code",
    "ue_code_length",
    "IncompleteTailError",
]


class IncompleteTailError(ReadError):
    """Raised when a volume ends part-way through a record's bit code."""


def ue_code(value: int) -> Bits:
    """Return the unsigned exponential-Golomb code for ``value`` as a :class:`Bits`."""
    if value < 0:
        raise ValueError(f"Unsigned exponential-Golomb codes are non-negative, received {value}.")
    return Bits(ue=value)


def ue_code_length(value: int) -> int:
    """Return the bit length of the unsigned exponential-Golomb code for ``value``."""
    if value < 0:
        raise ValueError(f"Unsigned exponential-Golomb codes are non-negative, received {value}.")
    return 2 * (value + 1).bit_length() - 1


@dataclasses.dataclass(frozen=True)
class ShiftFormat:
    """The format in force for a shift (the "当班格式").

    ``absolute_width`` is the bit width of an absolute report's value field and
    ``alignment`` is the boundary, in bits, that padding closes up to. Padding
    always follows an absolute report. Delta padding is controlled in three
    equivalent-in-spirit ways:

    * ``pad_deltas=True`` pads after every delta; a code that grows or shrinks
      then stays inside its own slot, so later bit positions never move.
    * by default (``pad_deltas=False``) deltas are packed tightly and only
      absolute reports align, so a length change carries a real bit shift up to
      the next absolute report.
    * ``align_every`` pads only after every Nth delta (it overrides
      ``pad_deltas``), giving intermediate alignment points that can absorb a
      shift before a later absolute report restores the cumulative value.
    """

    absolute_width: int
    alignment: int
    pad_deltas: bool = False
    align_every: int | None = None

    def __post_init__(self) -> None:
        if self.absolute_width <= 0:
            raise ValueError(f"The absolute value width must be positive, received {self.absolute_width}.")
        if self.alignment <= 0:
            raise ValueError(f"The alignment boundary must be positive, received {self.alignment}.")
        if self.align_every is not None and self.align_every <= 0:
            raise ValueError(f"align_every must be positive, received {self.align_every}.")

    def padding_after(self, pos: int) -> int:
        """Number of zero padding bits needed at ``pos`` to reach a boundary."""
        return (-pos) % self.alignment

    def aligns_after(self, kind: str, record_number: int | None = None) -> bool:
        """Whether padding to the boundary follows a record.

        Absolute reports always align. For a delta, periodic alignment applies
        when ``align_every`` is set, otherwise the ``pad_deltas`` flag decides.
        """
        if kind == "absolute":
            return True
        if self.align_every is not None:
            if record_number is None:
                raise ValueError("A record number is needed for periodic delta alignment.")
            return (record_number + 1) % self.align_every == 0
        return self.pad_deltas

    @property
    def marker(self) -> Bits:
        """The single-bit marker that introduces an absolute report."""
        return Bits("0b1")

    @property
    def delta_marker(self) -> Bits:
        """The single-bit marker that introduces a delta record."""
        return Bits("0b0")


@dataclasses.dataclass(frozen=True)
class Record:
    """One parsed record.

    Positions are bit offsets into the volume: ``start`` is the marker bit,
    ``body_start`` the first value bit, ``body_end`` the bit just after the
    value code and ``end`` the bit after the record's closing padding. The
    cumulative value in effect *after* the record is ``cumulative``.
    """

    record_number: int
    kind: str  # 'delta' or 'absolute'
    start: int
    body_start: int
    body_end: int
    end: int
    value: int
    cumulative: int

    @property
    def padding_bits(self) -> int:
        """Zero padding bits between the value code and the next record."""
        return self.end - self.body_end

    @property
    def is_absolute(self) -> bool:
        return self.kind == "absolute"


def _next_record(reader: Reader, fmt: ShiftFormat, record_number: int,
                 cumulative: int) -> tuple[Record, int]:
    """Parse one record at the reader's position, returning it and the new cumulative."""
    start = reader.pos
    marker = reader.read_value("bool")
    if marker:
        body_start = reader.pos
        value = reader.read_value(f"u{fmt.absolute_width}")
        body_end = reader.pos
        cumulative = value
        kind = "absolute"
    else:
        body_start = reader.pos
        value = reader.read_value("ue")
        body_end = reader.pos
        cumulative += value
        kind = "delta"
    padding = reader.align(fmt.alignment) if fmt.aligns_after(kind, record_number) else 0
    end = reader.pos
    return Record(record_number, kind, start, body_start, body_end, end, value, cumulative), cumulative


class ParsedVolume:
    """The result of parsing a volume: records plus any trailing unparseable bits.

    ``trailing_bits`` are bits left after the last complete record that do not
    form a whole record. They are deliberately not assigned a record number, so
    a partial code at the tail cannot be reopened as if it were a record: the
    boundaries already verified before it stay valid and can still be used.
    """

    __slots__ = ("fmt", "records", "trailing_start", "trailing_bits", "total_bits")

    def __init__(self, fmt: ShiftFormat, records: list[Record],
                 trailing_start: int, trailing_bits: Bits, total_bits: int) -> None:
        self.fmt = fmt
        self.records = records
        self.trailing_start = trailing_start
        self.trailing_bits = trailing_bits
        self.total_bits = total_bits

    @property
    def complete_end(self) -> int:
        """Bit position just after the last complete record."""
        return self.records[-1].end if self.records else 0

    def record(self, record_number: int) -> Record:
        """Return the record with the given original record number."""
        if not 0 <= record_number < len(self.records):
            raise IndexError(f"Record number {record_number} does not exist; "
                             f"the volume has {len(self.records)} records (0..{len(self.records) - 1}).")
        return self.records[record_number]

    def absolutes_passed(self, start: int, end: int) -> list[Record]:
        """Absolute reports whose record lies at or after ``start`` and before ``end``."""
        return [rec for rec in self.records
                if rec.is_absolute and start <= rec.record_number < end]

    def readings(self) -> list[int]:
        """The cumulative reading handed to the operator after each record."""
        return [rec.cumulative for rec in self.records]

    def __len__(self) -> int:
        return len(self.records)

    def __iter__(self):
        return iter(self.records)


class TemperatureVolume:
    """A temperature log volume held as an unaligned bitstring.

    Construct from an existing bitstring with :meth:`parse`, or build a new one
    with :meth:`build`. The parsed layout is kept so that corrections can reuse
    confirmed sections instead of re-decoding them.
    """

    __slots__ = ("fmt", "bits", "parsed", "name")

    def __init__(self, fmt: ShiftFormat, bits: Bits, parsed: ParsedVolume,
                 name: str = "volume") -> None:
        self.fmt = fmt
        self.bits = bits
        self.parsed = parsed
        self.name = name

    # ----- Construction -----

    @classmethod
    def parse(cls, fmt: ShiftFormat, bits: Bits, name: str = "volume",
              *, allow_incomplete_tail: bool = False) -> "TemperatureVolume":
        """Parse ``bits`` as a temperature volume in ``fmt``.

        A code that runs off the end, or a partial absolute field, raises
        :class:`IncompleteTailError` unless ``allow_incomplete_tail`` is true,
        in which case a volume is returned whose parsed layout carries the
        incomplete bits as a numbered-less tail. Either way the records already
        parsed remain available, and the incomplete bits are reported rather
        than given a record number.
        """
        reader = Reader(bits)
        records: list[Record] = []
        cumulative = 0
        record_number = 0
        try:
            while not reader.at_end:
                record_start = reader.pos
                record, cumulative = _next_record(reader, fmt, record_number, cumulative)
                records.append(record)
                record_number += 1
        except (ReadError, ValueError) as err:
            # A short code raises ReadError; alignment padding running off the
            # end raises ValueError. Either way the last record is incomplete.
            # Its marker may already be consumed, so the tail starts where that
            # record began, not at the reader's position.
            trailing_start = record_start
            parsed = ParsedVolume(fmt, records, trailing_start,
                                  bits[trailing_start:len(bits)], len(bits))
            if not allow_incomplete_tail:
                error = IncompleteTailError(
                    f"The volume ends with {len(bits) - trailing_start} bits at position "
                    f"{trailing_start} that do not complete a record, so they take no record "
                    f"number. {len(records)} record(s) were parsed before them.")
                error.parsed = parsed
                error.__cause__ = err
                raise error
            return cls(fmt, bits, parsed, name)
        parsed = ParsedVolume(fmt, records, len(bits), Bits(), len(bits))
        return cls(fmt, bits, parsed, name)

    @classmethod
    def build(cls, fmt: ShiftFormat, entries: list[tuple[str, int]],
              name: str = "volume") -> "TemperatureVolume":
        """Build a volume from ``(kind, value)`` entries; kind is ``'delta'`` or ``'absolute'``."""
        out = BitArray()
        for record_number, (kind, value) in enumerate(entries):
            if kind == "delta":
                if value < 0:
                    raise ValueError(f"Delta values are non-negative unsigned codes, received {value}.")
                out.append(fmt.delta_marker)
                out.append(ue_code(value))
            elif kind == "absolute":
                if not 0 <= value < (1 << fmt.absolute_width):
                    raise ValueError(
                        f"Absolute value {value} does not fit in {fmt.absolute_width} bits.")
                out.append(fmt.marker)
                out.append(Bits(f"u{fmt.absolute_width}={value}"))
            else:
                raise ValueError(f"Unknown record kind {kind!r}; use 'delta' or 'absolute'.")
            if fmt.aligns_after(kind, record_number):
                out.append(Bits.from_zeros(fmt.padding_after(len(out))))
        return cls.parse(fmt, Bits(out), name)

    @classmethod
    def from_file(cls, fmt: ShiftFormat, source: str | BinaryIO,
                  name: str = "volume") -> "TemperatureVolume":
        """Read and parse a volume previously written with :meth:`to_file`."""
        return cls.parse(fmt, Bits.from_file(source), name)

    def to_file(self, f: BinaryIO) -> None:
        """Write the volume's bits, padding with zero bits to a whole byte."""
        self.bits.to_file(f)

    # ----- Legacy queries -----

    def open_query(self, record_number: int) -> "LegacyQuery":
        """Open a read-only query at an original record number and original bit section."""
        record = self.parsed.record(record_number)
        return LegacyQuery(self.name, record, self.parsed.readings()[record_number])

    def reading_at(self, record_number: int) -> int:
        """The cumulative reading handed to the operator for an original record number."""
        return self.parsed.record(record_number).cumulative


class LegacyQuery:
    """A query opened against a volume before it was corrected.

    It captures the original record number, the original bit section and the
    reading the duty officer was given at the time. None of these move when a
    correction creates a new volume: the old volume stays readable exactly as
    it was.
    """

    __slots__ = ("volume_name", "record_number", "old_start", "old_end", "reading")

    def __init__(self, volume_name: str, record: Record, reading: int) -> None:
        self.volume_name = volume_name
        self.record_number = record.record_number
        self.old_start = record.start
        self.old_end = record.end
        self.reading = reading

    def __repr__(self) -> str:
        return (f"LegacyQuery(volume={self.volume_name!r}, record={self.record_number}, "
                f"old_bits=[{self.old_start}:{self.old_end}], reading={self.reading})")


@dataclasses.dataclass(frozen=True)
class CorrectionOrder:
    """An order correcting one delta to a new value.

    ``record_number`` is the original record number and ``new_delta`` must
    differ from the current delta (there is nothing to correct otherwise). A
    chain of orders may be given with :func:`apply_corrections`.
    """

    record_number: int
    new_delta: int

    def validate_on(self, volume: TemperatureVolume) -> Record:
        record = volume.parsed.record(self.record_number)
        if not record.kind == "delta":
            raise ValueError(f"Record {self.record_number} is an absolute report, "
                             "which already sets a known baseline and cannot be delta-corrected.")
        if self.new_delta == record.value:
            raise ValueError(f"Record {self.record_number} already has delta {self.new_delta}; "
                             "a correction must change the value.")
        if self.new_delta < 0:
            raise ValueError(f"Delta values are non-negative unsigned codes, received {self.new_delta}.")
        return record


@dataclasses.dataclass(frozen=True)
class RecordMapping:
    """Where one original record lands in the corrected volume.

    The ``*_start``/``*_end`` spans cover the whole record (marker through
    padding); the ``*_body_*`` positions bracket just the value code, which is
    the section the correction sheet quotes as the body text.
    """

    record_number: int
    kind: str
    old_start: int
    old_end: int
    new_start: int
    new_end: int
    old_body_start: int
    old_body_end: int
    new_body_start: int
    new_body_end: int
    value: int
    old_cumulative: int
    new_cumulative: int

    @property
    def shifted_by(self) -> int:
        """Bit offset of the new start relative to the old one."""
        return self.new_start - self.old_start


@dataclasses.dataclass(frozen=True)
class CorrectionResult:
    """The corrected volume and the proof of how it lines up with the old one."""

    order: CorrectionOrder
    old_volume: TemperatureVolume
    new_volume: TemperatureVolume
    mappings: list[RecordMapping]
    readings_changed: range
    positions_shifted: range
    absolutes_passed: list[Record]
    reuse_from_record: int
    tail_position_preserved: bool

    def mapping_for(self, record_number: int) -> RecordMapping:
        for mapping in self.mappings:
            if mapping.record_number == record_number:
                return mapping
        raise IndexError(f"No mapping for record {record_number}.")

    @property
    def affected(self) -> range:
        """Alias for the records whose operator readings actually changed."""
        return self.readings_changed

    def report(self) -> str:
        """A human-readable correction note: old/new positions, anchors, ranges."""
        corrected = self.mapping_for(self.order.record_number)

        def span(records: range) -> str:
            return f"{records.start}..{records.stop - 1}" if records else "none"

        lines = [
            f"Correction of record {self.order.record_number} on {self.old_volume.name!r}:",
            f"  body old bits [{corrected.old_body_start}:{corrected.old_body_end}] -> "
            f"new bits [{corrected.new_body_start}:{corrected.new_body_end}]",
            f"  records whose operator readings actually change and must be re-issued: "
            f"{span(self.readings_changed)}",
            f"  records whose bit position moves: {span(self.positions_shifted)}",
            "  absolute reports crossed:",
        ]
        if self.absolutes_passed:
            for anchor in self.absolutes_passed:
                lines.append(f"    record {anchor.record_number} at old bit {anchor.start} "
                             f"(value {anchor.value})")
        else:
            lines.append("    none before the end of the volume")
        if self.reuse_from_record < len(self.mappings):
            lines.append(f"  suffix reused without re-decoding from record {self.reuse_from_record}")
        else:
            lines.append("  no suffix was reusable: every record was rebuilt")
        if self.tail_position_preserved is False and self.new_volume.parsed.trailing_bits:
            lines.append("  an incomplete tail follows the records and keeps no record number")
        return "\n".join(lines)


def _closure_points(volume: TemperatureVolume, order: CorrectionOrder) -> tuple[int, int]:
    """Return (closing absolute record, first record after it).

    The cumulative error opened by a delta is stopped by the next absolute
    report, whose reading is the same fixed baseline in both volumes. With no
    absolute report following, the error runs to the end of the records.
    """
    parsed = volume.parsed
    first = order.record_number
    closing_absolute = next((rec.record_number for rec in parsed.records
                             if rec.is_absolute and rec.record_number > first),
                            len(parsed.records))
    return closing_absolute, min(closing_absolute + 1, len(parsed.records))


def correct(volume: TemperatureVolume, order: CorrectionOrder) -> CorrectionResult:
    """Apply one delta correction, producing a new readable volume.

    The old volume is not modified. The delta code changes length (for example
    a delta of 0, code ``1`` in one bit, corrected to 1, code ``010`` in three
    bits), which shifts every following bit start until alignment padding
    absorbs the difference. Cumulative readings are corrected until the next
    absolute report resets the baseline, after which values match again even if
    positions are still offset.

    Only the records up to re-convergence are rebuilt. From the first record
    whose bit position, format and cumulative state are all confirmed again,
    the old records are reused as-is and their bits are copied verbatim, so a
    local correction in a long volume never re-decodes the confirmed tail.
    Matching starts alone or matching values alone are not enough to stop.
    """
    target = order.validate_on(volume)
    fmt = volume.fmt
    parsed = volume.parsed
    record_count = len(parsed.records)
    closing_absolute, cumulative_closed_at = _closure_points(volume, order)
    first_affected = order.record_number

    rebuilt = BitArray()
    window_records: list[Record] = []
    new_cumulative = parsed.record(first_affected - 1).cumulative if first_affected > 0 else 0
    reuse_from_record = record_count

    for index in range(first_affected, record_count):
        old_record = parsed.record(index)
        local_start = len(rebuilt)
        new_start = target.start + local_start
        # new_cumulative is the state in force before this record; compare it
        # with the state the old stream had before the same record.
        old_cumulative_before = parsed.record(index - 1).cumulative if index > 0 else 0
        if (index >= cumulative_closed_at
                and new_start == old_record.start
                and new_cumulative == old_cumulative_before):
            reuse_from_record = index
            break

        kind = old_record.kind
        value = order.new_delta if index == order.record_number else old_record.value
        rebuilt.append(fmt.marker if kind == "absolute" else fmt.delta_marker)
        body_start = target.start + len(rebuilt)
        if kind == "absolute":
            rebuilt.append(Bits(f"u{fmt.absolute_width}={value}"))
            new_cumulative = value
        else:
            rebuilt.append(ue_code(value))
            new_cumulative += value
        body_end = target.start + len(rebuilt)
        if fmt.aligns_after(kind, index):
            # Padding aligns the absolute stream position, not the local window.
            rebuilt.append(Bits.from_zeros(fmt.padding_after(target.start + len(rebuilt))))
        end = target.start + len(rebuilt)
        window_records.append(
            Record(index, kind, new_start, body_start, body_end, end, value, new_cumulative))

    # The prefix is untouched and the converged suffix is reused as-is, so its
    # records keep their exact positions and cumulative state without decoding.
    new_records = parsed.records[:first_affected] + window_records + \
        parsed.records[reuse_from_record:]

    new_bits = BitArray()
    new_bits.append(volume.bits[:target.start])
    new_bits.append(rebuilt)
    suffix_old_start = (parsed.record(reuse_from_record).start
                        if reuse_from_record < record_count else parsed.complete_end)
    new_bits.append(volume.bits[suffix_old_start:parsed.complete_end])

    # The incomplete tail holds no record number. Its absolute position is only
    # preserved when the stream had re-converged; otherwise it follows the rebuild.
    tail_position_preserved = reuse_from_record < record_count
    if len(parsed.trailing_bits):
        new_bits.append(parsed.trailing_bits)
    new_trailing_start = (parsed.trailing_start if tail_position_preserved
                          else target.start + len(rebuilt))
    new_parsed = ParsedVolume(fmt, new_records, new_trailing_start,
                              parsed.trailing_bits, len(new_bits))
    new_volume = TemperatureVolume(fmt, Bits(new_bits), new_parsed,
                                   f"{volume.name}-corrected")

    if len(new_records) != record_count:
        raise RuntimeError("Internal error: a correction must not add or remove records.")

    mappings: list[RecordMapping] = []
    for old_record, new_record in zip(parsed.records, new_records):
        mappings.append(RecordMapping(
            old_record.record_number, old_record.kind,
            old_record.start, old_record.end,
            new_record.start, new_record.end,
            old_record.body_start, old_record.body_end,
            new_record.body_start, new_record.body_end,
            new_record.value, old_record.cumulative, new_record.cumulative))

    # Independent verification of the two independent convergence conditions.
    for index in range(first_affected, record_count):
        mapping = mappings[index]
        if index < closing_absolute:
            if mapping.new_cumulative == mapping.old_cumulative:
                raise RuntimeError(
                    f"Internal error: reading of record {index} unexpectedly matched before the "
                    "closing absolute report.")
        elif mapping.new_cumulative != mapping.old_cumulative:
            raise RuntimeError(
                f"Internal error: reading of record {index} stayed wrong after the absolute report.")
        if index >= reuse_from_record:
            if mapping.new_start != mapping.old_start:
                raise RuntimeError(
                    f"Internal error: reused suffix record {index} did not keep its old position.")
    if reuse_from_record < record_count:
        reused_old = volume.bits[parsed.record(reuse_from_record).start:parsed.complete_end]
        reused_new = new_volume.bits[new_records[reuse_from_record].start:new_parsed.complete_end]
        if reused_old != reused_new:
            raise RuntimeError("Internal error: the reused suffix was not bit-for-bit identical.")

    shifted = [m.record_number for m in mappings if m.new_start != m.old_start]
    positions_shifted = (range(shifted[0], shifted[-1] + 1) if shifted
                         else range(first_affected, first_affected))

    return CorrectionResult(
        order, volume, new_volume, mappings,
        range(first_affected, closing_absolute),
        positions_shifted,
        parsed.absolutes_passed(first_affected, cumulative_closed_at),
        reuse_from_record, tail_position_preserved)


def apply_corrections(volume: TemperatureVolume,
                      orders: list[CorrectionOrder]) -> tuple[TemperatureVolume, list[CorrectionResult]]:
    """Apply a chain of correction orders in order.

    Record numbers are preserved by every correction, so each order keeps
    addressing the same original record number even after earlier orders have
    shifted bit positions. Returns the final volume and one
    :class:`CorrectionResult` per order.
    """
    results: list[CorrectionResult] = []
    current = volume
    for order in orders:
        result = correct(current, order)
        results.append(result)
        current = result.new_volume
    return current, results
