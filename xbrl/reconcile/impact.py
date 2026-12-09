"""Scoped impact analysis for a new signing (新签影响闭包).

A new signing may only recompute records that are actually connected to the
change through three declared/observed axes:

* **real entities** -- the context entity plus catalog entity links
  (e.g. a parent consolidates a subsidiary);
* **semantic groups** -- the approved concept and every other concept in the
  same approved semantic group;
* **related periods** -- duration containment (annual contains quarters),
  instant dates inside a duration, and equal period endpoints.

Everything outside the closure -- in particular unrelated archived corpus --
is untouched, which is what makes the ten-fold archive scaling probe local.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Iterable

from xbrl.reconcile.catalog import ApprovedCatalog
from xbrl.reconcile.model import FactRecord, PeriodCoord, PeriodKind


@dataclass(frozen=True)
class ImpactChange:
    entity: str
    qname: str
    period_key: str
    ticket_id: str | None = None
    signing_id: str | None = None
    reason: str = "new_signing"


@dataclass
class ImpactClosure:
    change: ImpactChange
    entities: set[str] = field(default_factory=set)
    qnames: set[str] = field(default_factory=set)
    period_keys: set[str] = field(default_factory=set)
    coordinate_keys: set[str] = field(default_factory=set)
    affected_record_ids: set[str] = field(default_factory=set)
    affected_tickets: set[str] = field(default_factory=set)
    affected_books: set[str] = field(default_factory=set)
    paths: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "change": {
                "entity": self.change.entity,
                "qname": self.change.qname,
                "period_key": self.change.period_key,
                "ticket_id": self.change.ticket_id,
                "signing_id": self.change.signing_id,
                "reason": self.change.reason,
            },
            "entities": sorted(self.entities),
            "qnames": sorted(self.qnames),
            "period_keys": sorted(self.period_keys),
            "coordinate_key_count": len(self.coordinate_keys),
            "affected_record_count": len(self.affected_record_ids),
            "affected_tickets": sorted(self.affected_tickets),
            "affected_books": sorted(book for book in self.affected_books if book),
            "paths": self.paths,
        }


def _parse_day(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def periods_related(source: PeriodCoord, target: PeriodCoord) -> bool:
    """Containment / endpoint relation between two canonical periods."""
    if source.key == target.key:
        return True
    s_start, s_end = _parse_day(source.start), _parse_day(source.end)
    t_start, t_end = _parse_day(target.start), _parse_day(target.end)
    s_day, t_day = _parse_day(source.date), _parse_day(target.date)

    if source.kind is PeriodKind.DURATION and target.kind is PeriodKind.DURATION:
        if s_start and s_end and t_start and t_end:
            return (s_start <= t_start and t_end <= s_end) or (t_start <= s_start and s_end <= t_end)
        return False
    if source.kind is PeriodKind.DURATION and target.kind is PeriodKind.INSTANT:
        return bool(s_start and s_end and t_day and s_start <= t_day <= s_end)
    if source.kind is PeriodKind.INSTANT and target.kind is PeriodKind.DURATION:
        return bool(t_start and t_end and s_day and t_start <= s_day <= t_end)
    if source.kind is PeriodKind.INSTANT and target.kind is PeriodKind.INSTANT:
        return source.date == target.date
    return False


class ImpactGraph:
    """In-memory connectivity graph built from records and the approved catalog."""

    def __init__(self, records: Iterable[FactRecord], catalog: ApprovedCatalog | None = None) -> None:
        self.records: list[FactRecord] = list(records)
        self.catalog = catalog
        self.entity_adjacency: dict[str, set[str]] = {}
        self.period_nodes: dict[str, PeriodCoord] = {}
        self.concept_group: dict[str, str] = {}
        self.group_concepts: dict[str, set[str]] = {}
        self._build()

    def _add_entity_edge(self, source: str, target: str, relation: str) -> None:
        self.entity_adjacency.setdefault(source, set()).add(target)
        self.entity_adjacency.setdefault(target, set()).add(source)

    def _build(self) -> None:
        if self.catalog is not None:
            for link in self.catalog.entity_links:
                self._add_entity_edge(link.source, link.target, link.relation)
            for concept in self.catalog.concepts:
                if concept.semantic_group:
                    self.concept_group[concept.qname] = concept.semantic_group
                    self.group_concepts.setdefault(concept.semantic_group, set()).add(concept.qname)
        for record in self.records:
            self.period_nodes.setdefault(record.period.key, record.period)
            qname = record.catalog_qname or record.qname
            group = record.semantic_group
            if group:
                self.concept_group[qname] = group
                self.group_concepts.setdefault(group, set()).add(qname)
            self.entity_adjacency.setdefault(record.real_entity, set())

    def connected_entities(self, entity: str, max_hops: int = 2) -> tuple[set[str], list[str]]:
        seen = {entity}
        paths: list[str] = []
        frontier = {entity}
        for _hop in range(max_hops):
            next_frontier: set[str] = set()
            for node in frontier:
                for neighbor in self.entity_adjacency.get(node, ()):
                    if neighbor not in seen:
                        seen.add(neighbor)
                        next_frontier.add(neighbor)
                        paths.append(f"entity-link:{node}--{neighbor}")
            frontier = next_frontier
            if not frontier:
                break
        return seen, paths

    def related_periods(self, period_key: str) -> tuple[set[str], list[str]]:
        source = self.period_nodes.get(period_key)
        related = {period_key}
        paths: list[str] = []
        if source is None:
            return related, paths
        changed = True
        while changed:
            changed = False
            for key, coord in self.period_nodes.items():
                if key in related:
                    continue
                if any(periods_related(coord, self.period_nodes[existing]) for existing in related):
                    related.add(key)
                    paths.append(f"period-relation:{period_key}~{key}")
                    changed = True
        return related, paths

    def closure(self, change: ImpactChange) -> ImpactClosure:
        entities, entity_paths = self.connected_entities(change.entity)
        qnames = {change.qname}
        group = self.concept_group.get(change.qname)
        group_paths: list[str] = []
        if group:
            for qname in self.group_concepts.get(group, ()):
                if qname not in qnames:
                    qnames.add(qname)
                    group_paths.append(f"semantic-group:{group}->{qname}")
        period_keys, period_paths = self.related_periods(change.period_key)

        closure = ImpactClosure(
            change=change,
            entities=entities,
            qnames=qnames,
            period_keys=period_keys,
            paths=[*entity_paths, *group_paths, *period_paths],
        )
        for record in self.records:
            qname = record.catalog_qname or record.qname
            if (
                record.real_entity in closure.entities
                and qname in closure.qnames
                and record.period.key in closure.period_keys
            ):
                closure.coordinate_keys.add(record.coordinate_key())
                closure.affected_record_ids.add(record.record_id)
                closure.affected_tickets.add(record.source.ticket_id)
                if record.source.book:
                    closure.affected_books.add(record.source.book)
        return closure


def closure_from_index(index: Any, catalog: ApprovedCatalog | None, change: ImpactChange) -> ImpactClosure:
    """Compute a closure and resolve affected rows through the SQL index.

    The period connectivity graph is built from distinct indexed period
    coordinates only; no full record materialisation happens here.
    """
    graph = ImpactGraph([], catalog)
    graph.period_nodes.update(index.distinct_periods())
    closure = graph.closure(change)
    affected = list(index.scoped(entities=closure.entities, qnames=closure.qnames, period_keys=closure.period_keys))
    closure.affected_record_ids = {record.record_id for record in affected}
    closure.affected_tickets = {record.source.ticket_id for record in affected}
    closure.affected_books = {book for record in affected if (book := record.source.book)}
    closure.coordinate_keys = {record.coordinate_key() for record in affected}
    return closure
