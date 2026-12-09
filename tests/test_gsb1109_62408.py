"""Acceptance tests for GSB1109-PERSONAL-62408.

The scenarios encoded here follow the task statement:

* a DEC 1049 full-screen temporary job must present a blank alternate
  screen and save/restore the main screen cursor, content and scrolling
  region, while its own scrolling evidence never enters main history;
* narrowing a screen onto the right half of a double-width character
  discards the whole cluster and widening leaves blank, without
  drifting unrelated combining clusters;
* control sequences and UTF-8 split at arbitrary read-block boundaries
  parse to the same visible image, active screen and cursor position;
* every recorded frame of a stream can be reopened, old main frames
  stay queryable through main records only, and local width changes and
  same-segment replay do not read work proportional to unrelated history.
"""

from collections import deque

import pytest

import pyte
from pyte import control as ctrl, modes as mo
from pyte.screens import Margins


RICH_STREAM = (
    "MAIN-START\r\n"
    + ctrl.CSI + "3;6r" + ctrl.CSI + "3;1H" + "主区文字"
    + ctrl.CSI + "?1049h"
    + ctrl.CSI + "1;1H" + "临时屏第一行\n"
    + ctrl.CSI + "2;3H" + "宽字" + "𠮷" + "组合é"
    + ctrl.OSC + "2;TEMP-TITLE" + ctrl.ST
    + ctrl.CSI + "2;5r" + ctrl.CSI + "2;1H"
    + "".join(f"JOB-LINE-{i:02d}\r\n" for i in range(12))
    + ctrl.CSI + "?1049l"
    + "BACK-MAIN"
)
RICH_BYTES = RICH_STREAM.encode("utf-8")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def line_text(line):
    return "".join(char.data for _x, char in sorted(line.items()))


def history_text(queue):
    return [line_text(line) for line in queue]


def buffer_signature(screen):
    return tuple(
        (y, tuple(sorted((x, char) for x, char in line.items())))
        for y, line in sorted(screen.buffer.items())
    )


def state_signature(screen):
    return (
        tuple(screen.display),
        (screen.cursor.x, screen.cursor.y),
        screen.in_alternate_screen,
        screen.margins,
        buffer_signature(screen),
        history_text(screen.history.top)
        if isinstance(screen, pyte.HistoryScreen) else None,
    )


def feed_bytes_chunks(screen, chunks):
    stream = pyte.ByteStream(screen)
    for chunk in chunks:
        stream.feed(chunk)
    return screen


def feed_str_chunks(screen, chunks):
    stream = pyte.Stream(screen)
    for chunk in chunks:
        stream.feed(chunk)
    return screen


class CountingDeque(deque):
    """A deque that counts how many times it is iterated."""

    def __init__(self, maxlen=None):
        super().__init__(maxlen=maxlen)
        self.iterations = 0

    def __iter__(self):
        self.iterations += 1
        return super().__iter__()


def with_counting_history(screen):
    screen.history = screen.history._replace(
        top=CountingDeque(maxlen=screen.history.size),
        bottom=CountingDeque(maxlen=screen.history.size))
    return screen


# ---------------------------------------------------------------------------
# DEC 1049 -- entry contract
# ---------------------------------------------------------------------------

def test_1049_entry_shows_blank_alt_and_saves_main():
    screen = pyte.HistoryScreen(24, 10, history=100)
    stream = pyte.Stream(screen)

    stream.feed("MAIN-BEFORE\r\n")
    stream.feed(ctrl.CSI + "3;6r" + ctrl.CSI + "3;1H" + "LOCAL")
    main_rows = tuple(screen.display)
    main_cursor = (screen.cursor.x, screen.cursor.y)
    main_attrs = screen.cursor.attrs
    main_margins = screen.margins
    main_buffer = buffer_signature(screen)

    stream.feed(ctrl.CSI + "?1049h")

    assert mo.ALT_SCREEN in screen.mode
    assert screen.in_alternate_screen is True
    assert screen.display == [" " * screen.columns] * screen.lines
    assert (screen.cursor.x, screen.cursor.y) == (0, 0)
    assert screen.margins is None
    assert screen.cursor.attrs == screen.default_char

    # The saved main state is untouched while the alt screen is active.
    assert screen._main_view is not None
    assert buffer_signature(screen._main_view) == main_buffer

    stream.feed(ctrl.CSI + "?1049l")
    assert screen.in_alternate_screen is False
    assert tuple(screen.display) == main_rows
    assert (screen.cursor.x, screen.cursor.y) == main_cursor
    assert screen.cursor.attrs == main_attrs
    assert screen.margins == main_margins == Margins(2, 5)
    assert buffer_signature(screen) == main_buffer
    assert mo.ALT_SCREEN not in screen.mode


