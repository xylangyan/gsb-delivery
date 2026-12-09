# -----------------------------------------------------------------------------
# ply: receipt.py
#
# 称重机收件器 (weighing-machine receipt receiver)
#
# 记录形态 (record shape):
#
#     编号 : « " 物料 " » \n
#     ID   : OUTER_OPEN INNER_OPEN material INNER_CLOSE OUTER_CLOSE NEWLINE
#
# The receiver accepts UTF-8 text carried by "rolls" (卷) which are delivered
# in chunks (分卷).  Every roll belongs to exactly one recorder (记录人) and
# one branch (分支).  Each branch keeps an isolated nested-quote state and an
# append-only ledger of accepted records (认收记录) and error receipts
# (错误回条).  Every marker preserves both the original string character
# interval and the corresponding UTF-8 byte interval.
#
# The module is deliberately dependency free (the rest of PLY is not required
# to use it; ``ply.lex`` gained matching UTF-8 span support separately).
# -----------------------------------------------------------------------------

from __future__ import annotations

import codecs
import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple, Union

# -----------------------------------------------------------------------------
# Grammar constants
# -----------------------------------------------------------------------------

OUTER_OPEN = "«"    # «  U+00AB  left-pointing guillemet  (outer quote)
OUTER_CLOSE = "»"   # »  U+00BB  right-pointing guillemet (outer quote)
INNER_QUOTE = '"'        # "  U+0022  inner quote
SEPARATOR = ":"          # :  U+003A  separates the 编号 from the payload
NEWLINE = "\n"           # trailing line terminator required by the sample form

OUTER_LAYER = "outer"
INNER_LAYER = "inner"

# Roll / branch lifecycle statuses (the named results of the story).
WAITING = "waiting"                  # 分卷等待: more shards may still arrive
ACTIVE = "active"                    # 收件进行中, no unfinished tail
COMPLETE = "complete"                # 完整本卷, sealed and well formed
SEALED_UNCLOSED = "sealed_unclosed"  # 封卷未闭: sealed with an open quote
ILLEGAL_LABEL = "illegal_label"      # 非法标签: malformed label / quote nesting
WITHDRAWN = "withdrawn"              # 撤回: branch retired, ledger preserved

# Error receipt codes.
CODE_SEALED_UNCLOSED = SEALED_UNCLOSED
CODE_ILLEGAL_LABEL = ILLEGAL_LABEL

# Outcome kinds returned by processing calls.
KIND_ACCEPTED = "accepted"
KIND_WAITING = WAITING
KIND_COMPLETE = COMPLETE
KIND_SEALED_UNCLOSED = SEALED_UNCLOSED
KIND_ILLEGAL_LABEL = ILLEGAL_LABEL
KIND_WITHDRAWN = WITHDRAWN
KIND_EMPTY = "empty"

STATUS_VALUES = (
    WAITING,
    ACTIVE,
    COMPLETE,
    SEALED_UNCLOSED,
    ILLEGAL_LABEL,
    WITHDRAWN,
)


def utf8_byte_length(text: str) -> int:
    """Return the number of UTF-8 bytes occupied by *text*."""
    return len(text.encode("utf-8"))


def char_offset_to_byte(text: str, char_pos: int) -> int:
    """Map a Python string character offset to its UTF-8 byte offset."""
    if isinstance(text, bytes):
        return char_pos
    return len(text[:char_pos].encode("utf-8"))


# -----------------------------------------------------------------------------
# Position spans and receipt objects
# -----------------------------------------------------------------------------

@dataclass(frozen=True)
class Span:
    """A source interval stored both as characters and as UTF-8 bytes.

    ``char_start``/``char_end`` are offsets into the original Unicode string
    (Python ``str`` indices).  ``byte_start``/``byte_end`` are the matching
    offsets in the UTF-8 encoding of that same original string.  Both intervals
    are half-open.
    """

    char_start: int
    char_end: int
    byte_start: int
    byte_end: int

    @property
    def char_length(self) -> int:
        return self.char_end - self.char_start

    @property
    def byte_length(self) -> int:
        return self.byte_end - self.byte_start

    def slice_chars(self, text: str) -> str:
        return text[self.char_start:self.char_end]

    def to_dict(self) -> Dict[str, int]:
        return {
            "char_start": self.char_start,
            "char_end": self.char_end,
            "char_length": self.char_length,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "byte_length": self.byte_length,
        }


@dataclass
class Marker:
    """One positioned piece of a record (a 收件标记)."""

    kind: str
    span: Span
    text: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {"kind": self.kind, "text": self.text, "span": self.span.to_dict()}


@dataclass
class Record:
    """A formally recognized record (认收记录)."""

    recorder: Optional[str]
    branch: Optional[str]
    roll_id: Optional[str]
    record_id: str
    material: str
    raw: str
    span: Span
    markers: List[Marker] = field(default_factory=list)
    seq: int = 0
    terminated: bool = True

    def marker(self, kind: str) -> Optional[Marker]:
        for marker in self.markers:
            if marker.kind == kind:
                return marker
        return None

    @property
    def record_id_span(self) -> Optional[Span]:
        marker = self.marker("id")
        return marker.span if marker else None

    @property
    def material_span(self) -> Optional[Span]:
        marker = self.marker("material")
        return marker.span if marker else None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "seq": self.seq,
            "recorder": self.recorder,
            "branch": self.branch,
            "roll_id": self.roll_id,
            "record_id": self.record_id,
            "material": self.material,
            "raw": self.raw,
            "terminated": self.terminated,
            "span": self.span.to_dict(),
            "material_span": self.material_span.to_dict() if self.material_span else None,
            "record_id_span": self.record_id_span.to_dict() if self.record_id_span else None,
            "markers": [marker.to_dict() for marker in self.markers],
        }


