"""
    LaTeX Proofreading Maps
    ~~~~~~~~~~~~~~~~~~~~~~~

    Proofreading support for audited LaTeX titles.  The module reuses the
    exact lexer state machine and the exact translation table of the
    codec: it never reimplements decoding and it never executes LaTeX
    commands.  It only records, for every published unicode fragment,
    which complete raw marker produced it, and which raw material was
    consumed without producing a character.

    .. autoclass:: SourceSpan
       :members:

    .. autoclass:: PublishedChar
       :members:

    .. autoclass:: SilentSpan
       :members:

    .. autoclass:: Evidence
       :members:

    .. autoclass:: LatexProofMap
       :members:

    .. autoclass:: LatexProofReader
       :members:
"""

from dataclasses import dataclass
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

from latexcodec import lexer
from latexcodec.codec import (
    LatexIncrementalDecoder,
    UnicodeLatexIncrementalDecoder,
    _LATEX_UNICODE_TABLE,
)


@dataclass(frozen=True)
class SourceSpan:
    """A raw slice of the audited source.

    Only the slice is retained, never the full title, so the same span
    can be referenced by several audit windows without copying the
    title around.
    """

    start: int
    end: int
    text: str


@dataclass(frozen=True)
class PublishedChar:
    """One fragment of published unicode output.

    A fragment may consist of several codepoints (for example a
    translation can emit more than one character).
    """

    index: int
    text: str
    source: Tuple[SourceSpan, ...]
    markers: Tuple[lexer.Token, ...]
    kind: str
    detail: str = ""


@dataclass(frozen=True)
class SilentSpan:
    """Raw material that was consumed but produced no output."""

    span: SourceSpan
    reason: str


@dataclass(frozen=True)
class Evidence:
    """Proofreading evidence for one raw :class:`SourceSpan`."""

    span: SourceSpan
    published: Tuple[PublishedChar, ...] = ()
    silent: Optional[SilentSpan] = None


_SILENT_REASONS = {
    "comment": "comment removed by the lexer",
    "space": "space consumed as terminator after a control token",
    "newline": "line break consumed without generating output",
    "unknown": "unknown token produced no output",
}


def _silent_reason(token: lexer.Token) -> str:
    return _SILENT_REASONS.get(token.name, "token produced no output")


class _LocatedLexer(LatexIncrementalDecoder):
    """Production lexer fed one precomputed raw token at a time.

    The lexer state machine is inherited unchanged: feeding a raw
    token yields zero tokens if the material is dropped (comments,
    eaten spaces, collapsed newlines) or one token otherwise,
    including synthetic paragraph, space and replacement tokens.
    """

    def __init__(self, errors: str) -> None:
        super().__init__(errors=errors)

    def get_raw_tokens(
        self, chars: str, final: bool = False
    ) -> Iterator[lexer.Token]:
        yield from self.flush_raw_tokens()


