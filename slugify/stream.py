"""Incremental modern-mode slugify over chunked UTF-8 input.

`SlugStream` accepts the title in arbitrary byte (or str) chunks and commits
each output character as soon as no later input can change it. Concatenating
every committed piece, including the pieces returned by `finish()`, yields
exactly `slugify(text, algorithm='modern', allow_unicode=True, ...)` for the
whole input. Only undecided fragments are buffered; committed characters are
never retained, and each `SlugPiece` maps its output span back to the byte
offsets of the original UTF-8 source that produced it.
"""
from __future__ import annotations

import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from html.entities import name2codepoint
from typing import Any

from .slugify import DEFAULT_SEPARATOR, WORD_JOINERS, ReplacementStage, _is_combining_mark

__all__ = ['SlugStream', 'SlugPiece', 'stream_slugify']

# A pipeline item: text plus the half-open source byte span that produced it.
_Atom = tuple[str, int, int]

_HEX_LETTERS = frozenset('abcdefABCDEF')


def _chars(atoms: Iterable[_Atom]) -> Iterable[_Atom]:
    """Split multi-character atoms; split characters share the atom's span."""
    for text, start, end in atoms:
        if len(text) == 1:
            yield (text, start, end)
        else:
            for char in text:
                yield (char, start, end)


def _utf8_scan(buf: bytes, final: bool) -> tuple[list[tuple[str, int, int]], int]:
    """Decode a maximal prefix of buf exactly like bytes.decode('utf-8', 'ignore').

    Returns (atoms with buffer-relative byte spans, consumed length). An
    incomplete trailing sequence is left unconsumed unless final is set, in
    which case it is ignored like the tail of a one-shot decode.
    """
    atoms: list[tuple[str, int, int]] = []
    index = 0
    size = len(buf)
    while index < size:
        lead = buf[index]
        if lead < 0x80:
            atoms.append((chr(lead), index, index + 1))
            index += 1
            continue
        if 0xC2 <= lead <= 0xDF:
            need, first = 2, (0x80, 0xBF)
        elif lead == 0xE0:
            need, first = 3, (0xA0, 0xBF)
        elif 0xE1 <= lead <= 0xEC or 0xEE <= lead <= 0xEF:
            need, first = 3, (0x80, 0xBF)
        elif lead == 0xED:
            need, first = 3, (0x80, 0x9F)
        elif lead == 0xF0:
            need, first = 4, (0x90, 0xBF)
        elif 0xF1 <= lead <= 0xF3:
            need, first = 4, (0x80, 0xBF)
        elif lead == 0xF4:
            need, first = 4, (0x80, 0x8F)
        else:
            index += 1  # Invalid lead byte: ignored.
            continue
        valid = 1
        while valid < need and index + valid < size:
            low, high = first if valid == 1 else (0x80, 0xBF)
            if not low <= buf[index + valid] <= high:
                break
            valid += 1
        if valid == need:
            atoms.append((buf[index:index + need].decode('utf-8'), index, index + need))
            index += need
        elif index + valid >= size and not final:
            break  # Incomplete sequence: wait for more bytes.
        else:
            # Invalid continuation (or a truncated sequence at the end of
            # input): skip the maximal valid subpart, like CPython.
            index += valid
    return atoms, index


class _Utf8Decoder:
    """Incremental UTF-8 decoder; bad bytes are skipped, never emitted."""

    def __init__(self) -> None:
        self._pending = bytearray()

    def feed(self, data: bytes, offset: int, final: bool = False) -> tuple[list[_Atom], int]:
        buf = bytes(self._pending) + data
        scanned, consumed = _utf8_scan(buf, final)
        self._pending = bytearray() if final else bytearray(buf[consumed:])
        atoms = [(char, offset + start, offset + end) for char, start, end in scanned]
        return atoms, offset + (len(buf) if final else consumed)

    def _pending_count(self) -> int:
        return len(self._pending)


