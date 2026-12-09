"""Deterministic screen-state replay for one SCC reel.

The replay walks the decoded event stream once and maintains a small CEA-608
screen model (15 rows x 32 columns of styled cells) plus the roll-up window
history.  It exposes:

* :meth:`TrackReplay.state_at_local` -- the exact lines visible at any local
  time, which is what lets a window starting *mid* roll-up keep the line that
  was genuinely on screen at the start instead of looking blank;
* :attr:`TrackReplay.spans` -- coalesced state intervals (content / cleared /
  empty) with their line snapshots;
* :attr:`TrackReplay.clears` -- every explicit EDM clear with its source and
  time, ready for coverage-bounded validity re-checks.

All times here are SCC-local microseconds; the review engine applies the
track offset when mapping to program time.
"""

from __future__ import annotations

from dataclasses import dataclass

from .model import ReviewLine, SourceRef, Style
from .scc_scan import SccEvent, SccStream


ROWS = 15
COLUMNS = 32


@dataclass
class Cell:
    char: str
    style: Style


@dataclass
class RollRow:
    """One committed roll-up row: its visible lines and contributing events."""

    lines: list[ReviewLine]
    commit_time_us: int
    event_index: int


@dataclass
class RawClear:
    time_us: int
    event: SccEvent
    source: SourceRef


@dataclass
class ReplaySnapshot:
    time_us: int
    lines: list[ReviewLine]
    screen_state: str  # content | cleared | empty
    mode: str

    def signature(self) -> tuple:
        return tuple(
            (
                line.row,
                line.column,
                line.text,
                tuple(run.style.key() for run in line.runs),
            )
            for line in self.lines
        )


@dataclass
class StateSpan:
    start_us: int
    end_us: int | None
    lines: list[ReviewLine]
    screen_state: str
    signature: tuple


class ScreenGrid:
    """A 15x32 CEA-608 cell grid with a cursor and current style."""

    def __init__(self) -> None:
        self.cells: list[list[Cell | None]] = [
            [None for _ in range(COLUMNS)] for _ in range(ROWS)
        ]
        self.cursor_row = 14  # pycaption's DefaultProvidingPositionTracker default
        self.cursor_col = 0
        self.style = Style()
        self.row_origin: dict[int, int] = {}
        self.row_primary_event: dict[int, SccEvent] = {}
        self.row_event_lines: dict[int, set[int]] = {}

    def reset_cursor(self) -> None:
        self.cursor_row = 14
        self.cursor_col = 0
        self.style = Style()

    def set_pac(self, row: int, column: int, style: Style, event: SccEvent) -> None:
        self.cursor_row = max(1, min(ROWS, row))
        self.cursor_col = max(0, min(COLUMNS - 1, column))
        self.style = style or Style()
        self.row_origin.setdefault(self.cursor_row, self.cursor_col)
        self.row_primary_event.setdefault(self.cursor_row, event)
        self.row_event_lines.setdefault(self.cursor_row, set()).add(event.line_no)

    def tab(self, delta: int) -> None:
        self.cursor_col = max(0, min(COLUMNS - 1, self.cursor_col + delta))

    def set_style(self, style: Style) -> None:
        if style is not None:
            self.style = style

    def write(self, text: str, event: SccEvent) -> None:
        self.row_event_lines.setdefault(self.cursor_row, set()).add(event.line_no)
        self.row_primary_event.setdefault(self.cursor_row, event)
        for char in text:
            if 0 <= self.cursor_row - 1 < ROWS and 0 <= self.cursor_col < COLUMNS:
                self.cells[self.cursor_row - 1][self.cursor_col] = Cell(
                    char=char, style=self.style
                )
            self.cursor_col += 1
            if self.cursor_col >= COLUMNS:
                self.cursor_col = COLUMNS - 1
                # Further characters on the row overflow; CEA rows are 32 cols.
                break

    def backspace(self) -> None:
        if self.cursor_col > 0:
            self.cursor_col -= 1
            self.cells[self.cursor_row - 1][self.cursor_col] = None

    def delete_to_end_of_row(self) -> None:
        row_index = self.cursor_row - 1
        for col in range(self.cursor_col, COLUMNS):
            self.cells[row_index][col] = None

    def clear(self) -> None:
        self.cells = [[None for _ in range(COLUMNS)] for _ in range(ROWS)]
        self.row_origin = {}
        self.row_primary_event = {}
        self.row_event_lines = {}
        self.reset_cursor()

    def copy_cells_from(self, other: ScreenGrid) -> None:
        self.cells = [row[:] for row in other.cells]
        self.row_origin = dict(other.row_origin)
        self.row_primary_event = dict(other.row_primary_event)
        self.row_event_lines = {
            row: set(lines) for row, lines in other.row_event_lines.items()
        }
        self.cursor_row = other.cursor_row
        self.cursor_col = other.cursor_col
        self.style = other.style

    def extract_lines(
        self,
        source_factory,
        confirmation: str = "confirmed",
    ) -> list[ReviewLine]:
        lines: list[ReviewLine] = []
        for row in range(1, ROWS + 1):
            row_cells = self.cells[row - 1]
            occupied = [col for col, cell in enumerate(row_cells) if cell is not None]
            if not occupied:
                continue
            first_col, last_col = min(occupied), max(occupied)
            if not any(
                (row_cells[col].char.strip(" \xa0") if row_cells[col] else "")
                for col in occupied
            ):
                continue

            chars: list[str] = []
            runs: list = []
            run_styles: list[Style] = []
            for col in range(first_col, last_col + 1):
                cell = row_cells[col]
                char = cell.char if cell is not None else " "
                style = cell.style if cell is not None else Style()
                chars.append(char)
                if not run_styles or style.key() != run_styles[-1].key():
                    run_styles.append(style)
                    runs.append([char])
                else:
                    runs[-1].append(char)

            from .model import TextRun

            text_runs = [
                TextRun(text="".join(run_chars), style=run_style)
                for run_chars, run_style in zip(runs, run_styles)
                if "".join(run_chars)
            ]
            text = "".join(chars)
            primary_event = self.row_primary_event.get(row)
            line_numbers = tuple(sorted(self.row_event_lines.get(row, set())))
            source = source_factory(row, primary_event, line_numbers)
            lines.append(
                ReviewLine(
                    row=row,
                    column=first_col,
                    text=text,
                    runs=text_runs,
                    mode="",
                    source=source,
                    confirmation=confirmation,
                )
            )
        return lines


