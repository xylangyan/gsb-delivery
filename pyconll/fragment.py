"""
Review CoNLL-U sentence fragments against an approved source sentence.

A fragment is a slice of a CoNLL-U sentence: a subset of the token and empty node lines that
share the sentence numbering of a source sentence. The fragment is reviewed against a ``Ticket``
which names the approved source version, the approved tokenization, and the approved original
enhanced dependency relations.

The review has three kinds of outcomes for an approved relation:

* ``INCLUDED`` - the relation exists in the approved source and both endpoints are retained in
  the fragment. It is written to the ``DEPS`` column of the reviewed fragment.
* ``EXTERNAL`` - the relation exists in the approved source and has one endpoint outside the
  fragment. It is kept as out-of-fragment evidence and does not appear in ``DEPS``.
* ``PENDING`` - the source or target endpoint cannot be confirmed against the ticket. It is
  recorded for review and does not appear in ``DEPS``.

Relations claimed by the input fragment which are not approved, or which do not exist in the
approved source, are recorded as ``DROPPED`` and are never written to ``DEPS``.
"""

from __future__ import annotations

import copy
import os
from collections import OrderedDict
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import IO, Iterable, Mapping, Optional

from pyconll.conllu import Sentence, Token, conllu

__all__ = [
    "CorpusReadStats",
    "CorpusWindow",
    "Fragment",
    "FragmentReviewer",
    "RangeGap",
    "RelationDecision",
    "RelationStatus",
    "Ticket",
    "review_fragment",
]


class RelationStatus(Enum):
    """
    The outcome of reviewing a relation against a ticket and its approved source.
    """

    INCLUDED = "included"
    EXTERNAL = "external"
    PENDING = "pending"
    DROPPED = "dropped"


@dataclass(frozen=True, slots=True)
class RelationDecision:
    """
    The decision made for one enhanced dependency relation.

    ``head_form`` is the surface form of the target in the approved source when it is available,
    which gives out-of-fragment evidence its original surface form.
    """

    dependent_id: str
    head_id: str
    components: tuple[str, ...]
    status: RelationStatus
    reason: str = ""
    head_form: Optional[str] = None


# A relation entry accepted from a ticket: (head id, relation components).
RelationEntry = tuple[str, tuple[str, ...]]
RelationMapping = Mapping[str, str | Iterable[str]]


def _relation_components(value: str | Iterable[str]) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,)

    return tuple(component for component in value if component)


def _relation_entries(
    entries: "Iterable[tuple[str, str | Iterable[str]]] | RelationMapping",
) -> tuple[RelationEntry, ...]:
    if isinstance(entries, Mapping):
        return tuple(
            (head_id, _relation_components(components)) for head_id, components in entries.items()
        )

    return tuple((head_id, _relation_components(components)) for head_id, components in entries)


def _normalized_relations(
    relations: "Mapping[str, Iterable[tuple[str, str | Iterable[str]]] | RelationMapping]",
) -> Mapping[str, tuple[RelationEntry, ...]]:
    normalized = {
        dependent_id: _relation_entries(entries) for dependent_id, entries in relations.items()
    }
    return MappingProxyType(normalized)


def _normalized_tokenization(
    tokenization: Mapping[str, Optional[str]],
) -> Mapping[str, Optional[str]]:
    return MappingProxyType(dict(tokenization))


def _id_sort_key(token_id: str) -> tuple[tuple[int, int], str]:
    """
    A local ordering key for token ids which handles ranges and empty nodes.

    This is used only to make ticket fingerprints and range expansion deterministic. Word order
    checks are always performed against the approved source sentence itself.
    """

    try:
        if "-" in token_id:
            start, end = token_id.split("-", 1)
            return (int(start), int(end)), token_id

        if "." in token_id:
            base, radix = token_id.split(".", 1)
            return (int(base), int(radix)), token_id

        return (int(token_id), 0), token_id
    except ValueError:
        return (0, 0), token_id


