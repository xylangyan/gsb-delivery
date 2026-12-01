from __future__ import absolute_import

import logging
import re
import sys
from collections import namedtuple
from datetime import datetime
from datetime import time
from datetime import timedelta
from datetime import tzinfo
from decimal import Decimal
from functools import partial


__version__ = "1.22.4"
__all__ = [
    "parse",
    "search",
    "findall",
    "with_pattern",
    "Occurrence",
    "Candidate",
    "RepeatConflict",
    "ParseError",
    "RepeatMismatch",
    "ConversionError",
    "RepeatStrategy",
    "normalize_repeat_strategy",
]

log = logging.getLogger(__name__)


def with_pattern(pattern, regex_group_count=None):
    r"""Attach a regular expression pattern matcher to a custom type converter
    function.

    This annotates the type converter with the :attr:`pattern` attribute.

    EXAMPLE:
        >>> import parse
        >>> @parse.with_pattern(r"\d+")
        ... def parse_number(text):
        ...     return int(text)

    is equivalent to:

        >>> def parse_number(text):
        ...     return int(text)
        >>> parse_number.pattern = r"\d+"

    :param pattern: regular expression pattern (as text)
    :param regex_group_count: Indicates how many regex-groups are in pattern.
    :return: wrapped function
    """

    def decorator(func):
        func.pattern = pattern
        func.regex_group_count = regex_group_count
        return func

    return decorator


class int_convert:
    """Convert a string to an integer.

    The string may start with a sign.

    It may be of a base other than 2, 8, 10 or 16.

    If base isn't specified, it will be detected automatically based
    on a string format. When string starts with a base indicator, 0#nnnn,
    it overrides the default base of 10.

    It may also have other non-numeric characters that we can ignore.
    """

    CHARS = "0123456789abcdefghijklmnopqrstuvwxyz"

    def __init__(self, base=None):
        self.base = base

    def __call__(self, string, match):
        if string[0] == "-":
            sign = -1
            number_start = 1
        elif string[0] in "+ ":
            sign = 1
            number_start = 1
        else:
            sign = 1
            number_start = 0

        base = self.base
        # If base wasn't specified, detect it automatically
        if base is None:
            # Assume decimal number, unless different base is detected
            base = 10

            # For number formats starting with 0b, 0o, 0x, use corresponding base ...
            if string[number_start] == "0" and len(string) - number_start > 2:
                if string[number_start + 1] in "bB":
                    base = 2
                elif string[number_start + 1] in "oO":
                    base = 8
                elif string[number_start + 1] in "xX":
                    base = 16

        chars = int_convert.CHARS[:base]
        string = re.sub("[^%s]" % chars, "", string.lower())
        return sign * int(string, base)


class convert_first:
    """Convert the first element of a pair.
    This equivalent to lambda s,m: converter(s). But unlike a lambda function, it can be pickled
    """

    def __init__(self, converter):
        self.converter = converter

    def __call__(self, string, match):
        return self.converter(string)


def percentage(string, match):
    return float(string[:-1]) / 100.0


class FixedTzOffset(tzinfo):
    """Fixed offset in minutes east from UTC."""

    ZERO = timedelta(0)

    def __init__(self, offset, name):
        self._offset = timedelta(minutes=offset)
        self._name = name

    def __getinitargs__(self):
        return self._offset.total_seconds() / 60, self._name

    def __repr__(self):
        return "<%s %s %s>" % (self.__class__.__name__, self._name, self._offset)

    def utcoffset(self, dt):
        return self._offset

    def tzname(self, dt):
        return self._name

    def dst(self, dt):
        return self.ZERO

    def __eq__(self, other):
        if not isinstance(other, FixedTzOffset):
            return NotImplemented
        return self._name == other._name and self._offset == other._offset


MONTHS_MAP = {
    "Jan": 1,
    "January": 1,
    "Feb": 2,
    "February": 2,
    "Mar": 3,
    "March": 3,
    "Apr": 4,
    "April": 4,
    "May": 5,
    "Jun": 6,
    "June": 6,
    "Jul": 7,
    "July": 7,
    "Aug": 8,
    "August": 8,
    "Sep": 9,
    "September": 9,
    "Oct": 10,
    "October": 10,
    "Nov": 11,
    "November": 11,
    "Dec": 12,
    "December": 12,
}
DAYS_PAT = r"(Mon|Tue|Wed|Thu|Fri|Sat|Sun)"
MONTHS_PAT = r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
ALL_MONTHS_PAT = r"(%s)" % "|".join(MONTHS_MAP)
TIME_PAT = r"(\d{1,2}:\d{1,2}(:\d{1,2}(\.\d+)?)?)"
AM_PAT = r"(\s+[AP]M)"
TZ_PAT = r"(\s+[-+]\d\d?:?\d\d)"


def date_convert(
    string,
    match,
    ymd=None,
    mdy=None,
    dmy=None,
    d_m_y=None,
    hms=None,
    am=None,
    tz=None,
    mm=None,
    dd=None,
):
    """Convert the incoming string containing some date / time info into a
    datetime instance.
    """
    groups = match.groups()
    time_only = False
    if mm and dd:
        y = datetime.today().year
        m = groups[mm]
        d = groups[dd]
    elif ymd is not None:
        y, m, d = re.split(r"[-/\s]", groups[ymd])
    elif mdy is not None:
        m, d, y = re.split(r"[-/\s]", groups[mdy])
    elif dmy is not None:
        d, m, y = re.split(r"[-/\s]", groups[dmy])
    elif d_m_y is not None:
        d, m, y = d_m_y
        d = groups[d]
        m = groups[m]
        y = groups[y]
    else:
        time_only = True

    H = M = S = u = 0
    if hms is not None and groups[hms]:
        t = groups[hms].split(":")
        if len(t) == 2:
            H, M = t
        else:
            H, M, S = t
            if "." in S:
                S, u = S.split(".")
                u = int(u.ljust(6, "0")[:6])
            S = int(S)
        H = int(H)
        M = int(M)

    if am is not None:
        am = groups[am]
        if am:
            # matching is case-insensitive (re.IGNORECASE), so normalise the
            # captured meridiem before the case-sensitive conversion below
            am = am.strip().upper()
        if am == "AM" and H == 12:
            # correction for "12" hour functioning as "0" hour: 12:15 AM = 00:15 by 24 hr clock
            H -= 12
        elif am == "PM" and H == 12:
            # no correction needed: 12PM is midday, 12:00 by 24 hour clock
            pass
        elif am == "PM":
            H += 12

    if tz is not None:
        tz = groups[tz]
    if tz and tz.strip().upper() == "Z":
        tz = FixedTzOffset(0, "UTC")
    elif tz:
        tz = tz.strip()
        if tz.isupper():
            # TODO use the awesome python TZ module?
            pass
        else:
            sign = tz[0]
            if ":" in tz:
                tzh, tzm = tz[1:].split(":")
            elif len(tz) == 4:  # 'snnn'
                tzh, tzm = tz[1], tz[2:4]
            else:
                tzh, tzm = tz[1:3], tz[3:5]
            if int(tzm) >= 60:
                raise ValueError("timezone minute must be in 0..59")
            if int(tzh) >= 24:
                raise ValueError("timezone hour must be in 0..23")
            offset = int(tzm) + int(tzh) * 60
            if sign == "-":
                offset = -offset
            tz = FixedTzOffset(offset, tz)

    if time_only:
        d = time(H, M, S, u, tzinfo=tz)
    else:
        y = int(y)
        if m.isdigit():
            m = int(m)
        else:
            # matching is case-insensitive (re.IGNORECASE), so normalise the
            # captured month name before the case-sensitive lookup below
            m = MONTHS_MAP[m.capitalize()]
        d = int(d)
        d = datetime(y, m, d, H, M, S, u, tzinfo=tz)

    return d