@dataclass
class ErrorReceipt:
    """An error slip (错误回条) routed to the owning recorder/branch."""

    code: str
    message: str
    recorder: Optional[str]
    branch: Optional[str]
    roll_id: Optional[str]
    span: Optional[Span] = None
    reason: Optional[str] = None
    open_layer: Optional[str] = None
    fragment: Optional[str] = None
    seq: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "seq": self.seq,
            "code": self.code,
            "message": self.message,
            "reason": self.reason,
            "open_layer": self.open_layer,
            "recorder": self.recorder,
            "branch": self.branch,
            "roll_id": self.roll_id,
            "fragment": self.fragment,
            "span": self.span.to_dict() if self.span else None,
        }


@dataclass
class Outcome:
    """Result of one chunk feed / seal / withdraw call."""

    recorder: Optional[str]
    branch: Optional[str]
    roll_id: Optional[str]
    kind: str
    status: str
    records: List[Record] = field(default_factory=list)
    errors: List[ErrorReceipt] = field(default_factory=list)
    pending_chars: int = 0
    pending_bytes: int = 0
    quote_depth: int = 0
    waiting: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "recorder": self.recorder,
            "branch": self.branch,
            "roll_id": self.roll_id,
            "kind": self.kind,
            "status": self.status,
            "waiting": self.waiting,
            "pending_chars": self.pending_chars,
            "pending_bytes": self.pending_bytes,
            "quote_depth": self.quote_depth,
            "records": [record.to_dict() for record in self.records],
            "errors": [error.to_dict() for error in self.errors],
        }


@dataclass
class RollProgress:
    roll_id: str
    status: str
    sealed: bool
    withdrawn: bool
    pending_chars: int
    pending_bytes: int
    quote_depth: int
    record_count: int
    error_count: int
    last_error_code: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class BranchSnapshot:
    """A reopened view of an old branch's preserved receipts (重开已有回条)."""

    recorder: str
    branch: str
    status: str
    withdrawn: bool
    rolls: List[RollProgress] = field(default_factory=list)
    records: List[Record] = field(default_factory=list)
    errors: List[ErrorReceipt] = field(default_factory=list)
    pending_bytes: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "recorder": self.recorder,
            "branch": self.branch,
            "status": self.status,
            "withdrawn": self.withdrawn,
            "pending_bytes": self.pending_bytes,
            "rolls": [roll.to_dict() for roll in self.rolls],
            "records": [record.to_dict() for record in self.records],
            "errors": [error.to_dict() for error in self.errors],
        }


# -----------------------------------------------------------------------------
# Incremental nested-quote scanner for a single roll
# -----------------------------------------------------------------------------

# Scanner modes.
_M_ID = "id"
_M_EXPECT_OUTER = "expect_outer"
_M_OUTER = "outer"
_M_INNER = "inner"
_M_INNER_CLOSED = "inner_closed"
_M_EXPECT_NEWLINE = "expect_newline"
_M_SKIP = "skip"