def _relation_fingerprint(
    relations: "Mapping[str, tuple[RelationEntry, ...]]",
) -> tuple[tuple[str, tuple[RelationEntry, ...]], ...]:
    return tuple(
        (dependent_id, relations[dependent_id])
        for dependent_id in sorted(relations, key=_id_sort_key)
    )


@dataclass(frozen=True, slots=True)
class Ticket:
    """
    The approved work order for reviewing a fragment.

    Args:
        sent_id: The shared sentence id of the fragment and its approved source.
        version: The identifier of the approved source version. Other source versions with the
            same sentence id are not consulted.
        tokenization: The approved tokenization as a mapping from token id to form. The mapping
            is the authority for which token ids may be retained and what their forms should be.
        relations: The approved original enhanced dependency relations as a mapping from a
            dependent id to entries of ``(head id, relation components)`` or a mapping from a head
            id to relation components. Relation components may be a single string or an iterable
            of components.

    A ticket is immutable with respect to review. A later source version which happens to display
    the same sentence id and token numbers cannot change a ticket created earlier.
    """

    sent_id: str
    version: str
    tokenization: Mapping[str, Optional[str]]
    relations: "Mapping[str, Iterable[RelationEntry] | RelationMapping]"

    _approved_relations: Mapping[str, tuple[RelationEntry, ...]] = field(
        init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        object.__setattr__(self, "tokenization", _normalized_tokenization(self.tokenization))
        object.__setattr__(self, "_approved_relations", _normalized_relations(self.relations))

    @property
    def approved_relations(self) -> Mapping[str, tuple[RelationEntry, ...]]:
        """
        The approved relations normalized to ``(head id, components)`` entries per dependent.

        Returns:
            The read-only normalized approved relations.
        """
        return self._approved_relations

    @classmethod
    def from_sentence(
        cls,
        sentence: Sentence,
        *,
        version: str,
        sent_id: Optional[str] = None,
        relations: Optional["Mapping[str, Iterable[RelationEntry] | RelationMapping]"] = None,
    ) -> "Ticket":
        """
        Create a ticket which approves the tokenization and relations of a sentence.

        Args:
            sentence: The sentence to approve.
            version: The identifier of the source version that this sentence comes from.
            sent_id: The approved sentence id. By default the sentence's ``sent_id`` metadata is
                used.
            relations: The relations to approve. By default every enhanced dependency on the
                sentence is approved.

        Returns:
            The ticket describing the approved sentence.

        Raises:
            ValueError: If no sentence id is provided and the sentence has no ``sent_id`` metadata.
        """

        resolved_sent_id = sent_id or sentence.meta.get("sent_id")
        if resolved_sent_id is None:
            raise ValueError("A ticket requires a sentence id.")

        resolved_relations: "Mapping[str, Iterable[RelationEntry] | RelationMapping]"
        if relations is None:
            resolved_relations = {
                token.id: tuple((head, components) for head, components in token.deps.items())
                for token in sentence.tokens
            }
        else:
            resolved_relations = relations

        return cls(
            sent_id=resolved_sent_id,
            version=version,
            tokenization={token.id: token.form for token in sentence.tokens},
            relations=resolved_relations,
        )

    def fingerprint(self) -> tuple[object, ...]:
        """
        A stable value describing the approved work order.

        Returns:
            A tuple which changes if any approved input changes.
        """

        tokenization = tuple(
            (token_id, self.tokenization[token_id])
            for token_id in sorted(self.tokenization, key=_id_sort_key)
        )
        return (
            self.sent_id,
            self.version,
            tokenization,
            _relation_fingerprint(self.approved_relations),
        )


@dataclass(frozen=True, slots=True)
class RangeGap:
    """
    The original range and gap for a multiword token which is missing members in the fragment.
    """

    range_id: str
    members: tuple[str, ...]
    missing: tuple[str, ...]
    retained: tuple[str, ...]

    @property
    def complete(self) -> bool:
        """
        Check whether the fragment retains every original member of the range.

        Returns:
            True if no member is missing, and False otherwise.
        """
        return not self.missing


@dataclass(slots=True)
class Fragment:
    """
    The reviewed fragment and its out-of-fragment review evidence.

    The ``deps`` on each token contain only ``INCLUDED`` relations. External and pending
    relations are held in ``decisions`` and never become connections in the fragment.
    """

    sent_id: str
    source_version: str
    meta: "OrderedDict[str, Optional[str]]"
    tokens: list[Token]
    decisions: list[RelationDecision] = field(default_factory=list)
    range_gaps: list[RangeGap] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)

    @property
    def token_by_id(self) -> dict[str, Token]:
        """
        Build an index from token id to the retained token.

        Returns:
            The token index.
        """
        return {token.id: token for token in self.tokens}

    @property
    def deps(self) -> dict[str, dict[str, tuple[str, ...]]]:
        """
        The reviewed ``DEPS`` as a mapping from token id to included relations.

        Returns:
            The included enhanced dependencies per retained token.
        """
        return {token.id: dict(token.deps) for token in self.tokens}

    @property
    def included(self) -> list[RelationDecision]:
        """
        The relations represented in the fragment's ``DEPS`` column.

        Returns:
            The included relation decisions.
        """
        return [d for d in self.decisions if d.status is RelationStatus.INCLUDED]

    @property
    def external(self) -> list[RelationDecision]:
        """
        Approved relations with a clear endpoint outside the retained fragment.

        Returns:
            The out-of-fragment evidence.
        """
        return [d for d in self.decisions if d.status is RelationStatus.EXTERNAL]

    @property
    def pending(self) -> list[RelationDecision]:
        """
        Relations whose source or target could not be confirmed against the ticket.

        Returns:
            The pending review decisions.
        """
        return [d for d in self.decisions if d.status is RelationStatus.PENDING]

    @property
    def dropped(self) -> list[RelationDecision]:
        """
        Relations claimed by the input fragment which were not accepted.

        Returns:
            The dropped relation decisions.
        """
        return [d for d in self.decisions if d.status is RelationStatus.DROPPED]

    def to_sentence(self) -> Sentence:
        """
        Materialize the reviewed fragment as a Sentence.

        The tokens are deep copies, so the fragment is a stable snapshot which is not modified by
        later changes to the original source.

        Returns:
            A Sentence containing the retained tokens and their included ``DEPS``.
        """
        sentence = Sentence()
        sentence.meta = OrderedDict(self.meta)
        sentence.tokens = [copy.deepcopy(token) for token in self.tokens]
        return sentence

    def serialize(self) -> str:
        """
        Serialize the reviewed fragment as CoNLL-U text.

        Returns:
            The CoNLL-U representation of the fragment.
        """
        return conllu.serialize_sentence(self.to_sentence())


