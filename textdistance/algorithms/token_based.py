from __future__ import annotations

# built-in
from collections.abc import Mapping
from functools import reduce
from itertools import islice, permutations, repeat
from math import log
from typing import Callable, Iterable, Sequence

# app
from .base import Base as _Base, BaseSimilarity as _BaseSimilarity
from .edit_based import DamerauLevenshtein


_UNSET = object()


__all__ = [
    'Jaccard', 'Sorensen', 'Tversky', 'TverskyBag', 'TverskyMatch',
    'Overlap', 'Cosine', 'Tanimoto', 'MongeElkan', 'Bag',

    'jaccard', 'sorensen', 'tversky', 'tversky_bag', 'sorensen_dice', 'dice',
    'overlap', 'cosine', 'tanimoto', 'monge_elkan', 'bag',
]


class Jaccard(_BaseSimilarity):
    """
    Compute the Jaccard similarity between the two sequences.
    They should contain hashable items.
    The return value is a float between 0 and 1, where 1 means equal,
    and 0 totally different.

    https://en.wikipedia.org/wiki/Jaccard_index
    https://github.com/Yomguithereal/talisman/blob/master/src/metrics/jaccard.js
    """

    def __init__(
        self,
        qval: int = 1,
        as_set: bool = False,
        external: bool = True,
    ) -> None:
        self.qval = qval
        self.as_set = as_set
        self.external = external

    def maximum(self, *sequences: Sequence) -> int:
        return 1

    def __call__(self, *sequences: Sequence) -> float:
        result = self.quick_answer(*sequences)
        if result is not None:
            return result

        sequences = self._get_counters(*sequences)               # sets
        intersection = self._intersect_counters(*sequences)      # set
        intersection = self._count_counters(intersection)        # int
        union = self._union_counters(*sequences)                 # set
        union = self._count_counters(union)                      # int
        return intersection / union


class Sorensen(_BaseSimilarity):
    """
    Compute the Sorensen distance between the two sequences.
    They should contain hashable items.
    The return value is a float between 0 and 1, where 1 means equal,
    and 0 totally different.

    https://en.wikipedia.org/wiki/S%C3%B8rensen%E2%80%93Dice_coefficient
    https://github.com/Yomguithereal/talisman/blob/master/src/metrics/dice.js
    """

    def __init__(self, qval: int = 1, as_set: bool = False, external: bool = True) -> None:
        self.qval = qval
        self.as_set = as_set
        self.external = external

    def maximum(self, *sequences: Sequence) -> int:
        return 1

    def __call__(self, *sequences: Sequence) -> float:
        result = self.quick_answer(*sequences)
        if result is not None:
            return result

        sequences = self._get_counters(*sequences)               # sets
        count = sum(self._count_counters(s) for s in sequences)
        intersection = self._intersect_counters(*sequences)      # set
        intersection = self._count_counters(intersection)        # int
        return 2.0 * intersection / count