class _LiteralReplace:
    """Streaming equivalent of text.replace(old, new) for one literal rule."""

    def __init__(self, old: str, new: str) -> None:
        self._old = old
        self._new = new
        self._buf: list[_Atom] = []
        self._last_end = 0

    def feed(self, atoms: Iterable[_Atom]) -> list[_Atom]:
        if not self._old:
            out: list[_Atom] = []
            for char, start, end in _chars(atoms):
                out.append((self._new, start, start))
                out.append((char, start, end))
                self._last_end = end
            return out
        self._buf.extend(_chars(atoms))
        if self._buf:
            self._last_end = self._buf[-1][2]
        return self._drain(final=False)

    def flush(self) -> list[_Atom]:
        if not self._old:
            return [(self._new, self._last_end, self._last_end)]
        return self._drain(final=True)

    def _drain(self, final: bool) -> list[_Atom]:
        old, new = self._old, self._new
        out: list[_Atom] = []
        buf = self._buf
        while buf:
            text = ''.join(char for char, _, _ in buf)
            index = text.find(old)
            if index >= 0:
                out.extend(buf[:index])
                out.append((new, buf[index][1], buf[index + len(old) - 1][2]))
                del buf[:index + len(old)]
                continue
            keep = 0 if final else len(old) - 1
            safe = max(0, len(buf) - keep)
            out.extend(buf[:safe])
            del buf[:safe]
            break
        return out

    def _pending_count(self) -> int:
        return len(self._buf)


_ENTITY_PREFIXES: frozenset[str] | None = None


def _entity_prefixes() -> frozenset[str]:
    global _ENTITY_PREFIXES
    if _ENTITY_PREFIXES is None:
        prefixes: set[str] = {''}  # A lone '&' may still grow into an entity.
        for name in name2codepoint:
            for cut in range(1, len(name) + 1):
                prefixes.add(name[:cut])
        _ENTITY_PREFIXES = frozenset(prefixes)
    return _ENTITY_PREFIXES


class _NamedEntities:
    """Streaming CHAR_ENTITY_PATTERN substitution."""

    def __init__(self) -> None:
        self._buf: list[_Atom] = []

    def feed(self, atoms: Iterable[_Atom]) -> list[_Atom]:
        self._buf.extend(_chars(atoms))
        return self._drain(final=False)

    def flush(self) -> list[_Atom]:
        return self._drain(final=True)

    def _drain(self, final: bool) -> list[_Atom]:
        out: list[_Atom] = []
        buf = self._buf
        while buf:
            if buf[0][0] != '&':
                out.append(buf.pop(0))
                continue
            text = ''.join(char for char, _, _ in buf)
            semi = text.find(';')
            if semi >= 0:
                name = text[1:semi]
                if name in name2codepoint:
                    out.append((chr(name2codepoint[name]), buf[0][1], buf[semi][2]))
                    del buf[:semi + 1]
                    continue
            elif text[1:] in _entity_prefixes() and not final:
                break  # Could still grow into a full entity.
            # Not (or no longer) an entity: the '&' is ordinary text; rescan
            # the remainder, which may itself start an entity.
            out.append(buf.pop(0))
        return out

    def _pending_count(self) -> int:
        return len(self._buf)


class _NumericEntities:
    """Streaming DECIMAL_PATTERN / MODERN_HEX_PATTERN substitution."""

    def __init__(self, base: int) -> None:
        self._base = base
        self._buf: list[_Atom] = []

    def feed(self, atoms: Iterable[_Atom]) -> list[_Atom]:
        self._buf.extend(_chars(atoms))
        return self._drain(final=False)

    def flush(self) -> list[_Atom]:
        return self._drain(final=True)

    def _prefix_ok(self, text: str) -> bool:
        # text starts with '&' and has no ';' yet.
        body = text[1:]
        if not body:
            return True
        if not body.startswith('#'):
            return False
        digits = body[1:]
        if self._base == 16:
            if digits[:1] in ('x', 'X'):
                digits = digits[1:]
            elif digits:
                return False
            return all(char.isdecimal() or char in _HEX_LETTERS for char in digits)
        return all(char.isdecimal() for char in digits)

    def _match(self, text: str) -> str | None:
        # text looks like '&...;'; mirror _numeric_reference error handling.
        body = text[1:-1]
        if not body.startswith('#'):
            return None
        digits = body[1:]
        if self._base == 16:
            if not digits or digits[0] not in 'xX':
                return None
            digits = digits[1:]
            if not digits or not all(char.isdecimal() or char in _HEX_LETTERS for char in digits):
                return None
        elif not digits or not all(char.isdecimal() for char in digits):
            return None
        try:
            value = int(digits, self._base)
            if 0xD800 <= value <= 0xDFFF:
                return None
            return chr(value)
        except (ValueError, OverflowError):
            return None

    def _drain(self, final: bool) -> list[_Atom]:
        out: list[_Atom] = []
        buf = self._buf
        while buf:
            if buf[0][0] != '&':
                out.append(buf.pop(0))
                continue
            text = ''.join(char for char, _, _ in buf)
            semi = text.find(';')
            if semi >= 0:
                decoded = self._match(text[:semi + 1])
                if decoded is not None:
                    out.append((decoded, buf[0][1], buf[semi][2]))
                    del buf[:semi + 1]
                    continue
            elif self._prefix_ok(text) and not final:
                break  # Could still grow into a full reference.
            out.append(buf.pop(0))
        return out

    def _pending_count(self) -> int:
        return len(self._buf)