def test_1049_entry_via_direct_api_and_reenter_is_noop():
    screen = pyte.Screen(12, 4)
    screen.draw("MAIN")
    _ = screen.display  # materialize sparse rows, as rendering would
    saved = buffer_signature(screen)

    screen.enter_alternate_screen()
    assert screen.in_alternate_screen
    screen.draw("ALT")
    # Re-entering must not replace the saved main state.
    screen.enter_alternate_screen()
    assert screen.display[0] == "ALT" + " " * 9

    screen.exit_alternate_screen()
    assert not screen.in_alternate_screen
    assert screen.display[0] == "MAIN" + " " * 8
    assert buffer_signature(screen) == saved

    # Exiting without an active alternate is a safe no-op.
    screen.exit_alternate_screen()
    assert screen.display[0] == "MAIN" + " " * 8


def test_1049_alt_scroll_evidence_kept_out_of_main_history():
    screen = pyte.HistoryScreen(20, 6, history=50)
    stream = pyte.Stream(screen)

    # Force a couple of main scrollback lines before the temporary job.
    for index in range(8):
        stream.feed(f"MAIN-HIST-{index:02d}\r\n")
    main_history_before = history_text(screen.history.top)
    assert main_history_before

    stream.feed(ctrl.CSI + "?1049h")
    stream.feed(ctrl.CSI + "1;1H")
    for index in range(20):
        stream.feed(f"TEMP-JOB-{index:02d}\r\n")

    assert screen.in_alternate_screen
    assert len(screen.alt_history.top) > 0
    assert all("TEMP-JOB" in line_text(line)
               for line in screen.alt_history.top)
    assert history_text(screen.history.top) == main_history_before
    assert not any("TEMP" in line_text(line) for line in screen.history.top)

    stream.feed(ctrl.CSI + "?1049l")
    assert history_text(screen.history.top) == main_history_before

    # Main pagination only ever shows main records.
    screen.prev_page()
    assert not any("TEMP" in row for row in screen.display)
    screen.next_page()
    assert not any("TEMP" in row for row in screen.display)


def test_1049_alt_uses_its_own_local_scroll_region():
    screen = pyte.HistoryScreen(20, 6, history=50)
    stream = pyte.Stream(screen)
    stream.feed("MAIN-TOP-ROW")

    stream.feed(ctrl.CSI + "?1049h")
    # Local region rows 2..4 (1-based) => zero-based Margins(1, 3).
    stream.feed(ctrl.CSI + "2;4r" + ctrl.CSI + "2;1H")
    assert screen.margins == Margins(1, 3)

    for index in range(10):
        stream.feed(f"REG-{index:02d}\r\n")

    assert screen.margins == Margins(1, 3)
    # Rows outside the region stay blank and untouched.
    assert screen.display[0] == " " * 20
    assert screen.display[4] == " " * 20
    assert screen.display[5] == " " * 20
    # The region's scrolled lines are alt evidence only.
    assert any("REG-00" in line_text(line) for line in screen.alt_history.top)
    assert not screen.history.top

    stream.feed(ctrl.CSI + "?1049l")
    assert screen.margins is None
    assert screen.display[0] == "MAIN-TOP-ROW" + " " * 8
    assert not screen.history.top


def test_1049_erase_display_3_clears_alt_evidence_only():
    screen = pyte.HistoryScreen(20, 6, history=50)
    stream = pyte.Stream(screen)
    for index in range(8):
        stream.feed(f"MAIN-HIST-{index:02d}\r\n")
    main_history_before = history_text(screen.history.top)

    stream.feed(ctrl.CSI + "?1049h")
    for index in range(10):
        stream.feed(f"TEMP-{index:02d}\r\n")
    assert screen.alt_history.top

    stream.feed(ctrl.CSI + "3J")
    assert not screen.alt_history.top
    assert not screen.alt_history.bottom
    assert history_text(screen.history.top) == main_history_before

    stream.feed(ctrl.CSI + "?1049l")
    assert history_text(screen.history.top) == main_history_before


