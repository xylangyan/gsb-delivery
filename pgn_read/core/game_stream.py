# game_stream.py
# Copyright 2026 Roger Marsh
# Licence: See LICENCE (BSD licence)

"""Incremental PGN reader.

The reader applies each token once, as soon as the token and the lookahead the
Game classes use cannot be changed by text still to be read.  It keeps one
Game instance alive while text is read in chunks, and discards that game's text
once the game is yielded.  Only the uncommitted game is retained, so memory does
not grow with the number of games.  Long comments are consumed without keeping
their body.

"""

import codecs

from .parser import PGNError

_PendingComment = object()


class _SyntheticMatch:
    """Minimal match-like object for a comment read without a regex match."""

    __slots__ = ("_text", "lastindex", "string", "_start", "_end")

    def __init__(self, text, lastindex):
        self._text = text
        self.lastindex = lastindex
        self.string = ""
        self._start = 0
        self._end = len(text)

    def group(self, index=0):
        """Return the token text for group 0, otherwise None."""
        return self._text if index == 0 else None

    def start(self, group=0):
        """Return 0 for the whole match."""
        del group
        return self._start

    def end(self, group=0):
        """Return the token length for the whole match."""
        del group
        return self._end


class GameMove:
    """A move confirmed by the game parser.

    game - the Game instance the move belongs to
    text - the move text appended to the game
    char_start, char_end - character offsets in the decoded input
    byte_start, byte_end - byte offsets in the raw input
    rav_depth - nesting depth when the move was confirmed
    index - zero-based move number within its game

    """

    __slots__ = (
        "game",
        "text",
        "char_start",
        "char_end",
        "byte_start",
        "byte_end",
        "rav_depth",
        "index",
    )

    def __init__(
        self,
        game,
        text,
        char_start,
        char_end,
        byte_start,
        byte_end,
        rav_depth,
        index,
    ):
        self.game = game
        self.text = text
        self.char_start = char_start
        self.char_end = char_end
        self.byte_start = byte_start
        self.byte_end = byte_end
        self.rav_depth = rav_depth
        self.index = index

    @property
    def start(self):
        """Return the character offset where the move starts."""
        return self.char_start

    @property
    def end(self):
        """Return the character offset where the move ends."""
        return self.char_end

    @property
    def range(self):
        """Return the (start, end) character offsets of the move."""
        return self.char_start, self.char_end

    @property
    def char_range(self):
        """Return the (start, end) character offsets of the move."""
        return self.char_start, self.char_end

    @property
    def byte_range(self):
        """Return the (start, end) byte offsets of the move."""
        return self.byte_start, self.byte_end

    def __repr__(self):
        return "GameMove({!r}, {}:{})".format(
            self.text, self.char_start, self.char_end
        )


class GameResult:
    """A game parsed from a stream and the source ranges associated with it.

    game - the Game, or subclass, instance built from the game text
    moves - GameMove instances for the moves confirmed in the game
    char_range - (start, end) character offsets of the game text
    byte_range - (start, end) byte offsets of the game text
    first_error - (start, end) character offsets of the first PGN error, or
                  None when the game has no error
    first_error_byte_range - (start, end) byte offsets of the first error

    """

    __slots__ = ("game", "moves", "events")

    def __init__(self, game, moves, events):
        self.game = game
        self.moves = moves
        self.events = events

    def __getattr__(self, name):
        """Delegate other attributes to the parsed game."""
        return getattr(self.game, name)

    @property
    def char_range(self):
        """Return the (start, end) character offsets of the game."""
        return self.game._stream_char_range

    @property
    def byte_range(self):
        """Return the (start, end) byte offsets of the game."""
        return self.game._stream_byte_range

    @property
    def source_range(self):
        """Return the (start, end) character offsets of the game."""
        return self.game._stream_char_range

    @property
    def pgn_range(self):
        """Return the (start, end) character offsets of the game."""
        return self.game._stream_char_range

    @property
    def game_char_range(self):
        """Return the (start, end) character offsets of the game."""
        return self.game._stream_char_range

    @property
    def game_byte_range(self):
        """Return the (start, end) byte offsets of the game."""
        return self.game._stream_byte_range

    @property
    def first_error(self):
        """Return the (start, end) character offsets of the first error."""
        return self.game._stream_first_error_char_range

    @property
    def error_range(self):
        """Return the (start, end) character offsets of the first error."""
        return self.game._stream_first_error_char_range

    @property
    def first_error_char_range(self):
        """Return the (start, end) character offsets of the first error."""
        return self.game._stream_first_error_char_range

    @property
    def first_error_byte_range(self):
        """Return the (start, end) byte offsets of the first error."""
        return self.game._stream_first_error_byte_range

    @property
    def first_error_char(self):
        """Return the character offset of the first error, or None."""
        rng = self.game._stream_first_error_char_range
        return None if rng is None else rng[0]

    @property
    def first_error_byte(self):
        """Return the byte offset of the first error, or None."""
        rng = self.game._stream_first_error_byte_range
        return None if rng is None else rng[0]

    def __repr__(self):
        return "GameResult({}, {})".format(self.char_range, self.byte_range)


