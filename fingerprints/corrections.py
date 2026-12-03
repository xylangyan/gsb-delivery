"""Controlled, byte-accurate corrections of roster names.

A correction replaces or deletes one half-open UTF-8 byte range of an
original name.  The provenance receipt checked out for the original name is
never mutated: a fresh receipt is built for the corrected name and the two
versions are compared so reviewers can preview the occurrences and result
words that are genuinely added or withdrawn.

Because a single edit can move transliteration and token boundaries, the
corrected name is always traced through the full pipeline.  Words adjacent
to the edit that keep the same spelling are still re-checked, so a change
never updates only the span that overlaps the edited byte range.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Dict, Iterable, List, Optional, Tuple

from fingerprints.tracing import NameTrace, SourceSpan, fingerprint_trace


@dataclass(frozen=True)
class NameEdit:
    """A half-open UTF-8 byte range replacement within one name."""

    start: int
    end: int
    replacement: str = ""

    @property
    def is_deletion(self) -> bool:
        return self.replacement == ""


@dataclass(frozen=True)
class WordChange:
    """One result word across the two versions, with both provenance sets."""

    word: str
    old_sources: Tuple[SourceSpan, ...]
    new_sources: Tuple[SourceSpan, ...]


@dataclass(frozen=True)
class CorrectionPreview:
    """Before/after receipts and the provenance difference between them.

    ``text_removed`` coordinates refer to the original name; ``text_added``
    coordinates refer to the corrected name.
    """

    edit: NameEdit
    old: NameTrace
    new: NameTrace
    text_removed: Optional[SourceSpan]
    text_added: Optional[SourceSpan]
    word_changes: Tuple[WordChange, ...]
    unchanged_words: Tuple[str, ...]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def apply_name_edit(name: str, edit: NameEdit) -> str:
    """Apply a byte-range edit and return the corrected name.

    Raises ``ValueError`` for ranges outside the UTF-8 encoding or ranges
    that split a multi-byte character.
    """
    raw = name.encode("utf-8")
    if not (0 <= edit.start <= edit.end <= len(raw)):
        raise ValueError("Edit range is outside the UTF-8 byte length of the name.")
    try:
        head = raw[: edit.start].decode("utf-8")
        removed = raw[edit.start : edit.end].decode("utf-8")
        tail = raw[edit.end :].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("Edit range must align to UTF-8 character boundaries.") from exc
    if edit.replacement == removed:
        raise ValueError("Replacement is identical to the edited text.")
    return head + edit.replacement + tail


def _source_map(trace: NameTrace) -> Dict[str, Tuple[SourceSpan, ...]]:
    # keep_order keeps repeated words as separate entries; merge them so a
    # word always maps to the complete set of its source occurrences.
    merged: Dict[str, List[SourceSpan]] = {}
    for entry in trace.words:
        merged.setdefault(entry.word, []).extend(entry.sources)
    return {
        word: tuple(sorted(spans, key=lambda span: (span.start, span.end)))
        for word, spans in merged.items()
    }


def _diff_words(old: NameTrace, new: NameTrace) -> Tuple[Tuple[WordChange, ...], Tuple[str, ...]]:
    old_map = _source_map(old)
    new_map = _source_map(new)
    changes: List[WordChange] = []
    unchanged: List[str] = []
    for word in sorted(set(old_map) | set(new_map)):
        old_sources = old_map.get(word, ())
        new_sources = new_map.get(word, ())
        if old_sources == new_sources:
            unchanged.append(word)
        else:
            changes.append(WordChange(word, old_sources, new_sources))
    return tuple(changes), tuple(unchanged)


def preview_correction(
    name: str,
    start: int,
    end: int,
    replacement: str = "",
    keep_order: bool = False,
    keep_brackets: bool = False,
) -> CorrectionPreview:
    """Trace a name before and after one byte-range correction.

    Raises ``ValueError`` when either version produces no fingerprint.
    """
    edit = NameEdit(start=start, end=end, replacement=replacement)
    corrected = apply_name_edit(name, edit)

    old = fingerprint_trace(
        name, keep_order=keep_order, keep_brackets=keep_brackets
    )
    new = fingerprint_trace(
        corrected, keep_order=keep_order, keep_brackets=keep_brackets
    )
    if old is None or new is None:
        raise ValueError("Cannot diff names that produce no fingerprint.")

    removed_text = name.encode("utf-8")[start:end].decode("utf-8")
    text_removed = (
        SourceSpan(start, end, removed_text) if end > start else None
    )
    added_start = start
    added_end = added_start + len(replacement.encode("utf-8"))
    text_added = (
        SourceSpan(added_start, added_end, replacement)
        if len(replacement)
        else None
    )

    word_changes, unchanged = _diff_words(old, new)
    return CorrectionPreview(
        edit=edit,
        old=old,
        new=new,
        text_removed=text_removed,
        text_added=text_added,
        word_changes=word_changes,
        unchanged_words=unchanged,
    )


def trace_roster(
    names: Iterable[str], keep_order: bool = False, keep_brackets: bool = False
) -> Dict[str, NameTrace]:
    """Trace every roster entry under the same fingerprint switches."""
    traces: Dict[str, NameTrace] = {}
    for name in names:
        trace = fingerprint_trace(
            name, keep_order=keep_order, keep_brackets=keep_brackets
        )
        if trace is not None:
            traces[name] = trace
    return traces


def preview_roster_corrections(
    names: Iterable[str],
    edits: Dict[str, NameEdit],
    keep_order: bool = False,
    keep_brackets: bool = False,
) -> Dict[str, CorrectionPreview]:
    """Preview corrections, touching only roster entries that are edited."""
    name_list = list(names)
    unknown = set(edits) - set(name_list)
    if unknown:
        raise ValueError("Edits reference names that are not in the roster.")
    previews: Dict[str, CorrectionPreview] = {}
    for name in name_list:
        edit = edits.get(name)
        if edit is None:
            continue
        previews[name] = preview_correction(
            name,
            edit.start,
            edit.end,
            edit.replacement,
            keep_order=keep_order,
            keep_brackets=keep_brackets,
        )
    return previews
