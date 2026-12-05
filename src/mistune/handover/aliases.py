"""Resolve permitted aliases without changing any original target.

Every emitted reference definition shares one namespace.  The solver therefore
searches all links together and enforces these rules:

* A link with no grant keeps its original name.
* A granted link may only use one of its permitted names.
* One name may define only one URL.
* Unless explicitly granted a new name, a link cannot be moved away from the
  name its clause signed.

The objective is lexicographic: maximize kept original names, then minimize the
number of new names, then follow the permission table's candidate order.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from ..util import unikey
from .model import (
    AliasBlocker,
    AliasConflict,
    AliasGrant,
    CheckItem,
    ItemLocator,
    LinkOccurrence,
    NoCompliantManuscript,
    ResolvedLink,
)

MAX_SEARCH = 250000


@dataclass(frozen=True)
class Choice:
    occurrence: LinkOccurrence
    candidates: Tuple[str, ...]
    original: str
    original_key: str
    granted: bool
    locked: bool


def resolve_links(items: Sequence[CheckItem], grants: Sequence[AliasGrant]) -> Tuple[ResolvedLink, ...]:
    choices = _choices(items, grants)
    if not choices:
        return ()

    best_labels: Optional[Tuple[str, ...]] = None
    best_score: Optional[Tuple[int, int, int, int]] = None
    examined = 0
    for labels in _all_assignments(choices):
        examined += 1
        if examined > MAX_SEARCH:
            break
        score = _score(choices, labels)
        if score is None:
            continue
        if best_score is None or score < best_score:
            best_score = score
            best_labels = labels

    if best_labels is None:
        raise NoCompliantManuscript(
            conflicts=_conflicts(choices),
            message="no coherent alias assignment exists for {} reference links".format(len(choices)),
        )
    for choice, label in zip(choices, best_labels):
        if choice.locked and choice.granted and unikey(label) != choice.original_key:
            raise NoCompliantManuscript(
                message="locked grant for {} only permits its signed name {!r}".format(
                    choice.occurrence.label, choice.original
                )
            )
    return _result(choices, best_labels)


def _choices(items: Sequence[CheckItem], grants: Sequence[AliasGrant]) -> List[Choice]:
    result: List[Choice] = []
    for item in items:
        matched = {
            grant.link_index: grant
            for grant in grants
            if _locator_matches(item, grant.item, items)
        }
        for grant in matched.values():
            occurrence = next((link for link in item.links if link.index == grant.link_index), None)
            if occurrence is None:
                raise NoCompliantManuscript(
                    message="grant names link {} but {} only has {} reference link(s)".format(
                        grant.link_index + 1, item.ref.label, len(item.links)
                    )
                )
            if grant.target is not None and _target_key(grant.target) != _target_key(occurrence.target_url):
                raise NoCompliantManuscript(
                    message="grant for {} names target {!r}, but the original definition is {!r}".format(
                        occurrence.label, grant.target, occurrence.target_url
                    )
                )
        for occurrence in item.links:
            occurrence_grant: Optional[AliasGrant] = matched.get(occurrence.index)
            if occurrence_grant is None:
                result.append(
                    Choice(
                        occurrence=occurrence,
                        candidates=(occurrence.original_label,),
                        original=occurrence.original_label,
                        original_key=occurrence.key,
                        granted=False,
                        locked=True,
                    )
                )
            else:
                result.append(
                    Choice(
                        occurrence=occurrence,
                        candidates=_unique_candidates(occurrence_grant.aliases),
                        original=occurrence.original_label,
                        original_key=occurrence.key,
                        granted=True,
                        locked=occurrence_grant.locked,
                    )
                )
    return result


def _unique_candidates(candidates: Sequence[str]) -> Tuple[str, ...]:
    seen = set()
    unique = []
    for candidate in candidates:
        key = unikey(candidate)
        if key in seen:
            continue
        seen.add(key)
        unique.append(candidate)
    return tuple(unique)


def _target_key(url: str) -> str:
    from ..util import escape_url

    return escape_url(url)


def _all_assignments(choices: Sequence[Choice]) -> Tuple[Tuple[str, ...], ...]:
    assignments: List[Tuple[str, ...]] = []

    def walk(index: int, current: List[str]) -> None:
        if index == len(choices):
            assignments.append(tuple(current))
            return
        for candidate in choices[index].candidates:
            current.append(candidate)
            walk(index + 1, current)
            current.pop()

    walk(0, [])
    return tuple(assignments)


def _score(choices: Sequence[Choice], labels: Sequence[str]) -> Optional[Tuple[int, int, int, int]]:
    definitions: Dict[str, str] = {}
    kept = 0
    added = 0
    changed = 0
    for choice, label in zip(choices, labels):
        key = unikey(label)
        target = choice.occurrence.target_url
        prior = definitions.get(key)
        if prior is not None:
            if prior != target:
                return None
            if key != choice.original_key:
                added += 1
            continue
        definitions[key] = target
        if key == choice.original_key:
            kept += 1
        else:
            changed += 1
            added += 1
    return (len(choices) - kept, added, changed, sum(1 for choice, label in zip(choices, labels) if choice.granted and unikey(label) != choice.original_key))


def _result(choices: Sequence[Choice], labels: Sequence[str]) -> Tuple[ResolvedLink, ...]:
    records: List[ResolvedLink] = []
    for choice, label in zip(choices, labels):
        occurrence = choice.occurrence
        records.append(
            ResolvedLink(
                occurrence=occurrence,
                selected_label=label,
                selected_key=unikey(label),
                target_url=occurrence.target_url,
                title=occurrence.title,
                candidates=choice.candidates,
                locked=choice.locked,
                changed=unikey(label) != choice.original_key,
                definition=occurrence.definition,
            )
        )
    return tuple(records)


def _conflicts(choices: Sequence[Choice]) -> Tuple[AliasConflict, ...]:
    """Explain name collisions, whether signed or newly requested."""
    conflicts: List[AliasConflict] = []
    for choice in choices:
        blocker_names = (
            {unikey(candidate): candidate for candidate in choice.candidates}
            if choice.granted
            else {choice.original_key: choice.original}
        )
        blockers = []
        for other in choices:
            if other is choice:
                continue
            if other.occurrence.target_url == choice.occurrence.target_url:
                continue
            # A fixed link occupies its signed name.  A granted link can be
            # blocked either by a fixed original or by another grant's first
            # choice (the latter is reported on that granted link).
            occupied_key = other.original_key
            alias = blocker_names.get(occupied_key)
            if alias is None:
                continue
            blockers.append(
                AliasBlocker(
                    alias=alias,
                    key=occupied_key,
                    target_url=other.occurrence.target_url,
                    link=None,
                )
            )
        if blockers:
            conflicts.append(
                AliasConflict(
                    item=choice.occurrence.item,
                    link_index=choice.occurrence.index,
                    candidates=choice.candidates,
                    blockers=tuple(blockers),
                )
            )
    return tuple(conflicts)


def _locator_matches(item: CheckItem, locator: ItemLocator, items: Sequence[CheckItem] = ()) -> bool:
    if locator.manual != item.ref.manual or locator.edition != item.ref.edition:
        return False
    if locator.offset is not None:
        return locator.offset == item.ref.offset
    if locator.line is not None:
        return locator.line == item.start_line
    if locator.number is not None:
        if locator.number != item.number:
            return False
        siblings = [
            entry
            for entry in items
            if entry.ref.manual == item.ref.manual and entry.ref.edition == item.ref.edition and entry.number == locator.number
        ]
        if locator.occurrence:
            return locator.occurrence == (siblings.index(item) + 1 if item in siblings else 0)
        if len(siblings) > 1:
            raise NoCompliantManuscript(
                message=(
                    "item number {} occurs {} times in {} edition {}; claim by offset or line instead".format(
                        locator.number, len(siblings), locator.manual, locator.edition
                    )
                )
            )
        return item in siblings
    return False