class _QuoteToDash:
    """Streaming QUOTE_PATTERN -> DEFAULT_SEPARATOR substitution."""

    def __init__(self) -> None:
        self._run: list[_Atom] = []

    def feed(self, atoms: Iterable[_Atom]) -> list[_Atom]:
        out: list[_Atom] = []
        for char, start, end in _chars(atoms):
            if char == "'":
                self._run.append((char, start, end))
                continue
            if self._run:
                out.append((DEFAULT_SEPARATOR, self._run[0][1], self._run[-1][2]))
                self._run.clear()
            out.append((char, start, end))
        return out

    def flush(self) -> list[_Atom]:
        if not self._run:
            return []
        atom = (DEFAULT_SEPARATOR, self._run[0][1], self._run[-1][2])
        self._run.clear()
        return [atom]

    def _pending_count(self) -> int:
        return len(self._run)


class _Normalize:
    """Incremental NFKC: hold only the trailing cluster that may still compose."""

    def __init__(self) -> None:
        self._cluster: list[_Atom] = []

    def feed(self, atoms: Iterable[_Atom]) -> list[_Atom]:
        out: list[_Atom] = []
        for char, start, end in _chars(atoms):
            if not self._cluster:
                self._cluster.append((char, start, end))
                continue
            if unicodedata.combining(char):
                self._cluster.append((char, start, end))
                continue
            last = self._cluster[-1][0]
            if unicodedata.normalize('NFKC', last + char) == (
                    unicodedata.normalize('NFKC', last) + unicodedata.normalize('NFKC', char)):
                out.append(self._emit())
            self._cluster.append((char, start, end))
        return out

    def flush(self) -> list[_Atom]:
        if not self._cluster:
            return []
        return [self._emit()]

    def _emit(self) -> _Atom:
        text = unicodedata.normalize('NFKC', ''.join(char for char, _, _ in self._cluster))
        atom = (text, self._cluster[0][1], self._cluster[-1][2])
        self._cluster.clear()
        return atom

    def _pending_count(self) -> int:
        return len(self._cluster)


# Character roles for the only context-sensitive mapping in str.lower()
# (final sigma): 0 = neither, 1 = case-ignorable, 2 = cased.
_ROLE_CACHE: dict[str, int] = {}


def _sigma_role(char: str) -> int:
    """Classify a character exactly as CPython's final-sigma handling does."""
    try:
        return _ROLE_CACHE[char]
    except KeyError:
        pass
    if ('AΣ' + char + 'Σ').lower()[1] == 'ς':
        role = 0
    elif ('AΣ' + char).lower()[1] == 'ς':
        role = 1
    else:
        role = 2
    _ROLE_CACHE[char] = role
    return role


class _Lower:
    """Streaming str.lower(); a capital sigma is held until its word ends."""

    def __init__(self) -> None:
        self._sigma: _Atom | None = None
        self._sigma_before_cased = False
        self._ignorable: list[_Atom] = []
        self._before_cased = False

    def feed(self, atoms: Iterable[_Atom]) -> list[_Atom]:
        out: list[_Atom] = []
        for char, start, end in _chars(atoms):
            if self._sigma is not None:
                role = _sigma_role(char)
                if role == 1:
                    self._ignorable.append((char, start, end))
                    continue
                out.extend(self._resolve_sigma(followed_by_cased=role == 2))
            if char == 'Σ':
                self._sigma = (char, start, end)
                self._sigma_before_cased = self._before_cased
                self._before_cased = True  # Sigma itself is cased.
                continue
            role = _sigma_role(char)
            if role == 2:
                self._before_cased = True
            elif role == 0:
                self._before_cased = False
            out.append((char.lower(), start, end))
        return out

    def flush(self) -> list[_Atom]:
        if self._sigma is None:
            return []
        return self._resolve_sigma(followed_by_cased=False)

    def _resolve_sigma(self, followed_by_cased: bool) -> list[_Atom]:
        assert self._sigma is not None
        sigma, self._sigma = self._sigma, None
        ignorables, self._ignorable = self._ignorable, []
        final = self._sigma_before_cased and not followed_by_cased
        out = [('ς' if final else 'σ', sigma[1], sigma[2])]
        out.extend((char.lower(), start, end) for char, start, end in ignorables)
        return out

    def _pending_count(self) -> int:
        return (1 if self._sigma is not None else 0) + len(self._ignorable)