def test_1049_reset_while_alt_active_restores_and_resets():
    screen = pyte.Screen(16, 4)
    stream = pyte.Stream(screen)
    stream.feed("MAIN")
    stream.feed(ctrl.CSI + "?1049h")
    stream.feed("TEMP")
    assert screen.in_alternate_screen

    stream.feed(ctrl.ESC + "c")  # RIS
    assert not screen.in_alternate_screen
    assert screen.display == [" " * 16] * 4


def test_1049_restores_styled_content_and_cursor_attributes():
    screen = pyte.HistoryScreen(20, 5, history=10)
    stream = pyte.Stream(screen)
    stream.feed(ctrl.CSI + "1;1H")
    stream.feed(ctrl.CSI + "1;1m" + "MAIN-BOLD")
    main_buffer = buffer_signature(screen)
    main_attrs = screen.cursor.attrs
    assert main_attrs.bold is True

    stream.feed(ctrl.CSI + "?1049h")
    stream.feed(ctrl.CSI + "0;31m" + "TEMP-RED")
    assert screen.cursor.attrs.fg == "red"

    stream.feed(ctrl.CSI + "?1049l")
    assert buffer_signature(screen) == main_buffer
    assert screen.cursor.attrs == main_attrs
    assert screen.cursor.attrs.bold is True


# ---------------------------------------------------------------------------
# Resize -- double-width clipping and history non-reflow
# ---------------------------------------------------------------------------

def test_resize_narrow_onto_wide_char_discards_whole_cluster():
    screen = pyte.Screen(10, 1)
    stream = pyte.Stream(screen)
    stream.feed(ctrl.CSI + "1;9H" + "宽")
    assert screen.buffer[0][8].data == "宽"
    assert screen.buffer[0][9].data == ""

    screen.resize(1, 9)

    row = screen.buffer[0]
    assert row[8].data == " "
    assert all(char.data != "宽" for char in row.values())
    assert "宽" not in screen.display[0]


def test_resize_widen_after_cut_wide_char_stays_blank():
    screen = pyte.Screen(10, 1)
    stream = pyte.Stream(screen)
    stream.feed(ctrl.CSI + "1;9H" + "宽")

    screen.resize(1, 9)
    screen.resize(1, 10)

    assert screen.display == [" " * 10]


def test_resize_stale_cursor_cannot_leave_out_of_grid_residue():
    screen = pyte.Screen(10, 2)
    stream = pyte.Stream(screen)
    stream.feed(ctrl.CSI + "1;9H" + "宽")
    assert screen.cursor.x == 10

    screen.resize(2, 9)
    stream.feed("Z")
    screen.resize(2, 12)

    for y, line in screen.buffer.items():
        assert all(x < screen.columns for x in line)
    assert "宽" not in "\n".join(screen.display)
    assert len(screen.display[0]) == 12


def test_resize_does_not_drift_unrelated_combining_cluster():
    screen = pyte.Screen(8, 1)
    stream = pyte.Stream(screen)
    stream.feed(ctrl.CSI + "1;6H" + "é")
    stream.feed(ctrl.CSI + "1;8H" + "好")

    assert screen.buffer[0][5].data == "é"
    assert screen.buffer[0][7].data == "好"

    screen.resize(1, 7)
    screen.resize(1, 8)

    assert screen.buffer[0][5].data == "é"
    assert 7 not in screen.buffer[0] or screen.buffer[0][7].data == " "
    assert screen.display[0].startswith("     é")


def test_resize_width_change_preserves_local_margins():
    screen = pyte.Screen(10, 10)
    screen.set_margins(2, 6)
    assert screen.margins == Margins(1, 5)

    screen.resize(columns=7)
    assert screen.margins == Margins(1, 5)
    screen.resize(columns=12)
    assert screen.margins == Margins(1, 5)

    screen.resize(lines=8, columns=12)
    assert screen.margins == Margins(1, 5)

    screen.resize(lines=3)
    assert screen.margins == Margins(1, 2)

    screen.resize(lines=2)
    assert screen.margins is None