def strf_date_convert(x, _, type):
    is_date = any("%" + x in type for x in "aAwdbBmyYjUW")
    is_time = any("%" + x in type for x in "HIpMSfz")

    if "%y" not in type and "%Y" not in type:  # year not specified
        # Parse against the current year rather than strptime's default of
        # 1900, so that Feb 29 and %j day numbers resolve in the right year.
        x = "%s %d" % (x, datetime.today().year)
        type += " %Y"
    dt = datetime.strptime(x, type)

    if is_date and is_time:
        return dt
    elif is_date:
        return dt.date()
    elif is_time:
        return dt.timetz()
    else:
        raise ValueError("Datetime not a date nor a time?")


# ref: https://docs.python.org/3/library/datetime.html#strftime-and-strptime-format-codes
dt_format_to_regex = {
    "%a": "(?:Sun|Mon|Tue|Wed|Thu|Fri|Sat)",
    "%A": "(?:Sunday|Monday|Tuesday|Wednesday|Thursday|Friday|Saturday)",
    "%w": "[0-6]",
    "%d": "[0-9]{1,2}",
    "%b": "(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)",
    "%B": "(?:January|February|March|April|May|June|July|August|September|October|November|December)",
    "%m": "[0-9]{1,2}",
    "%y": "[0-9]{2}",
    "%Y": "[0-9]{4}",
    "%H": "[0-9]{1,2}",
    "%I": "[0-9]{1,2}",
    "%p": "(?:AM|PM)",
    "%M": "[0-9]{2}",
    "%S": "[0-9]{2}",
    "%f": "[0-9]{1,6}",
    # mirrors strptime: sign and minutes are required, "Z" is case-sensitive
    "%z": "(?:[+-][0-9]{2}:?[0-9]{2}(?::?[0-9]{2})?|(?-i:Z))",
    # "%Z": punt
    "%j": "[0-9]{1,3}",
    "%U": "[0-9]{1,2}",
    "%W": "[0-9]{1,2}",
}

# Compile a regular expression pattern that matches any date/time format symbol.
dt_format_symbols_re = re.compile("|".join(dt_format_to_regex))


def get_regex_for_datetime_format(format_):
    """
    Generate a regex pattern for a given datetime format string.

    Parameters:
        format_ (str): The datetime format string.

    Returns:
        str: A regex pattern corresponding to the datetime format string.
    """
    # Replace all format symbols with their regex patterns.
    return dt_format_symbols_re.sub(lambda m: dt_format_to_regex[m.group(0)], format_)


class TooManyFields(ValueError):
    pass


class RepeatedNameError(ValueError):
    pass


class RepeatStrategy(object):
    """Explicit repeat-collation strategies for repeated named fields.

    ``VALUE`` collates repeated occurrences by their *converted* values
    (e.g. ``"01"`` and ``"1"`` both convert to the integer ``1``).

    ``TEXT`` collates repeated occurrences by their *original* characters
    (e.g. ``"01"`` and ``"1"`` are different item codes).
    """

    VALUE = "value"
    TEXT = "text"
    INT = "value"
    INTEGER = "value"
    NUMERIC = "value"
    RAW = "text"
    CHARS = "text"
    CHARACTERS = "text"
    CODE = "text"
    EXACT = "text"


# accepted spellings for the repeat strategy selector; ``None`` (the
# default) keeps the historical back-reference behaviour exactly
REPEAT_STRATEGY_ALIASES = {
    None: None,
    "": None,
    "none": None,
    "off": None,
    "false": None,
    "legacy": None,
    "default": None,
    "backref": None,
    "backreference": None,
    "back_reference": None,
    "value": RepeatStrategy.VALUE,
    "by_value": RepeatStrategy.VALUE,
    "int": RepeatStrategy.VALUE,
    "integer": RepeatStrategy.VALUE,
    "by_int": RepeatStrategy.VALUE,
    "by_integer": RepeatStrategy.VALUE,
    "numeric": RepeatStrategy.VALUE,
    "number": RepeatStrategy.VALUE,
    "numbers": RepeatStrategy.VALUE,
    "qty": RepeatStrategy.VALUE,
    "quantity": RepeatStrategy.VALUE,
    "quantities": RepeatStrategy.VALUE,
    "parsed": RepeatStrategy.VALUE,
    "converted": RepeatStrategy.VALUE,
    "converted_value": RepeatStrategy.VALUE,
    "equal": RepeatStrategy.VALUE,
    "equality": RepeatStrategy.VALUE,
    "same_value": RepeatStrategy.VALUE,
    "int_equality": RepeatStrategy.VALUE,
    "integer_equality": RepeatStrategy.VALUE,
    "text": RepeatStrategy.TEXT,
    "by_text": RepeatStrategy.TEXT,
    "raw": RepeatStrategy.TEXT,
    "by_raw": RepeatStrategy.TEXT,
    "chars": RepeatStrategy.TEXT,
    "char": RepeatStrategy.TEXT,
    "character": RepeatStrategy.TEXT,
    "characters": RepeatStrategy.TEXT,
    "by_chars": RepeatStrategy.TEXT,
    "string": RepeatStrategy.TEXT,
    "exact": RepeatStrategy.TEXT,
    "exact_text": RepeatStrategy.TEXT,
    "code": RepeatStrategy.TEXT,
    "codes": RepeatStrategy.TEXT,
    "by_code": RepeatStrategy.TEXT,
    "code_raw": RepeatStrategy.TEXT,
    "original": RepeatStrategy.TEXT,
    "original_chars": RepeatStrategy.TEXT,
    "literal": RepeatStrategy.TEXT,
    "verbatim": RepeatStrategy.TEXT,
    "as_is": RepeatStrategy.TEXT,
}

# extra keyword names accepted as aliases for the strategy selector
REPEAT_STRATEGY_KWARGS = (
    "repeat_strategy",
    "repeat",
    "strategy",
    "mode",
    "read_mode",
    "reading",
    "strategy_mode",
    "repeat_mode",
    "repeat_check",
    "repeat_validation",
    "check_repeats",
    "repeat_policy",
    "policy",
    "repeat_collation",
    "collation_strategy",
    "repeat_collation_strategy",
    "duplicate_strategy",
    "duplicate_check",
    "duplicates",
    "duplicate",
    "repeats",
    "collation",
    "collate",
    "compare",
    "compare_mode",
    "comparison",
    "compare_repeats",
    "check",
    "verify",
)


def normalize_repeat_strategy(strategy):
    """Normalize a repeat-strategy selector to ``None``, ``"value"`` or ``"text"``."""
    if strategy is None or strategy is False:
        return None
    if strategy is True:
        return RepeatStrategy.VALUE
    if isinstance(strategy, RepeatStrategy):
        # the class itself was passed rather than one of its constants
        return None
    if not isinstance(strategy, str):
        raise ValueError(
            "repeat strategy must be a string, got %r" % (strategy,)
        )
    key = strategy.strip().lower().replace("-", "_").replace(" ", "_")
    if key in REPEAT_STRATEGY_ALIASES:
        return REPEAT_STRATEGY_ALIASES[key]
    raise ValueError(
        "unrecognised repeat strategy %r; use %r (collate by converted "
        "value, e.g. integers) or %r (collate by original characters)"
        % (strategy, RepeatStrategy.VALUE, RepeatStrategy.TEXT)
    )


