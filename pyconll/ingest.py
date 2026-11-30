"""
Create verifiable ingestion records from parsed CoNLL-U sentences.

The regular pyconll readers return annotation data as it appears in the token columns. They do not
claim that concatenating token forms reconstructs the sentence text, because multiword tokens,
empty nodes, and surface contractions make that assumption false. This module adds an opt-in layer
on top of a parsed :class:`pyconll.conllu.Sentence` which anchors token annotations to ranges in the
original ``# text`` value.

The alignment is deliberately conservative:

* Text is always taken from the sentence's ``text`` metadata verbatim. It is never rebuilt from
  token forms.
* Multiword token ranges are aligned once, and every ordinary word id covered by the range shares
  that same span instead of delivering the same bytes again.
* Empty nodes have no surface span. Their record keeps the annotation identity only.
* An annotation which cannot be aligned produces a conflict record at a byte range in the original
  text. No token form is invented or inserted into the text.

All positions in the public records are half-open ranges. Character positions index the original
``str`` value, while byte positions index its UTF-8 encoding, which is the representation used by
search frontends.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from typing import Callable, Iterable, Iterator, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from pyconll.conllu import Sentence, Token


WORD = "word"
MULTIWORD = "multiword"
EMPTY_NODE = "empty_node"

UNMATCHED_TOKEN = "unmatched_token"
UNEXPECTED_TEXT = "unexpected_text"
UNAVAILABLE_FORM = "unavailable_form"
MISSING_TEXT = "missing_text"
INVALID_TOKEN_ID = "invalid_token_id"

__all__ = [
    "AlignmentConflict",
    "Conflict",
    "EMPTY_NODE",
    "IngestRecord",
    "INVALID_TOKEN_ID",
    "MISSING_TEXT",
    "MULTIWORD",
    "SearchIndex",
    "SearchMatch",
    "SentenceAlignment",
    "SentenceIngest",
    "SentenceRecord",
    "Span",
    "SurfaceSpan",
    "TokenSpan",
    "TokenRecord",
    "UNAVAILABLE_FORM",
    "UNEXPECTED_TEXT",
    "UNMATCHED_TOKEN",
    "WORD",
    "align_corpus",
    "align_sentence",
    "build_record",
    "build_records",
    "build_sentence",
    "from_sentence",
    "ingest",
    "ingest_corpus",
    "ingest_sentence",
    "iter_ingest",
    "record_corpus",
    "record_sentence",
    "sentence_record",
]


@dataclass(frozen=True, slots=True)
class SurfaceSpan:
    """
    A range in the original sentence text.

    ``char_start`` and ``char_end`` are half-open offsets into the original ``str``. ``byte_start``
    and ``byte_end`` are the equivalent half-open offsets into the UTF-8 encoding of that same
    string. ``text`` is the exact original substring, including combining marks and any unusual
    whitespace which belongs to the span.
    """

    char_start: int
    char_end: int
    byte_start: int
    byte_end: int
    text: str

    @property
    def start(self) -> int:
        """The starting character offset, as an alias for ``char_start``."""
        return self.char_start

    @property
    def end(self) -> int:
        """The ending character offset, as an alias for ``char_end``."""
        return self.char_end

    @property
    def start_byte(self) -> int:
        """The starting UTF-8 byte offset, as an alias for ``byte_start``."""
        return self.byte_start

    @property
    def end_byte(self) -> int:
        """The ending UTF-8 byte offset, as an alias for ``byte_end``."""
        return self.byte_end

    @property
    def byte_range(self) -> tuple[int, int]:
        """The half-open UTF-8 byte range."""
        return (self.byte_start, self.byte_end)

    @property
    def utf8_range(self) -> tuple[int, int]:
        """An alias for :attr:`byte_range`."""
        return self.byte_range

    @property
    def byte_span(self) -> tuple[int, int]:
        """An alias for :attr:`byte_range`."""
        return self.byte_range

    @property
    def start_char(self) -> int:
        """An alias for :attr:`char_start`."""
        return self.char_start

    @property
    def end_char(self) -> int:
        """An alias for :attr:`char_end`."""
        return self.char_end

    @property
    def bytes(self) -> bytes:
        """The exact original UTF-8 bytes of the span."""
        return self.text.encode("utf-8")

    @property
    def char_range(self) -> tuple[int, int]:
        """The half-open character range."""
        return (self.char_start, self.char_end)

    def __len__(self) -> int:
        """The length of the span in UTF-8 bytes."""
        return self.byte_end - self.byte_start

    def slice_bytes(self, source: bytes) -> bytes:
        """
        Slice a byte string with this span.

        Args:
            source: The UTF-8 byte string to slice.

        Returns:
            The bytes in this range.
        """
        return source[self.byte_start : self.byte_end]

    def as_dict(self) -> dict[str, object]:
        """Return a JSON-friendly representation of the span."""
        return {
            "char_start": self.char_start,
            "char_end": self.char_end,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "text": self.text,
        }


@dataclass(frozen=True, slots=True)
class TokenRecord:
    """
    The ingestion record for one CoNLL-U token line.

    A record is identified by ``token_id``, the exact token column id such as ``"8"``, ``"8-9"``,
    or ``"8.1"``. ``word_ids`` contains the ordinary integer word ids covered by the record. A
    multiword record covers all ids in its range. A word record covers its own id. An empty node
    has no ordinary word ids because it is not a surface word.

    For a word covered by a multiword token, ``span`` points at the same surface range as the
    multiword record and ``surface_owner`` names the multiword token id. This makes the
    co-reference explicit without duplicating the bytes in :attr:`SentenceIngest.surface_spans`.

    ``annotation`` is the original parsed token object, so a reviewer can look up all of the
    untouched annotation columns for an ordinary word number. It is kept out of the dataclass
    representation and comparison, which deal with the ingestion-level identity only.
    """

    token_id: str
    kind: str
    form: Optional[str]
    span: Optional[SurfaceSpan]
    word_ids: tuple[int, ...] = ()
    surface_owner: Optional[str] = None
    annotation: Optional["Token"] = field(default=None, repr=False, compare=False)

    @property
    def id(self) -> str:
        """The token id, as an alias for ``token_id``."""
        return self.token_id

    @property
    def is_word(self) -> bool:
        """Whether this record is an ordinary surface word."""
        return self.kind == WORD

    @property
    def is_multiword(self) -> bool:
        """Whether this record is a multiword token line."""
        return self.kind == MULTIWORD

    @property
    def is_empty_node(self) -> bool:
        """Whether this record is an empty node."""
        return self.kind == EMPTY_NODE

    @property
    def has_surface(self) -> bool:
        """Whether this record has an aligned surface span."""
        return self.span is not None

    @property
    def surface(self) -> Optional[SurfaceSpan]:
        """The aligned surface span, as an alias for ``span``."""
        return self.span

    @property
    def surface_text(self) -> Optional[str]:
        """The exact original text for this record, or None when there is no surface."""
        return self.span.text if self.span is not None else None

    @property
    def text(self) -> Optional[str]:
        """The original surface text, as an alias for ``surface_text``."""
        return self.surface_text

    @property
    def word_id(self) -> Optional[int]:
        """The ordinary word id for a plain word record, or None for other records."""
        if self.kind != WORD:
            return None

        try:
            return int(self.token_id)
        except ValueError:
            return None

    @property
    def ordinary_ids(self) -> tuple[int, ...]:
        """The ordinary word ids covered by this record."""
        return self.word_ids

    @property
    def start_byte(self) -> Optional[int]:
        """The starting byte offset of the surface span, if present."""
        return self.span.byte_start if self.span is not None else None

    @property
    def end_byte(self) -> Optional[int]:
        """The ending byte offset of the surface span, if present."""
        return self.span.byte_end if self.span is not None else None

    @property
    def surface_range(self) -> Optional[SurfaceSpan]:
        """The surface span, as an alias for ``span``."""
        return self.span

    @property
    def bytes(self) -> Optional[bytes]:
        """The exact original UTF-8 bytes for this record, if it has a surface span."""
        return self.span.text.encode("utf-8") if self.span is not None else None

    @property
    def surface_bytes(self) -> Optional[bytes]:
        """An alias for :attr:`bytes`."""
        return self.bytes

    @property
    def byte_span(self) -> Optional[tuple[int, int]]:
        """An alias for :attr:`byte_range`."""
        return self.byte_range

    @property
    def char_start(self) -> Optional[int]:
        """The starting character offset of the surface span, if present."""
        return self.span.char_start if self.span is not None else None

    @property
    def char_end(self) -> Optional[int]:
        """The ending character offset of the surface span, if present."""
        return self.span.char_end if self.span is not None else None

    @property
    def byte_range(self) -> Optional[tuple[int, int]]:
        """The half-open UTF-8 byte range of the surface span, if present."""
        return self.span.byte_range if self.span is not None else None

    @property
    def char_range(self) -> Optional[tuple[int, int]]:
        """The half-open character range of the surface span, if present."""
        return self.span.char_range if self.span is not None else None

    @property
    def lemma(self) -> Optional[str]:
        """The original lemma annotation, if available."""
        return self.annotation.lemma if self.annotation is not None else None

    @property
    def upos(self) -> Optional[str]:
        """The original UPOS annotation, if available."""
        return self.annotation.upos if self.annotation is not None else None

    @property
    def xpos(self) -> Optional[str]:
        """The original XPOS annotation, if available."""
        return self.annotation.xpos if self.annotation is not None else None

    @property
    def feats(self) -> Optional[dict[str, set[str]]]:
        """The original morphological features, if available."""
        return self.annotation.feats if self.annotation is not None else None

    @property
    def head(self) -> Optional[str]:
        """The original head annotation, if available."""
        return self.annotation.head if self.annotation is not None else None

    @property
    def deprel(self) -> Optional[str]:
        """The original dependency relation, if available."""
        return self.annotation.deprel if self.annotation is not None else None

    @property
    def deps(self) -> Optional[dict[str, tuple[str, ...]]]:
        """The original enhanced dependencies, if available."""
        return self.annotation.deps if self.annotation is not None else None

    @property
    def misc(self) -> Optional[dict[str, Optional[set[str]]]]:
        """The original miscellaneous annotations, if available."""
        return self.annotation.misc if self.annotation is not None else None

    def annotation_dict(self) -> Optional[dict[str, object]]:
        """Return the original token columns in a JSON-friendly form, if available."""
        token = self.annotation
        if token is None:
            return None

        return {
            "id": token.id,
            "form": token.form,
            "lemma": token.lemma,
            "upos": token.upos,
            "xpos": token.xpos,
            "feats": {key: sorted(value) for key, value in token.feats.items()},
            "head": token.head,
            "deprel": token.deprel,
            "deps": {key: list(value) for key, value in token.deps.items()},
            "misc": {
                key: (sorted(value) if value is not None else None)
                for key, value in token.misc.items()
            },
        }

    def as_dict(self) -> dict[str, object]:
        """Return a JSON-friendly representation of the record."""
        return {
            "token_id": self.token_id,
            "kind": self.kind,
            "form": self.form,
            "word_ids": list(self.word_ids),
            "surface_owner": self.surface_owner,
            "span": self.span.as_dict() if self.span is not None else None,
            "annotation": self.annotation_dict(),
        }


@dataclass(frozen=True, slots=True)
class Conflict:
    """
    A place where the comment text and the token annotations cannot be reconciled.

    The conflict keeps the original fragment and its byte range. A zero-length range marks an
    annotation which was expected at that position but whose surface text was absent. The original
    sentence text is never modified to resolve the conflict.
    """

    kind: str
    message: str
    span: Optional[SurfaceSpan] = None
    token_id: Optional[str] = None
    expected: Optional[str] = None

    @property
    def text(self) -> Optional[str]:
        """The original conflicting text, if the conflict has a text range."""
        return self.span.text if self.span is not None else None

    @property
    def byte_start(self) -> Optional[int]:
        """The starting byte offset of the conflict, if present."""
        return self.span.byte_start if self.span is not None else None

    @property
    def byte_end(self) -> Optional[int]:
        """The ending byte offset of the conflict, if present."""
        return self.span.byte_end if self.span is not None else None

    @property
    def byte_range(self) -> Optional[tuple[int, int]]:
        """The half-open UTF-8 byte range of the conflict, if present."""
        return self.span.byte_range if self.span is not None else None

    def as_dict(self) -> dict[str, object]:
        """Return a JSON-friendly representation of the conflict."""
        return {
            "kind": self.kind,
            "message": self.message,
            "token_id": self.token_id,
            "expected": self.expected,
            "span": self.span.as_dict() if self.span is not None else None,
        }


@dataclass(frozen=True, slots=True)
class SearchMatch:
    """
    A normalized search hit mapped back to the original sentence bytes.

    ``start`` and ``end`` are half-open offsets in :attr:`SearchIndex.normalized_text`. They can
    differ in width from the original span when normalization composes or reorders characters.
    Always use :attr:`span` (or :meth:`byte_range`) for original bytes rather than reusing the
    normalized offsets against the original text.
    """

    query: str
    normalized_start: int
    normalized_end: int
    span: SurfaceSpan

    @property
    def start(self) -> int:
        """The starting offset in the normalized search text."""
        return self.normalized_start

    @property
    def end(self) -> int:
        """The ending offset in the normalized search text."""
        return self.normalized_end

    @property
    def byte_range(self) -> tuple[int, int]:
        """The half-open UTF-8 byte range in the original text."""
        return self.span.byte_range

    def as_dict(self) -> dict[str, object]:
        """Return a JSON-friendly representation of the match."""
        return {
            "query": self.query,
            "normalized_start": self.normalized_start,
            "normalized_end": self.normalized_end,
            "span": self.span.as_dict(),
        }


class SearchIndex:
    """
    A normalized view of the original sentence text with an exact offset mapping.

    The normalized form is produced with Unicode NFC normalization by default. Boundary mapping is
    cluster aware: searching for a composed character maps back to the complete original cluster,
    including its combining marks, rather than slicing at the same numeric offset in the original
    string.
    """

    def __init__(
        self,
        source_text: str,
        normalizer: str | Callable[[str], str] = "NFC",
    ) -> None:
        """
        Create a search index for the given original text.

        Args:
            source_text: The exact original sentence text.
            normalizer: A Unicode normalization form name, or a callable taking and returning a
                string. The default is ``"NFC"``.
        """
        self.source_text = source_text
        if callable(normalizer):
            self.normalizer = normalizer
            self.normalization_form: Optional[str] = None
        else:
            self.normalization_form = normalizer
            self.normalizer = lambda value: unicodedata.normalize(normalizer, value)

        self.normalized_text = self.normalizer(source_text)
        self._start_chars, self._end_chars = self._build_cluster_boundaries(source_text)
        self._byte_offsets: tuple[int, ...] = self._build_byte_offsets(source_text)

    @staticmethod
    def _build_byte_offsets(source_text: str) -> tuple[int, ...]:
        offsets = [0]
        total = 0
        for ch in source_text:
            total += len(ch.encode("utf-8"))
            offsets.append(total)
        return tuple(offsets)

    def _build_cluster_boundaries(
        self, source_text: str
    ) -> tuple[tuple[int, ...], tuple[int, ...]]:
        """
        Build per-normalized-character start and end offsets in the original text.

        ``start_chars[i]`` is the first original character contributing to normalized character
        ``i``. ``end_chars[i]`` is the original character after the last one contributing to it.
        Prefix lengths are used directly so that composition across base characters, such as Hangul
        jamo, composes correctly as well as combining marks.
        """
        normalized_len = len(self.normalized_text)
        common_lengths = []
        for boundary in range(len(source_text) + 1):
            prefix = self.normalizer(source_text[:boundary])
            common = 0
            limit = min(len(prefix), normalized_len)
            while common < limit and prefix[common] == self.normalized_text[common]:
                common += 1
            common_lengths.append(common)

        starts: list[int] = []
        ends: list[int] = []
        for offset in range(normalized_len):
            start = next(
                (boundary for boundary, common in enumerate(common_lengths) if common > offset - 1),
                0,
            )
            end = next(
                (boundary for boundary, common in enumerate(common_lengths) if common > offset),
                len(source_text),
            )
            starts.append(start)
            ends.append(end)

        return (tuple(starts), tuple(ends))

    def __len__(self) -> int:
        """The length of the normalized search text."""
        return len(self.normalized_text)

    def original_char_start(self, normalized_offset: int) -> int:
        """
        Map a normalized character start offset to an original character offset.

        Args:
            normalized_offset: A character index in the normalized text.

        Returns:
            The first original character of the normalization cluster.

        Raises:
            IndexError: If the offset is outside the normalized text.
        """
        if normalized_offset < 0 or normalized_offset >= len(self.normalized_text):
            raise IndexError("Normalized offset is outside the search text.")
        return self._start_chars[normalized_offset]

    def original_char_end(self, normalized_offset: int) -> int:
        """
        Map a normalized character end offset to an original character offset.

        Args:
            normalized_offset: A character index in the normalized text.

        Returns:
            The original character after the normalization cluster.

        Raises:
            IndexError: If the offset is outside the normalized text.
        """
        if normalized_offset < 0 or normalized_offset >= len(self.normalized_text):
            raise IndexError("Normalized offset is outside the search text.")
        return self._end_chars[normalized_offset]

    def original_byte_boundary(self, normalized_offset: int) -> int:
        """
        Map a normalized character start offset to an original UTF-8 byte offset.

        Args:
            normalized_offset: A character index in the normalized text.

        Returns:
            The UTF-8 byte offset of the first original character of the cluster.
        """
        return self._byte_offsets[self.original_char_start(normalized_offset)]

    def span(self, normalized_start: int, normalized_end: int) -> SurfaceSpan:
        """
        Map a half-open normalized range to the exact original text range.

        Args:
            normalized_start: The inclusive start offset in the normalized text.
            normalized_end: The exclusive end offset in the normalized text.

        Returns:
            The original span.

        Raises:
            ValueError: If the range is invalid.
        """
        if (
            normalized_start < 0
            or normalized_end < normalized_start
            or normalized_end > len(self.normalized_text)
        ):
            raise ValueError("Invalid normalized range.")

        if normalized_start == normalized_end:
            char_start = (
                self.original_char_end(normalized_start - 1) if normalized_start > 0 else 0
            )
            char_end = char_start
        else:
            char_start = self.original_char_start(normalized_start)
            char_end = self.original_char_end(normalized_end - 1)

        return SurfaceSpan(
            char_start=char_start,
            char_end=char_end,
            byte_start=self._byte_offsets[char_start],
            byte_end=self._byte_offsets[char_end],
            text=self.source_text[char_start:char_end],
        )

    def original(self, normalized_start: int, normalized_end: int) -> SurfaceSpan:
        """An alias for :meth:`span`."""
        return self.span(normalized_start, normalized_end)

    def normalized_span(self, start: int, end: int) -> SurfaceSpan:
        """An alias for :meth:`span` using normalized offsets."""
        return self.span(start, end)

    def byte_range(self, normalized_start: int, normalized_end: int) -> tuple[int, int]:
        """
        Map a normalized range to a half-open UTF-8 byte range in the original text.

        Args:
            normalized_start: The inclusive start offset in the normalized text.
            normalized_end: The exclusive end offset in the normalized text.

        Returns:
            The original UTF-8 byte range.
        """
        span = self.span(normalized_start, normalized_end)
        return span.byte_range

    def find(self, query: str, start: int = 0) -> Optional[SearchMatch]:
        """
        Find the first occurrence of a query in the normalized text.

        Args:
            query: The query string. It is normalized with the same normalizer as the source.
            start: The normalized offset from which to begin searching.

        Returns:
            The first match, or None if there is no match.
        """
        normalized_query = self.normalizer(query)
        if normalized_query == "":
            return None

        found = self.normalized_text.find(normalized_query, start)
        if found < 0:
            return None

        return SearchMatch(
            query=normalized_query,
            normalized_start=found,
            normalized_end=found + len(normalized_query),
            span=self.span(found, found + len(normalized_query)),
        )

    def find_all(self, query: str) -> tuple[SearchMatch, ...]:
        """
        Find non-overlapping occurrences of a query.

        Args:
            query: The query string to normalize and search for.

        Returns:
            All matches in order.
        """
        normalized_query = self.normalizer(query)
        if normalized_query == "":
            return ()

        matches = []
        start = 0
        while True:
            found = self.normalized_text.find(normalized_query, start)
            if found < 0:
                break

            matches.append(
                SearchMatch(
                    query=normalized_query,
                    normalized_start=found,
                    normalized_end=found + len(normalized_query),
                    span=self.span(found, found + len(normalized_query)),
                )
            )
            start = found + len(normalized_query)

        return tuple(matches)


class SentenceIngest:
    """
    A verifiable ingestion record for one parsed sentence.

    The record keeps the original sentence text and the annotations' surface spans. It does not
    change the parsed :class:`~pyconll.conllu.Sentence`, so re-reading existing annotation tables
    works exactly as before and does not require the index.

    Use :meth:`record` for an annotation by its exact CoNLL-U id, :meth:`word_record` for an
    ordinary word number, and :meth:`find` or :attr:`search` for normalized search offsets.
    """

    def __init__(
        self,
        text: Optional[str],
        records: Iterable[TokenRecord],
        conflicts: Iterable[Conflict],
        sent_id: Optional[str] = None,
        normalizer: str | Callable[[str], str] = "NFC",
    ) -> None:
        """
        Create a sentence ingestion record.

        This constructor is mostly useful for tests and for composing records from another source.
        Prefer :func:`ingest_sentence` for ordinary use.
        """
        self.text = text
        self.sent_id = sent_id
        self.records = tuple(records)
        self.conflicts = tuple(conflicts)
        self.search = SearchIndex(text or "", normalizer)
        self._by_token_id: dict[str, list[TokenRecord]] = {}
        self._word_records: dict[int, TokenRecord] = {}
        for record in self.records:
            self._by_token_id.setdefault(record.token_id, []).append(record)
            if record.kind == WORD:
                try:
                    word_id = int(record.token_id)
                except ValueError:
                    continue
                self._word_records.setdefault(word_id, record)

    @property
    def text_bytes(self) -> Optional[bytes]:
        """The exact original sentence text encoded as UTF-8, or None when text is absent."""
        return self.text.encode("utf-8") if self.text is not None else None

    @property
    def original_bytes(self) -> Optional[bytes]:
        """An alias for :attr:`text_bytes`."""
        return self.text_bytes

    @property
    def original_text(self) -> Optional[str]:
        """The exact original sentence text."""
        return self.text

    @property
    def search_text(self) -> str:
        """The normalized text used for retrieval."""
        return self.search.normalized_text

    @property
    def normalized_text(self) -> str:
        """An alias for :attr:`search_text`."""
        return self.search_text

    @property
    def has_conflicts(self) -> bool:
        """Whether any annotation could not be reconciled with the original text."""
        return bool(self.conflicts)

    @property
    def is_consistent(self) -> bool:
        """Whether the text and all surface annotations are fully consistent."""
        return not self.has_conflicts

    def record(self, token_id: str | int) -> TokenRecord:
        """
        Look up the record for an exact token id.

        Args:
            token_id: A CoNLL-U id such as ``"8"``, ``"8-9"``, or ``"8.1"``. An integer is treated
                as the ordinary word id with that value.

        Returns:
            The matching record.

        Raises:
            KeyError: If there is no record with the given id.
        """
        key = str(token_id)
        records = self._by_token_id.get(key)
        if not records:
            raise KeyError(f"No token record with id {key!r}.")
        return records[0]

    def records_for_id(self, token_id: str | int) -> tuple[TokenRecord, ...]:
        """
        Look up every record for an exact token id.

        Args:
            token_id: A CoNLL-U id or ordinary word id.

        Returns:
            All matching records in annotation order.
        """
        return tuple(self._by_token_id.get(str(token_id), ()))

    def word_record(self, word_id: str | int) -> TokenRecord:
        """
        Look up the ordinary word annotation by its word number.

        A word covered by a multiword token still returns its own annotation record; use
        :attr:`TokenRecord.surface_owner` or :meth:`surface_span` to see the shared span.

        Args:
            word_id: The ordinary integer word id.

        Returns:
            The word record.

        Raises:
            KeyError: If the word id is not an ordinary token in this sentence.
        """
        key = int(word_id)
        try:
            return self._word_records[key]
        except KeyError:
            raise KeyError(f"No ordinary word record with id {key}.") from None

    def surface_span(self, token_id: str | int) -> Optional[SurfaceSpan]:
        """
        Look up the surface span for an exact token id or ordinary word id.

        Args:
            token_id: A CoNLL-U id or ordinary word id.

        Returns:
            The shared or direct surface span, or None for empty and unaligned records.
        """
        key = str(token_id)
        if key in self._by_token_id:
            return self.record(key).span

        try:
            return self.word_record(int(token_id)).span
        except (KeyError, ValueError):
            return None

    def records_for_word(self, word_id: str | int) -> tuple[TokenRecord, ...]:
        """
        Get every record whose covered ordinary ids include ``word_id``.

        For a word covered by a multiword token this returns both the multiword record and the word
        annotation record, in annotation order. Both share the same span.

        Args:
            word_id: The ordinary integer word id.

        Returns:
            The covering records.
        """
        key = int(word_id)
        return tuple(record for record in self.records if key in record.word_ids)

    def records_at_byte(self, byte_offset: int) -> tuple[TokenRecord, ...]:
        """
        Get every record whose surface span contains a UTF-8 byte offset.

        The range is half-open, so a boundary offset belongs to the record starting there, not the
        one ending there. Multiword owners and their covered ordinary word records are both
        returned because they intentionally share the same span.

        Args:
            byte_offset: A UTF-8 byte offset into the original text.

        Returns:
            The covering records in annotation order.
        """
        return tuple(
            record
            for record in self.records
            if record.span is not None
            and record.span.byte_start <= byte_offset < record.span.byte_end
        )

    def word_ids_at_byte(self, byte_offset: int) -> tuple[int, ...]:
        """
        Get the actual ordinary word numbers covering a UTF-8 byte offset.

        A contraction has two ordinary ids but a single surface occurrence, so both ids are
        returned for a byte inside that shared span, sorted and without duplicates.

        Args:
            byte_offset: A UTF-8 byte offset into the original text.

        Returns:
            The covered ordinary word ids.
        """
        word_ids = {
            word_id
            for record in self.records_at_byte(byte_offset)
            for word_id in record.word_ids
        }
        return tuple(sorted(word_ids))

    def word_ids_in_span(self, span: SurfaceSpan) -> tuple[int, ...]:
        """
        Get the actual ordinary word numbers assigned to a surface span.

        Spans which only partially overlap ``span`` are not included. Use
        :meth:`word_ids_at_byte` for point lookups.

        Args:
            span: The surface span to look up.

        Returns:
            The ordinary word ids assigned to exactly this byte range.
        """
        word_ids = {
            word_id
            for record in self.records
            if record.span is not None
            and record.span.byte_range == span.byte_range
            for word_id in record.word_ids
        }
        return tuple(sorted(word_ids))

    def words_for_match(self, match: SearchMatch) -> tuple[int, ...]:
        """
        Get the actual ordinary word numbers for a normalized search match.

        Args:
            match: A match returned by :meth:`find` or :meth:`find_all`.

        Returns:
            The ordinary word ids assigned to the match's original span.
        """
        return self.word_ids_in_span(match.span)

    def surface_spans(self) -> tuple[SurfaceSpan, ...]:
        """
        Get each original surface span exactly once.

        Multiword tokens and their covered ordinary words intentionally share spans, so they are
        deduplicated here. Empty nodes and unaligned annotations contribute no span.

        Returns:
            Unique spans in original text order.
        """
        seen: set[tuple[int, int]] = set()
        spans = []
        for record in self.records:
            if record.span is None:
                continue
            key = record.span.byte_range
            if key in seen:
                continue
            seen.add(key)
            spans.append(record.span)

        return tuple(sorted(spans, key=lambda span: (span.byte_start, span.byte_end)))

    def surface_records(self) -> tuple[TokenRecord, ...]:
        """
        Get one record per unique original surface span.

        This is the delivery view for a search index: the shared owners of a multiword span appear
        once, and empty nodes never appear.
        """
        seen: set[tuple[int, int]] = set()
        records = []
        for record in self.records:
            if record.span is None:
                continue
            key = record.span.byte_range
            if key in seen:
                continue
            seen.add(key)
            records.append(record)

        return tuple(
            sorted(records, key=lambda record: record.span.byte_range if record.span else (0, 0))
        )

    def surface_bytes(self) -> tuple[bytes, ...]:
        """
        Get each unique original surface span as bytes exactly once.

        The pieces are not joined: whitespace and unaligned text remain represented by the original
        sentence bytes, not by an invented reconstruction.
        """
        return tuple(span.text.encode("utf-8") for span in self.surface_spans())

    def find(self, query: str, start: int = 0) -> Optional[SearchMatch]:
        """
        Find a query in the normalized search text and map it back to original bytes.

        Args:
            query: The query string.
            start: The normalized offset from which to search.

        Returns:
            The match with the original span, or None.
        """
        return self.search.find(query, start)

    def find_all(self, query: str) -> tuple[SearchMatch, ...]:
        """
        Find all non-overlapping query occurrences in the normalized search text.

        Args:
            query: The query string.

        Returns:
            All matches with original spans.
        """
        return self.search.find_all(query)

    def original_for_normalized(self, start: int, end: int) -> SurfaceSpan:
        """
        Map a normalized range to original bytes.

        This is the direct replacement for slicing the original string with normalized offsets,
        which is incorrect when normalization changes the string length.

        Args:
            start: The inclusive normalized start offset.
            end: The exclusive normalized end offset.

        Returns:
            The exact original span.
        """
        return self.search.span(start, end)

    def word(self, word_id: str | int) -> TokenRecord:
        """An alias for :meth:`word_record`."""
        return self.word_record(word_id)

    def words(self) -> tuple[TokenRecord, ...]:
        """Get the ordinary word annotation records in annotation order."""
        return tuple(record for record in self.records if record.kind == WORD)

    def normalized_to_original(self, start: int, end: int) -> SurfaceSpan:
        """Map normalized offsets to an original span.

        This is an alias for :meth:`original_for_normalized`.
        """
        return self.original_for_normalized(start, end)

    def map_range(self, start: int, end: int) -> SurfaceSpan:
        """An alias for :meth:`original_for_normalized`."""
        return self.original_for_normalized(start, end)

    @property
    def tokens(self) -> tuple[TokenRecord, ...]:
        """The token records in annotation order, as an alias for ``records``."""
        return self.records

    @property
    def annotations(self) -> tuple[TokenRecord, ...]:
        """The token records in annotation order, as an alias for ``records``."""
        return self.records

    @property
    def spans(self) -> tuple[SurfaceSpan, ...]:
        """The unique surface spans, as an alias for :meth:`surface_spans`."""
        return self.surface_spans()

    @property
    def search_index(self) -> SearchIndex:
        """The normalized search index for this sentence."""
        return self.search

    @property
    def text_utf8(self) -> Optional[bytes]:
        """An alias for :attr:`text_bytes`."""
        return self.text_bytes

    def span_for(self, token_id: str | int) -> Optional[SurfaceSpan]:
        """An alias for :meth:`surface_span`."""
        return self.surface_span(token_id)

    def original_span(self, token_id: str | int) -> Optional[SurfaceSpan]:
        """An alias for :meth:`surface_span`."""
        return self.surface_span(token_id)

    def record_for_word(self, word_id: str | int) -> TokenRecord:
        """An alias for :meth:`word_record`."""
        return self.word_record(word_id)

    def lookup_word(self, word_id: str | int) -> TokenRecord:
        """An alias for :meth:`word_record`."""
        return self.word_record(word_id)

    def word_ids_for_span(self, span: SurfaceSpan) -> tuple[int, ...]:
        """An alias for :meth:`word_ids_in_span`."""
        return self.word_ids_in_span(span)

    def records_for_span(self, span: SurfaceSpan) -> tuple[TokenRecord, ...]:
        """Get every record assigned to exactly this original surface span."""
        return tuple(
            record
            for record in self.records
            if record.span is not None and record.span.byte_range == span.byte_range
        )

    def find_words(self, query: str) -> tuple[tuple[SearchMatch, tuple[int, ...]], ...]:
        """
        Find a query and return each match with the actual ordinary word numbers.

        Args:
            query: The query string.

        Returns:
            Pairs of the match and its covered ordinary word ids.
        """
        return tuple(
            (match, self.words_for_match(match)) for match in self.find_all(query)
        )

    def search_at(
        self, query: str, start: int = 0
    ) -> Optional[tuple[SearchMatch, tuple[int, ...]]]:
        """
        Find the first match and its actual ordinary word numbers.

        Args:
            query: The query string.
            start: The normalized offset from which to search.

        Returns:
            The match and covered ordinary word ids, or None.
        """
        match = self.find(query, start)
        if match is None:
            return None
        return (match, self.words_for_match(match))

    def as_dict(self) -> dict[str, object]:
        """Return a JSON-friendly representation of the sentence record."""
        return {
            "sent_id": self.sent_id,
            "text": self.text,
            "search_text": self.search_text,
            "records": [record.as_dict() for record in self.records],
            "conflicts": [conflict.as_dict() for conflict in self.conflicts],
        }


def _parse_multiword_id(token_id: str) -> Optional[tuple[int, int]]:
    parts = token_id.split("-", 1)
    if len(parts) != 2:
        return None
    try:
        start = int(parts[0])
        end = int(parts[1])
    except ValueError:
        return None

    if start < 1 or end < start:
        return None
    return (start, end)


def _normal_id(token: "Token") -> Optional[int]:
    try:
        return int(token.id)
    except (TypeError, ValueError):
        return None


def _span_for(text: str, start: int, end: int, byte_offsets: list[int]) -> SurfaceSpan:
    return SurfaceSpan(
        char_start=start,
        char_end=end,
        byte_start=byte_offsets[start],
        byte_end=byte_offsets[end],
        text=text[start:end],
    )


def _byte_offsets(text: str) -> list[int]:
    offsets = [0]
    total = 0
    for ch in text:
        total += len(ch.encode("utf-8"))
        offsets.append(total)
    return offsets


def _match_form_at(text: str, start: int, form: str) -> Optional[int]:
    """
    Find the end of a form at a position, allowing canonically equivalent spellings.

    The original text and the annotation can disagree about Unicode normalization while still
    naming the same word. The returned end always indexes the original text, so a decomposed
    surface is preserved exactly in the resulting span.
    """
    end = start + len(form)
    if text.startswith(form, start):
        return end

    target = unicodedata.normalize("NFC", form)
    if target == "":
        return None

    pieces = []
    cursor = start
    while cursor < len(text) and not text[cursor].isspace():
        cluster_end = cursor + 1
        while cluster_end < len(text) and unicodedata.category(text[cluster_end]).startswith("M"):
            cluster_end += 1
        pieces.append(text[cursor:cluster_end])
        cursor = cluster_end

        candidate = unicodedata.normalize("NFC", "".join(pieces))
        if candidate == target:
            return cursor
        if len(candidate) > len(target):
            return None

    return None


def _chain_matches(text: str, start: int, anchors: list[tuple["Token", str]], index: int) -> bool:
    """
    Check that an anchor and any immediately adjacent following anchors fit the text.

    Tokens can be adjacent without whitespace, but a token form must not match only a prefix of a
    longer word. Walking the chain to a whitespace or text boundary enforces that distinction.
    """
    cursor = start
    while index < len(anchors):
        form = anchors[index][0].form
        if form in (None, "", "_"):
            return False

        end = _match_form_at(text, cursor, form)
        if end is None:
            return False
        if end == len(text) or text[end].isspace():
            return True

        cursor = end
        index += 1

    return False


def ingest_sentence(
    sentence: "Sentence",
    normalizer: str | Callable[[str], str] = "NFC",
) -> SentenceIngest:
    """
    Build an ingestion record for a parsed sentence.

    The sentence is not modified. Text is read from ``sentence.meta["text"]`` exactly as parsed and
    is never reconstructed from token forms.

    Args:
        sentence: The parsed sentence to align.
        normalizer: The normalization form or callable used for the retrieval string.

    Returns:
        The sentence ingestion record, including explicit conflicts if alignment is incomplete.
    """
    text = sentence.meta.get("text")
    sent_id = sentence.meta.get("sent_id")
    tokens = list(sentence.tokens)

    if text is None:
        records = []
        conflicts = [
            Conflict(
                kind=MISSING_TEXT,
                message="The sentence has no text metadata, so no surface span can be verified.",
            )
        ]
        for token in tokens:
            token_id = str(token.id)
            if token.is_multiword():
                kind = MULTIWORD
                parsed_range = _parse_multiword_id(token_id)
                word_ids = (
                    tuple(range(parsed_range[0], parsed_range[1] + 1)) if parsed_range else ()
                )
            elif token.is_empty_node():
                kind = EMPTY_NODE
                word_ids = ()
            else:
                kind = WORD
                word_id = _normal_id(token)
                word_ids = () if word_id is None else (word_id,)

            records.append(
                TokenRecord(token_id, kind, token.form, None, word_ids, annotation=token)
            )
        return SentenceIngest(None, records, conflicts, sent_id, normalizer)

    offsets = _byte_offsets(text)

    multiword_ranges: dict[str, tuple[int, int]] = {}
    covered_by: dict[int, str] = {}
    ordinary_tokens: dict[int, str] = {}
    id_conflicts: list[Conflict] = []
    for token in tokens:
        if token.is_empty_node():
            continue

        token_id = str(token.id)
        if token.is_multiword():
            parsed_range = _parse_multiword_id(token_id)
            if parsed_range is None:
                id_conflicts.append(
                    Conflict(
                        kind=INVALID_TOKEN_ID,
                        message=f"Invalid multiword token id {token_id!r}.",
                        span=_span_for(text, 0, 0, offsets),
                        token_id=token_id,
                    )
                )
                continue
            multiword_ranges[token_id] = parsed_range
            for word_id in range(parsed_range[0], parsed_range[1] + 1):
                covered_by.setdefault(word_id, token_id)
        else:
            word_id = _normal_id(token)
            if word_id is not None:
                ordinary_tokens[word_id] = token_id

    anchors: list[tuple["Token", str]] = []
    for token in tokens:
        if token.is_empty_node():
            continue
        if token.is_multiword():
            anchors.append((token, MULTIWORD))
            continue

        word_id = _normal_id(token)
        if word_id is not None and word_id in covered_by:
            continue
        anchors.append((token, WORD))

    record_spans: dict[str, Optional[SurfaceSpan]] = {}
    record_kinds: dict[str, str] = {}
    record_word_ids: dict[str, tuple[int, ...]] = {}
    record_owners: dict[str, Optional[str]] = {}

    for token in tokens:
        token_id = str(token.id)
        if token.is_multiword():
            kind = MULTIWORD
            parsed_range = multiword_ranges.get(token_id)
            word_ids = tuple(range(parsed_range[0], parsed_range[1] + 1)) if parsed_range else ()
            record_owners[token_id] = None
        elif token.is_empty_node():
            kind = EMPTY_NODE
            word_ids = ()
            record_owners[token_id] = None
        else:
            kind = WORD
            word_id = _normal_id(token)
            word_ids = () if word_id is None else (word_id,)
            record_owners[token_id] = covered_by.get(word_id) if word_id is not None else None

        record_kinds[token_id] = kind
        record_word_ids[token_id] = word_ids
        record_spans[token_id] = None

    conflicts: list[Conflict] = list(id_conflicts)

    cursor = 0
    for anchor_index, (token, kind) in enumerate(anchors):
        token_id = str(token.id)
        form = token.form

        if form in (None, "", "_"):
            conflicts.append(
                Conflict(
                    kind=UNAVAILABLE_FORM,
                    message=f"Token {token_id!r} has no usable surface form.",
                    span=_span_for(text, cursor, cursor, offsets),
                    token_id=token_id,
                )
            )
            continue

        start = cursor
        while start < len(text) and text[start].isspace():
            start += 1

        span: Optional[SurfaceSpan] = None
        matched_end = _match_form_at(text, start, form)
        if matched_end is not None and _chain_matches(text, start, anchors, anchor_index):
            span = _span_for(text, start, matched_end, offsets)
            cursor = matched_end
        else:
            next_matches = (
                anchor_index + 1 < len(anchors)
                and _chain_matches(text, start, anchors, anchor_index + 1)
            )

            if next_matches:
                conflict_end = start
            else:
                conflict_end = start
                while conflict_end < len(text) and not text[conflict_end].isspace():
                    conflict_end += 1
                if conflict_end > start:
                    conflicts.append(
                        Conflict(
                            kind=UNEXPECTED_TEXT,
                            message="Original text is not represented by any usable token form.",
                            span=_span_for(text, start, conflict_end, offsets),
                        )
                    )
                    cursor = conflict_end

            conflicts.append(
                Conflict(
                    kind=UNMATCHED_TOKEN,
                    message=(
                        f"Token {token_id!r} with form {form!r} was not found at the expected "
                        "surface position."
                    ),
                    span=_span_for(text, start, conflict_end, offsets),
                    token_id=token_id,
                    expected=form,
                )
            )

        record_spans[token_id] = span

        if span is not None and kind == MULTIWORD:
            parsed_range = multiword_ranges.get(token_id)
            if parsed_range is not None:
                for word_id in range(parsed_range[0], parsed_range[1] + 1):
                    word_token_id = ordinary_tokens.get(word_id)
                    if word_token_id is not None:
                        record_spans[word_token_id] = span

    tail = cursor
    while tail < len(text) and text[tail].isspace():
        tail += 1
    end = len(text)
    while end > tail and text[end - 1].isspace():
        end -= 1
    if end > tail:
        conflicts.append(
            Conflict(
                kind=UNEXPECTED_TEXT,
                message="Trailing original text is not represented by any token form.",
                span=_span_for(text, tail, end, offsets),
            )
        )

    records = [
        TokenRecord(
            token_id=str(token.id),
            kind=record_kinds[str(token.id)],
            form=token.form,
            span=record_spans[str(token.id)],
            word_ids=record_word_ids[str(token.id)],
            surface_owner=record_owners.get(str(token.id)),
            annotation=token,
        )
        for token in tokens
    ]

    return SentenceIngest(text, records, conflicts, sent_id, normalizer)


def ingest(sentence: "Sentence", normalizer: str | Callable[[str], str] = "NFC") -> SentenceIngest:
    """An alias for :func:`ingest_sentence`."""
    return ingest_sentence(sentence, normalizer)


def from_sentence(
    sentence: "Sentence", normalizer: str | Callable[[str], str] = "NFC"
) -> SentenceIngest:
    """An alias for :func:`ingest_sentence`."""
    return ingest_sentence(sentence, normalizer)


def ingest_corpus(
    sentences: Iterable["Sentence"],
    normalizer: str | Callable[[str], str] = "NFC",
) -> list[SentenceIngest]:
    """
    Build ingestion records for each sentence in an iterable.

    Args:
        sentences: The parsed sentences.
        normalizer: The normalization form or callable used for retrieval strings.

    Returns:
        The sentence records in input order.
    """
    return [ingest_sentence(sentence, normalizer) for sentence in sentences]


def iter_ingest(
    sentences: Iterable["Sentence"],
    normalizer: str | Callable[[str], str] = "NFC",
) -> Iterator[SentenceIngest]:
    """
    Lazily build ingestion records for an iterable of sentences.

    Args:
        sentences: The parsed sentences.
        normalizer: The normalization form or callable used for retrieval strings.

    Yields:
        The sentence records in input order.
    """
    for sentence in sentences:
        yield ingest_sentence(sentence, normalizer)


SentenceRecord = SentenceIngest
IngestRecord = SentenceIngest
SentenceAlignment = SentenceIngest
TokenSpan = SurfaceSpan
Span = SurfaceSpan
AlignmentConflict = Conflict

align_sentence = ingest_sentence
record_sentence = ingest_sentence
build_record = ingest_sentence
build_sentence = ingest_sentence
sentence_record = ingest_sentence
align_corpus = ingest_corpus
build_records = ingest_corpus
record_corpus = ingest_corpus
