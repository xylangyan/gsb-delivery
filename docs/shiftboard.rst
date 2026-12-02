.. -*- mode: rst; encoding: utf-8 -*-

.. _shift-board:

===========
Shift Board
===========

The ``babel.shiftboard`` module adds an **optional** shift-board (班牌) output
for shift-handover tables.  It is built on top of Babel's existing locale
and skeleton formatting, so the clock wording follows the workstation
locale -- for example the ``Hm`` skeleton with ``en_GB`` resolves to
``HH:mm`` and renders ``01:20``.

The problem it solves is ambiguity around a daylight-saving transition.
On ``2024-11-03`` the ``America/New_York`` zone falls back at 02:00 local
time, so the wall time ``01:20`` occurs twice: ``05:20Z`` during the first
(``-04:00``) round and ``06:20Z`` during the second (``-05:00``) round.
Plain interval formatting collapses two distinct instants that produce the
same local string (``format_interval`` returns a single reading when both
endpoints format identically).  A shift board instead always prints both
endpoints of every row, and can re-check the printed page against UTC.

Publishing a board
------------------

Rows are :class:`~babel.shiftboard.ShiftRow` values holding the original
UTC endpoints (minute precision), an optional separately signed duration
in minutes, and optional handover labels.  Consecutive rows that share a
handover number are the same instant at the seam (the previous row's end
equals the next row's start).

.. code-block:: pycon

    >>> from datetime import date, datetime, timezone
    >>> from babel.shiftboard import ShiftBoard, ShiftRow, EndpointRef
    >>> UTC = timezone.utc
    >>> def utc(hour, minute):
    ...     return datetime(2024, 11, 3, hour, minute, tzinfo=UTC)
    >>> rows = [
    ...     ShiftRow(utc(5, 10), utc(5, 20), signed_minutes=10),
    ...     ShiftRow(utc(5, 20), utc(5, 30), signed_minutes=10),
    ... ]
    >>> board = ShiftBoard(
    ...     workday=date(2024, 11, 3),
    ...     timezone="America/New_York",
    ...     rows=rows,
    ...     handover_numbers=["HB-01"],
    ...     locale="en_GB",
    ...     skeleton="Hm",
    ... )
    >>> board.publish().text
    '01:10–01:20\n@HB-01\n01:20–01:30'

Without offsets the page is genuinely ambiguous: the two signed ten-minute
rows and the shared handover admit both the early round (``05:10``--
``05:30Z``) and the late round (``06:10``--``06:30Z``).

Offsets are only ever added at endpoint positions explicitly approved by
the caller (``allowed_positions``), and the appended value is the true
numeric UTC offset of the recorded instant, formatted with the same locale
hour/minute style plus an ISO offset such as ``-04:00``.  Publishing
searches annotation sets of increasing size and keeps the minimum number of
offsets that leave exactly the original UTC interpretation; ties are
resolved by earliest page order (pass ``tie="last"`` for the other
minimum plan, or inspect ``PublishedBoard.minimal_plans``).

.. code-block:: pycon

    >>> published = board.publish(
    ...     allowed_positions=[EndpointRef(0, "end"), EndpointRef(1, "end")]
    ... )
    >>> published.status
    'unique'
    >>> published.offset_positions
    (EndpointRef(row=0, side='end'),)
    >>> print(published.text)
    01:10–01:20-04:00
    @HB-01
    01:20–01:30

A single true offset at either approved end propagates through the signed
durations and the shared handover and recovers both rows.

When a third row is added that starts at ``05:30Z`` and ends at
``06:30Z`` with no signed duration, its two endpoints both print as
``01:30`` -- the first in the early round and the second in the late round.
The unsigned row is a strictly ordered pair of distinct sequential
occurrences, and the two shared handovers constrain the whole chain so that
the page becomes unique without any offset:

.. code-block:: pycon

    >>> three_rows = rows + [ShiftRow(utc(5, 30), utc(6, 30))]
    >>> three_board = ShiftBoard(
    ...     workday=date(2024, 11, 3),
    ...     timezone="America/New_York",
    ...     rows=three_rows,
    ...     handover_numbers=["HB-01", "HB-02"],
    ... )
    >>> result = three_board.publish()
    >>> result.lines
    ('01:10–01:20', '01:20–01:30', '01:30–01:30')
    >>> result.status
    'unique'

Re-checking the published wording
---------------------------------

The duty officer only has the printed board, the workday, the timezone and
the separately signed durations.  :func:`~babel.shiftboard.verify_board_text`
parses the actual published lines (``HH:MM`` endpoints, optional numeric
offsets and ``@handover`` seams), enumerates every real-zone UTC candidate
for each endpoint on the workday, and solves the full page with the
handover equalities, row order and signed durations.  The system clock is
never used.

When no set of approved positions can make the page unique, the result has
status ``ambiguous`` and carries every still-valid correspondence (the
canonical fall-back page yields exactly the early and late readings) plus
``unresolved`` positions; readings with no valid zone candidate are listed
in ``invalid`` and yield status ``inconsistent``.

:meth:`~babel.shiftboard.PublishedBoard.cross_check` re-parses the exact
published text and compares the recovered UTC assignment and handover
instants with the original records; :func:`~babel.shiftboard.reconcile_shift_board`
performs publish, re-read and cross-check in one call.

The ordinary :func:`babel.dates.format_interval` behaviour is unchanged;
the shift-board output is purely additive.  The same API is available as
``babel.shift_board`` (snake-case module), through lazy aliases on
``babel.dates`` and at the top-level ``babel`` package.  A runnable
walkthrough of the scenarios above is available with
``python -m babel.shiftboard``.
"""
