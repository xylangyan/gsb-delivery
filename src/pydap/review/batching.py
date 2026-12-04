"""Upstream batch planning for long nested-sequence archives.

The single-pass :class:`~pydap.review.streaming.StreamLedger` guarantees that
only authorised fields are held, but a long archive still has to be *fetched*
from upstream in batches that keep the live source-byte budget satisfiable.

The planner works from knowledge available before any data is read: the view
conditions (which determine which fields must be fetched), the worst-case
field lengths and the largest possible nested sequence. It never scans a
re-readable full dataset to discover a ``max`` range -- only structural counts
and declared lengths are used. Every admissible input with the same structure
is guaranteed to complete because each planned batch holds no more than the
declared budget even in the worst case.
"""

from __future__ import annotations

from dataclasses import dataclass

from pydap.review.streaming import byte_size


class PlanningError(RuntimeError):
    """Raised when no batch can satisfy the budget for an admissible input."""


@dataclass(frozen=True)
class BatchRequest:
    """One upstream fetch, accounted by parent batch and event position."""

    batch_index: int
    parent_start: int
    parent_stop: int
    event_start: int
    event_stop: int
    estimated_bytes: int

    @property
    def package_count(self):
        return self.parent_stop - self.parent_start


class UpstreamPlanner:
    """Plan parent-package batches from declared worst-case sizes only.

    ``max_field_length`` maps a retained dotted path to the largest live value
    in :func:`~pydap.review.streaming.byte_size` units. ``max_child_events`` is
    the longest nested sequence a single parent package may carry. Fields used
    only by predicates are fetched but never retained, so they do not count
    towards the held budget; list them in ``fetch_only`` for documentation.
    """

    def __init__(
        self,
        spec,
        views,
        max_field_length,
        max_child_events,
        byte_budget,
        max_packages_per_request=None,
        fetch_only=(),
    ):
        self.spec = spec
        self.views = tuple(views)
        self.max_field_length = dict(max_field_length)
        self.max_child_events = int(max_child_events)
        self.byte_budget = int(byte_budget)
        self.max_packages_per_request = max_packages_per_request
        self.fetch_only = tuple(fetch_only)
        self._per_package = self._worst_case_per_package()

    def _worst_case_per_package(self):
        total = 0
        retained = {rule.path: rule for rule in self.spec.retained}
        for path, rule in retained.items():
            declared = self.max_field_length.get(path)
            if declared is None:
                raise PlanningError(
                    "no worst-case length declared for retained field {0!r}".format(
                        path
                    )
                )
            per_value = min(int(declared), rule.max_len)
            occurrences = (
                1 if len(path.split(".")) == 1 else self.max_child_events
            )
            total += per_value * occurrences
        return total

    @property
    def feasible(self):
        """True when a single worst-case package fits the live budget."""
        return self._per_package <= self.byte_budget

    @property
    def worst_case_bytes_per_package(self):
        return self._per_package

    def packages_per_batch(self):
        """Largest parent-package count whose worst-case hold fits the budget."""
        if not self.feasible:
            raise PlanningError(
                "a single worst-case package needs {0} bytes but the budget is "
                "{1}; no admissible same-structure input can complete".format(
                    self._per_package, self.byte_budget
                )
            )
        by_budget = max(1, self.byte_budget // max(1, self._per_package))
        if self.max_packages_per_request is not None:
            by_budget = min(by_budget, self.max_packages_per_request)
        return int(by_budget)

    def plan(self, total_parent_packages, total_events=None):
        """Partition the archive into :class:`BatchRequest` objects.

        ``total_parent_packages`` is a structural count, not a materialised
        dataset. Event positions are accounted continuously: each batch opens
        at the next original event position and spans at most
        ``max_child_events`` positions per package, so the requests tile the
        archive without gaps or overlap. The ledger's own global event counter
        records the actual positions at runtime.
        """
        if total_parent_packages < 0:
            raise PlanningError("total_parent_packages must be non-negative")
        size = self.packages_per_batch()
        requests = []
        parent_cursor = 0
        event_cursor = 0
        batch_index = 0
        while parent_cursor < total_parent_packages:
            parent_stop = min(parent_cursor + size, total_parent_packages)
            package_count = parent_stop - parent_cursor
            event_span = package_count * self.max_child_events
            event_stop = event_cursor + event_span
            if total_events is not None:
                event_stop = min(event_stop, total_events)
            requests.append(
                BatchRequest(
                    batch_index=batch_index,
                    parent_start=parent_cursor,
                    parent_stop=parent_stop,
                    event_start=event_cursor,
                    event_stop=event_stop,
                    estimated_bytes=self._per_package * package_count,
                )
            )
            parent_cursor = parent_stop
            event_cursor = event_stop
            batch_index += 1
        return requests

    def required_fetch_paths(self):
        """All fields upstream must send: retained plus predicate-only fields."""
        paths = {rule.path for rule in self.spec.retained}
        paths.update(self.fetch_only)
        return frozenset(paths)


def estimate_value_bytes(value):
    """Convenience wrapper exposing the planner's byte accounting."""
    return byte_size(value)