def _matching_relation(original: Token, head_id: str, components: tuple[str, ...]) -> bool:
    return original.deps.get(head_id) == components


def _expand_range(range_id: str) -> tuple[str, ...]:
    try:
        start, end = range_id.split("-", 1)
        start_idx = int(start)
        end_idx = int(end)
    except ValueError:
        return ()

    if end_idx < start_idx:
        return ()

    return tuple(str(idx) for idx in range(start_idx, end_idx + 1))


def _candidate_index(candidate: Sentence) -> tuple[dict[str, Token], list[str]]:
    index: dict[str, Token] = {}
    issues: list[str] = []
    for token in candidate.tokens:
        if token.id in index:
            issues.append(f"Candidate repeats token id {token.id!r}; only the first is reviewed.")

        index.setdefault(token.id, token)

    return index, issues


def review_fragment(candidate: Sentence, original: Sentence, ticket: Ticket) -> Fragment:
    """
    Review a candidate fragment against the approved original sentence and ticket.

    The reviewed ``DEPS`` are reconstructed from the approved original relations rather than
    trusted from the candidate. A relation is written only when the original truly has it, the
    ticket approves it, and both endpoints are retained in the fragment.

    Args:
        candidate: The slice under review. Its tokens select the retained ids and may contain
            stale enhanced dependencies.
        original: The approved original sentence. The caller is responsible for passing the
            sentence from ``ticket.version``; its ids must match the approved tokenization.
        ticket: The approved work order.

    Returns:
        The reviewed fragment. Approved relations with a target outside the fragment are kept as
        external evidence, and relations with an unconfirmed source or target are kept as pending.
        Neither becomes a connection in the fragment.
    """

    issues: list[str] = []

    candidate_sent_id = candidate.meta.get("sent_id")
    if candidate_sent_id is not None and candidate_sent_id != ticket.sent_id:
        issues.append(
            f"Candidate sentence id {candidate_sent_id!r} does not match ticket "
            f"{ticket.sent_id!r}."
        )

    original_sent_id = original.meta.get("sent_id")
    if original_sent_id is not None and original_sent_id != ticket.sent_id:
        issues.append(
            f"Approved source sentence id {original_sent_id!r} does not match ticket "
            f"{ticket.sent_id!r}."
        )

    original_index = {token.id: token for token in original.tokens}
    original_order = {token.id: position for position, token in enumerate(original.tokens)}
    candidate_tokens, candidate_issues = _candidate_index(candidate)
    issues.extend(candidate_issues)

    unconfirmed_source_ids: set[str] = set()
    for token_id, expected_form in ticket.tokenization.items():
        source_token = original_index.get(token_id)
        if source_token is None:
            issues.append(
                f"Approved tokenization contains token {token_id!r} which the approved source "
                "does not contain."
            )
            unconfirmed_source_ids.add(token_id)
        elif source_token.form != expected_form:
            issues.append(
                f"Approved source token {token_id!r} has form {source_token.form!r} but the "
                f"ticket approves {expected_form!r}."
            )
            unconfirmed_source_ids.add(token_id)

    retained_ids: list[str] = []
    for token_id, candidate_token in candidate_tokens.items():
        if token_id not in ticket.tokenization:
            issues.append(
                f"Candidate token {token_id!r} is not present in the approved tokenization "
                "and is not retained."
            )
            continue

        expected_form = ticket.tokenization[token_id]
        if candidate_token.form != expected_form:
            issues.append(
                f"Candidate token {token_id!r} has form {candidate_token.form!r} but the "
                f"approved form is {expected_form!r}; the approved source form is used."
            )

        if token_id in original_index and token_id not in unconfirmed_source_ids:
            retained_ids.append(token_id)

    candidate_order = [token.id for token in candidate.tokens if token.id in retained_ids]
    original_ordered_ids = sorted(retained_ids, key=lambda token_id: original_order[token_id])
    if candidate_order != original_ordered_ids:
        issues.append("Candidate token order does not follow the approved source word order.")

    retained_ids = original_ordered_ids
    retained_set = set(retained_ids)
    retained_tokens = [copy.deepcopy(original_index[token_id]) for token_id in retained_ids]

    for token in retained_tokens:
        token.deps = {}

    output_by_id = {token.id: token for token in retained_tokens}

    for token in retained_tokens:
        if not token.is_empty_node():
            continue

        base_id = token.id.split(".", 1)[0]
        if base_id not in retained_set:
            issues.append(
                f"Empty node {token.id!r} is retained without its base token {base_id!r}."
            )
        elif base_id not in ticket.tokenization:
            issues.append(
                f"Empty node {token.id!r} has a base token {base_id!r} which the ticket does not "
                "approve."
            )

    reviewed_range_gaps: list[RangeGap] = []
    approved_range_ids = [token_id for token_id in ticket.tokenization if "-" in token_id]
    for range_id in sorted(approved_range_ids, key=_id_sort_key):
        members = _expand_range(range_id)
        missing = tuple(member for member in members if member not in retained_set)
        retained_members = tuple(member for member in members if member in retained_set)
        if missing and (retained_members or range_id in retained_set):
            reviewed_range_gaps.append(
                RangeGap(
                    range_id=range_id,
                    members=members,
                    missing=missing,
                    retained=retained_members,
                )
            )

        for member in members:
            if member not in original_index:
                issues.append(
                    f"Multiword range {range_id!r} names member {member!r} which the approved "
                    "source does not contain."
                )

        if missing and range_id not in retained_set:
            issues.append(
                f"Multiword range {range_id!r} is not retained but its members are incomplete."
            )

    approved_pairs: set[tuple[str, str, tuple[str, ...]]] = set()
    decisions_by_key: dict[tuple[str, str, tuple[str, ...]], RelationDecision] = {}

    for dependent_id, entries in sorted(
        ticket.approved_relations.items(), key=lambda item: _id_sort_key(item[0])
    ):
        for head_id, components in entries:
            key = (dependent_id, head_id, components)
            if key in approved_pairs:
                continue

            approved_pairs.add(key)
            dependent_token = original_index.get(dependent_id)
            head_token = original_index.get(head_id)

            if dependent_id not in retained_set and head_id not in retained_set:
                continue

            if dependent_id in unconfirmed_source_ids:
                decision = RelationDecision(
                    dependent_id,
                    head_id,
                    components,
                    RelationStatus.PENDING,
                    "Dependent endpoint cannot be confirmed in the approved source.",
                )
            elif dependent_token is None:
                decision = RelationDecision(
                    dependent_id,
                    head_id,
                    components,
                    RelationStatus.PENDING,
                    "Dependent endpoint is absent from the approved source.",
                )
            elif head_id == "0":
                if _matching_relation(dependent_token, head_id, components):
                    decision = RelationDecision(
                        dependent_id,
                        head_id,
                        components,
                        RelationStatus.EXTERNAL,
                        "The root target is outside the fragment.",
                    )
                else:
                    decision = RelationDecision(
                        dependent_id,
                        head_id,
                        components,
                        RelationStatus.DROPPED,
                        "Relation is not present in the approved source.",
                    )
            elif head_id in unconfirmed_source_ids:
                decision = RelationDecision(
                    dependent_id,
                    head_id,
                    components,
                    RelationStatus.PENDING,
                    "Target endpoint cannot be confirmed in the approved source.",
                )
            elif head_token is None:
                decision = RelationDecision(
                    dependent_id,
                    head_id,
                    components,
                    RelationStatus.PENDING,
                    "Target endpoint is absent from the approved source.",
                )
            elif not _matching_relation(dependent_token, head_id, components):
                decision = RelationDecision(
                    dependent_id,
                    head_id,
                    components,
                    RelationStatus.DROPPED,
                    "Relation is not present in the approved source.",
                )
            elif dependent_id not in retained_set:
                decision = RelationDecision(
                    dependent_id,
                    head_id,
                    components,
                    RelationStatus.EXTERNAL,
                    "Dependent endpoint is outside the fragment.",
                    head_token.form,
                )
            elif head_id not in retained_set:
                decision = RelationDecision(
                    dependent_id,
                    head_id,
                    components,
                    RelationStatus.EXTERNAL,
                    "Target endpoint is outside the fragment.",
                    head_token.form,
                )
            else:
                decision = RelationDecision(
                    dependent_id,
                    head_id,
                    components,
                    RelationStatus.INCLUDED,
                    "Both endpoints are retained.",
                    head_token.form,
                )
                dependent_output = output_by_id[dependent_id]
                if head_id in dependent_output.deps:
                    issues.append(
                        f"Token {dependent_id!r} has multiple approved relations to the same "
                        f"head {head_id!r}; only the first is written."
                    )
                else:
                    dependent_output.deps[head_id] = components

            decisions_by_key[key] = decision

    for dependent_id, candidate_token in candidate_tokens.items():
        if dependent_id not in retained_set:
            continue

        original_token = original_index[dependent_id]
        for head_id, components in candidate_token.deps.items():
            key = (dependent_id, head_id, components)
            if key in approved_pairs:
                continue

            approved_pairs.add(key)
            if head_id in original_index and not _matching_relation(
                original_token, head_id, components
            ):
                reason = "Relation is not present in the approved source."
            else:
                reason = "Relation is not approved by the ticket."

            decisions_by_key[key] = RelationDecision(
                dependent_id,
                head_id,
                components,
                RelationStatus.DROPPED,
                reason,
                head_token.form if head_token is not None else None,
            )

    decisions = list(decisions_by_key.values())

    meta = OrderedDict(original.meta) if original.meta else OrderedDict(candidate.meta)
    if "text" not in meta and "text" in candidate.meta:
        meta["text"] = candidate.meta["text"]
    meta["sent_id"] = ticket.sent_id

    return Fragment(
        sent_id=ticket.sent_id,
        source_version=ticket.version,
        meta=meta,
        tokens=retained_tokens,
        decisions=decisions,
        range_gaps=reviewed_range_gaps,
        issues=issues,
    )


