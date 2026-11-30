"""Annual rules for dates that repeat on the Hebrew calendar.

A plain :class:`~pyluach.dates.HebrewDate` is enough for one occurrence,
but not for an original rule that has to be interpreted again every year.
An annual rule keeps the information that a converted date loses:

* which Adar an Adar rule means in a leap year, and
* whether a missing day moves to the previous or following day.

The rule is kept separate from the actual date used in any particular
year.  A year-specific change therefore never becomes the rule for later
years.

Examples
--------
>>> from pyluach import annual
>>> adar1 = annual.AnnualRule(5783, 12, 29, leap_month='Adar I')
>>> adar2 = annual.AnnualRule(5783, 12, 29, leap_month='Adar II')
>>> adar1.plan(5783) == adar2.plan(5783)
True
>>> adar1.plan(5784)
HebrewDate(5784, 12, 29)
>>> adar2.plan(5784)
HebrewDate(5784, 13, 29)
"""

from datetime import date as _pydate
from enum import Enum, auto
from numbers import Integral

from pyluach import dates
from pyluach import utils

# Re-exported for convenient rule construction and readable reprs.
Rounding = dates.Rounding


class LeapMonth(Enum):
    """The Adar selected by an Adar rule in a leap year.

    ``ADAR_I`` selects Adar Aleph (month 12).  ``ADAR_II`` selects
    Adar Beis (month 13).  In a common year both select the single Adar
    (month 12).
    """

    ADAR_I = auto()
    ADAR_II = auto()
    ADAR_1 = ADAR_I
    ADAR_2 = ADAR_II
    ADAR1 = ADAR_I
    ADAR2 = ADAR_II
    ADAR_ALEPH = ADAR_I
    ADAR_BEIS = ADAR_II
    ALEPH = ADAR_I
    BEIS = ADAR_II
    BET = ADAR_II
    SHENI = ADAR_II
    FIRST = ADAR_I
    SECOND = ADAR_II


# Names that read naturally at call sites.
Adar = LeapMonth
AdarMonth = LeapMonth
ADAR_I = LeapMonth.ADAR_I
ADAR_II = LeapMonth.ADAR_II
ADAR_1 = LeapMonth.ADAR_I
ADAR_2 = LeapMonth.ADAR_II


class AmbiguousRuleError(ValueError):
    """Raised when more than one original rule explains a date.

    Attributes
    ----------
    candidates : list of Occurrence
        The candidates that were still possible.
    """

    def __init__(self, message, candidates=None):
        super().__init__(message)
        self.candidates = list(candidates or [])


_MONTH_ALIASES = {
    'nissan': 1, 'nisan': 1,
    'iyar': 2, 'iyyar': 2,
    'sivan': 3,
    'tammuz': 4, 'tamuz': 4,
    'av': 5,
    'elul': 6,
    'tishrei': 7, 'tishri': 7,
    'cheshvan': 8, 'heshvan': 8, 'marcheshvan': 8,
    'kislev': 9,
    'teves': 10, 'tevet': 10,
    'shevat': 11, 'shvat': 11,
    'adar': 12,
    'adar i': 12, 'adar 1': 12, 'adar aleph': 12,
    'adar ii': 13, 'adar 2': 13, 'adar beis': 13,
    'adar bet': 13, 'adar sheni': 13,
    'אדר': 12, 'אדר א': 12, 'אדר א׳': 12,
    'אדר ב': 13, 'אדר ב׳': 13,
}


def _text_key(value):
    return ' '.join(
        value.casefold().replace('_', ' ').replace('-', ' ').split()
    )


def _normalise_month(month):
    if isinstance(month, Integral) and not isinstance(month, bool):
        month = int(month)
        if month < 1 or month > 13:
            raise ValueError(f'{month} is an invalid month.')
        return month
    if not isinstance(month, str):
        raise TypeError('month must be an int or a month name.')
    key = _text_key(month)
    try:
        return _MONTH_ALIASES[key]
    except KeyError:
        raise ValueError(f'{month!r} is not a valid month name.') from None


