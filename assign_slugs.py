"""Assign short slugs to a batch of newly transferred catalog materials.

Rules implemented:
- Each material has an independent id and display-name spellings in priority
  order. Every spelling is slugified with an independent slugify call using
  the caller-unified parameters (modern algorithm, ASCII mode, defaults).
- Empty slug results are unusable and dropped.
- Spellings of one material that slugify to the same short name count as a
  single candidate; the highest-priority original spelling is kept.
- Slugs already used by legacy pages are occupied; a slug is never assigned
  twice, and no numeric suffixes are invented.
- Objective, in order: maximize the number of assigned materials; minimize
  the sum of the chosen candidates' original priority indices; break ties by
  comparing actual slugs in material-id order, where an unassigned material
  sorts after any available name.
- Unassignable materials are reported to the cataloger with a reason:
  no candidates, all candidates occupied by legacy pages, or not enough
  shared slots within this batch (with the involved material ids and their
  real candidates for coordination).

Usage:
    python assign_slugs.py                # run the built-in sample scenarios
    python assign_slugs.py batch.json     # assign a real batch from JSON

Batch JSON format:
    {"occupied": ["slug-already-in-use", ...],
     "materials": [{"id": 1, "names": ["Crème Café", "River Room"]}, ...]}
"""
from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field

from slugify import slugify

# Caller-unified parameters: modern ASCII mode (allow_unicode stays False),
# every other option at its default. Used identically for every call.
SLUG_OPTIONS = {'algorithm': 'modern'}

# Sorts after any assigned slug in the tie-break vector.
UNASSIGNED = (1, '')
ASSIGNED = 0


@dataclass(frozen=True)
class Candidate:
    slug: str
    priority: int
    spelling: str


@dataclass
class Entry:
    material_id: object
    candidates: list[Candidate]          # all usable candidates, priority order
    free: list[Candidate] = field(default_factory=list)  # not legacy-occupied


def candidate_slugs(names: list[str]) -> list[Candidate]:
    """Slugify each spelling independently; dedupe per material.

    The first (highest-priority) spelling that produces a given slug wins;
    later spellings mapping to the same slug are folded into that candidate.
    """
    seen: dict[str, Candidate] = {}
    for priority, spelling in enumerate(names):
        slug = slugify(spelling, **SLUG_OPTIONS)
        if not slug:
            continue  # empty results are unusable
        if slug not in seen:
            seen[slug] = Candidate(slug, priority, spelling)
    return sorted(seen.values(), key=lambda c: c.priority)


def _id_sort_key(material_id: object) -> tuple:
    return (isinstance(material_id, str), material_id)


def build_entries(materials: list[dict], occupied: set[str]) -> list[Entry]:
    entries = []
    for material in sorted(materials, key=lambda m: _id_sort_key(m['id'])):
        candidates = candidate_slugs(material['names'])
        free = [c for c in candidates if c.slug not in occupied]
        entries.append(Entry(material['id'], candidates, free))
    return entries


def assign(entries: list[Entry]) -> list[Candidate | None]:
    """Optimal assignment under the lexicographic objective.

    Key: (fewer unassigned first) -> (-count, priority sum, per-material
    slug vector with unassigned sorting after any name).
    """
    n = len(entries)
    chosen: list[Candidate | None] = [None] * n
    used: set[str] = set()
    best_key: tuple | None = None
    best: list[Candidate | None] = list(chosen)

    def vector_key() -> tuple:
        return tuple((ASSIGNED, c.slug) if c else UNASSIGNED for c in chosen)

    def dfs(index: int, count: int, priority_sum: int) -> None:
        nonlocal best_key, best
        if best_key is not None and count + (n - index) < -best_key[0]:
            return  # cannot reach the best assignment count anymore
        if index == n:
            key = (-count, priority_sum, vector_key())
            if best_key is None or key < best_key:
                best_key = key
                best = list(chosen)
            return
        entry = entries[index]
        # Try assigning first: assigned slots sort before unassigned ones,
        # so good solutions are found early and pruning stays effective.
        for cand in entry.free:
            if cand.slug not in used:
                used.add(cand.slug)
                chosen[index] = cand
                dfs(index + 1, count + 1, priority_sum + cand.priority)
                chosen[index] = None
                used.discard(cand.slug)
        dfs(index + 1, count, priority_sum)

    dfs(0, 0, 0)
    return best


