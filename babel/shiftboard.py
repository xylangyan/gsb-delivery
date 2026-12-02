"""
babel.shiftboard
~~~~~~~~~~~~~~~~

Optional *shift board* (班牌) output for shift-handover tables.

A shift board is printed from real UTC records but only carries the
workstation's existing locale hour/minute wording -- for the small page in
the task this is the ``Hm`` skeleton with ``en_GB`` (which resolves to
``HH:mm``) in ``America/New_York`` on the workday ``2024-11-03`` -- plus a
numeric UTC offset at endpoint positions that were explicitly approved.

The difficulty is the repeated wall-clock hour around a time-zone
transition.  On ``2024-11-03`` America/New_York falls back at 02:00 local
time, so ``01:20`` is printable twice on that workday: ``05:20Z`` at
``-04:00`` (first round, EDT) and ``06:20Z`` at ``-05:00`` (second round,
EST).  Ordinary interval formatting collapses two distinct instants whose
local strings are equal (see :func:`babel.dates.format_interval`, which
returns the single reading when both formatted endpoints agree).  The shift
board therefore always prints both endpoints of every row, even when both
look like ``01:30``.

Review procedure (the 复核 described with the task):

1. For every printed local endpoint, enumerate, on the given workday in the
   real timezone, all minute-aligned UTC candidates that print as that
   local hour/minute.  An endpoint carrying a numeric offset is pinned to
   the UTC instant implied by the wall time and that offset, validated
   against the zone candidates.
2. Solve the whole page as a constraint problem: shared handover numbers
   bind endpoint occurrences to one instant; a signed duration fixes the
   exact difference of its row; a row without a signed duration is a
   strictly ordered pair of distinct sequential occurrences; rows carrying
   a signed zero / equal moment may read as a single point.
3. Publishing searches the approved endpoint positions for the smallest
   number of true offset annotations that leaves exactly the original UTC
   interpretation.  Ties are resolved deterministically (earliest position
   in page order).  When no approved set disambiguates the page, the result
   reports all still-valid correspondences (normally two) and the positions
   that cannot be fixed.  The system clock is never consulted.

The canonical three-row page from the task, exercised by the module
doctest and ``tests/test_shift_board.py``::

    >>> from datetime import date, datetime, timezone
    >>> from babel.shiftboard import ShiftBoard, ShiftRow, EndpointRef
    >>> UTC = timezone.utc
    >>> def u(h, m):
    ...     return datetime(2024, 11, 3, h, m, tzinfo=UTC)
    >>> rows = [
    ...     ShiftRow(u(5, 10), u(5, 20), signed_minutes=10),
    ...     ShiftRow(u(5, 20), u(5, 30), signed_minutes=10),
    ...     ShiftRow(u(5, 30), u(6, 30)),
    ... ]
    >>> board = ShiftBoard(
    ...     workday=date(2024, 11, 3),
    ...     timezone="America/New_York",
    ...     rows=rows,
    ...     handover_numbers=["HB-01", "HB-02"],
    ...     locale="en_GB",
    ...     skeleton="Hm",
    ... )
    >>> published = board.publish()
    >>> published.status
    'unique'
    >>> published.offset_positions
    ()
    >>> published.lines
    ('01:10\\u201301:20', '01:20\\u201301:30', '01:30\\u201301:30')
    >>> assignment = published.report.interpretations[0]
    >>> assignment[EndpointRef(2, "start")]
    datetime.datetime(2024, 11, 3, 5, 30, tzinfo=datetime.timezone.utc)
    >>> assignment[EndpointRef(2, "end")]
    datetime.datetime(2024, 11, 3, 6, 30, tzinfo=datetime.timezone.utc)

For the original two-row page, offsets are only allowed at the first row's
end or the second row's end; a single true offset at either position makes
the page uniquely readable again::

    >>> two_rows = rows[:2]
    >>> two = ShiftBoard(
    ...     workday=date(2024, 11, 3),
    ...     timezone="America/New_York",
    ...     rows=two_rows,
    ...     handover_numbers=["HB-01"],
    ... )
    >>> plain = two.publish()
    >>> plain.status
    'ambiguous'
    >>> len(plain.interpretations)
    2
    >>> disambiguated = two.publish(allowed_positions=[
    ...     EndpointRef(0, "end"), EndpointRef(1, "end")])
    >>> disambiguated.status
    'unique'
    >>> disambiguated.offset_positions
    (EndpointRef(row=0, side='end'),)
    >>> disambiguated.lines[0]
    '01:10\\u201301:20-04:00'

This module is additive: :func:`babel.dates.format_interval` and the rest of
the ordinary date interval formatting are untouched.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from itertools import combinations
from typing import Any

from babel.core import Locale
from babel.dates import format_interval, format_skeleton, get_timezone, parse_pattern

__all__ = [
    "DEFAULT_LOCALE",
    "DEFAULT_SKELETON",
    "END",
    "OFFSET_ISO",
    "OFFSET_RFC",
    "START",
    "STATUS_AMBIGUOUS",
    "STATUS_INCONSISTENT",
    "STATUS_UNIQUE",
    "EndpointReading",
    "EndpointRef",
    "Handover",
    "PublishedBoard",
    "Reconciliation",
    "ShiftBoard",
    "ShiftRow",
    "VerificationReport",
    "build_shift_board",
    "enumerate_utc_candidates",
    "format_numeric_offset",
    "format_shift_board",
    "parse_board_text",
    "parse_endpoint_reading",
    "publish_shift_board",
    "reconcile_shift_board",
    "reconstruct_shift_board",
    "render_shift_board",
    "solve_readings",
    "verify_board_text",
    "verify_shift_board",
]

DEFAULT_LOCALE = "en_GB"
DEFAULT_SKELETON = "Hm"

OFFSET_ISO = "iso"
OFFSET_RFC = "rfc"

STATUS_UNIQUE = "unique"
STATUS_AMBIGUOUS = "ambiguous"
STATUS_INCONSISTENT = "inconsistent"

START = "start"
END = "end"
_SIDES = (START, END)

_UTC = timezone.utc
_MINUTE = timedelta(minutes=1)


def _fixed_offset_zone(offset: timedelta) -> tzinfo:
    return timezone(offset)


_ENDPOINT_WORDING_RE = re.compile(
    r"^\s*(?P<hour>\d{1,2}):(?P<minute>\d{2})"
    r"(?:[ \t]*(?P<sign>[+-])(?P<oh>\d{2}):?(?P<om>\d{2}))?\s*$",
)
_SEAM_RE = re.compile(r"^@(?P<number>\S+)\s*$")


def _as_date(value: date | str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value).strip())


def _as_timezone(value: str | tzinfo | None) -> tzinfo:
    if value is None:
        raise ValueError("a timezone is required for a shift board")
    return get_timezone(value)


def _to_utc_minute(value: datetime) -> datetime:
    if value.tzinfo is None:
        value = value.replace(tzinfo=_UTC)
    return value.astimezone(_UTC).replace(second=0, microsecond=0)


def _coerce_ref(value: EndpointRef | tuple[int, str] | Sequence[Any]) -> EndpointRef:
    return EndpointRef.coerce(value)


@dataclass(frozen=True, order=True)
class EndpointRef:
    """A printed endpoint position: row index (0-based) and ``"start"``/``"end"``."""

    row: int
    side: str

    def __post_init__(self) -> None:
        if not isinstance(self.row, int) or isinstance(self.row, bool) or self.row < 0:
            raise ValueError("EndpointRef.row must be a non-negative integer")
        if self.side not in _SIDES:
            raise ValueError("EndpointRef.side must be 'start' or 'end'")

    @classmethod
    def coerce(cls, value: EndpointRef | tuple[int, str] | Sequence[Any]) -> EndpointRef:
        if isinstance(value, EndpointRef):
            return value
        if isinstance(value, (tuple, list)) and len(value) == 2:
            row, side = value
            return cls(int(row), str(side))
        raise TypeError(f"cannot coerce {value!r} into an EndpointRef")

    def __str__(self) -> str:
        return f"row{self.row + 1}.{self.side}"


@dataclass(frozen=True)
class ShiftRow:
    """One recorded shift row with its original UTC endpoints.

    ``signed_minutes`` is the duration signed separately on site (minutes);
    ``None`` means no signed duration is available, in which case the two
    endpoints are treated as two distinct sequentially ordered occurrences.
    ``start_handover``/``end_handover`` optionally name the handover numbers
    printed at the row's boundaries; equal names across adjacent rows bind
    the endpoints to the same instant.
    """

    start: datetime
    end: datetime
    signed_minutes: int | None = None
    start_handover: str | None = None
    end_handover: str | None = None
    handover: str | None = None

    def utc_endpoint(self, side: str) -> datetime:
        return _to_utc_minute(self.start if side == START else self.end)

    @property
    def signed_duration(self) -> timedelta | None:
        if self.signed_minutes is None:
            return None
        return timedelta(minutes=int(self.signed_minutes))


@dataclass(frozen=True)
class Handover:
    """A handover number (交班号) shared by the listed endpoint occurrences.

    All listed endpoints are the same instant (the previous row's end and
    the next row's start at a shared handover).
    """

    number: str
    endpoints: tuple[EndpointRef, ...]

    def __post_init__(self) -> None:
        if not self.number or not str(self.number).strip():
            raise ValueError("a handover number must be non-empty")
        refs = tuple(EndpointRef.coerce(ref) for ref in self.endpoints)
        if len(refs) < 2:
            raise ValueError("a handover must bind at least two endpoint positions")
        object.__setattr__(self, "number", str(self.number))
        object.__setattr__(self, "endpoints", refs)


@dataclass(frozen=True)
class EndpointReading:
    """The published wording of one endpoint together with its UTC domain."""

    ref: EndpointRef
    text: str
    hour: int
    minute: int
    offset: timedelta | None
    candidates: tuple[datetime, ...]

    @property
    def domain(self) -> tuple[datetime, ...]:
        return self.candidates


@dataclass(frozen=True)
class VerificationReport:
    """Result of re-checking a board page against the real timezone."""

    status: str
    interpretations: tuple[dict[EndpointRef, datetime], ...]
    unresolved: tuple[EndpointRef, ...]
    invalid: tuple[EndpointRef, ...]
    readings: Mapping[EndpointRef, EndpointReading]
    handovers: tuple[Handover, ...]

    @property
    def unique_assignment(self) -> dict[EndpointRef, datetime] | None:
        if self.status == STATUS_UNIQUE and self.interpretations:
            return self.interpretations[0]
        return None

    def handover_instants(
        self,
        assignment: Mapping[EndpointRef, datetime] | None = None,
    ) -> dict[str, tuple[datetime, ...]]:
        """Map each handover number to the UTC instant(s) its members take."""
        if assignment is None:
            assignment = self.unique_assignment or {}
        result: dict[str, tuple[datetime, ...]] = {}
        for handover in self.handovers:
            instants = []
            for ref in handover.endpoints:
                if ref in assignment:
                    instant = assignment[ref]
                    if instant not in instants:
                        instants.append(instant)
            result[handover.number] = tuple(instants)
        return result


@dataclass(frozen=True)
class Reconciliation:
    """A published board plus a fresh re-read of its exact wording and the
    comparison against the original handover records."""

    published: PublishedBoard
    rechecked: VerificationReport
    matches_original: bool
    mismatches: tuple[str, ...]

    @property
    def handover_correspondence(self) -> dict[str, tuple[datetime, ...]]:
        return self.rechecked.handover_instants()


def format_numeric_offset(offset: timedelta, *, style: str = OFFSET_ISO) -> str:
    """Format a minute-precision UTC offset as ``+HH:MM`` (ISO) or ``+HHMM``."""
    total_minutes = int(round(offset.total_seconds() / 60))
    sign = "+" if total_minutes >= 0 else "-"
    absolute = abs(total_minutes)
    hours, minutes = divmod(absolute, 60)
    if style == OFFSET_RFC:
        return f"{sign}{hours:02d}{minutes:02d}"
    if style != OFFSET_ISO:
        raise ValueError(f"unknown offset style: {style!r}")
    return f"{sign}{hours:02d}:{minutes:02d}"


def parse_endpoint_reading(text: str) -> tuple[int, int, timedelta | None]:
    """Parse one published endpoint wording such as ``01:20`` or ``01:20-04:00``."""
    match = _ENDPOINT_WORDING_RE.match(text)
    if match is None:
        raise ValueError(f"cannot parse shift-board endpoint wording: {text!r}")
    hour = int(match.group("hour"))
    minute = int(match.group("minute"))
    if hour > 23 or minute > 59:
        raise ValueError(f"shift-board endpoint out of range: {text!r}")
    offset: timedelta | None = None
    if match.group("sign") is not None:
        offset_minutes = int(match.group("oh")) * 60 + int(match.group("om"))
        if match.group("sign") == "-":
            offset_minutes = -offset_minutes
        offset = timedelta(minutes=offset_minutes)
    return hour, minute, offset


def enumerate_utc_candidates(
    workday: date | str,
    timezone: str | tzinfo,
    hour: int,
    minute: int,
) -> tuple[datetime, ...]:
    """Return all minute-aligned UTC instants printing as ``HH:MM`` on the workday.

    The search window covers the whole local calendar day for every real
    timezone offset (including DST transitions and the repeated hour of a
    fall-back).  Only the supplied workday and timezone are used; the system
    clock is never read.
    """
    day = _as_date(workday)
    zone = _as_timezone(timezone)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("hour/minute must be within a day")

    window_start = datetime(day.year, day.month, day.day, tzinfo=_UTC) - timedelta(days=1)
    window_end = window_start + timedelta(days=3)
    candidates: list[datetime] = []
    instant = window_start
    while instant < window_end:
        local = instant.astimezone(zone)
        if local.date() == day and local.hour == hour and local.minute == minute:
            candidates.append(instant)
        instant += _MINUTE
    return tuple(candidates)


def make_endpoint_reading(
    ref: EndpointRef,
    text: str,
    workday: date | str,
    timezone: str | tzinfo,
) -> EndpointReading:
    """Build an :class:`EndpointReading` from published wording.

    Without an offset the domain is every zone candidate for the wall time.
    With a numeric offset the reading is pinned to the offset-implied UTC
    instant, but that instant must also be a real printable candidate in the
    workday's timezone; otherwise the domain is empty (unverifiable).
    """
    hour, minute, offset = parse_endpoint_reading(text)
    candidates = enumerate_utc_candidates(workday, timezone, hour, minute)
    if offset is None:
        domain = candidates
    else:
        pinned = (
            datetime(
                _as_date(workday).year,
                _as_date(workday).month,
                _as_date(workday).day,
                hour,
                minute,
                tzinfo=_fixed_offset_zone(offset),
            )
            .astimezone(_UTC)
            .replace(second=0, microsecond=0)
        )
        domain = (pinned,) if pinned in candidates else ()
    return EndpointReading(ref, text, hour, minute, offset, domain)


def _check_row_constraint(
    kind: str,
    signed_minutes: int | None,
    start_value: datetime,
    end_value: datetime,
) -> bool:
    if kind == "duration":
        return end_value - start_value == timedelta(minutes=int(signed_minutes))
    if kind == "strict":
        return start_value < end_value
    return start_value <= end_value


def solve_readings(
    readings: Sequence[EndpointReading] | Mapping[EndpointRef, EndpointReading],
    handovers: Sequence[Handover],
    row_count: int,
    signed_minutes: Sequence[int | None] | None = None,
    *,
    strict_unsigned: bool = True,
    solution_limit: int = 4096,
) -> list[dict[EndpointRef, datetime]]:
    """Solve the whole page as a small constraint problem.

    Equality groups come from handover numbers; each row contributes an
    exact signed-duration constraint when ``signed_minutes[i]`` is an int
    (including ``0`` for a signed same-moment point) or a strict ordering
    constraint when it is ``None`` and ``strict_unsigned`` is true.
    All globally consistent ref -> UTC assignments are returned in
    deterministic (earliest-instant-first) order, capped at
    ``solution_limit``.
    """
    if isinstance(readings, Mapping):
        reading_by_ref = dict(readings)
    else:
        reading_by_ref = {reading.ref: reading for reading in readings}

    expected_refs = tuple(
        EndpointRef(row, side) for row in range(row_count) for side in _SIDES
    )
    for ref in expected_refs:
        if ref not in reading_by_ref:
            raise ValueError(f"missing endpoint reading for {ref}")

    parent: dict[EndpointRef, EndpointRef] = {ref: ref for ref in expected_refs}

    def find(ref: EndpointRef) -> EndpointRef:
        root = ref
        while parent[root] != root:
            root = parent[root]
        while parent[ref] != ref:
            parent[ref], ref = root, parent[ref]
        return root

    def union(left: EndpointRef, right: EndpointRef) -> None:
        root_left = find(left)
        root_right = find(right)
        if root_left != root_right:
            parent[root_right] = root_left

    for handover in handovers:
        members = handover.endpoints
        for ref in members[1:]:
            union(members[0], ref)

    node_members: dict[EndpointRef, list[EndpointRef]] = {}
    for ref in expected_refs:
        node_members.setdefault(find(ref), []).append(ref)

    node_of = {ref: find(ref) for ref in expected_refs}

    domains: dict[EndpointRef, list[datetime]] = {}
    for node, members in node_members.items():
        domain: frozenset[datetime] | None = None
        for ref in members:
            ref_domain = frozenset(reading_by_ref[ref].candidates)
            domain = ref_domain if domain is None else domain & ref_domain
        domains[node] = sorted(domain or frozenset())

    constraints: list[tuple[EndpointRef, EndpointRef, str, int | None]] = []
    for row in range(row_count):
        start_ref = EndpointRef(row, START)
        end_ref = EndpointRef(row, END)
        signed = None if signed_minutes is None else signed_minutes[row]
        if signed is not None:
            kind = "duration"
        elif strict_unsigned:
            kind = "strict"
        else:
            kind = "nonstrict"
        constraints.append((node_of[start_ref], node_of[end_ref], kind, signed))

    ordered_nodes = sorted(
        node_members,
        key=lambda node: min(node_members[node]),
    )

    solutions: list[dict[EndpointRef, datetime]] = []
    assignment: dict[EndpointRef, datetime] = {}

    def constraints_ok(node: EndpointRef, value: datetime) -> bool:
        for node_start, node_end, kind, signed in constraints:
            if node_start == node and node_end in assignment:
                if not _check_row_constraint(kind, signed, value, assignment[node_end]):
                    return False
            elif node_end == node and node_start in assignment:
                if not _check_row_constraint(kind, signed, assignment[node_start], value):
                    return False
        return True

    def search(index: int) -> None:
        if len(solutions) >= solution_limit:
            return
        if index == len(ordered_nodes):
            solutions.append({ref: assignment[node_of[ref]] for ref in expected_refs})
            return
        node = ordered_nodes[index]
        for value in domains[node]:
            if constraints_ok(node, value):
                assignment[node] = value
                search(index + 1)
                del assignment[node]
                if len(solutions) >= solution_limit:
                    return

    search(0)
    return solutions


def _range_glue(locale: Locale, skeleton: str) -> str:
    """Return the literal separator Babel uses for an ``Hm``-style interval."""
    probe_start = datetime(2024, 1, 1, 1, 1)
    probe_end = datetime(2024, 1, 1, 1, 2)
    try:
        joined = format_interval(probe_start, probe_end, skeleton, locale=locale)
        left = format_skeleton(skeleton, probe_start, locale=locale)
        right = format_skeleton(skeleton, probe_end, locale=locale)
    except Exception:
        return "–"
    if (
        joined.startswith(left)
        and joined.endswith(right)
        and len(joined) >= len(left) + len(right)
    ):
        glue = joined[len(left) : len(joined) - len(right)]
        if glue:
            return glue
    return "–"


def parse_board_text(
    text: str,
    *,
    locale: Locale | str = DEFAULT_LOCALE,
    skeleton: str = DEFAULT_SKELETON,
) -> tuple[tuple[tuple[str, str], ...], tuple[tuple[int, str], ...]]:
    """Parse the published board wording back into row endpoint pairs and seams.

    Row lines are ``<start wording><separator><end wording>``; a seam line
    of the form ``@交班号`` between row ``i`` and row ``i+1`` records the
    shared handover at their common instant.  Returns
    ``(row_wordings, seams)`` where ``seams`` is a tuple of
    ``(row_index_after_which_the_marker_appears, handover_number)``.
    """
    loc = Locale.parse(locale) if not isinstance(locale, Locale) else locale
    glue = _range_glue(loc, skeleton)

    row_wordings: list[tuple[str, str]] = []
    seams: list[tuple[int, str]] = []
    pending_seam: str | None = None

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        seam_match = _SEAM_RE.match(line)
        if seam_match is not None:
            pending_seam = seam_match.group("number")
            continue
        if glue in line:
            left, right = line.split(glue, 1)
        else:
            endpoints = _split_endpoint_wordings(line)
            if endpoints is None:
                raise ValueError(f"cannot parse shift-board line: {raw_line!r}")
            left, right = endpoints
        left = left.strip()
        right = right.strip()
        parse_endpoint_reading(left)
        parse_endpoint_reading(right)
        row_index = len(row_wordings)
        row_wordings.append((left, right))
        if pending_seam is not None:
            seams.append((row_index - 1, pending_seam))
            pending_seam = None

    if pending_seam is not None:
        raise ValueError("a handover marker must follow a row line")
    if not row_wordings:
        raise ValueError("shift-board text contains no rows")
    return tuple(row_wordings), tuple(seams)


def _split_endpoint_wordings(line: str) -> tuple[str, str] | None:
    matches = list(_ENDPOINT_WORDING_RE.finditer(line))
    if len(matches) < 2:
        return None
    first = matches[0]
    second = matches[1]
    return line[first.start() : first.end()].strip(), line[
        second.start() : second.end()
    ].strip()


@dataclass(frozen=True)
class PublishedBoard:
    """The result of publishing a :class:`ShiftBoard`."""

    board: ShiftBoard
    endpoint_texts: Mapping[EndpointRef, str]
    lines: tuple[str, ...]
    text: str
    offset_positions: tuple[EndpointRef, ...]
    minimal_plans: tuple[tuple[EndpointRef, ...], ...]
    report: VerificationReport

    @property
    def status(self) -> str:
        return self.report.status

    @property
    def interpretations(self) -> tuple[dict[EndpointRef, datetime], ...]:
        return self.report.interpretations

    @property
    def unresolved(self) -> tuple[EndpointRef, ...]:
        return self.report.unresolved

    def verification(self) -> VerificationReport:
        """Re-read the exact published ``text`` and re-solve the page."""
        return verify_board_text(
            self.text,
            workday=self.board.workday,
            timezone=self.board.timezone,
            signed_minutes=tuple(row.signed_minutes for row in self.board.rows),
            locale=self.board.locale,
            skeleton=self.board.skeleton,
            offset_format=self.board.offset_format,
        )

    def cross_check(self) -> Reconciliation:
        """Re-open the published wording and compare it with the originals."""
        rechecked = self.verification()
        mismatches: list[str] = []
        matches = rechecked.status == STATUS_UNIQUE
        if not matches:
            mismatches.append(
                f"published board is {rechecked.status}; "
                f"{len(rechecked.interpretations)} interpretation(s)",
            )
        else:
            assignment = rechecked.unique_assignment or {}
            for ref, original in self.board.ground_truth_assignment().items():
                actual = assignment.get(ref)
                if actual != original:
                    matches = False
                    mismatches.append(
                        f"{ref}: published wording re-opens as {actual!r}, "
                        f"original is {original!r}",
                    )
            for handover in self.board.handovers:
                instants = rechecked.handover_instants(assignment).get(handover.number, ())
                if len(set(instants)) != 1:
                    matches = False
                    mismatches.append(
                        f"handover {handover.number!r} does not read as one instant: {instants!r}",
                    )
                else:
                    expected = {
                        self.board.ground_truth_assignment()[ref] for ref in handover.endpoints
                    }
                    if set(instants) != expected:
                        matches = False
                        mismatches.append(
                            f"handover {handover.number!r} re-opens as {instants!r}, "
                            f"original links {sorted(expected)}",
                        )
        return Reconciliation(
            published=self,
            rechecked=rechecked,
            matches_original=matches,
            mismatches=tuple(mismatches),
        )

    def board_table(self) -> str:
        """Return a compact human-readable table of the published board."""
        seam_number = self.board.seam_numbers()
        header = f"{'row':>3}  {'start':<14} {'end':<14} handover"
        rows_out = [header]
        for index in range(len(self.lines)):
            start_text = self.endpoint_texts[EndpointRef(index, START)]
            end_text = self.endpoint_texts[EndpointRef(index, END)]
            seam = seam_number.get(index, "")
            rows_out.append(f"{index + 1:>3}  {start_text:<14} {end_text:<14} {seam}")
        return "\n".join(rows_out)


class ShiftBoard:
    """A shift-handover page: workday, real timezone, ordered rows and links."""

    def __init__(
        self,
        *,
        workday: date | str,
        timezone: str | tzinfo,
        rows: Sequence[ShiftRow | Mapping[str, Any]],
        handovers: Sequence[Handover | tuple[str, Sequence[EndpointRef]]] = (),
        handover_numbers: Sequence[str] | None = None,
        locale: Locale | str = DEFAULT_LOCALE,
        skeleton: str = DEFAULT_SKELETON,
        offset_format: str = OFFSET_ISO,
    ) -> None:
        self.workday = _as_date(workday)
        self.timezone = _as_timezone(timezone)
        self.rows = tuple(_coerce_row(row) for row in rows)
        if not self.rows:
            raise ValueError("a shift board needs at least one row")
        self.locale = Locale.parse(locale) if not isinstance(locale, Locale) else locale
        self.skeleton = skeleton
        if offset_format not in (OFFSET_ISO, OFFSET_RFC):
            raise ValueError(f"unknown offset format: {offset_format!r}")
        self.offset_format = offset_format
        self.handovers = self._build_handovers(handovers, handover_numbers)
        self.slots = tuple(
            EndpointRef(row, side) for row in range(len(self.rows)) for side in _SIDES
        )
        self._glue = _range_glue(self.locale, self.skeleton)
        self._ground_truth = {
            ref: self.rows[ref.row].utc_endpoint(ref.side) for ref in self.slots
        }

    def ground_truth_assignment(self) -> dict[EndpointRef, datetime]:
        return dict(self._ground_truth)

    def seam_numbers(self) -> dict[int, str]:
        """Map junction row index ``i`` (between rows ``i`` and ``i+1``) to number."""
        result: dict[int, str] = {}
        for handover in self.handovers:
            refs = set(handover.endpoints)
            for row in range(len(self.rows) - 1):
                seam_refs = {EndpointRef(row, END), EndpointRef(row + 1, START)}
                if seam_refs.issubset(refs) and row not in result:
                    result[row] = handover.number
        return result

    def _build_handovers(
        self,
        explicit: Sequence[Handover | tuple[str, Sequence[EndpointRef]]],
        handover_numbers: Sequence[str] | None,
    ) -> tuple[Handover, ...]:
        groups: dict[str, list[EndpointRef]] = {}

        def add(number: str, refs: Sequence[EndpointRef]) -> None:
            groups.setdefault(str(number), [])
            for ref in refs:
                coerced = EndpointRef.coerce(ref)
                if coerced not in groups[str(number)]:
                    groups[str(number)].append(coerced)

        for item in explicit:
            if isinstance(item, Handover):
                add(item.number, item.endpoints)
            else:
                number, refs = item
                if isinstance(refs, int):
                    add(
                        number,
                        (EndpointRef(refs, END), EndpointRef(refs + 1, START)),
                    )
                else:
                    add(number, refs)

        if handover_numbers is not None:
            if isinstance(handover_numbers, Mapping):
                for seam_index, number in handover_numbers.items():
                    row = int(seam_index)
                    add(number, (EndpointRef(row, END), EndpointRef(row + 1, START)))
            else:
                numbers = tuple(handover_numbers)
                if len(numbers) != len(self.rows) - 1:
                    raise ValueError(
                        "handover_numbers must have one entry per junction "
                        f"({len(self.rows) - 1}), got {len(numbers)}",
                    )
                for row, number in enumerate(numbers):
                    add(number, (EndpointRef(row, END), EndpointRef(row + 1, START)))

        for index, row in enumerate(self.rows):
            if row.start_handover is not None:
                add(row.start_handover, (EndpointRef(index, START),))
            if row.end_handover is not None:
                add(row.end_handover, (EndpointRef(index, END),))
            if row.handover is not None and index + 1 < len(self.rows):
                next_handover = self.rows[index + 1].handover
                if next_handover is not None and str(next_handover) == str(row.handover):
                    add(
                        row.handover,
                        (EndpointRef(index, END), EndpointRef(index + 1, START)),
                    )

        handovers = []
        for number, refs in groups.items():
            unique_refs = tuple(refs)
            if len(set(unique_refs)) >= 2:
                handovers.append(Handover(number, unique_refs))
        return tuple(handovers)

    def _format_endpoint_text(self, ref: EndpointRef, annotated: bool) -> str:
        local = self._ground_truth[ref].astimezone(self.timezone)
        clock = format_skeleton(self.skeleton, local, locale=self.locale)
        if not annotated:
            return clock
        token = "xxx" if self.offset_format == OFFSET_ISO else "xx"
        suffix = parse_pattern(token).apply(local, self.locale)
        return f"{clock}{suffix}"

    def _readings_for_plan(
        self, plan: frozenset[EndpointRef],
    ) -> dict[EndpointRef, EndpointReading]:
        readings = {}
        for ref in self.slots:
            text = self._format_endpoint_text(ref, ref in plan)
            readings[ref] = make_endpoint_reading(ref, text, self.workday, self.timezone)
        return readings

    def _solve(
        self, readings: Mapping[EndpointRef, EndpointReading],
    ) -> list[dict[EndpointRef, datetime]]:
        return solve_readings(
            tuple(readings[ref] for ref in self.slots),
            self.handovers,
            len(self.rows),
            signed_minutes=tuple(row.signed_minutes for row in self.rows),
        )

    def _build_report(
        self,
        readings: Mapping[EndpointRef, EndpointReading],
        solutions: Sequence[dict[EndpointRef, datetime]],
    ) -> VerificationReport:
        if len(solutions) == 0:
            status = STATUS_INCONSISTENT
        elif len(solutions) == 1:
            status = STATUS_UNIQUE
        else:
            status = STATUS_AMBIGUOUS

        varying: set[EndpointRef] = set()
        if len(solutions) > 1:
            for ref in self.slots:
                values = {solution[ref] for solution in solutions}
                if len(values) > 1:
                    varying.add(ref)
        invalid = tuple(ref for ref in self.slots if not readings[ref].candidates)
        return VerificationReport(
            status=status,
            interpretations=tuple(solutions),
            unresolved=tuple(sorted(varying)),
            invalid=invalid,
            readings=readings,
            handovers=self.handovers,
        )

    def render_row_lines(self, plan: frozenset[EndpointRef] = frozenset()) -> tuple[str, ...]:
        texts = {ref: self._format_endpoint_text(ref, ref in plan) for ref in self.slots}
        lines = []
        for row in range(len(self.rows)):
            start_text = texts[EndpointRef(row, START)]
            end_text = texts[EndpointRef(row, END)]
            lines.append(f"{start_text}{self._glue}{end_text}")
        return tuple(lines)

    def render_page_text(self, lines: Sequence[str]) -> str:
        seams = self.seam_numbers()
        parts: list[str] = []
        for index, line in enumerate(lines):
            parts.append(line)
            number = seams.get(index)
            if number is not None:
                parts.append(f"@{number}")
        return "\n".join(parts)

    def publish(
        self,
        allowed_positions: Sequence[EndpointRef | tuple[int, str]] = (),
        *,
        tie: str = "first",
    ) -> PublishedBoard:
        """Publish the minimal-offset board that is uniquely interpretable.

        ``allowed_positions`` lists the only endpoint positions at which a
        numeric UTC offset may be printed.  The search tries annotation sets
        of increasing size and keeps the smallest cardinality that yields
        exactly the original UTC interpretation; at a fixed size the
        lexicographically first plan in page order is chosen (``tie="last"``
        chooses the last).  When no set succeeds, the plain board is returned
        with an :class:`VerificationReport` carrying every valid reading.
        """
        if tie not in ("first", "last"):
            raise ValueError("tie must be 'first' or 'last'")

        allowed = tuple(
            dict.fromkeys(_coerce_ref(position) for position in allowed_positions),
        )
        slot_set = set(self.slots)
        for ref in allowed:
            if ref not in slot_set:
                raise ValueError(f"allowed offset position {ref} is not a board endpoint")
        allowed_set = set(allowed)
        allowed_ordered = tuple(ref for ref in self.slots if ref in allowed_set)

        ground_truth = self.ground_truth_assignment()
        chosen_plan: tuple[EndpointRef, ...] = ()
        minimal_plans: tuple[tuple[EndpointRef, ...], ...] = ()

        for size in range(0, len(allowed_ordered) + 1):
            feasible: list[tuple[EndpointRef, ...]] = []
            for combo in combinations(allowed_ordered, size):
                plan = frozenset(combo)
                readings = self._readings_for_plan(plan)
                solutions = self._solve(readings)
                if len(solutions) == 1 and solutions[0] == ground_truth:
                    feasible.append(combo)
            if feasible:
                minimal_plans = tuple(feasible)
                chosen_plan = feasible[0] if tie == "first" else feasible[-1]
                break

        plan_set = frozenset(chosen_plan)
        endpoint_texts = {
            ref: self._format_endpoint_text(ref, ref in plan_set) for ref in self.slots
        }
        lines = self.render_row_lines(plan_set)
        text = self.render_page_text(lines)

        final_readings = self._readings_for_plan(plan_set)
        solutions = self._solve(final_readings)
        report = self._build_report(final_readings, solutions)

        return PublishedBoard(
            board=self,
            endpoint_texts=endpoint_texts,
            lines=lines,
            text=text,
            offset_positions=chosen_plan,
            minimal_plans=minimal_plans,
            report=report,
        )


def _coerce_row(row: ShiftRow | Mapping[str, Any]) -> ShiftRow:
    if isinstance(row, ShiftRow):
        return row
    if isinstance(row, Mapping):

        def pick(*keys: str) -> Any:
            for key in keys:
                if key in row and row[key] is not None:
                    return row[key]
            return None

        signed = pick(
            "signed_minutes",
            "signed_duration_minutes",
            "duration_minutes",
            "signed_duration",
            "duration",
            "signed",
        )
        if isinstance(signed, timedelta):
            signed = int(signed.total_seconds() // 60)
        elif signed is not None:
            signed = int(signed)
        return ShiftRow(
            start=pick("start", "start_utc", "start_time"),
            end=pick("end", "end_utc", "end_time"),
            signed_minutes=signed,
            start_handover=pick("start_handover", "start_handover_number"),
            end_handover=pick("end_handover", "end_handover_number"),
            handover=pick("handover", "handover_id", "handover_number", "交班号"),
        )
    raise TypeError(f"cannot coerce {row!r} into a ShiftRow")


def build_shift_board(
    rows: Sequence[ShiftRow | Mapping[str, Any]],
    workday: date | str,
    timezone: str | tzinfo,
    *,
    handovers: Sequence[Handover | tuple[str, Sequence[EndpointRef]]] = (),
    handover_numbers: Sequence[str] | None = None,
    locale: Locale | str = DEFAULT_LOCALE,
    skeleton: str = DEFAULT_SKELETON,
    offset_format: str = OFFSET_ISO,
) -> ShiftBoard:
    """Construct a :class:`ShiftBoard` from recorded UTC rows."""
    return ShiftBoard(
        workday=workday,
        timezone=timezone,
        rows=rows,
        handovers=handovers,
        handover_numbers=handover_numbers,
        locale=locale,
        skeleton=skeleton,
        offset_format=offset_format,
    )


def publish_shift_board(
    rows: Sequence[ShiftRow | Mapping[str, Any]],
    workday: date | str,
    timezone: str | tzinfo,
    *,
    allowed_positions: Sequence[EndpointRef | tuple[int, str]] = (),
    handovers: Sequence[Handover | tuple[str, Sequence[EndpointRef]]] = (),
    handover_numbers: Sequence[str] | None = None,
    locale: Locale | str = DEFAULT_LOCALE,
    skeleton: str = DEFAULT_SKELETON,
    offset_format: str = OFFSET_ISO,
    tie: str = "first",
) -> PublishedBoard:
    """Build the board and publish its minimum-offset unambiguous wording."""
    board = build_shift_board(
        rows,
        workday,
        timezone,
        handovers=handovers,
        handover_numbers=handover_numbers,
        locale=locale,
        skeleton=skeleton,
        offset_format=offset_format,
    )
    return board.publish(allowed_positions=allowed_positions, tie=tie)


def render_shift_board(**kwargs: Any) -> PublishedBoard:
    """Alias for :func:`publish_shift_board`."""
    return publish_shift_board(**kwargs)


def format_shift_board(
    rows: Sequence[ShiftRow | Mapping[str, Any]],
    workday: date | str,
    timezone: str | tzinfo,
    *,
    allowed_positions: Sequence[EndpointRef | tuple[int, str]] = (),
    handovers: Sequence[Handover | tuple[str, Sequence[EndpointRef]]] = (),
    handover_numbers: Sequence[str] | None = None,
    locale: Locale | str = DEFAULT_LOCALE,
    skeleton: str = DEFAULT_SKELETON,
    offset_format: str = OFFSET_ISO,
    tie: str = "first",
) -> str:
    """Return the published shift-board page wording (an optional Babel output).

    The wording follows the locale's ``skeleton`` hour/minute format (the
    default is ``Hm`` -> ``HH:mm`` for ``en_GB``); numeric UTC offsets are
    only appended at ``allowed_positions`` and only as the true offset of
    the recorded instant.  The page is the minimum-offset publication that
    leaves the original UTC interpretation unique; in the ambiguous failure
    case the plain wording is returned and the full report is available via
    :func:`publish_shift_board`.
    """
    return publish_shift_board(
        rows,
        workday,
        timezone,
        allowed_positions=allowed_positions,
        handovers=handovers,
        handover_numbers=handover_numbers,
        locale=locale,
        skeleton=skeleton,
        offset_format=offset_format,
        tie=tie,
    ).text


def verify_board_text(
    text: str,
    *,
    workday: date | str,
    timezone: str | tzinfo,
    signed_minutes: Sequence[int | None] | None = None,
    locale: Locale | str = DEFAULT_LOCALE,
    skeleton: str = DEFAULT_SKELETON,
    offset_format: str = OFFSET_ISO,  # noqa: ARG001 - reserved for parser symmetry
) -> VerificationReport:
    """Re-open published board wording and recover every valid UTC page reading.

    This is the review entry point: it parses the actual printed lines and
    ``@交班号`` seams, enumerates real-zone UTC candidates for every endpoint
    on the workday, and solves the page with the signed durations and the
    shared handover links.  It never uses the system clock.
    """
    row_wordings, seams = parse_board_text(text, locale=locale, skeleton=skeleton)
    row_count = len(row_wordings)
    if signed_minutes is not None and len(signed_minutes) != row_count:
        raise ValueError(
            f"signed_minutes has {len(signed_minutes)} entries for {row_count} rows",
        )

    handovers = tuple(
        Handover(number, (EndpointRef(row_index, END), EndpointRef(row_index + 1, START)))
        for row_index, number in seams
    )

    readings: dict[EndpointRef, EndpointReading] = {}
    for row_index, (start_text, end_text) in enumerate(row_wordings):
        for side, wording in ((START, start_text), (END, end_text)):
            ref = EndpointRef(row_index, side)
            readings[ref] = make_endpoint_reading(ref, wording, workday, timezone)

    solutions = solve_readings(
        tuple(readings[EndpointRef(row, side)] for row in range(row_count) for side in _SIDES),
        handovers,
        row_count,
        signed_minutes=signed_minutes,
    )

    if len(solutions) == 0:
        status = STATUS_INCONSISTENT
    elif len(solutions) == 1:
        status = STATUS_UNIQUE
    else:
        status = STATUS_AMBIGUOUS

    slots = tuple(EndpointRef(row, side) for row in range(row_count) for side in _SIDES)
    varying: set[EndpointRef] = set()
    if len(solutions) > 1:
        for ref in slots:
            if len({solution[ref] for solution in solutions}) > 1:
                varying.add(ref)
    invalid = tuple(ref for ref in slots if not readings[ref].candidates)

    return VerificationReport(
        status=status,
        interpretations=tuple(solutions),
        unresolved=tuple(sorted(varying)),
        invalid=invalid,
        readings=readings,
        handovers=handovers,
    )


verify_shift_board = verify_board_text
reconstruct_shift_board = verify_board_text


def reconcile_shift_board(
    rows: Sequence[ShiftRow | Mapping[str, Any]],
    workday: date | str,
    timezone: str | tzinfo,
    *,
    allowed_positions: Sequence[EndpointRef | tuple[int, str]] = (),
    handovers: Sequence[Handover | tuple[str, Sequence[EndpointRef]]] = (),
    handover_numbers: Sequence[str] | None = None,
    locale: Locale | str = DEFAULT_LOCALE,
    skeleton: str = DEFAULT_SKELETON,
    offset_format: str = OFFSET_ISO,
    tie: str = "first",
) -> Reconciliation:
    """Publish the board, re-open its exact wording, and cross-check originals.

    Returns a :class:`Reconciliation` whose ``matches_original`` is true only
    when the freshly parsed wording yields exactly the original UTC
    assignment and every shared handover reads as one instant.
    """
    published = publish_shift_board(
        rows,
        workday,
        timezone,
        allowed_positions=allowed_positions,
        handovers=handovers,
        handover_numbers=handover_numbers,
        locale=locale,
        skeleton=skeleton,
        offset_format=offset_format,
        tie=tie,
    )
    return published.cross_check()


def _demo() -> None:
    import sys

    def utc(hour: int, minute: int) -> datetime:
        return datetime(2024, 11, 3, hour, minute, tzinfo=_UTC)

    workday = date(2024, 11, 3)
    zone = "America/New_York"

    two_rows = [
        ShiftRow(utc(5, 10), utc(5, 20), signed_minutes=10),
        ShiftRow(utc(5, 20), utc(5, 30), signed_minutes=10),
    ]
    two_board = ShiftBoard(
        workday=workday,
        timezone=zone,
        rows=two_rows,
        handover_numbers=["HB-01"],
    )

    print("== 1a. two rows, no offsets: two valid rounds ==")
    plain = two_board.publish()
    print(plain.text)
    print("status:", plain.status, "| interpretations:", len(plain.interpretations))
    for index, interpretation in enumerate(plain.interpretations, 1):
        print(
            f"  reading {index}:",
            {str(ref): value.isoformat() for ref, value in sorted(interpretation.items())},
        )
    print("  unresolved:", [str(ref) for ref in plain.unresolved])

    print("\n== 1b. one approved offset at the first row end ==")
    marked = two_board.publish(
        allowed_positions=[EndpointRef(0, END), EndpointRef(1, END)],
    )
    print(marked.text)
    print(
        "status:", marked.status, "| offsets:", [str(ref) for ref in marked.offset_positions],
    )
    check = marked.cross_check()
    print("round-trip matches original:", check.matches_original, check.mismatches or "")
    print(
        "handover correspondence:",
        {
            number: tuple(instant.isoformat() for instant in instants)
            for number, instants in check.handover_correspondence.items()
        },
    )

    three_rows = two_rows + [ShiftRow(utc(5, 30), utc(6, 30))]
    three_board = ShiftBoard(
        workday=workday,
        timezone=zone,
        rows=three_rows,
        handover_numbers=["HB-01", "HB-02"],
    )
    print("\n== 2. three rows, two shared handovers, no offsets needed ==")
    three = three_board.publish()
    print(three.text)
    print("status:", three.status, "| offsets:", [str(ref) for ref in three.offset_positions])
    check3 = three.cross_check()
    print("round-trip matches original:", check3.matches_original, check3.mismatches or "")
    print(three.board_table())

    print("\n== 3. no approved set can disambiguate: two correspondences ==")
    weak_board = ShiftBoard(
        workday=workday,
        timezone=zone,
        rows=[ShiftRow(utc(5, 10), utc(5, 20))],
    )
    weak = weak_board.publish(allowed_positions=())
    print(weak.text)
    print("status:", weak.status)
    for index, interpretation in enumerate(weak.interpretations, 1):
        print(
            f"  correspondence {index}:",
            {str(ref): value.isoformat() for ref, value in sorted(interpretation.items())},
        )
    print("  unverifiable positions:", [str(ref) for ref in weak.unresolved])

    sys.stdout.flush()


if __name__ == "__main__":  # pragma: no cover
    _demo()