def _normalise_leap_month(value, month=None, year=None):
    if value is None:
        if month == 13:
            return LeapMonth.ADAR_II
        if month == 12 and year is not None and utils._is_leap(year):
            return LeapMonth.ADAR_I
        # A rule written in a common year as plain Adar follows the same
        # default as ``HebrewDate.add``: Adar II in future leap years.
        return LeapMonth.ADAR_II
    if isinstance(value, LeapMonth):
        return value
    if isinstance(value, bool):
        return LeapMonth.ADAR_I if value else LeapMonth.ADAR_II
    if isinstance(value, Integral):
        if int(value) == 1:
            return LeapMonth.ADAR_I
        if int(value) == 2:
            return LeapMonth.ADAR_II
        raise ValueError('leap_month must be 1 (Adar I) or 2 (Adar II).')
    if isinstance(value, str):
        key = _text_key(value)
        if key in {
            '1', 'i', 'a', 'aleph', 'first', 'adar 1', 'adar i',
            'adar aleph', 'adari',
        }:
            return LeapMonth.ADAR_I
        if key in {
            '2', 'ii', 'b', 'beis', 'bet', 'second', 'sheni', 'adar 2',
            'adar ii', 'adar beis', 'adar bet', 'adar sheni', 'adarii',
        }:
            return LeapMonth.ADAR_II
        raise ValueError(f'{value!r} is not a valid leap-month choice.')
    raise TypeError('leap_month must be a LeapMonth, 1/2, or a name.')


def _normalise_rounding(value):
    if isinstance(value, dates.Rounding):
        return value
    if isinstance(value, str):
        key = _text_key(value)
        if key in {
            'previous', 'previous day', 'prev', 'back', 'backward',
            'backwards', 'before', 'earlier', 'last', 'last day',
        }:
            return dates.Rounding.PREVIOUS_DAY
        if key in {
            'next', 'next day', 'following', 'forward', 'forwards',
            'after', 'later', 'first', 'first day', 'next month',
        }:
            return dates.Rounding.NEXT_DAY
        if key in {'exception', 'error', 'raise', 'strict'}:
            return dates.Rounding.EXCEPTION
        raise ValueError(f'{value!r} is not a valid rounding choice.')
    raise TypeError('rounding must be a member of dates.Rounding.')


def _to_hebrew(value):
    if isinstance(value, dates.HebrewDate):
        return value
    if isinstance(value, _pydate):
        return dates.HebrewDate.from_pydate(value)
    if hasattr(value, 'to_heb'):
        return value.to_heb()
    if isinstance(value, (tuple, list)) and len(value) == 3:
        return dates.HebrewDate(*value)
    raise TypeError('Expected a Hebrew date, Gregorian date, or pydate.')


