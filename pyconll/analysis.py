"""
Joint morphological analysis tables that accompany a CoNLL-U corpus.

pyconll reads the FEATS column of a token as independent value sets per feature, so multiplying
those sets out suggests feature pairings that were never actually approved. This module implements
the companion *joint analysis table*: each participating ordinary token records its exact approved
analysis tuples, and a registry of feature groups (columns of allowed values, read as their full
Cartesian product) is shared across all tokens. A token claims whichever groups union exactly to
its approved analyses, and a group claimed by several tokens is only paid for once. Solving picks
the cheapest set of actually shared groups, breaking ties by the registered group ids.

The table is stored apart from the corpus: the CoNLL-U file keeps its original forms, lemmas,
basic edges, DEPS, and empty nodes, and is still read back with pyconll exactly as before.
"""

import enum
import functools
import itertools
import json
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from os import PathLike
from typing import Any, Optional

from pyconll.conllu import Sentence, Token

type Analysis = tuple[tuple[str, str], ...]
"""One complete approved analysis, as (feature, value) pairs sorted by feature."""

type Columns = tuple[tuple[str, tuple[str, ...]], ...]
"""Canonical group columns: features sorted, each mapped to its sorted allowed values."""


class AnalysisError(ValueError):
    """Error raised for inconsistent orders or unsatisfiable analysis requirements."""


class Status(enum.StrEnum):
    """The per-record outcome of looking a token up in a joint analysis table."""

    OK = "ok"
    NO_JOINT_ANALYSIS = "no_joint_analysis"
    NOT_ORDINARY_TOKEN = "not_ordinary_token"
    MISSING_TOKEN = "missing_token"


def canonical_analysis(pairs: Mapping[str, str] | Iterable[tuple[str, str]]) -> Analysis:
    """
    Create the canonical form of one complete analysis.

    Args:
        pairs: The (feature, value) pairs of the analysis, in any order.

    Returns:
        The pairs sorted by feature name.
    """
    items = pairs.items() if isinstance(pairs, Mapping) else pairs
    return tuple(sorted(items))


def canonical_columns(columns: Mapping[str, Iterable[str]]) -> Columns:
    """
    Create the canonical form of a group's columns.

    Args:
        columns: A mapping of feature names to their allowed values.

    Returns:
        The columns with features and values sorted.
    """
    return tuple(sorted((feature, tuple(sorted(values))) for feature, values in columns.items()))


@functools.lru_cache(maxsize=None)
def _cartesian(columns: Columns) -> frozenset[Analysis]:
    """
    Compute the full Cartesian product of a group's columns, once per distinct template.

    Only the features actually listed in the columns take part in the product; unrelated features
    of the token are never multiplied in. Repeated templates across groups and tokens share the
    same cached result.

    Args:
        columns: The canonical columns to multiply out.

    Returns:
        The set of analyses the columns stand for.
    """
    features = tuple(feature for feature, _ in columns)
    return frozenset(
        tuple(zip(features, combo))
        for combo in itertools.product(*(values for _, values in columns))
    )


@dataclass(frozen=True)
class FeatureGroup:
    """
    A registered feature group: columns of allowed values read as their full Cartesian product.
    """

    gid: str
    columns: Columns
    cost: int

    @property
    def features(self) -> tuple[str, ...]:
        """The features constrained by this group, in sorted order."""
        return tuple(feature for feature, _ in self.columns)

    @property
    def analyses(self) -> frozenset[Analysis]:
        """The analyses this group stands for: the Cartesian product of its columns."""
        return _cartesian(self.columns)


@dataclass(frozen=True)
class WordOrder:
    """
    The per-token part of an order: approved analyses and the groups the token may claim.
    """

    sentence: str
    token: str
    approved: frozenset[Analysis]
    groups: tuple[str, ...]


@dataclass(frozen=True)
class WordAssignment:
    """
    A token's entry in a solved table: which groups it claims and its legal analyses.
    """

    sentence: str
    token: str
    available: tuple[str, ...]
    claimed: tuple[str, ...]
    analyses: tuple[Analysis, ...]


@dataclass(frozen=True)
class FeatPosition:
    """
    Where one approved value sits in the token's original FEATS.
    """

    feature: str
    value: str
    present: bool


