"""
Whole-batch proofreading for CoNLL-U corpora with missing basic HEAD values.

Some exporters write CoNLL-U in which ordinary tokens are missing their basic ``HEAD``. They can
also emit a proofreading table that, for each original sentence id and original word id, records
the template marker used for the hole and the HEAD each candidate version of that marker would
select there. A marker must use one version across the whole batch, while the same version may
point at different words in different sentences.

This module verifies such a batch as a whole:

* every sentence must form a tree over its ordinary tokens, with exactly one root and no cycles;
* slots without a marker accept only the HEADs the table allows;
* existing HEADs, multiword rows, empty nodes, and DEPS are preserved and never changed.

The verification is exact. Each sentence contributes a local tree constraint over the marker
versions that occur in it. The batch is a constraint problem whose variables are markers and whose
constraints are sentences. Sentences sharing no marker are independent, so the solver decomposes
the batch into connected components; independent locally ambiguous slots therefore do not cause a
combinatorial blow-up. For each slot the result reports the HEADs that are confirmed (the same in
every completion) and those that remain possible. A candidate can be queried together with a
witness: one full-batch marker-version assignment and HEAD assignment that makes it valid, without
shipping every batch completion to a frontend.

When a batch has no completion, :meth:`BatchVerifier.verify` returns deletion-minimal conflicts.
Every conflict item points back to the original sentence, word, candidate versions, and table
source, and removing any single item from the core makes the remainder satisfiable.

The public entry points are :class:`ProofreadTable`, :class:`BatchVerifier`, and
:func:`verify_batch`.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
import csv
import io
import json
from typing import Optional

from pyconll.exception import CandidateError, TableError, UnsatisfiableError

ROOT = "0"
NO_MARKER = ""
ANY_VERSION = -1

__all__ = [
    "ANY_VERSION",
    "BatchResult",
    "BatchVerifier",
    "Candidate",
    "Conflict",
    "ConflictItem",
    "NO_MARKER",
    "ProofreadTable",
    "ROOT",
    "SentenceRecord",
    "SlotRule",
    "SlotStatus",
    "Witness",
    "WitnessHead",
    "WitnessTerm",
    "verify_batch",
]


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------


def _head(raw: object, where: str = "HEAD") -> Optional[str]:
    """Normalize a HEAD value, accepting integers, numeric strings, and ``_``/None for empty."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise TableError(f"{where} must be an integer or string, got {raw!r}.")
    if isinstance(raw, int):
        if raw < 0:
            raise TableError(f"{where} must be non-negative, got {raw}.")
        return str(raw)
    if isinstance(raw, str):
        value = raw.strip()
        if not value or value == "_":
            return None
        if not value.isdigit():
            raise TableError(f"{where} must be a numeric token id, got {raw!r}.")
        return str(int(value))
    raise TableError(f"{where} must be an integer or string, got {raw!r}.")


def _marker(raw: object) -> str:
    """Normalize a marker. None and the empty string both mean no marker."""
    if raw is None:
        return NO_MARKER
    if not isinstance(raw, str):
        raise TableError(f"Marker must be a string, got {raw!r}.")
    return raw.strip()


def _version(raw: object) -> int:
    """Normalize a version. ``*`` denotes a wildcard row."""
    if raw is None:
        return ANY_VERSION
    if isinstance(raw, bool):
        raise TableError(f"Version must be an integer, got {raw!r}.")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if text == "*":
            return ANY_VERSION
        if not text.isdigit():
            raise TableError(f"Version must be a non-negative integer, got {raw!r}.")
        value = int(text)
    else:
        raise TableError(f"Version must be an integer, got {raw!r}.")
    if value < 0 and value != ANY_VERSION:
        raise TableError(f"Version must be non-negative, got {value}.")
    return value


def _source(raw: object) -> Optional[str]:
    """Normalize optional provenance attached to a row."""
    if raw is None:
        return None
    if isinstance(raw, str):
        return raw.strip() or None
    if isinstance(raw, Mapping):
        return json.dumps(raw, ensure_ascii=False, sort_keys=True)
    return str(raw)


def _slot_text(sent_id: str, word_id: str) -> str:
    return f"{sent_id}/{word_id}"


# ---------------------------------------------------------------------------
# Table and records
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Candidate:
    """
    One proofreading row: the HEAD a marker version selects at one original slot.

    Attributes:
        sent_id: The original sentence id.
        word_id: The original word id.
        marker: The marker used at the slot.
        version: The marker version.
        head: The HEAD this version selects here.
        source: Optional provenance information.
    """

    sent_id: str
    word_id: str
    marker: str
    version: int
    head: str
    source: Optional[str] = None

    @property
    def slot(self) -> tuple[str, str]:
        """The original sentence id and word id."""
        return (self.sent_id, self.word_id)

    def to_dict(self) -> dict[str, object]:
        """Serialize the candidate to a JSON-compatible mapping."""
        result: dict[str, object] = {
            "sent_id": self.sent_id,
            "word_id": self.word_id,
            "marker": self.marker,
            "version": self.version,
            "head": self.head,
        }
        if self.source is not None:
            result["source"] = self.source
        return result


@dataclass(frozen=True, slots=True)
class SlotRule:
    """
    The proofreading rule for one ordinary token position.

    A slot either has no marker, in which case ``allowed`` lists its permitted HEADs, or it has a
    marker, in which case the candidate rows give the HEAD selected by each marker version.

    Attributes:
        sent_id: The original sentence id.
        word_id: The original word id.
        marker: The marker, or an empty string for a markerless slot.
        allowed: Permitted HEADs for a markerless slot.
        candidates: Candidate rows for a marker slot, in table order.
        preexisting: Whether the corpus already supplied a HEAD.
        sources: Provenance entries parallel to ``allowed``.
    """

    sent_id: str
    word_id: str
    marker: str = NO_MARKER
    allowed: tuple[str, ...] = ()
    candidates: tuple[Candidate, ...] = ()
    preexisting: bool = False
    sources: tuple[Optional[str], ...] = ()

    @property
    def slot(self) -> tuple[str, str]:
        """The original sentence id and word id."""
        return (self.sent_id, self.word_id)

    @property
    def has_marker(self) -> bool:
        """Whether this slot uses a marker."""
        return bool(self.marker)

    def versions(self) -> dict[int, frozenset[str]]:
        """
        Group this slot's candidate rows by version.

        Returns:
            A mapping from version to the HEADs that version may select here. A version can select
            several HEADs only when the table records several rows or a wildcard row for it.
        """
        grouped: dict[int, set[str]] = {}
        wildcard: set[str] = set()
        for candidate in self.candidates:
            if candidate.version == ANY_VERSION:
                wildcard.add(candidate.head)
            else:
                grouped.setdefault(candidate.version, set()).add(candidate.head)
        for heads in grouped.values():
            heads.update(wildcard)
        return {version: frozenset(heads) for version, heads in grouped.items()}

    def all_heads(self) -> frozenset[str]:
        """
        All HEADs this slot can ever take.

        Returns:
            The set of HEADs permitted by the rule.
        """
        if not self.marker:
            return frozenset(self.allowed)
        return frozenset(candidate.head for candidate in self.candidates)

    def source_for(self, head: str, version: Optional[int] = None) -> Optional[str]:
        """
        Find provenance for a candidate HEAD.

        Args:
            head: The candidate HEAD.
            version: The marker version, when known.

        Returns:
            The first matching source, if any.
        """
        for candidate in self.candidates:
            if candidate.head != head:
                continue
            if version is None or candidate.version in (version, ANY_VERSION):
                return candidate.source
        if not self.marker:
            for allowed, source in zip(self.allowed, self.sources):
                if allowed == head:
                    return source
        return None


@dataclass(frozen=True, slots=True)
class SentenceRecord:
    """
    One sentence as seen by the verifier.

    Attributes:
        sent_id: The original sentence id.
        token_ids: The original ordinary token ids in file order.
        existing: Existing HEAD values keyed by original token id. These are frozen.
        source: Optional provenance for the sentence.
    """

    sent_id: str
    token_ids: tuple[str, ...]
    existing: Mapping[str, str] = field(default_factory=dict)
    source: Optional[str] = None

    @classmethod
    def from_tokens(
        cls,
        sent_id: str,
        tokens: Iterable[object],
        *,
        existing: Optional[Mapping[str, object]] = None,
        source: Optional[str] = None,
    ) -> "SentenceRecord":
        """
        Build a record from token-like objects.

        Multiword tokens and empty nodes are skipped because they do not participate in the basic
        dependency tree. Any HEAD already present is retained.

        Args:
            sent_id: The original sentence id.
            tokens: Token objects with ``id`` and ``head`` attributes.
            existing: Additional existing HEADs keyed by token id.
            source: Optional provenance for the sentence.

        Returns:
            The sentence record.
        """
        ids: list[str] = []
        heads: dict[str, str] = {}
        for token in tokens:
            token_id = str(getattr(token, "id"))
            if _is_multiword(token_id) or _is_empty_node(token_id):
                continue
            ids.append(token_id)
            value = _head(getattr(token, "head", None), f"HEAD at {sent_id}/{token_id}")
            if value is not None:
                heads[token_id] = value
        for token_id, raw in (existing or {}).items():
            value = _head(raw, f"HEAD at {sent_id}/{token_id}")
            if value is not None:
                heads[str(token_id)] = value
        return cls(sent_id, tuple(ids), heads, source)


