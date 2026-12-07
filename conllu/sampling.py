"""Create compact samples from checked CoNLL-U sentences.

A *merge proposal* names a run of consecutive ordinary words, the confirmed
surface form of the resulting product word, and the representative word that is
kept.  Selected proposals are non-overlapping.  The sample keeps the ordinary
word lines that remain after merging, renumbers them in product order, keeps
empty nodes and multiword-token ranges aligned with their product words, and
records where every removed line and every removed basic edge went.

Enhanced dependencies that survive the merge are written back to ``DEPS``.
Edges that must stay individually discoverable are also placed on a review
ledger, keyed by their product ``(source, target, relation)`` triple.

Nothing here changes the normal parser or serializer.  Use
:func:`sample_sentence` only when a compact sample is wanted.
"""

import typing as T
from dataclasses import dataclass

Id = T.Union[int, T.Tuple[int, str, int]]


class SamplingError(ValueError):
    """Raised when input cannot be represented as a valid compact sample."""


@dataclass(frozen=True)
class MergeProposal:
    """Keep ``representative`` in place of the consecutive words start..end.

    The kept word's surface form becomes ``form``.  ``representative`` defaults
    to ``start``.
    """

    start: int
    end: int
    form: str
    representative: int

    def __init__(
        self,
        start: T.Optional[int] = None,
        end: T.Optional[int] = None,
        form: T.Optional[str] = None,
        representative: T.Optional[int] = None,
        *,
        words: T.Optional[T.Sequence[int]] = None,
        representative_id: T.Optional[int] = None,
        head: T.Optional[int] = None,
    ):
        if words is not None:
            if len(words) < 1:
                raise SamplingError("A merge proposal needs at least one word.")
            start, end = int(words[0]), int(words[-1])
            if list(words) != list(range(start, end + 1)):
                raise SamplingError("A merge proposal must cover consecutive ordinary words.")
        if start is None or end is None:
            raise SamplingError("A merge proposal needs a word range.")
        start, end = int(start), int(end)
        if start < 1 or end < start:
            raise SamplingError("A merge proposal needs a positive, ascending word range.")
        if representative is None:
            representative = representative_id if representative_id is not None else head
        if representative is None:
            representative = start
        representative = int(representative)
        if not start <= representative <= end:
            raise SamplingError("The representative word must be inside the merged group.")
        if form is None:
            form = "_"
        object.__setattr__(self, "start", start)
        object.__setattr__(self, "end", end)
        object.__setattr__(self, "form", str(form))
        object.__setattr__(self, "representative", representative)

    @property
    def words(self) -> T.Tuple[int, ...]:
        return tuple(range(self.start, self.end + 1))

    @property
    def removed(self) -> int:
        return self.end - self.start

    def __iter__(self) -> T.Iterator[T.Any]:
        yield self.start
        yield self.end
        yield self.form
        yield self.representative


@dataclass(frozen=True)
class EnhancedEdge:
    """An original enhanced dependency from ``dependent`` to ``head``."""

    dependent: Id
    head: Id
    relation: str

    def __init__(
        self,
        dependent: T.Optional[Id] = None,
        head: T.Optional[Id] = None,
        relation: T.Optional[str] = None,
        *,
        source: T.Optional[Id] = None,
        target: T.Optional[Id] = None,
        from_: T.Optional[Id] = None,
        to: T.Optional[Id] = None,
        rel: T.Optional[str] = None,
    ):
        if dependent is None:
            dependent = source if source is not None else from_
        if head is None:
            head = target if target is not None else to
        if relation is None:
            relation = rel
        if dependent is None or head is None or relation is None:
            raise SamplingError("An enhanced edge needs a dependent, a head and a relation.")
        object.__setattr__(self, "dependent", dependent)
        object.__setattr__(self, "head", head)
        object.__setattr__(self, "relation", str(relation))

    @property
    def triple(self) -> T.Tuple[Id, Id, str]:
        return (self.dependent, self.head, self.relation)

    def __iter__(self) -> T.Iterator[T.Any]:
        yield self.dependent
        yield self.head
        yield self.relation


CircledEdge = EnhancedEdge