class FragmentReviewer:
    """
    Review fragments against the approved source selected by a ticket.

    The approved source sentence is read once per version and sentence id. The reviewer caches
    reviewed fragments by ticket and candidate content, so repeated review of the same window
    returns the previously reviewed fragment and never reopens the source. A later sentence file
    with the same numbering cannot change the old fragment.
    """

    def __init__(self, sources: "CorpusWindow | Mapping[str, Source]", ticket: Ticket) -> None:
        """
        Create a reviewer.

        Args:
            sources: A ``CorpusWindow`` or a mapping from version to a source. Sources are only
                consulted for the ticket's approved version.
            ticket: The approved work order.
        """
        if isinstance(sources, CorpusWindow):
            self.sources = sources
        else:
            self.sources = CorpusWindow(sources)

        self.ticket = ticket
        self._cache: dict[tuple[object, ...], Fragment] = {}

    @staticmethod
    def _candidate_fingerprint(candidate: Sentence) -> tuple[object, ...]:
        token_entries = tuple(
            (
                token.id,
                token.form,
                tuple(
                    (head, components)
                    for head, components in sorted(token.deps.items(), key=lambda item: item[0])
                ),
            )
            for token in candidate.tokens
        )
        return (candidate.meta.get("sent_id"), token_entries)

    def review(self, candidate: Sentence) -> Fragment:
        """
        Review a candidate against the approved source.

        Args:
            candidate: The fragment to review.

        Returns:
            The reviewed fragment. Repeated calls with the same candidate and ticket return the
            same reviewed fragment.
        """
        key = (self.ticket.fingerprint(), self._candidate_fingerprint(candidate))
        cached = self._cache.get(key)
        if cached is not None:
            return cached

        original = self.sources.sentence(self.ticket.version, self.ticket.sent_id)
        reviewed = review_fragment(candidate, original, self.ticket)
        self._cache[key] = reviewed
        return reviewed

    def review_from_string(self, source: str) -> Fragment:
        """
        Parse and review a single candidate fragment from a CoNLL-U string.

        Args:
            source: The CoNLL-U string containing exactly one sentence.

        Returns:
            The reviewed fragment.
        """
        return self.review(conllu.parse_sentence(source))

    def verify(self, fragment: Fragment) -> Fragment:
        """
        Re-review a previously reviewed fragment against the same ticket and source.

        The fragment's included relations are already restricted to accepted relations, so this
        re-check is idempotent and confirms that the fragment can be reconstructed from its
        retained empty nodes and word order.

        Args:
            fragment: The reviewed fragment to re-check.

        Returns:
            The re-reviewed fragment.
        """
        return self.review(fragment.to_sentence())

    def clear_cache(self) -> None:
        """
        Clear the reviewed fragment cache.
        """
        self._cache.clear()