class TverskyMatch(float):
    """Result of matching two token sequences for :class:`Tversky`.

    ``pairs`` contains ``(left_index, right_index)`` pairs in left-to-right
    order. ``left_unmatched`` and ``right_unmatched`` contain token positions
    that were not paired. ``similarity`` is the directional Tversky score for
    this matching, computed with the caller's ``alpha`` and ``beta``.

    The object behaves like the score itself (it is a ``float`` subclass),
    and is also unpackable as ``(pairs, left_unmatched, right_unmatched,
    similarity)``. Its report fields are readable as attributes or by name.
    """

    def __new__(
        cls,
        pairs: Sequence[tuple[int, int]],
        left_unmatched: Sequence[int],
        right_unmatched: Sequence[int],
        similarity: float,
    ) -> TverskyMatch:
        instance = super().__new__(cls, similarity)
        instance.pairs = tuple(pairs)
        instance.left_unmatched = tuple(left_unmatched)
        instance.right_unmatched = tuple(right_unmatched)
        instance.similarity = float(similarity)
        return instance

    @property
    def matched(self) -> tuple[tuple[int, int], ...]:
        return self.pairs

    @property
    def matches(self) -> tuple[tuple[int, int], ...]:
        return self.pairs

    @property
    def matched_pairs(self) -> tuple[tuple[int, int], ...]:
        return self.pairs

    @property
    def unmatched_left(self) -> tuple[int, ...]:
        return self.left_unmatched

    @property
    def unmatched_right(self) -> tuple[int, ...]:
        return self.right_unmatched

    @property
    def left_remaining(self) -> tuple[int, ...]:
        return self.left_unmatched

    @property
    def right_remaining(self) -> tuple[int, ...]:
        return self.right_unmatched

    @property
    def remaining_left(self) -> tuple[int, ...]:
        return self.left_unmatched

    @property
    def remaining_right(self) -> tuple[int, ...]:
        return self.right_unmatched

    @property
    def matched_positions(self) -> tuple[tuple[int, int], ...]:
        return self.pairs

    @property
    def score(self) -> float:
        return self.similarity

    @property
    def value(self) -> float:
        return self.similarity

    def as_dict(self) -> dict:
        return {
            'pairs': self.pairs,
            'left_unmatched': self.left_unmatched,
            'right_unmatched': self.right_unmatched,
            'similarity': self.similarity,
        }

    def keys(self):
        return self.as_dict().keys()

    def values(self):
        return self.as_dict().values()

    def items(self):
        return self.as_dict().items()

    def get(self, key, default=None):
        try:
            return self._report_value(key)
        except KeyError:
            return default

    def _report_value(self, key):
        aliases = {
            'pairs': self.pairs,
            'matches': self.pairs,
            'matched': self.pairs,
            'matched_pairs': self.pairs,
            'left_unmatched': self.left_unmatched,
            'unmatched_left': self.left_unmatched,
            'remaining_left': self.left_unmatched,
            'left_remaining': self.left_unmatched,
            'right_unmatched': self.right_unmatched,
            'unmatched_right': self.right_unmatched,
            'remaining_right': self.right_unmatched,
            'right_remaining': self.right_unmatched,
            'similarity': self.similarity,
            'score': self.similarity,
            'value': self.similarity,
        }
        try:
            return aliases[key]
        except KeyError:
            raise KeyError(key) from None

    def __iter__(self):
        return iter((self.pairs, self.left_unmatched, self.right_unmatched, self.similarity))

    def __len__(self) -> int:
        return 4

    def __getitem__(self, index):
        if isinstance(index, str):
            return self._report_value(index)
        return (self.pairs, self.left_unmatched, self.right_unmatched, self.similarity)[index]

    def __eq__(self, other: object) -> bool:
        if isinstance(other, TverskyMatch):
            return tuple(self) == tuple(other)
        if isinstance(other, (tuple, list)):
            return tuple(self) == tuple(other)
        if isinstance(other, Mapping):
            return self.as_dict() == dict(other)
        return float.__eq__(self, other)

    def __ne__(self, other: object) -> bool:
        result = self.__eq__(other)
        if result is NotImplemented:
            return result
        return not result

    __hash__ = float.__hash__

    def __repr__(self) -> str:
        return (
            'TverskyMatch(pairs={!r}, left_unmatched={!r}, right_unmatched={!r}, '
            'similarity={!r})'
        ).format(self.pairs, self.left_unmatched, self.right_unmatched, self.similarity)