@dataclass
class SourceEntry:
    """One original line or one original basic edge and its destination."""

    original: T.Any
    original_id: T.Optional[Id] = None
    destination: T.Optional[T.Any] = None
    action: str = "kept"
    reason: T.Optional[str] = None
    original_head: T.Optional[Id] = None
    original_dependent: T.Optional[Id] = None
    relation: T.Optional[str] = None
    product: T.Optional[Id] = None

    def to_dict(self) -> T.Dict[str, T.Any]:
        return {
            "original": self.original,
            "original_id": self.original_id,
            "destination": self.destination,
            "action": self.action,
            "reason": self.reason,
            "original_head": self.original_head,
            "original_dependent": self.original_dependent,
            "relation": self.relation,
            "product": self.product,
        }


class SourceLedger(T.List[SourceEntry]):
    """Where every original line and every removed basic/enhanced edge went."""

    def __init__(self, entries: T.Optional[T.Iterable[SourceEntry]] = None):
        super().__init__(entries or [])

    def entry_for(self, original_id: Id) -> T.Optional[SourceEntry]:
        for entry in self:
            if entry.original_id == original_id and entry.action != "edge":
                return entry
        return None

    def destination_of(self, original_id: Id) -> T.Optional[T.Any]:
        entry = self.entry_for(original_id)
        return None if entry is None else entry.destination

    def edges(self) -> T.List[SourceEntry]:
        return [entry for entry in self if entry.action == "edge"]

    def __repr__(self) -> str:
        return "SourceLedger<%d entries>" % len(self)


@dataclass
class ReviewEntry:
    """A circled original edge, registered under its product triple."""

    source: Id
    target: Id
    relation: str
    original_dependent: T.Optional[Id] = None
    original_head: T.Optional[Id] = None

    @property
    def triple(self) -> T.Tuple[Id, Id, str]:
        return (self.source, self.target, self.relation)

    @property
    def dependent(self) -> Id:
        return self.source

    @property
    def head(self) -> Id:
        return self.target

    def __iter__(self) -> T.Iterator[T.Any]:
        yield self.source
        yield self.target
        yield self.relation

    def __eq__(self, other: T.Any) -> bool:
        if isinstance(other, ReviewEntry):
            return self.triple == other.triple
        if isinstance(other, (tuple, list)) and len(other) == 3:
            return self.triple == tuple(other)
        return False

    def __hash__(self) -> int:
        return hash(self.triple)

    def to_dict(self) -> T.Dict[str, T.Any]:
        return {
            "source": self.source,
            "target": self.target,
            "relation": self.relation,
            "original_dependent": self.original_dependent,
            "original_head": self.original_head,
        }


class ReviewLedger(T.List[ReviewEntry]):
    """The review list: one entry per product ``(source, target, relation)``."""

    def __init__(self, entries: T.Optional[T.Iterable[ReviewEntry]] = None):
        super().__init__(entries or [])

    def register(self, source: Id, target: Id, relation: str,
                 original: T.Optional[EnhancedEdge] = None) -> ReviewEntry:
        if source == target:
            raise SamplingError("A circled edge cannot collapse into a self-loop.")
        if (source, target, relation) in self.triples:
            raise SamplingError(
                "Two circled edges collapsed into the same product triple: %r"
                % ((source, target, relation),)
            )
        entry = ReviewEntry(
            source, target, relation,
            original_dependent=None if original is None else original.dependent,
            original_head=None if original is None else original.head,
        )
        self.append(entry)
        return entry

    @property
    def triples(self) -> T.List[T.Tuple[Id, Id, str]]:
        return [entry.triple for entry in self]

    def __repr__(self) -> str:
        return "ReviewLedger<%d entries>" % len(self)


@dataclass
class SampleResult:
    """The product sentence plus the two audit ledgers."""

    sentence: T.Any
    source_ledger: SourceLedger
    review_ledger: ReviewLedger
    selected: T.Tuple[MergeProposal, ...] = ()

    @property
    def tokenlist(self) -> T.Any:
        return self.sentence

    @property
    def provenance(self) -> SourceLedger:
        return self.source_ledger

    @property
    def review(self) -> ReviewLedger:
        return self.review_ledger

    @property
    def proposals(self) -> T.Tuple[MergeProposal, ...]:
        return self.selected

    def serialize(self) -> str:
        return self.sentence.serialize()

    def read_back(self) -> T.Any:
        """Parse the serialized sample with the normal conllu entry point."""
        from conllu import parse
        return parse(self.serialize())[0]

