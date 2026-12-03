"""
Release schedules derived from signed EDTF date declarations.

An archive release is built from declarations made by institutions ("archives").
A day can be released only when at least two *different* institutions have
declared it and no recurring suspension covers it.  A declaration is an EDTF
string limited to the forms that describe a bounded set of real calendar days:

* complete or partially unspecified dates (``2004-02``, ``200X-02-29``),
* intervals and ``..`` consecutive ranges with two bounded endpoints,
* long years (``Y12345``),
* choice lists (``[...]``) and inclusive lists (``{...}``), both treated as
  the union of their members.

Questioned (``?``), approximate (``~``), significant-digit estimates and open
or unknown interval endpoints do not participate.  Omitted year/month/day
components mean every valid completion; month and day completions are checked
against the proleptic Gregorian calendar, including astronomical year zero.

Queries are expressed as two inclusive *years* (plain or ``Y``-prefixed), and
cover the whole of both endpoint years.  Counts and ordinal lookups are
computed arithmetically, so a query such as ``Y-1000000`` to ``Y1000000`` does
not require a year or day table.

Versions are immutable snapshots.  Amendment slips are collected in a batch;
the active version changes only when the whole expected batch has arrived.
"""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Iterable, Iterator, Sequence

from edtf.appsettings import SEASON_L2_MONTHS_RANGE, SEASON_MONTHS_RANGE
from edtf.parser import (
    Consecutives,
    Date,
    DateAndTime,
    EarlierConsecutives,
    EDTFObject,
    ExponentialYear,
    Interval,
    LaterConsecutives,
    LongYear,
    MultipleDates,
    OneOfASet,
    PartialUncertainOrApproximate,
    Season,
    UncertainOrApproximate,
    UnspecifiedIntervalSection,
    parse_edtf,
)

# Inclusive dates are represented internally by a zero-based ordinal, where
# 0000-01-01 is ordinal 0.  This numbering is the proleptic Gregorian calendar
# extended through year zero and negative (astronomical) years.

_DAYS_FROM_CIVIL_EPOCH = -719468


def is_leap_year(year: int) -> bool:
    """Return True for leap years in the proleptic Gregorian calendar.

    Year zero is a leap year because it is divisible by 400.
    """
    return year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)


def days_in_month(year: int, month: int) -> int:
    if month < 1 or month > 12:
        raise ValueError(f"invalid Gregorian month: {month}")
    if month == 2:
        return 29 if is_leap_year(year) else 28
    return (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)[month - 1]


def valid_ymd(year: int, month: int, day: int) -> bool:
    return 1 <= month <= 12 and 1 <= day <= days_in_month(year, month)


def _days_from_civil(year: int, month: int, day: int) -> int:
    """Days since 1970-01-01 for any proleptic Gregorian date.

    This is the calendar conversion used by the task: years count
    astronomically, so year 0 precedes year 1, and 0 is a leap year.  The
    formulas below use floor division (not truncating division), which is what
    keeps them correct for negative years.
    """
    year -= month <= 2
    era = year // 400
    yoe = year - era * 400
    doy = (153 * (month + (-3 if month > 2 else 9)) + 2) // 5 + day - 1
    doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
    return era * 146097 + doe + _DAYS_FROM_CIVIL_EPOCH