def resolve_repeat_strategy(repeat_strategy=None, repeat=None, kwargs=None):
    """Resolve the strategy from the primary parameter and alias keywords."""
    choices = []
    if repeat_strategy is not None:
        choices.append(repeat_strategy)
    if repeat is not None:
        choices.append(repeat)
    if kwargs:
        for key, value in kwargs.items():
            if key in ("repeat_strategy", "repeat") or value is None:
                continue
            if isinstance(value, str):
                choices.append(value)
            elif isinstance(value, bool):
                lowered = key.lower()
                if any(
                    token in lowered
                    for token in ("text", "raw", "char", "code", "original", "literal")
                ):
                    choices.append(RepeatStrategy.TEXT)
                elif any(
                    token in lowered
                    for token in ("int", "value", "qty", "quant", "numeric", "number")
                ):
                    choices.append(RepeatStrategy.VALUE)
                elif key in REPEAT_STRATEGY_KWARGS and value:
                    choices.append(RepeatStrategy.VALUE)
            else:
                choices.append(value)
    if not choices:
        return None
    resolved = normalize_repeat_strategy(choices[0])
    for choice in choices[1:]:
        other = normalize_repeat_strategy(choice)
        if other != resolved:
            raise ValueError(
                "conflicting repeat strategy selections: %r and %r"
                % (choices[0], choice)
            )
    return resolved


class ParseError(ValueError):
    """Base class for failures reported by repeat-strategy reading."""


class ConversionError(ParseError):
    """A field converter rejected the matched original text.

    Carries the field name, the original text and its absolute character
    span so the failing character (for example an ``x`` in a quantity
    field that only accepts digits) can be located in the source.
    """

    def __init__(
        self,
        message=None,
        field=None,
        raw=None,
        span=None,
        occurrence=None,
        cause=None,
    ):
        if occurrence is not None:
            if field is None:
                field = occurrence.name
            if raw is None:
                raw = occurrence.raw
            if span is None:
                span = occurrence.span
        self.field = field
        self.raw = raw
        self.span = span
        self.occurrence = occurrence
        self.cause = cause
        self.position = span[0] if span is not None else None
        if message is None:
            location = ""
            if span is not None:
                location = " at characters [%d, %d)" % (span[0], span[1])
            message = "conversion failed for field %r with original text %r%s" % (
                field,
                raw,
                location,
            )
        super(ConversionError, self).__init__(message)


# backwards/forwards-compatible aliases for the conversion error
ParseConversionError = ConversionError
TypeConversionError = ConversionError
ConvertError = ConversionError
TypeConvertError = ConversionError
ConversionFailed = ConversionError
FieldConversionError = ConversionError
ConverterError = ConversionError
QuantityConversionError = ConversionError
ConvertValueError = ConversionError
TypeConversionFailure = ConversionError


class Occurrence(
    namedtuple("Occurrence", ["name", "value", "raw", "span", "ordinal"])
):
    """One actual appearance of a format field in the source string.

    ``raw`` is the original substring (unconverted) and ``span`` is the
    absolute ``(start, end)`` character range using Python string indices
    (code points, so CJK characters count as one each).
    """

    __slots__ = ()

    @property
    def start(self):
        return self.span[0]

    @property
    def end(self):
        return self.span[1]


class RepeatConflict(object):
    """A repeated field whose appearances disagree under the strategy."""

    def __init__(self, name, strategy, occurrences):
        self.name = name
        self.strategy = strategy
        self.occurrences = tuple(occurrences)

    @property
    def raw_texts(self):
        return tuple(occ.raw for occ in self.occurrences)

    @property
    def spans(self):
        return tuple(occ.span for occ in self.occurrences)

    @property
    def values(self):
        return tuple(occ.value for occ in self.occurrences)

    def __repr__(self):
        return "<RepeatConflict %r strategy=%r texts=%r spans=%r>" % (
            self.name,
            self.strategy,
            self.raw_texts,
            self.spans,
        )


class Candidate(object):
    """One complete split of a record, enumerated front-to-back.

    A candidate keeps every field occurrence (original text, converted
    value and absolute span), the repeat conflicts it hit and any
    conversion error.  ``result`` is set when the candidate is the
    qualifying match.
    """

    def __init__(
        self,
        index,
        occurrences,
        conflicts=(),
        conversion_error=None,
        result=None,
    ):
        self.index = index
        self.occurrences = tuple(occurrences)
        self.conflicts = tuple(conflicts)
        self.conversion_error = conversion_error
        self.result = result

    @property
    def ok(self):
        return self.result is not None

    def occurrences_of(self, name):
        return tuple(occ for occ in self.occurrences if occ.name == name)

    def named_occurrences(self):
        grouped = {}
        for occurrence in self.occurrences:
            if isinstance(occurrence.name, str):
                grouped.setdefault(occurrence.name, []).append(occurrence)
        return {name: tuple(items) for name, items in grouped.items()}

    def __repr__(self):
        return "<Candidate #%d %s>" % (
            self.index,
            "ok" if self.ok else "rejected",
        )


class RepeatMismatch(ParseError):
    """No complete split of a record satisfies the selected repeat strategy.

    ``candidates`` holds every complete candidate split in front-to-back
    order.  ``first_candidate`` is the first one; its conflicting
    repeated-field occurrences provide the canonical rejection report
    (original texts and character ranges).
    """

    def __init__(self, strategy, candidates, message=None):
        self.strategy = strategy
        self.candidates = tuple(candidates)
        self.first_candidate = self.candidates[0] if self.candidates else None
        self.conflicts = (
            self.first_candidate.conflicts if self.first_candidate else ()
        )
        self.conversion_errors = tuple(
            candidate.conversion_error
            for candidate in self.candidates
            if candidate.conversion_error is not None
        )
        if message is None:
            message = self._build_message()
        super(RepeatMismatch, self).__init__(message)

    def _build_message(self):
        if self.first_candidate is None:
            return "no complete candidate for repeat strategy %r" % (
                self.strategy,
            )
        if self.first_candidate.conflicts:
            conflict = self.first_candidate.conflicts[0]
            return (
                "repeat strategy %r rejected the first complete split "
                "(candidate #%d): field %r original texts %r at ranges %s"
                % (
                    self.strategy,
                    self.first_candidate.index,
                    conflict.name,
                    list(conflict.raw_texts),
                    [list(span) for span in conflict.spans],
                )
            )
        return (
            "repeat strategy %r rejected the first complete split "
            "(candidate #%d)" % (self.strategy, self.first_candidate.index)
        )

    @property
    def occurrences(self):
        if self.first_candidate is None:
            return ()
        if self.first_candidate.conflicts:
            return self.first_candidate.conflicts[0].occurrences
        return self.first_candidate.occurrences

    @property
    def raw_texts(self):
        return tuple(occ.raw for occ in self.occurrences)

    @property
    def spans(self):
        return tuple(occ.span for occ in self.occurrences)


# aliases for callers that prefer a descriptive error name
RepeatCheckError = RepeatMismatch
RepeatedValueMismatch = RepeatMismatch
RepeatError = RepeatMismatch
RepeatParseError = RepeatMismatch
RepeatValidationError = RepeatMismatch
RepeatCheckFailed = RepeatMismatch
RepeatedFieldMismatch = RepeatMismatch
DuplicateMismatch = RepeatMismatch
DuplicateCheckError = RepeatMismatch
DuplicateValueError = RepeatMismatch
SplitMismatch = RepeatMismatch
CandidateMismatch = RepeatMismatch
RecordRejected = RepeatMismatch


# note: {} are handled separately
REGEX_SAFETY = re.compile(r"([?\\.[\]()*+^$!|])")

# allowed field types
ALLOWED_TYPES = set(list("nboxX%fFeEgGwWdDsSl") + ["t" + c for c in "ieahgcts"])