class Roll:
    """One source volume (卷).

    A roll is fed arbitrary chunks of the original UTF-8 text.  It keeps the
    nested-quote state for exactly its own stream; two rolls (even on sibling
    branches) never share a quote stack or a buffer.  Consumed complete lines
    are dropped from the resident buffer so that memory only follows active
    rolls and their genuinely unfinished tail.
    """

    def __init__(
        self,
        roll_id: Optional[str] = None,
        recorder: Optional[str] = None,
        branch: Optional[str] = None,
    ) -> None:
        self.roll_id = roll_id or "roll"
        self.recorder = recorder
        self.branch = branch

        self.buffer = ""
        self.sealed = False
        self.withdrawn = False
        self.records: List[Record] = []
        self.errors: List[ErrorReceipt] = []

        self._decoder = codecs.getincrementaldecoder("utf-8")()
        self._bytes_mode = False

        # Scanner cursor and absolute stream offsets of the next char.
        self._scan_pos = 0
        self._abs_char = 0
        self._abs_byte = 0

        # Current-line state.
        self.mode = _M_ID
        self.stack: List[str] = []
        self.line_start_char = 0
        self.line_start_byte = 0
        self.id_text = ""
        self.id_span: Optional[Span] = None
        self.material_text = ""
        self.material_start: Optional[Tuple[int, int]] = None
        self.inner_open_span: Optional[Span] = None
        self.outer_open_span: Optional[Span] = None
        self.markers: List[Marker] = []
        self._trim_after_consume = False
        self._seq = 0
        self.seal_code: Optional[str] = None

    # -- introspection -------------------------------------------------------

    @property
    def pending(self) -> str:
        return self.buffer

    @property
    def pending_chars(self) -> int:
        return len(self.buffer)

    @property
    def pending_bytes(self) -> int:
        return utf8_byte_length(self.buffer)

    @property
    def quote_depth(self) -> int:
        return len(self.stack)

    @property
    def last_error_code(self) -> Optional[str]:
        return self.errors[-1].code if self.errors else None

    @property
    def status(self) -> str:
        if self.withdrawn:
            return WITHDRAWN
        if self.sealed:
            if self.seal_code == CODE_SEALED_UNCLOSED:
                return SEALED_UNCLOSED
            return COMPLETE
        if self.buffer:
            return WAITING
        return ACTIVE

    def progress(self) -> RollProgress:
        return RollProgress(
            roll_id=self.roll_id,
            status=self.status,
            sealed=self.sealed,
            withdrawn=self.withdrawn,
            pending_chars=self.pending_chars,
            pending_bytes=self.pending_bytes,
            quote_depth=self.quote_depth,
            record_count=len(self.records),
            error_count=len(self.errors),
            last_error_code=self.last_error_code,
        )

    # -- ingestion ----------------------------------------------------------

    def feed(self, text: Union[str, bytes]) -> Outcome:
        """Append one chunk and process every complete line it contains."""
        if self.withdrawn:
            return self._withdrawn_outcome()
        if self.sealed:
            return Outcome(
                recorder=self.recorder,
                branch=self.branch,
                roll_id=self.roll_id,
                kind=KIND_COMPLETE,
                status=self.status,
                pending_chars=self.pending_chars,
                pending_bytes=self.pending_bytes,
                quote_depth=self.quote_depth,
            )

        records_before = len(self.records)
        errors_before = len(self.errors)
        self._ingest(text)
        new_records = self.records[records_before:]
        new_errors = self.errors[errors_before:]
        return self._make_outcome(new_records, new_errors)

    def seal(self) -> Outcome:
        """Declare the volume closed (封卷) and finalize its unfinished tail."""
        if self.withdrawn:
            return self._withdrawn_outcome()
        if self.sealed:
            records_before = len(self.records)
            errors_before = len(self.errors)
            return self._make_outcome(self.records[records_before:],
                                      self.errors[errors_before:])

        self.sealed = True
        records_before = len(self.records)
        errors_before = len(self.errors)
        if self._bytes_mode:
            tail = self._decoder.decode(b"", final=True)
            if tail:
                self.buffer += tail
        self._scan()
        self._finalize_tail()

        new_records = self.records[records_before:]
        new_errors = self.errors[errors_before:]
        outcome = self._make_outcome(new_records, new_errors)
        # Release the unfinished body: the terminal receipt keeps its fragment
        # and spans, so residency no longer grows with the sealed source.
        self.buffer = ""
        self._scan_pos = 0
        return outcome

    def release(self) -> None:
        """Drop resident working text (used when a branch is withdrawn)."""
        self.buffer = ""
        self._scan_pos = 0
        self.mode = _M_ID
        self.stack.clear()
        self.markers.clear()

    # -- internals -----------------------------------------------------------

    def _ingest(self, text: Union[str, bytes]) -> None:
        if isinstance(text, bytes):
            self._bytes_mode = True
            text = self._decoder.decode(text, final=False)
        elif not isinstance(text, str):
            raise TypeError("roll text must be str or UTF-8 bytes")
        if text:
            self.buffer += text
        self._scan()

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _add_record(
        self,
        record_id: str,
        material: str,
        raw: str,
        span: Span,
        markers: List[Marker],
        terminated: bool,
    ) -> Record:
        record = Record(
            recorder=self.recorder,
            branch=self.branch,
            roll_id=self.roll_id,
            record_id=record_id,
            material=material,
            raw=raw,
            span=span,
            markers=markers,
            seq=self._next_seq(),
            terminated=terminated,
        )
        self.records.append(record)
        return record

    def _add_error(
        self,
        code: str,
        message: str,
        span: Optional[Span],
        reason: Optional[str] = None,
        open_layer: Optional[str] = None,
        fragment: Optional[str] = None,
    ) -> ErrorReceipt:
        error = ErrorReceipt(
            code=code,
            message=message,
            recorder=self.recorder,
            branch=self.branch,
            roll_id=self.roll_id,
            span=span,
            reason=reason,
            open_layer=open_layer,
            fragment=fragment,
            seq=self._next_seq(),
        )
        self.errors.append(error)
        return error

    def _illegal(
        self,
        char_span: Span,
        message: str,
        reason: str,
        open_layer: Optional[str] = None,
    ) -> None:
        fragment = self.buffer[self._line_buffer_start():]
        self._add_error(
            CODE_ILLEGAL_LABEL,
            message,
            char_span,
            reason=reason,
            open_layer=open_layer,
            fragment=fragment or None,
        )
        # Resynchronize at the next newline; the bad line never yields a record.
        self.mode = _M_SKIP

    def _line_buffer_start(self) -> int:
        # The buffer is trimmed whenever a line ends, so the current line
        # always starts at buffer index 0 while it is being scanned.
        return 0

    def _scan(self) -> None:
        while self._scan_pos < len(self.buffer):
            index = self._scan_pos
            ch = self.buffer[index]
            char_start = self._abs_char
            byte_start = self._abs_byte
            byte_len = len(ch.encode("utf-8"))
            char_span = Span(
                char_start, char_start + 1, byte_start, byte_start + byte_len
            )
            self._handle_char(ch, char_span)

            self._scan_pos += 1
            self._abs_char += 1
            self._abs_byte += byte_len

            line_ends = self._trim_after_consume or (
                self.mode == _M_SKIP and ch == NEWLINE
            )
            if line_ends:
                consumed = self._scan_pos
                self.buffer = self.buffer[consumed:]
                self._scan_pos = 0
                self.line_start_char = self._abs_char
                self.line_start_byte = self._abs_byte
                self._reset_line_state()
                self._trim_after_consume = False

    def _reset_line_state(self) -> None:
        self.mode = _M_ID
        self.stack.clear()
        self.id_text = ""
        self.id_span = None
        self.material_text = ""
        self.material_start = None
        self.inner_open_span = None
        self.outer_open_span = None
        self.markers = []

    def _complete_record(self, newline_span: Span) -> None:
        raw = self.buffer[:self._scan_pos + 1]
        record_span = Span(
            self.line_start_char,
            newline_span.char_end,
            self.line_start_byte,
            newline_span.byte_end,
        )
        self.markers.append(Marker("newline", newline_span, NEWLINE))
        self._add_record(
            record_id=self.id_text,
            material=self.material_text,
            raw=raw,
            span=record_span,
            markers=list(self.markers),
            terminated=True,
        )
        self._trim_after_consume = True

    def _finalize_tail(self) -> None:
        """Handle the residual line when the roll is sealed."""
        # A line already condemned by an illegal-label error is resynchronized
        # at its newline; if the source ends mid-resync there is nothing more
        # to diagnose beyond the error receipt already emitted.
        if self.mode == _M_SKIP:
            return

        if self.mode == _M_EXPECT_NEWLINE:
            # Quotes are balanced; only the canonical trailing newline is
            # missing.  A sealed volume is a complete source, so issue the
            # record but mark it as not newline-terminated.
            end_char = self._abs_char
            end_byte = self._abs_byte
            outer = self.outer_open_span
            record_span = Span(
                self.line_start_char,
                end_char,
                self.line_start_byte,
                end_byte,
            )
            raw = self.buffer
            self._add_record(
                record_id=self.id_text,
                material=self.material_text,
                raw=raw,
                span=record_span,
                markers=list(self.markers),
                terminated=False,
            )
            self.seal_code = None
            return

        if self.stack:
            top = self.stack[-1]
            if top == INNER_LAYER and self.inner_open_span is not None:
                start_span = self.inner_open_span
                layer = INNER_LAYER
            elif self.outer_open_span is not None:
                start_span = self.outer_open_span
                layer = OUTER_LAYER
            else:
                start_span = Span(
                    self.line_start_char,
                    self._abs_char,
                    self.line_start_byte,
                    self._abs_byte,
                )
                layer = top
            error_span = Span(
                start_span.char_start,
                self._abs_char,
                start_span.byte_start,
                self._abs_byte,
            )
            self.seal_code = CODE_SEALED_UNCLOSED
            self._add_error(
                CODE_SEALED_UNCLOSED,
                f"封卷时{('内' if layer == INNER_LAYER else '外')}引号尚未闭合",
                error_span,
                reason="sealed_with_unclosed_quote",
                open_layer=layer,
                fragment=self.buffer or None,
            )

    def _handle_char(self, ch: str, span: Span) -> None:
        mode = self.mode

        if mode == _M_ID:
            if ch == SEPARATOR:
                self.id_span = Span(
                    self.line_start_char, span.char_start,
                    self.line_start_byte, span.byte_start,
                )
                self.markers.append(Marker("id", self.id_span, self.id_text))
                self.markers.append(Marker("separator", span, ch))
                self.mode = _M_EXPECT_OUTER
            elif ch in (OUTER_OPEN, OUTER_CLOSE, INNER_QUOTE):
                self._illegal(
                    span,
                    f"非法标签：编号 {self.id_text!r} 中不得出现引号字符 {ch!r}",
                    reason="quote_in_record_id",
                )
            elif ch == NEWLINE:
                self._illegal(
                    span,
                    "非法标签：记录缺少 ':' 分隔符",
                    reason="missing_separator",
                )
            else:
                self.id_text += ch
            return

        if mode == _M_EXPECT_OUTER:
            if ch == OUTER_OPEN:
                self.outer_open_span = span
                self.markers.append(Marker("outer_open", span, ch))
                self.stack.append(OUTER_LAYER)
                self.mode = _M_OUTER
            elif ch == NEWLINE:
                self._illegal(span, "非法标签：缺少外引号开界 «",
                              reason="missing_outer_open")
            else:
                self._illegal(span, f"非法标签：':' 后应为外引号 «，遇到 {ch!r}",
                              reason="expected_outer_open")
            return

        if mode == _M_OUTER:
            if ch == INNER_QUOTE:
                self.inner_open_span = span
                self.markers.append(Marker("inner_open", span, ch))
                self.stack.append(INNER_LAYER)
                self.material_start = (span.char_end, span.byte_end)
                self.mode = _M_INNER
            elif ch == OUTER_CLOSE:
                self._illegal(
                    span,
                    "非法标签：外引号 « 内缺少内引号 \" 即出现 »",
                    reason="outer_close_without_inner",
                    open_layer=OUTER_LAYER,
                )
            elif ch == NEWLINE:
                self._illegal(span, "非法标签：外引号未开启内引号即换行",
                              reason="unclosed_outer_at_line_end",
                              open_layer=OUTER_LAYER)
            else:
                self._illegal(span, f"非法标签：« 后应为内引号 \"，遇到 {ch!r}",
                              reason="expected_inner_open")
            return

        if mode == _M_INNER:
            if ch == INNER_QUOTE:
                assert self.material_start is not None
                material_span = Span(
                    self.material_start[0], span.char_start,
                    self.material_start[1], span.byte_start,
                )
                self.markers.append(
                    Marker("material", material_span,
                           self.material_text if self.material_text else None)
                )
                self.markers.append(Marker("inner_close", span, ch))
                self.stack.pop()
                self.mode = _M_INNER_CLOSED
            elif ch == OUTER_CLOSE:
                self._illegal(
                    span,
                    "非法标签：内引号尚未闭合时外引号 » 提前出现，不合收件规则",
                    reason="outer_quote_before_inner_close",
                    open_layer=INNER_LAYER,
                )
            elif ch == OUTER_OPEN:
                self._illegal(
                    span,
                    "非法标签：内引号未闭合时又出现外引号开界 «",
                    reason="nested_outer_open_in_inner",
                    open_layer=INNER_LAYER,
                )
            elif ch == NEWLINE:
                self._illegal(
                    span,
                    "非法标签：行尾时内引号仍未闭合",
                    reason="unclosed_inner_at_line_end",
                    open_layer=INNER_LAYER,
                )
            else:
                self.material_text += ch
            return

        if mode == _M_INNER_CLOSED:
            if ch == OUTER_CLOSE:
                self.markers.append(Marker("outer_close", span, ch))
                self.stack.pop()
                self.mode = _M_EXPECT_NEWLINE
            elif ch == INNER_QUOTE:
                self._illegal(span, "非法标签：内引号闭合后出现多余的内引号 \"",
                              reason="duplicate_inner_quote")
            elif ch == NEWLINE:
                self._illegal(span, "非法标签：内引号已闭合但缺少外引号 »",
                              reason="missing_outer_close_at_line_end",
                              open_layer=OUTER_LAYER)
            else:
                self._illegal(span, f"非法标签：内引号闭合后应为 »，遇到 {ch!r}",
                              reason="expected_outer_close")
            return

        if mode == _M_EXPECT_NEWLINE:
            if ch == NEWLINE:
                self._complete_record(span)
            else:
                self._illegal(span, f"非法标签：记录结束 » 后只能有换行，遇到 {ch!r}",
                              reason="trailing_chars_after_record")
            return

        # _M_SKIP: discard the remainder of the condemned line; the newline
        # triggers trimming and a fresh line state in the scan loop.
        return

    def _make_outcome(
        self,
        new_records: List[Record],
        new_errors: List[ErrorReceipt],
    ) -> Outcome:
        kind = KIND_EMPTY
        if any(error.code == CODE_SEALED_UNCLOSED for error in new_errors):
            kind = KIND_SEALED_UNCLOSED
        elif any(error.code == CODE_ILLEGAL_LABEL for error in new_errors):
            kind = KIND_ILLEGAL_LABEL
        elif new_records:
            kind = KIND_ACCEPTED
        elif self.buffer:
            kind = KIND_WAITING
        elif self.sealed:
            kind = KIND_COMPLETE

        return Outcome(
            recorder=self.recorder,
            branch=self.branch,
            roll_id=self.roll_id,
            kind=kind,
            status=self.status,
            records=list(new_records),
            errors=list(new_errors),
            pending_chars=self.pending_chars,
            pending_bytes=self.pending_bytes,
            quote_depth=self.quote_depth,
            waiting=bool(self.buffer) and not self.sealed,
        )

    def _withdrawn_outcome(self) -> Outcome:
        return Outcome(
            recorder=self.recorder,
            branch=self.branch,
            roll_id=self.roll_id,
            kind=KIND_WITHDRAWN,
            status=WITHDRAWN,
            pending_chars=0,
            pending_bytes=0,
            quote_depth=0,
        )