def _civil_from_days(days: int) -> tuple[int, int, int]:
    """Inverse of :func:`_days_from_civil`, valid for arbitrary years."""
    days -= _DAYS_FROM_CIVIL_EPOCH
    era = days // 146097
    doe = days - era * 146097
    yoe = (doe - doe // 1460 + doe // 36524 - doe // 146096) // 365
    year = yoe + era * 400
    doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
    mp = (5 * doy + 2) // 153
    day = doy - (153 * mp + 2) // 5 + 1
    month = mp + (3 if mp < 10 else -9)
    return year + (month <= 2), month, day


_ORDINAL_EPOCH = _days_from_civil(0, 1, 1)


def ordinal(year: int, month: int, day: int) -> int:
    """Return the inclusive ordinal for a valid proleptic Gregorian date."""
    if not valid_ymd(year, month, day):
        raise ValueError(f"invalid Gregorian date: {year:04d}-{month:02d}-{day:02d}")
    return _days_from_civil(year, month, day) - _ORDINAL_EPOCH


def civil_from_ordinal(value: int) -> tuple[int, int, int]:
    return _civil_from_days(value + _ORDINAL_EPOCH)


def _format_year(year: int) -> str:
    if year < 0:
        return f"-{abs(year):04d}"
    return f"{year:04d}"


def format_date(year: int, month: int, day: int) -> str:
    return f"{_format_year(year)}-{month:02d}-{day:02d}"


def _year_of(value: int) -> int:
    return civil_from_ordinal(value)[0]


def _leap_years_between(first: int, last: int) -> int:
    """Number of leap years in the inclusive astronomical year range."""
    if first > last:
        return 0

    def multiples(k: int) -> int:
        return last // k - (first - 1) // k

    return multiples(4) - multiples(100) + multiples(400)


def _coerce_year(value) -> int:
    """Accept an integer, a plain year string, or a Y-prefixed year string."""
    if isinstance(value, bool):
        raise ValueError(f"invalid year endpoint: {value!r}")
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not text:
        raise ValueError("empty year endpoint")
    if text[0] in ("Y", "y"):
        text = text[1:]
    try:
        return int(text)
    except ValueError as err:
        raise ValueError(f"invalid year endpoint: {value!r}") from err


# ---------------------------------------------------------------------------
# Spans and recurring dates
# ---------------------------------------------------------------------------

Span = tuple[int, int]  # inclusive ordinals


def _merge_spans(spans: Iterable[Span]) -> list[Span]:
    ordered = sorted(spans)
    merged: list[Span] = []
    for start, end in ordered:
        if start > end:
            continue
        if merged and start <= merged[-1][1] + 1:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged


@dataclass(frozen=True)
class RecurringDate:
    """A fixed month/day repeated in an inclusive year range.

    The date only exists in years where that month/day is valid (so 29 February
    occurs only in leap years).
    """

    month: int
    day: int
    first_year: int
    last_year: int

    def __post_init__(self):
        if self.month < 1 or self.month > 12 or self.day < 1 or self.day > 31:
            raise ValueError("a recurring suspension needs a real month and day")
        if self.first_year > self.last_year:
            raise ValueError("recurring date year range is reversed")

    @property
    def always_exists(self) -> bool:
        return _month_has_day(self.month, self.day) and not (
            self.month == 2 and self.day == 29
        )

    @property
    def never_exists(self) -> bool:
        return not _month_has_day(self.month, self.day)

    @property
    def only_in_leap_years(self) -> bool:
        return self.month == 2 and self.day == 29

    def exists_in(self, year: int) -> bool:
        return valid_ymd(year, self.month, self.day)

    def ordinal_in(self, year: int) -> int:
        return ordinal(year, self.month, self.day)


def _month_has_day(month: int, day: int) -> bool:
    if month == 2:
        return day <= 29
    if month in (4, 6, 9, 11):
        return day <= 30
    return day <= 31


def _count_recurring_in_span(pattern: RecurringDate, start: int, end: int) -> int:
    """Count occurrences of a recurring date inside an inclusive ordinal span."""
    if start > end or pattern.never_exists:
        return 0

    first_year = max(pattern.first_year, _year_of(start))
    last_year = min(pattern.last_year, _year_of(end))
    if first_year > last_year:
        return 0

    if pattern.always_exists:
        count = last_year - first_year + 1
    elif pattern.only_in_leap_years:
        count = _leap_years_between(first_year, last_year)
    else:
        return 0

    if first_year == last_year:
        year = first_year
        if not pattern.exists_in(year):
            return 0
        point = pattern.ordinal_in(year)
        return 1 if start <= point <= end else 0

    if first_year == _year_of(start) and pattern.exists_in(first_year):
        if pattern.ordinal_in(first_year) < start:
            count -= 1
    if last_year == _year_of(end) and pattern.exists_in(last_year):
        if pattern.ordinal_in(last_year) > end:
            count -= 1
    return count


# ---------------------------------------------------------------------------
# Public records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Declaration:
    """An institution's signed EDTF declaration.

    ``position`` identifies the original slip/record position.  When it is
    omitted, the ledger assigns a stable non-negative integer per institution
    in declaration order; this keeps two identical declarations from the same
    institution distinguishable without rewriting either one.
    """

    institution: str
    edtf: str
    position: int | str | None = None

    def __post_init__(self):
        if not str(self.institution):
            raise ValueError("a declaration needs an institution")
        if not str(self.edtf):
            raise ValueError("a declaration needs an EDTF string")

    def __str__(self) -> str:
        return f"{self.institution}: {self.edtf}"


@dataclass(frozen=True)
class Suspension:
    """A recurring, agreement-wide suspension of a fixed month/day.

    It applies only within the inclusive year range and only in years where the
    registered month/day actually exists.
    """

    month: int
    day: int
    first_year: int
    last_year: int
    agreement: str | None = None

    def __post_init__(self):
        object.__setattr__(self, "first_year", _coerce_year(self.first_year))
        object.__setattr__(self, "last_year", _coerce_year(self.last_year))
        if self.first_year > self.last_year:
            raise ValueError("suspension year range is reversed")
        if not 1 <= self.month <= 12:
            raise ValueError(f"invalid suspension month: {self.month}")
        if not 1 <= self.day <= 31:
            raise ValueError(f"invalid suspension day: {self.day}")

    @property
    def pattern(self) -> RecurringDate:
        return RecurringDate(self.month, self.day, self.first_year, self.last_year)

    def __str__(self) -> str:
        text = f"{self.month:02d}-{self.day:02d} in {self.first_year}..{self.last_year}"
        if self.agreement:
            return f"{text} ({self.agreement})"
        return text


@dataclass(frozen=True)
class Approval:
    """One original declaration entry that approves a day."""

    institution: str
    declaration: Declaration

    @property
    def edtf(self) -> str:
        return self.declaration.edtf

    @property
    def position(self):
        return self.declaration.position


@dataclass(frozen=True)
class ReleaseDay:
    """An eligible day and its 1-based ordinal inside the queried window."""

    year: int
    month: int
    day: int
    ordinal: int
    approvals: tuple[Approval, ...]

    @property
    def institutions(self) -> tuple[str, ...]:
        return tuple(sorted({approval.institution for approval in self.approvals}))

    def isoformat(self) -> str:
        return format_date(self.year, self.month, self.day)

    def __str__(self) -> str:
        return self.isoformat()


@dataclass(frozen=True)
class Explanation:
    """Why a date is or is not releasable in a given version/window."""

    year: int
    month: int
    day: int
    eligible: bool
    reason: str
    in_window: bool
    approvals: tuple[Approval, ...]
    institutions: tuple[str, ...]
    suspensions: tuple[Suspension, ...]

    def isoformat(self) -> str:
        return format_date(self.year, self.month, self.day)


# Reasons used by Explanation.reason.
ELIGIBLE = "eligible"
INVALID_DATE = "invalid_date"
OUT_OF_WINDOW = "out_of_window"
SUSPENDED = "suspended"
INSUFFICIENT_INSTITUTIONS = "insufficient_institutions"


# ---------------------------------------------------------------------------
# EDTF expansion
# ---------------------------------------------------------------------------


def _expand_mask(text: str) -> list[int] | None:
    """Expand an X-masked numeric component to every matching integer."""
    if "X" not in text:
        if not text.isdigit():
            return None
        return [int(text)]
    if any(char not in "0123456789X" for char in text):
        return None
    values = {0}
    scale = 1
    for char in reversed(text):
        if char == "X":
            values = {
                value + digit * scale for value in values for digit in range(10)
            }
        else:
            values = {value + int(char) * scale for value in values}
        scale *= 10
    return sorted(values)


def _year_mask_values(text: str) -> list[int]:
    """Expand a year component, including X masks, to candidate integers."""
    text = str(text)
    sign = 1
    if text.startswith("-"):
        sign = -1
        text = text[1:]
    if not text:
        return []
    values = _expand_mask(text)
    if values is None:
        return []
    return [sign * value for value in values]


def _mask_values(text: str, low: int, high: int) -> list[int]:
    """Expand an X-masked month/day component, keeping only legal values."""
    values = _expand_mask(str(text))
    if values is None:
        return []
    return [value for value in values if low <= value <= high]


def _month_values(text) -> list[int] | None:
    """Return candidate months, or None for an omitted/all-months component."""
    if text is None or str(text) == "XX":
        return None
    return _mask_values(str(text), 1, 12)


def _day_values(text) -> list[int] | None:
    if text is None or str(text) == "XX":
        return None
    return _mask_values(str(text), 1, 31)


def _spans_for_components(year_text, month_text, day_text) -> list[Span]:
    years = _year_mask_values(str(year_text))
    if not years:
        return []
    months = _month_values(month_text)
    if months is not None and not months:
        return []
    days = _day_values(day_text)
    if days is not None and not days:
        return []

    spans: list[Span] = []
    if months is None and days is None:
        return _merge_spans((ordinal(y, 1, 1), ordinal(y, 12, 31)) for y in years)

    for year in years:
        if months is None:
            months_for_year = list(range(1, 13))
        else:
            months_for_year = months
        if days is None:
            runs = _month_runs(months_for_year)
            for first_month, last_month in runs:
                spans.append(
                    (
                        ordinal(year, first_month, 1),
                        ordinal(year, last_month, days_in_month(year, last_month)),
                    )
                )
        else:
            for month in months_for_year:
                for day in days:
                    if valid_ymd(year, month, day):
                        point = ordinal(year, month, day)
                        spans.append((point, point))
    return _merge_spans(spans)


def _month_runs(months: Sequence[int]) -> list[tuple[int, int]]:
    ordered = sorted(set(months))
    runs: list[tuple[int, int]] = []
    for month in ordered:
        if runs and month == runs[-1][1] + 1:
            runs[-1] = (runs[-1][0], month)
        else:
            runs.append((month, month))
    return runs


def _season_month_runs(season) -> list[tuple[int, int]]:
    number = int(season)
    table = SEASON_L2_MONTHS_RANGE if number > 24 else SEASON_MONTHS_RANGE
    first, last = table[number]
    if first <= last:
        return [(first, last)]
    return [(first, 12), (1, last)]


def _is_qualified(obj: EDTFObject) -> bool:
    return bool(
        getattr(obj, "is_uncertain", False)
        or getattr(obj, "is_approximate", False)
        or getattr(obj, "is_uncertain_and_approximate", False)
    )


def _is_open_endpoint(obj) -> bool:
    return isinstance(obj, UnspecifiedIntervalSection)


def _expand(obj) -> list[Span]:
    if obj is None:
        return []
    if isinstance(obj, UncertainOrApproximate):
        if obj.ua is not None or _is_qualified(obj):
            return []
        return _expand(obj.date)
    if isinstance(obj, (OneOfASet, MultipleDates)):
        spans: list[Span] = []
        for member in obj.objects:
            spans.extend(_expand(member))
        return _merge_spans(spans)
    if isinstance(obj, (EarlierConsecutives, LaterConsecutives)):
        return []
    if isinstance(obj, UnspecifiedIntervalSection):
        return []
    if isinstance(obj, Consecutives):
        lower = _expand(obj.lower)
        upper = _expand(obj.upper)
        if not lower or not upper:
            return []
        start = min(span[0] for span in lower)
        end = max(span[1] for span in upper)
        return [(start, end)] if start <= end else []
    if isinstance(obj, Interval):
        if _is_open_endpoint(getattr(obj, "lower", None)) or _is_open_endpoint(
            getattr(obj, "upper", None)
        ):
            return []
        lower = _expand(obj.lower)
        upper = _expand(obj.upper)
        if not lower or not upper:
            return []
        start = min(span[0] for span in lower)
        end = max(span[1] for span in upper)
        return [(start, end)] if start <= end else []
    if isinstance(obj, Season):
        spans = []
        for first_month, last_month in _season_month_runs(obj.season):
            spans.append(
                (
                    ordinal(int(obj.year), first_month, 1),
                    ordinal(
                        int(obj.year),
                        last_month,
                        days_in_month(int(obj.year), last_month),
                    ),
                )
            )
        return _merge_spans(spans)
    if isinstance(obj, ExponentialYear):
        if obj.significant_digits:
            return []
        year = obj._precise_year()
        return [(ordinal(year, 1, 1), ordinal(year, 12, 31))]
    if isinstance(obj, LongYear):
        if obj.significant_digits:
            return []
        year = int(obj.year)
        return [(ordinal(year, 1, 1), ordinal(year, 12, 31))]
    if isinstance(obj, DateAndTime):
        return _expand(obj.date)
    if isinstance(obj, PartialUncertainOrApproximate):
        if _is_qualified(obj):
            return []
        return _spans_for_components(obj.year, obj.month, obj.day)
    if isinstance(obj, Date):
        if _is_qualified(obj):
            return []
        if getattr(obj, "significant_digits", None):
            return []
        return _spans_for_components(obj.year, obj.month, obj.day)


@lru_cache(maxsize=2048)
def _declaration_spans(edtf: str) -> tuple[Span, ...]:
    try:
        parsed = parse_edtf(edtf)
    except Exception:
        return ()
    if parsed is None:
        return ()
    return tuple(_expand(parsed))


def declaration_spans(declaration: Declaration) -> list[Span]:
    """Return the bounded day spans described by a declaration."""
    return list(_declaration_spans(declaration.edtf))


def _contains(spans: Sequence[Span], point: int) -> bool:
    """Return True when a point falls in a merged, sorted span list."""
    index = bisect_left(spans, (point, float("inf")))
    if index and spans[index - 1][0] <= point <= spans[index - 1][1]:
        return True
    return False


# ---------------------------------------------------------------------------
# Versions and the atomic amendment ledger
# ---------------------------------------------------------------------------


def _register_declarations(declarations: Iterable[Declaration]) -> list[Declaration]:
    registered: list[Declaration] = []
    for declaration in declarations:
        if not isinstance(declaration, Declaration):
            raise TypeError("declarations must be Declaration instances")
        registered.append(
            Declaration(
                declaration.institution, declaration.edtf, declaration.position
            )
        )
    return registered


def _next_position(declarations: Sequence[Declaration], institution: str):
    existing = [
        declaration.position
        for declaration in declarations
        if declaration.institution == institution
    ]
    integers = [value for value in existing if isinstance(value, int)]
    if integers:
        return max(integers) + 1
    return None


def _find_declaration(
    declarations: Sequence[Declaration],
    declaration: Declaration | None,
    institution: str | None,
    edtf: str | None,
    occurrence: int,
) -> int:
    if declaration is not None:
        institution = declaration.institution
        edtf = declaration.edtf
        explicit_position = declaration.position
    else:
        explicit_position = None
    if institution is None or edtf is None:
        raise ValueError("removing a declaration needs a declaration or institution and edtf")

    matches = []
    for index, entry in enumerate(declarations):
        if entry.institution != institution or entry.edtf != edtf:
            continue
        if explicit_position is not None and entry.position != explicit_position:
            continue
        matches.append(index)
    if not matches:
        raise ValueError(f"declaration not found: {institution}: {edtf}")
    if occurrence < 0 or occurrence >= len(matches):
        raise ValueError(
            f"declaration occurrence {occurrence} not found: {institution}: {edtf}"
        )
    return matches[occurrence]


def _list_segments(body: str) -> list[tuple[int, int]]:
    """Return the top-level comma-separated segments of a list body."""
    segments = []
    depth = 0
    start = 0
    for index, char in enumerate(body):
        if char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
        elif char == "," and depth == 0:
            segments.append((start, index))
            start = index + 1
    segments.append((start, len(body)))
    return segments


def _replace_list_member(text: str, target: str, replacement: str):
    """Replace one member of a bracket/brace list, preserving the rest.

    Returns ``(found, new_text)``.  Only a whole member (not a substring of a
    longer date) is replaced, and surrounding whitespace is retained.
    """
    stripped = text.strip()
    if not stripped or stripped[0] not in "[{" or stripped[-1] not in "]}":
        return False, text
    opening = text.index(stripped[0])
    closing = text.rindex(stripped[-1])
    if closing <= opening:
        return False, text
    body = text[opening + 1 : closing]
    target = target.strip()
    for start, end in _list_segments(body):
        segment = body[start:end]
        core = segment.strip()
        if core == target:
            leading = segment[: len(segment) - len(segment.lstrip())]
            trailing = segment[len(segment.rstrip()) :]
            new_segment = leading + replacement.strip() + trailing
            new_body = body[:start] + new_segment + body[end:]
            return True, text[: opening + 1] + new_body + text[closing:]
        found, new_segment = _replace_list_member(core, target, replacement)
        if found:
            leading = segment[: len(segment) - len(segment.lstrip())]
            trailing = segment[len(segment.rstrip()) :]
            new_body = body[:start] + leading + new_segment + trailing + body[end:]
            return True, text[: opening + 1] + new_body + text[closing:]
    return False, text


def _replace_member(
    declarations: Sequence[Declaration], operation: "ReplaceDeclaration"
) -> tuple[int, Declaration] | None:
    target = operation.declaration
    replacement = operation.replacement
    for index, entry in enumerate(declarations):
        if entry.institution != target.institution:
            continue
        found, new_text = _replace_list_member(
            entry.edtf, target.edtf, replacement.edtf
        )
        if found:
            if replacement.institution != entry.institution:
                raise ValueError(
                    "replacing a list member cannot move it to another institution"
                )
            return index, Declaration(entry.institution, new_text, entry.position)
    return None


@dataclass(frozen=True)
class AddDeclaration:
    declaration: Declaration


@dataclass(frozen=True)
class RemoveDeclaration:
    declaration: Declaration | None = None
    institution: str | None = None
    edtf: str | None = None
    occurrence: int = 0


@dataclass(frozen=True)
class ReplaceDeclaration:
    declaration: Declaration
    replacement: Declaration


@dataclass(frozen=True)
class AddSuspension:
    suspension: Suspension


@dataclass(frozen=True)
class RemoveSuspension:
    suspension: Suspension


Operation = (
    AddDeclaration
    | RemoveDeclaration
    | ReplaceDeclaration
    | AddSuspension
    | RemoveSuspension
)


def _apply_operations(
    declarations: Sequence[Declaration],
    suspensions: Sequence[Suspension],
    operations: Sequence[Operation],
) -> tuple[list[Declaration], list[Suspension]]:
    declarations = list(declarations)
    suspensions = list(suspensions)
    for operation in operations:
        if isinstance(operation, AddDeclaration):
            declaration = operation.declaration
            position = declaration.position
            if position is None:
                position = _next_position(declarations, declaration.institution)
            declarations.append(
                Declaration(declaration.institution, declaration.edtf, position)
            )
        elif isinstance(operation, RemoveDeclaration):
            index = _find_declaration(
                declarations,
                operation.declaration,
                operation.institution,
                operation.edtf,
                operation.occurrence,
            )
            del declarations[index]
        elif isinstance(operation, ReplaceDeclaration):
            member = _replace_member(declarations, operation)
            if member is not None:
                index, declaration = member
            else:
                index = _find_declaration(
                    declarations, operation.declaration, None, None, 0
                )
                replacement = operation.replacement
                position = replacement.position
                if position is None:
                    position = declarations[index].position
                declaration = Declaration(
                    replacement.institution, replacement.edtf, position
                )
            declarations[index] = declaration
        elif isinstance(operation, AddSuspension):
            suspensions.append(operation.suspension)
        elif isinstance(operation, RemoveSuspension):
            try:
                suspensions.remove(operation.suspension)
            except ValueError as err:
                raise ValueError(
                    f"suspension not found: {operation.suspension}"
                ) from err
        else:
            raise TypeError(f"unknown amendment operation: {operation!r}")
    return declarations, suspensions


class ReleaseError(ValueError):
    pass


class IncompleteBatchError(ReleaseError):
    pass


@dataclass
class AmendmentBatch:
    """A set of amendment slips that must all arrive before a new version.

    Each call to :meth:`ReleaseLedger.add_slip` contributes one slip.  A single
    slip may carry several operations; the two counts are kept apart because
    "all the small slips have arrived" is a condition on slips, not on the
    number of changes they make.
    """

    batch_id: str
    expected_slips: int
    slips: list[list[Operation]] = field(default_factory=list)
    committed: bool = False
    version_label: str | None = None

    @property
    def received_slips(self) -> int:
        return len(self.slips)

    @property
    def pending(self) -> int:
        return max(0, self.expected_slips - self.received_slips)

    @property
    def complete(self) -> bool:
        return self.received_slips == self.expected_slips

    @property
    def operations(self) -> list[Operation]:
        return [operation for slip in self.slips for operation in slip]


class Version:
    """An immutable release version."""

    def __init__(
        self,
        label: str,
        declarations: Sequence[Declaration],
        suspensions: Sequence[Suspension],
        number: int = 0,
    ):
        self.label = label
        self.number = number
        self.declarations = tuple(declarations)
        self.suspensions = tuple(suspensions)
        self._institution_spans: dict[str, list[Span]] | None = None

    def __repr__(self) -> str:
        return f"Version({self.label!r}, {len(self.declarations)} declarations)"

    @property
    def institution_spans(self) -> dict[str, list[Span]]:
        if self._institution_spans is None:
            by_institution: dict[str, list[Span]] = {}
            for declaration in self.declarations:
                by_institution.setdefault(declaration.institution, []).extend(
                    declaration_spans(declaration)
                )
            self._institution_spans = {
                institution: _merge_spans(spans)
                for institution, spans in by_institution.items()
            }
        return self._institution_spans

    def covered_spans(self, minimum_institutions: int = 2) -> list[Span]:
        """Spans approved by at least ``minimum_institutions`` institutions."""
        spans_by_institution = self.institution_spans
        boundaries = set()
        for spans in spans_by_institution.values():
            for start, end in spans:
                boundaries.add(start)
                boundaries.add(end + 1)
        if not boundaries:
            return []
        ordered = sorted(boundaries)
        events: dict[int, list[tuple[str, int]]] = {}
        for institution, spans in spans_by_institution.items():
            for start, end in spans:
                events.setdefault(start, []).append((institution, 1))
                events.setdefault(end + 1, []).append((institution, -1))

        active: dict[str, int] = {}
        result: list[Span] = []
        open_start: int | None = None
        for position in ordered:
            for institution, delta in events.get(position, ()):
                count = active.get(institution, 0) + delta
                if count:
                    active[institution] = count
                else:
                    active.pop(institution, None)
            eligible = len(active) >= minimum_institutions
            if eligible and open_start is None:
                open_start = position
            elif not eligible and open_start is not None:
                result.append((open_start, position - 1))
                open_start = None
        return _merge_spans(result)

    def approvals_for(self, year: int, month: int, day: int) -> tuple[Approval, ...]:
        point = ordinal(year, month, day)
        approvals = []
        for declaration in self.declarations:
            spans = _declaration_spans(declaration.edtf)
            if _contains(spans, point):
                approvals.append(Approval(declaration.institution, declaration))
        return tuple(approvals)

    def query(self, start_year, end_year) -> "ReleaseWindow":
        """Query this version over two inclusive whole years."""
        return ReleaseWindow(self, start_year, end_year)


class ReleaseLedger:
    """Versioned collection of declarations and suspensions.

    The first version is published at construction.  Later versions are
    created only by completing an amendment batch that has received exactly the
    expected number of slips; incomplete batches never change the active
    version.
    """

    def __init__(
        self,
        declarations: Iterable[Declaration] = (),
        suspensions: Iterable[Suspension] = (),
        recurring_suspensions: Iterable[Suspension] = (),
        label: str = "v1",
    ):
        initial = Version(
            label,
            _register_declarations(declarations),
            list(suspensions) + list(recurring_suspensions),
            number=1,
        )
        self.versions: list[Version] = [initial]
        self._versions_by_label: dict[str, Version] = {label: initial}
        self._batches: dict[str, AmendmentBatch] = {}

    @property
    def active(self) -> Version:
        return self.versions[-1]

    def query(self, start_year, end_year) -> "ReleaseWindow":
        """Query the active version over two inclusive whole years."""
        return ReleaseWindow(self.active, start_year, end_year)

    def version(self, label: str | int) -> Version:
        """Look up a version by label, or by 0-based publication index."""
        if isinstance(label, int) and not isinstance(label, bool):
            try:
                return self.versions[label]
            except IndexError as err:
                raise KeyError(f"no version at index {label}") from err
        try:
            return self._versions_by_label[str(label)]
        except KeyError as err:
            raise KeyError(f"no version labelled {label!r}") from err

    def begin_batch(self, batch_id: str, expected_slips: int) -> AmendmentBatch:
        if batch_id in self._batches:
            raise ValueError(f"batch already exists: {batch_id!r}")
        if expected_slips < 0:
            raise ValueError("expected_slips must not be negative")
        batch = AmendmentBatch(batch_id, expected_slips)
        self._batches[batch_id] = batch
        return batch

    def add_slip(self, batch_id: str, slip: Operation | Sequence[Operation]):
        """Add one amendment slip, which may contain one or more operations."""
        batch = self._batches.get(batch_id)
        if batch is None:
            raise KeyError(f"no batch named {batch_id!r}")
        if batch.committed:
            raise ValueError(f"batch {batch_id!r} is already committed")
        if batch.complete:
            raise IncompleteBatchError(
                f"batch {batch_id!r} already has all expected slips"
            )
        if isinstance(slip, (list, tuple)):
            operations = list(slip)
        else:
            operations = [slip]
        batch.slips.append(operations)
        return batch

    def pending_slips(self, batch_id: str) -> int:
        return self._batches[batch_id].pending

    def complete_batch(self, batch_id: str, label: str | None = None) -> Version:
        batch = self._batches.get(batch_id)
        if batch is None:
            raise KeyError(f"no batch named {batch_id!r}")
        if batch.committed:
            if batch.version_label is None:
                raise ValueError(f"batch {batch_id!r} has no version")
            return self._versions_by_label[batch.version_label]
        if not batch.complete:
            raise IncompleteBatchError(
                f"batch {batch_id!r} has {batch.received_slips} of "
                f"{batch.expected_slips} slips"
            )
        declarations, suspensions = _apply_operations(
            self.active.declarations, self.active.suspensions, batch.operations
        )
        version_label = label or batch_id
        if version_label in self._versions_by_label:
            raise ValueError(f"version label already exists: {version_label!r}")
        version = Version(
            version_label,
            declarations,
            suspensions,
            number=len(self.versions) + 1,
        )
        self.versions.append(version)
        self._versions_by_label[version_label] = version
        batch.committed = True
        batch.version_label = version_label
        return version

    def abort_batch(self, batch_id: str) -> None:
        batch = self._batches.get(batch_id)
        if batch is None:
            raise KeyError(f"no batch named {batch_id!r}")
        if batch.committed:
            raise ValueError(f"batch {batch_id!r} is already committed")
        del self._batches[batch_id]


# ---------------------------------------------------------------------------
# Query window
# ---------------------------------------------------------------------------


def _coerce_date(value) -> tuple[int, int, int]:
    if isinstance(value, ReleaseDay):
        return value.year, value.month, value.day
    if isinstance(value, Explanation):
        return value.year, value.month, value.day
    if isinstance(value, Date):
        return int(value.year), int(value.month), int(value.day)
    if isinstance(value, str):
        text = value.strip()
        negative = text.startswith("-")
        if negative:
            text = text[1:]
        parts = text.split("-")
        if len(parts) != 3:
            raise ValueError(f"invalid date: {value!r}")
        year, month, day = (int(part) for part in parts)
        return (-year if negative else year), month, day
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        if len(value) == 3:
            return tuple(int(part) for part in value)
    raise ValueError(f"invalid date: {value!r}")


class ReleaseWindow:
    """Eligible days in an inclusive range of whole years."""

    def __init__(self, version: Version, start_year, end_year):
        self.version = version
        self.start_year = _coerce_year(start_year)
        self.end_year = _coerce_year(end_year)
        if self.start_year > self.end_year:
            raise ValueError("start year must not be later than end year")
        self.start_ordinal = ordinal(self.start_year, 1, 1)
        self.end_ordinal = ordinal(self.end_year, 12, 31)

        covered = []
        for start, end in version.covered_spans():
            if end < self.start_ordinal or start > self.end_ordinal:
                continue
            covered.append(
                (max(start, self.start_ordinal), min(end, self.end_ordinal))
            )
        self.spans = _merge_spans(covered)

        self._patterns = self._normalise_suspensions(version.suspensions)
        self._total = self._count_prefix(self.end_ordinal)

    def _normalise_suspensions(
        self, suspensions: Sequence[Suspension]
    ) -> list[RecurringDate]:
        by_day: dict[tuple[int, int], list[tuple[int, int]]] = {}
        for suspension in suspensions:
            pattern = suspension.pattern
            if pattern.never_exists:
                continue
            by_day.setdefault((pattern.month, pattern.day), []).append(
                (pattern.first_year, pattern.last_year)
            )
        patterns = []
        for (month, day), ranges in by_day.items():
            ranges = sorted(ranges)
            merged: list[list[int]] = []
            for first, last in ranges:
                if merged and first <= merged[-1][1] + 1:
                    merged[-1][1] = max(merged[-1][1], last)
                else:
                    merged.append([first, last])
            for first, last in merged:
                patterns.append(RecurringDate(month, day, first, last))
        return patterns

    def _count_covered(self, up_to: int) -> int:
        total = 0
        for start, end in self.spans:
            if start > up_to:
                break
            total += min(end, up_to) - start + 1
        return total

    def _count_excluded(self, up_to: int) -> int:
        total = 0
        for pattern in self._patterns:
            for start, end in self.spans:
                if start > up_to:
                    break
                total += _count_recurring_in_span(
                    pattern, start, min(end, up_to)
                )
        return total

    def _count_prefix(self, up_to: int) -> int:
        return self._count_covered(up_to) - self._count_excluded(up_to)

    def count(self) -> int:
        """Total eligible days, computed without enumerating them."""
        return self._total

    def __len__(self) -> int:
        return self._total

    def _is_excluded(self, point: int) -> bool:
        year, month, day = civil_from_ordinal(point)
        for pattern in self._patterns:
            if (
                pattern.month == month
                and pattern.day == day
                and pattern.first_year <= year <= pattern.last_year
            ):
                return True
        return False

    def _day_with_ordinal(self, point: int, number: int) -> ReleaseDay:
        year, month, day = civil_from_ordinal(point)
        return ReleaseDay(
            year,
            month,
            day,
            number,
            self.version.approvals_for(year, month, day),
        )

    def nth(self, number: int) -> ReleaseDay:
        """Return the 1-based ``number``-th eligible day in the window."""
        if number < 1 or number > self._total:
            raise IndexError(
                f"ordinal {number} is outside this window (0..{self._total})"
            )
        low = self.start_ordinal
        high = self.end_ordinal
        while low < high:
            middle = (low + high) // 2
            if self._count_prefix(middle) >= number:
                high = middle
            else:
                low = middle + 1
        return self._day_with_ordinal(low, number)

    def first(self) -> ReleaseDay | None:
        return self.nth(1) if self._total else None

    def last(self) -> ReleaseDay | None:
        return self.nth(self._total) if self._total else None

    def days(self, limit: int | None = None) -> Iterator[ReleaseDay]:
        """Yield eligible days in order; ``limit`` caps the number yielded."""
        if limit is not None and limit < 0:
            raise ValueError("limit must not be negative")
        if limit == 0 or not self._total:
            return
        yielded = 0
        for start, end in self.spans:
            for point in range(start, end + 1):
                if self._is_excluded(point):
                    continue
                yielded += 1
                if limit is not None and yielded > limit:
                    return
                yield self._day_with_ordinal(point, yielded)

    def __iter__(self) -> Iterator[ReleaseDay]:
        return self.days()

    def suspension_for(self, year: int, month: int, day: int) -> tuple[Suspension, ...]:
        matches = []
        for suspension in self.version.suspensions:
            pattern = suspension.pattern
            if (
                pattern.month == month
                and pattern.day == day
                and pattern.first_year <= year <= pattern.last_year
                and pattern.exists_in(year)
            ):
                matches.append(suspension)
        return tuple(matches)

    def explain(self, value) -> Explanation:
        year, month, day = _coerce_date(value)
        valid = valid_ymd(year, month, day)
        if not valid:
            return Explanation(
                year,
                month,
                day,
                False,
                INVALID_DATE,
                False,
                (),
                (),
                (),
            )
        point = ordinal(year, month, day)
        in_window = self.start_ordinal <= point <= self.end_ordinal
        approvals = self.version.approvals_for(year, month, day)
        institutions = tuple(
            sorted({approval.institution for approval in approvals})
        )
        suspensions = self.suspension_for(year, month, day)

        if not in_window:
            reason = OUT_OF_WINDOW
            eligible = False
        elif suspensions:
            reason = SUSPENDED
            eligible = False
        elif len(institutions) < 2:
            reason = INSUFFICIENT_INSTITUTIONS
            eligible = False
        else:
            reason = ELIGIBLE
            eligible = True

        return Explanation(
            year,
            month,
            day,
            eligible,
            reason,
            in_window,
            approvals,
            institutions,
            suspensions,
        )