def extract_format(format, extra_types):
    """Pull apart the format [[fill]align][sign][0][width][grouping][.precision][type]"""
    fill = align = None
    if format[0] in "<>=^":
        align = format[0]
        format = format[1:]
    elif len(format) > 1 and format[1] in "<>=^":
        fill = format[0]
        align = format[1]
        format = format[2:]

    if format.startswith(("+", "-", " ")):
        format = format[1:]

    zero = False
    if format and format[0] == "0":
        zero = True
        format = format[1:]

    width = ""
    while format:
        if not format[0].isdigit():
            break
        width += format[0]
        format = format[1:]

    # Extract grouping option
    if format.startswith(","):
        format = format[1:]
        grouping = ","
    elif format.startswith("_"):
        format = format[1:]
        grouping = "_"

    if format.startswith("."):
        # Precision isn't needed but we need to capture it so that
        # the ValueError isn't raised.
        format = format[1:]  # drop the '.'
        precision = ""
        while format:
            if not format[0].isdigit():
                break
            precision += format[0]
            format = format[1:]

    # the rest is the type, if present
    type = format
    if (
        type
        and type not in ALLOWED_TYPES
        and type not in extra_types
        and not any(k in type for k in dt_format_to_regex)
    ):
        raise ValueError("format spec %r not recognised" % type)

    return locals()


PARSE_RE = re.compile(r"({{|}}|{[\w-]*(?:\.[\w-]+|\[[^]]+])*(?::[^}]+)?})")


