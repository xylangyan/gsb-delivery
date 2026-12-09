"""Versioned, append-only storage for readings and tickets.

Every mutation advances a monotonic version number and produces an
immutable snapshot.  Snapshots are never rewritten, so an old output can
be reopened against exactly the readings and tickets that were confirmed
at the time, even after later re-signings introduce conflicts.
"""

from dataclasses import dataclass, replace

from .model import Status


@dataclass(frozen=True)
class Snapshot:
    """Immutable view of the whole batch at one version."""

    version: int
    readings: dict
    calibrations: dict
    totals: dict


class VersionedStore:
    def __init__(self):
        self._readings = {}
        self._calibrations = {}
        self._totals = {}
        self._snapshots = {}
        self._version = 0
        self._commit()

    # -- mutations ------------------------------------------------------

    def add_reading(self, reading):
        self._readings[reading.number] = reading
        return self._commit()

    def add_calibration(self, ticket):
        history = self._calibrations.setdefault(ticket.ticket_id, [])
        versioned = replace(ticket, version=len(history) + 1)
        history.append(versioned)
        return self._commit()

    def add_total(self, ticket):
        history = self._totals.setdefault(ticket.ticket_id, [])
        versioned = replace(ticket, version=len(history) + 1)
        history.append(versioned)
        return self._commit()

    def supersede_calibration(self, ticket_id, detail=""):
        return self._supersede(self._calibrations, ticket_id, detail)

    def supersede_total(self, ticket_id, detail=""):
        return self._supersede(self._totals, ticket_id, detail)

    def _supersede(self, history_map, ticket_id, detail):
        current = history_map[ticket_id][-1]
        history_map[ticket_id][-1] = replace(
            current, status=Status.SUPERSEDED, detail=detail
        )
        return self._commit()

    @staticmethod
    def _replica(ticket, status, detail):
        return replace(ticket, status=status, detail=detail)

    def _commit(self):
        self._version += 1
        snapshot = Snapshot(
            self._version,
            dict(self._readings),
            {key: history[-1] for key, history in self._calibrations.items()},
            {key: history[-1] for key, history in self._totals.items()},
        )
        self._snapshots[self._version] = snapshot
        return self._version

    # -- reads ----------------------------------------------------------

    @property
    def current_version(self):
        return self._version

    def at(self, version=None):
        if version is None:
            version = self._version
        return self._snapshots[version]

    def history(self, ticket_id):
        if ticket_id in self._calibrations:
            return list(self._calibrations[ticket_id])
        if ticket_id in self._totals:
            return list(self._totals[ticket_id])
        return []

    def versions(self):
        return sorted(self._snapshots)