def conflict_group(entries: list[Entry], start: int) -> list[Entry]:
    """Connected component of materials sharing usable (non-legacy) slugs."""
    by_slug: dict[str, list[int]] = {}
    for i, entry in enumerate(entries):
        for cand in entry.free:
            by_slug.setdefault(cand.slug, []).append(i)
    seen = {start}
    stack = [start]
    while stack:
        i = stack.pop()
        for cand in entries[i].free:
            for j in by_slug[cand.slug]:
                if j not in seen:
                    seen.add(j)
                    stack.append(j)
    return [entries[i] for i in sorted(seen)]


def report(materials: list[dict], occupied: set[str]) -> dict:
    entries = build_entries(materials, occupied)
    chosen = assign(entries)
    result = {'assigned': [], 'unassigned': []}
    for i, (entry, cand) in enumerate(zip(entries, chosen)):
        if cand is not None:
            result['assigned'].append({
                'id': entry.material_id,
                'slug': cand.slug,
                'spelling': cand.spelling,
                'priority': cand.priority,
            })
            continue
        if not entry.candidates:
            reason, detail = 'no-candidates', None
        elif not entry.free:
            reason = 'legacy-occupied'
            detail = [c.slug for c in entry.candidates]
        else:
            reason = 'insufficient-slots'
            group = conflict_group(entries, i)
            detail = {
                'material_ids': [e.material_id for e in group],
                'candidates': {
                    str(e.material_id): [
                        {'slug': c.slug, 'spelling': c.spelling, 'priority': c.priority}
                        for c in e.free
                    ]
                    for e in group
                },
            }
        result['unassigned'].append({'id': entry.material_id, 'reason': reason, 'detail': detail})
    return result


def print_report(title: str, result: dict) -> None:
    print(f'== {title} ==')
    for item in result['assigned']:
        print(f"  分派  {item['id']}: {item['slug']}  "
              f"(入选写法 {item['spelling']!r}, 优先序号 {item['priority']})")
    for item in result['unassigned']:
        reason = item['reason']
        if reason == 'no-candidates':
            print(f"  未分派 {item['id']}: 无可用候选（所有写法生成空短名）")
        elif reason == 'legacy-occupied':
            print(f"  未分派 {item['id']}: 候选均被旧页面占用 {item['detail']}")
        else:
            ids = item['detail']['material_ids']
            print(f"  未分派 {item['id']}: 与本批其他资料共享的名额不足，涉及资料号 {ids}")
            for mid, cands in item['detail']['candidates'].items():
                real = ', '.join(f"{c['slug']}({c['spelling']!r}#{c['priority']})" for c in cands)
                print(f"      资料 {mid} 真实候选: {real}")
    print()


def demo() -> None:
    print_report(
        '小样一：两条资料，主候选同为 creme-cafe',
        report([
            {'id': 1, 'names': ['Crème Café', 'River Room']},
            {'id': 2, 'names': ['CREME CAFE']},
        ], occupied=set()),
    )
    print_report(
        '小样二：三条资料争用两个实际短名',
        report([
            {'id': 1, 'names': ['Crème Café', 'River Room']},
            {'id': 2, 'names': ['CREME CAFE']},
            {'id': 3, 'names': ['River Room']},
        ], occupied=set()),
    )
    print_report(
        '对照：river-room 已被旧页使用，不能挤掉旧页',
        report([
            {'id': 1, 'names': ['Crème Café', 'River Room']},
            {'id': 2, 'names': ['CREME CAFE']},
        ], occupied={'river-room'}),
    )


def main(argv: list[str]) -> None:
    if len(argv) > 1:
        with open(argv[1], encoding='utf-8') as handle:
            batch = json.load(handle)
        result = report(batch['materials'], set(batch.get('occupied', ())))
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        demo()


if __name__ == '__main__':
    main(sys.argv)