class AnnualRule:
    """An original rule for a date that repeats every Hebrew year.

    Parameters
    ----------
    year : int or date-like
        The original rule year.  A date-like value can be supplied
        instead; its Hebrew year, month, and day become the rule.
    month : int or str
        Hebrew month using pyluach numbering (Nissan is 1, Tishrei is
        7, Adar is 12, Adar II is 13).  Names such as ``"Adar I"`` and
        ``"Adar II"`` are accepted.
    day : int
        The day recorded in the rule.
    leap_month : LeapMonth, int, str, or bool, optional
        Which Adar the rule selects in a leap year.  ``True`` and ``1``
        mean Adar I; ``False`` and ``2`` mean Adar II.  This is ignored
        for months other than Adar.
    rounding : dates.Rounding or str, optional
        What to do when ``day`` does not exist in the target month.
        ``NEXT_DAY`` (the default) moves to the first day of the next
        month; ``PREVIOUS_DAY`` moves to the last day of the month;
        ``EXCEPTION`` raises ``ValueError``.
    item_id : object, optional
        An inventory item number or other identifier.

    Raises
    ------
    ValueError
        If the original year, month, or day is invalid, or if an
        unsupported leap-month or rounding choice is supplied.
    """

    def __init__(
        self,
        year=None,
        month=None,
        day=None,
        leap_month=None,
        rounding=dates.Rounding.NEXT_DAY,
        item_id=None,
        *,
        date=None,
        adar=None,
        adar1=None,
        leap=None,
        direction=None,
        missing=None,
        on_missing=None,
        item=None,
        number=None,
        code=None,
        item_code=None,
        anchor_year=None,
        original_year=None,
        signed_year=None,
    ):
        if direction is not None:
            rounding = direction
        if missing is not None:
            rounding = missing
        if on_missing is not None:
            rounding = on_missing
        if leap is not None:
            leap_month = leap
        if anchor_year is not None:
            year = anchor_year
        elif original_year is not None:
            year = original_year
        elif signed_year is not None:
            year = signed_year

        # Allow the convenient ``AnnualRule(month, day)`` form when the
        # original year was not preserved.  A valid year/month pair with
        # a missing day is handled by the normal argument order below.
        if (
            day is None
            and month is not None
            and year is not None
            and not hasattr(year, 'to_heb')
            and not isinstance(year, (_pydate, Integral))
        ):
            year, month, day = None, year, month
        elif (
            day is None
            and isinstance(year, Integral)
            and not isinstance(year, bool)
            and isinstance(month, Integral)
            and not isinstance(month, bool)
            and not 1 <= int(month) <= 13
        ):
            year, month, day = None, year, month

        if date is not None:
            anchor = _to_hebrew(date)
            if year is None or isinstance(year, Integral):
                year = anchor.year
            else:
                raise TypeError('year and date cannot both be supplied.')
            month = anchor.month if month is None else month
            day = anchor.day if day is None else day
        elif hasattr(year, 'to_heb') or isinstance(year, _pydate):
            anchor = _to_hebrew(year)
            year = anchor.year
            month = anchor.month if month is None else month
            day = anchor.day if day is None else day

        if month is None or day is None:
            raise TypeError('month and day are required.')

        month_name = _text_key(month) if isinstance(month, str) else None
        month = _normalise_month(month)

        if not isinstance(day, Integral) or isinstance(day, bool):
            raise TypeError('day must be an int.')
        day = int(day)
        if day < 1 or day > 30:
            raise ValueError('day must be between 1 and 30.')

        if year is not None:
            if not isinstance(year, Integral) or isinstance(year, bool):
                raise TypeError('year must be an int or a date.')
            year = int(year)
            if year < 1:
                raise ValueError('Year must be >= 1.')

        if adar1 is not None:
            leap_month = adar1
        if adar is not None:
            leap_month = adar
        if leap_month is None and month_name is not None:
            if month_name in {'adar ii', 'adar 2', 'adar beis', 'adar sheni'}:
                leap_month = LeapMonth.ADAR_II
            elif month_name in {'adar i', 'adar 1', 'adar aleph'}:
                leap_month = LeapMonth.ADAR_I

        self.year = year
        self.month = month
        self.day = day
        self.leap_month = _normalise_leap_month(leap_month, month, year)
        self.rounding = _normalise_rounding(rounding)
        self.item_id = (
            item_id if item_id is not None
            else item if item is not None
            else number if number is not None
            else code if code is not None
            else item_code
        )

    @property
    def adar(self):
        """The leap-month choice (alias of ``leap_month``)."""
        return self.leap_month

    @property
    def adar1(self):
        """``True`` for Adar I and ``False`` for Adar II."""
        return self.leap_month is LeapMonth.ADAR_I

    @property
    def item(self):
        """Alias for ``item_id``."""
        return self.item_id

    @property
    def number(self):
        """Alias for ``item_id``."""
        return self.item_id

    @property
    def month_name(self):
        """The rule's month name."""
        if self.month == 13:
            return 'Adar 2'
        if self.month == 12:
            if self.leap_month is LeapMonth.ADAR_I:
                return 'Adar 1'
            return 'Adar 2'
        return utils.MONTH_NAMES[self.month - 1]

    def _month_in(self, year):
        if self.month == 13:
            return 13 if utils._is_leap(year) else 12
        if self.month == 12 and utils._is_leap(year):
            if self.leap_month is LeapMonth.ADAR_II:
                return 13
            return 12
        return self.month

    def month_in(self, year):
        """Return the numeric month this rule uses in ``year``."""
        if not isinstance(year, Integral) or isinstance(year, bool):
            raise TypeError('year must be an int.')
        return self._month_in(int(year))

    def month_name_in(self, year):
        """Return the month name this rule uses in ``year``."""
        month = self.month_in(year)
        if month == 13:
            return 'Adar 2'
        if month == 12:
            return 'Adar 1' if utils._is_leap(year) else 'Adar'
        return utils.MONTH_NAMES[month - 1]

    def effective_month(self, year):
        """Alias of :meth:`month_in`."""
        return self.month_in(year)

    def effective_month_name(self, year):
        """Alias of :meth:`month_name_in`."""
        return self.month_name_in(year)

    def plan(self, year):
        """Return the date planned by this rule for ``year``.

        The result is a :class:`~pyluach.dates.HebrewDate`.  The rule
        year is not necessarily the same as the result's Hebrew year:
        rounding a missing day forward can cross a year boundary.  Use
        :meth:`occurrence` or :meth:`rule_years_for` to retain that
        association.
        """
        if not isinstance(year, Integral) or isinstance(year, bool):
            raise TypeError('year must be an int.')
        year = int(year)
        if year < 1:
            raise ValueError('Year must be >= 1.')
        month = self._month_in(year)
        length = utils._month_length(year, month)
        if self.day <= length:
            return dates.HebrewDate(year, month, self.day)
        if self.rounding is dates.Rounding.EXCEPTION:
            name = utils._month_name(year, month, False)
            raise ValueError(f'{name} {year} has only {length} days.')
        if self.rounding is dates.Rounding.PREVIOUS_DAY:
            return dates.HebrewDate(year, month, length)
        return dates.HebrewDate(year, month, length) + 1

    # Readable synonyms for the planned date.
    planned = plan
    planned_date = plan
    date_in = plan
    for_year = plan
    in_year = plan
    date_for = plan
    annual_date = plan

    def actual(self, year, overrides=None):
        """Return the actual date for ``year``.

        ``overrides`` may be a mapping keyed by year.  The rule itself is
        never changed.
        """
        if overrides is not None:
            value = overrides.get(year)
            if value is not None:
                return _to_hebrew(value)
        return self.plan(year)

    def occurrence(self, year, actual=None, overrides=None):
        """Return an :class:`Occurrence` for ``year``."""
        planned = self.plan(year)
        if actual is None and overrides is not None:
            actual = overrides.get(year)
        return Occurrence(
            self,
            year,
            planned,
            planned if actual is None else _to_hebrew(actual),
        )

    def occurrences(self, start_year, end_year=None, overrides=None):
        """Return occurrences from ``start_year`` through ``end_year``."""
        if end_year is None:
            end_year = start_year
        if end_year < start_year:
            raise ValueError('end_year must not be before start_year.')
        return [
            self.occurrence(year, overrides=overrides)
            for year in range(start_year, end_year + 1)
        ]

    def rule_years_for(self, value):
        """Return every rule year whose planned date equals ``value``."""
        target = _to_hebrew(value)
        return [
            year
            for year in range(max(1, target.year - 1), target.year + 2)
            if self.plan(year) == target
        ]

    def rule_year_for(self, value):
        """Return the single rule year for ``value``, or ``None``."""
        years = self.rule_years_for(value)
        return years[0] if len(years) == 1 else None

    def explains(self, value, year=None):
        """Return whether this rule explains ``value``.

        If ``year`` is given, only that rule year is considered.
        """
        target = _to_hebrew(value)
        if year is not None:
            return self.plan(year) == target
        return bool(self.rule_years_for(target))

    matches = explains

    def replace(self, **kwargs):
        """Return a copy of the rule with fields replaced."""
        values = {
            'year': self.year,
            'month': self.month,
            'day': self.day,
            'leap_month': self.leap_month,
            'rounding': self.rounding,
            'item_id': self.item_id,
        }
        values.update(kwargs)
        return type(self)(**values)

    def to_dict(self):
        """Return the rule as a plain dictionary."""
        return {
            'year': self.year,
            'month': self.month,
            'day': self.day,
            'leap_month': self.leap_month.name,
            'rounding': self.rounding.name,
            'item_id': self.item_id,
        }

    @classmethod
    def from_dict(cls, values):
        """Create a rule from :meth:`to_dict` output."""
        return cls(**values)

    @classmethod
    def from_date(cls, date, **kwargs):
        """Create a rule from any supported date-like object."""
        return cls(date=date, **kwargs)

    from_hebrew = from_date
    from_gregorian = from_date

    @classmethod
    def from_month_day(cls, month, day, **kwargs):
        """Create a rule when the original year is not recorded."""
        return cls(month=month, day=day, **kwargs)

    def __repr__(self):
        args = []
        if self.year is not None:
            args.append(repr(self.year))
        args.extend([repr(self.month), repr(self.day)])
        if self.month in (12, 13):
            args.append(f'leap_month=LeapMonth.{self.leap_month.name}')
        if self.rounding is not dates.Rounding.NEXT_DAY:
            args.append(f'rounding=Rounding.{self.rounding.name}')
        if self.item_id is not None:
            args.append(f'item_id={self.item_id!r}')
        return f'{type(self).__name__}({", ".join(args)})'

    def __str__(self):
        return f'{self.day} {self.month_name}'

    def __eq__(self, other):
        if not isinstance(other, AnnualRule):
            return NotImplemented
        return self.to_dict() == other.to_dict()

    def __hash__(self):
        return hash((
            self.year,
            self.month,
            self.day,
            self.leap_month,
            self.rounding,
            self.item_id,
        ))


