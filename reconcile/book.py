"""Evidence book: the mutable, separate overlay of supplementary tickets.

The original archive is read-only and is never rewritten by evidence
handling.  The book is plain JSON (ordinary mappings/scalars); withdrawing a
ticket and re-running :func:`reconcile.engine.solve` restores exactly the
pre-evidence undetermined state.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .model import Ticket


class EvidenceBook:
    def __init__(self, tickets: list[Ticket] | None = None, path: str | Path | None = None):
        self.tickets: list[Ticket] = list(tickets or [])
        self.path = Path(path) if path else None

    @classmethod
    def load(cls, path: str | Path) -> "EvidenceBook":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(data, dict) and "tickets" in data:
            raw = data["tickets"]
        elif isinstance(data, list):
            raw = data
        else:
            raise ValueError("evidence book must be a list or {'tickets': [...]}")
        tickets = [Ticket.from_plain(item, index=i) for i, item in enumerate(raw)]
        return cls(tickets=tickets, path=Path(path))

    def add(self, ticket: Ticket | dict[str, Any], tid: str | None = None) -> Ticket:
        if isinstance(ticket, Ticket):
            record = ticket
        else:
            payload = dict(ticket)
            if tid is not None:
                payload["tid"] = tid
            record = Ticket.from_plain(payload, index=len(self.tickets))
        if any(existing.tid == record.tid for existing in self.tickets):
            raise ValueError(f"duplicate ticket id {record.tid!r}")
        self.tickets.append(record)
        return record

    def withdraw(self, tid: str) -> Ticket:
        for index, ticket in enumerate(self.tickets):
            if ticket.tid == tid:
                return self.tickets.pop(index)
        raise KeyError(f"no evidence ticket with id {tid!r}")

    def get(self, tid: str) -> Ticket:
        for ticket in self.tickets:
            if ticket.tid == tid:
                return ticket
        raise KeyError(tid)

    def as_plain(self) -> dict[str, Any]:
        return {"format": "gsb-reconcile-evidence/1",
                "tickets": [ticket.to_plain() for ticket in self.tickets]}

    def save(self, path: str | Path | None = None) -> Path:
        target = Path(path) if path else self.path
        if target is None:
            raise ValueError("no path given for evidence book")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(self.as_plain(), ensure_ascii=False, indent=2, sort_keys=False)
            + "\n", encoding="utf-8")
        self.path = target
        return target

    def __iter__(self):
        return iter(self.tickets)

    def __len__(self) -> int:
        return len(self.tickets)


def load_evidence(path: str | Path) -> tuple[Ticket, ...]:
    """Load tickets from a JSON evidence file (list or book mapping)."""
    return tuple(EvidenceBook.load(path).tickets)