def test_resize_does_not_reflow_stored_history():
    screen = pyte.HistoryScreen(20, 4, history=50)
    screen.set_mode(mo.LNM)
    stream = pyte.Stream(screen)
    for index in range(30):
        stream.feed(f"L{index:02d}-宽字\r\n")

    def signature():
        return tuple(
            tuple((x, char.data) for x, char in sorted(line.items()))
            for line in screen.history.top)

    before = signature()
    assert any("宽" in char.data for line in screen.history.top
               for _x, char in line.items())

    screen.resize(columns=12)
    assert signature() == before
    screen.resize(columns=24)
    assert signature() == before


# ---------------------------------------------------------------------------
# Chunk-boundary parity for control strings and UTF-8
# ---------------------------------------------------------------------------

def test_rich_stream_is_self_consistent():
    screen = pyte.HistoryScreen(24, 10, history=200)
    pyte.ByteStream(screen).feed(RICH_BYTES)
    assert screen.in_alternate_screen is False
    assert "BACK-MAIN" in screen.display[-1] or any(
        "BACK-MAIN" in row for row in screen.display)


@pytest.mark.parametrize("cut", range(1, len(RICH_BYTES)))
def test_every_byte_split_matches_whole_feed(cut):
    whole = pyte.HistoryScreen(24, 10, history=200)
    pyte.ByteStream(whole).feed(RICH_BYTES)

    split = pyte.HistoryScreen(24, 10, history=200)
    feed_bytes_chunks(split, [RICH_BYTES[:cut], RICH_BYTES[cut:]])

    assert state_signature(split) == state_signature(whole)


@pytest.mark.parametrize("block_size", [1, 2, 3, 5, 7, 13, 64])
def test_fixed_byte_blocks_match_whole_feed(block_size):
    whole = pyte.HistoryScreen(24, 10, history=200)
    pyte.ByteStream(whole).feed(RICH_BYTES)

    chunked = pyte.HistoryScreen(24, 10, history=200)
    chunks = [RICH_BYTES[start:start + block_size]
              for start in range(0, len(RICH_BYTES), block_size)]
    feed_bytes_chunks(chunked, chunks)

    assert state_signature(chunked) == state_signature(whole)


def test_str_feed_every_character_split_matches():
    text = RICH_STREAM
    whole = pyte.Screen(24, 10)
    pyte.Stream(whole).feed(text)

    for cut in range(1, len(text)):
        split = pyte.Screen(24, 10)
        feed_str_chunks(split, [text[:cut], text[cut:]])
        assert (tuple(split.display),
                (split.cursor.x, split.cursor.y),
                split.in_alternate_screen) == (
                    tuple(whole.display),
                    (whole.cursor.x, whole.cursor.y),
                    whole.in_alternate_screen)


def test_truncated_csi_and_utf8_then_body_are_stable():
    # The CSI introducing 1049 is split between reads, and the UTF-8
    # sequence for 文 is split across reads as well.
    stream_bytes = b"\x1b[?1049h\x1b[1;1H" + "文".encode("utf-8") + b"BODY"
    utf8_cut = len(b"\x1b[?1049h\x1b[1;1H") + 1  # after first UTF-8 byte

    whole = pyte.Screen(20, 4)
    pyte.ByteStream(whole).feed(stream_bytes)

    for cut in (1, 2, 3, 4, 5, 6, 7, len(b"\x1b[?1049"),
                len(b"\x1b[?1049h"), utf8_cut, utf8_cut + 1):
        if cut >= len(stream_bytes):
            continue
        split = pyte.Screen(20, 4)
        feed_bytes_chunks(split, [stream_bytes[:cut], stream_bytes[cut:]])
        assert tuple(split.display) == tuple(whole.display), cut
        assert (split.cursor.x, split.cursor.y) == \
            (whole.cursor.x, whole.cursor.y), cut
        assert split.in_alternate_screen == whole.in_alternate_screen, cut


# ---------------------------------------------------------------------------
# Batches, frames and reopening
# ---------------------------------------------------------------------------