@dataclass(slots=True)
class CorpusReadStats:
    """
    Counters describing how much of a corpus a ``CorpusWindow`` has read.

    The per-version sets are the subset of versions whose files have been opened and whose
    sentence index has been built.
    """

    files_opened: int = 0
    index_builds: int = 0
    sentences_loaded: int = 0
    bytes_read: int = 0
    versions_opened: set[str] = field(default_factory=set)
    versions_indexed: set[str] = field(default_factory=set)

    def copy(self) -> "CorpusReadStats":
        """
        Create a snapshot of the current counters.

        Returns:
            An independent copy of the counters.
        """
        return CorpusReadStats(
            files_opened=self.files_opened,
            index_builds=self.index_builds,
            sentences_loaded=self.sentences_loaded,
            bytes_read=self.bytes_read,
            versions_opened=set(self.versions_opened),
            versions_indexed=set(self.versions_indexed),
        )


PathSource = str | os.PathLike
Source = PathSource | Iterable[Sentence]


class _FileIndex:
    __slots__ = ("path", "offsets", "order", "duplicates")

    def __init__(self, path: Path) -> None:
        self.path = path
        self.offsets: dict[str, int] = {}
        self.order: list[str] = []
        self.duplicates: list[str] = []

    def build(self, stats: CorpusReadStats) -> None:
        """
        Build an index of sentence id to byte offset without parsing token lines.

        Args:
            stats: The read counters to update.
        """
        stats.files_opened += 1
        with open(self.path, encoding="utf-8") as resource:
            self._build_from_resource(resource, stats)

    def _build_from_resource(self, resource: IO[str], stats: CorpusReadStats) -> None:
        block_start: Optional[int] = None
        block_sent_id: Optional[str] = None
        in_tokens = False

        while True:
            offset = resource.tell()
            line = resource.readline()
            if not line:
                break

            stats.bytes_read += len(line.encode("utf-8"))
            stripped = line.strip()

            if not stripped:
                if block_start is not None and block_sent_id is not None:
                    if block_sent_id in self.offsets:
                        self.duplicates.append(block_sent_id)
                    else:
                        self.offsets[block_sent_id] = block_start
                        self.order.append(block_sent_id)

                block_start = None
                block_sent_id = None
                in_tokens = False
                continue

            if block_start is None:
                block_start = offset

            if line.startswith("#"):
                if in_tokens:
                    continue

                eq_idx = line.find("=", 1)
                if eq_idx >= 0:
                    key = line[1:eq_idx].strip()
                    value = line[eq_idx + 1 :].strip()
                    if key == "sent_id" and block_sent_id is None:
                        block_sent_id = value
            else:
                in_tokens = True

        if block_start is not None and block_sent_id is not None:
            if block_sent_id in self.offsets:
                self.duplicates.append(block_sent_id)
            else:
                self.offsets[block_sent_id] = block_start
                self.order.append(block_sent_id)