class Occurrence:
    """A planned and actual occurrence of an :class:`AnnualRule`.

    Attributes
    ----------
    rule : AnnualRule
        The original rule that produced this occurrence.
    rule_year : int
        The Hebrew rule year this occurrence belongs to.
    planned : HebrewDate
        The date produced by the original rule.
    actual : HebrewDate
        The date actually used this year.  It equals ``planned`` unless
        an override was supplied.
    """

    def __init__(self, rule, rule_year, planned, actual=None):
        self.rule = rule
        self.rule_year = int(rule_year)
        self.planned = _to_hebrew(planned)
        self.actual = self.planned if actual is None else _to_hebrew(actual)

    @property
    def planned_date(self):
        """The date planned by the original rule."""
        return self.planned

    @property
    def actual_date(self):
        """The date actually used for this rule year."""
        return self.actual

    @property
    def planned_greg(self):
        """The planned date converted to Gregorian."""
        return self.planned.to_greg()

    @property
    def actual_greg(self):
        """The actual date converted to Gregorian."""
        return self.actual.to_greg()

    @property
    def year(self):
        """The rule year (alias of ``rule_year``)."""
        return self.rule_year

    @property
    def month(self):
        """The original rule's month."""
        return self.rule.month

    @property
    def day(self):
        """The original rule's day."""
        return self.rule.day

    @property
    def leap_month(self):
        """The original rule's leap-month choice."""
        return self.rule.leap_month

    @property
    def rounding(self):
        """The original rule's missing-day rounding choice."""
        return self.rule.rounding

    # Alternate rounding names used in some catalogues.
    @property
    def direction(self):
        """Alias of :attr:`rounding`."""
        return self.rounding

    @property
    def rule_date(self):
        """The original rule date as a :class:`HebrewDate`."""
        if self.rule.year is None:
            return None
        try:
            return dates.HebrewDate(
                self.rule.year, self.rule.month, self.rule.day
            )
        except ValueError:
            # A missing 30th in a common year's Adar has no literal date;
            # the rule itself still describes it.
            return None

    @property
    def item_id(self):
        """The item identifier of the original rule."""
        return self.rule.item_id

    @property
    def overridden(self):
        """Whether the actual date differs from the planned date."""
        return self.actual != self.planned

    is_overridden = overridden

    def to_dict(self):
        """Return a serialisable representation."""
        return {
            'item_id': self.item_id,
            'rule_year': self.rule_year,
            'planned': self.planned.tuple(),
            'actual': self.actual.tuple(),
            'overridden': self.overridden,
            'rule': self.rule.to_dict(),
        }

    def __repr__(self):
        return (
            f'Occurrence({self.rule!r}, {self.rule_year}, '
            f'planned={self.planned!r}, actual={self.actual!r})'
        )

    def __eq__(self, other):
        if not isinstance(other, Occurrence):
            return NotImplemented
        return (
            self.rule, self.rule_year, self.planned, self.actual
        ) == (
            other.rule, other.rule_year, other.planned, other.actual
        )

    def __hash__(self):
        return hash((self.rule, self.rule_year, self.planned, self.actual))


