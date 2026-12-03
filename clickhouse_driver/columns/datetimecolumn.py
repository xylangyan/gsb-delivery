from datetime import datetime

from pytz import timezone as get_timezone, utc
from ..util.compat import get_localzone_name_compat
from .base import FormatColumn
from .datetime_provenance import DateTimeTickProvenance

EPOCH = datetime(1970, 1, 1, tzinfo=utc)


class DateTimeColumn(FormatColumn):
    ch_type = 'DateTime'
    py_types = (datetime, int)
    format = 'I'

    # DateTime stores whole seconds; DateTime64 overrides this.
    scale = 0

    def __init__(self, timezone=None, offset_naive=True, tz_name=None,
                 tz_source=None, **kwargs):
        self.timezone = timezone
        self.offset_naive = offset_naive
        # IANA name and origin of the timezone that is actually applied.
        self.tz_name = tz_name
        self.tz_source = tz_source or 'local'
        # Filled in by ``after_read_items`` only when provenance is enabled.
        self.last_provenance = None
        super(DateTimeColumn, self).__init__(**kwargs)

    def _provenance_enabled(self):
        context = getattr(self, 'context', None)
        if context is None:
            return False
        return bool(context.client_settings.get('datetime_provenance', False))

    def read_default_item(self):
        # Sparse serialization needs the display form of the default value
        # without recording it as provenance.
        return self.read_display_items([self.null_value])[0]

    def provenance_for_default(self):
        # Provenance of a sparse filler row: the raw default tick (0), which
        # is a genuine value and must not be confused with a NULL.
        raw = self.null_value
        display = self.read_display_items([raw])[0]
        return self.build_provenance([raw], None, [display])[0]

    def read_display_items(self, items, nulls_map=None):
        tz = self.timezone
        fromts = datetime.fromtimestamp

        # A bit ugly copy-paste. But it helps save time on items
        # processing by avoiding lambda calls or if in loop.
        if self.offset_naive:
            if tz:
                if nulls_map is None:
                    return tuple(
                        fromts(item, tz).replace(tzinfo=None)
                        for item in items
                    )
                else:
                    return tuple(
                        (None if is_null else
                         fromts(items[i], tz).replace(tzinfo=None))
                        for i, is_null in enumerate(nulls_map)
                    )
            else:
                if nulls_map is None:
                    return tuple(fromts(item) for item in items)
                else:
                    return tuple(
                        (None if is_null else fromts(items[i]))
                        for i, is_null in enumerate(nulls_map)
                    )

        else:
            if nulls_map is None:
                return tuple(fromts(item, tz) for item in items)
            else:
                return tuple(
                    (None if is_null else fromts(items[i], tz))
                    for i, is_null in enumerate(nulls_map)
                )

    def build_provenance(self, items, nulls_map, display):
        scale = self.scale
        tz = self.timezone
        tz_name = self.tz_name
        tz_source = self.tz_source
        offset_naive = self.offset_naive
        divisor = float(10 ** scale)
        fromts = datetime.fromtimestamp

        records = []
        for i, raw in enumerate(items):
            is_null = bool(nulls_map and nulls_map[i])
            if is_null:
                # A real NULL: the underlying integer slot is irrelevant.
                records.append(DateTimeTickProvenance(
                    tick=None, scale=scale, tz_name=tz_name,
                    tz_source=tz_source, offset_seconds=None,
                    offset_naive=offset_naive, is_null=True, display=None,
                ))
                continue

            offset_seconds = None
            if tz is not None:
                instant = fromts(raw / divisor, tz)
                offset_seconds = int(instant.utcoffset().total_seconds())

            records.append(DateTimeTickProvenance(
                tick=raw, scale=scale, tz_name=tz_name,
                tz_source=tz_source, offset_seconds=offset_seconds,
                offset_naive=offset_naive, is_null=False,
                display=display[i],
            ))
        return tuple(records)

    def after_read_items(self, items, nulls_map=None):
        display = self.read_display_items(items, nulls_map)
        if self._provenance_enabled():
            self.last_provenance = self.build_provenance(
                items, nulls_map, display
            )
        else:
            self.last_provenance = None
        return display

    def before_write_items(self, items, nulls_map=None):
        timezone = self.timezone
        null_value = self.null_value
        to_timestamp = datetime.timestamp

        for i, item in enumerate(items):
            if nulls_map and nulls_map[i]:
                items[i] = null_value
                continue

            if isinstance(item, int):
                # support supplying raw integers to avoid
                # costly timezone conversions when using datetime
                continue

            if timezone:
                # Set server's timezone for offset-naive datetime.
                if item.tzinfo is None:
                    item = timezone.localize(item)

                item = item.astimezone(utc)

            else:
                # If datetime is offset-aware use it's timezone.
                if item.tzinfo is not None:
                    item = item.astimezone(utc)

            items[i] = int(to_timestamp(item))


