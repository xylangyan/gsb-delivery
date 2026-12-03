"""Byte-accurate provenance receipts for name fingerprints.

The regular :func:`fingerprints.fingerprint` only returns the folded result
string.  The functions in this module additionally report, for every result
word, which literal occurrences of the original UTF-8 name it came from.

The traced pipeline mirrors :func:`fingerprints.fingerprint` step for step
(prefix removal, optional bracket cleanup, ASCII transliteration, company
type replacement, ordering/deduplication).  Each surviving source character
is carried through the pipeline with its index in the original string, so
result words can be attributed to non-overlapping, half-open UTF-8 byte
ranges of the complete original name.

The receipt is purely descriptive: it never merges legal entities based on
word shapes and it never alters the fingerprint value.
"""

from __future__ import annotations

import unicodedata
from dataclasses import asdict, dataclass
from functools import lru_cache
from typing import Any, Dict, List, Optional, Sequence, Tuple

from normality import WS, ascii_text, stringify
from normality.constants import UNICODE_CATEGORIES

from fingerprints.cleanup import BRACKETED, CHARACTERS_REMOVE_RE, PREFIXES
from fingerprints.fingerprint import fingerprint
from fingerprints.types.replacer import get_replacer

# Reasons recorded for source spans that do not survive into a result word.
REASON_PREFIX = "prefix"
REASON_BRACKETS = "brackets"
REASON_CLEANING = "cleaning"


@dataclass(frozen=True)
class SourceSpan:
    """A half-open UTF-8 byte range of the original name."""

    start: int
    end: int
    text: str


@dataclass(frozen=True)
class DeletionSpan:
    """A source range that did not enter the fingerprint, with a reason."""

    start: int
    end: int
    text: str
    reason: str


@dataclass(frozen=True)
class WordTrace:
    """One result word with every original occurrence it was folded from."""

    word: str
    sources: Tuple[SourceSpan, ...]


@dataclass(frozen=True)
class NameTrace:
    """Full provenance receipt for one fingerprint invocation."""

    name: str
    fingerprint: Optional[str]
    keep_order: bool
    keep_brackets: bool
    words: Tuple[WordTrace, ...]
    deletions: Tuple[DeletionSpan, ...]
    notes: Tuple[str, ...]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _byte_indexes(text: str) -> Tuple[List[int], List[int]]:
    starts: List[int] = []
    ends: List[int] = []
    position = 0
    for char in text:
        starts.append(position)
        position += len(char.encode("utf-8"))
        ends.append(position)
    return starts, ends


def _category_replacement(codepoint: int) -> Optional[int]:
    """Mirror normality.cleaning._TranslateTable for a single codepoint."""
    category = unicodedata.category(chr(codepoint))
    replacement = UNICODE_CATEGORIES.get(category)
    if replacement is None and category not in UNICODE_CATEGORIES:
        return codepoint
    if not replacement:
        return None
    return ord(replacement[0])


@lru_cache(maxsize=4096)
def _ascii_fragment(char: str) -> str:
    """Run the clean_name_ascii stage on a single source character."""
    fragment = ascii_text(char)
    fragment = CHARACTERS_REMOVE_RE.sub("", fragment)
    fragment = fragment.lower()
    fragment = unicodedata.normalize("NFKD", fragment)
    output: List[str] = []
    for fragment_char in fragment:
        mapped = _category_replacement(ord(fragment_char))
        if mapped is not None:
            output.append(chr(mapped))
    return "".join(output)


def _is_separator(char: str) -> bool:
    category = unicodedata.category(char)
    return category[0] == "Z" or char.isspace()


def _span(
    indices: Sequence[int],
    starts: Sequence[int],
    ends: Sequence[int],
    name: str,
) -> SourceSpan:
    first = min(indices)
    last = max(indices)
    return SourceSpan(starts[first], ends[last], name[first : last + 1])


def _merge_runs(indices: Sequence[int]) -> List[List[int]]:
    runs: List[List[int]] = []
    current: List[int] = []
    for index in indices:
        if current and index != current[-1] + 1:
            runs.append(current)
            current = []
        current.append(index)
    if current:
        runs.append(current)
    return runs