class AnnualSchedule:
    """Original annual rules together with year-specific actual dates.

    Parameters
    ----------
    rules : AnnualRule or iterable of AnnualRule, optional
    overrides : dict, optional
        Initial actual dates.  Keys may be ``(rule, year)``,
        ``(item_id, year)``, or a bare year when there is one rule.
    """

    def __init__(self, rules=None, overrides=None):
        if rules is None:
            rules = []
        elif isinstance(rules, AnnualRule):
            rules = [rules]
        else:
            rules = list(rules)
        for rule in rules:
            if not isinstance(rule, AnnualRule):
                raise TypeError('rules must contain AnnualRule objects.')
        self.rules = rules
        self._overrides = {}
        self._issued = {}
        self._last_issued = None
        for key, value in dict(overrides or {}).items():
            if isinstance(key, tuple) and len(key) == 2:
                first, second = key
                if isinstance(second, Integral) and not isinstance(
                    second, bool
                ):
                    self._set_override(first, int(second), value)
                elif isinstance(first, Integral) and not isinstance(
                    first, bool
                ):
                    self._set_override(second, int(first), value)
                else:
                    raise ValueError(
                        'Override keys must be (rule, year) or '
                        '(item_id, year).'
                    )
            elif isinstance(key, Integral) and not isinstance(key, bool):
                if len(self.rules) != 1:
                    raise ValueError(
                        'A bare-year override requires one rule.'
                    )
                self._set_override(self.rules[0], int(key), value)
            else:
                raise ValueError(f'Invalid override key: {key!r}')

    def _find_rule(self, rule=None, item_id=None, index=None):
        if index is not None:
            return self.rules[index]
        if isinstance(rule, AnnualRule):
            if rule not in self.rules:
                raise ValueError('The rule is not in this schedule.')
            return rule
        if item_id is not None:
            for candidate in self.rules:
                if candidate.item_id == item_id:
                    return candidate
            raise KeyError(f'No rule with item_id {item_id!r}.')
        if isinstance(rule, str):
            return self._find_rule(item_id=rule)
        if isinstance(rule, Integral) and not isinstance(rule, bool):
            for candidate in self.rules:
                if candidate.item_id == rule:
                    return candidate
            return self.rules[int(rule)]
        if rule is not None:
            raise TypeError('rule must be an AnnualRule, item id, or index.')
        if len(self.rules) != 1:
            raise ValueError('A rule is required for a multi-rule schedule.')
        return self.rules[0]

    @staticmethod
    def _override_key(rule, year):
        return (rule, int(year))

    def _set_override(self, rule, year, value):
        selected = self._find_rule(rule)
        self._overrides[self._override_key(selected, year)] = _to_hebrew(value)

    def _get_override(self, rule, year):
        return self._overrides.get(self._override_key(rule, year))

    def add_rule(self, rule):
        """Add an :class:`AnnualRule` and return it."""
        if not isinstance(rule, AnnualRule):
            raise TypeError('rule must be an AnnualRule.')
        self.rules.append(rule)
        return rule

    def rule_for_item(self, item_id):
        """Return the rule with the given item identifier."""
        return self._find_rule(item_id=item_id)

    get_rule = rule_for_item

    def set_actual(self, *args, **kwargs):
        """Record the actual date for one rule and year.

        Accepted forms are ``set_actual(rule, year, date)``,
        ``set_actual(year, date)`` for a single-rule schedule, and the
        keyword form ``set_actual(rule=..., year=..., date=...)``.  The
        rule's original month and day are not changed.
        """
        rule = kwargs.pop('rule', None)
        item_id = kwargs.pop('item_id', None)
        index = kwargs.pop('index', None)
        year = kwargs.pop('year', None)
        value = kwargs.pop('date', kwargs.pop('actual', None))
        if kwargs:
            raise TypeError(f'Unexpected arguments: {", ".join(kwargs)}')

        if len(args) == 3:
            rule, year, value = args
        elif len(args) == 2:
            if year is None and value is None:
                year, value = args
            else:
                rule, year = args
        elif len(args) == 1:
            if year is None:
                year = args[0]
            else:
                value = args[0]
        if year is None or value is None:
            raise TypeError('Both year and date are required.')
        if not isinstance(year, Integral) or isinstance(year, bool):
            raise TypeError('year must be an int.')
        selected = self._find_rule(rule, item_id, index)
        self._set_override(selected, int(year), value)
        return self.occurrence(int(year), selected)

    override = set_actual

    def clear_actual(self, rule=None, year=None, **kwargs):
        """Remove an override, restoring the planned date."""
        selected = self._find_rule(rule, kwargs.pop('item_id', None))
        if kwargs:
            raise TypeError(f'Unexpected arguments: {", ".join(kwargs)}')
        if year is None:
            raise TypeError('year is required.')
        self._overrides.pop(self._override_key(selected, int(year)), None)
        return self.occurrence(int(year), selected)

    def plan(self, year):
        """Return the planned dates for all rules in ``year``."""
        return [rule.plan(year) for rule in self.rules]

    planned = plan

    def actual(self, year):
        """Return the actual dates for all rules in ``year``."""
        return [self.occurrence(year, rule).actual for rule in self.rules]

    def occurrence(self, year, rule=None, item_id=None, index=None):
        """Return one :class:`Occurrence` for ``year``."""
        selected = self._find_rule(rule, item_id, index)
        planned = selected.plan(year)
        actual = self._get_override(selected, year)
        return Occurrence(
            selected,
            year,
            planned,
            planned if actual is None else actual,
        )

    def occurrences(self, year):
        """Return one occurrence for every rule in ``year``."""
        return [self.occurrence(year, rule) for rule in self.rules]

    for_year = occurrences
    items = occurrences

    def report(self, year):
        """Return a list of dictionaries describing ``year``."""
        return [occurrence.to_dict() for occurrence in self.occurrences(year)]

    def by_item(self, year):
        """Return occurrences keyed by item identifier."""
        return {
            occurrence.item_id: occurrence
            for occurrence in self.occurrences(year)
        }

    def gregorian(self, year):
        """Return the actual Gregorian dates for ``year``."""
        return [occ.actual.to_greg() for occ in self.occurrences(year)]

    def gregorian_planned(self, year):
        """Return the planned Gregorian dates for ``year``."""
        return [occ.planned.to_greg() for occ in self.occurrences(year)]

    def iter_occurrences(self, start_year, end_year):
        """Yield occurrences for each year in the inclusive range."""
        for year in range(start_year, end_year + 1):
            for occurrence in self.occurrences(year):
                yield occurrence

    def issue(self, year):
        """Record ``year`` as issued and return its occurrences.

        The issued list keeps the rules that were included.  Actual dates
        are always read from the schedule, so a later :meth:`set_actual`
        is reflected in the same year without becoming a new rule.
        """
        result = self.occurrences(year)
        self._issued[int(year)] = [occurrence.rule for occurrence in result]
        self._last_issued = int(year)
        return result

    def issued(self, year=None):
        """Return an issued year, or the most recently issued year."""
        if year is None:
            if self._last_issued is None:
                return None
            year = self._last_issued
        rules = self._issued.get(int(year))
        if rules is None:
            return None
        return [self.occurrence(int(year), rule) for rule in rules]

    def advance(self, year=None):
        """Return the next year's occurrences from the original rules.

        If ``year`` is omitted, the last year passed to :meth:`issue` is
        used.  Temporary actual dates are never treated as rules.
        """
        if year is None:
            if self._last_issued is None:
                raise ValueError('No year has been issued yet.')
            year = self._last_issued
        return self.occurrences(int(year) + 1)

    next_year = advance

    def advance_from_issued(self, issued, year=None):
        """Continue from a previously issued list.

        ``issued`` may be the return value of :meth:`issue`, an iterable
        of :class:`Occurrence` objects, or ``(date, item_id)`` pairs.  The
        dates are used only to identify the rule and rule year.  Next
        year's dates are always recomputed from the original rules.
        """
        records = list(issued)
        if not records:
            raise ValueError('The issued list is empty.')
        occurrences = []
        for record in records:
            if isinstance(record, Occurrence):
                occurrences.append(record)
                continue
            record_year = year
            if isinstance(record, dict):
                value = record.get('date', record.get('actual'))
                item = record.get('item_id', record.get('item'))
                record_year = record.get('year', record.get('rule_year'))
            elif isinstance(record, (tuple, list)) and len(record) == 2:
                value, item = record
            else:
                value, item = record, None
            matches = []
            if value is not None:
                matches = self.resolve(value, year=record_year, item_id=item)
            if len(matches) != 1 and item is not None:
                try:
                    rule = self._find_rule(item_id=item)
                except (KeyError, TypeError):
                    pass
                else:
                    matches = [
                        self.occurrence(
                            record_year
                            if record_year is not None
                            else target_year(value),
                            rule,
                        )
                    ]
            if len(matches) != 1:
                raise ValueError(
                    'An issued record must identify exactly one rule.'
                )
            occurrences.append(matches[0])
        if year is None:
            year = max(occurrence.rule_year for occurrence in occurrences)
        if not isinstance(year, Integral) or isinstance(year, bool):
            raise TypeError('year must be an int.')
        issued_rules = {occurrence.rule for occurrence in occurrences}
        return [
            self.occurrence(int(year) + 1, rule)
            for rule in self.rules
            if rule in issued_rules
        ]

    carry_forward = advance_from_issued

    def resolve(self, value, year=None, actual=None, item_id=None):
        """Return every occurrence in this schedule explaining ``value``."""
        return resolve_occurrences(
            value,
            self.rules,
            year=year,
            schedule=self,
            actual=actual,
            item_id=item_id,
        )

    def confirm(self, candidates, verified, year=None, strict=False):
        """Narrow candidates using a later verified date."""
        return confirm_occurrence(
            candidates,
            verified,
            year=year,
            schedule=self,
            strict=strict,
        )

    def __len__(self):
        return len(self.rules)

    def __iter__(self):
        return iter(self.rules)

    def __eq__(self, other):
        if not isinstance(other, AnnualSchedule):
            return NotImplemented
        return self.rules == other.rules and (
            self._overrides == other._overrides
        )

    def __repr__(self):
        return f'{type(self).__name__}({self.rules!r})'