class LatexProofMap:
    """Bidirectional proofreading map for one LaTeX source string.

    Offsets are character offsets of the string that is fed to the
    lexer; for plain ascii sources these coincide with byte offsets.

    The map is built from the production lexer and the production
    translation table, so the recorded unicode always equals the
    ordinary decoder output.
    """

    def __init__(self, source: str, errors: str = "strict") -> None:
        if not isinstance(source, str):
            raise TypeError(
                "expected str source, got {0} instead".format(
                    source.__class__.__name__
                )
            )
        self.source: str = source
        self.errors: str = errors
        self._spans: Dict[Tuple[int, int], SourceSpan] = {}
        self._published: List[PublishedChar] = []
        self._evidence: Dict[Tuple[int, int], Evidence] = {}
        self._silent: List[SilentSpan] = []
        self._proc_decoder = LatexIncrementalDecoder(self.errors)
        self._build()
        self.unicode: str = "".join(item.text for item in self._published)

    # -- construction -----------------------------------------------------

    def _span(self, start: int, end: int) -> SourceSpan:
        key = (start, end)
        span = self._spans.get(key)
        if span is None:
            span = SourceSpan(start, end, self.source[start:end])
            self._spans[key] = span
        return span

    def _collect_located_tokens(
        self,
    ) -> List[Tuple[lexer.Token, Tuple[SourceSpan, ...]]]:
        """Pair every processed token with its raw source span(s).

        Each raw token is pushed through the production state machine
        in source order.  A raw token that yields nothing is recorded
        as silent material; synthetic tokens (paragraph, space,
        replacement) keep the raw token that generated them.
        """
        raw_lexer = LatexIncrementalDecoder(self.errors)
        located_lexer = _LocatedLexer(self.errors)
        located: List[Tuple[lexer.Token, Tuple[SourceSpan, ...]]] = []
        pos = -len(raw_lexer.raw_buffer.text)
        for raw_token in raw_lexer.get_raw_tokens(self.source, final=True):
            pos += len(raw_token.text)
            start, end = pos - len(raw_token.text), pos
            span = self._span(start, end)
            located_lexer.raw_buffer = raw_token
            produced = list(located_lexer.get_tokens("", final=False))
            if not produced:
                self._silent.append(
                    SilentSpan(span, _silent_reason(raw_token))
                )
            else:
                for processed_token in produced:
                    located.append((processed_token, (span,)))
        return located

    def _record_evidence(
        self, spans: Sequence[SourceSpan], published: PublishedChar
    ) -> None:
        for span in spans:
            key = (span.start, span.end)
            evidence = self._evidence.get(key)
            if evidence is None:
                evidence = Evidence(span)
                self._evidence[key] = evidence
            object.__setattr__(
                evidence,
                "published",
                evidence.published + (published,),
            )

    def _emit(
        self,
        text: str,
        spans: Sequence[SourceSpan],
        markers: Sequence[lexer.Token],
        kind: str,
        detail: str = "",
    ) -> int:
        index = sum(len(item.text) for item in self._published)
        published = PublishedChar(
            index=index,
            text=text,
            source=tuple(spans),
            markers=tuple(markers),
            kind=kind,
            detail=detail,
        )
        self._published.append(published)
        self._record_evidence(spans, published)
        return index + len(text)

    def _emit_literal(
        self, entry: Tuple[lexer.Token, Tuple[SourceSpan, ...]]
    ) -> None:
        token, spans = entry
        detail = ""
        if token.name == "control_word":
            detail = "literal command; trailing separator added"
        self._emit(
            self._proc_decoder.decode_token(token),
            spans,
            (token,),
            "literal",
            detail,
        )

    def _build(self) -> None:
        table = _LATEX_UNICODE_TABLE
        located = self._collect_located_tokens()
        token_buffer: List[Tuple[lexer.Token, Tuple[SourceSpan, ...]]] = []
        for entry in located:
            token_buffer.append(entry)
            for length in range(len(token_buffer), 0, -1):
                last_tokens = tuple(
                    token for token, _ in token_buffer[-length:]
                )
                unicode_text = table.unicode_map.get(last_tokens)
                if unicode_text is None:
                    continue
                for prefix in token_buffer[:-length]:
                    self._emit_literal(prefix)
                matched = token_buffer[-length:]
                spans = tuple(
                    span
                    for _, entry_spans in matched
                    for span in entry_spans
                )
                self._emit(
                    unicode_text,
                    spans,
                    last_tokens,
                    "translation",
                    "table translation of {0!r}".format(
                        "".join(token.text for token in last_tokens)
                    ),
                )
                token_buffer = []
                break
            while len(token_buffer) >= table.max_length:
                self._emit_literal(token_buffer.pop(0))
        for entry in token_buffer:
            self._emit_literal(entry)
        for silent in self._silent:
            self._evidence.setdefault(
                (silent.span.start, silent.span.end),
                Evidence(silent.span, silent=silent),
            )

    # -- lookup entries ---------------------------------------------------

    @property
    def published_chars(self) -> Tuple[PublishedChar, ...]:
        """All published unicode fragments, in output order."""
        return tuple(self._published)

    @property
    def silent_spans(self) -> Tuple[SilentSpan, ...]:
        """Raw material that was consumed without producing output."""
        return tuple(self._silent)

    @property
    def source_spans(self) -> Tuple[SourceSpan, ...]:
        """All lexed raw spans, in source order."""
        return tuple(self._spans[key] for key in sorted(self._spans))

    def published_at(self, index: int) -> PublishedChar:
        """Return the :class:`PublishedChar` containing output *index*."""
        for published in self._published:
            if published.index <= index < published.index + len(
                published.text
            ):
                return published
        raise KeyError("no published character at index {0}".format(index))

    def source_for_published(self, index: int) -> Tuple[SourceSpan, ...]:
        """Return the raw spans that generated the output at *index*."""
        return self.published_at(index).source

    def evidence_for_span(self, start: int, end: int) -> Evidence:
        """Return proofreading evidence for one lexed raw span.

        The range must correspond exactly to a span produced by the
        raw lexer.
        """
        try:
            return self._evidence[(start, end)]
        except KeyError:
            raise KeyError(
                "no lexed source span at [{0}, {1})".format(start, end)
            )

    def evidence_for_window(
        self, start: int, end: int
    ) -> Tuple[Evidence, ...]:
        """Return evidence for every lexed span inside a raw window.

        Spans are interned: overlapping windows share the same
        :class:`SourceSpan` objects and the title is never copied.
        """
        return tuple(
            self._evidence[key]
            for key in sorted(self._evidence)
            if start <= key[0] and key[1] <= end
        )

    def find_published(
        self, text: str, start: int = 0
    ) -> Tuple[int, Tuple[SourceSpan, ...]]:
        """Find *text* in the published output and return its index and
        source spans."""
        index = self.unicode.find(text, start)
        if index < 0:
            raise KeyError("no published text {0!r}".format(text))
        return index, self.source_for_published(index)