def _is_multiword(token_id: str) -> bool:
    return "-" in token_id


def _is_empty_node(token_id: str) -> bool:
    return "." in token_id


@dataclass(slots=True)
class _SlotEntry:
    """Mutable row storage used while a proofreading table is being assembled."""

    marker: str = NO_MARKER
    allowed: list[str] = field(default_factory=list)
    candidates: list[Candidate] = field(default_factory=list)
    preexisting: bool = False
    sources: list[Optional[str]] = field(default_factory=list)


class ProofreadTable:
    """
    A proofreading table keyed by original sentence id and word id.

    The table can be built in code or loaded from the exporter's JSON document, a JSON list of
    rows, a delimited export, a path, or an iterable of :class:`Candidate` and :class:`SlotRule`
    objects. All keys are original sentence and word ids.
    """

    __slots__ = ("_slots", "pins", "sources")

    def __init__(self) -> None:
        """Create an empty proofreading table."""
        self._slots: "OrderedDict[tuple[str, str], _SlotEntry]" = OrderedDict()
        self.pins: dict[str, tuple[int, ...]] = {}
        self.sources: dict[tuple[str, str], str] = {}

    @classmethod
    def load(cls, source: object) -> "ProofreadTable":
        """
        Load a proofreading table from a supported source.

        Args:
            source: A path, JSON text, parsed JSON document, row iterable, or table.

        Returns:
            The loaded table.

        Raises:
            TableError: If the source is malformed.
        """
        if isinstance(source, ProofreadTable):
            return source

        table = cls()
        if isinstance(source, (str, bytes)):
            text = source.decode("utf-8") if isinstance(source, bytes) else source
            path_text = _read_path(text)
            if path_text is not None:
                text = path_text
            if not text.strip():
                return table
            if text.lstrip().startswith(("{", "[")):
                table._load_json(text)
            else:
                table._load_delimited(text)
            return table

        if isinstance(source, Mapping):
            table._load_document(source)
            return table

        if isinstance(source, Iterable):
            for row in source:
                table._add_row_object(row)
            return table

        raise TableError(f"Unsupported proofreading table source: {type(source).__name__}.")

    def add_slot(
        self,
        sent_id: str,
        word_id: str,
        *,
        marker: Optional[str] = None,
        allowed: Iterable[object] = (),
        preexisting: bool = False,
        source: Optional[str] = None,
    ) -> None:
        """
        Add or extend a slot rule.

        Args:
            sent_id: The original sentence id.
            word_id: The original word id.
            marker: Optional marker for the slot.
            allowed: Permitted HEADs for a slot without a marker.
            preexisting: Whether the corpus already supplies a HEAD.
            source: Optional provenance information.
        """
        key = (str(sent_id), str(word_id))
        entry = self._entry(key)
        normalized_marker = _marker(marker)
        if normalized_marker:
            current = entry.marker
            if current and current != normalized_marker:
                raise TableError(
                    f"Slot {_slot_text(key[0], key[1])} has conflicting markers "
                    f"{current!r} and {normalized_marker!r}."
                )
            entry.marker = normalized_marker
        entry.preexisting = entry.preexisting or preexisting
        for raw in allowed:
            head = _head(raw, f"Allowed HEAD at {_slot_text(key[0], key[1])}")
            if head is None:
                continue
            if head not in entry.allowed:
                entry.allowed.append(head)
                entry.sources.append(_source(source))

    def add_candidate(
        self,
        sent_id: str,
        word_id: str,
        marker: str,
        version: object,
        head: object,
        source: Optional[str] = None,
    ) -> None:
        """
        Add one candidate row.

        Args:
            sent_id: The original sentence id.
            word_id: The original word id.
            marker: The marker.
            version: The version number, or ``*`` for a wildcard.
            head: The HEAD selected by the version at this slot.
            source: Optional provenance information.
        """
        key = (str(sent_id), str(word_id))
        normalized_marker = _marker(marker)
        if not normalized_marker:
            raise TableError(f"Candidate at {_slot_text(key[0], key[1])} has no marker.")
        value = _head(head, f"Candidate HEAD at {_slot_text(key[0], key[1])}")
        if value is None:
            raise TableError(f"Candidate at {_slot_text(key[0], key[1])} has no HEAD.")

        entry = self._entry(key)
        current = entry.marker
        if current and current != normalized_marker:
            raise TableError(
                f"Slot {_slot_text(key[0], key[1])} has conflicting markers "
                f"{current!r} and {normalized_marker!r}."
            )
        entry.marker = normalized_marker
        entry.candidates.append(
            Candidate(key[0], key[1], normalized_marker, _version(version), value, _source(source))
        )

    def add_row(
        self,
        sent_id: str,
        word_id: str,
        marker: str,
        version: object,
        head: object,
        source: Optional[str] = None,
    ) -> None:
        """Alias for :meth:`add_candidate`."""
        self.add_candidate(sent_id, word_id, marker, version, head, source)

    def pin(self, marker: str, *versions: object) -> None:
        """
        Restrict a marker to the given versions.

        Pins are separate from candidate rows so they remain identifiable in conflict evidence.
        They are useful when a recheck confirms a marker version from an independent record.

        Args:
            marker: The marker to pin.
            versions: The allowed versions.
        """
        normalized = _marker(marker)
        if not normalized:
            raise TableError("Cannot pin an empty marker.")
        values = tuple(_version(value) for value in versions)
        if not values:
            raise TableError(f"Pin for marker {normalized!r} needs at least one version.")
        self.pins[normalized] = values

    def extend(self, other: "ProofreadTable") -> "ProofreadTable":
        """
        Return a new table containing both tables' rows.

        Identical rows are deduplicated. Contradictory rows for the same slot and version are
        retained, so the conflict remains traceable rather than being silently overwritten.

        Args:
            other: The table to append.

        Returns:
            The merged table.
        """
        result = ProofreadTable()
        for table in (self, other):
            for rule in table.rules():
                result.add_slot(
                    rule.sent_id,
                    rule.word_id,
                    marker=rule.marker,
                    allowed=rule.allowed,
                    preexisting=rule.preexisting,
                    source=rule.sources[0] if rule.sources else None,
                )
                for candidate in rule.candidates:
                    result.add_candidate(
                        candidate.sent_id,
                        candidate.word_id,
                        candidate.marker,
                        candidate.version,
                        candidate.head,
                        candidate.source,
                    )
            for marker, versions in table.pins.items():
                existing = result.pins.get(marker)
                if existing is None:
                    result.pins[marker] = versions
                else:
                    common = tuple(value for value in existing if value in versions)
                    result.pins[marker] = common or existing + tuple(
                        value for value in versions if value not in existing
                    )
        for slot, source in other.sources.items():
            result.sources.setdefault(slot, source)
        return result

    def rules(self) -> list[SlotRule]:
        """
        Materialize the table into slot rules.

        Returns:
            The slot rules in first-seen order.
        """
        return [
            SlotRule(
                sent_id=key[0],
                word_id=key[1],
                marker=entry.marker,
                allowed=tuple(entry.allowed),
                candidates=tuple(entry.candidates),
                preexisting=entry.preexisting,
                sources=tuple(entry.sources),
            )
            for key, entry in self._slots.items()
        ]

    def rows(self) -> Iterator[Candidate]:
        """
        Iterate over candidate rows in table order.

        Returns:
            An iterator over candidates.
        """
        for entry in self._slots.values():
            yield from entry.candidates

    def markers(self) -> dict[str, tuple[int, ...]]:
        """
        Return the candidate versions recorded for each marker.

        Returns:
            A mapping from marker to sorted versions.
        """
        versions: dict[str, set[int]] = {}
        for candidate in self.rows():
            if candidate.version != ANY_VERSION:
                versions.setdefault(candidate.marker, set()).add(candidate.version)
        return {marker: tuple(sorted(values)) for marker, values in versions.items()}

    def to_json(self) -> str:
        """
        Serialize the table to its JSON document form.

        Returns:
            The JSON document.
        """
        slots = []
        for rule in self.rules():
            slot: dict[str, object] = {
                "sent_id": rule.sent_id,
                "word_id": rule.word_id,
                "marker": rule.marker or None,
                "preexisting": rule.preexisting,
                "candidates": [candidate.to_dict() for candidate in rule.candidates],
            }
            if rule.allowed:
                slot["allowed"] = list(rule.allowed)
            slots.append(slot)
        document: dict[str, object] = {"table_version": 1, "slots": slots}
        if self.pins:
            document["pins"] = {marker: list(versions) for marker, versions in self.pins.items()}
        return json.dumps(document, ensure_ascii=False, indent=2)

    def _entry(self, key: tuple[str, str]) -> _SlotEntry:
        return self._slots.setdefault(key, _SlotEntry())

    def _add_row_object(self, row: object) -> None:
        if isinstance(row, Candidate):
            self.add_candidate(
                row.sent_id, row.word_id, row.marker, row.version, row.head, row.source
            )
            return
        if isinstance(row, SlotRule):
            self.add_slot(
                row.sent_id,
                row.word_id,
                marker=row.marker,
                allowed=row.allowed,
                preexisting=row.preexisting,
                source=row.sources[0] if row.sources else None,
            )
            for candidate in row.candidates:
                self.add_candidate(
                    candidate.sent_id,
                    candidate.word_id,
                    candidate.marker,
                    candidate.version,
                    candidate.head,
                    candidate.source,
                )
            return
        if isinstance(row, Mapping):
            self._add_mapping_row(row)
            return
        raise TableError(f"Unsupported proofreading row: {type(row).__name__}.")

    def _add_mapping_row(self, row: Mapping[str, object]) -> None:
        sent_id = _text_field(row, "sent_id", "sentence_id")
        word_id = _text_field(row, "word_id", "token_id", "word")
        marker = _marker(row.get("marker"))
        if "version" not in row:
            allowed = row.get("allowed", row.get("allowed_heads", row.get("heads", ())))
            if allowed is None:
                allowed = ()
            if isinstance(allowed, (str, bytes)):
                allowed = (allowed,)
            if not isinstance(allowed, Iterable):
                raise TableError(f"'allowed' for {sent_id}/{word_id} must be a list.")
            self.add_slot(
                sent_id,
                word_id,
                marker=marker,
                allowed=allowed,
                preexisting=bool(row.get("preexisting", False)),
                source=_source(row.get("source")),
            )
            return
        self.add_candidate(
            sent_id,
            word_id,
            marker,
            row.get("version"),
            row.get("head"),
            _source(row.get("source")),
        )

    def _load_json(self, text: str) -> None:
        try:
            document = json.loads(text)
        except json.JSONDecodeError as exc:
            raise TableError(f"Invalid proofreading table JSON: {exc}") from exc
        self._load_document(document)

    def _load_document(self, document: object) -> None:
        if isinstance(document, list):
            for row in document:
                if not isinstance(row, Mapping):
                    raise TableError("Each proofreading row must be an object.")
                self._add_mapping_row(row)
            return
        if not isinstance(document, Mapping):
            raise TableError("A proofreading table must be a JSON object or list.")

        pins = document.get("pins", document.get("marker_versions"))
        if pins is not None:
            if not isinstance(pins, Mapping):
                raise TableError("'pins' must be an object.")
            for marker, versions in pins.items():
                if isinstance(versions, (str, bytes, int)):
                    values: Iterable[object] = (versions,)
                else:
                    values = versions  # type: ignore[assignment]
                self.pin(str(marker), *values)

        if "slots" in document:
            slots = document["slots"]
            if not isinstance(slots, list):
                raise TableError("'slots' must be a list.")
            for slot in slots:
                if not isinstance(slot, Mapping):
                    raise TableError("Each slot entry must be an object.")
                self._add_document_slot(slot)
            return

        rows = document.get("rows", [])
        if not isinstance(rows, list):
            raise TableError("'rows' must be a list.")
        for row in rows:
            if not isinstance(row, Mapping):
                raise TableError("Each proofreading row must be an object.")
            self._add_mapping_row(row)

    def _add_document_slot(self, slot: Mapping[str, object]) -> None:
        sent_id = _text_field(slot, "sent_id", "sentence_id")
        word_id = _text_field(slot, "word_id", "token_id", "word")
        marker = _marker(slot.get("marker"))
        allowed = slot.get("allowed", slot.get("allowed_heads", ()))
        if allowed is None:
            allowed = ()
        if isinstance(allowed, (str, bytes)):
            allowed = (allowed,)
        if not isinstance(allowed, Iterable):
            raise TableError(f"'allowed' for {sent_id}/{word_id} must be a list.")
        self.add_slot(
            sent_id,
            word_id,
            marker=marker,
            allowed=allowed,
            preexisting=bool(slot.get("preexisting", False)),
            source=_source(slot.get("source")),
        )
        candidates = slot.get("candidates", slot.get("rows", ()))
        if candidates is None:
            candidates = ()
        if not isinstance(candidates, Iterable) or isinstance(candidates, (str, bytes)):
            raise TableError(f"'candidates' for {sent_id}/{word_id} must be a list.")
        for candidate in candidates:
            if not isinstance(candidate, Mapping):
                raise TableError(f"Candidate for {sent_id}/{word_id} must be an object.")
            self.add_candidate(
                sent_id,
                word_id,
                marker or _marker(candidate.get("marker")),
                candidate.get("version"),
                candidate.get("head"),
                _source(candidate.get("source")) or _source(slot.get("source")),
            )

    def _load_delimited(self, text: str) -> None:
        lines = [
            line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")
        ]
        if not lines:
            return
        delimiter = "\t" if "\t" in lines[0] else ("," if "," in lines[0] else ";")
        rows = list(csv.reader(io.StringIO("\n".join(lines)), delimiter=delimiter))
        aliases = {
            "sentence_id": "sent_id",
            "sentence": "sent_id",
            "token_id": "word_id",
            "word": "word_id",
        }
        header = [aliases.get(cell.strip().lower(), cell.strip().lower()) for cell in rows[0]]
        if "sent_id" in header or "word_id" in header:
            for missing in ("sent_id", "word_id"):
                if missing not in header:
                    raise TableError(f"Missing required column {missing!r}.")
            body = rows[1:]
        else:
            header = ["sent_id", "word_id", "marker", "version", "head", "source"]
            body = rows
        for cells in body:
            if not cells:
                continue
            row = dict(zip(header, cells))
            self._add_mapping_row(row)