class _ChunkReader:
    """Read decoded text chunks with character and byte offsets."""

    def __init__(self, source, size):
        self._source = source
        self._size = max(int(size), 1)
        self._string = isinstance(source, str)
        self._binary = None
        self._decoder = None
        self._char = 0
        self._byte = 0
        self._pending = 0
        self._finished = False

    def close(self):
        """Close the source unless it is a string."""
        if self._string:
            return
        close = getattr(self._source, "close", None)
        if close is not None:
            close()

    def read(self):
        """Return (text, char_start, byte_start) or None at end of input."""
        if self._finished:
            return None
        if self._string:
            self._finished = True
            return self._source, 0, 0
        while True:
            chunk = self._source.read(self._size)
            if not chunk:
                self._finished = True
                if self._binary:
                    try:
                        text = self._decoder.decode(b"", final=True)
                    except UnicodeDecodeError as exc:
                        raise PGNError(str(exc)) from exc
                    if text:
                        start = self._char
                        self._char += len(text)
                        return text, start, self._byte - self._pending
                return None
            if self._binary is None:
                self._binary = isinstance(chunk, bytes)
                if self._binary:
                    self._decoder = codecs.getincrementaldecoder("utf-8")()
            if not self._binary:
                start = self._char
                byte_start = self._byte
                self._char += len(chunk)
                self._byte += len(chunk.encode("utf-8"))
                return chunk, start, byte_start
            byte_start = self._byte - self._pending
            self._byte += len(chunk)
            text = self._decoder.decode(chunk, final=False)
            self._pending = len(self._decoder.getstate()[0])
            if not text:
                continue
            start = self._char
            self._char += len(text)
            return text, start, byte_start