class Tversky(_BaseSimilarity):
    """
    Compute the Tversky index for two sequences.
    They should contain hashable items.
    The return value is a float between 0 and 1, where 1 means equal,
    and 0 totally different

    By default this preserves the classic set/bag-of-tokens behavior. Pass
    ``bag=True`` or explicit ``aliases`` (or call :meth:`match`) to use
    occurrence matching with maximum cardinality.

    https://en.wikipedia.org/wiki/Tversky_index
    https://github.com/Yomguithereal/talisman/blob/master/src/metrics/tversky.js
    """

    def __init__(
        self,
        qval: int = 1,
        ks: Sequence[float] = None,
        bias: float | None = None,
        as_set: bool = False,
        external: bool = True,
        aliases: Mapping | Iterable[tuple] | Callable | None = None,
        bag: bool = False,
        alpha: float | None = None,
        beta: float | None = None,
    ) -> None:
        self.qval = qval
        self.ks = ks or repeat(1)
        self.bias = bias
        self.as_set = as_set
        self.external = external
        self.aliases = aliases
        self.bag = bag or aliases is not None
        if alpha is not None or beta is not None:
            weights = list(islice(self.ks, 2))
            if len(weights) == 1:
                weights.append(weights[0])
            if len(weights) != 2:
                weights = [1, 1]
            if alpha is not None:
                weights[0] = alpha
            if beta is not None:
                weights[1] = beta
            self.ks = weights

    def maximum(self, *sequences: Sequence) -> int:
        return 1

    def __call__(
        self,
        *sequences: Sequence,
        aliases: Mapping | Iterable[tuple] | Callable | None = _UNSET,
        as_set: bool | None = None,
        alpha: float | None = None,
        beta: float | None = None,
    ) -> TverskyMatch | float:
        if len(sequences) == 3 and aliases is _UNSET:
            sequences, aliases = sequences[:2], sequences[2]
        if aliases is not _UNSET or self.bag:
            if len(sequences) == 2:
                if aliases is _UNSET:
                    aliases = self.aliases
                return self.match(
                    *sequences,
                    aliases=aliases,
                    as_set=as_set,
                    alpha=alpha,
                    beta=beta,
                )
            if len(sequences) == 0:
                return self.maximum()
            if len(sequences) == 1:
                return self.maximum()
        return self._classic_call(*sequences)

    def similarity(
        self,
        *sequences: Sequence,
        aliases: Mapping | Iterable[tuple] | Callable | None = _UNSET,
        as_set: bool | None = None,
        alpha: float | None = None,
        beta: float | None = None,
    ) -> TverskyMatch | float:
        if aliases is not _UNSET or self.bag:
            return self(
                *sequences,
                aliases=aliases,
                as_set=as_set,
                alpha=alpha,
                beta=beta,
            )
        return super().similarity(*sequences)

    def _classic_call(self, *sequences: Sequence) -> float:
        quick_result = self.quick_answer(*sequences)
        if quick_result is not None:
            return quick_result

        sequences = self._get_counters(*sequences)                # sets
        intersection = self._intersect_counters(*sequences)       # set
        intersection = self._count_counters(intersection)         # int
        sequences = [self._count_counters(s) for s in sequences]  # ints
        ks = list(islice(self.ks, len(sequences)))

        if len(sequences) != 2 or self.bias is None:
            result = intersection
            for k, s in zip(ks, sequences):
                result += k * (s - intersection)
            return intersection / result

        s1, s2 = sequences
        alpha, beta = ks
        a_val = min([s1, s2])
        b_val = max([s1, s2])
        c_val = intersection + self.bias
        result = alpha * beta * (a_val - b_val) + b_val * beta
        return c_val / (result + c_val)

    def match(
        self,
        left: Sequence,
        right: Sequence,
        aliases: Mapping | Iterable[tuple] | Callable | None = None,
        *,
        as_set: bool | None = None,
        alpha: float | None = None,
        beta: float | None = None,
    ) -> TverskyMatch:
        """Match token occurrences and score them directionally.

        Each occurrence is matched at most once. Equal tokens are always
        matchable. ``aliases`` adds explicit matchable pairs and is a mapping,
        an iterable of pairs, or a predicate ``(left_token, right_token) ->
        bool``. Both directions of every explicit pair are allowed. Alias
        relations are not transitively closed.

        The matching has maximum cardinality and is built deterministically
        from the caller's original token order. Each left occurrence is
        considered from left to right and tries candidate right occurrences
        in their original left-to-right order; when its preferred right
        occurrence is taken, an augmenting path reassigns earlier pairs so the
        total number of pairs cannot be reduced. This makes the reported
        evidence stable and avoids greedily locking a flexible occurrence to
        the only candidate of a later, more constrained one.

        Unmatched occurrences are penalized exactly like in the regular
        Tversky index: with ``alpha`` and ``beta`` from ``ks`` (or the keyword
        overrides), the score is
        ``matched / (matched + alpha * left_unmatched + beta * right_unmatched)``.

        The returned :class:`TverskyMatch` reports matched positions,
        remaining occurrences, and the score; input texts are not modified.
        """
        left = list(left)
        right = list(right)
        if as_set is None:
            as_set = self.as_set

        if aliases is None:
            aliases = getattr(self, 'aliases', None)
        if alpha is None or beta is None:
            default_alpha, default_beta = self._get_weights()
            alpha = default_alpha if alpha is None else alpha
            beta = default_beta if beta is None else beta

        left_indices = list(range(len(left)))
        right_indices = list(range(len(right)))
        if as_set:
            left_indices = self._first_occurrence_indices(left)
            right_indices = self._first_occurrence_indices(right)
        match_left = [left[i] for i in left_indices]
        match_right = [right[i] for i in right_indices]

        adjacency = self._get_adjacency(match_left, match_right, aliases)
        pairs = self._choose_pairs(adjacency, len(match_right))
        pairs = sorted(
            (left_indices[left_index], right_indices[right_index])
            for left_index, right_index in pairs
        )
        matched_left = {left_index for left_index, _ in pairs}
        matched_right = {right_index for _, right_index in pairs}
        left_unmatched = [i for i in left_indices if i not in matched_left]
        right_unmatched = [i for i in right_indices if i not in matched_right]

        intersection = len(pairs)
        denominator = intersection + alpha * len(left_unmatched) + beta * len(right_unmatched)
        similarity = intersection / denominator if denominator else 1.0

        return TverskyMatch(
            pairs=pairs,
            left_unmatched=left_unmatched,
            right_unmatched=right_unmatched,
            similarity=similarity,
        )

    def bag_similarity(
        self,
        left: Sequence,
        right: Sequence,
        aliases: Mapping | Iterable[tuple] | Callable | None = None,
        *,
        as_set: bool | None = None,
        alpha: float | None = None,
        beta: float | None = None,
    ) -> float:
        result = self.match(
            left,
            right,
            aliases,
            as_set=as_set,
            alpha=alpha,
            beta=beta,
        )
        return result.similarity

    similarity_bag = bag_similarity
    match_bag = match

    def _get_weights(self) -> tuple[float, float]:
        weights = list(islice(self.ks, 2))
        if len(weights) == 1:
            weights.append(weights[0])
        if len(weights) != 2:
            weights = [1, 1]
        return weights[0], weights[1]

    def _choose_pairs(
        self,
        adjacency: Sequence[Sequence[int]],
        right_count: int,
    ) -> list[tuple[int, int]]:
        right_partner = [-1] * right_count
        for left_index in range(len(adjacency)):
            self._augment(adjacency, left_index, right_partner, set())
        return [
            (left_index, right_index)
            for right_index, left_index in enumerate(right_partner)
            if left_index >= 0
        ]

    def _augment(
        self,
        adjacency: Sequence[Sequence[int]],
        left_index: int,
        right_partner: list[int],
        seen: set[int],
    ) -> bool:
        for right_index in adjacency[left_index]:
            if right_index in seen:
                continue
            seen.add(right_index)
            current = right_partner[right_index]
            if current < 0 or self._augment(adjacency, current, right_partner, seen):
                right_partner[right_index] = left_index
                return True
        return False

    def _get_adjacency(
        self,
        left: Sequence,
        right: Sequence,
        aliases: Mapping | Iterable[tuple] | Callable | None,
    ) -> list[list[int]]:
        if callable(aliases):
            can_match = aliases
        else:
            allowed = self._get_alias_pairs(aliases)
            can_match = lambda a, b: (a, b) in allowed
        adjacency = []
        for litem in left:
            row = []
            for rindex, ritem in enumerate(right):
                if litem == ritem or can_match(litem, ritem):
                    row.append(rindex)
            adjacency.append(row)
        return adjacency

    @staticmethod
    def _get_alias_pairs(aliases) -> set[tuple]:
        if aliases is None:
            return set()
        if isinstance(aliases, Mapping):
            pairs = set()
            for key, values in aliases.items():
                if isinstance(values, (str, bytes)) or not isinstance(values, Iterable):
                    values = (values,)
                for value in values:
                    pairs.add((key, value))
        else:
            pairs = {tuple(pair) for pair in aliases}
        return pairs | {(right, left) for left, right in pairs}

    @staticmethod
    def _first_occurrence_indices(tokens: Sequence) -> list[int]:
        seen_hashable = set()
        seen_unhashable = []
        result = []
        for index, token in enumerate(tokens):
            try:
                if token in seen_hashable:
                    continue
                seen_hashable.add(token)
            except TypeError:
                if any(token == previous for previous in seen_unhashable):
                    continue
                seen_unhashable.append(token)
            result.append(index)
        return result