class DateTime64Column(DateTimeColumn):
    ch_type = 'DateTime64'
    format = 'q'

    max_scale = 6

    def __init__(self, scale=0, **kwargs):
        self.scale = scale
        super(DateTime64Column, self).__init__(**kwargs)

    def read_display_items(self, items, nulls_map=None):
        scale = float(10 ** self.scale)

        tz = self.timezone
        fromts = datetime.fromtimestamp

        # A bit ugly copy-paste. But it helps save time on items
        # processing by avoiding lambda calls or if in loop.
        if self.offset_naive:
            if tz:
                if nulls_map is None:
                    return tuple(
                        fromts(item / scale, tz).replace(tzinfo=None)
                        for item in items
                    )
                else:
                    return tuple(
                        (None if is_null else
                         fromts(items[i] / scale, tz).replace(tzinfo=None))
                        for i, is_null in enumerate(nulls_map)
                    )
            else:
                if nulls_map is None:
                    return tuple(fromts(item / scale) for item in items)
                else:
                    return tuple(
                        (None if is_null else fromts(items[i] / scale))
                        for i, is_null in enumerate(nulls_map)
                    )

        else:
            if nulls_map is None:
                return tuple(fromts(item / scale, tz) for item in items)
            else:
                return tuple(
                    (None if is_null else fromts(items[i] / scale, tz))
                    for i, is_null in enumerate(nulls_map)
                )

    def before_write_items(self, items, nulls_map=None):
        scale = 10 ** self.scale
        frac_scale = 10 ** (self.max_scale - self.scale)

        timezone = self.timezone
        null_value = self.null_value
        to_timestamp = datetime.timestamp

        for i, item in enumerate(items):
            if nulls_map and nulls_map[i]:
                items[i] = null_value
                continue

            if isinstance(item, int):
                # support supplying raw integers to avoid
                # costly timezone conversions when using datetime
                continue

            if timezone:
                # Set server's timezone for offset-naive datetime.
                if item.tzinfo is None:
                    item = timezone.localize(item)

                item = item.astimezone(utc)

            else:
                # If datetime is offset-aware use it's timezone.
                if item.tzinfo is not None:
                    item = item.astimezone(utc)

            items[i] = (
                int(to_timestamp(item)) * scale +
                int(item.microsecond / frac_scale)
            )


def create_datetime_column(spec, column_options):
    if spec.startswith('DateTime64'):
        cls = DateTime64Column
        spec = spec[11:-1]
        params = spec.split(',', 1)
        column_options['scale'] = int(params[0])
        if len(params) > 1:
            spec = params[1].strip() + ')'
    else:
        cls = DateTimeColumn
        spec = spec[9:]

    context = column_options['context']

    tz_name = timezone = None
    tz_source = 'local'
    offset_naive = True

    # Use column's timezone if it's specified.
    if spec and spec[-1] == ')':
        tz_name = spec[1:-2]
        tz_source = 'column'
        offset_naive = False
    else:
        if not context.settings.get('use_client_time_zone', False):
            local_timezone = get_localzone_name_compat()
            remote_timezone = context.server_info.get_timezone()
            if local_timezone != remote_timezone:
                tz_name = remote_timezone
                tz_source = 'server'

    if tz_name:
        timezone = get_timezone(tz_name)

    column_options['tz_name'] = tz_name
    column_options['tz_source'] = tz_source

    return cls(timezone=timezone, offset_naive=offset_naive, **column_options)