def _text_field(row: Mapping[str, object], *names: str) -> str:
    for name in names:
        value = row.get(name)
        if isinstance(value, (str, int)) and not isinstance(value, bool):
            text = str(value).strip()
            if text:
                return text
    raise TableError(f"Missing required field {' or '.join(names)}.")


def _read_path(text: str) -> Optional[str]:
    if "\n" in text or not text.strip():
        return None
    try:
        from pathlib import Path  # pylint: disable=import-outside-toplevel

        path = Path(text)
        if path.is_file():
            return path.read_text(encoding="utf-8")
    except OSError:
        return None
    return None


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WitnessTerm:
    """
    One marker version assignment in a witness completion.

    Attributes:
        marker: The marker.
        version: The selected version.
        source: Optional provenance for the supporting table rows.
    """

    marker: str
    version: int
    source: Optional[str] = None

    def to_dict(self) -> dict[str, object]:
        """Serialize the term to a JSON-compatible mapping."""
        result: dict[str, object] = {"marker": self.marker, "version": self.version}
        if self.source is not None:
            result["source"] = self.source
        return result


@dataclass(frozen=True, slots=True)
class WitnessHead:
    """
    One resolved HEAD in a witness completion.

    Attributes:
        sent_id: The original sentence id.
        word_id: The original word id.
        head: The HEAD token id.
        marker: The marker at the slot, or an empty string.
        version: The selected marker version, or None.
        source: Optional provenance for the table row.
    """

    sent_id: str
    word_id: str
    head: str
    marker: str = NO_MARKER
    version: Optional[int] = None
    source: Optional[str] = None

    @property
    def slot(self) -> tuple[str, str]:
        """The original sentence id and word id."""
        return (self.sent_id, self.word_id)

    def to_dict(self) -> dict[str, object]:
        """Serialize the head to a JSON-compatible mapping."""
        result: dict[str, object] = {
            "sent_id": self.sent_id,
            "word_id": self.word_id,
            "head": self.head,
        }
        if self.marker:
            result["marker"] = self.marker
        if self.version is not None:
            result["version"] = self.version
        if self.source is not None:
            result["source"] = self.source
        return result


@dataclass(frozen=True, slots=True)
class Witness:
    """
    One full-batch completion that supports a candidate or a confirmed slot.

    Attributes:
        assignments: Marker versions used by the completion.
        heads: HEAD values for every ordinary slot in the batch, including frozen ones.
        sent_ids: The sentence ids covered by the completion.
    """

    assignments: tuple[WitnessTerm, ...] = ()
    heads: tuple[WitnessHead, ...] = ()
    sent_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        """Serialize the witness to a JSON-compatible mapping."""
        return {
            "sent_ids": list(self.sent_ids),
            "assignments": [term.to_dict() for term in self.assignments],
            "heads": [head.to_dict() for head in self.heads],
        }