# -----------------------------------------------------------------------------
# Branch / recorder / receiver registry
# -----------------------------------------------------------------------------

class Branch:
    """An isolated processing lane bound to exactly one recorder."""

    def __init__(self, recorder: str, name: str,
                 default_roll_id: Optional[str] = None) -> None:
        self.recorder = recorder
        self.name = name
        self.withdrawn = False
        self.rolls: Dict[str, Roll] = {}
        self.default_roll_id = default_roll_id or name
        self.open_roll(self.default_roll_id)

    def open_roll(self, roll_id: str) -> Roll:
        roll = self.rolls.get(roll_id)
        if roll is None:
            roll = Roll(roll_id=roll_id, recorder=self.recorder, branch=self.name)
            self.rolls[roll_id] = roll
        return roll

    def roll(self, roll_id: Optional[str] = None) -> Roll:
        return self.rolls[roll_id or self.default_roll_id]

    @property
    def records(self) -> List[Record]:
        result: List[Record] = []
        for roll in self.rolls.values():
            result.extend(roll.records)
        return result

    @property
    def formal_records(self) -> List[Record]:
        """Records issued by rolls that have been completed (sealed).

        A complete newline-terminated line on a still-open shard stream is a
        trial/parsed receipt; the formal ledger only contains records from a
        complete volume (完整本卷).
        """
        result: List[Record] = []
        for roll in self.rolls.values():
            if roll.sealed:
                result.extend(roll.records)
        return result

    @property
    def errors(self) -> List[ErrorReceipt]:
        result: List[ErrorReceipt] = []
        for roll in self.rolls.values():
            result.extend(roll.errors)
        return result

    @property
    def pending_bytes(self) -> int:
        return sum(roll.pending_bytes for roll in self.rolls.values()
                   if not roll.withdrawn)

    def submit(self, text: Union[str, bytes], roll_id: Optional[str] = None,
               *, create: bool = True) -> Outcome:
        if self.withdrawn:
            roll = self.rolls.get(roll_id or self.default_roll_id)
            return Outcome(
                recorder=self.recorder,
                branch=self.name,
                roll_id=roll_id or self.default_roll_id,
                kind=KIND_WITHDRAWN,
                status=WITHDRAWN,
            )
        target_id = roll_id or self.default_roll_id
        roll = self.rolls.get(target_id)
        if roll is None:
            if not create:
                raise KeyError(f"unknown roll {target_id!r} on branch {self.name!r}")
            roll = self.open_roll(target_id)
        return roll.feed(text)

    def seal(self, roll_id: Optional[str] = None) -> Outcome:
        if self.withdrawn:
            return Outcome(
                recorder=self.recorder,
                branch=self.name,
                roll_id=roll_id or self.default_roll_id,
                kind=KIND_WITHDRAWN,
                status=WITHDRAWN,
            )
        return self.roll(roll_id).seal()

    def withdraw(self) -> BranchSnapshot:
        self.withdrawn = True
        for roll in self.rolls.values():
            roll.withdrawn = True
            roll.release()
        return self.snapshot()

    def snapshot(self) -> BranchSnapshot:
        status = WITHDRAWN if self.withdrawn else ACTIVE
        for roll in self.rolls.values():
            if not self.withdrawn and roll.status in (
                SEALED_UNCLOSED, COMPLETE, WAITING,
            ):
                status = roll.status
                break
        return BranchSnapshot(
            recorder=self.recorder,
            branch=self.name,
            status=status,
            withdrawn=self.withdrawn,
            rolls=[roll.progress() for roll in self.rolls.values()],
            records=list(self.records),
            errors=list(self.errors),
            pending_bytes=self.pending_bytes,
        )

    # Convenience alias used by the "reopen an old branch" requirement.
    reopen = snapshot


