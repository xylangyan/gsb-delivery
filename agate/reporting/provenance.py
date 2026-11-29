"""
Provenance objects for percentile-based daily reports.

An :class:`Origin` identifies a single original reading: which archived source
it came from, its one-based original index (nulls keep their index) and the
revision that was actually used. A :class:`PercentileResult` records everything
a daily report must show for one percentile: the number of valid readings,
whether a single record or a midpoint was used, the value itself and the
originating records.
"""


class Origin:
    """
    The provenance of one original reading.

    :param source:
        The archive identifier, for example ``'A'`` for the master archive.
    :param index:
        The one-based original index. Null readings occupy an index too.
    :param revision:
        The revision identifier of the segment that supplied the reading.
    """
    __slots__ = ('source', 'index', 'revision')

    def __init__(self, source, index, revision):
        self.source = source
        self.index = index
        self.revision = revision

    def __eq__(self, other):
        if not isinstance(other, Origin):
            return NotImplemented

        return (
            self.source == other.source
            and self.index == other.index
            and self.revision == other.revision
        )

    def __hash__(self):
        return hash((self.source, self.index, self.revision))

    def __repr__(self):
        return f'Origin({self.source!r}, {self.index!r}, {self.revision!r})'

    def __iter__(self):
        return iter((self.source, self.index, self.revision))


class PercentileResult:
    """
    The fully traceable result of one percentile calculation.

    :param percentile:
        The percentile number, from 0 to 100.
    :param value:
        The percentile value, or ``None`` when there are no valid readings.
    :param total_valid:
        The number of valid (non-null) readings used.
    :param mode:
        ``'single'`` when one record was used, ``'midpoint'`` when the value
        is the midpoint of two records, or ``None`` when there is no data.
    :param origins:
        The :class:`Origin` instances of the record or records actually used.
    :param low_rank:
        The one-based rank of the lower record among the valid readings.
    :param high_rank:
        The one-based rank of the upper record. Equals ``low_rank`` for a
        single-record percentile.
    :param rule:
        The calculation rule identifier.
    :param ordering:
        The ordering convention applied to equal values.
    """
    __slots__ = (
        'percentile', 'value', 'total_valid', 'mode', 'origins', 'low_rank',
        'high_rank', 'rule', 'ordering',
    )

    def __init__(self, percentile, value, total_valid, mode, origins, low_rank, high_rank, rule, ordering):
        self.percentile = percentile
        self.value = value
        self.total_valid = total_valid
        self.mode = mode
        self.origins = tuple(origins)
        self.low_rank = low_rank
        self.high_rank = high_rank
        self.rule = rule
        self.ordering = ordering

    @classmethod
    def empty(cls, percentile, rule=None, ordering=None):
        return cls(
            percentile=percentile,
            value=None,
            total_valid=0,
            mode=None,
            origins=(),
            low_rank=None,
            high_rank=None,
            rule=rule,
            ordering=ordering,
        )

    def __eq__(self, other):
        if not isinstance(other, PercentileResult):
            return NotImplemented

        return all(
            getattr(self, name) == getattr(other, name)
            for name in self.__slots__
        )

    def __repr__(self):
        return (
            f'PercentileResult(percentile={self.percentile!r}, value={self.value!r}, '
            f"mode={self.mode!r}, origins={self.origins!r})"
        )