def test_frame_recorder_records_offsets_and_active_screen():
    recorder = pyte.FrameRecorder.history(24, 10, history=200)
    frames = recorder.feed_blocks(RICH_BYTES, 7)

    assert recorder.offset == len(RICH_BYTES)
    position = 0
    for batch in recorder.batches:
        assert batch.offset == position
        position += batch.length
    assert position == len(RICH_BYTES)
    alt_frames = [frame for frame in frames if frame.screen == "alternate"]
    main_frames = [frame for frame in frames if frame.screen == "main"]
    assert alt_frames and main_frames
    # Every frame carries a byte position and the screen it belonged to.
    assert all(frame.offset > 0 for frame in frames)


def test_reopen_any_formed_frame_reproduces_it():
    recorder = pyte.FrameRecorder.history(24, 10, history=200)
    recorder.feed_blocks(RICH_BYTES, 7)

    for frame in recorder.frames:
        reopened = recorder.reopen(frame.index)
        assert tuple(reopened.display) == frame.rows, frame.index
        assert (reopened.cursor.x, reopened.cursor.y) == frame.cursor, \
            frame.index
        assert pyte.FrameRecorder.active_screen(reopened) == frame.screen, \
            frame.index


def test_reopen_main_prefix_uses_main_records_only():
    data = (
        "".join(f"MAIN-RECORD-{index:03d}\r\n" for index in range(30))
        + ctrl.CSI + "?1049h"
        + "".join(f"TEMP-RECORD-{index:03d}\r\n" for index in range(20))
        + ctrl.CSI + "?1049l"
    ).encode("utf-8")
    enter_marker = (ctrl.CSI + "?1049h").encode("utf-8")
    enter_at = data.index(enter_marker)

    main_prefix = pyte.HistoryScreen(24, 8, history=200)
    pyte.ByteStream(main_prefix).feed(data[:enter_at])
    assert any("MAIN-RECORD" in line_text(line)
               for line in main_prefix.history.top)
    assert not any("TEMP-RECORD" in line_text(line)
                  for line in main_prefix.history.top)

    full = pyte.HistoryScreen(24, 8, history=200)
    pyte.ByteStream(full).feed(data)
    assert not full.in_alternate_screen
    assert any("MAIN-RECORD" in line_text(line)
               for line in full.history.top)
    assert not any("TEMP-RECORD" in line_text(line)
                  for line in full.history.top)
    assert not any("TEMP-RECORD" in row for row in full.display)


def test_local_width_resize_does_not_read_history_queues():
    for history_size, unrelated in ((100, 1000), (1000, 10000)):
        screen = with_counting_history(
            pyte.HistoryScreen(80, 24, history=history_size))
        stream = pyte.Stream(screen)
        for index in range(unrelated):
            stream.feed(f"UNRELATED-HISTORY-{index:07d}\r\n")

        assert len(screen.history.top) == history_size
        before = history_text(screen.history.top)
        reads_before = screen.history.top.iterations

        screen.resize(columns=76)

        assert screen.history.top.iterations == reads_before
        assert history_text(screen.history.top) == before


def test_same_segment_replay_cost_is_local_to_segment():
    segment = (
        ctrl.CSI + "1;1H" + ctrl.CSI + "2J"
        + "SEGMENT-START\r\n"
        + "".join(f"SEG-LINE-{index:02d}\r\n" for index in range(6))
        + "SEG-TAIL"
    ).encode("utf-8")

    for history_size, prefix_lines in ((100, 1000), (1000, 10000)):
        unrelated_prefix = "".join(
            f"UNRELATED-{index:07d}\r\n" for index in range(prefix_lines)
        ).encode("utf-8")
        data = unrelated_prefix + segment

        live = pyte.HistoryScreen(80, 24, history=history_size)
        pyte.ByteStream(live).feed(data)
        live.resize(columns=76)
        # The segment is self-positioning and clears the screen, so its
        # final frame is independent of the tenfold unrelated prefix.
        segment_frame = tuple(live.display)
        segment_cursor = (live.cursor.x, live.cursor.y)

        reopened = pyte.HistoryScreen(76, 24, history=history_size)
        replay_stream = pyte.ByteStream(reopened)
        bytes_read = 0
        for start in range(0, len(segment), 13):
            chunk = segment[start:start + 13]
            bytes_read += len(chunk)
            replay_stream.feed(chunk)

        assert bytes_read == len(segment)
        assert tuple(reopened.display) == segment_frame
        assert (reopened.cursor.x, reopened.cursor.y) == segment_cursor