class _Dequote:
    """Streaming QUOTE_PATTERN -> '' substitution."""

    def feed(self, atoms: Iterable[_Atom]) -> list[_Atom]:
        return [(text, start, end) for text, start, end in
                ((text.replace("'", ''), start, end) for text, start, end in atoms) if text]

    def flush(self) -> list[_Atom]:
        return []

    def _pending_count(self) -> int:
        return 0


class _Numbers:
    """Streaming NUMBERS_PATTERN: drop a comma only between two digits."""

    def __init__(self) -> None:
        self._previous = ''
        self._comma: _Atom | None = None

    def feed(self, atoms: Iterable[_Atom]) -> list[_Atom]:
        out: list[_Atom] = []
        for char, start, end in _chars(atoms):
            if self._comma is not None:
                if not char.isdecimal():
                    out.append(self._comma)
                self._comma = None
            if char == ',' and self._previous.isdecimal():
                self._comma = (char, start, end)
            else:
                out.append((char, start, end))
            self._previous = char
        return out

    def flush(self) -> list[_Atom]:
        comma, self._comma = self._comma, None
        return [comma] if comma is not None else []

    def _pending_count(self) -> int:
        return 1 if self._comma is not None else 0


class _Filter:
    """Streaming _replace_disallowed_unicode (one character of lookahead)."""

    def __init__(self) -> None:
        self._in_word = False
        self._held: _Atom | None = None

    def feed(self, atoms: Iterable[_Atom]) -> list[_Atom]:
        out: list[_Atom] = []
        for atom in _chars(atoms):
            if self._held is None:
                self._held = atom
                continue
            out.append(self._decide(self._held, atom[0]))
            self._held = atom
        return out

    def flush(self) -> list[_Atom]:
        if self._held is None:
            return []
        atom, self._held = self._held, None
        return [self._decide(atom, None)]

    def _decide(self, atom: _Atom, following: str | None) -> _Atom:
        char, start, end = atom
        if char.isalnum():
            self._in_word = True
            return atom
        if self._in_word and _is_combining_mark(char):
            return atom
        if self._in_word and char in WORD_JOINERS and following is not None and (
                following.isalnum() or _is_combining_mark(following)):
            return atom
        self._in_word = False
        return (DEFAULT_SEPARATOR, start, end)

    def _pending_count(self) -> int:
        return 1 if self._held is not None else 0


class _DashCollapse:
    """Streaming DUPLICATE_DASH_PATTERN collapse plus leading/trailing strip."""

    def __init__(self) -> None:
        self._started = False
        self._run: list[_Atom] = []

    def feed(self, atoms: Iterable[_Atom]) -> list[_Atom]:
        out: list[_Atom] = []
        for char, start, end in _chars(atoms):
            if char == DEFAULT_SEPARATOR:
                self._run.append((char, start, end))
                continue
            if self._run:
                if self._started:
                    out.append((DEFAULT_SEPARATOR, self._run[0][1], self._run[-1][2]))
                self._run.clear()
            self._started = True
            out.append((char, start, end))
        return out

    def flush(self) -> list[_Atom]:
        self._run.clear()  # A trailing dash run is stripped, never emitted.
        return []

    def _pending_count(self) -> int:
        return len(self._run)


# A completed word token: (dashes before it, dash span, retained chars, true length).
_Token = tuple[int, tuple[int, int] | None, list[_Atom], int]
# A committed unit before output positions are assigned: (text, source start, end).
_Unit = tuple[str, int, int]