# ---------------------------------------------------------------------------
# Input normalisation


def _as_edge(value: T.Any) -> EnhancedEdge:
    if isinstance(value, EnhancedEdge):
        return value
    if isinstance(value, dict):
        dependent = value.get("dependent", value.get("from", value.get("source", value.get("dep"))))
        head = value.get("head", value.get("to", value.get("target")))
        relation = value.get("relation", value.get("rel"))
        if dependent is None or head is None or relation is None:
            raise SamplingError("Invalid enhanced edge description: %r" % (value,))
        return EnhancedEdge(dependent, head, relation)
    if isinstance(value, (tuple, list)) and len(value) == 3:
        return EnhancedEdge(value[0], value[1], value[2])
    raise SamplingError("Invalid enhanced edge description: %r" % (value,))


def _as_proposal(value: T.Any) -> MergeProposal:
    if isinstance(value, MergeProposal):
        return value
    if isinstance(value, dict):
        return MergeProposal(
            start=value.get("start"),
            end=value.get("end"),
            form=value.get("form"),
            representative=value.get("representative", value.get("representative_id", value.get("head"))),
            words=value.get("words"),
        )
    if isinstance(value, (tuple, list)):
        if len(value) == 4:
            return MergeProposal(value[0], value[1], value[2], value[3])
        if len(value) == 3:
            return MergeProposal(value[0], value[1], value[2])
    raise SamplingError("Invalid merge proposal: %r" % (value,))


# ---------------------------------------------------------------------------
# Sentence inspection


def _is_empty_id(value: T.Any) -> bool:
    return isinstance(value, tuple) and len(value) == 3 and value[1] == "."


def _is_range_id(value: T.Any) -> bool:
    return isinstance(value, tuple) and len(value) == 3 and value[1] == "-"


def _ordinary(sentence: T.Any) -> T.List[T.Any]:
    return [token for token in sentence if isinstance(token.get("id"), int) and token["id"] > 0]


def _deps_of(token: T.Any) -> T.List[T.Tuple[str, T.Optional[Id]]]:
    deps = token.get("deps")
    result: T.List[T.Tuple[str, T.Optional[Id]]] = []
    if isinstance(deps, list):
        for entry in deps:
            if isinstance(entry, (tuple, list)) and len(entry) == 2:
                relation, head = entry
                if isinstance(relation, str) and (
                    head is None or isinstance(head, int) or isinstance(head, tuple)
                ):
                    result.append((relation, head))
    return result


def _copy_token(token: T.Any, fields: T.Optional[T.Sequence[str]] = None) -> T.Any:
    if fields is None:
        from conllu.models import Token
        return Token(dict(token))
    return _ordered_token(token, fields)


def _ordered_token(token: T.Any, fields: T.Sequence[str]) -> T.Any:
    """Copy a token so that serialization follows CoNLL-U column order."""
    from conllu.models import Token
    data: T.Dict[str, T.Any] = {}
    for field_name in fields:
        data[field_name] = token.get(field_name, "_")
    for key, value in token.items():
        if key not in data:
            data[key] = value
    return Token(data)


def _field_order(sentence: T.Any) -> T.List[str]:
    fields = getattr(sentence, "default_fields", None)
    if fields:
        return [str(field_name) for field_name in fields]
    if sentence:
        return list(sentence[0].keys())
    return ["id", "form", "lemma", "upos", "xpos", "feats", "head", "deprel", "deps", "misc"]


def _original_edges(sentence: T.Any) -> T.List[T.Tuple[Id, EnhancedEdge]]:
    edges: T.List[T.Tuple[Id, EnhancedEdge]] = []
    for token in sentence:
        token_id = token.get("id")
        if not (isinstance(token_id, int) and token_id > 0) and not _is_empty_id(token_id):
            continue
        for relation, head in _deps_of(token):
            if head is not None:
                edges.append((token_id, EnhancedEdge(token_id, head, relation)))
    return edges