class CorpusWindow:
    """
    Lazy, version-aware access to CoNLL-U sentences.

    A window indexes only the source version that is actually requested. File sources are indexed
    by sentence id to byte offsets, and loading a sentence reads only that sentence's block. Other
    source versions are never opened, so growth in unselected corpora does not increase the read
    volume of a review.

    Args:
        sources: A mapping from version identifier to either a file path or an iterable of
            ``Sentence`` objects.
    """

    def __init__(self, sources: Mapping[str, Source]) -> None:
        self.sources = dict(sources)
        self.stats = CorpusReadStats()
        self._file_indices: dict[str, _FileIndex] = {}
        self._memory_sources: dict[str, dict[str, Sentence]] = {}
        self._cache: dict[tuple[str, str], Sentence] = {}

    def _source_path(self, version: str) -> Optional[Path]:
        source = self.sources[version]
        if isinstance(source, (str, os.PathLike)):
            return Path(source)

        return None

    def _index(self, version: str) -> _FileIndex:
        if version not in self.sources:
            raise KeyError(f"Unknown source version {version!r}.")

        path = self._source_path(version)
        if path is None:
            raise TypeError(f"Source version {version!r} is not a file path.")

        index = self._file_indices.get(version)
        if index is not None:
            return index

        index = _FileIndex(path)
        index.build(self.stats)
        self.stats.index_builds += 1
        self.stats.versions_opened.add(version)
        self.stats.versions_indexed.add(version)
        self._file_indices[version] = index
        return index

    def _load_memory_source(self, version: str) -> dict[str, Sentence]:
        loaded = self._memory_sources.get(version)
        if loaded is not None:
            return loaded

        source = self.sources[version]
        if isinstance(source, (str, os.PathLike)):
            raise TypeError(f"Source version {version!r} is a file path, not sentence objects.")

        loaded = {}
        for sentence in source:
            sent_id = sentence.meta.get("sent_id")
            if sent_id is not None and sent_id not in loaded:
                loaded[sent_id] = sentence

        self._memory_sources[version] = loaded
        return loaded

    def _read_block(self, version: str, offset: int) -> Sentence:
        path = self._source_path(version)
        if path is None:
            raise TypeError("Cannot read a block from a memory source.")

        self.stats.files_opened += 1
        self.stats.versions_opened.add(version)
        with open(path, encoding="utf-8") as resource:
            resource.seek(offset)
            lines: list[str] = []
            while True:
                line = resource.readline()
                if not line or line.isspace():
                    break
                self.stats.bytes_read += len(line.encode("utf-8"))
                lines.append(line)

        self.stats.sentences_loaded += 1
        return conllu.parse_sentence("".join(lines))

    def sentence(self, version: str, sent_id: str) -> Sentence:
        """
        Load the sentence with the given id from one source version.

        Only the requested version is opened. The loaded sentence is cached.

        Args:
            version: The source version identifier.
            sent_id: The sentence id to load.

        Returns:
            The loaded sentence.

        Raises:
            KeyError: If the version or sentence id cannot be found.
        """
        cache_key = (version, sent_id)
        cached = self._cache.get(cache_key)
        if cached is not None:
            return cached

        if version not in self.sources:
            raise KeyError(f"Unknown source version {version!r}.")

        if self._source_path(version) is None:
            sentence = self._load_memory_source(version).get(sent_id)
            if sentence is None:
                raise KeyError(f"Sentence {sent_id!r} is not present in version {version!r}.")

            self.stats.sentences_loaded += 1
        else:
            index = self._index(version)
            offset = index.offsets.get(sent_id)
            if offset is None:
                raise KeyError(f"Sentence {sent_id!r} is not present in version {version!r}.")

            sentence = self._read_block(version, offset)

        self._cache[cache_key] = sentence
        return sentence

    def window(
        self, version: str, sent_id: str, *, before: int = 0, after: int = 0
    ) -> list[Sentence]:
        """
        Load a sentence together with adjacent boundary sentences.

        Only boundary sentences which are requested are loaded; the rest of the version is not
        parsed.

        Args:
            version: The source version identifier.
            sent_id: The central sentence id.
            before: The number of preceding sentences to include.
            after: The number of following sentences to include.

        Returns:
            The boundary sentences in source order.

        Raises:
            KeyError: If the version or sentence id cannot be found.
        """
        if before < 0 or after < 0:
            raise ValueError("The boundary sizes cannot be negative.")

        if version not in self.sources:
            raise KeyError(f"Unknown source version {version!r}.")

        path = self._source_path(version)
        if path is not None:
            index = self._index(version)
            if sent_id not in index.offsets:
                raise KeyError(f"Sentence {sent_id!r} is not present in version {version!r}.")

            order = index.order
        else:
            memory = self._load_memory_source(version)
            if sent_id not in memory:
                raise KeyError(f"Sentence {sent_id!r} is not present in version {version!r}.")

            order = list(memory)

        position = order.index(sent_id)
        start = max(position - before, 0)
        stop = min(position + after + 1, len(order))
        return [self.sentence(version, order[idx]) for idx in range(start, stop)]
