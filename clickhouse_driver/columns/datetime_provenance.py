"""Optional provenance for the native-block ``DateTime``/``DateTime64``
readers.

The ordinary read path turns stored ticks into :class:`datetime` values and
throws away everything that does not survive that conversion: the original
integer tick, the column precision, the timezone that was actually applied,
and the per-row UTC offset. Around a DST transition two distinct instants can
render to the same local wall time (e.g. ``02:30`` twice), so the display
value alone can no longer identify a row.

When the caller opts in, the datetime columns additionally emit a
:class:`DateTimeTickProvenance` per row. The provenance never changes the
regular result: a real ``NULL`` stays ``None`` even though its underlying
slot holds the plain integer default ``0``.
"""


class DateTimeTickProvenance(object):
    """Source trace of one ``DateTime``/``DateTime64`` cell.

    Attributes:
        tick: the raw integer as stored on the wire, or ``None`` for a real
            ``NULL``. ``0`` is a perfectly valid tick and is kept.
        scale: sub-second precision of the column (``0`` for ``DateTime``,
            ``1..6`` for ``DateTime64``).
        tz_name: IANA name of the timezone actually used, or ``None`` when
            the column has no timezone basis.
        tz_source: where ``tz_name`` came from: ``'column'`` (explicit
            column timezone), ``'server'`` (server timezone fallback) or
            ``'local'`` (no extra basis, local interpretation).
        offset_seconds: the UTC offset in force at this row's instant, or
            ``None`` when there is no timezone basis. Two rows with the same
            local display can carry different offsets across a transition.
        offset_naive: ``True`` when the regular display strips ``tzinfo``.
            Even then the source offset is preserved here.
        is_null: ``True`` only for a real ``Nullable`` NULL.
        display: the value the ordinary read path returns for the row
            (``None`` for a real NULL).
    """

    __slots__ = (
        'tick', 'scale', 'tz_name', 'tz_source', 'offset_seconds',
        'offset_naive', 'is_null', 'display',
    )

    def __init__(self, tick, scale, tz_name, tz_source, offset_seconds,
                 offset_naive, is_null, display):
        self.tick = tick
        self.scale = scale
        self.tz_name = tz_name
        self.tz_source = tz_source
        self.offset_seconds = offset_seconds
        self.offset_naive = offset_naive
        self.is_null = is_null
        self.display = display

    def __repr__(self):
        return (
            'DateTimeTickProvenance(tick={!r}, scale={!r}, tz_name={!r}, '
            'tz_source={!r}, offset_seconds={!r}, offset_naive={!r}, '
            'is_null={!r}, display={!r})'
        ).format(
            self.tick, self.scale, self.tz_name, self.tz_source,
            self.offset_seconds, self.offset_naive, self.is_null,
            self.display,
        )

    def __eq__(self, other):
        if not isinstance(other, DateTimeTickProvenance):
            return NotImplemented
        return all(
            getattr(self, name) == getattr(other, name)
            for name in self.__slots__
        )

    def __ne__(self, other):
        result = self.__eq__(other)
        if result is NotImplemented:
            return result
        return not result

    def __hash__(self):
        return hash((
            self.tick, self.scale, self.tz_name, self.tz_source,
            self.offset_seconds, self.offset_naive, self.is_null,
            self.display,
        ))