# ---------------------------------------------------------------------------
# Validation


def _check_group(sentence_words: T.Mapping[int, T.Any],
                  ranges: T.Sequence[T.Tuple[int, int]],
                  proposal: MergeProposal) -> None:
    for word_id in proposal.words:
        if word_id not in sentence_words:
            raise SamplingError("Merge proposal refers to a missing ordinary word %d." % word_id)

    for range_start, range_end in ranges:
        if proposal.start <= range_end and proposal.end >= range_start:
            inside = proposal.start >= range_start and proposal.end <= range_end
            covers = proposal.start <= range_start and proposal.end >= range_end
            if not (inside or covers):
                raise SamplingError(
                    "Merge proposal %d-%d cuts multiword-token range %d-%d."
                    % (proposal.start, proposal.end, range_start, range_end)
                )

    members = set(proposal.words)
    for word_id in proposal.words:
        if word_id == proposal.representative:
            continue
        head = sentence_words[word_id].get("head")
        if not isinstance(head, int) or head not in members:
            raise SamplingError(
                "Basic head %r of word %d leaves group %d-%d; only the representative may leave."
                % (head, word_id, proposal.start, proposal.end)
            )

    representative_head = sentence_words[proposal.representative].get("head")
    if isinstance(representative_head, int) and representative_head != 0 \
            and representative_head in members:
        raise SamplingError(
            "The representative's basic head %d is inside group %d-%d and would become a self-loop."
            % (representative_head, proposal.start, proposal.end)
        )

    # The internal basic edges must connect every member to the representative.
    adjacency: T.Dict[int, T.Set[int]] = {word_id: set() for word_id in members}
    for word_id in proposal.words:
        head = sentence_words[word_id].get("head")
        if isinstance(head, int) and head in members and head != word_id:
            adjacency[word_id].add(head)
            adjacency[head].add(word_id)
    seen = {proposal.representative}
    stack = [proposal.representative]
    while stack:
        current = stack.pop()
        for neighbour in adjacency[current]:
            if neighbour not in seen:
                seen.add(neighbour)
                stack.append(neighbour)
    if seen != members:
        raise SamplingError(
            "Merge group %d-%d is not connected in the original basic tree."
            % (proposal.start, proposal.end)
        )


# ---------------------------------------------------------------------------
# Numbering