def fingerprint_trace(
    text: Any, keep_order: bool = False, keep_brackets: bool = False
) -> Optional[NameTrace]:
    """Build a provenance receipt alongside the regular fingerprint.

    The fingerprint value is always produced by the unchanged
    :func:`fingerprints.fingerprint` implementation for the same switch
    combination, so result words continue to be governed by the existing
    fingerprint behaviour.
    """
    name = stringify(text)
    if name is None:
        return None

    fp_value = fingerprint(
        name, keep_order=keep_order, keep_brackets=keep_brackets
    )

    starts, ends = _byte_indexes(name)
    lowered = name.lower()
    deletions: List[DeletionSpan] = []

    # Stage 1: entity prefix removal (Mr., Mrs., Herr, ...). The regex also
    # trims leading/trailing non-word characters; only an actual honorific
    # match is reported as a prefix deletion, the rest is punctuation
    # cleanup performed by the same slicing step.
    prefix_match = PREFIXES.match(lowered)
    term_start = 0
    term_end = len(lowered)
    accounted: set[int] = set()
    if prefix_match is not None:
        term_start = prefix_match.start("term")
        term_end = prefix_match.end("term")
        honorific = prefix_match.group(2)
        if term_start > 0:
            reason = REASON_PREFIX if honorific is not None else REASON_CLEANING
            deletions.append(
                DeletionSpan(
                    starts[0],
                    ends[term_start - 1],
                    name[0:term_start],
                    reason,
                )
            )
            accounted.update(range(0, term_start))
        if term_end < len(lowered):
            trailing = [
                index
                for index in range(term_end, len(lowered))
                if not _is_separator(lowered[index])
            ]
            for run in _merge_runs(trailing):
                deletions.append(
                    DeletionSpan(
                        starts[run[0]],
                        ends[run[-1]],
                        name[run[0] : run[-1] + 1],
                        REASON_CLEANING,
                    )
                )
            accounted.update(range(term_end, len(lowered)))

    # Stage 2: bracket removal, with the exact deleted ranges recorded.
    bracket_indices = set()
    if not keep_brackets:
        for match in BRACKETED.finditer(lowered, term_start, term_end):
            match_start = match.start()
            match_end = match.end()
            bracket_indices.update(range(match_start, match_end))
            accounted.update(range(match_start, match_end))
            deletions.append(
                DeletionSpan(
                    starts[match_start],
                    ends[match_end - 1],
                    name[match_start:match_end],
                    REASON_BRACKETS,
                )
            )

    # Stage 3: per-source-character ASCII cleaning. Each emitted character
    # remembers the index of the source character it originated from.
    tagged: List[Tuple[str, int]] = []
    for index in range(term_start, term_end):
        if index in bracket_indices:
            # clean_brackets substitutes a plain space for the whole match.
            tagged.append((WS, index))
            continue
        for fragment_char in _ascii_fragment(lowered[index]):
            tagged.append((fragment_char, index))

    # squash_spaces: collapse whitespace runs and trim the edges.
    tokens: List[List[Tuple[str, int]]] = []
    current: List[Tuple[str, int]] = []
    in_space = False
    for char, index in tagged:
        if char == WS or char.isspace():
            in_space = True
            continue
        if in_space and current:
            tokens.append(current)
            current = []
        in_space = False
        current.append((char, index))
    if current:
        tokens.append(current)

    cleaned_parts: List[str] = []
    offset_source: List[int] = []
    for token_index, token in enumerate(tokens):
        if token_index > 0:
            cleaned_parts.append(WS)
            offset_source.append(token[0][1])
        for char, index in token:
            cleaned_parts.append(char)
            offset_source.append(index)
    cleaned = "".join(cleaned_parts)

    # Stage 4: registered company type replacement. Matches align with
    # cleaned-text token boundaries, so each replacement maps back to a
    # contiguous run of source characters.
    replacer = get_replacer()
    final_tokens: List[Tuple[str, Tuple[int, ...]]] = []
    position = 0

    def emit_gap(gap_start: int, gap_end: int) -> None:
        offset = gap_start
        while offset < gap_end:
            if cleaned[offset] == WS:
                offset += 1
                continue
            word_end = offset
            while word_end < gap_end and cleaned[word_end] != WS:
                word_end += 1
            indices = tuple(offset_source[offset:word_end])
            final_tokens.append((cleaned[offset:word_end], indices))
            offset = word_end

    for match in replacer.find_matches(cleaned):
        emit_gap(position, match.start())
        source_indices = tuple(
            sorted(
                set(
                    offset_source[offset]
                    for offset in range(match.start(), match.end())
                )
            )
        )
        canonical = replacer.canonical_for(match.group(1))
        for canonical_word in canonical.split(WS):
            if len(canonical_word):
                final_tokens.append((canonical_word, source_indices))
        position = match.end()
    emit_gap(position, len(cleaned))

    referenced: set[int] = set()
    for _, indices in final_tokens:
        referenced.update(indices)

    # Source characters consumed by punctuation/symbol cleanup rather than
    # by the explicit bracket or prefix stages.
    cleaning_candidates = [
        index
        for index in range(term_start, term_end)
        if index not in accounted
        and index not in referenced
        and not _is_separator(lowered[index])
    ]
    for run in _merge_runs(cleaning_candidates):
        deletions.append(
            DeletionSpan(
                starts[run[0]],
                ends[run[-1]],
                name[run[0] : run[-1] + 1],
                REASON_CLEANING,
            )
        )
    deletions.sort(key=lambda span: (span.start, span.end))

    notes: List[str] = []
    words: Tuple[WordTrace, ...] = ()
    if fp_value is not None:
        word_entries: List[WordTrace] = []
        if keep_order:
            # Repeated words stay separate, each with its own occurrence.
            for result_word, indices in final_tokens:
                word_entries.append(
                    WordTrace(
                        result_word,
                        (_span(indices, starts, ends, name),),
                    )
                )
        else:
            grouped: Dict[str, List[Tuple[int, ...]]] = {}
            for result_word, indices in final_tokens:
                grouped.setdefault(result_word, []).append(indices)
            for result_word in sorted(grouped):
                spans = [
                    _span(indices, starts, ends, name)
                    for indices in grouped[result_word]
                ]
                deduped = sorted(set(spans), key=lambda span: (span.start, span.end))
                word_entries.append(WordTrace(result_word, tuple(deduped)))
        words = tuple(word_entries)
    else:
        notes.append(
            "No fingerprint words survived normalization for this name."
        )
        if any(span.reason == REASON_BRACKETS for span in deletions):
            notes.append(
                "Bracketed content was removed because keep_brackets is false."
            )
        if any(span.reason == REASON_CLEANING for span in deletions):
            notes.append(
                "Other characters were removed as punctuation, symbols or "
                "non-text categories during ASCII cleanup."
            )
        if len(cleaned.strip()) < 2:
            notes.append(
                "The cleaned text is shorter than two characters and is "
                "discarded by the cleanup stage."
            )

    return NameTrace(
        name=name,
        fingerprint=fp_value,
        keep_order=keep_order,
        keep_brackets=keep_brackets,
        words=words,
        deletions=tuple(deletions),
        notes=tuple(notes),
    )