class GameStream:
    """Incrementally scan PGN text and produce one GameResult per game.

    The reader keeps one Game instance alive while text is read in chunks.
    Each token is applied once, as soon as it and the lookahead used by the
    Game classes cannot be changed by text still to be read.  The text of a
    game is dropped once that game is yielded.  Comment bodies longer than
    comment_limit are consumed without being retained.

    """

    # Maximum number of characters of a long comment retained in game text.
    comment_limit = 8 * 1024

    def __init__(
        self,
        parser,
        end_tag,
        game_termination,
        other,
        comment,
        bad_comment,
        move_indices=(),
        bad_tag=None,
    ):
        self._parser = parser
        self._rules = parser._rules
        self._game_class = parser._game_class
        self._despatch = parser.despatch_table
        self._error_despatch = parser.error_despatch_table
        self._end_tag = end_tag
        self._game_termination = game_termination
        self._other = other
        self._comment = comment
        self._bad_comment = bad_comment
        self._bad_tag = bad_tag
        self._move_indices = frozenset(move_indices)

        self._reader = None
        self._buf = ""
        self._base_char = 0
        self._base_byte = 0
        self._pos = 0
        self._pos_byte = 0
        self._source_char = 0
        self._source_byte = 0
        self._eof = False

        self._game = None
        self._game_char = 0
        self._game_byte = 0
        self._moves = []
        self._first_error_char = None
        self._first_error_byte = None
        self._notification = None
        self._on_move = None
        self._current_char = 0
        self._current_byte = 0
        self._pending = None
        self._current_match = None

    def results(
        self,
        source,
        size=10000000,
        move_notification=None,
        on_move=None,
    ):
        """Yield a GameResult for each game found in source.

        source - file-like object returning text or UTF-8 bytes, or a string
        size - number of bytes, or characters, read per call
        move_notification - callable invoked once for each confirmed move
        on_move - alternative name for move_notification

        """
        if on_move is not None and move_notification is None:
            move_notification = on_move
        self._notification = move_notification
        self._on_move = on_move
        self._reader = _ChunkReader(source, size)
        try:
            self._new_game(0, 0)
            while True:
                if self._pending is not None:
                    result = self._stream_comment()
                    if result is not None:
                        yield result
                    continue
                match = self._next_match()
                if match is None:
                    break
                if match is _PendingComment:
                    continue
                if (
                    match.lastindex == self._bad_comment
                    and match.group(0).startswith("{")
                ):
                    self._begin_comment(match)
                    continue
                if (
                    not self._eof
                    and match.lastindex == self._comment
                    and match.end() - match.start() > self.comment_limit
                ):
                    self._begin_comment(match)
                    continue
                result = self._apply(match)
                if result is not None:
                    yield result
            result = self._finish_game()
            if result is not None:
                yield result
        finally:
            self._reader.close()

    # Input and buffer.

    def _read_more(self):
        """Append the next chunk to the buffer; return False at end."""
        chunk = self._reader.read()
        if chunk is None:
            self._eof = True
            return False
        text, char_start, byte_start = chunk
        if not self._buf:
            self._base_char = char_start
            self._base_byte = byte_start
            self._pos_byte = byte_start
            self._pos = 0
            self._source_byte = byte_start
        text_bytes = len(text.encode("utf-8"))
        self._buf += text
        self._source_char = char_start + len(text)
        self._source_byte += text_bytes
        return True

    def _advance_to(self, position):
        """Record progress through the retained game buffer."""
        if position <= self._pos:
            return
        consumed = self._buf[self._pos : position]
        self._pos_byte += len(consumed.encode("utf-8"))
        self._pos = position
        del consumed

    def _trim_buffer(self, position, byte_length=None):
        """Drop buffer text before position and adjust absolute offsets."""
        if position <= 0:
            return
        removed = self._buf[:position]
        if byte_length is None:
            byte_length = len(removed.encode("utf-8"))
        self._buf = self._buf[position:]
        self._pos -= position
        self._pos_byte = self._base_byte + byte_length
        self._base_char += position
        self._base_byte += byte_length
        del removed

    def _next_match(self):
        """Return the next match which cannot be changed by later input."""
        while True:
            if self._pos >= len(self._buf):
                if self._eof:
                    return None
                self._read_more()
                continue
            if not self._eof:
                if self._pending is None:
                    open_brace = self._buf.find("{", self._pos)
                    if (
                        open_brace >= 0
                        and self._buf.find("}", open_brace) < 0
                        and self._brace_is_comment_start(open_brace)
                    ):
                        match = self._rules.search(
                            self._buf, self._pos, open_brace
                        )
                        if match is None or match.start() >= open_brace:
                            self._begin_comment_at(open_brace)
                            return _PendingComment
            match = self._rules.search(
                self._buf, self._pos, self._scan_stop()
            )
            if match is None:
                if self._eof:
                    self._advance_to(len(self._buf))
                    return None
                open_brace = self._buf.find("{", self._pos)
                if open_brace >= 0:
                    self._begin_comment_at(open_brace)
                    return _PendingComment
                self._read_more()
                continue
            if (
                match.lastindex == self._comment
                and match.end() - match.start() > self.comment_limit
            ):
                return match
            if not self._eof and not self._match_is_safe(match):
                self._read_more()
                continue
            if (
                not self._eof
                and len(self._buf) - match.end() < 10
            ):
                self._read_more()
                continue
            return match

    def _scan_stop(self):
        """Return the end position for the next regex search.

        The search stops at the next '{' because comment contents are not
        tokenized.  This prevents the regex from scanning a long comment body
        on every chunk.

        """
        stop = self._buf.find("{", self._pos)
        if stop < 0:
            return len(self._buf)
        return stop + 1 if stop > self._pos else self._pos + 1

    def _brace_is_comment_start(self, position):
        """Return True if the brace at position can start a comment.

        A '{' inside an unterminated tag value is part of the tag.

        """
        tag_open = self._buf.rfind("[", 0, position)
        tag_close = self._buf.rfind("]", 0, position)
        if tag_open <= tag_close:
            return True
        return self._buf.find('"', tag_open, position) < 0

    def _bad_tag_can_grow(self, match):
        """Return True while the bad tag could absorb a later tag pair.

        A bad tag match may extend to the whole remaining input if a later
        complete tag pair is present.  Invariance with a single-buffer read
        therefore requires waiting for more input whenever another '[' may
        introduce a tag.

        """
        return "[" in self._buf[match.end() :]

    def _match_is_safe(self, match):
        """Return True if later input cannot change the meaning of match.

        A token is unsafe while later input could still change how it is
        tokenized.  This applies to an ordinary text token containing an
        unmatched opener, and to a bad tag which could absorb a later tag
        pair.  Ordinary tokens only need the fixed lookahead used by Game
        classes.

        """
        if match.lastindex == self._bad_tag and self._bad_tag_can_grow(match):
            return False
        if match.lastindex == self._other:
            text = match.group(0)
            for opener, closer in (
                ("[", "]"),
                ("{", "}"),
                ("<", ">"),
            ):
                if text.rfind(opener) > text.rfind(closer):
                    return False
            if text.endswith("\032") or text.endswith("%"):
                return False
            if text.endswith("\n%"):
                return False
            if ";" in text and not text.endswith("\n"):
                return False
        return True

    # Offsets.

    def _byte_offset(self, position):
        """Return the absolute byte offset for a buffer position."""
        if position <= self._pos:
            return self._base_byte + len(
                self._buf[:position].encode("utf-8")
            )
        return self._pos_byte + len(
            self._buf[self._pos : position].encode("utf-8")
        )

    def _token_offsets(self, match):
        """Return character and byte offsets for the match."""
        start = match.start()
        end = match.end()
        byte_start = self._byte_offset(start)
        byte_end = byte_start + len(self._buf[start:end].encode("utf-8"))
        return (
            self._base_char + start,
            self._base_char + end,
            byte_start,
            byte_end,
        )

    # Token application.

    def _apply(self, match):
        """Apply a token and return a GameResult when a game is complete."""
        char_start, char_end, byte_start, byte_end = self._token_offsets(
            match
        )
        self._current_char = char_start
        self._current_byte = byte_start
        self._current_match = match

        game = self._game
        result = None
        lastindex = match.lastindex
        previous_state = game.state
        previous_text = len(game.pgn_text)
        previous_errors = len(getattr(game, "_error_list", ()))

        if game.state is not None:
            if lastindex == self._end_tag and not self._is_unterminated(game):
                game.game_offset = char_start
                result = self._close_game(char_start, byte_start, False)
                self._new_game(char_start, byte_start)
                game = self._game
                previous_state = None
                previous_text = 0
                previous_errors = 0
                self._despatch[lastindex](game, match)
            elif lastindex == self._game_termination:
                self._error_despatch[lastindex](game, match)
                if self._rav_depth(game) > 1:
                    game.set_game_error()
                game.game_offset = char_end
                result = self._close_game(char_end, byte_end, False)
                self._new_game(char_end, byte_end)
            else:
                self._error_despatch[lastindex](game, match)
        elif lastindex == self._other:
            self._despatch[lastindex](game, match)
        elif lastindex == self._game_termination:
            self._despatch[lastindex](game, match)
            if self._rav_depth(game) > 1:
                game.set_game_error()
            game.game_offset = char_end
            result = self._close_game(char_end, byte_end, False)
            self._new_game(char_end, byte_end)
        else:
            self._despatch[lastindex](game, match)
            if (
                lastindex in self._move_indices
                and len(game.pgn_text) > previous_text
            ):
                self._notify_move(game, game.pgn_text[-1])

        if result is None:
            errors = getattr(game, "_error_list", ())
            if self._first_error_char is None and (
                len(errors) > previous_errors
                or (previous_state is None and game.state is not None)
            ):
                self._first_error_char = (char_start, char_end)
                self._first_error_byte = (byte_start, byte_end)

        self._advance_to(match.end())
        return result

    @staticmethod
    def _rav_depth(game):
        depth = getattr(game, "len_ravstack", None)
        return depth() if depth is not None else 0

    def _is_unterminated(self, game):
        """Return True if the first error token is a comment or reserved."""
        state = game.state
        text = game.pgn_text
        if not text or not isinstance(state, int) or state >= len(text):
            return False
        return bool(text[state]) and text[state][0] in "<{"

    # Comment streaming.

    def _begin_comment_at(self, position):
        """Start streaming a comment whose text starts at position."""
        char_start = self._base_char + position
        byte_start = self._byte_offset(position)
        self._pending = {
            "parts": [],
            "kept": 0,
            "truncated": False,
            "limit": self.comment_limit,
            "char": char_start,
            "byte": byte_start,
        }
        consumed = self._buf[self._pos : position + 1]
        byte_length = len(consumed.encode("utf-8"))
        self._pos_byte += byte_length
        self._pos = position + 1
        self._current_char = char_start
        self._current_byte = byte_start
        self._trim_buffer(position + 1, self._pos_byte - self._base_byte)

    def _begin_comment(self, match):
        """Start reading an unterminated or oversized comment."""
        self._begin_comment_at(match.start())

    def _stream_comment(self):
        """Consume buffered text for the pending comment."""
        if self._pending is None:
            return None
        pending = self._pending
        buf = self._buf
        close = buf.find("}", self._pos)
        if close < 0:
            consumed = self._buf[self._pos :]
            self._keep_comment(consumed)
            byte_length = len(consumed.encode("utf-8"))
            self._advance_to(len(buf))
            self._trim_buffer(len(self._buf), byte_length)
            if self._eof:
                self._pending = None
                token = self._comment_text(pending, False)
                return self._apply_synthetic(token, self._bad_comment, False)
            self._read_more()
            return None
        self._keep_comment(buf[self._pos : close])
        pending["char_end"] = self._base_char + close + 1
        pending["byte_end"] = self._byte_offset(close + 1)
        self._pending = None
        token = self._comment_text(pending, True)
        self._advance_to(close + 1)
        return self._apply_synthetic(token, self._comment, True)

    def _keep_comment(self, text):
        """Keep up to comment_limit characters of the pending comment."""
        pending = self._pending
        if pending["truncated"]:
            return
        room = self.comment_limit - pending["kept"]
        if len(text) > room:
            pending["parts"].append(text[:room])
            pending["kept"] += max(room, 0)
            pending["truncated"] = True
        else:
            pending["parts"].append(text)
            pending["kept"] += len(text)

    @staticmethod
    def _comment_text(pending, closed):
        """Return the stored text for the pending comment."""
        if pending["truncated"]:
            return "{" + "".join(pending["parts"])[: pending["limit"]] + "...}"
        text = "{" + "".join(pending["parts"])
        return text + "}" if closed else text

    def _apply_synthetic(self, token, index, valid):
        """Apply a synthetic comment token."""
        match = _SyntheticMatch(token, index)
        game = self._game
        previous_state = game.state
        previous_text = len(game.pgn_text)
        previous_errors = len(getattr(game, "_error_list", ()))
        if game.state is not None:
            self._error_despatch[index](game, match)
        else:
            self._despatch[index](game, match)
        if self._first_error_char is None and (
            len(getattr(game, "_error_list", ())) > previous_errors
            or (previous_state is None and game.state is not None)
        ):
            self._first_error_char = (
                self._current_char,
                self._current_char + len(token),
            )
            self._first_error_byte = (
                self._current_byte,
                self._current_byte + len(token.encode("utf-8")),
            )
        del previous_text, valid
        return None

    # Game lifecycle.

    def _new_game(self, char_start, byte_start):
        """Start a new game at the given source position."""
        self._game = self._game_class()
        self._game_char = char_start
        self._game_byte = byte_start
        self._moves = []
        self._first_error_char = None
        self._first_error_byte = None
        self._current_match = None

    def _notify_move(self, game, text):
        """Create a GameMove and notify the registered callbacks."""
        match = self._current_match
        raw = ""
        try:
            raw = match.group(0)
        except (AttributeError, IndexError, TypeError):
            raw = ""
        leading = len(raw) - len(raw.lstrip())
        char_start = self._current_char + leading
        byte_start = self._current_byte
        if leading:
            byte_start += len(raw[:leading].encode("utf-8"))
        char_end = char_start + len(text)
        byte_end = byte_start + len(text.encode("utf-8"))
        move = GameMove(
            game,
            text,
            char_start,
            char_end,
            byte_start,
            byte_end,
            self._rav_depth(game),
            len(self._moves),
        )
        self._moves.append(move)
        if self._notification is not None:
            self._notification(move)
        if self._on_move is not None:
            self._on_move(move)

    def _close_game(self, char_end, byte_end, at_eof):
        """Finish the current game and return its GameResult."""
        game = self._game
        if at_eof and not game.pgn_text:
            return None
        if at_eof:
            game.set_game_error()
            game.game_offset = char_end
        if game.state is None:
            self._first_error_char = None
            self._first_error_byte = None
        game._stream_char_range = (self._game_char, char_end)
        game._stream_byte_range = (self._game_byte, byte_end)
        game._stream_moves = self._moves
        game._stream_first_error_char_range = self._first_error_char
        game._stream_first_error_byte_range = self._first_error_byte
        game.char_range = game._stream_char_range
        game.byte_range = game._stream_byte_range
        game.game_char_range = game._stream_char_range
        game.game_byte_range = game._stream_byte_range
        game.raw_range = game._stream_char_range
        game.source_range = game._stream_char_range
        game.first_error_char = (
            None
            if self._first_error_char is None
            else self._first_error_char[0]
        )
        game.first_error_byte = (
            None
            if self._first_error_byte is None
            else self._first_error_byte[0]
        )
        game.moves = self._moves
        game.move_events = self._moves
        return GameResult(game, self._moves, [])

    def _finish_game(self):
        """Finish the final game, if any, at end of input."""
        if self._game is None:
            return None
        return self._close_game(
            self._source_char,
            self._source_byte,
            True,
        )