class _Numbering:
    def __init__(self, sentence: T.Any, selected: T.Sequence[MergeProposal]):
        self.words = _ordinary(sentence)
        self.word_by_id = {token["id"]: token for token in self.words}
        self.selected = list(selected)
        self.start_by_proposal = {proposal.start: proposal for proposal in self.selected}
        self.product_of_word: T.Dict[int, int] = {}
        self.group_of_word: T.Dict[int, MergeProposal] = {}
        self.products: T.List[T.Tuple[int, T.Optional[MergeProposal]]] = []
        self.word_for_product: T.Dict[int, int] = {}
        self._build()

    def _build(self) -> None:
        # Products follow the original ordinary-word order.  A basic head is
        # allowed to have a higher product number than its dependent (as in any
        # ordinary CoNLL-U tree); it is mapped, not reordered.
        product = 0
        for word_id in sorted(self.word_by_id):
            if word_id in self.product_of_word:
                continue
            product += 1
            proposal = self.start_by_proposal.get(word_id)
            if proposal is None:
                self.product_of_word[word_id] = product
                self.word_for_product[product] = word_id
                self.products.append((product, None))
                continue
            for member in proposal.words:
                self.product_of_word[member] = product
                self.group_of_word[member] = proposal
            self.products.append((product, proposal))

    def product(self, word_id: T.Optional[Id]) -> T.Optional[Id]:
        if word_id is None:
            return None
        if isinstance(word_id, tuple):
            raise SamplingError("Expected an ordinary word, got %r." % (word_id,))
        if word_id == 0:
            return 0
        if word_id not in self.product_of_word:
            raise SamplingError("Ordinary word %r does not occur in the original sentence." % (word_id,))
        return self.product_of_word[word_id]

    def empty_ids(self, sentence: T.Any) -> T.Dict[Id, Id]:
        result: T.Dict[Id, Id] = {}
        per_anchor: T.Dict[int, int] = {}
        for token in sentence:
            token_id = token.get("id")
            if not _is_empty_id(token_id):
                continue
            anchor = token_id[0]
            if anchor not in self.product_of_word:
                raise SamplingError("Empty node %r has a missing anchor word." % (token_id,))
            product = self.product_of_word[anchor]
            per_anchor[product] = per_anchor.get(product, 0) + 1
            result[token_id] = (product, ".", per_anchor[product])
        return result

    def range_ids(self, sentence: T.Any) -> T.Dict[Id, Id]:
        result: T.Dict[Id, Id] = {}
        for token in sentence:
            token_id = token.get("id")
            if not _is_range_id(token_id):
                continue
            range_start, _, range_end = token_id
            if range_start not in self.product_of_word or range_end not in self.product_of_word:
                raise SamplingError("Multiword-token range %r refers to missing words." % (token_id,))
            first_product = self.product_of_word[range_start]
            last_product = self.product_of_word[range_end]
            if first_product == last_product:
                result[token_id] = first_product
            else:
                result[token_id] = (first_product, "-", last_product)
        return result

    def map_id(self, value: Id, empty_map: T.Mapping[Id, Id],
               range_map: T.Optional[T.Mapping[Id, Id]] = None) -> Id:
        if _is_empty_id(value):
            if value not in empty_map:
                raise SamplingError("Empty node %r does not occur in the original sentence." % (value,))
            return empty_map[value]
        if _is_range_id(value):
            if range_map is None or value not in range_map:
                raise SamplingError("Multiword-token range %r cannot be mapped." % (value,))
            return range_map[value]
        product = self.product(value)
        assert product is not None
        return product

    def map_edge(self, edge: EnhancedEdge, empty_map: T.Mapping[Id, Id],
                 range_map: T.Optional[T.Mapping[Id, Id]] = None) -> T.Tuple[Id, Id, str]:
        return (
            self.map_id(edge.dependent, empty_map, range_map),
            self.map_id(edge.head, empty_map, range_map),
            edge.relation,
        )


# ---------------------------------------------------------------------------
# Selection and rewriting


def _selection_bits(selection: T.Sequence[int], count: int) -> int:
    bits = 0
    for index in selection:
        bits |= 1 << (count - 1 - index)
    return bits


def _non_overlapping_subsets(proposals: T.Sequence[MergeProposal]) -> T.List[T.Tuple[int, ...]]:
    subsets: T.List[T.Tuple[int, ...]] = []

    def visit(index: int, last_end: int, chosen: T.List[int]) -> None:
        if index == len(proposals):
            subsets.append(tuple(chosen))
            return
        visit(index + 1, last_end, chosen)
        proposal = proposals[index]
        if proposal.start > last_end:
            visit(index + 1, proposal.end, chosen + [index])

    visit(0, 0, [])
    return subsets


def _check_circled(numbering: _Numbering, circled: T.Sequence[EnhancedEdge],
                   empty_map: T.Mapping[Id, Id],
                   range_map: T.Optional[T.Mapping[Id, Id]] = None) -> T.List[T.Tuple[Id, Id, str]]:
    triples: T.List[T.Tuple[Id, Id, str]] = []
    for edge in circled:
        try:
            triple = numbering.map_edge(edge, empty_map, range_map)
        except SamplingError as exc:
            raise SamplingError(str(exc))
        source, target, _ = triple
        if source == target:
            raise SamplingError("Circled edge %r collapses into a self-loop." % (edge,))
        if triple in triples:
            raise SamplingError("Two circled edges collapse into %r." % (triple,))
        triples.append(triple)
    return triples


def _is_candidate_valid(numbering: _Numbering, circled: T.Sequence[EnhancedEdge],
                        empty_map: T.Mapping[Id, Id],
                        range_map: T.Optional[T.Mapping[Id, Id]] = None) -> bool:
    try:
        _check_circled(numbering, circled, empty_map, range_map)
    except SamplingError:
        return False
    return True


