"""Coverage checked stripe sums for archived ORC batches.

Month-end subtotals are normally taken from the stripe statistics in the
ORC footer (the "directory"), without reading the stripe bodies. A stripe
statistics entry is only trustworthy when every non-empty row group of the
column carries a ``sum`` field. When the sum is missing the stripe has to be
re-summed from its (projected) column data, or reported as an uncovered gap
when the stripe is offline. File level footer statistics may still print a
sum in that situation, so they must never be used without the per stripe
coverage check implemented here.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
from enum import Enum
from typing import BinaryIO

from .enums import TypeKind
from .reader import Reader, Stripe
from .typedescription import Decimal as DecimalType
from .typedescription import Struct
from .typedescription import TypeDescription


class CoverageError(Exception):
    """Raised when stripe data contradicts its directory statistics."""


class Source(Enum):
    """Where a stripe subtotal comes from."""

    DIRECTORY = "directory"
    RECALCULATED = "recalculated"
    MISSING = "missing"


class ZeroKind(Enum):
    """How a zero subtotal has to be interpreted."""

    NOT_ZERO = "not_zero"
    NULL_ONLY = "null_only"
    NET_ZERO = "net_zero"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class StripeCoverage:
    """Coverage information about one stripe of the checked column."""

    stripe_index: int
    row_offset: int
    rows: int
    bytes_offset: int
    bytes_length: int
    number_of_values: int
    has_null: bool
    source: Source
    subtotal: Decimal | None
    precision: int
    scale: int
    zero_kind: ZeroKind
    note: str = ""

    def formatted_subtotal(self) -> str:
        """Render the subtotal padded to the column scale, or ``"-"``."""
        if self.subtotal is None:
            return "-"
        return _format_decimal(self.subtotal, self.scale)


@dataclass(frozen=True, slots=True)
class BatchCoverage:
    """Coverage checked subtotals for every stripe in one ORC file."""

    column: str
    column_index: int
    precision: int
    scale: int
    stripes: tuple[StripeCoverage, ...]
    total: Decimal | None
    proven_subtotal: Decimal
    complete: bool
    read_stripes: tuple[int, ...]
    missing_stripes: tuple[int, ...]
    recalculated_stripes: tuple[int, ...]
    naive_file_sum: Decimal | None
    file_level_misleading: bool

    def formatted_total(self) -> str:
        """Render the batch total padded to the column scale, or ``"UNAVAILABLE"``."""
        if self.total is None:
            return "UNAVAILABLE"
        return _format_decimal(self.total, self.scale)

    def describe(self) -> str:
        """Build a human readable coverage report."""
        lines = [
            "ORC sum coverage report for column {name!r} "
            "(decimal({precision},{scale}), adopted scale {scale})".format(
                name=self.column, precision=self.precision, scale=self.scale
            )
        ]
        for stripe in self.stripes:
            line = (
                "stripe {idx} [row offset {row_offset}, {rows} rows, "
                "bytes {start}..{end}]: source={source} values={values} "
                "has_null={has_null} subtotal={subtotal}".format(
                    idx=stripe.stripe_index,
                    row_offset=stripe.row_offset,
                    rows=stripe.rows,
                    start=stripe.bytes_offset,
                    end=stripe.bytes_offset + stripe.bytes_length,
                    source=stripe.source.value,
                    values=stripe.number_of_values,
                    has_null=str(stripe.has_null).lower(),
                    subtotal=stripe.formatted_subtotal(),
                )
            )
            if stripe.zero_kind is ZeroKind.NULL_ONLY:
                line += " (null-only zero: 0 non-null values, body not read)"
            elif stripe.zero_kind is ZeroKind.NET_ZERO:
                line += " (net zero: non-null values cancel out)"
            if stripe.note:
                line += " - {note}".format(note=stripe.note)
            lines.append(line)
        if self.complete:
            lines.append(
                "batch total (unrounded, scale {scale}): {total}".format(
                    scale=self.scale, total=self.formatted_total()
                )
            )
        else:
            lines.append(
                "batch total: UNAVAILABLE (missing directory coverage on stripes {gaps}); "
                "proven subtotal from covered stripes: {proven}".format(
                    gaps=self.missing_stripes,
                    proven=_format_decimal(self.proven_subtotal, self.scale),
                )
            )
        if self.naive_file_sum is not None:
            lines.append(
                "naive file level footer sum: {naive}{flag}".format(
                    naive=_format_decimal(self.naive_file_sum, self.scale),
                    flag=(
                        " (present despite a stripe sum gap, do not use directly)"
                        if self.file_level_misleading
                        else ""
                    ),
                )
            )
        lines.append(
            "coverage: {state}, recalculated stripes: {recalc}, "
            "stripes read from body: {read}".format(
                state="complete" if self.complete else "incomplete",
                recalc=self.recalculated_stripes,
                read=self.read_stripes,
            )
        )
        return "\n".join(lines)


def _format_decimal(value: Decimal, scale: int) -> str:
    return str(value.quantize(Decimal(1).scaleb(-scale)))


def _resolve_column(
    schema: TypeDescription, column: int | str
) -> tuple[int, str, DecimalType]:
    if not isinstance(schema, Struct):
        raise TypeError("Sum coverage needs a struct schema with a decimal column")
    if isinstance(column, str):
        column_index = schema.find_column_id(column)
        column_name = column
    else:
        column_index = column
        column_name = ""
        for name, description in schema.fields.items():
            if description.column_id == column_index:
                column_name = name
                break
        if not column_name:
            raise KeyError("Column index {0} not found in schema".format(column_index))
    description = schema.fields[column_name]
    if description.kind is not TypeKind.DECIMAL or not isinstance(
        description, DecimalType
    ):
        raise TypeError(
            "Column {0!r} is {1}, sum coverage is only implemented for decimal".format(
                column_name, TypeKind(description.kind).name
            )
        )
    return column_index, column_name, description


def _directory_has_sum_gap(stripe: Stripe, column_index: int) -> bool:
    """True when a non-empty row group in the stripe lacks a sum entry."""
    entries = stripe._statistics(column_index)
    return any(
        entry.get("number_of_values", 0) > 0 and "sum" not in entry for entry in entries
    )


def _stripe_coverage(
    stripe: Stripe,
    stripe_index: int,
    column_index: int,
    precision: int,
    scale: int,
) -> StripeCoverage:
    stats = stripe[column_index].statistics
    number_of_values = stats["number_of_values"]
    has_sum_gap = _directory_has_sum_gap(stripe, column_index)
    if number_of_values == 0:
        zero_kind = ZeroKind.NULL_ONLY
        source = Source.DIRECTORY
        subtotal: Decimal | None = Decimal(0)
        note = "directory reports 0 non-null values, body skipped"
    elif not has_sum_gap:
        source = Source.DIRECTORY
        subtotal = stats["sum"]
        zero_kind = ZeroKind.NET_ZERO if subtotal == 0 else ZeroKind.NOT_ZERO
        note = "sum taken from directory statistics"
    else:
        source = Source.MISSING
        subtotal = None
        zero_kind = ZeroKind.UNKNOWN
        note = "directory sum missing, body not yet read"
    return StripeCoverage(
        stripe_index=stripe_index,
        row_offset=stripe.row_offset,
        rows=len(stripe),
        bytes_offset=stripe.bytes_offset,
        bytes_length=stripe.bytes_length,
        number_of_values=number_of_values,
        has_null=stats["has_null"],
        source=source,
        subtotal=subtotal,
        precision=precision,
        scale=scale,
        zero_kind=zero_kind,
        note=note,
    )


def coverage_report(
    fileo: BinaryIO,
    column: int | str,
    *,
    unavailable: tuple[int, ...] = (),
) -> BatchCoverage:
    """Build a coverage checked sum report for an archived ORC batch.

    The directory statistics are read first for every stripe. Stripe bodies
    are only opened for stripes whose directory sum is missing, and then
    only the selected decimal column is projected.

    :param BinaryIO fileo: a seekable binary ORC stream.
    :param int|str column: the decimal column's index or top level field name.
    :param tuple[int, ...] unavailable: stripe indices whose bodies must not
        be read; a gap on such a stripe is reported as missing coverage
        instead of a final amount.
    :return: the coverage report for the whole batch.
    :rtype: BatchCoverage
    """
    reader = Reader(fileo)
    schema = reader.schema
    column_index, column_name, description = _resolve_column(schema, column)
    precision = description.precision
    scale = description.scale

    invalid = [index for index in unavailable if not 0 <= index < reader.num_of_stripes]
    if invalid:
        raise IndexError(
            "Unavailable stripe indices {0} are outside 0..{1}".format(
                invalid, reader.num_of_stripes - 1
            )
        )

    file_stats = reader[column_index].statistics
    naive_file_sum = file_stats.get("sum")
    gap_seen = False
    projected: Reader | None = None
    read_stripes: list[int] = []
    missing_stripes: list[int] = []
    recalculated_stripes: list[int] = []
    records: list[StripeCoverage] = []
    proven_subtotal = Decimal(0)

    for stripe_index in range(reader.num_of_stripes):
        stripe = reader.read_stripe(stripe_index)
        record = _stripe_coverage(stripe, stripe_index, column_index, precision, scale)

        if record.source is Source.MISSING:
            gap_seen = True
            if stripe_index in unavailable:
                missing_stripes.append(stripe_index)
                record = replace(
                    record,
                    note="directory sum missing and stripe body is offline",
                )
            else:
                if projected is None:
                    # A projected reader only decodes the selected column
                    # and touches no stripe bodies until one is read.
                    projected = Reader(fileo, column_names=(column_name,))
                values = [row[0] for row in projected.read_stripe(stripe_index).read()]
                subtotal = Decimal(0)
                observed = 0
                for value in values:
                    if value is not None:
                        subtotal += value
                        observed += 1
                if observed != record.number_of_values:
                    raise CoverageError(
                        "Stripe {0} body has {1} non-null values but its directory "
                        "statistics claim {2}".format(
                            stripe_index, observed, record.number_of_values
                        )
                    )
                read_stripes.append(stripe_index)
                recalculated_stripes.append(stripe_index)
                record = replace(
                    record,
                    source=Source.RECALCULATED,
                    subtotal=subtotal,
                    zero_kind=(
                        ZeroKind.NET_ZERO if subtotal == 0 else ZeroKind.NOT_ZERO
                    ),
                    note="directory sum missing, re-summed from projected column",
                )

        if record.subtotal is not None:
            proven_subtotal += record.subtotal
        records.append(record)

    complete = not missing_stripes
    total = proven_subtotal if complete else None
    return BatchCoverage(
        column=column_name,
        column_index=column_index,
        precision=precision,
        scale=scale,
        stripes=tuple(records),
        total=total,
        proven_subtotal=proven_subtotal,
        complete=complete,
        read_stripes=tuple(read_stripes),
        missing_stripes=tuple(missing_stripes),
        recalculated_stripes=tuple(recalculated_stripes),
        naive_file_sum=naive_file_sum,
        file_level_misleading=gap_seen and naive_file_sum is not None,
    )