def target_year(value):
    """Return the Hebrew year a date-like value falls in."""
    return _to_hebrew(value).year


def _candidate_years(target, schedule):
    years = set(range(max(1, target.year - 1), target.year + 3))
    if schedule is not None:
        years.update(year for _, year in schedule._overrides)
    return sorted(years)


def resolve_occurrences(
    value,
    rules,
    year=None,
    schedule=None,
    actual=None,
    item_id=None,
):
    """Return every occurrence that can explain ``value``.

    Parameters
    ----------
    value : date-like
        Hebrew date, Gregorian date, or ``datetime.date``.
    rules : AnnualRule or iterable of AnnualRule
    year : int, optional
        Restrict the search to one rule year.  By default nearby rule
        years are checked, because rounding a missing day forward can
        cross a Hebrew year boundary.
    schedule : AnnualSchedule, optional
        If given, actual-date overrides are taken from the schedule.
    actual : bool, optional
        ``True`` matches only actual dates, ``False`` matches only
        planned dates, and the default matches either.
    item_id : object, optional
        Restrict results to one inventory item.

    Returns
    -------
    list of Occurrence
        All explaining occurrences in rule order.  More than one result
        means the date alone is ambiguous.
    """
    if isinstance(rules, AnnualRule):
        rules = [rules]
    else:
        rules = list(rules)
    target = _to_hebrew(value)
    if year is not None:
        if not isinstance(year, Integral) or isinstance(year, bool):
            raise TypeError('year must be an int.')
        years = [int(year)]
    else:
        years = _candidate_years(target, schedule)

    result = []
    seen = set()
    for rule in rules:
        if item_id is not None and rule.item_id != item_id:
            continue
        for rule_year in years:
            if schedule is not None:
                occurrence = schedule.occurrence(rule_year, rule)
            else:
                occurrence = rule.occurrence(rule_year)
            matched = False
            if actual is not False and occurrence.actual == target:
                matched = True
            if actual is not True and occurrence.planned == target:
                matched = True
            if not matched:
                continue
            key = (rule, occurrence.rule_year)
            if key not in seen:
                seen.add(key)
                result.append(occurrence)
    return result