def _rewrite(sentence: T.Any, selected: T.Sequence[MergeProposal],
             circled: T.Sequence[EnhancedEdge]) -> T.Tuple[T.Any, SourceLedger, ReviewLedger]:
    from conllu.models import Metadata, TokenList

    numbering = _Numbering(sentence, selected)
    empty_map = numbering.empty_ids(sentence)
    range_map = numbering.range_ids(sentence)
    _check_circled(numbering, circled, empty_map, range_map)
    fields = _field_order(sentence)

    source = SourceLedger()
    review = ReviewLedger()

    # Build the surviving ordinary product lines.
    product_tokens: T.Dict[int, T.Any] = {}
    for product, proposal in numbering.products:
        if proposal is None:
            word_id = numbering.word_for_product[product]
            original = numbering.word_by_id[word_id]
            token = _copy_token(original, fields)
            token["id"] = product
            head = original.get("head")
            if isinstance(head, int) and head != 0:
                token["head"] = numbering.product(head)
            else:
                token["head"] = head
            source.append(SourceEntry(original, word_id, product, "kept", "kept", product=product))
        else:
            representative = numbering.word_by_id[proposal.representative]
            token = _copy_token(representative, fields)
            token["id"] = product
            token["form"] = proposal.form
            token["lemma"] = token.get("lemma", proposal.form)
            head = representative.get("head")
            if isinstance(head, int) and head != 0:
                token["head"] = numbering.product(head)
            else:
                token["head"] = head
            source.append(SourceEntry(
                representative, proposal.representative, product, "merged", "representative",
                product=product,
            ))
            for member in proposal.words:
                if member == proposal.representative:
                    continue
                member_token = numbering.word_by_id[member]
                member_head = member_token.get("head")
                source.append(SourceEntry(
                    member_token, member, product, "merged", "merged-word", product=product,
                ))
                if isinstance(member_head, int):
                    source.append(SourceEntry(
                        member_token, member, product, "edge", "internal-head",
                        original_head=member_head, original_dependent=member, product=product,
                    ))
        product_tokens[product] = token

    # Empty nodes stay as independent lines after their anchor's product word.
    empty_by_product: T.Dict[int, T.List[T.Any]] = {}
    empty_original: T.Dict[Id, T.Any] = {}
    for original in sentence:
        original_id = original.get("id")
        if not _is_empty_id(original_id):
            continue
        new_id = empty_map[original_id]
        token = _copy_token(original, fields)
        token["id"] = new_id
        token["deps"] = None
        empty_by_product.setdefault(new_id[0], []).append(token)
        empty_original[new_id] = token
        source.append(SourceEntry(original, original_id, new_id, "kept", "empty-node", product=new_id))

    # Multiword-token ranges are renumbered.  A range wholly inside a product
    # word collapses and only its old line remains in the source ledger.
    ranges_by_start_product: T.Dict[int, T.List[T.Any]] = {}
    for original in sentence:
        original_id = original.get("id")
        if not _is_range_id(original_id):
            continue
        range_start, _, range_end = original_id
        if range_start not in numbering.product_of_word or range_end not in numbering.product_of_word:
            raise SamplingError("Multiword-token range %r refers to missing words." % (original_id,))
        first_product = numbering.product_of_word[range_start]
        last_product = numbering.product_of_word[range_end]
        if first_product == last_product:
            source.append(SourceEntry(
                original, original_id, None, "collapsed", "range-collapsed", product=first_product,
            ))
            continue
        token = _copy_token(original, fields)
        token["id"] = (first_product, "-", last_product)
        ranges_by_start_product.setdefault(first_product, []).append(token)
        source.append(SourceEntry(original, original_id, token["id"], "kept", "range", product=first_product))

    # Enhanced dependencies: decide what survives on product lines.
    circled_keys = [edge.triple for edge in circled]
    retained: T.List[T.Tuple[Id, Id, str, EnhancedEdge]] = []
    seen_retained: T.Dict[T.Tuple[Id, Id, str], bool] = {}
    registered_review: T.Dict[T.Tuple[Id, Id, str], T.Any] = {}

    for dependent_id, edge in _original_edges(sentence):
        try:
            source_product, target_product, relation = numbering.map_edge(edge, empty_map, range_map)
        except SamplingError:
            source.append(SourceEntry(
                None, dependent_id, None, "edge", "unmapped",
                edge.head, edge.dependent, edge.relation,
            ))
            if edge.triple in circled_keys:
                raise SamplingError("Circled edge %r cannot be mapped to the product." % (edge,))
            continue

        triple = (source_product, target_product, relation)
        is_circled = edge.triple in circled_keys
        internal = (
            not _is_empty_id(edge.dependent)
            and not _is_empty_id(edge.head)
            and isinstance(edge.dependent, int)
            and isinstance(edge.head, int)
            and numbering.group_of_word.get(edge.dependent) is numbering.group_of_word.get(edge.head)
            and numbering.group_of_word.get(edge.dependent) is not None
        )
        if internal:
            source.append(SourceEntry(
                None, dependent_id, None, "edge", "internal", edge.head,
                edge.dependent, edge.relation, product=triple,
            ))
            if is_circled:
                raise SamplingError("Circled edge %r collapses inside a merged group." % (edge,))
            continue
        if source_product == target_product:
            source.append(SourceEntry(
                None, dependent_id, None, "edge", "self", edge.head,
                edge.dependent, edge.relation, product=source_product,
            ))
            if is_circled:
                raise SamplingError("Circled edge %r collapses into a self-loop." % (edge,))
            continue

        if triple in seen_retained:
            source.append(SourceEntry(
                None, dependent_id, None, "edge", "duplicate", edge.head,
                edge.dependent, edge.relation, product=triple,
            ))
            if is_circled:
                if triple in registered_review:
                    raise SamplingError("Two circled edges collapse into %r." % (triple,))
                # A non-circled copy supplied the product edge.  The circled
                # original still gets its single review registration.
                review_entry = review.register(source_product, target_product, relation, edge)
                registered_review[triple] = review_entry
            continue

        seen_retained[triple] = is_circled
        retained.append((source_product, target_product, relation, edge))
        source.append(SourceEntry(
            None, dependent_id, triple, "edge", "retained", edge.head,
            edge.dependent, edge.relation, product=source_product,
        ))
        if is_circled:
            review_entry = review.register(source_product, target_product, relation, edge)
            registered_review[triple] = review_entry

    # Write surviving enhanced edges to their dependent product line.
    deps_by_id: T.Dict[Id, T.List[T.Tuple[str, Id]]] = {}
    for source_product, target_product, relation, _ in retained:
        deps_by_id.setdefault(source_product, []).append((relation, target_product))

    for product, token in product_tokens.items():
        token["deps"] = deps_by_id.get(product) or None
    for new_id, token in empty_original.items():
        deps = deps_by_id.get(new_id)
        token["deps"] = deps or None

    # Assemble CoNLL-U order: range before its first word; product word; then
    # the empty nodes anchored to that product word in original order.
    output: T.List[T.Any] = []
    for product, _ in numbering.products:
        output.extend(ranges_by_start_product.get(product, []))
        output.append(product_tokens[product])
        output.extend(empty_by_product.get(product, []))

    metadata = getattr(sentence, "metadata", None)
    default_fields = getattr(sentence, "default_fields", None)
    tokenlist = TokenList(
        output,
        metadata=Metadata(dict(metadata)) if metadata else Metadata(),
        default_fields=default_fields,
    )
    return tokenlist, source, review