class Parser(object):
    """Encapsulate a format string that may be used to parse other strings."""

    def __init__(
        self,
        format,
        extra_types=None,
        case_sensitive=False,
        repeat_strategy=None,
        repeat=None,
        **repeat_kwargs
    ):
        # a mapping of a name as in {hello.world} to a regex-group compatible
        # name, like hello__world. It's used to prevent the transformation of
        # name-to-group and group to name to fail subtly, such as in:
        # hello_.world-> hello___world->hello._world
        self._group_to_name_map = {}
        # also store the original field name to group name mapping to allow
        # multiple instances of a name in the format string
        self._name_to_group_map = {}
        # and to sanity check the repeated instances store away the first
        # field type specification for the named field
        self._name_types = {}

        self._format = format
        if extra_types is None:
            extra_types = {}
        self._extra_types = extra_types
        if case_sensitive:
            self._re_flags = re.DOTALL
        else:
            self._re_flags = re.IGNORECASE | re.DOTALL
        self._fixed_fields = []
        self._named_fields = []
        self._group_index = 0
        self._type_conversions = {}
        # None keeps the historical back-reference behaviour; "value" collates
        # repeated fields by converted value; "text" by original characters
        self._repeat_strategy = resolve_repeat_strategy(
            repeat_strategy, repeat, repeat_kwargs
        )
        # ordered token plan used by the repeat-strategy candidate enumerator
        self._field_plan = []
        # how many times each original named field has appeared while building
        # the expression (used to number independent occurrence groups)
        self._name_occurrence_count = {}
        # names that occur more than once in the format
        self._repeat_names = frozenset()
        # diagnostics from the most recent search()/findall() region attempt
        self.last_repeat_error = None
        self.last_repeat_candidates = None
        self._expression = self._generate_expression()
        self.__search_re = None
        self.__match_re = None

        log.debug("format %r -> %r", format, self._expression)

    @property
    def repeat_strategy(self):
        return self._repeat_strategy

    def __repr__(self):
        if len(self._format) > 20:
            return "<%s %r>" % (self.__class__.__name__, self._format[:17] + "...")
        return "<%s %r>" % (self.__class__.__name__, self._format)

    @property
    def _search_re(self):
        if self.__search_re is None:
            try:
                self.__search_re = re.compile(self._expression, self._re_flags)
            except AssertionError:
                # access error through sys to keep py3k and backward compat
                e = str(sys.exc_info()[1])
                if e.endswith("this version only supports 100 named groups"):
                    raise TooManyFields(
                        "sorry, you are attempting to parse too many complex fields"
                    )
        return self.__search_re

    @property
    def _match_re(self):
        if self.__match_re is None:
            expression = r"\A%s\Z" % self._expression
            try:
                self.__match_re = re.compile(expression, self._re_flags)
            except AssertionError:
                # access error through sys to keep py3k and backward compat
                e = str(sys.exc_info()[1])
                if e.endswith("this version only supports 100 named groups"):
                    raise TooManyFields(
                        "sorry, you are attempting to parse too many complex fields"
                    )
            except re.error:
                raise NotImplementedError(
                    "Group names (e.g. (?P<name>) can "
                    "cause failure, as they are not escaped properly: '%s'" % expression
                )
        return self.__match_re

    @property
    def named_fields(self):
        return self._named_fields[:]

    @property
    def fixed_fields(self):
        return self._fixed_fields[:]

    @property
    def format(self):
        return self._format

    def parse(self, string, evaluate_result=True):
        """Match my format to the string exactly.

        Return a Result or Match instance or None if there's no match.

        When a repeat strategy was selected the format is read with
        split-candidate enumeration: every legal placement of the field
        separators is tried front-to-back and the first complete split
        satisfying the repeat collation is returned.  If the skeleton
        matches but no candidate qualifies, :class:`RepeatMismatch` (or
        :class:`ConversionError` for a failing converter) is raised with
        the first candidate's original texts and ranges.
        """
        if self._repeat_strategy is None:
            m = self._match_re.match(string)
            if m is None:
                return None

            if evaluate_result:
                return self.evaluate_result(m)
            else:
                return Match(self, m)

        m = self._match_re.match(string)
        if m is None:
            return None
        if not evaluate_result:
            return Match(self, m)
        try:
            result, candidates = self._evaluate_strategy_region(
                string, m.start(), m.end()
            )
        except (RepeatMismatch, ConversionError) as error:
            self.last_repeat_error = error
            self.last_repeat_candidates = getattr(error, "candidates", None)
            raise
        self.last_repeat_error = None
        self.last_repeat_candidates = candidates
        return result

    def search(self, string, pos=0, endpos=None, evaluate_result=True):
        """Search the string for my format.

        Optionally start the search at "pos" character index and limit the
        search to a maximum index of endpos - equivalent to
        search(string[:endpos]).

        If the ``evaluate_result`` argument is set to ``False`` a
        Match instance is returned instead of the actual Result instance.

        Return either a Result instance or None if there's no match.

        With a repeat strategy selected, record regions whose split
        candidates all fail collation are skipped and the search continues
        at the next region; the last rejection is kept on
        ``self.last_repeat_error``.
        """
        if endpos is None:
            endpos = len(string)

        if self._repeat_strategy is None:
            m = self._search_re.search(string, pos, endpos)
            if m is None:
                return None

            if evaluate_result:
                return self.evaluate_result(m)
            else:
                return Match(self, m)

        while True:
            m = self._search_re.search(string, pos, endpos)
            if m is None:
                return None
            result, _error = self._try_strategy_region(
                string, m.start(), m.end()
            )
            if result is not None:
                if evaluate_result:
                    return result
                return Match(self, m)
            next_pos = m.end()
            if next_pos <= pos:
                next_pos = pos + 1
            pos = next_pos

    def findall(
        self, string, pos=0, endpos=None, extra_types=None, evaluate_result=True
    ):
        """Search "string" for all occurrences of "format".

        Optionally start the search at "pos" character index and limit the
        search to a maximum index of endpos - equivalent to
        search(string[:endpos]).

        Returns an iterator that holds Result or Match instances for each format match
        found.
        """
        if endpos is None:
            endpos = len(string)
        if self._repeat_strategy is None:
            return ResultIterator(
                self, string, pos, endpos, evaluate_result=evaluate_result
            )
        return StrategyResultIterator(
            self, string, pos, endpos, evaluate_result=evaluate_result
        )

    def _expand_named_fields(self, named_fields):
        result = {}
        for field, value in named_fields.items():
            # split 'aaa[bbb][ccc]...' into 'aaa' and '[bbb][ccc]...'
            n = field.find("[")
            if n == -1:
                basename, subkeys = field, ""
            else:
                basename, subkeys = field[:n], field[n:]

            # create nested dictionaries {'aaa': {'bbb': {'ccc': ...}}}
            d = result
            k = basename

            if subkeys:
                for subkey in re.findall(r"\[[^]]+]", subkeys):
                    d = d.setdefault(k, {})
                    k = subkey[1:-1]

            # assign the value to the last key
            d[k] = value

        return result

    def evaluate_result(self, m):
        """Generate a Result instance for the given regex match object."""
        if self._repeat_strategy is None:
            return self._evaluate_legacy_result(m)
        result, _candidates = self._evaluate_strategy_region(
            m.string, m.start(), m.end()
        )
        return result

    def _evaluate_legacy_result(self, m):
        # ok, figure the fixed fields we've pulled out and type convert them
        conv = self._type_conversions
        fixed_fields = list(m.groups())
        for n in self._fixed_fields:
            if n in conv:
                fixed_fields[n] = conv[n](fixed_fields[n], m)
        fixed_fields = tuple([fixed_fields[n] for n in self._fixed_fields])

        # grab the named fields, converting where requested, and their spans
        named_fields = {}
        spans = {}
        if self._named_fields:
            groupdict = m.groupdict()
            for k in self._named_fields:
                korig = self._group_to_name_map[k]
                if k in conv:
                    value = conv[k](groupdict[k], m)
                else:
                    value = groupdict[k]

                named_fields[korig] = value
                spans[korig] = m.span(k)

        # now figure the spans of the fixed fields
        for i, n in enumerate(self._fixed_fields):
            spans[i] = m.span(n + 1)

        # and that's our result
        return Result(fixed_fields, self._expand_named_fields(named_fields), spans)

    # -- repeat-strategy candidate enumeration ---------------------------------

    def _fragment_regex(self, token):
        fragment_re = token.get("regex")
        if fragment_re is None:
            fragment_re = re.compile(token["fragment"], self._re_flags)
            token["regex"] = fragment_re
        return fragment_re

    def _literal_match(self, token, source, position, region_end):
        literal_re = token.get("literal_regex")
        if literal_re is None:
            literal_re = re.compile(re.escape(token["text"]), self._re_flags)
            token["literal_regex"] = literal_re
        return literal_re.match(source, position, region_end)

    def _make_occurrence(self, token, source, span, field_match):
        start, end = span
        raw = source[start:end]
        value = raw
        conversion_error = None
        converter = token.get("converter")
        if converter is not None:
            try:
                value = converter(raw, field_match)
            except Exception as exc:  # converter errors are reported with location
                conversion_error = ConversionError(
                    field=token["name"],
                    raw=raw,
                    span=(start, end),
                    cause=exc,
                )
                conversion_error.__cause__ = exc
                value = raw
        name = token["name"]
        if not isinstance(name, str) or not name:
            name = token["group"]
        occurrence = Occurrence(
            name=name,
            value=value,
            raw=raw,
            span=(start, end),
            ordinal=token.get("occurrence", 0),
        )
        return occurrence, conversion_error

    def _iter_split_items(self, source, region_start, region_end):
        """Yield every complete token assignment as ``(token, start, end, match)``.

        Free wildcard fields enumerate their possible extents shortest-first
        so candidates come out in front-to-back split order; typed fields
        use their compiled pattern.  Literal tokens are compared against
        the raw format text (so ``|`` separators and bracket boundaries
        are exact).
        """
        plan = self._field_plan

        def walk(token_index, position, items):
            if token_index == len(plan):
                if position == region_end:
                    yield items
                return

            token = plan[token_index]
            if token["kind"] == "lit":
                literal_match = self._literal_match(
                    token, source, position, region_end
                )
                if literal_match is None:
                    return
                yield from walk(
                    token_index + 1,
                    literal_match.end(),
                    items + [(token, position, literal_match.end(), None)],
                )
                return

            if token.get("enumerate_all"):
                for end in range(position + 1, region_end + 1):
                    yield from walk(
                        token_index + 1,
                        end,
                        items + [(token, position, end, None)],
                    )
                return

            field_match = self._fragment_regex(token).match(
                source, position, region_end
            )
            if field_match is None:
                return
            capture = token["capture"]
            value_span = field_match.span(capture)
            yield from walk(
                token_index + 1,
                field_match.end(),
                items + [
                    (token, value_span[0], value_span[1], field_match)
                ],
            )

        yield from walk(0, region_start, [])

    def _check_repeat_collation(self, occurrences):
        groups = {}
        for occurrence in occurrences:
            if isinstance(occurrence.name, str):
                groups.setdefault(occurrence.name, []).append(occurrence)

        conflicts = []
        for name, group_occurrences in groups.items():
            if name not in self._repeat_names or len(group_occurrences) < 2:
                continue
            if self._repeat_strategy == RepeatStrategy.VALUE:
                first_value = group_occurrences[0].value
                if any(occ.value != first_value for occ in group_occurrences[1:]):
                    conflicts.append(
                        RepeatConflict(name, self._repeat_strategy, group_occurrences)
                    )
            elif self._repeat_strategy == RepeatStrategy.TEXT:
                first_raw = group_occurrences[0].raw
                if any(occ.raw != first_raw for occ in group_occurrences[1:]):
                    conflicts.append(
                        RepeatConflict(name, self._repeat_strategy, group_occurrences)
                    )
        return tuple(conflicts)

    def _result_from_occurrences(self, occurrences):
        fixed = []
        named_values = {}
        spans = {}
        fixed_index = 0
        grouped = {}
        for occurrence in occurrences:
            if isinstance(occurrence.name, str):
                grouped.setdefault(occurrence.name, []).append(occurrence)
            else:
                fixed.append(occurrence.value)
                spans[fixed_index] = occurrence.span
                fixed_index += 1

        for name, group_occurrences in grouped.items():
            named_values[name] = group_occurrences[0].value
            if len(group_occurrences) > 1:
                spans[name] = [occurrence.span for occurrence in group_occurrences]
            else:
                spans[name] = group_occurrences[0].span

        return Result(
            tuple(fixed),
            self._expand_named_fields(named_values),
            spans,
            occurrences=occurrences,
        )

    def _build_candidates(self, source, region_start, region_end):
        candidates = []
        for candidate_index, items in enumerate(
            self._iter_split_items(source, region_start, region_end)
        ):
            occurrences = []
            conversion_error = None
            for token, start, end, field_match in items:
                if token["kind"] != "field":
                    continue
                occurrence, error = self._make_occurrence(
                    token, source, (start, end), field_match
                )
                occurrences.append(occurrence)
                if error is not None and conversion_error is None:
                    conversion_error = error

            conflicts = self._check_repeat_collation(occurrences)
            result = None
            if conversion_error is None and not conflicts:
                result = self._result_from_occurrences(occurrences)

            candidates.append(
                Candidate(
                    candidate_index,
                    occurrences,
                    conflicts=conflicts,
                    conversion_error=conversion_error,
                    result=result,
                )
            )
        return candidates

    def _evaluate_strategy_region(self, source, region_start, region_end):
        """Enumerate a record region and return ``(Result, candidates)``.

        Raises :class:`ConversionError` for the first candidate with a
        converter failure when nothing qualifies, otherwise
        :class:`RepeatMismatch` carrying every candidate in order.
        """
        candidates = self._build_candidates(source, region_start, region_end)
        for candidate in candidates:
            if candidate.ok:
                return candidate.result, candidates

        for candidate in candidates:
            if candidate.conversion_error is not None:
                raise candidate.conversion_error

        raise RepeatMismatch(self._repeat_strategy, candidates)

    def _try_strategy_region(self, source, region_start, region_end):
        """Non-raising variant used by the search/findall region loop."""
        try:
            result, candidates = self._evaluate_strategy_region(
                source, region_start, region_end
            )
        except (RepeatMismatch, ConversionError) as error:
            self.last_repeat_error = error
            self.last_repeat_candidates = getattr(error, "candidates", None)
            return None, error
        self.last_repeat_error = None
        self.last_repeat_candidates = candidates
        return result, None

    def _regex_replace(self, match):
        return "\\" + match.group(1)

    def _generate_expression(self):
        # turn my _format attribute into the _expression attribute
        e = []
        plan = []
        for part in PARSE_RE.split(self._format):
            if not part:
                continue
            elif part == "{{":
                e.append(r"\{")
                plan.append({"kind": "lit", "text": "{"})
            elif part == "}}":
                e.append(r"\}")
                plan.append({"kind": "lit", "text": "}"})
            elif part[0] == "{" and part[-1] == "}":
                # this will be a braces-delimited field to handle
                fragment, token = self._handle_field(part)
                e.append(fragment)
                plan.append(token)
            else:
                # just some text to match
                e.append(REGEX_SAFETY.sub(self._regex_replace, part))
                plan.append({"kind": "lit", "text": part})
        self._field_plan = plan
        self._repeat_names = frozenset(
            name
            for name, count in self._name_occurrence_count.items()
            if count > 1
        )
        return "".join(e)

    def _to_group_name(self, field):
        # return a version of field which can be used as capture group, even
        # though it might contain '.'
        group = field.replace(".", "_").replace("[", "_").replace("]", "_").replace("-", "_")

        # make sure we don't collide ("a.b" colliding with "a_b")
        n = 1
        while group in self._group_to_name_map:
            n += 1
            if "." in field:
                group = field.replace(".", "_" * n)
            elif "_" in field:
                group = field.replace("_", "_" * n)
            elif "-" in field:
                group = field.replace("-", "_" * n)
            else:
                raise KeyError("duplicated group name %r" % (field,))

        # save off the mapping
        self._group_to_name_map[group] = field
        self._name_to_group_map[field] = group
        return group

    def _handle_field(self, field):
        # first: lose the braces
        field = field[1:-1]

        # now figure whether this is an anonymous or named field, and whether
        # there's any format specification
        spec_text = ""

        if ":" in field:
            name, spec_text = field.split(":", 1)
        else:
            name = field
        format = spec_text

        # This *should* be more flexible, but parsing complicated structures
        # out of the string is hard (and not necessarily useful) ... and I'm
        # being lazy. So for now `identifier` is "anything starting with a
        # letter" and digit args don't get attribute or element stuff.
        occurrence_ordinal = 0
        if name and name[0].isalpha():
            if name in self._name_to_group_map:
                if self._name_types[name] != spec_text:
                    raise RepeatedNameError(
                        'field type %r for field "%s" '
                        "does not match previous seen type %r"
                        % (spec_text, name, self._name_types[name])
                    )
                first_group = self._name_to_group_map[name]
                if self._repeat_strategy is None:
                    # historical behaviour: match the previously-seen value
                    # with a back-reference to the first capture
                    fragment = r"(?P=%s)" % first_group
                    token = {
                        "kind": "field",
                        "name": name,
                        "group": first_group,
                        "capture": first_group,
                        "fragment": fragment,
                        "converter": None,
                        "occurrence": 1,
                        "enumerate_all": False,
                    }
                    return fragment, token
                # explicit repeat strategy: each occurrence gets its own
                # capture group so all splits can be enumerated and the
                # collation rule applied to the actual values/characters
                occurrence_number = self._name_occurrence_count[name] + 1
                self._name_occurrence_count[name] = occurrence_number
                group = "%s__occ%d" % (first_group, occurrence_number)
                while group in self._group_to_name_map:
                    occurrence_number += 1
                    group = "%s__occ%d" % (first_group, occurrence_number)
                self._group_to_name_map[group] = name
                occurrence_ordinal = occurrence_number - 1
            else:
                group = self._to_group_name(name)
                self._name_types[name] = spec_text
                self._name_occurrence_count[name] = 1
            self._named_fields.append(group)
            # this will become a group, which must not contain dots
            wrap = r"(?P<%s>%%s)" % group
        else:
            self._fixed_fields.append(self._group_index)
            wrap = r"(%s)"
            group = self._group_index

        # simplest case: no type specifier ({} or {name})
        if not spec_text:
            self._group_index += 1
            fragment = wrap % r".+?"
            token = {
                "kind": "field",
                "name": name if (name and name[0].isalpha()) else None,
                "group": group,
                "capture": group if isinstance(group, str) else 1,
                "fragment": fragment,
                "converter": self._type_conversions.get(group),
                "occurrence": occurrence_ordinal,
                "enumerate_all": True,
            }
            return fragment, token

        # decode the format specification
        format = extract_format(spec_text, self._extra_types)

        # figure type conversions, if any
        type = format["type"]
        is_numeric = type and type in "n%fFegdobxEGX"
        conv = self._type_conversions
        if type in self._extra_types:
            type_converter = self._extra_types[type]
            s = getattr(type_converter, "pattern", r".+?")
            regex_group_count = getattr(type_converter, "regex_group_count", 0)
            if regex_group_count is None:
                regex_group_count = 0
            self._group_index += regex_group_count
            conv[group] = convert_first(type_converter)
        elif type == "n":
            # [0-9], not \d: int_convert drops any digit outside 0-9
            s = r"[0-9]{1,3}([,.][0-9]{3})*"
            self._group_index += 1
            conv[group] = int_convert(10)
        elif type == "b":
            s = r"(0[bB])?[01]+"
            conv[group] = int_convert(2)
            self._group_index += 1
        elif type == "o":
            s = r"(0[oO])?[0-7]+"
            conv[group] = int_convert(8)
            self._group_index += 1
        elif type in ("x", "X"):
            s = r"(0[xX])?[0-9a-fA-F]+"
            conv[group] = int_convert(16)
            self._group_index += 1
        elif type == "%":
            s = r"\d+(\.\d+)?%"
            self._group_index += 1
            conv[group] = percentage
        elif type in ("f", "F"):
            # precision 0 formats without a decimal point (e.g. format(20.0, ".0f") == "20")
            # Non-capturing group so the shared "[-+ ]?" sign prefix (added below
            # for numeric types) stays in front of the whole alternation. Without
            # it, "[-+ ]?\d*\.\d+|nan|..." would bind the sign to the first branch
            # only, breaking negative parsing. nan/inf match the e/g types too.
            if format.get("precision") == "0":
                s = r"(?:\d+|nan|NAN|inf|INF)"
            else:
                s = r"(?:\d*\.\d+|nan|NAN|inf|INF)"
            conv[group] = convert_first(float if type == "f" else Decimal)
        elif type in ("e", "E"):
            s = r"(?:\d*\.\d+[eE][-+]?\d+|nan|NAN|inf|INF)"
            conv[group] = convert_first(float)
        elif type in ("g", "G"):
            s = r"(?:\d+(\.\d+)?([eE][-+]?\d+)?|nan|NAN|inf|INF)"
            self._group_index += 2
            conv[group] = convert_first(float)
        elif type == "d":
            if format.get("width"):
                width = r"{1,%s}" % int(format["width"])
            else:
                width = "+"
            s = r"[-+ ]?[0-9{g}]{w}|[-+ ]?0[xX][0-9a-fA-F{g}]{w}|[-+ ]?0[bB][01{g}]{w}|[-+ ]?0[oO][0-7{g}]{w}".format(
                w=width,
                g=format.get("grouping", ""),
            )
            conv[group] = int_convert()
            # do not specify number base, determine it automatically
        elif any(k in type for k in dt_format_to_regex):
            s = get_regex_for_datetime_format(type)
            conv[group] = partial(strf_date_convert, type=type)
            # the generated pattern may contain capture groups of its own, so
            # account for them - otherwise the fields after this one are read
            # from the wrong match groups
            self._group_index += re.compile(s).groups
        elif type == "ti":
            s = r"(\d{4}-\d\d-\d\d)((\s+|T)%s)?(Z|\s*[-+]\d\d:?\d\d)?" % TIME_PAT
            n = self._group_index
            conv[group] = partial(date_convert, ymd=n + 1, hms=n + 4, tz=n + 7)
            self._group_index += 7
        elif type == "tg":
            s = r"(\d{1,2}[-/](\d{1,2}|%s)[-/]\d{4})(\s+%s)?%s?%s?"
            s %= (ALL_MONTHS_PAT, TIME_PAT, AM_PAT, TZ_PAT)
            n = self._group_index
            conv[group] = partial(
                date_convert, dmy=n + 1, hms=n + 5, am=n + 8, tz=n + 9
            )
            self._group_index += 9
        elif type == "ta":
            s = r"((\d{1,2}|%s)[-/]\d{1,2}[-/]\d{4})(\s+%s)?%s?%s?"
            s %= (ALL_MONTHS_PAT, TIME_PAT, AM_PAT, TZ_PAT)
            n = self._group_index
            conv[group] = partial(
                date_convert, mdy=n + 1, hms=n + 5, am=n + 8, tz=n + 9
            )
            self._group_index += 9
        elif type == "te":
            # this will allow microseconds through if they're present, but meh
            s = r"(%s,\s+)?(\d{1,2}\s+%s\s+\d{4})\s+%s%s"
            s %= (DAYS_PAT, MONTHS_PAT, TIME_PAT, TZ_PAT)
            n = self._group_index
            conv[group] = partial(date_convert, dmy=n + 3, hms=n + 5, tz=n + 8)
            self._group_index += 8
        elif type == "th":
            # slight flexibility here from the stock Apache format
            s = r"(\d{1,2}[-/]%s[-/]\d{4}):%s%s" % (MONTHS_PAT, TIME_PAT, TZ_PAT)
            n = self._group_index
            conv[group] = partial(date_convert, dmy=n + 1, hms=n + 3, tz=n + 6)
            self._group_index += 6
        elif type == "tc":
            s = r"(%s)\s+%s\s+(\d{1,2})\s+%s\s+(\d{4})"
            s %= (DAYS_PAT, MONTHS_PAT, TIME_PAT)
            n = self._group_index
            conv[group] = partial(date_convert, d_m_y=(n + 4, n + 3, n + 8), hms=n + 5)
            self._group_index += 8
        elif type == "tt":
            # only the AM/PM and timezone parts are optional - the time itself
            # is not, otherwise this type matches the empty string and yields a
            # bogus time(0, 0)
            s = r"%s%s?%s?" % (TIME_PAT, AM_PAT, TZ_PAT)
            n = self._group_index
            conv[group] = partial(date_convert, hms=n + 1, am=n + 4, tz=n + 5)
            self._group_index += 5
        elif type == "ts":
            s = r"%s(\s+)(\d+)(\s+)(\d{1,2}:\d{1,2}:\d{1,2})?" % MONTHS_PAT
            n = self._group_index
            conv[group] = partial(date_convert, mm=n + 1, dd=n + 3, hms=n + 5)
            self._group_index += 5
        elif type == "l":
            s = r"[A-Za-z]+"
        elif type:
            s = r"\%s+" % type
        elif format.get("precision"):
            if format.get("width"):
                s = r".{%s,%s}?" % (format["width"], format["precision"])
            else:
                s = r".{1,%s}?" % format["precision"]
        elif format.get("width"):
            s = r".{%s,}?" % format["width"]
        else:
            s = r".+?"

        align = format["align"]
        fill = format["fill"]

        # handle some numeric-specific things like fill and sign
        if is_numeric:
            # prefix with something (align "=" trumps zero)
            if align == "=":
                # special case - align "=" acts like the zero above but with
                # configurable fill defaulting to "0"
                if not fill:
                    fill = "0"
                s = r"%s*" % fill + s

            # allow numbers to be prefixed with a sign
            s = r"[-+ ]?" + s

        if not fill:
            fill = " "

        # Place into a group now - this captures the value we want to keep.
        # Everything else from now is just padding to be stripped off
        if wrap:
            s = wrap % s
            self._group_index += 1

        if format["width"]:
            # all we really care about is that if the format originally
            # specified a width then there will probably be padding - without
            # an explicit alignment that'll mean right alignment with spaces
            # padding
            if not align:
                align = ">"

        if fill in r".\+?*[](){}^$":
            fill = "\\" + fill

        # an untyped field without a width matches the fill too, so the fill
        # runs and the value can split the same padding many ways, and a string
        # that doesn't match backtracks through all of them (cubic for "^").
        # Keep fill off the ends of the value - the match that is found only
        # has it there for a value that is a single fill character, or when a
        # repeated name has to equal text that still carries its padding.
        lead = trail = ""
        if not type and not format["width"]:
            lead = "(?!%s)" % fill
            trail = "(?<!%s)" % fill

        # align "=" has been handled
        if align == "<":
            s = "%s%s%s*" % (s, trail, fill)
        elif align == ">":
            s = "%s*%s%s" % (fill, lead, s)
        elif align == "^":
            s = "%s*%s%s%s%s*" % (fill, lead, s, trail, fill)

        enumerate_all = (
            not type
            and not format.get("precision")
            and not format.get("width")
            and not align
        )
        token = {
            "kind": "field",
            "name": name if (name and name[0].isalpha()) else None,
            "group": group,
            "capture": group if isinstance(group, str) else 1,
            "fragment": s,
            "converter": self._type_conversions.get(group),
            "occurrence": occurrence_ordinal,
            "enumerate_all": enumerate_all,
        }
        return s, token