class _HardCut:
    """Streaming equivalent of the _modern_truncate hard-cut loop."""

    def __init__(self, max_length: int, separator: str) -> None:
        self._max_length = max_length
        self._separator = separator
        self._length = 0
        self.done = False

    def token(self, token: _Token) -> list[_Unit]:
        if self.done:
            return []
        dashes, dash_span, word, word_length = token
        delimiter = self._separator * dashes
        remaining = self._max_length - self._length - len(delimiter)
        if remaining <= 0:
            self.done = True
            return []
        take = min(word_length, remaining)
        # A cut must not leave an invisible joiner dangling at the end.
        text = ''.join(char for char, _, _ in word[:take]).rstrip(''.join(WORD_JOINERS))
        start = dash_span[0] if dashes and self._separator and dash_span else word[0][1]
        unit = (delimiter + text, start, word[take - 1][2])
        self._length += len(delimiter) + take
        if word_length > remaining:
            self.done = True
        return [unit]

    def _pending_count(self) -> int:
        return 0


class _WordBoundary:
    """Streaming equivalent of the _modern_truncate whole-word loop."""

    def __init__(self, max_length: int, separator: str, save_order: bool) -> None:
        self._max_length = max_length
        self._separator = separator
        self._save_order = save_order
        self._length = 0
        self._first = True
        self.kept = False
        self._stopped = False

    def token(self, token: _Token) -> list[_Unit]:
        if self._stopped:
            return []
        dashes, dash_span, word, word_length = token
        delimiter = self._separator * dashes if (self.kept or self._first) else ''
        self._first = False
        next_length = self._length + len(delimiter) + word_length
        if next_length <= self._max_length:
            start = dash_span[0] if dashes and self._separator and dash_span else word[0][1]
            unit = (delimiter + ''.join(char for char, _, _ in word), start, word[-1][2])
            self._length = next_length
            self.kept = True
            return [unit]
        if self._save_order:
            self._stopped = True
        return []

    def _pending_count(self) -> int:
        return 0


