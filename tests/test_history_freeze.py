"""Acceptance tests for the optional frozen reading position on
:class:`pyte.HistoryScreen`.

The scenario mirrors the scheduling-room workflow: a two-row screen
rolls a batch-numbered ``A`` and two literally identical ``ready`` lines
into history; the page top is circled on the *second* ``ready``
occurrence.  Afterwards delete-line and local scroll commands keep the
live terminal moving, the earlier ``ready`` position is retired while
the circle stays on the second occurrence, a resize changes both
dimensions and the scrolling region is reverse-scrolled once, and the
circled row is eventually evicted by history capacity -- the circle must
report eviction instead of latching onto the first ``ready`` or a newly
printed same-text line.  Clearing history voids the circle.

Every byte stream is also fed to a plain :class:`HistoryScreen` that
never browses old pages; the frozen screen's live state must match it
after each key operation.
"""
import pytest

import pyte
from pyte import control as ctrl, modes as mo
from pyte.screens import FrozenReadingPosition, Margins, render_history_line


COLUMNS = 12
LINES = 2
HISTORY = 12


def render_lines(lines, columns):
    return [render_history_line(line, columns) for line in lines]


def line_text(line, columns=COLUMNS):
    return render_history_line(line, columns).strip()


def assert_live_equivalent(frozen, reference, columns=COLUMNS):
    """The frozen screen's *live* terminal state equals the plain one."""
    assert frozen.display == reference.display
    assert (frozen.cursor.x, frozen.cursor.y, frozen.cursor.hidden) == (
        reference.cursor.x, reference.cursor.y, reference.cursor.hidden)
    assert frozen.margins == reference.margins
    assert render_lines(frozen.history.top, columns) == \
        render_lines(reference.history.top, columns)
    assert render_lines(frozen.history.bottom, columns) == \
        render_lines(reference.history.bottom, columns)


def make_pair(columns=COLUMNS, lines=LINES, history=HISTORY):
    frozen = pyte.HistoryScreen(columns, lines, history=history)
    reference = pyte.HistoryScreen(columns, lines, history=history)
    frozen.set_mode(mo.LNM)
    reference.set_mode(mo.LNM)
    frozen_stream = pyte.Stream(frozen)
    reference_stream = pyte.Stream(reference)

    def feed(data):
        frozen_stream.feed(data)
        reference_stream.feed(data)

    return frozen, reference, feed


def build_ready_scenario():
    """Feed the opening log and page to the second ``ready`` at page top."""
    frozen, reference, feed = make_pair()

    feed("A-BATCH-1\r\n")          # batch-numbered A
    feed("ready\r\n")              # first  literal ``ready`` occurrence
    feed("ready\r\n")              # second literal ``ready`` occurrence
    for index in range(10):        # tick-00 .. tick-09
        feed(f"tick-{index:02d}\r\n")

    # Ten one-line page-ups (ratio=.5 on a two-row screen) bring the
    # page whose top row is the second ready.
    for _ in range(10):
        frozen.prev_page()

    assert frozen.display == ["ready       ", "tick-00     "]
    second_ready = frozen.buffer[0]
    neighbour = frozen.buffer[1]
    first_ready = frozen.history.top[1]
    assert line_text(second_ready) == "ready"
    assert line_text(first_ready) == "ready"
    assert second_ready is not first_ready
    return frozen, reference, feed, {
        "first_ready": first_ready,
        "second_ready": second_ready,
        "neighbour": neighbour,
    }


def test_circle_records_same_occurrence_and_neighbours():
    frozen, _reference, _feed, rows = build_ready_scenario()

    circle = frozen.freeze_history(0)

    assert isinstance(circle, FrozenReadingPosition)
    assert frozen.frozen is circle
    assert frozen.circle is circle
    assert frozen.frozen_status == "active"
    assert circle.active and not circle.evicted and not circle.invalid

    # The page record keeps the exact actual rows, including neighbours.
    assert circle.page[0] is rows["second_ready"]
    assert circle.page[1] is rows["neighbour"]
    assert circle.anchor_line is rows["second_ready"]
    assert circle.anchor_row == 0

    # Freezing reconciles the live buffer back to the bottom page.
    assert frozen.history.position == frozen.history.size
    assert not frozen.history.bottom
    assert frozen.display == ["tick-09     ", "            "]


