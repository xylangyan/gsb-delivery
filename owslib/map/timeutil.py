"""
Helpers for reconciling WMS time dimensions across several layers.

A map archive typically needs the base map and the survey layer in matching
time slices.  Each layer advertises its own time dimension in the
GetCapabilities document (single values or ISO 8601 intervals) and may allow
nearest-value matching.  These helpers resolve one time value that is actually
declared by *every* requested layer, instead of letting the server silently
substitute different days for the two GetMap requests.
"""

import re
from datetime import datetime, timedelta, timezone

from dateutil import parser
from dateutil.relativedelta import relativedelta

from owslib.util import ServiceException

__all__ = [
    'TimeDeclaration',
    'SharedTimeResult',
    'SharedTimeError',
    'get_shared_time',
]


class SharedTimeError(ServiceException):
    """No single time value can be shared by all requested layers.

    The ``declarations`` attribute keeps the effective time declaration of
    every layer so callers can report the evidence instead of issuing
    separate GetMap requests for different days.
    """

    def __init__(self, message, declarations, target=None):
        super().__init__(message)
        self.declarations = declarations
        self.target = target


class TimeDeclaration:
    """Time dimension declaration effectively applying to one layer.

    ``values`` hold the raw tokens of the capabilities document (single values
    or ISO 8601 intervals such as ``2000-01-01/2000-01-05/P2D``); datetimes
    are expanded lazily by :meth:`iter_datetimes`.

    ``layer_id`` and ``layer_index`` identify the layer element the
    declaration was taken from, which may be an ancestor of the requested
    layer when the dimension is inherited.
    """

    def __init__(self, values, default=None, nearest_value=False,
                 layer_id=None, layer_index=None):
        self.values = [token.strip() for token in values if token and token.strip()]
        self.default = default.strip() if isinstance(default, str) else default
        self.nearest_value = bool(nearest_value)
        self.layer_id = layer_id
        self.layer_index = layer_index
        self._moments = None

    def __repr__(self):
        return ('<TimeDeclaration layer=%s index=%s values=%s nearestValue=%s>'
                % (self.layer_id, self.layer_index, self.values,
                   int(self.nearest_value)))

    def iter_datetimes(self):
        """Return ``(datetime, request_token)`` pairs of declared moments."""
        if self._moments is None:
            moments = []
            for token in self.values:
                for moment, request_token in _parse_token(token):
                    moments.append((_normalize(moment), request_token))
            self._moments = moments
        return list(self._moments)


class SharedTimeResult:
    """Outcome of a shared-time resolution.

    ``time`` is the datetime every layer can serve; ``time_value`` is the
    token to pass verbatim in GetMap ``time`` parameters.  ``declarations``
    maps each requested layer id to the :class:`TimeDeclaration` actually
    used, including inherited ones.
    """

    def __init__(self, time, target, declarations):
        self.time = time
        self.target = target
        self.declarations = declarations

    @property
    def time_value(self):
        for declaration in self.declarations.values():
            for moment, token in declaration.iter_datetimes():
                if moment == self.time:
                    return token
        return self.time.isoformat()

    def __repr__(self):
        return ('<SharedTimeResult time=%s layers=%s>'
                % (self.time_value, list(self.declarations)))


def get_shared_time(contents, layers, target):
    """Resolve a time value declared by every layer in ``layers``.

    :param contents: mapping of layer id to layer metadata, as exposed by
        ``WebMapService.contents``
    :param layers: layer ids or layer metadata objects to archive together
    :param target: requested day, as an ISO string or datetime
    :returns: :class:`SharedTimeResult`
    :raises SharedTimeError: if a layer has no time dimension, or no declared
        value common to all layers exists on or before ``target``
    """
    if not layers:
        raise ValueError('At least one layer is required')

    resolved = []
    for layer in layers:
        metadata = contents[layer] if isinstance(layer, str) else layer
        declaration = metadata.effective_time_declaration()
        if declaration is None:
            raise SharedTimeError(
                'Layer "%s" declares no time dimension' % metadata.id,
                {metadata.id: None}, target=target)
        resolved.append((metadata, declaration))

    target_moment = target if isinstance(target, datetime) else _parse_datetime(target)
    target_moment = _normalize(target_moment)

    common = None
    for _, declaration in resolved:
        moments = {moment for moment, _ in declaration.iter_datetimes()}
        common = moments if common is None else common & moments

    usable = sorted(moment for moment in common if moment <= target_moment)
    if not usable:
        raise SharedTimeError(
            _no_match_message(target, resolved, common),
            {metadata.id: declaration for metadata, declaration in resolved},
            target=target)

    declarations = {}
    for metadata, declaration in resolved:
        declarations[metadata.id] = declaration
    return SharedTimeResult(usable[-1], target, declarations)


def _no_match_message(target, resolved, common):
    lines = ['No shared time value on or before %s for layers:' % target]
    for metadata, declaration in resolved:
        lines.append('  %s (index %s): values=%s default=%s nearestValue=%d'
                     % (metadata.id, declaration.layer_index,
                        declaration.values, declaration.default,
                        int(declaration.nearest_value)))
    if common == set():
        lines.append('  the layers declare no common time value at all')
    else:
        earliest = min(common).isoformat()
        lines.append('  common values exist but the earliest, %s, is after '
                     'the target' % earliest)
    return '\n'.join(lines)


def _parse_token(token):
    """Expand one capabilities time token into (datetime, token) pairs."""
    parts = [part.strip() for part in token.split('/')]
    if parts and parts[0].startswith('R') and parts[0][1:].isdigit():
        parts = parts[1:]
    if len(parts) == 1:
        return [(_parse_datetime(parts[0]), token)]

    start = _parse_datetime(parts[0])
    end = _parse_datetime(parts[1])
    if len(parts) == 2:
        return [(start, parts[0]), (end, parts[1])]
    return _expand_interval(start, end, parts[2], parts[0])


def _expand_interval(start, end, period, start_token):
    step = _parse_period(period)
    date_only = 'T' not in start_token and len(start_token) == 10
    moments = []
    moment = start
    while moment <= end:
        token = moment.strftime('%Y-%m-%d') if date_only else moment.isoformat()
        moments.append((moment, token))
        moment = step(moment)
    return moments


def _parse_period(period):
    """Turn an ISO 8601 duration into a single-argument datetime callable."""
    match = re.fullmatch(
        r'P(?:(\d+)Y)?(?:(\d+)M)?(?:(\d+)W)?(?:(\d+)D)?'
        r'(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?',
        period)
    if not match or not any(match.groups()):
        raise ValueError('Unsupported ISO 8601 period: %s' % period)
    years, months, weeks, days, hours, minutes, seconds = match.groups()
    relative = relativedelta(
        years=int(years or 0), months=int(months or 0),
        weeks=int(weeks or 0))
    delta = timedelta(
        days=int(days or 0), hours=int(hours or 0),
        minutes=int(minutes or 0), seconds=float(seconds or 0))
    return lambda moment: moment + relative + delta


def _parse_datetime(text):
    text = text.strip()
    try:
        return parser.isoparse(text)
    except ValueError:
        return parser.parse(text)


def _normalize(moment):
    """Make tz-aware and naive datetimes comparable (naive UTC)."""
    if moment.tzinfo is not None:
        return moment.astimezone(timezone.utc).replace(tzinfo=None)
    return moment