class Result(object):
    """The result of a parse() or search().

    Fixed results may be looked up using `result[index]`.
    Slices of fixed results may also be looked up.

    Named results may be looked up using `result['name']`.

    Named results may be tested for existence using `'name' in result`.

    When a repeat strategy is selected, ``occurrences`` holds every field
    appearance in format order as :class:`Occurrence` instances (with the
    original text and absolute character span of each), and
    ``occurrences_by_name`` groups them by field name.  For a repeated
    named field ``spans[name]`` is then the list of all occurrence spans.
    """

    def __init__(self, fixed, named, spans, occurrences=()):
        self.fixed = fixed
        self.named = named
        self.spans = spans
        self.occurrences = tuple(occurrences)
        self._occurrences_by_name = None

    @property
    def occurrences_by_name(self):
        if self._occurrences_by_name is None:
            grouped = {}
            for occurrence in self.occurrences:
                if isinstance(occurrence.name, str):
                    grouped.setdefault(occurrence.name, []).append(occurrence)
            self._occurrences_by_name = {
                name: tuple(items) for name, items in grouped.items()
            }
        return self._occurrences_by_name

    def occurrences_of(self, name):
        """Return all :class:`Occurrence` instances for the named field."""
        return self.occurrences_by_name.get(name, ())

    @property
    def raw_texts(self):
        """Map each named field to the tuple of its original captured texts."""
        return {
            name: tuple(occurrence.raw for occurrence in occs)
            for name, occs in self.occurrences_by_name.items()
        }

    def __getitem__(self, item):
        if isinstance(item, (int, slice)):
            return self.fixed[item]
        return self.named[item]

    def __repr__(self):
        return "<%s %r %r>" % (self.__class__.__name__, self.fixed, self.named)

    def __contains__(self, name):
        return name in self.named