def test_live_state_matches_never_browsed_history_after_circle():
    frozen, reference, feed, _rows = build_ready_scenario()

    frozen.freeze_history(0)

    assert_live_equivalent(frozen, reference)

    # Delete-line commands and a full-region reverse scroll keep the
    # live terminal moving; the frozen projection stays identity-bound.
    feed(ctrl.CSI + "M")            # CSI M = delete 1 line at cursor
    feed(ctrl.CSI + "1;1H")         # cursor to row 1, column 1
    feed(ctrl.CSI + "M")            # delete 1 line at the top row
    feed("z1\r\n")                  # short, no wrapping
    feed(ctrl.CSI + "1;2r")         # DECSTBM: whole two-row region
    feed(ctrl.ESC + "M")            # RI: reverse scroll once

    assert frozen.frozen_status == "active"
    assert frozen.circle.anchor_line is _rows["second_ready"]
    assert frozen.circle.window[0] is _rows["second_ready"]
    assert frozen.circle.window[1] is _rows["neighbour"]
    assert_live_equivalent(frozen, reference)


def test_earlier_ready_retired_but_circle_stays_on_second():
    frozen, reference, feed, rows = build_ready_scenario()
    circle = frozen.freeze_history(0)

    first_ready = rows["first_ready"]
    second_ready = rows["second_ready"]

    # Rotate the history with short log lines until the earlier ready
    # occurrence leaves the retained sequence.
    first_gone = False
    for step in range(30):
        feed(f"rot-{step:02d}\r\n")
        sequence = frozen._history_line_sequence()
        if not any(line is first_ready for line in sequence):
            first_gone = True
            break

    assert first_gone, "the earlier ready must eventually be retired"

    # The circle still lands on the SECOND ready occurrence -- the same
    # object it was created on -- and the page top renders that row.
    assert frozen.frozen_status == "active"
    assert circle.status == "active"
    assert circle.anchor_line is second_ready
    assert circle.window[circle.anchor_window_row] is second_ready
    assert line_text(circle.window[circle.anchor_window_row]) == "ready"
    assert not any(line is first_ready
                   for line in frozen._history_line_sequence())
    assert_live_equivalent(frozen, reference)


def test_resize_and_local_reverse_scroll_keep_circle_and_live_state():
    frozen, reference, feed, rows = build_ready_scenario()
    circle = frozen.freeze_history(0)

    # Resize changes both line count and column width at once.
    frozen.resize(4, 20)
    reference.resize(4, 20)

    # Select a three-row scrolling region covering the visible rows and
    # reverse-scroll it once from its top margin.
    feed(ctrl.CSI + "2;4r")         # margins 2..4 (1-based) -> Margins(1, 3)
    feed(ctrl.CSI + "2;1H")         # cursor at region top (0-based y=1)
    feed(ctrl.ESC + "M")            # RI inside the region

    # Circle state is still inspectable and bound to the second ready.
    assert frozen.frozen_status == "active"
    assert circle.anchor_line is rows["second_ready"]
    page = frozen.frozen_display
    assert page is not None
    assert len(page) == 4
    assert all(len(row) == 20 for row in page)
    assert page[circle.anchor_window_row].strip() == "ready"

    # The current live cursor and margins are independently checkable
    # and identical to the never-browsed reference screen.
    assert (frozen.cursor.x, frozen.cursor.y) == (
        reference.cursor.x, reference.cursor.y)
    assert frozen.margins == reference.margins == Margins(1, 3)
    assert_live_equivalent(frozen, reference, columns=20)