class Recorder:
    """A 记录人: the ownership root for its branches and error routing."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.branches: Dict[str, Branch] = {}

    def open_branch(self, branch: str, roll_id: Optional[str] = None) -> Branch:
        lane = self.branches.get(branch)
        if lane is None:
            lane = Branch(self.name, branch, default_roll_id=roll_id)
            self.branches[branch] = lane
        return lane

    def branch(self, name: str) -> Branch:
        return self.branches[name]


class ReceiptReceiver:
    """The 称重机收件器: registry of recorders, branches and rolls.

    All state is partitioned by ``(recorder, branch, roll)``.  There is no
    global or "current recorder" pointer, so switching recorders can never
    route a later error slip back to an earlier recorder.
    """

    def __init__(self) -> None:
        self.recorders: Dict[str, Recorder] = {}

    # -- recorder / branch management ---------------------------------------

    def recorder(self, name: str) -> Recorder:
        rec = self.recorders.get(name)
        if rec is None:
            rec = Recorder(name)
            self.recorders[name] = rec
        return rec

    def open_branch(
        self,
        recorder: str,
        branch: str,
        roll_id: Optional[str] = None,
    ) -> Branch:
        return self.recorder(recorder).open_branch(branch, roll_id=roll_id)

    def branch(self, recorder: str, branch: str) -> Branch:
        return self.recorder(recorder).branch(branch)

    # -- ingestion -----------------------------------------------------------

    def submit(
        self,
        recorder: str,
        branch: str,
        text: Union[str, bytes],
        roll_id: Optional[str] = None,
    ) -> Outcome:
        """Feed one chunk of *text* to the named branch/roll."""
        lane = self.branch(recorder, branch)
        return lane.submit(text, roll_id=roll_id)

    #: Aliases for the ingestion verb.
    feed = submit
    receive = submit
    push = submit
    add_chunk = submit

    def seal(self, recorder: str, branch: str,
             roll_id: Optional[str] = None) -> Outcome:
        """Seal a roll (or the branch default roll) and finalize it."""
        return self.branch(recorder, branch).seal(roll_id)

    close_roll = seal
    finish = seal

    def withdraw(self, recorder: str, branch: str) -> BranchSnapshot:
        """Withdraw one branch; only that branch's state changes."""
        return self.branch(recorder, branch).withdraw()

    def reopen(self, recorder: str, branch: str) -> BranchSnapshot:
        """Reopen/trace an old branch and retrieve its preserved receipts."""
        return self.branch(recorder, branch).snapshot()

    # -- querying (by original recorder and branch) --------------------------

    def _iter_branches(
        self,
        recorder: Optional[str] = None,
        branch: Optional[str] = None,
    ) -> List[Branch]:
        if recorder is not None:
            rec = self.recorders.get(recorder)
            if rec is None:
                return []
            branches = list(rec.branches.values())
        else:
            branches = [lane for rec in self.recorders.values()
                        for lane in rec.branches.values()]
        if branch is not None:
            branches = [lane for lane in branches if lane.name == branch]
        return branches

    def accepted(
        self,
        recorder: Optional[str] = None,
        branch: Optional[str] = None,
    ) -> List[Record]:
        """All already recognized records, filterable by recorder/branch."""
        result: List[Record] = []
        for lane in self._iter_branches(recorder, branch):
            result.extend(lane.records)
        return result

    def records(
        self,
        recorder: Optional[str] = None,
        branch: Optional[str] = None,
    ) -> List[Record]:
        return self.accepted(recorder, branch)

    get_records = records
    get_accepted = accepted

    def formal_records(
        self,
        recorder: Optional[str] = None,
        branch: Optional[str] = None,
    ) -> List[Record]:
        """Formal records from complete (sealed) rolls only."""
        result: List[Record] = []
        for lane in self._iter_branches(recorder, branch):
            result.extend(lane.formal_records)
        return result

    get_formal_records = formal_records

    def errors(
        self,
        recorder: Optional[str] = None,
        branch: Optional[str] = None,
    ) -> List[ErrorReceipt]:
        """All actual error receipts, filterable by recorder/branch."""
        result: List[ErrorReceipt] = []
        for lane in self._iter_branches(recorder, branch):
            result.extend(lane.errors)
        return result

    error_receipts = errors
    get_errors = errors

    def progress(
        self,
        recorder: Optional[str] = None,
        branch: Optional[str] = None,
    ) -> List[RollProgress]:
        """Per-roll progress for every matching roll."""
        result: List[RollProgress] = []
        for lane in self._iter_branches(recorder, branch):
            for roll in lane.rolls.values():
                result.append(roll.progress())
        return result

    get_progress = progress

    def snapshot(self, recorder: str, branch: str) -> BranchSnapshot:
        return self.branch(recorder, branch).snapshot()

    # -- residency metric ----------------------------------------------------

    def resident_chars(self) -> int:
        return sum(roll.pending_chars
                   for lane in self._iter_branches()
                   for roll in lane.rolls.values()
                   if not roll.withdrawn and not roll.sealed)

    def resident_bytes(self) -> int:
        """Bytes retained in unfinished per-active-roll buffers."""
        return sum(roll.pending_bytes
                   for lane in self._iter_branches()
                   for roll in lane.rolls.values()
                   if not roll.withdrawn and not roll.sealed)

    # -- reporting -----------------------------------------------------------

    def report(self) -> Dict[str, Any]:
        return {
            "recorders": [
                {
                    "recorder": rec.name,
                    "branches": [lane.snapshot().to_dict()
                                 for lane in rec.branches.values()],
                }
                for rec in self.recorders.values()
            ],
            "resident_chars": self.resident_chars(),
            "resident_bytes": self.resident_bytes(),
            "accepted_count": len(self.accepted()),
            "error_count": len(self.errors()),
        }


