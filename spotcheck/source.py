"""Source archive: line-level CoNLL-U indexing, scope replay and segment cache.

The index is built with a single streaming-ish pass over the source text.  Every
sentence keeps its exact raw lines and byte/line spans, so a later query for one
output sentence can seek directly to its block instead of replaying the whole
upstream file.
"""

from __future__ import annotations

import hashlib
import json
import os
import typing as T
from pathlib import Path

from .model import (
    NEWDOC,
    NEWPAR,
    SCHEMA_CACHE,
    MarkerKey,
    ScopeMarker,
    ScopeState,
    SourceSentence,
    UnresolvedRef,
)

ScopeGroupKey = T.Tuple[T.Optional[T.Tuple[str, int, int]], T.Optional[T.Tuple[str, int, int]]]


def parse_scope_comment(line: str) -> T.Optional[T.Tuple[str, T.Optional[str]]]:
    """Return ``(kind, display_id)`` for a scope comment, else ``None``.

    Accepts the canonical ``# newdoc id = D`` / ``# newpar id = p1`` as well
    as bare ``# newdoc`` / ``# newpar`` lines.
    """

    stripped = line.strip()
    if not stripped.startswith("#"):
        return None
    body = stripped[1:].strip()
    if "=" in body:
        key, value = body.split("=", 1)
        key = key.strip()
        value = value.strip() or None
    else:
        key = body.strip()
        value = None
    if key in (NEWDOC, f"{NEWDOC} id"):
        return NEWDOC, value
    if key in (NEWPAR, f"{NEWPAR} id"):
        return NEWPAR, value
    return None


def extract_sent_id(lines: T.Sequence[str]) -> T.Optional[str]:
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("#") and "=" in stripped:
            key, value = stripped[1:].split("=", 1)
            if key.strip() == "sent_id":
                return value.strip()
    return None


def split_source_blocks(text: str) -> T.List[dict]:
    """Split CoNLL-U text into exact block descriptors with file spans."""

    if text.startswith("﻿"):
        text = text.lstrip("﻿")

    physical = text.split("\n")
    blocks: T.List[dict] = []
    current: T.List[str] = []
    current_start_line = 0
    current_byte_start = 0
    byte_cursor = 0

    for line_number, raw_line in enumerate(physical, start=1):
        line = raw_line.rstrip("\r")
        line_bytes = len(line.encode("utf-8")) + 1  # account for the '\n'
        is_blank = line.strip() == ""
        if is_blank:
            if current:
                blocks.append(
                    {
                        "lines": current,
                        "start_line": current_start_line,
                        "end_line": line_number - 1,
                        "byte_start": current_byte_start,
                        "byte_end": byte_cursor,
                    }
                )
                current = []
            byte_cursor += line_bytes
            continue
        if not current:
            current_start_line = line_number
            current_byte_start = byte_cursor
        current.append(line)
        byte_cursor += line_bytes

    if current:
        blocks.append(
            {
                "lines": current,
                "start_line": current_start_line,
                "end_line": current_start_line + len(current) - 1,
                "byte_start": current_byte_start,
                "byte_end": byte_cursor,
            }
        )
    return blocks


def parse_source_text(name: str, text: str, path: T.Optional[str] = None) -> "IndexedSource":
    """Parse one source file/text into coordinate-indexed sentences."""

    block_descriptors = split_source_blocks(text)
    sentences: T.List[SourceSentence] = []
    marker_map: T.Dict[MarkerKey, ScopeMarker] = {}

    doc_marker: T.Optional[ScopeMarker] = None
    par_marker: T.Optional[ScopeMarker] = None

    for index, descriptor in enumerate(block_descriptors):
        lines = list(descriptor["lines"])
        markers: T.List[ScopeMarker] = []
        for line_index, line in enumerate(lines):
            parsed = parse_scope_comment(line)
            if parsed is None:
                continue
            kind, display = parsed
            key = MarkerKey(source=name, sentence=index, line=line_index)
            marker = ScopeMarker(
                key=key,
                kind=kind,
                display=display,
                raw=line,
                file_line=descriptor["start_line"] + line_index,
            )
            markers.append(marker)
            marker_map[key] = marker

        # Markers take effect from the sentence that carries them, in physical
        # line order.  A new document clears the previous paragraph first.
        for marker in markers:
            if marker.kind == NEWDOC:
                doc_marker = marker
                par_marker = None
            elif marker.kind == NEWPAR:
                par_marker = marker

        sentence = SourceSentence(
            source=name,
            index=index,
            lines=lines,
            start_line=descriptor["start_line"],
            end_line=descriptor["end_line"],
            byte_start=descriptor["byte_start"],
            byte_end=descriptor["byte_end"],
            sent_id=extract_sent_id(lines),
            markers=markers,
            scope=ScopeState(doc=doc_marker, par=par_marker),
        )
        sentences.append(sentence)

    return IndexedSource(name=name, path=path, text=text, sentences=sentences, marker_map=marker_map)