def sample_sentence(sentence: T.Any,
                    proposals: T.Iterable[T.Any],
                    circled_edges: T.Optional[T.Iterable[T.Any]] = None,
                    *,
                    flagged_edges: T.Optional[T.Iterable[T.Any]] = None,
                    review_edges: T.Optional[T.Iterable[T.Any]] = None,
                    flagged: T.Optional[T.Iterable[T.Any]] = None) -> SampleResult:
    """Produce one compact, read-back-safe sample sentence.

    ``sentence`` is a parsed :class:`~conllu.TokenList`.  ``proposals`` are
    :class:`MergeProposal` objects (tuples or dicts are accepted too).
    ``circled_edges``/``flagged_edges`` list the original enhanced edges that
    must stay individually discoverable on the product and in the review ledger.

    The selection keeps as few ordinary word lines as possible.  Ties are broken
    by the registration order of the proposals: the earliest proposal wins.
    """
    from conllu.models import TokenList

    if not isinstance(sentence, TokenList):
        raise SamplingError("sample_sentence needs a parsed TokenList as input.")

    if sum(value is not None for value in (circled_edges, flagged_edges, review_edges, flagged)) > 1:
        raise SamplingError("Give circled edges once.")

    proposal_values = [_as_proposal(value) for value in proposals]
    edges = circled_edges if circled_edges is not None else flagged_edges
    if edges is None:
        edges = review_edges if review_edges is not None else flagged
    circled = [_as_edge(value) for value in (edges or [])]

    words = {token["id"]: token for token in _ordinary(sentence)}
    ranges = [(token["id"][0], token["id"][2]) for token in sentence if _is_range_id(token.get("id"))]

    for proposal in proposal_values:
        _check_group(words, ranges, proposal)

    original_edge_keys = [edge.triple for _, edge in _original_edges(sentence)]
    for edge in circled:
        if edge.triple not in original_edge_keys:
            raise SamplingError("Circled edge does not occur in the sentence: %r" % (edge,))

    best_key: T.Optional[T.Tuple[int, int, T.Tuple[int, ...]]] = None
    best_selection: T.Optional[T.Tuple[int, ...]] = None
    best_output: T.Optional[T.Tuple[T.Any, SourceLedger, ReviewLedger]] = None

    for selection in _non_overlapping_subsets(proposal_values):
        selected = [proposal_values[index] for index in selection]
        numbering = _Numbering(sentence, selected)
        empty_map = numbering.empty_ids(sentence)
        range_map = numbering.range_ids(sentence)
        if not _is_candidate_valid(numbering, circled, empty_map, range_map):
            continue
        gain = sum(proposal.removed for proposal in selected)
        order = _selection_bits(selection, len(proposal_values))
        key = (-gain, -order, selection)
        if best_key is None or key < best_key:
            best_key = key
            best_selection = selection
            best_output = _rewrite(sentence, selected, circled)

    if best_output is None:
        raise SamplingError("No non-overlapping selection can represent the circled edges.")

    selected = tuple(proposal_values[index] for index in (best_selection or ()))
    output, source, review = best_output
    return SampleResult(output, source, review, selected)


