import math

from agate.aggregations.base import Aggregation
from agate.aggregations.has_nulls import HasNulls
from agate.columns import null_handler
from agate.data_types import Number, TimeDelta
from agate.exceptions import DataTypeError
from agate.utils import Quantiles
from agate.warns import warn_null_calculation

#: CDF percentile rule with exact (integer) rank arithmetic.
CDF_RULE = 'cdf'

#: CDF percentile rule as implemented before the floating-point fix.
LEGACY_CDF_RULE = 'cdf-legacy'

#: Tie ordering used when restoring records from compressed archives.
SOURCE_TIE_ORDERING = 'value, source number, original index'


def percentile_ranks(n, percentile):
    """
    Return the one-based ranks of the CDF *percentile* among *n* values.

    A pair ``(low, high)`` is returned. When the two ranks are equal the
    percentile is taken from that single record. When they differ the
    percentile is the midpoint of the two records. The zeroth and hundredth
    percentiles are handled by the caller as the minimum and maximum.

    Whether the percentile position ``n * percentile / 100`` is a whole number
    is decided with integer arithmetic, so that positions such as
    ``100 * 29 / 100`` are not misread as 28.9999... due to floating-point.
    """
    if n <= 0:
        raise ValueError('percentile_ranks requires at least one value')

    scaled = n * percentile

    if scaled % 100 == 0:
        k = scaled // 100
        low = max(1, k)
        high = min(n, k + 1)
    else:
        rank = max(1, min(n, (scaled + 99) // 100))
        low = high = rank

    return low, high


def _legacy_percentile_ranks(n, percentile):
    """
    Reproduce the pre-fix rank rule, including its floating-point behavior.

    Only used to re-open daily reports that were published under the old
    calculation rule.
    """
    k = n * (float(percentile) / 100)

    low = max(1, int(math.ceil(k)))
    high = min(n, int(math.floor(k + 1)))

    return low, high


def _resolve_ranks(n, percentile, rule):
    if rule == LEGACY_CDF_RULE:
        return _legacy_percentile_ranks(n, percentile)

    return percentile_ranks(n, percentile)


class Percentiles(Aggregation):
    """
    Divide a column into 100 equal-size groups using the "CDF" method.

    See `this explanation <http://www.amstat.org/publications/jse/v14n3/langford.html>`_
    of the various methods for computing percentiles.

    "Zeroth" (min value) and "Hundredth" (max value) percentiles are included
    for reference and intuitive indexing.

    A reference implementation was provided by
    `pycalcstats <https://code.google.com/p/pycalcstats/>`_.

    When the percentile position falls exactly on a record the midpoint of
    that record and the next is returned; otherwise the single surrounding
    record is returned. The position test uses exact integer arithmetic, so
    the 29th percentile of 100 readings is the midpoint of the 29th and 30th
    readings rather than the 29th reading alone.

    This aggregation can not be applied to a :class:`.TableSet`.

    :param column_name:
        The name of a column containing :class:`.Number` or :class:`.TimeDelta` data.
    """
    def __init__(self, column_name):
        self._column_name = column_name

    def validate(self, table):
        column = table.columns[self._column_name]

        if not isinstance(column.data_type, (Number, TimeDelta)):
            raise DataTypeError('Percentiles can only be applied to columns containing Number or TimeDelta data.')

        has_nulls = HasNulls(self._column_name).run(table)

        if has_nulls:
            warn_null_calculation(self, column)

    def run(self, table):
        """
        :returns:
            An instance of :class:`Quantiles`.
        """
        return self.run_with_rule(table)[0]

    def run_with_rule(self, table, rule=CDF_RULE):
        """
        Compute the percentiles, optionally under a named calculation *rule*.

        :returns:
            A tuple of (:class:`.Quantiles`, list of rank pairs). Each rank
            pair is ``(low, high)`` using one-based ranks among the valid
            readings; equal ranks mean a single record was used.
        """
        column = table.columns[self._column_name]

        data = column.values_without_nulls_sorted()

        if not data:
            return Quantiles([None for percentile in range(101)]), [(None, None) for percentile in range(101)]

        quantiles, rank_pairs = self._compute(data, rule)

        return Quantiles(quantiles), rank_pairs

    def run_with_sources(self, table, sources, rule=CDF_RULE):
        """
        Compute the percentiles while retaining the source of every record.

        :param table:
            The table being summarized.
        :param sources:
            A sequence aligned with the table's rows. Each entry is a
            :class:`~agate.reporting.provenance.Origin` (or ``None`` for rows
            without provenance). Null readings keep their original slot but
            are excluded from the percentile input.
        :returns:
            A list of 101
            :class:`~agate.reporting.provenance.PercentileResult` instances.
        """
        from agate.reporting.provenance import Origin, PercentileResult

        column = table.columns[self._column_name]
        values = column.values()

        records = []

        for position, (value, source) in enumerate(zip(values, sources), start=1):
            if value is None:
                continue

            if source is None:
                origin = Origin(None, position, None)
            elif isinstance(source, Origin):
                origin = source
            else:
                origin = Origin(*source)

            records.append((value, origin))

        records.sort(key=lambda pair: (
            null_handler(pair[0]),
            pair[1].source if pair[1].source is not None else '',
            pair[1].index,
        ))

        return self._results(records, rule, PercentileResult)

    def _compute(self, data, rule):
        quantiles = [data[0]]
        rank_pairs = [(1, 1)]

        for percentile in range(1, 100):
            low, high = _resolve_ranks(len(data), percentile, rule)

            if low == high:
                value = data[low - 1]
            else:
                value = (data[low - 1] + data[high - 1]) / 2

            quantiles.append(value)
            rank_pairs.append((low, high))

        quantiles.append(data[-1])
        rank_pairs.append((len(data), len(data)))

        return quantiles, rank_pairs

    def _results(self, records, rule, result_cls):
        total_valid = len(records)

        if not total_valid:
            return [
                result_cls.empty(percentile, rule, SOURCE_TIE_ORDERING)
                for percentile in range(101)
            ]

        results = []

        for percentile in range(101):
            if percentile == 0:
                low = high = 1
            elif percentile == 100:
                low = high = total_valid
            else:
                low, high = _resolve_ranks(total_valid, percentile, rule)

            low_value, low_origin = records[low - 1]

            if low == high:
                mode = 'single'
                value = low_value
                origins = [low_origin]
            else:
                mode = 'midpoint'
                high_value, high_origin = records[high - 1]
                value = (low_value + high_value) / 2
                origins = [low_origin, high_origin]

            results.append(result_cls(
                percentile=percentile,
                value=value,
                total_valid=total_valid,
                mode=mode,
                origins=origins,
                low_rank=low,
                high_rank=high,
                rule=rule,
                ordering=SOURCE_TIE_ORDERING,
            ))

        return results


class LegacyPercentiles(Aggregation):
    """
    Recompute percentiles under the pre-fix floating-point rule.

    This exists solely so daily reports published before the fix can be
    re-opened under their original calculation rule when their input version
    and ordering convention were retained. New reports must use
    :class:`Percentiles`.
    """
    def __init__(self, column_name):
        self._column_name = column_name
        self._percentiles = Percentiles(column_name)

    def validate(self, table):
        self._percentiles.validate(table)

    def run(self, table):
        quantiles, _ = self._percentiles.run_with_rule(table, LEGACY_CDF_RULE)

        return quantiles

    def run_with_sources(self, table, sources):
        return self._percentiles.run_with_sources(table, sources, LEGACY_CDF_RULE)