class IndexedSource:
    """A fully indexed source archive member."""

    def __init__(
        self,
        name: str,
        sentences: T.List[SourceSentence],
        marker_map: T.Dict[MarkerKey, ScopeMarker],
        text: T.Optional[str] = None,
        path: T.Optional[str] = None,
    ):
        self.name = name
        self.sentences = sentences
        self.marker_map = marker_map
        self.text = text
        self.path = path

    def sentence(self, index: int) -> SourceSentence:
        if index < 0 or index >= len(self.sentences):
            raise UnresolvedRef(
                "sentence_index_out_of_range",
                f"source {self.name!r} has {len(self.sentences)} sentences; index {index} is invalid",
                {"source": self.name, "sentence_index": index},
            )
        return self.sentences[index]

    def resolve(self, sentence_index: T.Optional[int], sent_id: T.Optional[str]) -> SourceSentence:
        if sentence_index is not None:
            return self.sentence(sentence_index)
        if sent_id is not None:
            matches = [sentence for sentence in self.sentences if sentence.sent_id == sent_id]
            if not matches:
                raise UnresolvedRef(
                    "sentence_not_found",
                    f"source {self.name!r} has no sentence with sent_id={sent_id!r}",
                    {"source": self.name, "sent_id": sent_id},
                )
            if len(matches) > 1:
                raise UnresolvedRef(
                    "ambiguous_source_range",
                    f"sent_id={sent_id!r} matches {len(matches)} sentences in source {self.name!r}; "
                    "coordinate index is required to distinguish the ranges",
                    {
                        "source": self.name,
                        "sent_id": sent_id,
                        "matching_indices": [sentence.index for sentence in matches],
                    },
                )
            return matches[0]
        raise UnresolvedRef(
            "missing_locator",
            f"selection on source {self.name!r} needs sentence_index or sent_id",
            {"source": self.name},
        )

    def scope_segments(self) -> T.List[dict]:
        """Maximal runs of adjacent sentences sharing one effective scope."""

        segments: T.List[dict] = []
        current_key: ScopeGroupKey = None  # type: ignore[assignment]
        current: T.Optional[dict] = None
        for sentence in self.sentences:
            key: ScopeGroupKey = (
                sentence.scope.doc_key.as_tuple() if sentence.scope.doc_key is not None else None,
                sentence.scope.par_key.as_tuple() if sentence.scope.par_key is not None else None,
            )
            if current is None or key != current_key:
                anchors = [m.to_dict() for m in sentence.markers]
                if sentence.scope.doc is not None and sentence.scope.doc not in sentence.markers:
                    anchors.append(sentence.scope.doc.to_dict())
                if sentence.scope.par is not None and sentence.scope.par not in sentence.markers:
                    anchors.append(sentence.scope.par.to_dict())
                current = {
                    "segment_id": f"{self.name}:{len(segments)}",
                    "source": self.name,
                    "start_sentence": sentence.index,
                    "end_sentence": sentence.index,
                    "doc_key": list(key[0]) if key[0] else None,
                    "par_key": list(key[1]) if key[1] else None,
                    "doc_display": sentence.scope.doc.display if sentence.scope.doc else None,
                    "par_display": sentence.scope.par.display if sentence.scope.par else None,
                    "anchor_markers": anchors,
                    "sentence_count": 1,
                }
                segments.append(current)
                current_key = key
            else:
                current["end_sentence"] = sentence.index
                current["sentence_count"] += 1
        return segments

    def cache_dict(self) -> dict:
        text_bytes = (self.text or "").encode("utf-8")
        return {
            "schema": SCHEMA_CACHE,
            "source": self.name,
            "path": self.path,
            "source_sha256": hashlib.sha256(text_bytes).hexdigest(),
            "sentence_count": len(self.sentences),
            "segments": self.scope_segments(),
            "markers": [marker.to_dict() for marker in self.marker_map.values()],
            "sentences": [
                {
                    "index": sentence.index,
                    "sent_id": sentence.sent_id,
                    "start_line": sentence.start_line,
                    "end_line": sentence.end_line,
                    "byte_start": sentence.byte_start,
                    "byte_end": sentence.byte_end,
                    "block_sha256": sentence.block_sha256,
                }
                for sentence in self.sentences
            ],
        }

    def write_cache(self, cache_path: T.Union[str, Path]) -> Path:
        path = Path(cache_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.cache_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    @staticmethod
    def read_sentence_block(path: T.Union[str, Path], summary: dict) -> str:
        """Seek to a cached byte span and read one block without replaying."""

        with open(path, "rb") as handle:
            handle.seek(int(summary["byte_start"]))
            raw = handle.read(int(summary["byte_end"]) - int(summary["byte_start"]))
        text = raw.decode("utf-8")
        return "\n".join(line for line in text.split("\n") if line != "")


class SourceArchive:
    """Mapping of archive source names to indexed sources."""

    def __init__(self, sources: T.Optional[T.Dict[str, IndexedSource]] = None):
        self.sources: T.Dict[str, IndexedSource] = sources or {}

    @classmethod
    def from_files(cls, files: T.Mapping[str, T.Union[str, Path]]) -> "SourceArchive":
        sources: T.Dict[str, IndexedSource] = {}
        for name, path in files.items():
            path_obj = Path(path)
            text = path_obj.read_text(encoding="utf-8")
            sources[name] = parse_source_text(name, text, path=str(path_obj))
        return cls(sources)

    @classmethod
    def from_texts(cls, texts: T.Mapping[str, str]) -> "SourceArchive":
        return cls({name: parse_source_text(name, text) for name, text in texts.items()})

    def add_text(self, name: str, text: str, path: T.Optional[str] = None) -> IndexedSource:
        source = parse_source_text(name, text, path=path)
        self.sources[name] = source
        return source

    def get(self, name: str) -> IndexedSource:
        if name not in self.sources:
            raise UnresolvedRef(
                "unknown_source",
                f"archive has no source named {name!r}; known: {sorted(self.sources)}",
                {"source": name},
            )
        return self.sources[name]

    def meta(self) -> dict:
        return {
            name: {
                "path": source.path,
                "sentence_count": len(source.sentences),
                "sha256": hashlib.sha256((source.text or "").encode("utf-8")).hexdigest(),
            }
            for name, source in self.sources.items()
        }


def build_or_load_cache(
    name: str,
    source_path: T.Union[str, Path],
    cache_path: T.Union[str, Path],
    force_rebuild: bool = False,
) -> T.Tuple[IndexedSource, dict, bool]:
    """Build an index (and cache) once; reuse the cache when the file is unchanged.

    Returns the indexed source, the cache dict and whether the cache was reused.
    Querying a sentence afterwards uses byte spans, never a full replay.
    """

    source_path = Path(source_path)
    cache_path = Path(cache_path)
    file_sha = hashlib.sha256(source_path.read_bytes()).hexdigest()

    if not force_rebuild and cache_path.exists():
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
        if cached.get("source_sha256") == file_sha and cached.get("source") == name:
            source = parse_source_text(name, source_path.read_text(encoding="utf-8"), path=str(source_path))
            return source, cached, True

    source = parse_source_text(name, source_path.read_text(encoding="utf-8"), path=str(source_path))
    source.write_cache(cache_path)
    return source, source.cache_dict(), False


def query_cached_sentence(
    source_path: T.Union[str, Path], cache: dict, sentence_index: int
) -> dict:
    """Locate one sentence via the cache index and seek-read its exact block."""

    summary = cache["sentences"][sentence_index]
    block = IndexedSource.read_sentence_block(source_path, summary)
    return {
        "index": sentence_index,
        "sent_id": summary["sent_id"],
        "block": block,
        "start_line": summary["start_line"],
        "end_line": summary["end_line"],
        "byte_start": summary["byte_start"],
        "byte_end": summary["byte_end"],
    }
