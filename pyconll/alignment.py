"""
Compatibility surface for :mod:`pyconll.ingest`.

The ingestion records describe how parsed annotations align with the original sentence text. This
module re-exports the same API under an alignment-oriented name.
"""

from pyconll.ingest import (
    AlignmentConflict,
    Conflict,
    EMPTY_NODE,
    INVALID_TOKEN_ID,
    MISSING_TEXT,
    MULTIWORD,
    SearchIndex,
    SearchMatch,
    SentenceIngest,
    SentenceAlignment,
    SentenceRecord,
    Span,
    SurfaceSpan,
    TokenRecord,
    TokenSpan,
    UNAVAILABLE_FORM,
    UNEXPECTED_TEXT,
    UNMATCHED_TOKEN,
    WORD,
    align_corpus,
    align_sentence,
    build_record,
    build_records,
    build_sentence,
    from_sentence,
    ingest,
    ingest_corpus,
    ingest_sentence,
    iter_ingest,
    record_corpus,
    record_sentence,
    sentence_record,
)

IngestRecord = SentenceIngest
Alignment = SentenceIngest
records_for_sentence = ingest_sentence
to_records = ingest_corpus
build = ingest_sentence

__all__ = [
    "Alignment",
    "AlignmentConflict",
    "Conflict",
    "EMPTY_NODE",
    "INVALID_TOKEN_ID",
    "IngestRecord",
    "MISSING_TEXT",
    "MULTIWORD",
    "SearchIndex",
    "SearchMatch",
    "SentenceAlignment",
    "SentenceIngest",
    "SentenceRecord",
    "Span",
    "SurfaceSpan",
    "TokenRecord",
    "TokenSpan",
    "UNAVAILABLE_FORM",
    "UNEXPECTED_TEXT",
    "UNMATCHED_TOKEN",
    "WORD",
    "align_corpus",
    "align_sentence",
    "build",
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
    "records_for_sentence",
    "sentence_record",
    "to_records",
]