# -----------------------------------------------------------------------------
# Functional helpers
# -----------------------------------------------------------------------------

def parse_record(text: str) -> Record:
    """Parse exactly one canonical record string (normally ending in ``\\n``).

    Raises ``ValueError`` if the text does not yield exactly one record and no
    error receipt.  Useful for small unit checks and tooling.
    """
    roll = Roll(roll_id="parse")
    outcome = roll.feed(text)
    roll.seal()
    if len(roll.records) != 1 or roll.errors:
        detail = "; ".join(f"{error.code}: {error.message}"
                           for error in roll.errors)
        raise ValueError(f"not a single valid record: {detail or outcome.kind}")
    return roll.records[0]


def parse_record_text(text: str) -> Dict[str, Any]:
    """Return a JSON-safe description of one roll text and its final result."""
    roll = Roll(roll_id="parse")
    feed_outcome = roll.feed(text)
    seal_outcome = roll.seal()

    records = list(feed_outcome.records) + list(seal_outcome.records)
    errors = list(feed_outcome.errors) + list(seal_outcome.errors)
    if errors:
        kind = errors[-1].code
    elif records:
        kind = KIND_ACCEPTED
    elif roll.status == WAITING:
        kind = KIND_WAITING
    else:
        kind = seal_outcome.kind

    merged = Outcome(
        recorder=feed_outcome.recorder,
        branch=feed_outcome.branch,
        roll_id=feed_outcome.roll_id,
        kind=kind,
        status=roll.status,
        records=records,
        errors=errors,
        pending_chars=roll.pending_chars,
        pending_bytes=roll.pending_bytes,
        quote_depth=roll.quote_depth,
        waiting=roll.status == WAITING,
    )
    return merged.to_dict()