class Match(object):
    """The result of a parse() or search() if no results are generated.

    This class is only used to expose internal used regex match objects
    to the user and use them for external Parser.evaluate_result calls.
    """

    def __init__(self, parser, match):
        self.parser = parser
        self.match = match

    def evaluate_result(self):
        """Generate results for this Match"""
        return self.parser.evaluate_result(self.match)


class ResultIterator(object):
    """The result of a findall() operation.

    Each element is a Result instance.
    """

    def __init__(self, parser, string, pos, endpos, evaluate_result=True):
        self.parser = parser
        self.string = string
        self.pos = pos
        self.endpos = endpos
        self.evaluate_result = evaluate_result

    def __iter__(self):
        return self

    def __next__(self):
        m = self.parser._search_re.search(self.string, self.pos, self.endpos)
        if m is None:
            raise StopIteration()
        self.pos = m.end()

        if self.evaluate_result:
            return self.parser.evaluate_result(m)
        else:
            return Match(self.parser, m)

    # pre-py3k compat
    next = __next__


class StrategyResultIterator(object):
    """Iterator for findall() when a repeat strategy is selected.

    Skeleton regions whose split candidates all fail the repeat
    collation are skipped; only qualifying Results are yielded.  Search
    bounds (``pos``/``endpos``) and region advancement follow the same
    rules as :class:`ResultIterator`, so a rejected record never borrows
    characters from a neighbouring record.
    """

    def __init__(self, parser, string, pos, endpos, evaluate_result=True):
        self.parser = parser
        self.string = string
        self.pos = pos
        self.endpos = endpos
        self.evaluate_result = evaluate_result

    def __iter__(self):
        return self

    def __next__(self):
        while True:
            m = self.parser._search_re.search(self.string, self.pos, self.endpos)
            if m is None:
                raise StopIteration()
            region_end = m.end()
            result, _error = self.parser._try_strategy_region(
                self.string, m.start(), region_end
            )
            if region_end > self.pos:
                self.pos = region_end
            else:
                self.pos = region_end + 1

            if result is not None:
                if self.evaluate_result:
                    return result
                return Match(self.parser, m)

    # pre-py3k compat
    next = __next__