@dataclass(frozen=True, slots=True)
class ConflictItem:
    """
    One piece of proofreading evidence in a minimal conflict.

    An item is either a slot rule (with its marker candidates or allowed HEADs), an already
    present HEAD, or a marker-version pin. The ``sent_id`` and ``word_id`` fields point back to the
    original sentence and word; candidate rows retain their table ``source``.

    Attributes:
        kind: ``slot``, ``existing_head``, or ``marker_versions``.
        sent_id: The original sentence id, or an empty string for a marker pin.
        word_id: The original word id, or an empty string for a marker pin.
        marker: The marker, when applicable.
        versions: Candidate versions and their HEADs, for a slot.
        allowed: Allowed HEADs for a markerless slot.
        head: The HEAD for an existing-HEAD item.
        pinned: The pinned versions for a marker-pin item.
        sources: Provenance strings parallel to ``versions`` or ``allowed``.
    """

    kind: str
    sent_id: str = ""
    word_id: str = ""
    marker: str = NO_MARKER
    versions: Mapping[int, tuple[str, ...]] = field(default_factory=dict)
    allowed: tuple[str, ...] = ()
    head: Optional[str] = None
    pinned: tuple[int, ...] = ()
    sources: Mapping[str, Optional[str]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        """Serialize the item to a JSON-compatible mapping."""
        result: dict[str, object] = {"kind": self.kind}
        if self.kind == "marker_versions":
            result["marker"] = self.marker
            result["versions"] = list(self.pinned)
            return result
        result["sent_id"] = self.sent_id
        result["word_id"] = self.word_id
        if self.marker:
            result["marker"] = self.marker
        if self.kind == "existing_head":
            result["head"] = self.head
        else:
            if self.versions:
                result["candidates"] = {
                    str(version): list(heads) for version, heads in self.versions.items()
                }
            if self.allowed:
                result["allowed"] = list(self.allowed)
        if self.sources:
            result["sources"] = dict(self.sources)
        return result


@dataclass(frozen=True, slots=True)
class Conflict:
    """
    A deletion-minimal set of proofreading facts that cannot all hold together.

    Every item is necessary: removing any single item leaves a satisfiable remainder. The items
    identify the original sentence, word, marker, candidate versions, and table sources, so a
    reviewer can trace the conflict back to the corpus and the proofreading table.

    Attributes:
        kind: A short machine-readable conflict category.
        detail: A human-readable explanation.
        items: The minimal core.
        sent_ids: The original sentence ids referenced by the core.
    """

    kind: str
    detail: str
    items: tuple[ConflictItem, ...]
    sent_ids: tuple[str, ...] = ()

    @property
    def minimal(self) -> bool:
        """Conflict cores produced by this module are always deletion-minimal."""
        return True

    def to_dict(self) -> dict[str, object]:
        """Serialize the conflict to a JSON-compatible mapping."""
        return {
            "kind": self.kind,
            "detail": self.detail,
            "sent_ids": list(self.sent_ids),
            "minimal": True,
            "items": [item.to_dict() for item in self.items],
        }


@dataclass(frozen=True, slots=True)
class SlotStatus:
    """
    Verification result for one ordinary token slot.

    Attributes:
        sent_id: The original sentence id.
        word_id: The original word id.
        confirmed: The single HEAD that holds in every completion, or None if unresolved.
        possible: The sorted distinct HEADs across completions.
        marker: The marker at the slot, or an empty string.
        preexisting: Whether the corpus already supplied this HEAD.
        witness: A witness for the confirmed HEAD, if confirmed.
        reason: A short explanation when the slot is unresolved.
    """

    sent_id: str
    word_id: str
    confirmed: Optional[str]
    possible: tuple[str, ...]
    marker: str = NO_MARKER
    preexisting: bool = False
    witness: Optional[Witness] = None
    reason: Optional[str] = None

    @property
    def slot(self) -> tuple[str, str]:
        """The original sentence id and word id."""
        return (self.sent_id, self.word_id)

    @property
    def is_confirmed(self) -> bool:
        """Whether the slot has exactly one possible HEAD."""
        return self.confirmed is not None

    def to_dict(self) -> dict[str, object]:
        """Serialize the status to a JSON-compatible mapping."""
        result: dict[str, object] = {
            "sent_id": self.sent_id,
            "word_id": self.word_id,
            "status": "confirmed" if self.confirmed is not None else "ambiguous",
            "confirmed": self.confirmed,
            "possible": list(self.possible),
        }
        if self.marker:
            result["marker"] = self.marker
        if self.witness is not None:
            result["witness"] = self.witness.to_dict()
        if self.reason is not None:
            result["reason"] = self.reason
        return result


@dataclass(frozen=True, slots=True)
class BatchResult:
    """
    The result of verifying a batch.

    Attributes:
        satisfiable: Whether at least one global completion exists.
        slots: Per-slot statuses, keyed by original sentence id and word id.
        conflicts: Deletion-minimal conflicts when the batch is unsatisfiable.
        completions: Global completions, only when explicitly requested.
        markers: For each marker, the versions that occur in at least one completion.
    """

    satisfiable: bool
    slots: Mapping[tuple[str, str], SlotStatus]
    conflicts: tuple[Conflict, ...] = ()
    completions: Optional[tuple[Mapping[str, int], ...]] = None
    markers: Mapping[str, tuple[int, ...]] = field(default_factory=dict)
    _witnesses: Mapping[tuple[str, str, str], Witness] = field(
        default_factory=dict, repr=False, compare=False
    )
    _witness_factory: Optional[Callable[[str, str, str], Optional[Witness]]] = field(
        default=None, repr=False, compare=False
    )
    _cached_witnesses: dict[tuple[str, str, str], Witness] = field(
        default_factory=dict, repr=False, compare=False
    )

    def status(self, sent_id: str, word_id: str) -> SlotStatus:
        """
        Look up one slot by original sentence and word id.

        Args:
            sent_id: The original sentence id.
            word_id: The original word id.

        Returns:
            The slot status.

        Raises:
            KeyError: If the slot is not in the batch.
        """
        return self.slots[(str(sent_id), str(word_id))]

    def witness_for(self, sent_id: str, word_id: str, head: object) -> Witness:
        """
        Return a full-batch witness that resolves a slot to a candidate HEAD.

        Witnesses for candidates are built on demand from the component solutions, so the caller
        only pays for the candidate being inspected and never receives every batch completion.

        Args:
            sent_id: The original sentence id.
            word_id: The original word id.
            head: The candidate HEAD.

        Returns:
            One full-batch completion supporting the candidate.

        Raises:
            KeyError: If the slot is not in the batch.
            CandidateError: If the HEAD is not possible for the slot.
            UnsatisfiableError: If the batch has no completion.
        """
        status = self.status(sent_id, word_id)
        normalized = _head(head)
        location = _slot_text(str(sent_id), str(word_id))
        if normalized is None or normalized not in status.possible:
            raise CandidateError(
                f"HEAD {head!r} is not a possible candidate for {location}."
            )
        if not self.satisfiable:
            raise UnsatisfiableError("The batch has no completion, so no witness is available.")

        key = (str(sent_id), str(word_id), normalized)
        if key in self._cached_witnesses:
            return self._cached_witnesses[key]
        witness = self._witnesses.get(key)
        if witness is None and status.witness is not None and status.confirmed == normalized:
            witness = status.witness
        if witness is None and self._witness_factory is not None:
            witness = self._witness_factory(*key)
        if witness is None:
            raise CandidateError(
                f"No witness is available for {location} -> {normalized}."
            )
        self._cached_witnesses[key] = witness
        return witness

    def confirmed_heads(self) -> dict[tuple[str, str], str]:
        """
        Return only the confirmed HEADs.

        An unsatisfiable batch deliberately yields an empty mapping: there are no edges that can
        be treated as ready for import.

        Returns:
            A mapping from ``(sent_id, word_id)`` to the confirmed HEAD.
        """
        if not self.satisfiable:
            return {}
        return {
            key: status.confirmed
            for key, status in self.slots.items()
            if status.confirmed is not None
        }

    def ambiguous_slots(self) -> dict[tuple[str, str], tuple[str, ...]]:
        """
        Return slots that still have more than one possible HEAD.

        Returns:
            A mapping from ``(sent_id, word_id)`` to the sorted possible HEADs.
        """
        return {
            key: status.possible for key, status in self.slots.items() if status.confirmed is None
        }

    def require_satisfiable(self) -> "BatchResult":
        """
        Return this result when satisfiable, otherwise raise.

        Returns:
            This result.

        Raises:
            UnsatisfiableError: If the batch has no completion.
        """
        if not self.satisfiable:
            raise UnsatisfiableError(
                "The batch has no completion; see 'conflicts' for a minimal explanation."
            )
        return self

    def apply_confirmed(self, sentences: Iterable[object]) -> int:
        """
        Write confirmed HEADs back onto parsed CoNLL-U sentences.

        Only the confirmed edges are written. Slots that are still ambiguous are left exactly as
        they were; existing HEADs, multiword rows, empty nodes, and DEPS are not touched. This
        refuses to act on an unsatisfiable batch so a caller cannot accidentally import edges from
        a batch with no completion.

        Args:
            sentences: Sentence objects with a ``sent_id`` in ``meta`` and tokens with ``id`` and
                ``head`` attributes.

        Returns:
            The number of HEAD values written.

        Raises:
            UnsatisfiableError: If the batch has no completion.
            KeyError: If a sentence id is not part of the batch.
        """
        if not self.satisfiable:
            raise UnsatisfiableError(
                "The batch has no completion; refusing to write any HEAD values."
            )

        written = 0
        for sentence in sentences:
            meta = getattr(sentence, "meta", {})
            sent_id_value = meta.get("sent_id") if isinstance(meta, Mapping) else None
            if sent_id_value is None:
                continue
            sent_id = str(sent_id_value)
            for token in getattr(sentence, "tokens", ()):
                token_id = str(getattr(token, "id"))
                if _is_multiword(token_id) or _is_empty_node(token_id):
                    continue
                status = self.slots.get((sent_id, token_id))
                if status is None or status.confirmed is None:
                    continue
                if getattr(token, "head", None) == status.confirmed:
                    continue
                token.head = status.confirmed
                written += 1
        return written

    def to_dict(self) -> dict[str, object]:
        """Serialize the result to a JSON-compatible mapping."""
        result: dict[str, object] = {
            "satisfiable": self.satisfiable,
            "markers": {marker: list(values) for marker, values in self.markers.items()},
            "slots": [status.to_dict() for status in self.slots.values()],
            "conflicts": [conflict.to_dict() for conflict in self.conflicts],
        }
        if self.completions is not None:
            result["completions"] = [dict(completion) for completion in self.completions]
        return result


# ---------------------------------------------------------------------------
# Tree feasibility
# ---------------------------------------------------------------------------


def _arborescence(n: int, root: int, edges: Sequence[tuple[int, int]]) -> Optional[dict[int, int]]:
    """
    Find a spanning arborescence rooted at ``root`` using Edmonds' algorithm.

    Args:
        n: The number of nodes, indexed from zero.
        root: The root node index.
        edges: Directed parent-to-child edges.

    Returns:
        A mapping from each non-root node to its parent, or None if no arborescence exists.
    """
    next_id = n

    def recurse(
        nodes: frozenset[int], root_node: int, current_edges: Sequence[tuple[int, int]]
    ) -> Optional[dict[int, int]]:
        nonlocal next_id

        incoming: dict[int, int] = {}
        for parent, child in current_edges:
            if child == root_node or child not in nodes or parent not in nodes:
                continue
            incoming.setdefault(child, parent)
        if any(node not in incoming for node in nodes if node != root_node):
            return None

        parent_of = {child: incoming[child] for child in nodes if child != root_node}
        state = {node: 0 for node in nodes}
        cycle: Optional[list[int]] = None
        for start in nodes:
            if state[start] != 0:
                continue
            path: list[int] = []
            position: dict[int, int] = {}
            node = start
            while node != root_node and state.get(node, 0) == 0:
                state[node] = 1
                position[node] = len(path)
                path.append(node)
                node = parent_of[node]
            if node in position:
                cycle = path[position[node] :]
                break
            for visited in path:
                state[visited] = 2
        if cycle is None:
            return parent_of

        cycle_set = set(cycle)
        contracted = next_id
        next_id += 1
        reduced_nodes = frozenset((nodes - cycle_set) | {contracted})
        reduced_edges: list[tuple[int, int]] = []
        representatives: dict[tuple[int, int], tuple[int, int]] = {}
        for parent, child in current_edges:
            if parent not in nodes or child not in nodes:
                continue
            reduced_parent = contracted if parent in cycle_set else parent
            reduced_child = contracted if child in cycle_set else child
            if reduced_parent == reduced_child:
                continue
            key = (reduced_parent, reduced_child)
            if key not in representatives:
                representatives[key] = (parent, child)
                reduced_edges.append(key)

        solution = recurse(reduced_nodes, root_node, reduced_edges)
        if solution is None:
            return None

        result = dict(incoming)
        entry_child: Optional[int] = None
        if contracted in solution:
            parent, child = representatives[(solution[contracted], contracted)]
            entry_child = child
            result[child] = parent
        for node in cycle_set:
            if node != entry_child:
                result[node] = incoming[node]
        for node in nodes - cycle_set:
            if node == root_node:
                continue
            parent, child = representatives[(solution[node], node)]
            if child != node:
                return None
            result[node] = parent
        return result

    return recurse(frozenset(range(n)), root, list(edges))


def _tree_from_domains(
    token_ids: Sequence[str],
    domain: Mapping[str, frozenset[str]],
    fixed: Optional[Mapping[str, str]] = None,
) -> Optional[dict[str, str]]:
    """
    Construct one tree from per-token HEAD domains.

    Every singleton domain is fixed automatically: an existing HEAD, a single allowed HEAD, or a
    marker version with one candidate HEAD cannot be changed just because another root would also
    work. This is what keeps frozen roots frozen.

    Args:
        token_ids: The ordinary token ids in file order.
        domain: The allowed HEADs per token id.
        fixed: Optional additional HEAD values to force, keyed by token id.

    Returns:
        A mapping from token id to HEAD, or None if no such tree exists.
    """
    if not token_ids:
        return {}

    index = {token_id: position for position, token_id in enumerate(token_ids)}
    forced: dict[str, str] = {
        token_id: next(iter(heads))
        for token_id, heads in domain.items()
        if len(heads) == 1
    }
    for token_id, head in (fixed or {}).items():
        if token_id not in index:
            return None
        forced[token_id] = head
    for token_id, head in forced.items():
        if head != ROOT and head not in domain.get(token_id, frozenset()):
            return None

    fixed_roots = [token_id for token_id, head in forced.items() if head == ROOT]
    if len(fixed_roots) > 1:
        return None
    candidates = fixed_roots if fixed_roots else [
        token_id for token_id in token_ids if ROOT in domain[token_id]
    ]

    for candidate in candidates:
        if candidate not in index:
            continue
        if candidate in forced and forced[candidate] != ROOT:
            continue
        edges = []
        for child in token_ids:
            if child == candidate:
                continue
            heads = (forced[child],) if child in forced else domain[child]
            for parent in heads:
                if parent == ROOT:
                    continue
                if parent in index and parent != child:
                    edges.append((index[parent], index[child]))
        parents = _arborescence(len(token_ids), index[candidate], edges)
        if parents is None:
            continue
        result = {candidate: ROOT}
        for child_index, parent_index in parents.items():
            result[token_ids[child_index]] = token_ids[parent_index]
        if any(token_id not in result for token_id in token_ids):
            continue
        return result
    return None


def _feasible_heads(
    token_ids: Sequence[str], domain: Mapping[str, frozenset[str]]
) -> dict[str, frozenset[str]]:
    """
    Project per-token HEAD domains onto the HEADs that occur in some tree.

    Args:
        token_ids: The ordinary token ids in file order.
        domain: The allowed HEADs per token id.

    Returns:
        The feasible HEADs per token id.
    """
    result: dict[str, set[str]] = {token_id: set() for token_id in token_ids}
    for token_id in token_ids:
        for head in domain[token_id]:
            if _tree_from_domains(token_ids, domain, {token_id: head}) is not None:
                result[token_id].add(head)
    return {token_id: frozenset(heads) for token_id, heads in result.items()}


# ---------------------------------------------------------------------------
# Compiled sentence and component solver
# ---------------------------------------------------------------------------


class _CompiledSentence:
    """
    A sentence with its proofreading rules compiled into a version-aware tree constraint.

    For a marker version assignment the slot domains are determined, and a tree either exists or
    not. ``tree`` returns one representative tree and caches repeated queries.
    """

    __slots__ = ("record", "rules", "scope", "_versions", "_cache", "_base_ok")

    def __init__(
        self,
        record: SentenceRecord,
        rules: Mapping[tuple[str, str], SlotRule],
    ) -> None:
        self.record = record
        self.rules = {
            token_id: rule
            for token_id in record.token_ids
            if (rule := rules.get((record.sent_id, token_id))) is not None
        }
        self.scope = tuple(
            sorted(
                {
                    rule.marker
                    for token_id, rule in self.rules.items()
                    if rule.marker and token_id not in record.existing
                }
            )
        )
        self._versions = {
            token_id: rule.versions()
            for token_id, rule in self.rules.items()
            if rule.marker and token_id not in record.existing
        }
        self._cache: dict[
            tuple[tuple[int, ...], Optional[tuple[str, str]]], Optional[dict[str, str]]
        ] = {}
        self._base_ok: Optional[bool] = None

    def base_ok(self) -> bool:
        """
        Whether the version-independent part of the sentence can form a tree.

        This is True when every marker slot is opened to all its candidate HEADs and a tree still
        exists. A False result means no marker version can rescue the sentence.

        Returns:
            True when the sentence is structurally viable.
        """
        if self._base_ok is None:
            domain: dict[str, frozenset[str]] = {}
            for token_id in self.record.token_ids:
                existing = self.record.existing.get(token_id)
                rule = self.rules.get(token_id)
                if existing is not None:
                    domain[token_id] = frozenset((existing,))
                elif rule is None:
                    domain[token_id] = frozenset(self.record.token_ids) | {ROOT}
                else:
                    domain[token_id] = rule.all_heads()
            self._base_ok = _tree_from_domains(self.record.token_ids, domain) is not None
        return self._base_ok

    def domains(
        self, assignment: Mapping[str, int], fixed: Optional[tuple[str, str]] = None
    ) -> Optional[dict[str, frozenset[str]]]:
        """
        Build the per-token HEAD domains for a version assignment.

        Args:
            assignment: The selected versions for the markers in scope.
            fixed: An optional ``(word, head)`` restriction.

        Returns:
            The domains, or None when a selected marker version has no candidate at a slot.

        Raises:
            KeyError: If a marker in scope has no selected version.
        """
        domains: dict[str, frozenset[str]] = {}
        for token_id in self.record.token_ids:
            existing = self.record.existing.get(token_id)
            if existing is not None:
                domains[token_id] = frozenset((existing,))
                continue
            rule = self.rules.get(token_id)
            if rule is None:
                # A token with no evidence at all is unconstrained by the table.
                domains[token_id] = frozenset(self.record.token_ids) | {ROOT}
            elif not rule.marker:
                domains[token_id] = frozenset(rule.allowed)
            else:
                version = assignment[rule.marker]
                heads = self._versions[token_id].get(version, frozenset())
                if not heads:
                    return None
                domains[token_id] = heads
        if fixed is not None:
            word, head = fixed
            if word not in domains:
                return None
            domains[word] = frozenset((head,))
        return domains

    def feasible(
        self,
        assignment: Mapping[str, int],
        fixed: Optional[tuple[str, str]] = None,
    ) -> bool:
        """
        Whether the sentence has a tree for the assignment.

        Args:
            assignment: The selected versions.
            fixed: An optional ``(word, head)`` restriction.

        Returns:
            True when a tree exists.
        """
        return self.tree(assignment, fixed) is not None

    def tree(
        self,
        assignment: Mapping[str, int],
        fixed: Optional[tuple[str, str]] = None,
    ) -> Optional[dict[str, str]]:
        """
        Construct one tree for the assignment.

        Args:
            assignment: The selected versions.
            fixed: An optional ``(word, head)`` restriction.

        Returns:
            A mapping from token id to HEAD, or None.
        """
        key = (tuple(assignment.get(marker, -1) for marker in self.scope), fixed)
        cached = self._cache.get(key)
        if cached is not None or key in self._cache:
            return cached
        domains = self.domains(assignment, fixed)
        result = None if domains is None else _tree_from_domains(self.record.token_ids, domains)
        self._cache[key] = result
        return result

    def possible_heads(self, assignment: Mapping[str, int]) -> dict[str, frozenset[str]]:
        """
        The HEADs each slot can take in some tree for the assignment.

        Args:
            assignment: The selected versions.

        Returns:
            The feasible HEADs per token id.
        """
        domains = self.domains(assignment)
        if domains is None:
            return {token_id: frozenset() for token_id in self.record.token_ids}
        return _feasible_heads(self.record.token_ids, domains)


class _ComponentSolver:
    """
    Solves the marker-version constraint for one connected component.

    The solver enumerates satisfying marker assignments with constraint propagation. Components
    are expected to be small in proofreading batches: independent ambiguous slots do not share
    markers and therefore land in different components.
    """

    __slots__ = ("sentences", "markers", "domains", "_base_ok", "_head_cache")

    def __init__(
        self,
        sentences: Sequence[_CompiledSentence],
        domains: Mapping[str, Sequence[int]],
    ) -> None:
        self.sentences = list(sentences)
        scope = {
            marker for sentence in self.sentences for marker in sentence.scope
        }
        self.markers = tuple(sorted(scope))
        self.domains = {
            marker: tuple(sorted(domains.get(marker, ()))) for marker in self.markers
        }
        self._head_cache: dict[tuple[str, str], frozenset[str]] = {}
        self._base_ok = all(sentence.base_ok() for sentence in self.sentences)

    def solve(
        self,
        *,
        fixed: Optional[tuple[str, str, str]] = None,
        assumptions: Optional[Mapping[str, int]] = None,
        limit: int = 1,
    ) -> list[dict[str, int]]:
        """
        Find satisfying assignments.

        Args:
            fixed: An optional ``(sent_id, word_id, head)`` restriction.
            assumptions: Optional fixed marker versions.
            limit: The maximum number of assignments to return.

        Returns:
            The satisfying assignments found, up to ``limit``.
        """
        if not self._base_ok:
            return []
        assumptions = dict(assumptions or {})
        for marker, version in assumptions.items():
            if marker in self.domains and version not in self.domains[marker]:
                return []

        sentence_fixed: dict[str, tuple[str, str]] = {}
        if fixed is not None:
            sent_id, word_id, head = fixed
            sentence_fixed[sent_id] = (word_id, head)

        scopes = {
            sentence.record.sent_id: sentence.scope for sentence in self.sentences
        }
        markers = [marker for marker in self.markers if marker not in assumptions]
        # Assign markers with the most constrained sentences first.
        frequency: dict[str, int] = {marker: 0 for marker in markers}
        for sentence in self.sentences:
            for marker in sentence.scope:
                if marker in frequency:
                    frequency[marker] += 1
        markers.sort(key=lambda marker: (-frequency[marker], marker))

        solutions: list[dict[str, int]] = []
        assignment: dict[str, int] = dict(assumptions)
        checked: set[str] = set()

        def all_scopes_ready() -> Iterable[_CompiledSentence]:
            for sentence in self.sentences:
                sent_id = sentence.record.sent_id
                if sent_id in checked:
                    continue
                if all(marker in assignment for marker in sentence.scope):
                    yield sentence

        def search(position: int) -> None:
            if len(solutions) >= limit:
                return
            for sentence in all_scopes_ready():
                if not sentence.feasible(assignment, sentence_fixed.get(sentence.record.sent_id)):
                    return
            if position == len(markers):
                solutions.append(dict(assignment))
                return
            marker = markers[position]
            for version in self.domains[marker]:
                assignment[marker] = version
                search(position + 1)
                del assignment[marker]
                if len(solutions) >= limit:
                    return

        search(0)
        return solutions

    def satisfiable(self) -> bool:
        """
        Whether the component has a completion.

        Returns:
            True when at least one assignment satisfies every sentence.
        """
        return bool(self.solve(limit=1))

    def marker_domains(self) -> dict[str, tuple[int, ...]]:
        """
        The versions of each marker that occur in some completion.

        Returns:
            A mapping from marker to feasible versions.
        """
        result: dict[str, list[int]] = {}
        for marker in self.markers:
            feasible = [
                version
                for version in self.domains[marker]
                if self.solve(assumptions={marker: version}, limit=1)
            ]
            result[marker] = feasible
        return {marker: tuple(values) for marker, values in result.items()}

    def possible_heads(self, sent_id: str, word_id: str) -> frozenset[str]:
        """
        The HEADs a slot can take in some completion of this component.

        Args:
            sent_id: The original sentence id.
            word_id: The original word id.

        Returns:
            The feasible HEADs.
        """
        key = (sent_id, word_id)
        cached = self._head_cache.get(key)
        if cached is not None:
            return cached
        sentence = next(item for item in self.sentences if item.record.sent_id == sent_id)
        rule = sentence.rules.get(word_id)
        existing = sentence.record.existing.get(word_id)
        if existing is not None:
            candidates: tuple[str, ...] = (existing,)
        elif rule is not None:
            candidates = tuple(sorted(rule.all_heads()))
        else:
            candidates = ()
        result = set()
        for head in candidates:
            if self.solve(fixed=(sent_id, word_id, head), limit=1):
                result.add(head)
        self._head_cache[key] = frozenset(result)
        return self._head_cache[key]

    def witness_heads(
        self, assignment: Mapping[str, int], fixed: Optional[tuple[str, str, str]] = None
    ) -> dict[str, dict[str, str]]:
        """
        Build one tree per sentence for an assignment.

        Args:
            assignment: The satisfying marker assignment.
            fixed: An optional ``(sent_id, word_id, head)`` restriction.

        Returns:
            A mapping from sentence id to that sentence's token-to-HEAD tree.
        """
        result: dict[str, dict[str, str]] = {}
        for sentence in self.sentences:
            local_fixed: Optional[tuple[str, str]] = None
            if fixed is not None and fixed[0] == sentence.record.sent_id:
                local_fixed = (fixed[1], fixed[2])
            tree = sentence.tree(assignment, local_fixed)
            if tree is None:
                return {}
            result[sentence.record.sent_id] = tree
        return result


# ---------------------------------------------------------------------------
# Batch compilation
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _Fact:
    """A removable proofreading fact used for conflict minimization."""

    kind: str
    sent_id: str
    word_id: str
    rule: Optional[SlotRule] = None
    existing: Optional[str] = None
    marker: str = NO_MARKER
    versions: tuple[int, ...] = ()


class BatchVerifier:
    """
    Verify a whole batch of sentences against its proofreading table.

    Args:
        table: The proofreading table. Any source accepted by :meth:`ProofreadTable.load`.
        sentences: Parsed CoNLL-U sentences, sentence records, a CoNLL-U string, a path, or a
            mapping from sentence id to token ids or records.
        existing_heads: Additional fixed HEAD values per sentence id.
        marker_versions: Optional marker pins in addition to those on the table. Values may be a
            single version or an iterable of versions.

    Raises:
        TableError: If the table references a slot that is not an ordinary token in the batch.
    """

    __slots__ = ("_records", "_rules", "_pins", "_sentences")

    def __init__(
        self,
        table: object,
        sentences: object,
        *,
        existing_heads: Optional[Mapping[str, Mapping[str, object]]] = None,
        marker_versions: Optional[Mapping[str, object]] = None,
    ) -> None:
        proofread = ProofreadTable.load(table)
        self._records = _coerce_sentences(sentences, existing_heads)
        self._rules = {rule.slot: rule for rule in proofread.rules()}
        self._pins = dict(proofread.pins)
        for marker, versions in (marker_versions or {}).items():
            if isinstance(versions, (str, bytes, int)) and not isinstance(versions, bool):
                values: Iterable[object] = (versions,)
            elif isinstance(versions, Iterable):
                values = versions
            else:
                raise TableError(f"Versions for marker {marker!r} must be an iterable.")
            self._pins[str(marker)] = tuple(_version(value) for value in values)

        known = {
            (record.sent_id, token_id)
            for record in self._records.values()
            for token_id in record.token_ids
        }
        unknown = sorted(set(self._rules) - known)
        if unknown:
            sent_id, word_id = unknown[0]
            location = _slot_text(sent_id, word_id)
            raise TableError(
                f"Proofreading slot {location} does not match an ordinary token."
            )

        self._sentences = self._compile(self._rules, frozen=self._existing_map())

    def verify(
        self,
        *,
        retain_witnesses: bool = True,
        max_completions: Optional[int] = None,
    ) -> BatchResult:
        """
        Verify the batch.

        Args:
            retain_witnesses: Whether to retain witnesses for candidates. Candidate witnesses are
                built lazily on lookup, so this does not enumerate global completions.
            max_completions: If given, enumerate at most this many global completions. This is
                never needed to confirm slots and can be exponential.

        Returns:
            The batch result.
        """
        domains = self._marker_domains(self._rules, self._pins)
        components = self._components(self._sentences, domains)
        solvers: list[tuple[list[_CompiledSentence], _ComponentSolver]] = []
        for sentences in components:
            solvers.append((sentences, _ComponentSolver(sentences, domains)))

        unsatisfied = [solver for _sentences, solver in solvers if not solver.satisfiable()]
        if unsatisfied:
            conflict = self._conflict(solvers)
            unsatisfiable_statuses = self._unsatisfiable_statuses(domains)
            return BatchResult(False, unsatisfiable_statuses, (conflict,), markers=domains)

        marker_possible: dict[str, set[int]] = {marker: set() for marker in domains}
        statuses: "OrderedDict[tuple[str, str], SlotStatus]" = OrderedDict()

        for sentences, solver in solvers:
            for marker, versions in solver.marker_domains().items():
                marker_possible.setdefault(marker, set()).update(versions)

            for sentence in sentences:
                sent_id = sentence.record.sent_id
                for token_id in sentence.record.token_ids:
                    rule = self._rules.get((sent_id, token_id))
                    possible = solver.possible_heads(sent_id, token_id)
                    if len(possible) == 1:
                        confirmed = next(iter(possible))
                        status = SlotStatus(
                            sent_id,
                            token_id,
                            confirmed,
                            (confirmed,),
                            marker=rule.marker if rule else NO_MARKER,
                            preexisting=sentence.record.existing.get(token_id) == confirmed,
                        )
                    else:
                        status = SlotStatus(
                            sent_id,
                            token_id,
                            None,
                            tuple(sorted(possible)),
                            marker=rule.marker if rule else NO_MARKER,
                            preexisting=bool(sentence.record.existing),
                            reason="multiple-valid-heads" if possible else "unsatisfiable",
                        )
                    statuses[(sent_id, token_id)] = status

        completions = None
        if max_completions is not None:
            completions = tuple(
                dict(item) for item in self._enumerate_completions(solvers, max_completions)
            )

        witness_factory: Optional[Callable[[str, str, str], Optional[Witness]]] = None
        if retain_witnesses:
            witness_factory = lambda sent_id, word_id, head: self._witness(
                solvers, sent_id, word_id, head
            )

        return BatchResult(
            True,
            statuses,
            markers={marker: tuple(sorted(values)) for marker, values in marker_possible.items()},
            completions=completions,
            _witness_factory=witness_factory,
        )

    # -- compilation ------------------------------------------------------

    def _existing_map(self) -> dict[tuple[str, str], str]:
        result = {}
        for record in self._records.values():
            for token_id, head in record.existing.items():
                result[(record.sent_id, token_id)] = head
        return result

    def _marker_domains(
        self,
        rules: Mapping[tuple[str, str], SlotRule],
        pins: Mapping[str, tuple[int, ...]],
    ) -> dict[str, tuple[int, ...]]:
        versions: dict[str, set[int]] = {}
        for rule in rules.values():
            if rule.marker:
                for version in rule.versions():
                    versions.setdefault(rule.marker, set()).add(version)
        for marker, values in pins.items():
            current = versions.get(marker)
            if current is None:
                versions[marker] = set(values)
            else:
                versions[marker] = current.intersection(values)
        return {
            marker: tuple(sorted(values))
            for marker, values in versions.items()
            if values
        }

    def _compile(
        self,
        rules: Mapping[tuple[str, str], SlotRule],
        *,
        frozen: Mapping[tuple[str, str], str],
    ) -> dict[str, _CompiledSentence]:
        result = {}
        for sent_id, record in self._records.items():
            existing = {
                token_id[1]: head
                for token_id, head in frozen.items()
                if token_id[0] == sent_id
            }
            effective = SentenceRecord(record.sent_id, record.token_ids, existing, record.source)
            filtered_rules = {
                slot: rule for slot, rule in rules.items() if slot[0] == sent_id
            }
            result[sent_id] = _CompiledSentence(effective, filtered_rules)
        return result

    @staticmethod
    def _components(
        sentences: Mapping[str, _CompiledSentence],
        domains: Mapping[str, tuple[int, ...]],
    ) -> list[list[_CompiledSentence]]:
        parent: dict[str, str] = {}

        def find(node: str) -> str:
            parent.setdefault(node, node)
            while parent[node] != node:
                parent[node] = parent[parent[node]]
                node = parent[node]
            return node

        def union(left: str, right: str) -> None:
            left_root, right_root = find(left), find(right)
            if left_root != right_root:
                parent[right_root] = left_root

        owner: dict[str, str] = {}
        for sent_id, sentence in sentences.items():
            find(sent_id)
            for marker in sentence.scope:
                if marker in owner:
                    union(sent_id, owner[marker])
                else:
                    owner[marker] = sent_id

        groups: "OrderedDict[str, list[_CompiledSentence]]" = OrderedDict()
        for sent_id, sentence in sentences.items():
            groups.setdefault(find(sent_id), []).append(sentence)
        return list(groups.values())

    # -- result assembly --------------------------------------------------

    def _unsatisfiable_statuses(
        self, domains: Mapping[str, tuple[int, ...]]
    ) -> "OrderedDict[tuple[str, str], SlotStatus]":
        statuses: "OrderedDict[tuple[str, str], SlotStatus]" = OrderedDict()
        for record in self._records.values():
            for token_id in record.token_ids:
                rule = self._rules.get((record.sent_id, token_id))
                candidates = (
                    (record.existing[token_id],)
                    if token_id in record.existing
                    else tuple(sorted(rule.all_heads())) if rule else ()
                )
                statuses[(record.sent_id, token_id)] = SlotStatus(
                    record.sent_id,
                    token_id,
                    None,
                    tuple(sorted(set(candidates))),
                    marker=rule.marker if rule else NO_MARKER,
                    preexisting=token_id in record.existing,
                    reason="unsatisfiable",
                )
        return statuses

    def _witness(
        self,
        solvers: Sequence[tuple[list[_CompiledSentence], _ComponentSolver]],
        sent_id: str,
        word_id: str,
        head: str,
    ) -> Optional[Witness]:
        solutions: dict[int, dict[str, int]] = {}
        trees: dict[int, dict[str, dict[str, str]]] = {}
        for index, (_sentences, solver) in enumerate(solvers):
            contains_target = any(
                sentence.record.sent_id == sent_id for sentence in solver.sentences
            )
            if contains_target:
                assignments = solver.solve(fixed=(sent_id, word_id, head), limit=1)
            else:
                assignments = solver.solve(limit=1)
            if not assignments:
                return None
            assignment = assignments[0]
            solutions[index] = assignment
            trees[index] = solver.witness_heads(
                assignment,
                (sent_id, word_id, head) if contains_target else None,
            )
            if not trees[index]:
                return None

        terms: list[WitnessTerm] = []
        heads: list[WitnessHead] = []
        seen_markers: set[str] = set()
        sent_ids = set()
        for index, (sentences, _solver) in enumerate(solvers):
            assignment = solutions[index]
            for sentence in sentences:
                sent_ids.add(sentence.record.sent_id)
                tree = trees[index][sentence.record.sent_id]
                for token_id in sentence.record.token_ids:
                    rule = self._rules.get((sentence.record.sent_id, token_id))
                    value = tree[token_id]
                    if (
                        rule is not None
                        and rule.marker
                        and token_id not in sentence.record.existing
                    ):
                        version = assignment.get(rule.marker)
                        source = rule.source_for(value, version)
                    else:
                        version = None
                        source = rule.source_for(value) if rule is not None else None
                    heads.append(
                        WitnessHead(
                            sentence.record.sent_id,
                            token_id,
                            value,
                            rule.marker if rule else NO_MARKER,
                            version,
                            source or sentence.record.source,
                        )
                    )
                for marker in sentence.scope:
                    if marker in seen_markers:
                        continue
                    seen_markers.add(marker)
                    version = assignment[marker]
                    terms.append(
                        WitnessTerm(marker, version, self._marker_source(marker, version))
                    )
        return Witness(
            tuple(_unique_terms(terms)),
            tuple(heads),
            tuple(sorted(sent_ids)),
        )

    def _marker_source(self, marker: str, version: int) -> Optional[str]:
        for rule in self._rules.values():
            if rule.marker != marker:
                continue
            for candidate in rule.candidates:
                if candidate.version in (version, ANY_VERSION) and candidate.source:
                    return candidate.source
        return None

    def _enumerate_completions(
        self,
        solvers: Sequence[tuple[list[_CompiledSentence], _ComponentSolver]],
        limit: int,
    ) -> list[dict[str, int]]:
        partial: list[dict[str, int]] = [{}]
        for _sentences, solver in solvers:
            options: list[dict[str, int]] = []
            for assignment in solver.solve(limit=limit):
                options.append(assignment)
                if len(options) >= limit:
                    break
            if not options:
                options = [{}]
            combined = []
            for base in partial:
                for option in options:
                    merged = dict(base)
                    merged.update(option)
                    combined.append(merged)
                    if len(combined) >= limit:
                        break
                if len(combined) >= limit:
                    break
            partial = combined
            if not partial:
                break
        return partial[:limit]

    # -- conflicts --------------------------------------------------------

    def _facts(self, sentences: Sequence[_CompiledSentence]) -> list[_Fact]:
        facts: list[_Fact] = []
        for sentence in sentences:
            sent_id = sentence.record.sent_id
            for token_id in sentence.record.token_ids:
                existing = sentence.record.existing.get(token_id)
                if existing is not None:
                    facts.append(_Fact("existing_head", sent_id, token_id, existing=existing))
                rule = self._rules.get((sent_id, token_id))
                if rule is not None:
                    facts.append(_Fact("slot", sent_id, token_id, rule=rule))
            for marker in sentence.scope:
                if marker in self._pins:
                    facts.append(
                        _Fact(
                            "marker_versions",
                            sent_id,
                            "",
                            marker=marker,
                            versions=self._pins[marker],
                        )
                    )
        return facts

    def _conflict(
        self,
        solvers: Sequence[tuple[list[_CompiledSentence], _ComponentSolver]],
    ) -> Conflict:
        for sentences, solver in solvers:
            if solver.satisfiable():
                continue
            facts = self._facts(sentences)
            core = list(facts)
            position = 0
            while position < len(core):
                candidate = core[:position] + core[position + 1 :]
                if not self._facts_satisfiable(sentences, candidate):
                    core = candidate
                else:
                    position += 1

            items = tuple(self._conflict_item(fact) for fact in core)
            sent_ids = tuple(
                sorted(
                    {
                        fact.sent_id
                        for fact in core
                        if fact.kind != "marker_versions"
                    }
                )
            )
            return Conflict(
                "proofreading",
                (
                    "No single version per marker, together with the allowed and existing HEAD "
                    "values, yields a tree for every sentence connected by these markers. Each "
                    "item is necessary: removing any one makes the remainder satisfiable."
                ),
                items,
                sent_ids,
            )
        raise AssertionError("Conflict requested for a satisfiable batch.")

    def _facts_satisfiable(
        self, sentences: Sequence[_CompiledSentence], facts: Sequence[_Fact]
    ) -> bool:
        rules: dict[tuple[str, str], SlotRule] = {}
        frozen: dict[tuple[str, str], str] = {}
        pins: dict[str, tuple[int, ...]] = {}
        for fact in facts:
            if fact.kind == "slot" and fact.rule is not None:
                rules[(fact.sent_id, fact.word_id)] = fact.rule
            elif fact.kind == "existing_head" and fact.existing is not None:
                frozen[(fact.sent_id, fact.word_id)] = fact.existing
            elif fact.kind == "marker_versions":
                pins[fact.marker] = fact.versions

        compiled = self._compile(rules, frozen=frozen)
        domains = self._marker_domains(rules, pins)
        components = self._components(compiled, domains)
        for component in components:
            if not _ComponentSolver(component, domains).satisfiable():
                return False
        return True

    def _conflict_item(self, fact: _Fact) -> ConflictItem:
        if fact.kind == "existing_head":
            return ConflictItem(
                "existing_head",
                fact.sent_id,
                fact.word_id,
                head=fact.existing,
            )
        if fact.kind == "marker_versions":
            return ConflictItem(
                "marker_versions",
                marker=fact.marker,
                pinned=fact.versions,
            )
        rule = fact.rule
        assert rule is not None
        if rule.marker:
            versions = {
                version: tuple(sorted(heads)) for version, heads in sorted(rule.versions().items())
            }
            sources = {}
            for version, heads in versions.items():
                for head in heads:
                    source = rule.source_for(head, version)
                    if source is not None:
                        sources[f"{version}:{head}"] = source
            return ConflictItem(
                "slot",
                fact.sent_id,
                fact.word_id,
                marker=rule.marker,
                versions=versions,
                sources=sources,
            )
        sources = {}
        for head, source in zip(rule.allowed, rule.sources):
            if source is not None:
                sources[head] = source
        return ConflictItem(
            "slot",
            fact.sent_id,
            fact.word_id,
            allowed=rule.allowed,
            sources=sources,
        )


def _unique_terms(terms: Iterable[WitnessTerm]) -> list[WitnessTerm]:
    seen = set()
    result = []
    for term in terms:
        key = (term.marker, term.version)
        if key not in seen:
            seen.add(key)
            result.append(term)
    return result


# ---------------------------------------------------------------------------
# Input coercion
# ---------------------------------------------------------------------------


def _coerce_sentences(
    sentences: object,
    existing_heads: Optional[Mapping[str, Mapping[str, object]]],
) -> "OrderedDict[str, SentenceRecord]":
    records: "OrderedDict[str, SentenceRecord]" = OrderedDict()

    if isinstance(sentences, (str, bytes)):
        text = sentences.decode("utf-8") if isinstance(sentences, bytes) else sentences
        from pyconll.conllu import conllu  # pylint: disable=import-outside-toplevel

        if "\t" in text or text.lstrip().startswith("#"):
            parsed = conllu.load_from_string(text)
        else:
            parsed = conllu.load_from_file(text)
        sentences = parsed

    if isinstance(sentences, Mapping):
        for sent_id, value in sentences.items():
            if isinstance(value, SentenceRecord):
                record = value
            elif isinstance(value, Mapping):
                token_ids = value.get("token_ids", value.get("tokens", ()))
                heads = value.get("existing", value.get("heads", {}))
                source = value.get("source")
                record = SentenceRecord(
                    str(sent_id),
                    tuple(str(token_id) for token_id in token_ids),  # type: ignore[arg-type]
                    {
                        str(token_id): head
                        for token_id, raw in heads.items()  # type: ignore[union-attr]
                        if (head := _head(raw)) is not None
                    },
                    _source(source),
                )
            else:
                identifiers = tuple(str(token_id) for token_id in value)  # type: ignore[arg-type]
                record = SentenceRecord(str(sent_id), identifiers)
            if record.sent_id in records:
                raise TableError(f"Duplicate sentence id {record.sent_id!r}.")
            records[record.sent_id] = record
    else:
        if not isinstance(sentences, Iterable):
            raise TableError(
                "Sentences must be parsed sentences, records, CoNLL-U text, a path, or a mapping."
            )
        for item in sentences:
            if isinstance(item, SentenceRecord):
                record = item
            elif hasattr(item, "tokens"):
                meta = getattr(item, "meta", {})
                sent_id_value = meta.get("sent_id") if isinstance(meta, Mapping) else None
                if sent_id_value is None:
                    raise TableError(
                        "A sentence has no sent_id; the proofreading table is keyed by sent_id."
                    )
                record = SentenceRecord.from_tokens(
                    str(sent_id_value), getattr(item, "tokens"), source=_source(meta.get("source"))
                )
            elif isinstance(item, Mapping):
                sent_id_value = item.get("sent_id", item.get("sentence_id"))
                if sent_id_value is None:
                    raise TableError("A sentence record needs sent_id.")
                token_ids = item.get("token_ids", item.get("tokens", ()))
                heads = item.get("existing", item.get("heads", {}))
                record = SentenceRecord(
                    str(sent_id_value),
                    tuple(str(token_id) for token_id in token_ids),  # type: ignore[arg-type]
                    {
                        str(token_id): head
                        for token_id, raw in heads.items()  # type: ignore[union-attr]
                        if (head := _head(raw)) is not None
                    },
                    _source(item.get("source")),
                )
            else:
                raise TableError(f"Unsupported sentence object: {type(item).__name__}.")
            if record.sent_id in records:
                raise TableError(f"Duplicate sentence id {record.sent_id!r}.")
            records[record.sent_id] = record

    for sent_id, heads in (existing_heads or {}).items():
        sent_id = str(sent_id)
        existing_record = records.get(sent_id)
        if existing_record is None:
            raise TableError(f"Existing HEADs given for unknown sentence {sent_id!r}.")
        merged = dict(existing_record.existing)
        for token_id, raw in heads.items():
            value = _head(raw, f"Existing HEAD at {sent_id}/{token_id}")
            if value is not None:
                merged[str(token_id)] = value
        records[sent_id] = SentenceRecord(
            existing_record.sent_id, existing_record.token_ids, merged, existing_record.source
        )

    for record in records.values():
        duplicates = {
            token_id for token_id in record.token_ids if record.token_ids.count(token_id) > 1
        }
        if duplicates:
            token_id = sorted(duplicates)[0]
            raise TableError(
                f"Sentence {record.sent_id} repeats ordinary token id {token_id}."
            )
        for token_id in record.existing:
            if token_id not in record.token_ids:
                raise TableError(
                    f"Existing HEAD for {_slot_text(record.sent_id, token_id)} "
                    "does not match an ordinary token."
                )

    return records


def verify_batch(
    table: object,
    sentences: object,
    *,
    existing_heads: Optional[Mapping[str, Mapping[str, object]]] = None,
    marker_versions: Optional[Mapping[str, object]] = None,
    retain_witnesses: bool = True,
    max_completions: Optional[int] = None,
) -> BatchResult:
    """
    Verify a batch.

    This is a convenience wrapper around :class:`BatchVerifier`.

    Args:
        table: The proofreading table.
        sentences: The sentences in the batch.
        existing_heads: Additional fixed HEAD values per sentence id.
        marker_versions: Optional marker pins.
        retain_witnesses: Whether to retain witnesses for candidates.
        max_completions: Optional cap on enumerated global completions.

    Returns:
        The batch result.
    """
    verifier = BatchVerifier(
        table,
        sentences,
        existing_heads=existing_heads,
        marker_versions=marker_versions,
    )
    return verifier.verify(
        retain_witnesses=retain_witnesses, max_completions=max_completions
    )
