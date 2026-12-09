"""
    pyte.recording
    ~~~~~~~~~~~~~~

    Batch-oriented recording and reopening of a terminal byte stream.

    A :class:`FrameRecorder` feeds a :class:`~pyte.streams.ByteStream`
    in read-sized batches and records, for every batch:

    * its byte offset and payload (:class:`Batch`);
    * the screen that was active while the batch was processed -- the
      main screen or the DEC 1049 alternate screen;
    * the visible frame produced afterwards (:class:`Frame`), i.e. the
      rendered rows and cursor position.

    Any recorded frame can be reopened by replaying the batch prefix
    into a fresh screen built by the same factory. The recorder only
    snapshots the *visible* frames; main-screen scrollback stays with
    the :class:`~pyte.screens.HistoryScreen` records and is never copied
    into frames or scanned by a width change.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .streams import ByteStream

if TYPE_CHECKING:
    from .screens import Screen

ScreenFactory = Callable[[], "Screen"]

MAIN_SCREEN = "main"
ALTERNATE_SCREEN = "alternate"


@dataclass(frozen=True)
class Batch:
    """A single read block fed to the stream."""

    index: int
    offset: int
    length: int
    data: bytes
    screen: str


@dataclass(frozen=True)
class Frame:
    """The visible screen state after processing one batch."""

    index: int
    offset: int
    screen: str
    rows: tuple[str, ...]
    cursor: tuple[int, int]


class FrameRecorder:
    """Record read batches and the frames they form.

    :param screen_factory: zero-argument callable returning a fresh
                           screen of the same configuration used for the
                           live recording; it is also used to reopen
                           frames.
    """

    def __init__(self, screen_factory: ScreenFactory) -> None:
        self._screen_factory = screen_factory
        self.screen: Screen = screen_factory()
        self.stream = ByteStream(self.screen)

        self.batches: list[Batch] = []
        self.frames: list[Frame] = []
        self._offset = 0

    @classmethod
    def history(cls, columns: int = 80, lines: int = 24,
                history: int = 100, ratio: float = 0.5) -> FrameRecorder:
        """Create a recorder backed by a :class:`HistoryScreen`."""
        from .screens import HistoryScreen

        return cls(lambda: HistoryScreen(columns, lines,
                                         history=history, ratio=ratio))

    @property
    def offset(self) -> int:
        """Number of bytes consumed from the recorded stream."""
        return self._offset

    @staticmethod
    def active_screen(screen: Screen) -> str:
        """Return ``"alternate"`` when the DEC 1049 screen is active."""
        return ALTERNATE_SCREEN if getattr(
            screen, "in_alternate_screen", False) else MAIN_SCREEN

    def feed(self, data: bytes) -> Frame:
        """Feed one read batch and record the frame it forms."""
        start = self._offset
        self.stream.feed(data)
        self._offset += len(data)

        active = self.active_screen(self.screen)
        frame = Frame(
            index=len(self.frames),
            offset=self._offset,
            screen=active,
            rows=tuple(self.screen.display),
            cursor=(self.screen.cursor.x, self.screen.cursor.y))
        self.batches.append(Batch(
            index=len(self.batches),
            offset=start,
            length=len(data),
            data=bytes(data),
            screen=active))
        self.frames.append(frame)
        return frame

    def feed_blocks(self, data: bytes, block_size: int) -> list[Frame]:
        """Feed *data* in fixed-size read blocks and return the frames."""
        if block_size <= 0:
            raise ValueError("block_size must be positive")
        return [self.feed(data[start:start + block_size])
                for start in range(0, len(data), block_size)]

    def reopen(self, frame_index: int) -> Screen:
        """Reopen the frame with *frame_index* on a fresh screen.

        The batches preceding and including the frame's batch are
        replayed in their original read boundaries, so parser state at
        block truncation is reproduced exactly.
        """
        if not 0 <= frame_index < len(self.frames):
            raise IndexError(f"unknown frame index: {frame_index}")

        screen = self._screen_factory()
        stream = ByteStream(screen)
        for batch in self.batches[:frame_index + 1]:
            stream.feed(batch.data)
        return screen