# -----------------------------------------------------------------------------
# Built-in narrative scenario (the exact fixtures from the task statement)
# -----------------------------------------------------------------------------

PREFIX_SHARED = "甲:«\"米"              # both trial rolls really keep this
RECORD_JIA_XIANG = "甲:«\"米箱\"»\n"     # 甲卷 complete material: 米箱
RECORD_YI_DAI = "甲:«\"米袋\"»\n"       # 乙卷 complete material: 米袋
SEALED_UNCLOSED_TEXT = "甲:«\"米"       # truly sealed, stops at open inner "
SHARD_PREFIX = "甲:«\"米"               # shards not all arrived
SHARD_TAIL = "箱\"»\n"                  # late same-roll body chunk
ILLEGAL_OLD_LINE = "甲:«\"米»\n"        # » while inner " is still open
OTHER_NUMBER_ITEM = "丙:«\"豆油\"»\n"   # incoming item of another 编号/source


def story_scenario() -> ReceiptReceiver:
    """Build and drive the full scenario described by the task narrative.

    The returned receiver contains every roll, record and error receipt; the
    matching pytest module asserts the exact expected outcomes.
    """
    receiver = ReceiptReceiver()

    # --- First trial branch: cleanly exits both quote layers. ---------------
    receiver.open_branch("记录人甲", "支一", roll_id="甲试收")
    receiver.submit("记录人甲", "支一", RECORD_JIA_XIANG, roll_id="甲试收")
    receiver.seal("记录人甲", "支一", roll_id="甲试收")

    # --- Second branch under the same recorder: split shared-prefix roll. ---
    receiver.open_branch("记录人甲", "支二", roll_id="乙试收")
    receiver.submit("记录人甲", "支二", PREFIX_SHARED, roll_id="乙试收")
    receiver.submit("记录人甲", "支二", "袋\"»\n", roll_id="乙试收")
    receiver.seal("记录人甲", "支二", roll_id="乙试收")

    # --- Recorder switch: a new recorder's error must stay on its own ledger.
    receiver.open_branch("记录人乙", "支三", roll_id="乙错误试收")
    receiver.submit("记录人乙", "支三", ILLEGAL_OLD_LINE, roll_id="乙错误试收")
    receiver.seal("记录人乙", "支三", roll_id="乙错误试收")

    # --- Same position: a genuinely sealed roll stopping at an open inner. -
    receiver.open_branch("记录人甲", "封卷支", roll_id="真封卷")
    receiver.submit("记录人甲", "封卷支", SEALED_UNCLOSED_TEXT, roll_id="真封卷")
    receiver.seal("记录人甲", "封卷支", roll_id="真封卷")

    # --- Same position: merely incomplete shards; waiting, then late chunk. -
    receiver.open_branch("记录人甲", "分卷支", roll_id="未齐分卷")
    receiver.submit("记录人甲", "分卷支", SHARD_PREFIX, roll_id="未齐分卷")
    waiting = receiver.progress("记录人甲", "分卷支")
    assert waiting[0].status == WAITING
    # A different-number item from another source arrives meanwhile.
    receiver.open_branch("记录人甲", "他源支", roll_id="他号来件")
    receiver.submit("记录人甲", "他源支", OTHER_NUMBER_ITEM, roll_id="他号来件")
    receiver.seal("记录人甲", "他源支", roll_id="他号来件")
    # The late chunk belongs to the waiting roll and completes its own record.
    receiver.submit("记录人甲", "分卷支", SHARD_TAIL, roll_id="未齐分卷")
    receiver.seal("记录人甲", "分卷支", roll_id="未齐分卷")

    # --- The old malformed line (outer close before inner close). ----------
    receiver.open_branch("记录人甲", "旧行支", roll_id="旧行")
    receiver.submit("记录人甲", "旧行支", ILLEGAL_OLD_LINE, roll_id="旧行")
    receiver.seal("记录人甲", "旧行支", roll_id="旧行")

    # --- Withdraw one branch; its receipts stay reopenable. ----------------
    receiver.withdraw("记录人乙", "支三")
    receiver.reopen("记录人乙", "支三")

    return receiver