def test_eviction_reports_source_gone_and_never_substitutes():
    frozen, reference, feed, rows = build_ready_scenario()
    circle = frozen.freeze_history(0)
    second_ready = rows["second_ready"]

    # Retire the earlier ready first.
    for step in range(30):
        feed(f"rot-{step:02d}\r\n")
        if not any(line is rows["first_ready"]
                   for line in frozen._history_line_sequence()):
            break

    # Resize + local reverse scroll during the reading session.
    frozen.resize(4, 20)
    reference.resize(4, 20)
    feed(ctrl.CSI + "2;4r")
    feed(ctrl.CSI + "2;1H")
    feed(ctrl.ESC + "M")

    # A brand-new, literally identical ready is printed while the anchored
    # occurrence is still retained; it must never become the circle.
    feed("ready\r\n")
    new_ready = next(
        (line for line in frozen._history_line_sequence()
         if line_text(line, 20) == "ready" and line is not second_ready
         and line is not rows["first_ready"]),
        None)
    assert new_ready is not None
    assert new_ready is not second_ready
    assert new_ready is not rows["first_ready"]
    assert circle.anchor_line is second_ready
    assert frozen.frozen_status == "active"

    # Keep feeding until the SECOND ready itself exceeds history capacity.
    evicted_step = None
    for step in range(120):
        feed(f"drive-{step:03d}\r\n")
        if frozen.frozen_status == "evicted":
            evicted_step = step
            break

    assert evicted_step is not None, "second ready must be evicted"
    assert circle.evicted and frozen.frozen_status == "evicted"
    assert "evict" in circle.message.lower()

    # The circle keeps its identity (no first-ready / new-ready swap) and
    # the frozen page is still available together with the eviction report.
    assert circle.anchor_line is second_ready
    assert new_ready is not circle.anchor_line
    assert frozen.frozen_display is not None
    assert frozen.frozen_page() == frozen.frozen_display

    # The live terminal state still matches the plain reference exactly.
    assert_live_equivalent(frozen, reference, columns=20)


def test_clear_history_voids_existing_circle():
    frozen, _reference, feed, rows = build_ready_scenario()
    circle = frozen.freeze_history(0)
    assert frozen.frozen_status == "active"

    # ESC[3J is the "clear scrollback / clear history" instruction.
    feed(ctrl.CSI + "3J")

    assert frozen.frozen_status == "invalid"
    assert circle.invalid and not circle.active and not circle.evicted
    assert "void" in circle.message.lower()
    # The circle object remains readable as a voided record.
    assert circle.anchor_line is rows["second_ready"]


def test_reset_also_voids_circle():
    frozen = pyte.HistoryScreen(COLUMNS, LINES, history=HISTORY)
    stream = pyte.Stream(frozen)
    frozen.set_mode(mo.LNM)
    for index in range(13):
        stream.feed(f"line-{index:02d}\r\n")
    for _ in range(10):
        frozen.prev_page()

    circle = frozen.freeze_history(0)
    assert circle.active

    stream.feed(ctrl.ESC + "c")  # RIS -- full terminal reset

    assert frozen.frozen_status == "invalid"
    assert circle.invalid


def test_freeze_aliases_and_unfreeze():
    screen = pyte.HistoryScreen(10, 2, history=10)
    stream = pyte.Stream(screen)
    screen.set_mode(mo.LNM)
    for index in range(6):
        stream.feed(f"line-{index}\r\n")

    circle = screen.freeze_history()  # defaults to page top row 0
    assert isinstance(circle, FrozenReadingPosition)
    assert screen.frozen is circle and screen.circle is circle

    screen.unfreeze()
    assert screen.frozen is None and screen.circle is None
    assert screen.frozen_status is None
    assert screen.frozen_display is None

    assert screen.circle_history(0) is not None
    screen.clear_frozen()
    assert screen.frozen is None

    assert screen.pin_history(0) is not None
    screen.release_circle()
    assert screen.frozen is None

    assert screen.freeze(0) is not None
    screen.unfreeze()

    with pytest.raises(IndexError):
        screen.freeze_history(2)
    with pytest.raises(IndexError):
        screen.freeze_history(-1)


def test_plain_paging_and_return_to_bottom_unchanged():
    frozen, reference, feed = make_pair()
    for index in range(13):
        feed(f"L{index:02d}\r\n")

    for _ in range(10):
        frozen.prev_page()
    assert frozen.display != reference.display
    assert frozen.history.position < frozen.history.size

    # The next new byte still jumps an ordinary HistoryScreen back to
    # the bottom, exactly as before the freeze feature existed.
    feed("new\r\n")
    assert frozen.history.position == frozen.history.size
    assert frozen.display == reference.display
    assert_live_equivalent(frozen, reference)