def parse(
    format,
    string,
    extra_types=None,
    evaluate_result=True,
    case_sensitive=False,
    repeat_strategy=None,
    repeat=None,
    **repeat_kwargs
):
    """Using "format" attempt to pull values from "string".

    The format must match the string contents exactly. If the value
    you're looking for is instead just a part of the string use
    search().

    If ``evaluate_result`` is True the return value will be an Result instance with two attributes:

     .fixed - tuple of fixed-position values from the string
     .named - dict of named values from the string

    If ``evaluate_result`` is False the return value will be a Match instance with one method:

     .evaluate_result() - This will return a Result instance like you would get
                          with ``evaluate_result`` set to True

    The default behaviour is to match strings case insensitively. You may match with
    case by specifying case_sensitive=True.

    If the format is invalid a ValueError will be raised.

    See the module documentation for the use of "extra_types".

    In the case there is no match parse() will return None.

    The optional ``repeat_strategy`` selects how repeated named fields are
    collated when a format name appears more than once:

     ``"value"`` (or ``"int"``/``"integer"``) - compare the converted
        values (so ``01`` and ``1`` both yield ``1``);
     ``"text"`` (or ``"raw"``/``"chars"``/``"code"``) - compare the
        original captured characters (so ``01`` and ``1`` differ).

    When the strategy is omitted the historical back-reference behaviour
    is used unchanged.  With a strategy, all complete splits are tried
    front-to-back; a rejection raises :class:`RepeatMismatch` carrying the
    first candidate's original texts and spans, and a converter failure
    raises :class:`ConversionError` located at the offending field.
    """
    p = Parser(
        format,
        extra_types=extra_types,
        case_sensitive=case_sensitive,
        repeat_strategy=repeat_strategy,
        repeat=repeat,
        **repeat_kwargs
    )
    return p.parse(string, evaluate_result=evaluate_result)


def search(
    format,
    string,
    pos=0,
    endpos=None,
    extra_types=None,
    evaluate_result=True,
    case_sensitive=False,
    repeat_strategy=None,
    repeat=None,
    **repeat_kwargs
):
    """Search "string" for the first occurrence of "format".

    The format may occur anywhere within the string. If
    instead you wish for the format to exactly match the string
    use parse().

    Optionally start the search at "pos" character index and limit the search
    to a maximum index of endpos - equivalent to search(string[:endpos]).

    If ``evaluate_result`` is True the return value will be an Result instance with two attributes:

     .fixed - tuple of fixed-position values from the string
     .named - dict of named values from the string

    If ``evaluate_result`` is False the return value will be a Match instance with one method:

     .evaluate_result() - This will return a Result instance like you would get
                          with ``evaluate_result`` set to True

    The default behaviour is to match strings case insensitively. You may match with
    case by specifying case_sensitive=True.

    If the format is invalid a ValueError will be raised.

    See the module documentation for the use of "extra_types".

    In the case there is no match parse() will return None.

    The optional ``repeat_strategy`` (``"value"`` for converted-value
    collation such as integers, ``"text"`` for original-character
    collation such as item codes) enables split-candidate enumeration;
    record regions that fail collation are skipped.  It is omitted by
    default, preserving the historical behaviour.
    """
    p = Parser(
        format,
        extra_types=extra_types,
        case_sensitive=case_sensitive,
        repeat_strategy=repeat_strategy,
        repeat=repeat,
        **repeat_kwargs
    )
    return p.search(string, pos, endpos, evaluate_result=evaluate_result)


def findall(
    format,
    string,
    pos=0,
    endpos=None,
    extra_types=None,
    evaluate_result=True,
    case_sensitive=False,
    repeat_strategy=None,
    repeat=None,
    **repeat_kwargs
):
    """Search "string" for all occurrences of "format".

    You will be returned an iterator that holds Result instances
    for each format match found.

    Optionally start the search at "pos" character index and limit the search
    to a maximum index of endpos - equivalent to search(string[:endpos]).

    If ``evaluate_result`` is True each returned Result instance has two attributes:

     .fixed - tuple of fixed-position values from the string
     .named - dict of named values from the string

    If ``evaluate_result`` is False each returned value is a Match instance with one method:

     .evaluate_result() - This will return a Result instance like you would get
                          with ``evaluate_result`` set to True

    The default behaviour is to match strings case insensitively. You may match with
    case by specifying case_sensitive=True.

    If the format is invalid a ValueError will be raised.

    See the module documentation for the use of "extra_types".

    The optional ``repeat_strategy`` (``"value"`` or ``"text"``) enables
    split-candidate enumeration and skips record regions that do not
    satisfy the repeat collation; omitted, the historical behaviour is
    used.
    """
    p = Parser(
        format,
        extra_types=extra_types,
        case_sensitive=case_sensitive,
        repeat_strategy=repeat_strategy,
        repeat=repeat,
        **repeat_kwargs
    )
    return p.findall(string, pos, endpos, evaluate_result=evaluate_result)


def compile(
    format,
    extra_types=None,
    case_sensitive=False,
    repeat_strategy=None,
    repeat=None,
    **repeat_kwargs
):
    """Create a Parser instance to parse "format".

    The resultant Parser has a method .parse(string) which
    behaves in the same manner as parse(format, string).

    The default behaviour is to match strings case insensitively. You may match with
    case by specifying case_sensitive=True.

    The optional ``repeat_strategy`` selects the repeated-field collation
    (``"value"`` for converted values or ``"text"`` for original characters);
    see :func:`parse` for details.

    Use this function if you intend to parse many strings
    with the same format.

    See the module documentation for the use of "extra_types".

    Returns a Parser instance.
    """
    return Parser(
        format,
        extra_types=extra_types,
        case_sensitive=case_sensitive,
        repeat_strategy=repeat_strategy,
        repeat=repeat,
        **repeat_kwargs
    )


# Copyright (c) 2012-2020 Richard Jones <richard@python.org>
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
#  The above copyright notice and this permission notice shall be included in
#  all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

# vim: set filetype=python ts=4 sw=4 et si tw=75