# Natural synonyms for report-oriented callers.
resolve = resolve_occurrences
occurrences_on = resolve_occurrences
occurrences_for_date = resolve_occurrences
find_occurrences = resolve_occurrences
candidates_for_date = resolve_occurrences


def rules_for_date(value, rules, **kwargs):
    """Return the distinct original rules that explain ``value``."""
    result = []
    for occurrence in resolve_occurrences(value, rules, **kwargs):
        if occurrence.rule not in result:
            result.append(occurrence.rule)
    return result


def narrow_candidates(
    candidates,
    verified,
    year=None,
    schedule=None,
    actual=None,
):
    """Return candidates whose rule also explains ``verified``.

    ``verified`` is a checked date from another year, normally a later
    leap year.  It only eliminates candidates; it does not modify them.
    """
    candidates = list(candidates)
    target = _to_hebrew(verified)
    if year is None:
        year = target.year
    if not isinstance(year, Integral) or isinstance(year, bool):
        raise TypeError('year must be an int.')
    if schedule is not None:
        candidates = [
            schedule.occurrence(int(year), candidate)
            if isinstance(candidate, str) or isinstance(candidate, AnnualRule)
            else candidate
            for candidate in candidates
        ]
    elif any(isinstance(candidate, str) for candidate in candidates):
        raise TypeError('A schedule is required for item-id candidates.')
    result = []
    for occurrence in candidates:
        if schedule is not None:
            check = schedule.occurrence(int(year), occurrence.rule)
        else:
            check = occurrence.rule.occurrence(int(year))
        matched = False
        if actual is not False and check.actual == target:
            matched = True
        if actual is not True and check.planned == target:
            matched = True
        if matched:
            result.append(occurrence)
    return result


