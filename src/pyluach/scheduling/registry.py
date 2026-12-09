"""Per-pavilion registry of day boundaries, permits and closure tickets.

The registry answers the traceability questions for the task book:

* which local counter day a UTC instant falls on (the sunset boundary source);
* which approved windows a given ticket may actually use once scoped closures
  and replacement permits are applied;
* which incoming tickets are the same commemoration duplicated across the two
  pavilions, and the evidence linking them.
"""

from bisect import bisect_right
from datetime import timezone

from pyluach.scheduling.records import (
    BoundaryTransition,
    Permit,
)


class PavilionRegistry:
    """In-memory registry for one or both pavilions.

    Parameters
    ----------
    boundaries : iterable of BoundaryTransition
    permits : iterable of Permit
    closure_tickets : iterable of ClosureTicket
    """

    def __init__(self, boundaries=(), permits=(), closure_tickets=()):
        self._boundaries = {}
        for boundary in boundaries:
            self._boundaries.setdefault(
                boundary.pavilion_id, []
            ).append(boundary)
        for rows in self._boundaries.values():
            rows.sort(key=lambda row: row.at_utc)
        self._permits = tuple(permits)
        self._closure_tickets = tuple(closure_tickets)
        self._validate_permits()

    @property
    def pavilion_ids(self):
        """Sorted set of known pavilion identifiers."""
        ids = set(self._boundaries)
        ids.update(permit.pavilion_id for permit in self._permits)
        return tuple(sorted(ids))

    def boundaries(self, pavilion_id):
        """Return the chronological boundary rows of one pavilion."""
        return tuple(self._boundaries.get(pavilion_id, ()))

    @property
    def permits(self):
        """Return every registered permit."""
        return self._permits

    @property
    def closure_tickets(self):
        """Return every signed closure ticket."""
        return self._closure_tickets

    def _validate_permits(self):
        for permit in self._permits:
            if permit.boundary is None:
                continue
            rows = self._boundaries.get(permit.pavilion_id, [])
            if permit.boundary not in rows:
                raise ValueError(
                    f'Permit {permit.permit_id} references an unregistered '
                    'day boundary.'
                )
            local_day = self.counter_day(
                permit.pavilion_id, permit.window.start_utc
            )
            if local_day != permit.business_day_local:
                raise ValueError(
                    f'Permit {permit.permit_id} window starts on local day '
                    f'{local_day}, not the declared '
                    f'{permit.business_day_local}.'
                )

    def counter_day(self, pavilion_id, instant):
        """Return the local business (counter) day of a UTC instant.

        The latest boundary transition at or before the instant decides.  An
        instant at or after sunset already carries the transition's next local
        date.  Instants before the first registered row fall back to the UTC
        calendar date.
        """
        rows = self._boundaries.get(pavilion_id, ())
        if not rows:
            return instant.astimezone(timezone.utc).date()
        cutoffs = [row.at_utc for row in rows]
        index = bisect_right(cutoffs, instant.astimezone(timezone.utc)) - 1
        if index < 0:
            return instant.astimezone(timezone.utc).date()
        return rows[index].local_date

    def boundary_source(self, pavilion_id, instant):
        """Return the boundary row governing an instant, if any."""
        rows = self._boundaries.get(pavilion_id, ())
        cutoffs = [row.at_utc for row in rows]
        index = bisect_right(cutoffs, instant.astimezone(timezone.utc)) - 1
        if index < 0:
            return None
        return rows[index]

    def _closures_affecting(self, request):
        closures = []
        for ticket in self._closure_tickets:
            closure = ticket.closure
            if (
                closure.pavilion_id == request.pavilion_id
                and closure.affects(request.request_number)
            ):
                closures.append(closure)
        return tuple(closures)

    def eligible_windows(self, request):
        """Return the permits the request may currently be booked into.

        A request linked to a closure ticket may only use an explicit
        replacement permit that names it, and only if the replacement window
        does not itself fall inside a linked closure.  With no valid
        replacement permit it receives no window and stays pending; the
        scheduler never moves it into another open window on its own.

        A request that no closure ticket links keeps every base permit
        window, because a closure ticket only affects its linked reservations
        and time segment.  Replacement permits never apply to it.
        """
        linked_closures = self._closures_affecting(request)
        if linked_closures:
            eligible = []
            for permit in self._permits:
                if permit.pavilion_id != request.pavilion_id:
                    continue
                if not permit.replaces_request(request.request_number):
                    continue
                if any(
                    permit.window.intersects(
                        closure.start_utc, closure.end_utc
                    )
                    for closure in linked_closures
                ):
                    continue
                eligible.append(permit)
            return tuple(eligible)
        return tuple(
            permit
            for permit in self._permits
            if permit.pavilion_id == request.pavilion_id
            and not permit.replaces
        )

    def closure_evidence(self, request):
        """Return closure records linked to a request with their tickets."""
        return tuple(
            (ticket.ticket_id, ticket.closure, ticket.evidence)
            for ticket in self._closure_tickets
            if ticket.closure.pavilion_id == request.pavilion_id
            and ticket.closure.affects(request.request_number)
        )

    @staticmethod
    def duplicate_groups(requests):
        """Group tickets that are the same visitor + memorial year.

        Cross-pavilion appointment numbers declared via ``cross_reference``
        are validated against the shared dedup key.  Returns a list of groups
        (each a tuple of requests) with more than one member, ordered by the
        smallest request number in the group.
        """
        by_key = {}
        for request in requests:
            by_key.setdefault(request.dedup_key, []).append(request)
        cross_refs = {
            request.request_number: request.cross_reference
            for request in requests
            if request.cross_reference is not None
        }
        for number, counterpart in cross_refs.items():
            left = next(r for r in requests if r.request_number == number)
            right = next(
                (r for r in requests if r.request_number == counterpart),
                None,
            )
            if right is None or right.dedup_key != left.dedup_key:
                raise ValueError(
                    f'Cross reference {number} -> {counterpart} does not '
                    'match the same visitor and memorial year.'
                )
        groups = [
            tuple(sorted(members, key=lambda r: r.request_number))
            for members in by_key.values()
            if len(members) > 1
        ]
        groups.sort(key=lambda group: group[0].request_number)
        return groups