class TrackReplay:
    """Replays one scanned SCC stream into screen-state snapshots."""

    def __init__(
        self,
        stream: SccStream,
        track_id: str,
        reel_id: str | None = None,
        path: str | None = None,
        offset_us: int = 0,
    ) -> None:
        self.stream = stream
        self.track_id = track_id
        self.reel_id = reel_id
        self.path = path or stream.source
        self.offset_us = offset_us
        self.checkpoints: list[ReplaySnapshot] = []
        self.spans: list[StateSpan] = []
        self.clears: list[RawClear] = []
        self.mode = "pop"
        self.roll_depth = 0
        self.roll_rows: list[RollRow] = []
        self._screen = ScreenGrid()
        self._pop_buffer = ScreenGrid()
        self._roll_current = ScreenGrid()
        self._replay()

    # -- source construction -------------------------------------------------

    def _make_source(
        self, row: int, event: SccEvent | None, line_numbers: tuple[int, ...]
    ) -> SourceRef:
        return SourceRef(
            track_id=self.track_id,
            reel_id=self.reel_id,
            path=self.path,
            scc_line=event.line_no
            if event is not None
            else (line_numbers[0] if line_numbers else None),
            scc_lines=line_numbers,
            timecode=event.timecode if event is not None else None,
            event_index=event.index if event is not None else None,
            local_time_us=event.time_us if event is not None else None,
            offset_us=self.offset_us,
        )

    # -- replay --------------------------------------------------------------

    def _target_grid(self) -> ScreenGrid:
        if self.mode == "pop":
            return self._pop_buffer
        if self.mode == "roll":
            return self._roll_current
        return self._screen  # paint

    def _visible_lines(  # noqa: C901
        self, confirmation: str = "confirmed"
    ) -> list[ReviewLine]:
        if self.mode == "roll":
            # Groups oldest->newest: committed roll rows plus the row currently
            # being typed.  A roll depth N keeps exactly the last N groups on
            # screen; older rows have scrolled off and must not be resurrected
            # by a window that starts mid-roll.
            groups: list[list[ReviewLine]] = []
            for roll_row in self.roll_rows:
                groups.append([self._clone_line(line) for line in roll_row.lines])
            current_lines = self._roll_current.extract_lines(
                self._make_source, confirmation
            )
            for line in current_lines:
                line.mode = "roll_up"
                line.confirmation = confirmation
            if current_lines:
                groups.append(current_lines)
            if self.roll_depth and len(groups) > self.roll_depth:
                groups = groups[-self.roll_depth :]

            lines: list[ReviewLine] = []
            if not groups:
                return lines
            # The newest group sits on the PAC's base row (usually row 15);
            # older groups stack one row above it, exactly as the roll scrolls.
            base_row = groups[-1][0].row if groups[-1] else 15
            total = len(groups)
            for group_index, group in enumerate(groups):
                group_base = base_row - (total - 1 - group_index)
                for line_index, line in enumerate(group):
                    cloned = line if line in group else self._clone_line(line)
                    cloned.row = max(
                        1, min(ROWS, group_base - (len(group) - 1 - line_index))
                    )
                    cloned.mode = "roll_up"
                    if confirmation:
                        cloned.confirmation = confirmation
                    lines.append(cloned)
            return lines
        # In pop/paint modes the visible surface is the committed screen;
        # the pop loading buffer stays hidden until EOC.
        grid = self._screen
        lines = grid.extract_lines(self._make_source, confirmation)
        for line in lines:
            line.mode = "pop_on" if self.mode == "pop" else "paint_on"
        return lines

    @staticmethod
    def _clone_line(line: ReviewLine) -> ReviewLine:
        from .model import TextRun

        return ReviewLine(
            row=line.row,
            column=line.column,
            text=line.text,
            runs=[TextRun(text=run.text, style=run.style) for run in line.runs],
            mode=line.mode,
            source=line.source,
            confirmation=line.confirmation,
        )

    def _snapshot(
        self, time_us: int, state_override: str | None = None
    ) -> ReplaySnapshot:
        lines = self._visible_lines()
        if state_override is not None:
            state = state_override
        elif lines:
            state = "content"
        else:
            state = "empty"
        return ReplaySnapshot(
            time_us=time_us, lines=lines, screen_state=state, mode=self.mode
        )

    def _add_checkpoint(
        self, event: SccEvent, state_override: str | None = None
    ) -> None:
        self.checkpoints.append(self._snapshot(event.time_us, state_override))

    def _commit_roll_row(self, event: SccEvent) -> None:
        lines = self._roll_current.extract_lines(self._make_source)
        for line in lines:
            line.mode = "roll_up"
        if lines:
            self.roll_rows.append(
                RollRow(
                    lines=lines, commit_time_us=event.time_us, event_index=event.index
                )
            )
            if self.roll_depth:
                del self.roll_rows[: -self.roll_depth]
        self._roll_current = ScreenGrid()

    def _replay(self) -> None:  # noqa: C901
        # Initial empty checkpoint at time 0.
        self.checkpoints.append(
            ReplaySnapshot(time_us=0, lines=[], screen_state="empty", mode=self.mode)
        )

        for event in self.stream.events:
            if event.duplicate:
                continue
            semantic = event.semantic

            if semantic == "mode_pop":
                if self.mode == "roll" and self._roll_current.extract_lines(
                    self._make_source
                ):
                    self._commit_roll_row(event)
                # Re-entering pop-on (RCL) does not erase the loading buffer;
                # only ENM / EOC-reset / EDM-of-display touch memory.
                self.mode = "pop"
                self._add_checkpoint(event)

            elif semantic == "mode_paint":
                if self.mode == "roll" and self._roll_current.extract_lines(
                    self._make_source
                ):
                    self._commit_roll_row(event)
                self.mode = "paint"
                self._add_checkpoint(event)

            elif semantic == "mode_roll":
                if self.mode == "roll" and self._roll_current.extract_lines(
                    self._make_source
                ):
                    self._commit_roll_row(event)
                self.mode = "roll"
                self.roll_depth = event.roll_depth or self.roll_depth or 3
                self._add_checkpoint(event)

            elif semantic == "pac":
                self._target_grid().set_pac(
                    event.row or 14, event.column or 0, event.style or Style(), event
                )

            elif semantic == "tab_offset":
                self._target_grid().tab(event.tab_delta or 0)

            elif semantic == "style":
                self._target_grid().set_style(event.style or Style())

            elif semantic in ("text", "extended_text"):
                if semantic == "extended_text":
                    self._target_grid().backspace()
                self._target_grid().write(event.text or "", event)
                self._add_checkpoint(event)

            elif semantic == "backspace":
                self._target_grid().backspace()
                self._add_checkpoint(event)

            elif semantic == "delete_end_row":
                self._target_grid().delete_to_end_of_row()
                self._add_checkpoint(event)

            elif semantic == "erase_non_displayed":
                # ENM wipes the loading buffer only; the displayed screen is
                # untouched, so no visible-state checkpoint is needed.
                if self.mode == "pop":
                    self._pop_buffer = ScreenGrid()

            elif semantic == "end_caption":
                # EOC commits the pop-on loading buffer to the displayed screen.
                if self.mode == "pop":
                    self._screen.copy_cells_from(self._pop_buffer)
                    self._pop_buffer = ScreenGrid()
                self._add_checkpoint(event)

            elif semantic == "carriage_return":
                if self.mode == "roll":
                    self._commit_roll_row(event)
                self._add_checkpoint(event)

            elif semantic == "clear_displayed":
                source = self._make_source(0, event, (event.line_no,))
                self.clears.append(
                    RawClear(time_us=event.time_us, event=event, source=source)
                )
                # EDM erases *displayed* memory only.  In pop-on mode the
                # loading buffer is non-displayed and must survive (the common
                # RCL ... EDM EOC sequence clears the previous screen and then
                # commits the freshly loaded cue).
                self._screen.clear()
                if self.mode == "roll":
                    # The roll row being typed belongs to the displayed window;
                    # EDM ends the roll sequence and empties it.
                    self._roll_current = ScreenGrid()
                    self.roll_rows = []
                self._add_checkpoint(event, state_override="cleared")

            else:
                # Unknown / no-op words do not change the screen.
                continue

        # Final checkpoint at the last event time so state_at reaches the end.
        if self.stream.events:
            last = next(
                (
                    event
                    for event in reversed(self.stream.events)
                    if not event.duplicate
                ),
                None,
            )
            if last is not None and (
                not self.checkpoints or self.checkpoints[-1].time_us < last.time_us
            ):
                self.checkpoints.append(self._snapshot(last.time_us))

        self._build_spans()

    def _build_spans(self) -> None:
        spans: list[StateSpan] = []
        previous_signature: tuple | None = None
        span_start = 0
        current: ReplaySnapshot | None = None
        for checkpoint in self.checkpoints:
            signature = checkpoint.signature()
            if previous_signature is None:
                previous_signature = signature
                span_start = checkpoint.time_us
                current = checkpoint
                continue
            if signature != previous_signature:
                spans.append(
                    StateSpan(
                        start_us=span_start,
                        end_us=checkpoint.time_us,
                        lines=current.lines if current else [],
                        screen_state=current.screen_state if current else "empty",
                        signature=previous_signature,
                    )
                )
                span_start = checkpoint.time_us
                previous_signature = signature
                current = checkpoint
        if current is not None:
            spans.append(
                StateSpan(
                    start_us=span_start,
                    end_us=None,
                    lines=current.lines,
                    screen_state=current.screen_state,
                    signature=previous_signature or (),
                )
            )
        self.spans = spans

    # -- queries -------------------------------------------------------------

    def state_at_local(self, t_us: int) -> ReplaySnapshot:
        """Return the screen state visible at SCC-local time ``t_us``.

        Uses the latest checkpoint in causal (stream) order whose decoded
        time is at or before ``t_us``.  Replaying from the top of the reel is
        what preserves roll-up rows that scrolled in before a window's
        start.  SCC line bursts reset the frame counter, so a later line can
        carry an equal/earlier decoded time than the trailing words of the
        previous line; scanning every checkpoint instead of stopping at the
        first future timestamp keeps the causal commit (e.g. a split EOC)
        resolvable.
        """
        chosen = self.checkpoints[0]
        for checkpoint in self.checkpoints:
            if checkpoint.time_us <= t_us:
                chosen = checkpoint
        return chosen

    def state_at_program(self, program_us: int) -> ReplaySnapshot:
        return self.state_at_local(program_us - self.offset_us)

    def change_times_local(self) -> list[int]:
        return [span.start_us for span in self.spans[1:]]

    def next_display_after_clear(self, clear_time_local: int) -> int | None:
        """First local time after a clear where the screen shows content again."""
        for checkpoint in self.checkpoints:
            if checkpoint.time_us > clear_time_local and checkpoint.lines:
                return checkpoint.time_us
        return None

    def content_spans_program(self) -> list[tuple[int, int | None, list[ReviewLine]]]:
        result = []
        for span in self.spans:
            if span.screen_state != "content" or not span.lines:
                continue
            start_program = span.start_us + self.offset_us
            end_program = None if span.end_us is None else span.end_us + self.offset_us
            result.append((start_program, end_program, span.lines))
        return result