def main(argv: Optional[List[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="python -m ply.receipt",
        description="称重机收件器：内外两层引号记录的分卷接收与回条查询",
    )
    parser.add_argument("--demo", action="store_true",
                        help="运行题目叙述中的完整样例场景并输出 JSON 报告")
    parser.add_argument("--file", metavar="PATH",
                        help="从 UTF-8 文本文件读取一卷记录并输出处理结果")
    args = parser.parse_args(argv)

    if args.demo:
        receiver = story_scenario()
        print(json.dumps(receiver.report(), ensure_ascii=False, indent=2))
        return 0

    if args.file:
        with open(args.file, "r", encoding="utf-8") as handle:
            text = handle.read()
        roll = Roll(roll_id=args.file)
        roll.feed(text)
        roll.seal()
        print(json.dumps({
            "roll_id": roll.roll_id,
            "status": roll.status,
            "pending_chars": roll.pending_chars,
            "pending_bytes": roll.pending_bytes,
            "records": [record.to_dict() for record in roll.records],
            "errors": [error.to_dict() for error in roll.errors],
        }, ensure_ascii=False, indent=2))
        return 0 if not roll.errors else 1

    parser.print_help()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())


# Broad public aliases so callers can use the domain vocabulary directly.
Receiver = ReceiptReceiver
WeighingReceiver = ReceiptReceiver
WeightReceiver = ReceiptReceiver
RollReceiver = ReceiptReceiver
RecordReceiver = ReceiptReceiver
ReceiptEngine = ReceiptReceiver
Inbox = ReceiptReceiver
WeighingMachineReceiver = ReceiptReceiver

Receipt = ErrorReceipt
ReceiptSlip = ErrorReceipt
ReceiptMarker = Marker
PositionSpan = Span
TextSpan = Span
MarkerSpan = Span
ReceiveOutcome = Outcome
ReceiptResult = Outcome
BranchLedger = BranchSnapshot
RollInfo = RollProgress
RecorderRegistry = Recorder
BranchLane = Branch
Volume = Roll
ShardRoll = Roll
ReceiptRoll = Roll

__all__ = [
    # constants
    "OUTER_OPEN", "OUTER_CLOSE", "INNER_QUOTE", "SEPARATOR", "NEWLINE",
    "OUTER_LAYER", "INNER_LAYER",
    "WAITING", "ACTIVE", "COMPLETE", "SEALED_UNCLOSED", "ILLEGAL_LABEL",
    "WITHDRAWN", "STATUS_VALUES",
    "CODE_SEALED_UNCLOSED", "CODE_ILLEGAL_LABEL",
    "KIND_ACCEPTED", "KIND_WAITING", "KIND_COMPLETE",
    "KIND_SEALED_UNCLOSED", "KIND_ILLEGAL_LABEL", "KIND_WITHDRAWN", "KIND_EMPTY",
    # core objects
    "Span", "Marker", "Record", "ErrorReceipt", "Outcome",
    "RollProgress", "BranchSnapshot",
    "Roll", "Branch", "Recorder", "ReceiptReceiver",
    # helpers / scenario / cli
    "utf8_byte_length", "char_offset_to_byte",
    "parse_record", "parse_record_text",
    "story_scenario", "main",
    # aliases
    "Receiver", "WeighingReceiver", "WeightReceiver", "RollReceiver",
    "RecordReceiver", "ReceiptEngine", "Inbox", "WeighingMachineReceiver",
    "Receipt", "ReceiptSlip", "ReceiptMarker", "PositionSpan", "TextSpan",
    "MarkerSpan", "ReceiveOutcome", "ReceiptResult", "BranchLedger",
    "RollInfo", "RecorderRegistry", "BranchLane", "Volume", "ShardRoll",
    "ReceiptRoll",
    # exact narrative fixtures
    "PREFIX_SHARED", "RECORD_JIA_XIANG", "RECORD_YI_DAI",
    "SEALED_UNCLOSED_TEXT", "SHARD_PREFIX", "SHARD_TAIL",
    "ILLEGAL_OLD_LINE", "OTHER_NUMBER_ITEM",
]