class TverskyBag(Tversky):
    """Tversky index with explicit token-occurrence matching.

    This is a convenience subclass of :class:`Tversky`; ``match`` is available
    on both classes. Calling the instance returns only the score, while
    ``match`` returns the matching report.
    """

    def __init__(self, *args, **kwargs) -> None:
        kwargs.setdefault('bag', True)
        super().__init__(*args, **kwargs)

    def __call__(
        self,
        left: Sequence,
        right: Sequence,
        aliases: Mapping | Iterable[tuple] | Callable | None = None,
        *,
        as_set: bool | None = None,
        alpha: float | None = None,
        beta: float | None = None,
    ) -> float:
        return self.bag_similarity(
            left,
            right,
            aliases,
            as_set=as_set,
            alpha=alpha,
            beta=beta,
        )


class Overlap(_BaseSimilarity):
    """
    Compute the Overlap coefficient for two sequences.
    They should contain hashable items.
    The return value is a float between 0 and 1, where 1 means equal,
    and 0 totally different

    https://en.wikipedia.org/wiki/Overlap_coefficient
    https://github.com/Yomguithereal/talisman/blob/master/src/metrics/overlap.js
    """

    def __init__(
        self,
        qval: int = 1,
        as_set: bool = False,
        external: bool = True,
    ) -> None:
        self.qval = qval
        self.as_set = as_set
        self.external = external

    def maximum(self, *sequences: Sequence) -> int:
        return 1

    def __call__(self, *sequences: Sequence) -> float:
        result = self.quick_answer(*sequences)
        if result is not None:
            return result

        sequences = self._get_counters(*sequences)                  # sets
        intersection = self._intersect_counters(*sequences)         # set
        intersection = self._count_counters(intersection)           # int
        sequences = [self._count_counters(s) for s in sequences]    # ints

        return intersection / min(sequences)