class _Committer:
    """Final stage: emit only output that no later input can change.

    With max_length <= 0 every filtered character is final on arrival. With a
    positive max_length the one-shot algorithm chooses between the plain
    dash-to-separator mapping (whole text fits) and token selection (text
    exceeds the budget); that choice is certain only once the running emitted
    length exceeds the budget, so tokens are buffered (bounded by max_length
    non-dash characters) until then.
    """

    def __init__(self, max_length: int, word_boundary: bool, separator: str, save_order: bool) -> None:
        self._max_length = max_length
        self._word_boundary = word_boundary
        self._separator = separator
        self._save_order = save_order
        self._output = 0
        self._literal: list[_Atom] = []
        self._confirmed = False
        self._budget = 0
        self._tokens: list[_Token] = []
        self._dash_count = 0
        self._dash_span: tuple[int, int] | None = None
        self._word: list[_Atom] = []
        self._word_length = 0
        self._hard: _HardCut | None = None
        self._words: _WordBoundary | None = None
        self._fallback: list[_Unit] = []

    def _piece(self, text: str, start: int, end: int) -> SlugPiece | None:
        if not text:
            return None
        piece = SlugPiece(text, self._output, start, end)
        self._output += len(text)
        return piece

    def feed(self, atoms: Iterable[_Atom]) -> list[SlugPiece]:
        if self._max_length <= 0:
            return self._feed_unlimited(atoms)
        out: list[SlugPiece | None] = []
        for char, start, end in _chars(atoms):
            if char == DEFAULT_SEPARATOR:
                out.extend(self._end_word())
                self._dash_count += 1
                self._dash_span = (start, end) if self._dash_span is None else (self._dash_span[0], end)
            else:
                if len(self._word) <= self._max_length:
                    self._word.append((char, start, end))
                self._word_length += 1
        return [piece for piece in out if piece is not None]

    def flush(self) -> list[SlugPiece]:
        if self._max_length <= 0:
            return [piece for piece in self._flush_literal() if piece is not None]
        out: list[SlugPiece | None] = list(self._end_word())
        if not self._confirmed:
            self._budget += self._dash_count * len(self._separator)
            if self._budget <= self._max_length:
                return [piece for piece in self._emit_fitting() if piece is not None]
            self._confirmed = True
            self._activate()
            tokens, self._tokens = self._tokens, []
            for token in tokens:
                out.extend(self._process(token))
        # Trailing dashes are empty tokens: the token loops never see them.
        if self._words is not None and not self._words.kept:
            for text, start, end in self._fallback:
                out.append(self._piece(text, start, end))
            self._fallback = []
        return [piece for piece in out if piece is not None]

    def _feed_unlimited(self, atoms: Iterable[_Atom]) -> list[SlugPiece]:
        out: list[SlugPiece | None] = []
        for char, start, end in _chars(atoms):
            if char == DEFAULT_SEPARATOR:
                out.extend(self._flush_literal())
                out.append(self._piece(self._separator, start, end))
            else:
                self._literal.append((char, start, end))
        # Nothing is undecided here: commit the literal run right away.
        out.extend(self._flush_literal())
        return [piece for piece in out if piece is not None]

    def _flush_literal(self) -> list[SlugPiece | None]:
        if not self._literal:
            return []
        text = ''.join(char for char, _, _ in self._literal)
        piece = self._piece(text, self._literal[0][1], self._literal[-1][2])
        self._literal.clear()
        return [piece]

    def _end_word(self) -> list[SlugPiece]:
        if self._word_length == 0:
            return []
        token = (self._dash_count, self._dash_span, self._word, self._word_length)
        self._dash_count = 0
        self._dash_span = None
        self._word = []
        self._word_length = 0
        return self._token(token)

    def _token(self, token: _Token) -> list[SlugPiece]:
        dashes, _, _, word_length = token
        if not self._confirmed:
            self._budget += word_length + dashes * len(self._separator)
            if self._budget <= self._max_length:
                self._tokens.append(token)
                return []
            self._confirmed = True
            self._activate()
            tokens, self._tokens = self._tokens, []
            out: list[SlugPiece] = []
            for pending in tokens:
                out.extend(self._process(pending))
            out.extend(self._process(token))
            return out
        return self._process(token)

    def _activate(self) -> None:
        self._hard = _HardCut(self._max_length, self._separator)
        if self._word_boundary:
            self._words = _WordBoundary(self._max_length, self._separator, self._save_order)

    def _process(self, token: _Token) -> list[SlugPiece]:
        out: list[SlugPiece | None] = []
        if self._words is not None:
            out.extend(self._piece(*unit) for unit in self._words.token(token))
            if self._words.kept:
                self._fallback.clear()
            else:
                assert self._hard is not None
                self._fallback.extend(self._hard.token(token))
        else:
            assert self._hard is not None
            out.extend(self._piece(*unit) for unit in self._hard.token(token))
        return [piece for piece in out if piece is not None]

    def _emit_fitting(self) -> list[SlugPiece | None]:
        # The whole text fits the budget: plain dash-to-separator mapping.
        out: list[SlugPiece | None] = []
        for dashes, dash_span, word, _ in self._tokens:
            if dashes and self._separator and dash_span:
                out.append(self._piece(self._separator * dashes, dash_span[0], dash_span[1]))
            out.append(self._piece(''.join(char for char, _, _ in word), word[0][1], word[-1][2]))
        if self._dash_count and self._separator and self._dash_span:
            out.append(self._piece(self._separator * self._dash_count,
                                   self._dash_span[0], self._dash_span[1]))
        return out

    def _pending_count(self) -> int:
        return (len(self._literal) + len(self._word)
                + sum(len(token[2]) for token in self._tokens)
                + sum(len(text) for text, _, _ in self._fallback))


@dataclass(frozen=True)
class SlugPiece:
    """Committed slug text plus its output and source byte spans.

    `text` is final: no later input can change or retract it. `output_start`
    is the offset of `text` in the full slug. `[source_start, source_end)`
    are the byte offsets of the original UTF-8 source that produced `text`;
    source bytes that were dropped (invalid UTF-8, stripped separators,
    truncated-away characters) appear in no piece.
    """

    text: str
    output_start: int
    source_start: int
    source_end: int

    @property
    def output_end(self) -> int:
        return self.output_start + len(self.text)