def confirm_occurrence(
    candidates,
    verified,
    year=None,
    schedule=None,
    actual=None,
    strict=False,
):
    """Confirm one candidate using a later verified date.

    A result is returned only when exactly one candidate remains.  If
    none or several remain, ``None`` is returned unless ``strict`` is
    true, in which case :class:`AmbiguousRuleError` is raised.
    """
    remaining = narrow_candidates(
        candidates,
        verified,
        year=year,
        schedule=schedule,
        actual=actual,
    )
    if len(remaining) == 1:
        return remaining[0]
    if strict:
        raise AmbiguousRuleError(
            f'{len(remaining)} rules remain after checking the verified '
            'date.',
            remaining,
        )
    return None


confirm = confirm_occurrence


def resolve_and_confirm(
    value,
    rules,
    verified,
    year=None,
    schedule=None,
    actual=None,
    strict=True,
):
    """Resolve a date and confirm it with a later verified date."""
    candidates = resolve_occurrences(
        value,
        rules,
        schedule=schedule,
        actual=actual,
    )
    return confirm_occurrence(
        candidates,
        verified,
        year=year,
        schedule=schedule,
        actual=actual,
        strict=strict,
    )


# Alternate vocabulary.  The annual names above are primary, but these
# make the same objects usable from inventory or recurrence terminology.
InventoryRule = AnnualRule
RecurringRule = AnnualRule
Rule = AnnualRule
AnnualOccurrence = Occurrence
InventoryItem = Occurrence
AnnualScheduleAlias = AnnualSchedule
InventorySchedule = AnnualSchedule
RecurrenceSchedule = AnnualSchedule

__all__ = [
    'LeapMonth',
    'Rounding',
    'Adar',
    'ADAR_I',
    'ADAR_II',
    'AnnualRule',
    'InventoryRule',
    'RecurringRule',
    'Rule',
    'Occurrence',
    'AnnualOccurrence',
    'InventoryItem',
    'AnnualSchedule',
    'InventorySchedule',
    'RecurrenceSchedule',
    'AmbiguousRuleError',
    'resolve_occurrences',
    'resolve',
    'occurrences_on',
    'occurrences_for_date',
    'find_occurrences',
    'candidates_for_date',
    'rules_for_date',
    'narrow_candidates',
    'confirm_occurrence',
    'confirm',
    'resolve_and_confirm',
]