class Cosine(_BaseSimilarity):
    """
    Compute the Cosine similarity (Ochiai coefficient) for two sequences.
    They should contain hashable items.
    The return value is a float between 0 and 1, where 1 means equal,
    and 0 totally different

    https://en.wikipedia.org/wiki/Cosine_similarity
    https://github.com/Yomguithereal/talisman/blob/master/src/metrics/cosine.js
    """

    def __init__(
        self,
        qval: int = 1,
        as_set: bool = False,
        external: bool = True,
    ) -> None:
        self.qval = qval
        self.as_set = as_set
        self.external = external

    def maximum(self, *sequences: Sequence) -> int:
        return 1

    def __call__(self, *sequences: Sequence) -> float:
        result = self.quick_answer(*sequences)
        if result is not None:
            return result

        sequences = self._get_counters(*sequences)                  # sets
        intersection = self._intersect_counters(*sequences)         # set
        intersection = self._count_counters(intersection)           # int
        sequences = [self._count_counters(s) for s in sequences]    # ints
        prod = reduce(lambda x, y: x * y, sequences)

        return intersection / pow(prod, 1.0 / len(sequences))


class Tanimoto(Jaccard):
    """
    Compute the Tanimoto distance between two sequences.
    They should contain hashable items.
    The return value is a float between -inf and 0, where 0 means equal,
    and -inf totally different
    
    This is identical to the Jaccard similarity coefficient
    and the Tversky index for alpha=1 and beta=1.

    https://en.wikipedia.org/wiki/Jaccard_index#Tanimoto_similarity_and_distance
    """

    def __call__(self, *sequences: Sequence) -> float:
        result = super().__call__(*sequences)
        if result == 0:
            return float('-inf')
        else:
            return log(result, 2)


