"""Tickets (票), exact symbol replacements and reading consistency."""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Optional

from .model import (EPSILON_TARGET, SymbolReplacement, Ticket, read_json,
                    write_json)


class TicketRegistry:
    """ Collection of candidate tickets for one or more issuances. """

    def __init__(self, tickets: Optional[Iterable[Ticket]] = None):
        self._tickets: Dict[str, Ticket] = {}
        for ticket in tickets or []:
            self.add(ticket)

    def add(self, ticket: Ticket) -> None:
        if ticket.ticket_id in self._tickets:
            raise ValueError("Duplicate ticket id: %s" % ticket.ticket_id)
        self._tickets[ticket.ticket_id] = ticket

    def get(self, ticket_id: str) -> Ticket:
        return self._tickets[ticket_id]

    def __contains__(self, ticket_id: str) -> bool:
        return ticket_id in self._tickets

    def __iter__(self):
        return iter(self._tickets.values())

    def __len__(self) -> int:
        return len(self._tickets)

    @property
    def tickets(self) -> List[Ticket]:
        return list(self._tickets.values())

    def by_ids(self, ticket_ids: Iterable[str]) -> List[Ticket]:
        return [self._tickets[ticket_id] for ticket_id in ticket_ids]

    def to_dict(self) -> Dict[str, Any]:
        return {"format": "gsb1109-tickets-1",
                "tickets": [ticket_to_dict(ticket)
                            for ticket in self._tickets.values()]}

    def write_json(self, path: str) -> None:
        write_json(path, self.to_dict())

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "TicketRegistry":
        return cls([ticket_from_dict(row) for row in data.get("tickets", [])])

    @classmethod
    def from_json(cls, path: str) -> "TicketRegistry":
        return cls.from_dict(read_json(path))


def ticket_to_dict(ticket: Ticket) -> Dict[str, Any]:
    replacement = ticket.replacement
    return {
        "ticket_id": ticket.ticket_id,
        "alias": ticket.alias,
        "categories": list(ticket.categories),
        "evidence_ids": list(ticket.evidence_ids),
        "note": ticket.note,
        "replacement": {
            "source": replacement.source,
            "target": replacement.target,
            "to_epsilon": replacement.to_epsilon,
            "reading": replacement.reading,
            "evidence_id": replacement.evidence_id,
        },
    }


def ticket_from_dict(row: Mapping[str, Any]) -> Ticket:
    replacement_row = row["replacement"]
    return Ticket(
        ticket_id=row["ticket_id"],
        alias=row.get("alias"),
        categories=list(row.get("categories", [])),
        evidence_ids=list(row.get("evidence_ids", [])),
        note=row.get("note", ""),
        replacement=SymbolReplacement(
            source=replacement_row["source"],
            target=replacement_row.get("target"),
            to_epsilon=bool(replacement_row.get("to_epsilon", False)),
            reading=replacement_row.get("reading", "exact"),
            evidence_id=replacement_row.get("evidence_id")))


def build_replacement_map(tickets: Iterable[Ticket]
                           ) -> Dict[str, SymbolReplacement]:
    """ Build the approved source->replacement map of selected tickets.

    Raises :class:`ReadingConflictError` if two selected tickets prescribe
    different approved readings for the same exact source symbol.
    """
    replacement_map: Dict[str, SymbolReplacement] = {}
    for ticket in tickets:
        replacement = ticket.replacement
        existing = replacement_map.get(replacement.source)
        if existing is not None and not existing.agrees_with(replacement):
            raise ReadingConflictError(replacement.source, existing,
                                       replacement, ticket.ticket_id)
        replacement_map[replacement.source] = replacement
    return replacement_map


class ReadingConflictError(ValueError):
    """ Two selected tickets disagree on the reading of one symbol. """

    def __init__(self, source: str,
                 first: SymbolReplacement,
                 second: SymbolReplacement,
                 second_ticket_id: str):
        self.source = source
        self.first = first
        self.second = second
        self.second_ticket_id = second_ticket_id
        super().__init__(
            "Conflicting approved readings for exact symbol %r: "
            "%r (reading=%s) vs ticket %s %r (reading=%s)"
            % (source, first.resolved_target(), first.reading,
               second_ticket_id, second.resolved_target(), second.reading))


def check_consistency(selected_tickets: Iterable[Ticket],
                      overlapping: Optional[Mapping[str, List[str]]] = None
                      ) -> Dict[str, Any]:
    """ Validate the reading consistency of a candidate selection.

    Parameters
    ----------
    selected_tickets : iterable of Ticket
        The tickets proposed for one issuance.
    overlapping : mapping, optional
        Result of :meth:`SigningTable.overlapping_symbols` for the required
        categories; used to report cross-category overlaps explicitly.

    Returns
    -------
    report : dict
        ``{"consistent": bool, "map": {...}, "conflicts": [...],
        "overlaps": {...}}``.
    """
    tickets = list(selected_tickets)
    conflicts: List[Dict[str, Any]] = []
    replacement_map: Dict[str, SymbolReplacement] = {}
    for ticket in tickets:
        replacement = ticket.replacement
        existing = replacement_map.get(replacement.source)
        if existing is not None and not existing.agrees_with(replacement):
            conflicts.append({
                "source": replacement.source,
                "first_target": _target_desc(existing),
                "first_reading": existing.reading,
                "second_ticket": ticket.ticket_id,
                "second_target": _target_desc(replacement),
                "second_reading": replacement.reading,
                "categories": ticket.categories,
            })
        else:
            replacement_map.setdefault(replacement.source, replacement)
    return {
        "consistent": not conflicts,
        "replacement_map": {
            source: {
                "target": replacement.resolved_target(),
                "to_epsilon": replacement.to_epsilon,
                "reading": replacement.reading,
                "evidence_id": replacement.evidence_id,
                "ticket_ids": [
                    ticket.ticket_id for ticket in tickets
                    if ticket.replacement.source == source],
            } for source, replacement in replacement_map.items()},
        "conflicts": conflicts,
        "overlaps": dict(overlapping or {}),
    }


def _target_desc(replacement: SymbolReplacement) -> Any:
    target = replacement.resolved_target()
    return "<epsilon>" if target == EPSILON_TARGET else target