def test_two_identical_ready_rows_are_distinct_occurrences():
    frozen, _reference, _feed, rows = build_ready_scenario()
    circle = frozen.freeze_history(0)

    first = rows["first_ready"]
    second = rows["second_ready"]
    assert line_text(first) == line_text(second) == "ready"
    assert first is not second
    assert circle.anchor_line is second
    assert circle.anchor_line is not first

    # Identity-based resolution never confuses the two same-text rows;
    # in the canonical bottom layout the first ready precedes the second.
    sequence = frozen._history_line_sequence()
    assert sum(line is second for line in sequence) == 1
    assert sum(line is first for line in sequence) == 1

    def identity_index(collection, target):
        return next(index for index, line in enumerate(collection)
                    if line is target)

    top = list(frozen.history.top)
    assert identity_index(top, first) < identity_index(top, second)
    assert circle.window[0] is second


def test_full_narrative_live_state_matches_at_every_step():
    """One continuous run of the prompt's scenario with an equivalence
    check after every key operation following the circle."""
    frozen, reference, feed = make_pair()

    feed("A-BATCH-1\r\n")
    feed("ready\r\n")
    feed("ready\r\n")
    for index in range(10):
        feed(f"tick-{index:02d}\r\n")

    for _ in range(10):
        frozen.prev_page()
    second_ready = frozen.buffer[0]
    first_ready = frozen.history.top[1]

    circle = frozen.freeze_history(0)
    assert circle.active and circle.anchor_line is second_ready
    assert_live_equivalent(frozen, reference)

    # Delete-line commands, cursor moves and a full-region reverse scroll.
    for data in (ctrl.CSI + "M",
                 ctrl.CSI + "1;1H",
                 ctrl.CSI + "M",
                 "keep-a\r\n",
                 ctrl.CSI + "1;2r",
                 ctrl.ESC + "M"):
        feed(data)
        assert_live_equivalent(frozen, reference)
    assert frozen.frozen_status == "active"
    assert circle.anchor_line is second_ready

    # Rotate until the earlier ready's position is retired; the circle
    # must still resolve to the second ready at that exact checkpoint.
    earlier_retired = False
    for step in range(30):
        feed(f"rot-{step:02d}\r\n")
        assert_live_equivalent(frozen, reference)
        sequence = frozen._history_line_sequence()
        first_present = any(line is first_ready for line in sequence)
        second_present = any(line is second_ready for line in sequence)
        if not first_present:
            earlier_retired = True
            assert second_present
            assert frozen.frozen_status == "active"
            assert circle.anchor_line is second_ready
            assert circle.window[circle.anchor_window_row] is second_ready
            break
    assert earlier_retired

    # Mid-reading resize of both dimensions plus one local reverse scroll.
    frozen.resize(4, 20)
    reference.resize(4, 20)
    assert_live_equivalent(frozen, reference, columns=20)

    for data in (ctrl.CSI + "2;4r",
                 ctrl.CSI + "2;1H",
                 ctrl.ESC + "M"):
        feed(data)
        assert_live_equivalent(frozen, reference, columns=20)
    assert frozen.frozen_status == "active"
    assert frozen.margins == Margins(1, 3)
    assert (frozen.cursor.x, frozen.cursor.y) == (
        reference.cursor.x, reference.cursor.y)
    assert frozen.frozen_display[circle.anchor_window_row].strip() == "ready"

    # A new identical ready must not take over the circle.
    feed("ready\r\n")
    assert_live_equivalent(frozen, reference, columns=20)
    new_ready = next(
        line for line in frozen._history_line_sequence()
        if line_text(line, 20) == "ready" and line is not second_ready
        and line is not first_ready)
    assert circle.anchor_line is second_ready
    assert new_ready is not second_ready

    # Drive until the anchored occurrence is truly beyond capacity.
    evicted = False
    for step in range(120):
        feed(f"drive-{step:03d}\r\n")
        assert_live_equivalent(frozen, reference, columns=20)
        if frozen.frozen_status == "evicted":
            evicted = True
            break
    assert evicted
    assert circle.evicted
    assert circle.anchor_line is second_ready
    assert new_ready is not circle.anchor_line

    # Clearing history voids the old circle.
    feed(ctrl.CSI + "3J")
    assert frozen.frozen_status == "invalid"
    assert circle.invalid