@dataclass(frozen=True)
class LegalCombo:
    """
    One truly legal combo for a token and its positions in the original FEATS.
    """

    analysis: Analysis
    positions: tuple[FeatPosition, ...]


@dataclass(frozen=True)
class GroupVerdict:
    """
    Why an available group passed or failed for a token.

    Attributes:
        gid: The registered group id.
        available: Whether the token's order allows it to claim this group at all.
        claimed: Whether the solved table has the token claim this group.
        extra: The analyses the group carries beyond the approved ones.
        missing: The approved analyses the group fails to carry.
        unknown_features: The group's features that do not exist in the token's FEATS.
    """

    gid: str
    available: bool
    claimed: bool
    extra: tuple[Analysis, ...]
    missing: tuple[Analysis, ...]
    unknown_features: tuple[str, ...]


@dataclass(frozen=True)
class WordReport:
    """
    The lookup result for one token of the corpus against the joint analysis table.
    """

    sentence: str
    token: str
    status: Status
    feats: Optional[dict[str, frozenset[str]]]
    legal: tuple[LegalCombo, ...]
    verdicts: tuple[GroupVerdict, ...]


class AnalysisOrder:
    """
    The full input: registered feature groups with costs, plus each participating token's order.
    """

    def __init__(self) -> None:
        """
        Create an empty order with no registered groups and no words.
        """
        self.groups: dict[str, FeatureGroup] = {}
        self.words: list[WordOrder] = []
        self._refs: set[tuple[str, str]] = set()

    def register_group(self, gid: str, columns: Mapping[str, Iterable[str]], cost: int) -> None:
        """
        Register a feature group and its cost.

        Args:
            gid: The id the group is registered under.
            columns: A mapping of feature names to their allowed values, read as a full Cartesian
                product.
            cost: The registered cost, paid once no matter how many tokens claim the group.

        Raises:
            AnalysisError: If the id is already registered, the cost is negative, or the columns
                are malformed.
        """
        if gid in self.groups:
            raise AnalysisError(f"Duplicate group id: {gid!r}.")
        if cost < 0:
            raise AnalysisError(f"Group {gid!r} has a negative cost: {cost}.")
        canonical = canonical_columns(columns)
        if not canonical:
            raise AnalysisError(f"Group {gid!r} has no columns.")
        if any(not values for _, values in canonical):
            raise AnalysisError(f"Group {gid!r} has a column with no allowed values.")
        self.groups[gid] = FeatureGroup(gid, canonical, cost)

    def add_word(
        self,
        sentence: str,
        token: str,
        approved: Iterable[Mapping[str, str] | Iterable[tuple[str, str]]],
        groups: Iterable[str],
    ) -> None:
        """
        Add one participating ordinary token with its exact approved analyses.

        Args:
            sentence: The id of the sentence the token belongs to.
            token: The ordinary token id within the sentence.
            approved: The complete approved analysis tuples for the token.
            groups: The ids of the registered groups the token may claim.

        Raises:
            AnalysisError: If the token is already present or references an unknown group.
        """
        ref = (sentence, token)
        if ref in self._refs:
            raise AnalysisError(f"Duplicate token in order: {sentence}:{token}.")
        gids = tuple(sorted(groups))
        unknown = [gid for gid in gids if gid not in self.groups]
        if unknown:
            raise AnalysisError(f"Unknown groups for {sentence}:{token}: {unknown}.")
        approved_set = frozenset(canonical_analysis(analysis) for analysis in approved)
        self._refs.add(ref)
        self.words.append(WordOrder(sentence, token, approved_set, gids))

    def to_dict(self) -> dict[str, Any]:
        """
        Convert the order to a JSON-serializable dictionary.

        Returns:
            The dictionary form of the order.
        """
        return {
            "groups": {
                gid: {
                    "cost": group.cost,
                    "columns": {feature: list(values) for feature, values in group.columns},
                }
                for gid, group in sorted(self.groups.items())
            },
            "words": [
                {
                    "sentence": word.sentence,
                    "token": word.token,
                    "approved": [dict(analysis) for analysis in sorted(word.approved)],
                    "groups": list(word.groups),
                }
                for word in self.words
            ],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "AnalysisOrder":
        """
        Parse an order from its dictionary form.

        Args:
            data: The dictionary form, as produced by to_dict.

        Returns:
            The parsed order.
        """
        order = cls()
        for gid, spec in data["groups"].items():
            order.register_group(gid, spec["columns"], spec["cost"])
        for word in data["words"]:
            order.add_word(word["sentence"], word["token"], word["approved"], word["groups"])
        return order

    @classmethod
    def load(cls, path: str | PathLike[str]) -> "AnalysisOrder":
        """
        Load an order from a JSON file.

        Args:
            path: The path of the JSON file.

        Returns:
            The parsed order.
        """
        with open(path, encoding="utf-8") as f:
            return cls.from_dict(json.load(f))

    def dump(self, path: str | PathLike[str]) -> None:
        """
        Write the order to a JSON file.

        Args:
            path: The path of the JSON file to write.
        """
        with open(path, "w", encoding="utf-8") as f:
            json.dump(self.to_dict(), f, ensure_ascii=False, indent=2)
            f.write("\n")


def solve(order: AnalysisOrder) -> "AnalysisTable":
    """
    Pick the cheapest set of registered groups that exactly covers every token's order.

    Each token claims only groups whose Cartesian product fits inside its approved analyses, and
    the claimed groups of a token must union exactly to those analyses. A group claimed by several
    tokens is paid for once. Ties in total cost are broken by the sorted tuple of registered group
    ids. Tokens that share the same approved analyses and available groups are solved as a single
    template, so long files with many repeated templates are not solved per token.

    Args:
        order: The registered groups and per-token orders.

    Returns:
        The solved joint analysis table.

    Raises:
        AnalysisError: If some token's approved analyses cannot be covered exactly.
    """
    templates: dict[tuple[frozenset[Analysis], tuple[str, ...]], int] = {}
    template_list: list[tuple[frozenset[Analysis], tuple[str, ...]]] = []
    word_templates: list[int] = []
    for word in order.words:
        key = (word.approved, word.groups)
        tidx = templates.get(key)
        if tidx is None:
            tidx = len(template_list)
            templates[key] = tidx
            template_list.append(key)
        word_templates.append(tidx)

    requirements: list[tuple[int, Analysis]] = []
    usable: list[tuple[str, ...]] = []
    for tidx, (approved, gids) in enumerate(template_list):
        usable_gids = tuple(gid for gid in gids if order.groups[gid].analyses <= approved)
        covered = frozenset().union(*(order.groups[gid].analyses for gid in usable_gids))
        missing = approved - covered
        if missing:
            word = next(w for w, t in zip(order.words, word_templates) if t == tidx)
            raise AnalysisError(
                f"No combination of the available groups covers the approved analyses of "
                f"{word.sentence}:{word.token}; missing: {[dict(a) for a in sorted(missing)]}."
            )
        usable.append(usable_gids)
        requirements.extend((tidx, analysis) for analysis in sorted(approved))

    cover = {gid: 0 for gid in order.groups}
    req_candidates: list[tuple[str, ...]] = []
    for i, (tidx, analysis) in enumerate(requirements):
        candidates = tuple(gid for gid in usable[tidx] if analysis in order.groups[gid].analyses)
        req_candidates.append(candidates)
        for gid in candidates:
            cover[gid] |= 1 << i

    costs = {gid: group.cost for gid, group in order.groups.items()}
    has_zero_cost = any(cost == 0 for cost in costs.values())
    best: list[Optional[tuple[int, tuple[str, ...]]]] = [None]

    def consider(cost: int, chosen: tuple[str, ...]) -> None:
        key = (cost, tuple(sorted(chosen)))
        if best[0] is None or key < best[0]:
            best[0] = key

    # A greedy incumbent lets the exact search below prune early on long files.
    full = (1 << len(requirements)) - 1
    remaining = full
    greedy: list[str] = []
    greedy_cost = 0
    while remaining:
        gid = min(
            (gid for gid in sorted(order.groups) if cover[gid] & remaining),
            key=lambda g: (costs[g] / bin(cover[g] & remaining).count("1"), g),
        )
        greedy.append(gid)
        greedy_cost += costs[gid]
        remaining &= ~cover[gid]
    consider(greedy_cost, tuple(greedy))

    def search(uncovered: int, cost: int, chosen: tuple[str, ...]) -> None:
        if uncovered == 0:
            consider(cost, chosen)
            return
        current = best[0]
        if current is not None:
            bound = current[0] if has_zero_cost else current[0] - 1
            if cost > bound:
                return
        bit = uncovered & -uncovered
        i = bit.bit_length() - 1
        for gid in req_candidates[i]:
            search(uncovered & ~cover[gid], cost + costs[gid], chosen + (gid,))

    search(full, 0, ())

    assert best[0] is not None
    total_cost, chosen_gids = best[0]
    chosen_set = set(chosen_gids)

    assignments = []
    for word, tidx in zip(order.words, word_templates):
        approved, _ = template_list[tidx]
        claimed = tuple(
            gid
            for gid in usable[tidx]
            if gid in chosen_set and order.groups[gid].analyses & approved
        )
        assignments.append(
            WordAssignment(word.sentence, word.token, word.groups, claimed, tuple(sorted(approved)))
        )

    return AnalysisTable(dict(order.groups), chosen_gids, total_cost, tuple(assignments))


class AnalysisTable:
    """
    The solved joint analysis table, readable alongside the original pyconll-parsed corpus.
    """

    def __init__(
        self,
        groups: dict[str, FeatureGroup],
        chosen: tuple[str, ...],
        cost: int,
        words: tuple[WordAssignment, ...],
    ) -> None:
        """
        Create a table from its parts; use solve or load rather than building one directly.

        Args:
            groups: All registered groups, chosen or not.
            chosen: The sorted ids of the groups actually claimed by some token.
            cost: The total cost of the chosen groups.
            words: The per-token assignments.
        """
        self.groups = groups
        self.chosen = chosen
        self.cost = cost
        self.words = words
        self._index = {(word.sentence, word.token): word for word in words}

    def assignment(self, sentence: str, token: str) -> Optional[WordAssignment]:
        """
        Look up the assignment of one token.

        Args:
            sentence: The id of the sentence the token belongs to.
            token: The ordinary token id within the sentence.

        Returns:
            The token's assignment, or None if the token has no joint analysis record.
        """
        return self._index.get((sentence, token))

    def attach(self, sentences: Iterable[Sentence]) -> "CorpusAnalysis":
        """
        Overlay the table on a pyconll-parsed corpus for per-token queries.

        Args:
            sentences: The parsed corpus, read from the unchanged CoNLL-U file.

        Returns:
            The corpus overlay to query reports from.
        """
        return CorpusAnalysis(self, sentences)

    def to_dict(self) -> dict[str, Any]:
        """
        Convert the table to a JSON-serializable dictionary.

        Returns:
            The dictionary form of the table.
        """
        return {
            "version": 1,
            "cost": self.cost,
            "chosen": list(self.chosen),
            "groups": {
                gid: {
                    "cost": group.cost,
                    "columns": {feature: list(values) for feature, values in group.columns},
                }
                for gid, group in sorted(self.groups.items())
            },
            "words": [
                {
                    "sentence": word.sentence,
                    "token": word.token,
                    "available": list(word.available),
                    "claimed": list(word.claimed),
                    "analyses": [dict(analysis) for analysis in word.analyses],
                }
                for word in self.words
            ],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "AnalysisTable":
        """
        Parse a table from its dictionary form, checking that it is exact.

        Args:
            data: The dictionary form, as produced by to_dict.

        Returns:
            The parsed table.

        Raises:
            AnalysisError: If the table is inconsistent.
        """
        groups = {
            gid: FeatureGroup(gid, canonical_columns(spec["columns"]), spec["cost"])
            for gid, spec in data["groups"].items()
        }
        words = []
        for spec in data["words"]:
            available = tuple(sorted(spec["available"]))
            claimed = tuple(sorted(spec["claimed"]))
            analyses = tuple(sorted(canonical_analysis(a) for a in spec["analyses"]))
            unknown = [gid for gid in available if gid not in groups]
            if unknown:
                raise AnalysisError(f"Unknown groups in table: {unknown}.")
            if not set(claimed) <= set(available):
                raise AnalysisError(f"Claimed groups are not all available: {claimed}.")
            covered = frozenset().union(*(groups[gid].analyses for gid in claimed))
            if covered != frozenset(analyses):
                raise AnalysisError(
                    f"Claimed groups of {spec['sentence']}:{spec['token']} do not union "
                    "exactly to the recorded analyses."
                )
            words.append(
                WordAssignment(spec["sentence"], spec["token"], available, claimed, analyses)
            )
        chosen = tuple(sorted(data["chosen"]))
        if not set(chosen) <= set(groups):
            raise AnalysisError(f"Chosen groups are not all registered: {chosen}.")
        cost = sum(groups[gid].cost for gid in chosen)
        return cls(groups, chosen, cost, tuple(words))

    @classmethod
    def load(cls, path: str | PathLike[str]) -> "AnalysisTable":
        """
        Load a table from a JSON file.

        Args:
            path: The path of the JSON file.

        Returns:
            The parsed table.
        """
        with open(path, encoding="utf-8") as f:
            return cls.from_dict(json.load(f))

    def dump(self, path: str | PathLike[str]) -> None:
        """
        Write the table to a JSON file.

        Args:
            path: The path of the JSON file to write.
        """
        with open(path, "w", encoding="utf-8") as f:
            json.dump(self.to_dict(), f, ensure_ascii=False, indent=2)
            f.write("\n")


class CorpusAnalysis:
    """
    An analysis table overlaid on a pyconll-parsed corpus for per-token queries.
    """

    def __init__(self, table: AnalysisTable, sentences: Iterable[Sentence]) -> None:
        """
        Create the overlay, indexing every token of the corpus by sentence and token id.

        Args:
            table: The solved joint analysis table.
            sentences: The parsed corpus, read from the unchanged CoNLL-U file.
        """
        self.table = table
        self._tokens: dict[tuple[str, str], Token] = {}
        for index, sentence in enumerate(sentences, start=1):
            sid = sentence.meta.get("sent_id")
            if sid is None:
                sid = str(index)
            for token in sentence.tokens:
                self._tokens[(sid, token.id)] = token

    def report(self, sentence: str, token: str) -> WordReport:
        """
        Look up one token, distinguishing the different kinds of missing records.

        Args:
            sentence: The id of the sentence the token belongs to.
            token: The token id within the sentence.

        Returns:
            The report for the token: legal combos with their original FEATS positions, and a
            verdict per registered group noting which analyses it carries too many of or misses.
        """
        tok = self._tokens.get((sentence, token))
        if tok is None:
            return WordReport(sentence, token, Status.MISSING_TOKEN, None, (), ())
        feats = {feature: frozenset(values) for feature, values in tok.feats.items()}
        if tok.is_multiword() or tok.is_empty_node():
            return WordReport(sentence, token, Status.NOT_ORDINARY_TOKEN, feats, (), ())
        assignment = self.table.assignment(sentence, token)
        if assignment is None:
            return WordReport(sentence, token, Status.NO_JOINT_ANALYSIS, feats, (), ())
        legal = tuple(
            LegalCombo(
                analysis,
                tuple(
                    FeatPosition(feature, value, value in tok.feats.get(feature, frozenset()))
                    for feature, value in analysis
                ),
            )
            for analysis in assignment.analyses
        )
        approved = set(assignment.analyses)
        available = set(assignment.available)
        claimed = set(assignment.claimed)
        verdicts = []
        for gid, group in sorted(self.table.groups.items()):
            verdicts.append(
                GroupVerdict(
                    gid,
                    gid in available,
                    gid in claimed,
                    tuple(sorted(group.analyses - approved)),
                    tuple(sorted(approved - group.analyses)),
                    tuple(feature for feature in group.features if feature not in tok.feats),
                )
            )
        return WordReport(sentence, token, Status.OK, feats, legal, tuple(verdicts))

    def reports(self) -> Iterator[WordReport]:
        """
        Iterate over the reports of every token recorded in the table, in table order.

        Yields:
            The report of each recorded token.
        """
        for word in self.table.words:
            yield self.report(word.sentence, word.token)