class LatexProofReader:
    """Incremental reader for sources delivered in arbitrary small chunks.

    The chunks are fed through the production str-level decoder, so
    chunk boundaries (including a cut inside a command or between an
    accent and its argument) never change the unicode output or the
    proofreading evidence.
    """

    def __init__(self, errors: str = "strict") -> None:
        self.errors = errors
        self._decoder = UnicodeLatexIncrementalDecoder(errors=errors)
        self._parts: List[str] = []
        self._fragments: List[str] = []

    def feed(self, chunk: str, final: bool = False) -> str:
        """Feed one import block; return the unicode it emits."""
        if not isinstance(chunk, str):
            raise TypeError(
                "expected str chunk, got {0} instead".format(
                    chunk.__class__.__name__
                )
            )
        self._parts.append(chunk)
        fragment = self._decoder.decode(chunk, final)
        self._fragments.append(fragment)
        return fragment

    def build(self) -> LatexProofMap:
        """Build the proof map from everything fed so far."""
        source = "".join(self._parts)
        proof_map = LatexProofMap(source, errors=self.errors)
        streamed = "".join(self._fragments)
        if streamed != proof_map.unicode:
            raise AssertionError(
                "streamed decode {0!r} does not match whole decode "
                "{1!r}".format(streamed, proof_map.unicode)
            )
        return proof_map

    @classmethod
    def from_chunks(
        cls, chunks: Sequence[str], errors: str = "strict"
    ) -> LatexProofMap:
        """Convenience constructor feeding *chunks*, the last one final."""
        reader = cls(errors=errors)
        chunks = list(chunks)
        for position, chunk in enumerate(chunks):
            reader.feed(chunk, final=position == len(chunks) - 1)
        return reader.build()