def sample(sentence: T.Any,
           proposals: T.Iterable[T.Any],
           circled_edges: T.Optional[T.Iterable[T.Any]] = None,
           **kwargs: T.Any) -> SampleResult:
    """Alias for :func:`sample_sentence`."""
    return sample_sentence(sentence, proposals, circled_edges, **kwargs)


def sample_corpus(sentences: T.Iterable[T.Any],
                  proposals: T.Iterable[T.Iterable[T.Any]],
                  circled_edges: T.Optional[T.Iterable[T.Iterable[T.Any]]] = None,
                  **kwargs: T.Any) -> T.List[SampleResult]:
    """Sample several sentences, one proposal collection per sentence."""
    sentence_list = list(sentences)
    proposal_groups = list(proposals)
    if circled_edges is not None:
        edge_groups = list(circled_edges)
    else:
        edge_groups = [None] * len(sentence_list)
    if len(proposal_groups) != len(sentence_list):
        raise SamplingError("There must be one proposal collection per sentence.")
    if len(edge_groups) != len(sentence_list):
        raise SamplingError("There must be one circled-edge collection per sentence.")
    return [
        sample_sentence(sentence, proposal_groups[index], edge_groups[index], **kwargs)
        for index, sentence in enumerate(sentence_list)
    ]


Proposal = MergeProposal
MergeSuggestion = MergeProposal
MergeCandidate = MergeProposal
Edge = EnhancedEdge
ProvenanceLedger = SourceLedger
ReviewSheet = ReviewLedger
Sample = SampleResult

__all__ = [
    "CircledEdge", "Edge", "EnhancedEdge", "MergeCandidate", "MergeProposal",
    "MergeSuggestion", "Proposal", "ProvenanceLedger", "ReviewEntry", "ReviewLedger",
    "ReviewSheet", "Sample", "SampleResult", "SamplingError", "SourceEntry",
    "SourceLedger", "sample", "sample_corpus", "sample_sentence",
]