class SlugStream:
    """Push-style modern slugify over chunked UTF-8 input.

    Feed str or UTF-8 bytes chunks with `feed()` and close with `finish()`;
    both return the newly committed `SlugPiece`s. The concatenation of every
    piece's text, in order, equals `slugify(text, algorithm='modern',
    allow_unicode=True, ...)` with the same options. Supported options are
    the modern entity flags, lowercase, separator and truncation controls,
    and finite literal replacement rules (`replacement_stage` selects the
    pass, as in modern mode). Invalid UTF-8 bytes are ignored exactly like
    the one-shot bytes decoding.
    """

    def __init__(
        self,
        *,
        entities: bool = True,
        decimal: bool = True,
        hexadecimal: bool = True,
        max_length: int = 0,
        word_boundary: bool = False,
        separator: str = DEFAULT_SEPARATOR,
        save_order: bool = False,
        lowercase: bool = True,
        replacements: Iterable[Iterable[str]] = (),
        replacement_stage: ReplacementStage = 'both',
    ) -> None:
        if isinstance(max_length, bool) or not isinstance(max_length, int):
            raise TypeError(f"max_length must be an int, not {type(max_length).__name__}")
        if not isinstance(separator, str):
            raise TypeError(f"separator must be str, not {type(separator).__name__}")
        if replacement_stage not in ('both', 'pre', 'post'):
            raise ValueError("replacement_stage must be 'both', 'pre' or 'post'")
        rules = tuple((old, new) for old, new in replacements) if replacements else ()
        for old, new in rules:
            if not isinstance(old, str) or not isinstance(new, str):
                raise TypeError('replacement rules must be pairs of str')

        stages: list[_Stage] = []
        if rules and replacement_stage in ('both', 'pre'):
            stages.extend(_LiteralReplace(old, new) for old, new in rules)
        if entities:
            stages.append(_NamedEntities())
        if decimal:
            stages.append(_NumericEntities(10))
        if hexadecimal:
            stages.append(_NumericEntities(16))
        stages.append(_QuoteToDash())
        stages.append(_Normalize())
        if lowercase:
            stages.append(_Lower())
        stages.append(_Dequote())
        stages.append(_Numbers())
        stages.append(_Filter())
        stages.append(_DashCollapse())
        if rules and replacement_stage in ('both', 'post'):
            stages.extend(_LiteralReplace(old, new) for old, new in rules)
        self._stages = stages
        self._committer = _Committer(max_length, word_boundary, separator, save_order)
        self._decoder = _Utf8Decoder()
        self._position = 0
        self._finished = False

    def feed(self, data: str | bytes | bytearray) -> list[SlugPiece]:
        """Consume one chunk and return the newly committed pieces, if any."""
        if self._finished:
            raise ValueError('cannot feed after finish()')
        if isinstance(data, str):
            atoms = []
            for char in data:
                end = self._position + len(char.encode('utf-8', 'surrogatepass'))
                atoms.append((char, self._position, end))
                self._position = end
        elif isinstance(data, (bytes, bytearray)):
            atoms, self._position = self._decoder.feed(bytes(data), self._position)
        else:
            raise TypeError(f'data must be str, bytes or bytearray, not {type(data).__name__}')
        return self._pump(atoms, final=False)

    def finish(self) -> list[SlugPiece]:
        """Flush all pending fragments and return the final pieces."""
        if self._finished:
            return []
        self._finished = True
        atoms, self._position = self._decoder.feed(b'', self._position, final=True)
        return self._pump(atoms, final=True)

    @property
    def source_position(self) -> int:
        """Source bytes consumed so far, including ignored invalid bytes."""
        return self._position

    @property
    def pending(self) -> int:
        """Characters/bytes currently held as undecided fragments."""
        total = self._decoder._pending_count()
        for stage in self._stages:
            total += stage._pending_count()
        return total + self._committer._pending_count()

    def _pump(self, atoms: list[_Atom], final: bool) -> list[SlugPiece]:
        for stage in self._stages:
            atoms = stage.feed(atoms)
        pieces = list(self._committer.feed(atoms))
        if final:
            for index, stage in enumerate(self._stages):
                extra = stage.flush()
                for downstream in self._stages[index + 1:]:
                    extra = downstream.feed(extra)
                pieces.extend(self._committer.feed(extra))
            pieces.extend(self._committer.flush())
        return pieces


# Structural type for the pipeline stages above.
_Stage = (
    _LiteralReplace | _NamedEntities | _NumericEntities | _QuoteToDash | _Normalize
    | _Lower | _Dequote | _Numbers | _Filter | _DashCollapse
)


def stream_slugify(chunks: Iterable[str | bytes | bytearray], **options: Any) -> str:
    """One-call helper: slug the chunk iterable with a `SlugStream`."""
    stream = SlugStream(**options)
    parts: list[str] = []
    for chunk in chunks:
        parts.extend(piece.text for piece in stream.feed(chunk))
    parts.extend(piece.text for piece in stream.finish())
    return ''.join(parts)