class MongeElkan(_BaseSimilarity):
    """
    Compute the Monge Elkan distance between two sequences.
    They should contain hashable items.
    The return value is a float between 0 and 2, where 2 means equal,
    and 0 totally different.
    
    https://www.academia.edu/200314/Generalized_Monge-Elkan_Method_for_Approximate_Text_String_Comparison
    http://www.cs.cmu.edu/~wcohen/postscript/kdd-2003-match-ws.pdf
    https://github.com/Yomguithereal/talisman/blob/master/src/metrics/monge-elkan.js
    """
    _damerau_levenshtein = DamerauLevenshtein()

    def __init__(
        self,
        algorithm=_damerau_levenshtein,
        symmetric: bool = False,
        qval: int = 1,
        external: bool = True,
    ) -> None:
        self.algorithm = algorithm
        self.symmetric = symmetric
        self.qval = qval
        self.external = external

    def maximum(self, *sequences: Sequence) -> float:
        result = self.algorithm.maximum(sequences)
        for seq in sequences:
            if seq:
                result = max(result, self.algorithm.maximum(*seq))
        return result

    def _calc(self, seq, *sequences: Sequence) -> float:
        if not seq:
            return 0
        maxes = []
        for c1 in seq:
            for s in sequences:
                max_sim = float('-inf')
                for c2 in s:
                    max_sim = max(max_sim, self.algorithm.similarity(c1, c2))
                maxes.append(max_sim)
        return sum(maxes) / len(seq) / len(maxes)

    def __call__(self, *sequences: Sequence) -> float:
        quick_result = self.quick_answer(*sequences)
        if quick_result is not None:
            return quick_result
        sequences = self._get_sequences(*sequences)

        if self.symmetric:
            result = []
            for seqs in permutations(sequences):
                result.append(self._calc(*seqs))
            return sum(result) / len(result)
        else:
            return self._calc(*sequences)


class Bag(_Base):
    """
    Compute the Bag distance between two sequences.
    They should contain hashable items.
    The return value is a float between 0 and N, where 0 means equal,
    and N totally different. N would, at most, be the length of the 
    longest sequence in the comparison.
    
    http://www-db.disi.unibo.it/research/papers/SPIRE02.pdf
    https://github.com/Yomguithereal/talisman/blob/master/src/metrics/bag.js
    """

    def __call__(self, *sequences: Sequence) -> float:
        sequences = self._get_counters(*sequences)              # sets
        intersection = self._intersect_counters(*sequences)     # set
        return max(self._count_counters(sequence - intersection) for sequence in sequences)


bag = Bag()
cosine = Cosine()
dice = Sorensen()
jaccard = Jaccard()
monge_elkan = MongeElkan()
overlap = Overlap()
sorensen = Sorensen()
sorensen_dice = Sorensen()
# sorensen_dice = Tversky(ks=[.5, .5])
tanimoto = Tanimoto()
tversky = Tversky()
tversky_bag = TverskyBag()
